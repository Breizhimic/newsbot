"""Bilan hebdomadaire et renvoi d'un digest deja genere.

Ces deux operations ne collectent rien et n'appellent pas le LLM : elles
relisent les items deja retenus et resumes en base, puis les remettent en
page. Un bilan coute donc moins d'une seconde.

Le bilan ne reprend pas les digests bout a bout : il garde les meilleurs
items de chaque categorie sur la periode, ce qui donne une retrospective
lisible plutot qu'une archive.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Tuple

from . import mailer, render
from .config import Config
from .models import Item, item_from_row
from .quotas import apply_quotas
from .store import Store

log = logging.getLogger("newsbot.weekly")

MOIS = render.MOIS_FR


@dataclass
class WeeklyResult:
    items: List[Item] = field(default_factory=list)
    n_candidates: int = 0
    n_daily_digests: int = 0
    period_start: Optional[datetime] = None
    period_end: Optional[datetime] = None
    html_path: Optional[Path] = None
    md_path: Optional[Path] = None
    digest_id: int = -1
    mail_sent: bool = False
    mail_message: str = ""
    dry_run: bool = False

    @property
    def title(self) -> str:
        if not self.period_start or not self.period_end:
            return "Bilan de la semaine"
        a, b = self.period_start, self.period_end
        if a.month == b.month:
            return f"Bilan de la semaine — {a.day} au {b.day} {MOIS[b.month - 1]}"
        return (f"Bilan de la semaine — {a.day} {MOIS[a.month - 1]} "
                f"au {b.day} {MOIS[b.month - 1]}")


def select_weekly(cfg: Config, rows: List) -> List[Item]:
    items = [item_from_row(r) for r in rows]
    selected, _ = apply_quotas(
        items, cfg,
        total=int(cfg.get("weekly.max_items_total", 25)),
        per_category=int(cfg.get("weekly.max_items_per_category", 6)),
        per_source=int(cfg.get("weekly.max_items_per_source", 2)),
    )
    return selected


def run_weekly(cfg: Config, dry_run: bool = False, no_mail: bool = False) -> WeeklyResult:
    days = int(cfg.get("weekly.lookback_days", 7))
    now = datetime.now()
    result = WeeklyResult(dry_run=dry_run,
                          period_start=now - timedelta(days=days - 1),
                          period_end=now)

    store = Store(cfg.path("paths.database", "data/newsbot.db"), readonly=dry_run)
    try:
        rows = [r for r in store.digest_items_since(days)
                if r["category"] in cfg.categories_by_id]
        result.n_candidates = len(rows)
        result.n_daily_digests = len([d for d in store.history(limit=days * 3)
                                      if not str(d["run_date"]).startswith("semaine-")])
        result.items = select_weekly(cfg, rows)

        if dry_run or not result.items:
            if not result.items:
                result.mail_message = "aucun item sur la periode"
            return result

        digests_dir = cfg.path("paths.digests_dir", "data/digests")
        stamp = now.strftime("%Y-%m-%d")

        html = render.render_page(result.items, cfg, now, (), result.n_candidates,
                                  0, title=result.title)
        html_path = digests_dir / f"semaine-{stamp}.html"
        render.write_text(html_path, html)
        result.html_path = html_path

        if bool(cfg.get("digest.write_markdown", True)):
            md = render.render_markdown(result.items, cfg, now, (),
                                        result.n_candidates, title=result.title)
            md_path = html_path.with_suffix(".md")
            render.write_text(md_path, md)
            result.md_path = md_path

        subject = str(cfg.get("weekly.subject", "Bilan de la semaine — {n} items")).format(
            n=len(result.items), date=now.strftime("%d/%m/%Y"))
        if bool(cfg.get("mail.enabled", True)) and not no_mail:
            ok, msg = mailer.send(
                cfg, subject,
                render.render_email(result.items, cfg, now, (),
                                    result.n_candidates, title=result.title),
                render.render_email_text(result.items, cfg, now, title=result.title),
                attachment_name=html_path.name,
            )
            result.mail_sent = ok
            result.mail_message = msg
        else:
            result.mail_message = "desactive"

        result.digest_id = store.save_digest(
            run_date=f"semaine-{stamp}", items=result.items,
            n_fetched=result.n_candidates, html_path=str(html_path),
            md_path=str(result.md_path) if result.md_path else "",
            mail_sent=result.mail_sent)
        if result.mail_sent:
            store.log_mail("weekly", subject, result.mail_message.replace("envoye a ", ""),
                           result.items,
                           period_start=result.period_start.date().isoformat(),
                           period_end=now.date().isoformat())
    finally:
        store.close()
    return result


def resend_last(cfg: Config) -> Tuple[bool, str, int]:
    """Renvoie par mail le dernier digest genere, sans rien recollecter.

    Journalise comme "resend" : un renvoi ne compte pas comme un envoi pour
    le calcul de la frequence, et ne retire aucun article du prochain mail.
    """
    store = Store(cfg.path("paths.database", "data/newsbot.db"))
    try:
        digest, rows = store.last_digest_items()
        if digest is None or not rows:
            return False, "aucun digest en base", 0

        items = [item_from_row(r) for r in rows]
        try:
            when = datetime.fromisoformat(digest["created_at"]).astimezone()
        except (TypeError, ValueError):
            when = datetime.now()

        if str(digest["run_date"] or "").startswith("semaine-"):
            title = "Bilan de la semaine"
            subject = f"Bilan de la semaine — {len(items)} items"
        else:
            title = str(cfg.get("digest.title", "Veille du {date}")).format(
                date=when.strftime("%d/%m/%Y"))
            subject = str(cfg.get("mail.subject", "Veille du {date} — {n} items")).format(
                date=when.strftime("%d/%m/%Y"), n=len(items))

        ok, msg = mailer.send(
            cfg, subject,
            render.render_email(items, cfg, when, (), digest["n_fetched"] or 0, title=title),
            render.render_email_text(items, cfg, when, title=title),
        )
        if ok:
            store.log_mail("resend", subject, msg.replace("envoye a ", ""), items,
                           period_start=when.date().isoformat(),
                           period_end=when.date().isoformat())
        return ok, msg, len(items)
    finally:
        store.close()
