"""
Agent catalog: the "agent cards" the router matches prompts against.

Part 1 only needs each agent's *routing profile* (description, keywords,
example prompts). The agents' real logic, tools and per-agent CRAG arrive in
Parts 2-3. To change the use case, edit DEFAULT_AGENTS or register new
profiles at runtime via AgentCatalog.register().
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class AgentProfile:
    id: str
    name: str
    description: str
    keywords: List[str] = field(default_factory=list)
    examples: List[str] = field(default_factory=list)
    tools: List[str] = field(default_factory=list)
    # Sensitivity tier used later by the sandbox/authz layer (Part 5).
    sensitivity: str = "standard"

    def routing_text(self) -> str:
        return " ".join([self.name, self.description, " ".join(self.keywords)])


ORGANIZER_ID = "organizer"

DEFAULT_AGENTS: List[AgentProfile] = [
    AgentProfile(
        id="gifting_agent",
        name="Gifting Agent",
        description="Builds corporate gift hampers and welcome kits within budget, weight and eco constraints.",
        keywords=["hamper", "gift", "kit", "welcome", "budget", "eco", "product", "bundle", "diwali", "festive"],
        examples=[
            "I need 500 eco-friendly welcome kits for $50 each",
            "Build a Diwali gift hamper under 2000 rupees",
            "Suggest a sustainable onboarding kit for new employees",
        ],
        tools=["catalog_search", "hamper_optimizer"],
    ),
    AgentProfile(
        id="esg_agent",
        name="ESG Certificate Agent",
        description="Calculates carbon and plastic savings and issues ESG impact certificates for orders.",
        keywords=["esg", "carbon", "co2", "plastic", "emission", "sustainability", "certificate", "impact", "offset"],
        examples=[
            "How much CO2 did our last order save?",
            "Generate an ESG impact certificate for order 1042",
            "Show plastic saved this quarter for our sustainability report",
        ],
        tools=["esg_calculator", "certificate_writer"],
    ),
    AgentProfile(
        id="csv_agent",
        name="CSV and Greeting Agent",
        description="Cleans uploaded employee CSV files, maps columns and writes personalised greeting cards.",
        keywords=["csv", "upload", "spreadsheet", "employee", "names", "addresses", "greeting", "card", "personalised", "columns"],
        examples=[
            "Here is a CSV of 300 employees, write a greeting card for each",
            "Map the columns in my uploaded spreadsheet",
            "Personalise welcome messages for this employee list",
        ],
        tools=["csv_parser", "column_mapper", "greeting_writer"],
        sensitivity="pii",
    ),
    AgentProfile(
        id="quotation_agent",
        name="Quotation Agent",
        description="Prepares quotations, GST invoices, approval steps and purchase orders for procurement.",
        keywords=["quote", "quotation", "invoice", "gst", "tax", "price", "approval", "purchase", "order", "procurement", "po"],
        examples=[
            "Send me a quotation for 200 hampers with GST",
            "Create a purchase order and route it for approval",
            "What is the total price including tax?",
        ],
        tools=["pricing_engine", "gst_calculator", "approval_workflow"],
    ),
]


# ---- Fusion engine (Pyramid Verse): six more specialists -> a 10-agent swarm sharing Journe 2.0 memory
FUSION_AGENTS: List[AgentProfile] = [
    AgentProfile(
        id="shipping_agent",
        name="Shipping Agent",
        description="Estimates courier cost, delivery zones and delivery time for shipping hampers to employees.",
        keywords=["shipping", "ship", "delivery", "deliver", "courier", "dispatch", "logistics", "freight",
                  "transit", "zone"],
        examples=["How much will it cost to ship these hampers pan-India?",
                  "What is the delivery time for 300 kits within the city?",
                  "Estimate courier charges for dispatching the hampers"],
        tools=["estimate_shipping"],
    ),
    AgentProfile(
        id="tax_agent",
        name="Tax Agent",
        description="Calculates the GST breakdown of an order: CGST, SGST or IGST per item and on shipping.",
        keywords=["cgst", "sgst", "igst", "breakdown", "tax", "taxes", "taxable", "interstate", "hsn", "levy"],
        examples=["Give me the CGST and SGST breakdown for this hamper",
                  "How much IGST applies if we ship to another state?",
                  "Break down the taxes on this order"],
        tools=["calculate_gst"],
    ),
    AgentProfile(
        id="inventory_agent",
        name="Inventory Agent",
        description="Checks stock for every hamper item and suggests in-stock eco substitutes for shortfalls.",
        keywords=["stock", "inventory", "available", "availability", "warehouse", "shortage", "restock",
                  "units", "sold", "substitute"],
        examples=["Do we have enough stock for 1200 hampers?",
                  "Check inventory availability for P002 and P013",
                  "Which items are running short in the warehouse?"],
        tools=["check_stock"],
    ),
    AgentProfile(
        id="vendor_agent",
        name="Vendor Agent",
        description="Finds certified suppliers and artisans for each product category, with lead times and minimum orders.",
        keywords=["vendor", "vendors", "supplier", "suppliers", "sourcing", "source", "manufacturer", "artisan",
                  "lead", "moq"],
        examples=["Which suppliers can make 500 of these hampers?",
                  "Find certified vendors and their lead times",
                  "Who manufactures the jute sleeves and what is the MOQ?"],
        tools=["find_vendors"],
    ),
    AgentProfile(
        id="greeting_card_agent",
        name="Greeting Card Agent",
        description="Writes greeting card messages for a gifting occasion such as Diwali, onboarding or New Year.",
        keywords=["wording", "message", "messages", "wish", "wishes", "note", "occasion", "diwali", "newyear",
                  "thank"],
        examples=["Write a Diwali card message from Acme",
                  "Draft a welcome note for new joiners' kits",
                  "Suggest New Year wishes to print in the hamper"],
        tools=["write_cards"],
    ),
    AgentProfile(
        id="compliance_agent",
        name="Compliance Agent",
        description="Checks hampers against the corporate gift policy and checks eco claims for greenwashing.",
        keywords=["compliance", "compliant", "policy", "audit", "regulation", "greenwashing", "claim", "claims",
                  "legal", "allowed"],
        examples=["Is this hamper compliant with our gift policy?",
                  "Check our 'carbon neutral' claim for greenwashing",
                  "Are these items allowed under the corporate gifting rules?"],
        tools=["check_compliance"],
        sensitivity="pii",
    ),
]
DEFAULT_AGENTS = DEFAULT_AGENTS + FUSION_AGENTS


class AgentCatalog:
    def __init__(self, agents: Optional[List[AgentProfile]] = None):
        self._agents: Dict[str, AgentProfile] = {}
        for a in agents if agents is not None else DEFAULT_AGENTS:
            self.register(a)

    def register(self, agent: AgentProfile) -> None:
        if agent.id == ORGANIZER_ID:
            raise ValueError("'organizer' is reserved for the Organizer LLM")
        self._agents[agent.id] = agent

    def unregister(self, agent_id: str) -> bool:
        return self._agents.pop(agent_id, None) is not None

    def get(self, agent_id: str) -> Optional[AgentProfile]:
        return self._agents.get(agent_id)

    def all(self) -> List[AgentProfile]:
        return list(self._agents.values())

    def __contains__(self, agent_id: str) -> bool:
        return agent_id in self._agents
