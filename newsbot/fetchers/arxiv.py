"""Collecteur arXiv (flux rss.arxiv.org).

Les resumes arXiv arrivent prefixes de metadonnees :
    "arXiv:2509.01234v1 Announce Type: new Abstract: On montre que..."
On les nettoie pour ne garder que l'abstract, qui part ensuite au resumeur.
"""

from __future__ import annotations

import re
import time
from typing import List, Tuple

from ..config import Config, Source
from ..models import FetchReport, Item
from ..store import Store
from .base import (FetchError, build_items, http_get, items_to_payload,
                   parse_response, payload_to_items)

_ARXIV_PREFIX = re.compile(
    r"^\s*arXiv:\s*\d{4}\.\d{4,5}(v\d+)?\s*", re.I)
_ANNOUNCE = re.compile(
    r"Announce\s+Type:\s*(new|cross|replace(?:-cross)?)\s*", re.I)
_ABSTRACT = re.compile(r"^\s*Abstract:\s*", re.I)


def clean_arxiv_text(text: str) -> str:
    txt = _ARXIV_PREFIX.sub("", text or "")
    txt = _ANNOUNCE.sub("", txt)
    txt = _ABSTRACT.sub("", txt)
    return " ".join(txt.split()).strip()


def clean_arxiv_title(title: str) -> str:
    """Les titres arXiv se terminent parfois par '. (arXiv:... [cs.AI])'."""
    return re.sub(r"\.?\s*\(arXiv:[^)]+\)\s*$", "", title or "").strip()


def fetch(source: Source, cfg: Config, store: Store | None = None,
          gate: object = None) -> Tuple[List[Item], FetchReport]:
    # `gate` n'est utilise que par le collecteur Reddit ; signature commune.
    started = time.monotonic()
    url = source.resolve_url()
    try:
        resp = http_get(url, cfg)
        parsed = parse_response(resp, source)
        items, n_seen = build_items(parsed, source, cfg, clean_text=clean_arxiv_text)
        for it in items:
            it.title = clean_arxiv_title(it.title)
            it.lang = "en"  # arXiv est en anglais, inutile de deviner
        if store is not None:
            store.cache_source(source.id, items_to_payload(items))
        return items, FetchReport(
            source_id=source.id, source_name=source.name, ok=True,
            n_items=n_seen, n_fresh=len(items), duration_s=time.monotonic() - started,
        )
    except FetchError as exc:
        return _fallback(source, cfg, store, str(exc), started)
    except Exception as exc:
        return _fallback(source, cfg, store, f"{type(exc).__name__}: {str(exc)[:120]}", started)


def _fallback(source: Source, cfg: Config, store: Store | None, error: str,
              started: float) -> Tuple[List[Item], FetchReport]:
    items: List[Item] = []
    note = error
    if store is not None:
        cached = store.read_source_cache(source.id, max_age_hours=48.0)
        if cached:
            items = payload_to_items(cached, source, cfg)
            if items:
                note = f"{error} (cache : {len(items)} items rejoues)"
    return items, FetchReport(
        source_id=source.id, source_name=source.name, ok=False,
        n_items=len(items), n_fresh=len(items), error=note,
        duration_s=time.monotonic() - started,
    )
