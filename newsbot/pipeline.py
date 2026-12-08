"""Orchestration du run complet.

    collecte -> dedup exacte -> dedup historique -> scoring -> seuil
             -> dedup quasi-doublons -> quotas -> resume -> rendu
             -> persistance -> mail (selon la frequence d'envoi)

En mode --dry-run, tout est execute *sauf* les ecritures metier, la
generation des fichiers et l'envoi du mail : on peut donc regler les
seuils autant de fois qu'on veut sans consommer les items.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import dedup, delivery, render
from .config import Config
from .fetchers import fetch_all
from .models import FetchReport, Item
from .ollama_client import OllamaClient, ensure_server
from .quotas import apply_quotas as _apply_quotas
from .runlock import RunLock
from .scoring import Scorer
from .store import Store
from .summarize import Summarizer

log = logging.getLogger("newsbot")


@dataclass
class RunResult:
    started_at: datetime
    duration_s: float = 0.0
    dry_run: bool = False

    reports: List[FetchReport] = field(default_factory=list)
    digest_items: List[Item] = field(default_factory=list)
    dropped: List[Item] = field(default_factory=list)
    overflow: List[Item] = field(default_factory=list)

    n_fetched: int = 0
    n_already_seen: int = 0
    n_hist_dupes: int = 0
    n_batch_dupes: int = 0
    n_below_threshold: int = 0

    llm_used: bool = False
    embeddings_used: bool = False

    html_path: Optional[Path] = None
    md_path: Optional[Path] = None
    index_path: Optional[Path] = None
    digest_id: int = -1
    mail_sent: bool = False
    mail_message: str = ""

    @property
    def sources_ok(self) -> int:
        return sum(1 for r in self.reports if r.ok)

    @property
    def sources_ko(self) -> List[FetchReport]:
        return [r for r in self.reports if not r.ok]


# --------------------------------------------------------------------------


def apply_quotas(kept: List[Item], cfg: Config) -> Tuple[List[Item], List[Item]]:
    """Quotas du digest quotidien (voir quotas.py)."""
    return _apply_quotas(kept, cfg)


def build_index(store: Store, cfg: Config, digests_dir: Path) -> Optional[Path]:
    """(Re)genere index.html a partir de l'historique en base."""
    rows = []
    for row in store.history(limit=400):
        html_path = row["html_path"] or ""
        if not html_path:
            continue
        fname = Path(html_path).name
        if not (digests_dir / fname).exists():
            continue
        try:
            cats = ", ".join(json.loads(row["categories"] or "[]"))
        except json.JSONDecodeError:
            cats = ""
        rows.append({
            "file": fname,
            "label": f"Veille du {row['run_date']}",
            "n_items": row["n_items"],
            "categories": cats,
            "mail_sent": bool(row["mail_sent"]),
        })
    path = digests_dir / "index.html"
    render.write_text(path, render.render_index(rows, cfg))
    return path


# --------------------------------------------------------------------------


def run(
    cfg: Config,
    dry_run: bool = False,
    no_mail: bool = False,
    no_llm: bool = False,
    only: Optional[List[str]] = None,
    limit: Optional[int] = None,
    on_event: Optional[Callable[[str, object], None]] = None,
    force_mail: bool = False,
) -> RunResult:
    """Execute une collecte complete.

    no_mail    : ne jamais envoyer (bouton "Collecter" de l'interface)
    force_mail : envoyer meme si la frequence ne le prevoit pas aujourd'hui
    """
    if dry_run:
        return _run(cfg, dry_run, no_mail, no_llm, only, limit, on_event, force_mail)
    with RunLock(cfg.path("paths.data_dir", "data")):
        return _run(cfg, dry_run, no_mail, no_llm, only, limit, on_event, force_mail)


def _run(cfg, dry_run, no_mail, no_llm, only, limit, on_event, force_mail) -> RunResult:
    started = datetime.now()
    t0 = time.monotonic()
    result = RunResult(started_at=started, dry_run=dry_run)

    def emit(kind: str, payload: object = None) -> None:
        if on_event:
            on_event(kind, payload)

    db_path = cfg.path("paths.database", "data/newsbot.db")
    store = Store(db_path, readonly=dry_run)

    try:
        # ---------------- 1. collecte ----------------
        emit("phase", "collecte")
        items, reports = fetch_all(cfg, store, only=only,
                                   on_progress=lambda r: emit("source", r))
        result.reports = reports
        result.n_fetched = len(items)
        emit("fetched", len(items))

        # ---------------- 2. dedup exacte ----------------
        items, n_seen = dedup.drop_already_seen(items, store)
        result.n_already_seen = n_seen

        # ---------------- 3. dedup contre l'historique ----------------
        items, n_hist = dedup.drop_similar_to_history(items, store, cfg)
        result.n_hist_dupes = n_hist
        emit("dedup", {"deja_vus": n_seen, "historique": n_hist, "restants": len(items)})

        # ---------------- 4. scoring ----------------
        emit("phase", "scoring")
        client: Optional[OllamaClient] = None
        if bool(cfg.get("llm.enabled", True)):
            base_url = str(cfg.get("llm.base_url", "http://localhost:11434"))
            if not ensure_server(base_url):
                emit("warning", "Ollama injoignable : scoring lexical et resume extractif")
            client = OllamaClient(
                base_url=str(cfg.get("llm.base_url", "http://localhost:11434")),
                model=str(cfg.get("llm.model", "qwen2.5:7b")),
                embed_model=str(cfg.get("llm.embed_model", "bge-m3")),
                embed_batch_size=int(cfg.get("llm.embed_batch_size", 128)),
                timeout=float(cfg.get("llm.timeout_seconds", 120)),
                keep_alive=str(cfg.get("llm.keep_alive", "10m")),
                temperature=float(cfg.get("llm.temperature", 0.2)),
                num_predict=int(cfg.get("llm.num_predict", 220)),
                num_ctx=int(cfg.get("llm.num_ctx", 4096)),
            )
            missing = client.missing_models()
            if missing:
                emit("warning", f"modeles absents d'Ollama : {', '.join(missing)}")

        scorer = Scorer(cfg, client, store)
        result.embeddings_used = scorer.prepare()
        scorer.score_all(items)

        kept, dropped = scorer.select(items)
        result.n_below_threshold = sum(1 for d in dropped if d.rejected_by.startswith("score"))
        emit("scored", {"retenus": len(kept), "ecartes": len(dropped)})

        # ---------------- 5. quasi-doublons du lot ----------------
        kept, batch_dupes = dedup.collapse_duplicates(kept, cfg, scorer.item_vectors)
        result.n_batch_dupes = len(batch_dupes)
        dropped.extend(batch_dupes)

        # ---------------- 6. quotas ----------------
        if limit:
            kept = sorted(kept, key=lambda i: i.score, reverse=True)[:limit]
            overflow: List[Item] = []
        else:
            kept, overflow = apply_quotas(kept, cfg)
        result.overflow = overflow
        result.dropped = dropped

        # ---------------- 7. resume ----------------
        summarizer = Summarizer(cfg, None if no_llm else client)
        result.llm_used = summarizer.llm_ready
        if kept:
            emit("phase", f"resume de {len(kept)} items "
                          f"({'LLM ' + str(cfg.get('llm.model')) if result.llm_used else 'extractif'})")
            done = {"n": 0}

            def progress(item: Item) -> None:
                done["n"] += 1
                emit("summary", (done["n"], len(kept), item))

            summarizer.summarize_all(kept, progress=progress)
        result.digest_items = kept

        # ---------------- 8. rendu ----------------
        if dry_run:
            result.duration_s = time.monotonic() - t0
            return result

        digests_dir = cfg.path("paths.digests_dir", "data/digests")
        stamp = started.strftime("%Y-%m-%d")
        suffix = started.strftime("%H%M")

        html = render.render_page(kept, cfg, started, reports, result.n_fetched,
                                  result.n_batch_dupes + result.n_hist_dupes)
        html_path = digests_dir / f"{stamp}.html"
        if html_path.exists():  # deuxieme run dans la journee
            html_path = digests_dir / f"{stamp}-{suffix}.html"
        render.write_text(html_path, html)
        result.html_path = html_path

        if bool(cfg.get("digest.write_markdown", True)):
            md = render.render_markdown(kept, cfg, started, reports, result.n_fetched)
            md_path = html_path.with_suffix(".md")
            render.write_text(md_path, md)
            result.md_path = md_path

        # ---------------- 10. persistance ----------------
        # Les items ecartes par les quotas ne sont pas enregistres : ils
        # restent candidats pour le digest du lendemain.
        overflow_ids = {i.id for i in overflow}
        to_persist = [i for i in items if i.id not in overflow_ids]
        store.save_items(to_persist, in_digest_ids={i.id for i in kept})

        result.digest_id = store.save_digest(
            run_date=stamp, items=kept, n_fetched=result.n_fetched,
            html_path=str(html_path),
            md_path=str(result.md_path) if result.md_path else "",
            mail_sent=False,
        )
        result.index_path = build_index(store, cfg, digests_dir)

        # ---------------- 11. mail, selon la frequence ----------------
        # Apres la persistance : le mail agrege relit la base, il doit voir
        # les articles de ce run.
        if no_mail:
            result.mail_message = "non demande (--no-mail)"
        else:
            emit("phase", "envoi du mail" if force_mail else "verification de l'envoi")
            outcome = delivery.deliver(cfg, store, force=force_mail)
            result.mail_sent = outcome.sent
            result.mail_message = outcome.message

        # Le cache de vecteurs grossit d'environ 4 Ko par article (1024
        # flottants). Sans purge il gagnerait ~4 Mo par jour indefiniment ;
        # au-dela de la fenetre de retention il ne sert plus a rien, les
        # articles concernes ne reviennent pas.
        pruned = store.prune_embeddings(int(cfg.get("dedup.embedding_cache_days", 30)))
        if pruned:
            log.info("cache d'embeddings : %d vecteurs perimes supprimes", pruned)

    finally:
        store.close()

    result.duration_s = time.monotonic() - t0
    return result
