"""Chargement et validation de la configuration.

Deux couches :
  1. les fichiers YAML de config/, ecrits a la main et commentes ;
  2. config/overrides.json, ecrit par l'interface web.

La seconde se superpose a la premiere au chargement. L'interface ne
reecrit donc jamais les YAML : PyYAML perdrait tous les commentaires, qui
documentent le pourquoi de chaque seuil.
"""

from __future__ import annotations

import copy
import io
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .textutil import normalize

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
OVERRIDES_NAME = "overrides.json"

VALID_SOURCE_TYPES = {"rss", "reddit", "arxiv"}


class ConfigError(RuntimeError):
    """Configuration invalide : on s'arrete avant de faire quoi que ce soit."""


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"Fichier de configuration introuvable : {path}")
    with io.open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} doit contenir un dictionnaire YAML.")
    return data


def _deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


# --------------------------------------------------------------------------
# Surcharges ecrites par l'interface web
# --------------------------------------------------------------------------


def read_overrides(config_dir: Path | str | None = None) -> Dict[str, Any]:
    path = Path(config_dir or CONFIG_DIR) / OVERRIDES_NAME
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        # Un fichier corrompu ne doit pas bloquer la veille : on l'ignore
        # et on retombe sur les YAML.
        import logging
        logging.getLogger("newsbot.config").warning(
            "overrides.json illisible, ignore : %s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def write_overrides(data: Dict[str, Any], config_dir: Path | str | None = None) -> Path:
    """Ecriture atomique : un run qui lit la config pendant l'ecriture ne voit
    jamais un fichier a moitie ecrit."""
    cdir = Path(config_dir or CONFIG_DIR)
    path = cdir / OVERRIDES_NAME
    fd, tmp = tempfile.mkstemp(prefix=".overrides-", suffix=".json", dir=str(cdir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


# --------------------------------------------------------------------------


@dataclass
class Category:
    id: str
    label: str
    emoji: str = ""
    order: int = 99
    min_score: Optional[float] = None
    max_items: Optional[int] = None
    enabled: bool = True
    profile: List[str] = field(default_factory=list)
    boost: Dict[str, float] = field(default_factory=dict)
    exclude: List[str] = field(default_factory=list)

    # pre-normalise au chargement pour ne pas le refaire a chaque item
    boost_norm: List[tuple] = field(default_factory=list, repr=False)
    exclude_norm: List[tuple] = field(default_factory=list, repr=False)

    def finalize(self) -> "Category":
        self.boost_norm = [(normalize(k), float(v)) for k, v in self.boost.items() if normalize(k)]
        self.exclude_norm = [(normalize(k), k) for k in self.exclude if normalize(k)]
        return self


@dataclass
class Source:
    id: str
    name: str
    type: str
    category: str
    weight: float = 0.6
    enabled: bool = True
    url: str = ""
    subreddit: str = ""
    arxiv_category: str = ""
    # Plafond d'items que CETTE source peut placer dans un digest.
    # None -> valeur globale digest.max_items_per_source.
    max_per_digest: Optional[int] = None

    def resolve_url(self, reddit_host: str = "www.reddit.com") -> str:
        if self.type == "reddit":
            return f"https://{reddit_host}/r/{self.subreddit}/.rss"
        if self.type == "arxiv":
            return f"https://rss.arxiv.org/rss/{self.arxiv_category}"
        return self.url


@dataclass
class Config:
    settings: Dict[str, Any]
    categories: List[Category]           # categories actives uniquement
    sources: List[Source]
    root: Path = ROOT
    all_categories: List[Category] = field(default_factory=list)
    config_dir: Path = CONFIG_DIR

    # ---- acces pratique aux reglages imbriques ----
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.settings
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def path(self, dotted: str, default: str) -> Path:
        raw = self.get(dotted, default) or default
        p = Path(raw)
        return p if p.is_absolute() else (self.root / p)

    # ---- categories ----
    @property
    def categories_by_id(self) -> Dict[str, Category]:
        return {c.id: c for c in self.categories}

    @property
    def all_categories_by_id(self) -> Dict[str, Category]:
        return {c.id: c for c in (self.all_categories or self.categories)}

    def category(self, cid: str) -> Optional[Category]:
        return self.all_categories_by_id.get(cid)

    def min_score_for(self, cid: str) -> float:
        default = float(self.get("scoring.default_min_score", 0.42))
        cat = self.category(cid)
        if cat and cat.min_score is not None:
            return float(cat.min_score)
        return default

    def max_items_for(self, cid: str) -> int:
        default = int(self.get("digest.max_items_per_category", 10))
        cat = self.category(cid)
        if cat and cat.max_items is not None:
            return int(cat.max_items)
        return default

    # ---- sources ----
    @property
    def enabled_sources(self) -> List[Source]:
        active = {c.id for c in self.categories}
        return [s for s in self.sources if s.enabled and s.category in active]

    def max_per_source(self, source_id: str) -> int:
        """Plafond d'items qu'une source peut placer dans un digest.

        Le plafond propre a une source (arXiv : 1) ne peut jamais depasser le
        plafond global regle dans l'interface.
        """
        default = int(self.get("digest.max_items_per_source", 3))
        for src in self.sources:
            if src.id == source_id and src.max_per_digest is not None:
                return min(int(src.max_per_digest), default)
        return default


# --------------------------------------------------------------------------


def load_config(config_dir: Path | str | None = None,
                apply_overrides: bool = True) -> Config:
    """Charge les YAML, superpose overrides.json, valide l'ensemble."""
    cdir = Path(config_dir) if config_dir else CONFIG_DIR

    settings = _read_yaml(cdir / "settings.yaml")
    interests = _read_yaml(cdir / "interests.yaml")
    sources_doc = _read_yaml(cdir / "sources.yaml")
    overrides = read_overrides(cdir) if apply_overrides else {}

    settings = _deep_merge(settings, overrides.get("settings") or {})
    cat_over: Dict[str, Any] = overrides.get("categories") or {}
    src_over: Dict[str, Any] = overrides.get("sources") or {}

    # --- categories ---
    raw_cats = interests.get("categories") or []
    if not raw_cats:
        raise ConfigError("interests.yaml ne definit aucune categorie.")

    categories: List[Category] = []
    for raw in raw_cats:
        if not isinstance(raw, dict) or "id" not in raw:
            raise ConfigError(f"Categorie invalide dans interests.yaml : {raw!r}")
        cid = str(raw["id"])
        over = cat_over.get(cid) or {}
        min_score = over.get("min_score", raw.get("min_score"))
        max_items = over.get("max_items", raw.get("max_items"))
        cat = Category(
            id=cid,
            label=str(raw.get("label", cid)),
            emoji=str(raw.get("emoji", "")),
            order=int(raw.get("order", 99)),
            min_score=float(min_score) if min_score is not None else None,
            max_items=int(max_items) if max_items is not None else None,
            enabled=bool(over.get("enabled", raw.get("enabled", True))),
            profile=[str(p) for p in (raw.get("profile") or [])],
            boost={str(k): float(v) for k, v in (raw.get("boost") or {}).items()},
            exclude=[str(x) for x in (raw.get("exclude") or [])],
        ).finalize()
        if not cat.profile:
            raise ConfigError(f"La categorie '{cat.id}' n'a aucune phrase 'profile'.")
        categories.append(cat)

    ids = [c.id for c in categories]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ConfigError(f"Categories en double dans interests.yaml : {sorted(dupes)}")
    categories.sort(key=lambda c: (c.order, c.id))

    # --- sources ---
    defaults = sources_doc.get("defaults") or {}
    raw_sources = sources_doc.get("sources") or []
    if not raw_sources:
        raise ConfigError("sources.yaml ne definit aucune source.")

    sources: List[Source] = []
    seen_ids: set = set()
    problems: List[str] = []

    for raw in raw_sources:
        if not isinstance(raw, dict) or "id" not in raw:
            problems.append(f"source sans id : {raw!r}")
            continue
        merged = {**defaults, **raw}
        sid = str(merged["id"])

        if sid in seen_ids:
            problems.append(f"id de source en double : '{sid}'")
            continue
        seen_ids.add(sid)

        stype = str(merged.get("type", "rss"))
        if stype not in VALID_SOURCE_TYPES:
            problems.append(f"[{sid}] type inconnu '{stype}' (attendu : {sorted(VALID_SOURCE_TYPES)})")
            continue

        cat_id = str(merged.get("category", ""))
        if cat_id not in ids:
            problems.append(f"[{sid}] categorie '{cat_id}' absente d'interests.yaml")
            continue

        enabled = bool(merged.get("enabled", True))
        if sid in src_over and "enabled" in (src_over[sid] or {}):
            enabled = bool(src_over[sid]["enabled"])

        src = Source(
            id=sid,
            name=str(merged.get("name", sid)),
            type=stype,
            category=cat_id,
            weight=float(merged.get("weight", 0.6)),
            enabled=enabled,
            url=str(merged.get("url", "")),
            subreddit=str(merged.get("subreddit", "")),
            arxiv_category=str(merged.get("arxiv_category", "")),
            max_per_digest=(int(merged["max_per_digest"])
                            if merged.get("max_per_digest") is not None else None),
        )

        if stype == "rss" and not src.url:
            problems.append(f"[{sid}] type 'rss' sans 'url'")
            continue
        if stype == "reddit" and not src.subreddit:
            problems.append(f"[{sid}] type 'reddit' sans 'subreddit'")
            continue
        if stype == "arxiv" and not src.arxiv_category:
            problems.append(f"[{sid}] type 'arxiv' sans 'arxiv_category'")
            continue

        sources.append(src)

    if problems:
        raise ConfigError("sources.yaml invalide :\n  - " + "\n  - ".join(problems))

    return Config(
        settings=settings,
        categories=[c for c in categories if c.enabled],
        sources=sources,
        root=cdir.parent,
        all_categories=categories,
        config_dir=cdir,
    )
