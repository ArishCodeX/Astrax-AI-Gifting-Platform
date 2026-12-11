"""
SQLAlchemy models for conversation state (P1 Phase 1: Postgres for state persistence).

    sessions        one row per conversation: owner, last agent, when it was created / last used
    chat_messages   the conversation's turns (the last `max_messages` are kept)
    journe_versions one row per saved version of the conversation's Journe 2.0 state
    journe_facts    the facts of each version (version_number + created_at): a version is a full
                    snapshot, so "the previous version" is one indexed query, never a deep copy in RAM

Special fact keys inside a version (so a version restores the exact state dict):
    "$stack"        the Journe write timeline (list)
    "$state:<k>"    any other top-level state key (e.g. "$state:last_hamper")

Business layer (gifting platform, P0):
    gift_requests     one row per client gifting request: the structured brief, its status and its AI session
    proposals         every hamper proposal for a request (AI or team), immutable versions, newest = current
    request_messages  the request's conversation as the client sees it (outlives the 24 h chat session)

Works on PostgreSQL (production: docker-compose) and SQLite (tests / single-process dev).
"""
from __future__ import annotations

import enum
from typing import Any, Dict, List, Optional

from sqlalchemy import (JSON, Boolean, Enum, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_agent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    last_seen: Mapped[float] = mapped_column(Float, nullable=False, index=True)    # LRU + TTL eviction
    last_message_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(128), ForeignKey("sessions.id", ondelete="CASCADE"),
                                            nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (Index("ix_chat_messages_session_id_id", "session_id", "id"),)


class JourneVersion(Base):
    __tablename__ = "journe_versions"

    session_id: Mapped[str] = mapped_column(String(128), ForeignKey("sessions.id", ondelete="CASCADE"),
                                            primary_key=True)
    version_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    travel_number: Mapped[int | None] = mapped_column(Integer, nullable=True)   # TimeTraveler's "version N"
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, default="-")
    digest: Mapped[str] = mapped_column(String(40), nullable=False)             # whole state
    fingerprint: Mapped[str | None] = mapped_column(String(40), nullable=True)  # Journe fact values only
    hamper_sig: Mapped[str | None] = mapped_column(String(40), nullable=True)
    keys_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (Index("ix_journe_versions_travel", "session_id", "travel_number"),)


class JourneFact(Base):
    __tablename__ = "journe_facts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    key: Mapped[str] = mapped_column(String(160), nullable=False)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False, default="-")   # who published it
    fact_ts: Mapped[float | None] = mapped_column(Float, nullable=True)              # when it was published
    created_at: Mapped[float] = mapped_column(Float, nullable=False)                 # when this version was saved
    is_meta: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)    # "$stack" / "$state:*"

    __table_args__ = (
        UniqueConstraint("session_id", "version_number", "key", name="uq_journe_fact_version_key"),
        Index("ix_journe_facts_session_version", "session_id", "version_number"),
    )


# ================================================================ business layer (gifting platform)
class RequestStatus(str, enum.Enum):
    CURATING = "curating"            # created, the AI has not produced a proposal yet
    READY = "ready"                  # a proposal is waiting for the client
    WITH_TEAM = "with_team"          # the AI escalated to Human SI; the gifting team is on it
    TEAM_REPLIED = "team_replied"    # the team answered (with or without a hamper)
    APPROVED = "approved"            # the client approved a proposal (ledger block written)
    CANCELLED = "cancelled"


class ProposalSource(str, enum.Enum):
    AI = "ai"            # built by the AI pipeline
    TEAM = "team"        # built by the gifting team in Human SI
    CLIENT = "client"    # the client edited a proposal (e.g. swapped an item); rules re-checked server-side


def _enum(e: type) -> Enum:
    # stored as plain strings (VARCHAR + CHECK), so adding a status never needs a Postgres ALTER TYPE
    return Enum(e, native_enum=False, validate_strings=True, length=24,
                values_callable=lambda cls: [m.value for m in cls])


class GiftRequest(Base):
    __tablename__ = "gift_requests"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    company: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    occasion: Mapped[str] = mapped_column(String(80), nullable=False)
    recipients_count: Mapped[int] = mapped_column(Integer, nullable=False)
    budget_per_gift: Mapped[float] = mapped_column(Float, nullable=False)
    preferences: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)      # the AI chat session
    current_proposal_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    human_si_ticket_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    status: Mapped[RequestStatus] = mapped_column(_enum(RequestStatus), nullable=False,
                                                  default=RequestStatus.CURATING)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)

    proposals: Mapped[List["Proposal"]] = relationship(
        back_populates="request", cascade="all, delete-orphan", order_by="Proposal.created_at.desc()")
    messages: Mapped[List["RequestMessage"]] = relationship(
        back_populates="request", cascade="all, delete-orphan", order_by="RequestMessage.id")
    # no FK constraint (proposals already point at requests; a two-way FK would need ALTER on SQLite)
    current_proposal: Mapped[Optional["Proposal"]] = relationship(
        primaryjoin="foreign(GiftRequest.current_proposal_id) == Proposal.id", viewonly=True, uselist=False)

    __table_args__ = (
        Index("ix_gift_requests_company_created", "company", "created_at"),
        Index("ix_gift_requests_status_created", "status", "created_at"),
    )


class Proposal(Base):
    __tablename__ = "proposals"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(32), ForeignKey("gift_requests.id", ondelete="CASCADE"),
                                            nullable=False)
    # [{product_id, name, category, tags, unit_price, qty_per_hamper, weight_g, carbon_saved_g, plastic_saved_g}]
    items: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    per_gift: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    order_total: Mapped[float] = mapped_column(Float, nullable=False)
    budget_used_pct: Mapped[float] = mapped_column(Float, nullable=False)
    co2_saved_g: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)       # per hamper
    plastic_saved_g: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)   # per hamper
    source: Mapped[ProposalSource] = mapped_column(_enum(ProposalSource), nullable=False, default=ProposalSource.AI)
    ledger_request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # the AI run's receipt
    created_at: Mapped[float] = mapped_column(Float, nullable=False)

    request: Mapped[GiftRequest] = relationship(back_populates="proposals")

    __table_args__ = (Index("ix_proposals_request_created", "request_id", "created_at"),)


class RequestMessage(Base):
    __tablename__ = "request_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(32), ForeignKey("gift_requests.id", ondelete="CASCADE"),
                                            nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)          # client | ai | team | system
    author: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    proposal_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)

    request: Mapped[GiftRequest] = relationship(back_populates="messages")

    __table_args__ = (Index("ix_request_messages_request_id_id", "request_id", "id"),)
