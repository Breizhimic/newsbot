"""Modele de donnees d'un item de veille."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional


@dataclass
class Item:
    """Un article/post recupere depuis une source."""

    # --- identite ---
    id: str                       # sha1(canonical_url) -> cle de deduplication
    source_id: str
    source_name: str
    source_type: str              # rss | reddit | arxiv
    home_category: str            # categorie declaree par la source

    # --- contenu ---
    title: str
    url: str
    canonical_url: str
    raw_text: str = ""            # resume/contenu du flux, nettoye
    author: str = ""
    lang: str = "xx"

    # --- dates ---
    published_at: Optional[datetime] = None
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    # --- scoring (rempli par le pipeline) ---
    category: str = ""            # categorie retenue apres scoring
    score: float = 0.0
    score_parts: Dict[str, float] = field(default_factory=dict)
    category_scores: Dict[str, float] = field(default_factory=dict)
    rejected_by: str = ""         # motif d'exclusion ("exclude:code promo", "score", ...)

    # --- resume ---
    summary_fr: str = ""
    summary_method: str = ""      # llm | extractive | raw

    @property
    def age_hours(self) -> float:
        if not self.published_at:
            return 0.0
        delta = datetime.now(timezone.utc) - self.published_at
        return max(delta.total_seconds() / 3600.0, 0.0)

    @property
    def text_for_analysis(self) -> str:
        """Ce qu'on donne aux embeddings et au scoring lexical."""
        return f"{self.title}\n\n{self.raw_text}".strip()

    def published_label(self, tz: Any = None) -> str:
        if not self.published_at:
            return ""
        dt = self.published_at.astimezone(tz) if tz else self.published_at.astimezone()
        return dt.strftime("%d/%m %H:%M")

    def to_row(self) -> Dict[str, Any]:
        """Serialisation pour SQLite."""
        return {
            "id": self.id,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "source_type": self.source_type,
            "home_category": self.home_category,
            "category": self.category or self.home_category,
            "title": self.title,
            "url": self.url,
            "canonical_url": self.canonical_url,
            "raw_text": self.raw_text,
            "author": self.author,
            "lang": self.lang,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "fetched_at": self.fetched_at.isoformat(),
            "score": round(self.score, 4),
            "summary_fr": self.summary_fr,
            "summary_method": self.summary_method,
        }


@dataclass
class FetchReport:
    """Resultat de la collecte d'une source : jamais une exception qui remonte."""

    source_id: str
    source_name: str
    ok: bool
    n_items: int = 0
    n_fresh: int = 0               # items dans la fenetre temporelle
    error: str = ""
    duration_s: float = 0.0

    @property
    def status(self) -> str:
        return "OK" if self.ok else "ERREUR"


def item_from_row(row: Any) -> Item:
    """Reconstruit un Item depuis une ligne de la table items."""
    def parse(value: Any) -> Optional[datetime]:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    return Item(
        id=row["id"],
        source_id=row["source_id"],
        source_name=row["source_name"] or "",
        source_type=row["source_type"] or "rss",
        home_category=row["home_category"] or "",
        title=row["title"] or "",
        url=row["url"] or "",
        canonical_url=row["canonical_url"] or "",
        raw_text=row["raw_text"] or "",
        author=row["author"] or "",
        lang=row["lang"] or "xx",
        published_at=parse(row["published_at"]),
        fetched_at=parse(row["fetched_at"]) or datetime.now(timezone.utc),
        category=row["category"] or row["home_category"] or "",
        score=float(row["score"] or 0.0),
        summary_fr=row["summary_fr"] or "",
        summary_method=row["summary_method"] or "",
    )
