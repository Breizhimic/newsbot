"""Registre des collecteurs et orchestration de la collecte.

Ajouter un type de source = ajouter un module exposant
    fetch(source, cfg, store) -> (List[Item], FetchReport)
puis l'enregistrer dans FETCHERS.
"""

from __future__ import annotations

import concurrent.futures as cf
import logging
import time
from typing import Callable, Dict, List, Tuple

from ..config import Config, Source
from ..models import FetchReport, Item
from ..store import Store
from . import arxiv, reddit, rss
from .reddit import RedditGate

log = logging.getLogger("newsbot.fetch")

FetcherFn = Callable[..., Tuple[List[Item], FetchReport]]

FETCHERS: Dict[str, FetcherFn] = {
    "rss": rss.fetch,
    "arxiv": arxiv.fetch,
    "reddit": reddit.fetch,
}


_TRANSIENT_MARKERS = ("ConnectionError", "Timeout", "RemoteDisconnected", "HTTP 50",
                      "HTTP 52", "SSLError")


def _is_transient(rep: FetchReport) -> bool:
    """Erreur reseau passagere (et non flux casse ou supprime)."""
    return (not rep.ok) and any(m in (rep.error or "") for m in _TRANSIENT_MARKERS)


def fetch_one(source: Source, cfg: Config, store: Store | None = None,
              gate: RedditGate | None = None) -> Tuple[List[Item], FetchReport]:
    fn = FETCHERS.get(source.type)
    if fn is None:
        return [], FetchReport(source.id, source.name, ok=False,
                               error=f"type de source inconnu : {source.type}")
    try:
        return fn(source, cfg, store, gate)
    except Exception as exc:  # ceinture et bretelles
        log.warning("[%s] echec non rattrape : %s", source.id, exc)
        return [], FetchReport(source.id, source.name, ok=False,
                               error=f"{type(exc).__name__}: {str(exc)[:120]}")


def fetch_all(cfg: Config, store: Store | None = None,
              only: List[str] | None = None,
              on_progress: Callable[[FetchReport], None] | None = None,
              ) -> Tuple[List[Item], List[FetchReport]]:
    """Collecte toutes les sources actives.

    Les flux classiques partent en parallele ; Reddit reste sequentiel
    avec une pause entre chaque appel, sous peine de 429 en serie.
    """
    sources = cfg.enabled_sources
    if only:
        wanted = set(only)
        sources = [s for s in sources
                   if s.id in wanted or s.category in wanted or s.type in wanted]

    parallel = [s for s in sources if s.type != "reddit"]
    serial = [s for s in sources if s.type == "reddit"]

    all_items: List[Item] = []
    reports: List[FetchReport] = []

    # Un seul coupe-circuit pour tout le run : voir fetchers/reddit.py.
    gate = RedditGate(
        max_consecutive_failures=int(cfg.get("fetch.reddit.max_consecutive_failures", 2)),
        budget_seconds=float(cfg.get("fetch.reddit.budget_seconds", 180)),
    )

    workers = max(1, int(cfg.get("fetch.parallel_workers", 8)))
    if parallel:
        results: Dict[str, Tuple[List[Item], FetchReport]] = {}
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_one, s, cfg, store, gate): s for s in parallel}
            for fut in cf.as_completed(futures):
                items, rep = fut.result()
                results[futures[fut].id] = (items, rep)
                if on_progress:
                    on_progress(rep)

        # --- seconde passe sur les erreurs reseau ---
        # Le 15/09 a 20:03, une coupure d'environ une minute a fait tomber 22
        # sources d'affilee, toutes a leur premier echec en 7 runs. Les
        # reessais de http_get (1,5 s puis 3 s) ne couvrent pas une coupure
        # aussi longue ; une seconde passe un peu plus tard, si.
        transient = [s for s in parallel if _is_transient(results[s.id][1])]
        if transient:
            delay = float(cfg.get("fetch.retry_pass_delay_seconds", 30))
            log.info("%d source(s) en erreur reseau : seconde passe dans %.0f s",
                     len(transient), delay)
            time.sleep(delay)
            with cf.ThreadPoolExecutor(max_workers=workers) as pool:
                for src, (items, rep) in zip(transient, pool.map(
                        lambda s: fetch_one(s, cfg, store, gate), transient)):
                    if rep.ok:
                        results[src.id] = (items, rep)
            recovered = sum(1 for s in transient if results[s.id][1].ok)
            log.info("seconde passe : %d/%d source(s) recuperee(s)", recovered, len(transient))

        for src in parallel:
            items, rep = results[src.id]
            all_items.extend(items)
            reports.append(rep)

    if serial:
        sequential = bool(cfg.get("fetch.reddit.sequential", True))
        delay = float(cfg.get("fetch.reddit.delay_seconds", 8))
        if sequential:
            for i, s in enumerate(serial):
                if i and not gate.tripped:
                    time.sleep(delay)
                items, rep = fetch_one(s, cfg, store, gate)
                all_items.extend(items)
                reports.append(rep)
                if on_progress:
                    on_progress(rep)
        else:
            with cf.ThreadPoolExecutor(max_workers=2) as pool:
                for items, rep in pool.map(lambda s: fetch_one(s, cfg, store, gate), serial):
                    all_items.extend(items)
                    reports.append(rep)
                    if on_progress:
                        on_progress(rep)

    if store is not None:
        for rep in reports:
            store.record_fetch(rep)

    return all_items, reports
