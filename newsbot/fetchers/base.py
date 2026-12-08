"""Briques communes a tous les collecteurs.

Regle d'or : une source qui plante ne fait jamais tomber le run. Toute
exception est capturee et transformee en FetchReport(ok=False).
"""

from __future__ import annotations

import calendar
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import feedparser
import requests

from ..config import Config, Source
from ..models import FetchReport, Item
from ..textutil import canonical_url, detect_lang, item_hash, strip_html, truncate

log = logging.getLogger("newsbot.fetch")

ACCEPT = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, "
    "text/xml;q=0.9, */*;q=0.8"
)


class FetchError(Exception):
    """Erreur de collecte, deja formatee pour le rapport."""


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def http_get(url: str, cfg: Config, extra_headers: Dict[str, str] | None = None,
             retries: Optional[int] = None) -> requests.Response:
    """GET avec User-Agent, timeout et reessais sur erreur transitoire."""
    timeout = float(cfg.get("fetch.timeout_seconds", 25))
    attempts = int(cfg.get("fetch.retries", 2)) if retries is None else retries
    headers = {
        "User-Agent": str(cfg.get("fetch.user_agent", "NewsBot/1.0")),
        "Accept": ACCEPT,
        "Accept-Language": "fr,en;q=0.8",
    }
    if extra_headers:
        headers.update(extra_headers)

    last_exc: Optional[Exception] = None
    for attempt in range(attempts + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            # 5xx et 429 sont potentiellement transitoires -> on reessaie
            if resp.status_code >= 500 or resp.status_code == 429:
                if attempt < attempts:
                    time.sleep(1.5 * (attempt + 1))
                    continue
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(1.5 * (attempt + 1))
                continue
    raise FetchError(f"{type(last_exc).__name__}: {str(last_exc)[:120]}")


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------


def _parsed_to_dt(struct: Any) -> Optional[datetime]:
    """time.struct_time (UTC, fourni par feedparser) -> datetime aware."""
    if not struct:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(struct), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def entry_published(entry: Any) -> Optional[datetime]:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        dt = _parsed_to_dt(entry.get(key))
        if dt:
            return dt
    return None


# --------------------------------------------------------------------------
# Extraction du contenu d'une entree
# --------------------------------------------------------------------------


def entry_text(entry: Any, max_chars: int = 2500) -> str:
    """Meilleur texte disponible : content > summary > description."""
    candidates: List[str] = []

    content = entry.get("content")
    if isinstance(content, list):
        for c in content:
            val = c.get("value") if isinstance(c, dict) else None
            if val:
                candidates.append(val)

    for key in ("summary", "description", "subtitle"):
        val = entry.get(key)
        if val:
            candidates.append(val)

    best = ""
    for raw in candidates:
        txt = strip_html(raw)
        if len(txt) > len(best):
            best = txt
    return truncate(best, max_chars, "")


def entry_author(entry: Any) -> str:
    author = entry.get("author") or ""
    if not author:
        detail = entry.get("author_detail") or {}
        author = detail.get("name", "") if isinstance(detail, dict) else ""
    return str(author).strip()[:120]


def entry_link(entry: Any) -> str:
    link = entry.get("link") or ""
    if not link:
        links = entry.get("links") or []
        for l in links:
            if isinstance(l, dict) and l.get("rel") in (None, "alternate") and l.get("href"):
                link = l["href"]
                break
    return str(link).strip()


# --------------------------------------------------------------------------
# Flux -> Items
# --------------------------------------------------------------------------


def build_items(
    parsed: Any,
    source: Source,
    cfg: Config,
    clean_text: Optional[Any] = None,
) -> Tuple[List[Item], int]:
    """Convertit un flux parse en Items, filtres par fraicheur.

    Renvoie (items_frais, nb_entrees_vues).
    """
    max_age_days = float(cfg.get("fetch.max_age_days", 2))
    per_source_limit = int(cfg.get("fetch.per_source_limit", 40))
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    items: List[Item] = []
    seen_local: set = set()
    entries = parsed.entries or []

    for entry in entries:
        try:
            title = strip_html(entry.get("title") or "").strip()
            link = entry_link(entry)
            if not title or not link:
                continue

            published = entry_published(entry)
            # Flux sans date : on garde (souvent les plus recents en tete),
            # la fraicheur retombera a une valeur neutre au scoring.
            if published and published < cutoff:
                continue

            canon = canonical_url(link)
            iid = item_hash(canon or link)
            if iid in seen_local:
                continue
            seen_local.add(iid)

            text = entry_text(entry)
            if clean_text is not None:
                text = clean_text(text)

            items.append(
                Item(
                    id=iid,
                    source_id=source.id,
                    source_name=source.name,
                    source_type=source.type,
                    home_category=source.category,
                    title=title,
                    url=link,
                    canonical_url=canon,
                    raw_text=text,
                    author=entry_author(entry),
                    lang=detect_lang(f"{title} {text}"),
                    published_at=published,
                )
            )
            if len(items) >= per_source_limit:
                break
        except Exception as exc:  # une entree malformee n'invalide pas le flux
            log.debug("[%s] entree ignoree : %s", source.id, exc)
            continue

    return items, len(entries)


def parse_response(resp: requests.Response, source: Source) -> Any:
    """Parse la reponse HTTP en flux, avec un message d'erreur exploitable."""
    if resp.status_code != 200:
        raise FetchError(f"HTTP {resp.status_code}")
    parsed = feedparser.parse(resp.content)
    if not parsed.entries:
        if parsed.get("bozo"):
            exc = parsed.get("bozo_exception")
            raise FetchError(f"flux illisible ({type(exc).__name__})")
        raise FetchError("flux vide (0 entree)")
    return parsed


# --------------------------------------------------------------------------
# Cache de secours
# --------------------------------------------------------------------------


def items_to_payload(items: List[Item]) -> List[Dict[str, Any]]:
    return [
        {
            "id": it.id, "title": it.title, "url": it.url,
            "canonical_url": it.canonical_url, "raw_text": it.raw_text,
            "author": it.author, "lang": it.lang,
            "published_at": it.published_at.isoformat() if it.published_at else None,
        }
        for it in items
    ]


def payload_to_items(payload: List[Dict[str, Any]], source: Source, cfg: Config) -> List[Item]:
    """Relit le cache d'une source, en reappliquant le filtre de fraicheur."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=float(cfg.get("fetch.max_age_days", 2)))
    out: List[Item] = []
    for d in payload:
        published = None
        if d.get("published_at"):
            try:
                published = datetime.fromisoformat(d["published_at"])
            except ValueError:
                published = None
        if published and published < cutoff:
            continue
        out.append(
            Item(
                id=d["id"], source_id=source.id, source_name=source.name,
                source_type=source.type, home_category=source.category,
                title=d["title"], url=d["url"], canonical_url=d.get("canonical_url", ""),
                raw_text=d.get("raw_text", ""), author=d.get("author", ""),
                lang=d.get("lang", "xx"), published_at=published,
            )
        )
    return out
