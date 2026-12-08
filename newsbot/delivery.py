"""Frequence d'envoi et composition des mails.

La collecte tourne tous les jours (une page par jour dans l'interface).
L'envoi est decouple : quotidien, un jour sur deux, sur trois, hebdomadaire
ou jamais. Un mail contient les meilleurs articles collectes depuis le
dernier mail, sous les quotas regles dans l'interface — rien n'est perdu
entre deux envois, et rien n'est envoye deux fois.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import List, Optional, Tuple

from . import mailer, render
from .config import Config
from .models import Item, item_from_row
from .quotas import apply_quotas
from .store import Store

log = logging.getLogger("newsbot.delivery")

# id -> (libelle, intervalle en jours ; None = pas d'envoi)
FREQUENCIES = {
    "daily": ("Quotidien", 1),
    "every_2_days": ("1 jour sur 2", 2),
    "every_3_days": ("1 jour sur 3", 3),
    "weekly": ("Hebdomadaire", 7),
    "never": ("Jamais (web seul)", None),
}

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAYS_FR = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
           "août", "septembre", "octobre", "novembre", "décembre"]


@dataclass
class DeliverySettings:
    frequency: str = "daily"
    hour: dtime = dtime(20, 0)
    weekday: int = 6
    weekly_recap: bool = True
    mail_enabled: bool = True

    @property
    def interval_days(self) -> Optional[int]:
        return FREQUENCIES.get(self.frequency, FREQUENCIES["daily"])[1]

    @property
    def sends_mail(self) -> bool:
        return self.mail_enabled and self.interval_days is not None

    @property
    def recap_active(self) -> bool:
        # Un bilan hebdomadaire ferait doublon avec un envoi deja hebdomadaire.
        return self.sends_mail and self.weekly_recap and self.frequency != "weekly"


def parse_hour(raw: object, default: dtime = dtime(20, 0)) -> dtime:
    try:
        hh, mm = str(raw).strip().split(":")[:2]
        return dtime(max(0, min(23, int(hh))), max(0, min(59, int(mm))))
    except (ValueError, TypeError):
        return default


def load_settings(cfg: Config) -> DeliverySettings:
    freq = str(cfg.get("delivery.frequency", "daily"))
    if freq not in FREQUENCIES:
        freq = "daily"
    day = str(cfg.get("delivery.weekday", "sunday")).lower()
    return DeliverySettings(
        frequency=freq,
        hour=parse_hour(cfg.get("delivery.hour", "20:00")),
        weekday=WEEKDAYS.index(day) if day in WEEKDAYS else 6,
        weekly_recap=bool(cfg.get("delivery.weekly_recap", True)),
        mail_enabled=bool(cfg.get("mail.enabled", True)),
    )


def _local(dt_iso: str) -> datetime:
    return datetime.fromisoformat(dt_iso).astimezone()


def _day_label(d: date, today: date) -> str:
    if d == today:
        return "aujourd'hui"
    if d == today + timedelta(days=1):
        return "demain"
    return f"{WEEKDAYS_FR[d.weekday()]} {d.day} {MOIS_FR[d.month - 1]}"


# --------------------------------------------------------------------------
# Decision : faut-il envoyer maintenant ?
# --------------------------------------------------------------------------


def mail_due(cfg: Config, store: Store, now: Optional[datetime] = None) -> Tuple[bool, str]:
    s = load_settings(cfg)
    now = now or datetime.now()
    today = now.date()

    if not s.mail_enabled:
        return False, "mail desactive dans settings.yaml"
    if s.interval_days is None:
        return False, "frequence : jamais (web seul)"

    last = store.last_mail(("digest",))
    last_day = _local(last["sent_at"]).date() if last else None
    if last_day == today:
        return False, "deja envoye aujourd'hui"

    if s.frequency == "weekly":
        if today.weekday() != s.weekday:
            return False, f"envoi hebdomadaire le {WEEKDAYS_FR[s.weekday]}"
        return True, "jour d'envoi hebdomadaire"

    if last_day is None:
        return True, "premier envoi"
    elapsed = (today - last_day).days
    if elapsed >= s.interval_days:
        return True, f"{elapsed} jour(s) depuis le dernier envoi"
    return False, f"prochain envoi dans {s.interval_days - elapsed} jour(s)"


def next_send(cfg: Config, store: Store, now: Optional[datetime] = None) -> Optional[datetime]:
    """Date du prochain envoi prevu, pour l'affichage."""
    s = load_settings(cfg)
    now = now or datetime.now()
    if not s.sends_mail:
        return None

    last = store.last_mail(("digest",))
    last_day = _local(last["sent_at"]).date() if last else None

    for offset in range(0, 15):
        day = now.date() + timedelta(days=offset)
        when = datetime.combine(day, s.hour)
        if when < now - timedelta(minutes=14) and offset == 0:
            # Heure du jour passee : le planificateur ne rattrapera que si la
            # collecte du jour n'a pas encore eu lieu.
            if store.kv_get("scheduler.last_collect") == day.isoformat():
                continue
        if last_day == day:
            continue
        if s.frequency == "weekly":
            if day.weekday() == s.weekday:
                return when
            continue
        if last_day is None or (day - last_day).days >= s.interval_days:
            return max(when, now) if offset == 0 else when
    return None


def describe(cfg: Config, store: Store, now: Optional[datetime] = None) -> str:
    """Phrase courte pour l'interface : "Prochain envoi : demain a 20:00"."""
    s = load_settings(cfg)
    now = now or datetime.now()
    if not s.mail_enabled:
        return "Envoi par mail désactivé"
    if s.interval_days is None:
        return "Aucun envoi par mail (consultation ici uniquement)"
    nxt = next_send(cfg, store, now)
    if nxt is None:
        return "Aucun envoi prévu"
    return f"Prochain envoi : {_day_label(nxt.date(), now.date())} à {nxt:%H:%M}"


# --------------------------------------------------------------------------
# Composition et envoi
# --------------------------------------------------------------------------


@dataclass
class MailOutcome:
    sent: bool = False
    message: str = ""
    items: List[Item] = field(default_factory=list)
    subject: str = ""


def _period_title(start: date, end: date) -> str:
    if start >= end:
        return f"Veille du {WEEKDAYS_FR[end.weekday()]} {end.day} {MOIS_FR[end.month - 1]}"
    if start.month == end.month:
        return f"Veille du {start.day} au {end.day} {MOIS_FR[end.month - 1]}"
    return (f"Veille du {start.day} {MOIS_FR[start.month - 1]} "
            f"au {end.day} {MOIS_FR[end.month - 1]}")


def compose(cfg: Config, store: Store, now: Optional[datetime] = None
            ) -> Tuple[List[Item], date, date]:
    """Meilleurs articles collectes depuis le dernier mail, sous quotas."""
    now = now or datetime.now()
    s = load_settings(cfg)
    last = store.last_mail(("digest",))
    if last:
        since = last["sent_at"]
    else:
        days = s.interval_days or 1
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    rows = store.unmailed_digest_items(since)
    items = [item_from_row(r) for r in rows]
    selected, _ = apply_quotas(items, cfg)

    starts = [_local(r["digest_created_at"]).date() for r in rows
              if r["id"] in {i.id for i in selected}]
    start = min(starts) if starts else now.date()
    return selected, start, now.date()


def deliver(cfg: Config, store: Store, force: bool = False,
            now: Optional[datetime] = None) -> MailOutcome:
    """Envoie le mail si la frequence le prevoit (ou si force). Ne leve jamais."""
    now = now or datetime.now()
    if not force:
        due, why = mail_due(cfg, store, now)
        if not due:
            return MailOutcome(message=f"pas d'envoi : {why}")
    elif not bool(cfg.get("mail.enabled", True)):
        return MailOutcome(message="mail desactive dans settings.yaml")

    items, start, end = compose(cfg, store, now)
    min_items = int(cfg.get("digest.min_items_to_send", 3))
    if not items:
        return MailOutcome(message="rien de nouveau depuis le dernier envoi")
    if len(items) < min_items and not force:
        return MailOutcome(
            items=items,
            message=f"reporte : {len(items)} article(s) < minimum de {min_items}")

    title = _period_title(start, end)
    subject = str(cfg.get("mail.subject", "Veille du {date} — {n} items")).format(
        date=end.strftime("%d/%m/%Y"), n=len(items))
    if start < end:
        subject = f"{title} — {len(items)} articles"

    ok, msg = mailer.send(
        cfg, subject,
        render.render_email(items, cfg, now, (), len(items), title=title),
        render.render_email_text(items, cfg, now, title=title),
    )
    if ok:
        recipient = msg.replace("envoye a ", "")
        store.log_mail("digest", subject, recipient, items,
                       period_start=start.isoformat(), period_end=end.isoformat())
    return MailOutcome(sent=ok, message=msg, items=items, subject=subject)
