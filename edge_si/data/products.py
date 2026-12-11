"""
Product catalog: the "knowledge base" that agents retrieve from and that the
CRAG graders check against. Any product id an agent returns that is not in
this store is treated as a hallucination at the tool level.

Prices are in INR per unit. carbon_saved_g / plastic_saved_g are grams saved
versus the conventional alternative (e.g. steel bottle vs 50 single-use
bottles). Figures are illustrative demo values. Swap in MongoDB later by
replacing ProductStore's loader; the interface stays the same.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import numpy as np

from ..core.embedder import Embedder


@dataclass
class Product:
    id: str
    name: str
    category: str
    price: float            # INR per unit
    weight_g: int
    carbon_saved_g: float   # grams CO2e saved vs conventional alternative
    plastic_saved_g: float  # grams of plastic avoided
    value_score: float      # 0-10 perceived value / relevance for corporate gifting
    tags: List[str] = field(default_factory=list)
    stock: int = 1000
    image_url: Optional[str] = None     # served by the frontend/CDN; None until product photos exist
    description: str = ""
    maker: str = ""

    @property
    def is_eco(self) -> bool:
        return "eco" in self.tags

    def to_dict(self) -> Dict:
        return asdict(self)

    def search_text(self) -> str:
        return f"{self.name} {self.category} {' '.join(self.tags)}"


def _p(id, name, cat, price, w, co2, plastic, value, tags, stock=1000, image_url=None, description="", maker=""):
    return Product(id, name, cat, price, w, co2, plastic, value, tags, stock, image_url, description, maker)


DEFAULT_PRODUCTS: List[Product] = [
    _p("P001", "Bamboo toothbrush set (4)", "personal care", 180, 60, 320, 70, 5.5, ["eco", "bamboo", "biodegradable"]),
    _p("P002", "Steel insulated water bottle", "drinkware", 650, 350, 4200, 1100, 8.5, ["eco", "reusable", "steel"]),
    _p("P003", "Bamboo fibre coffee mug", "drinkware", 420, 280, 1600, 450, 7.0, ["eco", "bamboo", "reusable"]),
    _p("P004", "Organic cotton tote bag", "bags", 250, 120, 2100, 600, 6.5, ["eco", "organic", "reusable"]),
    _p("P005", "Jute laptop sleeve", "bags", 550, 300, 1800, 400, 7.5, ["eco", "jute", "handmade", "local"]),
    _p("P006", "Plantable seed paper notebook", "stationery", 220, 150, 700, 0, 6.8, ["eco", "plantable", "recycled"]),
    _p("P007", "Seed pencils (set of 6)", "stationery", 120, 50, 250, 30, 5.0, ["eco", "plantable"]),
    _p("P008", "Recycled paper planner 2027", "stationery", 380, 400, 900, 0, 7.2, ["eco", "recycled"]),
    _p("P009", "Organic green tea (100 g)", "food", 300, 120, 350, 40, 6.9, ["eco", "organic", "fair-trade", "local"]),
    _p("P010", "Millet energy bars (6)", "food", 260, 240, 300, 60, 6.2, ["eco", "local", "organic"]),
    _p("P011", "Cold-pressed coconut oil soap", "personal care", 160, 120, 200, 50, 5.2, ["eco", "handmade", "plastic-free", "local"]),
    _p("P012", "Beeswax food wraps (3)", "kitchen", 450, 90, 1200, 800, 7.4, ["eco", "reusable", "plastic-free"]),
    _p("P013", "Solar USB power bank", "tech", 1450, 260, 5200, 150, 8.8, ["eco", "solar", "tech", "plastic"]),
    _p("P014", "Wooden phone stand", "tech", 290, 140, 400, 120, 5.9, ["eco", "wood", "handmade", "local"]),
    _p("P015", "Terracotta succulent planter", "home", 340, 600, 500, 200, 6.6, ["eco", "handmade", "plant", "local"]),
    _p("P016", "Coir doormat", "home", 480, 900, 650, 300, 5.4, ["eco", "coir", "local"]),
    _p("P017", "Khadi cotton scarf", "apparel", 690, 180, 1500, 0, 7.8, ["eco", "khadi", "handmade", "local"]),
    _p("P018", "Recycled PET hoodie", "apparel", 1250, 550, 3800, 900, 8.2, ["eco", "recycled", "plastic"]),
    # Tags the solver can filter on (require_tags / exclude_tags): "local" = made by Indian makers,
    # "handmade", "plastic" = the product itself contains plastic or synthetic fibre (so "plastic-free"
    # requests exclude it). Illustrative demo data, like the prices.
    # ---- non-eco items: present in the catalog, the Gifting CRAG must keep them out ----
    _p("N001", "Branded plastic water bottle", "drinkware", 150, 200, 0, 0, 6.0, ["plastic", "branded"]),
    _p("N002", "Premium chocolate box (foil wrapped)", "food", 550, 300, 0, 0, 9.0, ["premium", "sweets"]),
    _p("N003", "Bluetooth speaker", "tech", 1100, 400, 0, 0, 9.5, ["tech", "premium"]),
    _p("N004", "Polyester branded cap", "apparel", 200, 90, 0, 0, 5.8, ["branded", "plastic"]),
]


class ProductStore:
    def __init__(self, products: Optional[Iterable[Product]] = None, embedder: Optional[Embedder] = None):
        self._products: Dict[str, Product] = {p.id: p for p in (products or DEFAULT_PRODUCTS)}
        self.embedder = embedder
        self._vecs: Optional[np.ndarray] = None
        self._order: List[str] = []

    @classmethod
    def from_json(cls, path: Path, embedder: Optional[Embedder] = None) -> "ProductStore":
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls([Product(**r) for r in rows], embedder)

    def get(self, pid: str) -> Optional[Product]:
        return self._products.get(pid)

    def all(self) -> List[Product]:
        return list(self._products.values())

    def __contains__(self, pid: str) -> bool:
        return pid in self._products

    def __len__(self) -> int:
        return len(self._products)

    def _index(self) -> None:
        if self.embedder is None:
            return
        self._order = list(self._products)
        self._vecs = self.embedder.embed_many([self._products[i].search_text() for i in self._order])

    def retrieve(self, query: str, k: int = 12, eco_only: bool = False,
                 exclude: Iterable[str] = ()) -> List[Product]:
        """Semantic retrieval of candidate products for a request (the 'R' in CRAG)."""
        excluded = set(exclude)
        pool = [p for p in self.all() if p.id not in excluded and (p.is_eco or not eco_only)]
        if self.embedder is None or not query.strip():
            return sorted(pool, key=lambda p: -p.value_score)[:k]
        if self._vecs is None or len(self._order) != len(self._products):
            self._index()
        q = self.embedder.embed(query)
        sims = {pid: float(v @ q) for pid, v in zip(self._order, self._vecs)}
        # relevance first, value score breaks ties
        pool.sort(key=lambda p: (sims.get(p.id, 0.0), p.value_score), reverse=True)
        return pool[:k]
