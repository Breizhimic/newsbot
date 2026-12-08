"""Planificateur : une seule tache Windows, lancee toutes les 15 minutes.

Chaque passage decide ce qui est du, a partir des reglages courants :
  - la collecte du jour, une fois l'heure reglee atteinte ;
  - l'envoi du mail, que la collecte declenche selon la frequence ;
  - le bilan hebdomadaire, le jour prevu, apres la collecte.

Pourquoi ne pas simplement programmer la tache a l'heure d'envoi ? Parce
que l'heure se regle depuis l'iPhone : il faudrait reecrire la tache
Windows a chaque changement. Ici la tache ne bouge jamais, seul le reglage
change.

Rattrapage : on raisonne en "creneau". Avant l'heure reglee, le creneau
du est celui d'hier ; apres, celui d'aujourd'hui. Si le PC etait eteint a
20:00, le premier passage du lendemain matin rattrape la collecte manquee
au lieu d'attendre le soir.
Un passage sans rien a faire dure moins d'une seconde.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import List, Optional

from . import delivery
from .config import Config
from .runlock import RunLocked, read_lock
from .store import Store

log = logging.getLogger("newsbot.scheduler")

MAX_ATTEMPTS_PER_DAY = 3


def _last_collect(store: Store) -> Optional[str]:
    value = store.kv_get("scheduler.last_collect")
    if value:
        return value
    # Premier passage apres installation : on reprend la date du dernier
    # digest quotidien, pour ne pas relancer une collecte deja faite par
    # l'ancienne tache planifiee.
    for row in store.history(limit=10):
        run_date = str(row["run_date"])
        if not run_date.startswith("semaine-"):
            return run_date[:10]
    return None


def tick(cfg: Config, now: Optional[datetime] = None, dry_run: bool = False) -> List[str]:
    """Execute ce qui est du. Renvoie la liste des decisions, pour le journal."""
    now = now or datetime.now()
    s = delivery.load_settings(cfg)
    slot = datetime.combine(now.date(), s.hour)
    slot_day = now.date() if now >= slot else now.date() - timedelta(days=1)
    today = slot_day.isoformat()   # date du creneau a honorer
    data_dir = cfg.path("paths.data_dir", "data")
    db_path = cfg.path("paths.database", "data/newsbot.db")
    notes: List[str] = []

    store = Store(db_path)
    try:
        if not dry_run:
            store.kv_set("scheduler.last_tick", now.isoformat(timespec="seconds"))
        last = _last_collect(store)
        attempts_key = f"scheduler.attempts.{today}"
        attempts = int(store.kv_get(attempts_key, "0") or 0)
    finally:
        store.close()

    collect_due = last is None or last < today
    if not collect_due:
        notes.append(f"collecte : rien a faire (creneau {today} deja traite, heure {s.hour:%H:%M})")
    elif read_lock(data_dir):
        notes.append("collecte : une collecte est deja en cours")
        collect_due = False
    elif attempts >= MAX_ATTEMPTS_PER_DAY:
        notes.append(f"collecte : abandon apres {attempts} echecs aujourd'hui")
        collect_due = False

    if collect_due:
        if dry_run:
            notes.append("collecte : DUE (dry-run, non executee)")
        else:
            from .pipeline import run as run_pipeline

            store = Store(db_path)
            store.kv_set(attempts_key, str(attempts + 1))
            store.close()
            try:
                result = run_pipeline(cfg)
            except RunLocked as exc:
                notes.append(f"collecte : {exc}")
            except Exception as exc:  # retentee au passage suivant
                log.exception("collecte planifiee en echec")
                notes.append(f"collecte : ECHEC {type(exc).__name__}: {exc}")
            else:
                store = Store(db_path)
                try:
                    store.kv_set("scheduler.last_collect", today)
                    store.kv_set("scheduler.last_result", json.dumps({
                        "at": now.isoformat(timespec="seconds"),
                        "items": len(result.digest_items),
                        "fetched": result.n_fetched,
                        "sources_ok": result.sources_ok,
                        "sources": len(result.reports),
                        "mail_sent": result.mail_sent,
                        "mail": result.mail_message,
                        "duration_s": round(result.duration_s, 1),
                    }, ensure_ascii=False))
                finally:
                    store.close()
                last = today
                notes.append(f"collecte (creneau {today}) : {len(result.digest_items)} articles, "
                             f"mail : {result.mail_message}")

    # --- bilan hebdomadaire ---
    store = Store(db_path)
    try:
        recap_done = store.kv_get("scheduler.last_recap") == today
    finally:
        store.close()
    recap_due = (s.recap_active and slot_day.weekday() == s.weekday
                 and last == today and not recap_done)
    if recap_due:
        if dry_run:
            notes.append("bilan hebdomadaire : DU (dry-run, non execute)")
        else:
            from .weekly import run_weekly

            try:
                r = run_weekly(cfg)
                notes.append(f"bilan hebdomadaire : {len(r.items)} articles, {r.mail_message}")
            except Exception as exc:
                log.exception("bilan hebdomadaire en echec")
                notes.append(f"bilan hebdomadaire : ECHEC {exc}")
            finally:
                store = Store(db_path)
                store.kv_set("scheduler.last_recap", today)
                store.close()

    for note in notes:
        log.info("tick : %s", note)
    return notes
