"""Collecteur Reddit via les flux .rss publics (aucune API, aucun jeton).

Reddit limite agressivement par IP. Trois precautions, toutes pilotees
par `fetch.reddit` dans settings.yaml :

  1. appels sequentiels, avec une pause entre chaque subreddit ;
  2. reessais espaces (backoff) sur 429 ;
  3. un coupe-circuit partage par tout le run.

Le point 3 est le plus important. Un 429 est prononce pour l'adresse IP,
pas pour un subreddit : si l'un est refuse, les dix suivants le seront
aussi. Insister coute plusieurs minutes de backoff pour zero article.
Mesure faite ici : sans coupe-circuit, la collecte Reddit est passee de
90 s a 510 s des que Reddit s'est mis a refuser. Au bout de deux echecs
consecutifs, on cesse donc d'interroger Reddit pour ce run et on rejoue
le dernier contenu connu de chaque subreddit.
"""

from __future__ import annotations

import re
import time
from typing import List, Optional, Tuple

from ..config import Config, Source
from ..models import FetchReport, Item
from ..store import Store
from ..textutil import canonical_url, domain_of, item_hash
from .base import (FetchError, build_items, http_get, items_to_payload,
                   parse_response, payload_to_items)

# "submitted by /u/pseudo [link] [comments]" en fin de contenu
_SUBMITTED = re.compile(r"\s*submitted by\s*/?u/[\w\-]+.*$", re.I | re.S)
_BRACKETS = re.compile(r"\s*\[(link|comments)\]\s*", re.I)
# <a href="...">[link]</a> : l'URL externe du post
_LINK_HREF = re.compile(r'<a\s+href="([^"]+)"[^>]*>\s*\[link\]\s*</a>', re.I)


class RedditGate:
    """Coupe-circuit partage par tous les subreddits d'un meme run."""

    def __init__(self, max_consecutive_failures: int = 2,
                 budget_seconds: float = 180.0):
        self.max_consecutive_failures = max(1, max_consecutive_failures)
        self.budget_seconds = max(budget_seconds, 30.0)
        # Le budget ne court qu'a partir du premier subreddit : demarre plus
        # tot, il etait consomme par la phase parallele (flux lents, seconde
        # passe reseau) et Reddit etait saute en entier.
        self.deadline: Optional[float] = None
        self.consecutive = 0
        self.tripped = False
        self.reason = ""

    def arm(self) -> None:
        if self.deadline is None:
            self.deadline = time.monotonic() + self.budget_seconds

    def blocked(self) -> Tuple[bool, str]:
        if self.tripped:
            return True, self.reason
        self.arm()
        if time.monotonic() > self.deadline:
            self.tripped = True
            self.reason = "budget de temps Reddit epuise pour ce run"
            return True, self.reason
        return False, ""

    def note_failure(self, error: str) -> None:
        self.consecutive += 1
        if self.consecutive >= self.max_consecutive_failures:
            self.tripped = True
            self.reason = (f"Reddit refuse les requetes ({error}) ; "
                           "subreddits suivants servis depuis le cache")

    def note_success(self) -> None:
        self.consecutive = 0


def clean_reddit_text(text: str) -> str:
    txt = _SUBMITTED.sub("", text or "")
    txt = _BRACKETS.sub(" ", txt)
    return " ".join(txt.split()).strip()


def _outbound_url(entry) -> Optional[str]:
    """URL externe d'un post lien (None pour un post texte)."""
    raw = ""
    content = entry.get("content")
    if isinstance(content, list) and content:
        raw = content[0].get("value", "") if isinstance(content[0], dict) else ""
    if not raw:
        raw = entry.get("summary", "") or ""
    m = _LINK_HREF.search(raw)
    if not m:
        return None
    url = m.group(1)
    return None if "reddit.com" in domain_of(url) else url


def fetch(source: Source, cfg: Config, store: Store | None = None,
          gate: RedditGate | None = None) -> Tuple[List[Item], FetchReport]:
    started = time.monotonic()

    # Coupe-circuit : inutile de payer un aller-retour de plus.
    if gate is not None:
        blocked, reason = gate.blocked()
        if blocked:
            return _fallback(source, cfg, store, reason, started)

    host = str(cfg.get("fetch.reddit.host", "www.reddit.com"))
    url = source.resolve_url(reddit_host=host)
    max_retries = max(1, int(cfg.get("fetch.reddit.max_retries", 2)))
    backoff = float(cfg.get("fetch.reddit.backoff_seconds", 20))

    last_error = ""
    for attempt in range(max_retries):
        try:
            # retries=0 : la temporisation longue est geree ici, pas dans http_get
            resp = http_get(url, cfg, retries=0)
            if resp.status_code == 429:
                last_error = "HTTP 429 (rate limit Reddit)"
                if attempt < max_retries - 1:
                    time.sleep(backoff * (attempt + 1))
                    continue
                break

            parsed = parse_response(resp, source)
            items, n_seen = build_items(parsed, source, cfg, clean_text=clean_reddit_text)

            # Pour un post lien, on dedoublonne sur l'article d'origine :
            # le meme lien vu sur Reddit, Hacker News et le flux de l'editeur
            # ne doit apparaitre qu'une fois dans le digest.
            by_entry = {e.get("link", ""): e for e in (parsed.entries or [])}
            for it in items:
                entry = by_entry.get(it.url)
                if entry is None:
                    continue
                out = _outbound_url(entry)
                if out:
                    it.canonical_url = canonical_url(out)
                    it.id = item_hash(it.canonical_url)

            if store is not None:
                store.cache_source(source.id, items_to_payload(items))
            if gate is not None:
                gate.note_success()
            return items, FetchReport(
                source_id=source.id, source_name=source.name, ok=True,
                n_items=n_seen, n_fresh=len(items),
                duration_s=time.monotonic() - started,
            )
        except FetchError as exc:
            last_error = str(exc)
            if attempt < max_retries - 1:
                time.sleep(backoff * (attempt + 1))
                continue
            break
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            break

    if gate is not None:
        gate.note_failure(last_error or "echec inconnu")
    return _fallback(source, cfg, store, last_error or "echec inconnu", started)


def _fallback(source: Source, cfg: Config, store: Store | None, error: str,
              started: float) -> Tuple[List[Item], FetchReport]:
    """Reddit injoignable : on rejoue le cache plutot que de perdre la source."""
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
