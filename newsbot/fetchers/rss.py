"""Collecteur RSS/Atom generique."""

from __future__ import annotations

import time
from typing import List, Tuple

from ..config import Config, Source
from ..models import FetchReport, Item
from ..store import Store
from .base import (FetchError, build_items, http_get, items_to_payload,
                   parse_response, payload_to_items)


def fetch(source: Source, cfg: Config, store: Store | None = None,
          gate: object = None) -> Tuple[List[Item], FetchReport]:
    # `gate` n'est utilise que par le collecteur Reddit ; signature commune.
    started = time.monotonic()
    url = source.resolve_url()
    try:
        resp = http_get(url, cfg)
        parsed = parse_response(resp, source)
        items, n_seen = build_items(parsed, source, cfg)
        if store is not None:
            store.cache_source(source.id, items_to_payload(items))
        return items, FetchReport(
            source_id=source.id, source_name=source.name, ok=True,
            n_items=n_seen, n_fresh=len(items),
            duration_s=time.monotonic() - started,
        )
    except FetchError as exc:
        return _fallback(source, cfg, store, str(exc), started)
    except Exception as exc:  # filet de securite : rien ne remonte
        return _fallback(source, cfg, store, f"{type(exc).__name__}: {str(exc)[:120]}", started)


def _fallback(source: Source, cfg: Config, store: Store | None, error: str,
              started: float) -> Tuple[List[Item], FetchReport]:
    """Sur erreur, on rejoue le dernier contenu connu plutot que de perdre la source."""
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
