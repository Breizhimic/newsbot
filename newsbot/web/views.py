"""Pages HTML de l'interface, rendues cote serveur.

Rendu serveur plutot qu'application JavaScript : chaque page s'affiche
immediatement sur l'iPhone, sans etape de chargement, et le JavaScript se
limite aux interactions (filtres, reglages, suivi des taches).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from html import escape
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .. import delivery
from ..config import Config

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]

FREQ_LABELS = {
    "daily": ("Quotidien", "Un mail chaque jour"),
    "every_2_days": ("1 jour sur 2", "Les meilleurs articles des deux derniers jours"),
    "every_3_days": ("1 jour sur 3", "Les meilleurs articles des trois derniers jours"),
    "weekly": ("Hebdomadaire", "Un seul mail par semaine, le jour choisi"),
    "never": ("Jamais", "Consultation dans l'application uniquement"),
}

ICONS = {
    "day": '<path d="M4 5h13v14H6a2 2 0 0 1-2-2V5z"/><path d="M17 9h3v8a2 2 0 0 1-2 2h-1"/>'
           '<path d="M7.5 9h6M7.5 12.5h6M7.5 16h3.5"/>',
    "history": '<rect x="3.5" y="5" width="17" height="15" rx="2.5"/>'
               '<path d="M3.5 10h17M8 3v4M16 3v4"/>',
    "sources": '<circle cx="5.5" cy="18.5" r="1.4" fill="currentColor" stroke="none"/>'
               '<path d="M4.5 11.5a8 8 0 0 1 8 8"/><path d="M4.5 4.5a15 15 0 0 1 15 15"/>',
    "settings": '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/>'
                '<circle cx="15" cy="7" r="2.2"/><circle cx="9" cy="17" r="2.2"/>',
}

TABS = [("day", "/", "Aujourd'hui"), ("history", "/historique", "Historique"),
        ("sources", "/sources", "Sources"), ("settings", "/reglages", "Réglages")]


def e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


# Fragments avec guillemets echappes : Python 3.11 interdit l'antislash dans
# les expressions d'une f-string, on les sort donc en constantes.
CURRENT_PAGE = ' aria-current="page"'
MAIL_BADGE = '<span class="mail" title="Envoyé par mail">✉︎</span>'
SCORE_FORMAT = ' data-format="score"'


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------


def to_local(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).astimezone()
    except (TypeError, ValueError):
        return None


def day_label(d: date, today: Optional[date] = None, capital: bool = True) -> str:
    today = today or date.today()
    if d == today:
        text = "aujourd'hui"
    elif d == today - timedelta(days=1):
        text = "hier"
    else:
        text = f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]}"
        if d.year != today.year:
            text += f" {d.year}"
    return text[:1].upper() + text[1:] if capital else text


def full_day(d: date) -> str:
    return f"{JOURS[d.weekday()].capitalize()} {d.day} {MOIS[d.month - 1]}"


def time_label(iso: Optional[str], ref: Optional[date] = None) -> str:
    dt = to_local(iso)
    if not dt:
        return ""
    if ref and dt.date() == ref:
        return dt.strftime("%H:%M")
    return f"{dt.day} {MOIS[dt.month - 1][:4].rstrip('.')}. {dt:%H:%M}"


# --------------------------------------------------------------------------
# Gabarit
# --------------------------------------------------------------------------


def layout(title: str, body: str, tab: str, page: str, version: str,
           public_url: str = "") -> str:
    tabs = "".join(
        f'<a class="tab" href="{href}"{CURRENT_PAGE if key == tab else ""}>'
        f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS[key]}</svg>'
        f"<span>{label}</span></a>"
        for key, href, label in TABS
    )
    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{e(title)} · Veille</title>
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Veille">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="theme-color" content="#f2f2f7" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)">
<meta name="format-detection" content="telephone=no">
<meta name="referrer" content="no-referrer">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icon-180.png">
<link rel="icon" type="image/png" href="/icon-192.png">
<link rel="stylesheet" href="/app.css?v={version}">
</head>
<body data-page="{e(page)}" class="filter-all">
<main class="wrap">
{body}
</main>
<div id="toast" class="toast" role="status" aria-live="polite"></div>
<nav class="tabbar" aria-label="Navigation">{tabs}</nav>
<script src="/app.js?v={version}" defer></script>
</body>
</html>"""


def error_page(message: str, version: str) -> str:
    body = (f'<header class="top"><div><h1>Oups</h1></div></header>'
            f'<div class="empty"><strong>Quelque chose a échoué</strong>{e(message)}</div>')
    return layout("Erreur", body, "", "error", version)


# --------------------------------------------------------------------------
# Morceaux reutilises
# --------------------------------------------------------------------------


def _cat_class(cid: str) -> str:
    return "cat-" + "".join(ch for ch in cid if ch.isalnum() or ch in "_-")


def card(row: Any, ref: Optional[date], lead_ids: set, show_tag: str = "") -> str:
    keys = row.keys()
    mailed = "mailed" in keys and row["mailed"]
    lead_attr = " data-lead" if row["id"] in lead_ids and not show_tag else ""
    when = time_label(row["published_at"], ref)
    tag = f'<span class="tag">{e(show_tag)}</span>' if show_tag else ""
    summary = row["summary_fr"] or ""
    return (
        f'<a class="card {_cat_class(row["category"])}" href="{e(row["url"])}" '
        f'target="_blank" rel="noopener noreferrer"{lead_attr}>'
        f"{tag}"
        f'<div class="meta"><span class="src">{e(row["source_name"])}</span>'
        f'{f"<span>{e(when)}</span>" if when else ""}'
        f'{MAIL_BADGE if mailed else ""}</div>'
        f"<h3>{e(row['title'])}</h3>"
        f"{f'<p>{e(summary)}</p>' if summary else ''}"
        "</a>"
    )


def job_box(job: Dict[str, Any]) -> str:
    running = "1" if job.get("running") else "0"
    hidden = "" if (job.get("running") or job.get("finished")) else " hidden"
    return (f'<div id="job" class="job" data-running="{running}"{hidden}>'
            '<div class="job-line"><span class="spinner"></span>'
            f'<span class="job-text">{e(job.get("label", ""))}</span></div>'
            f'<div class="job-log">{e(chr(10).join(job.get("lines") or []))}</div></div>')


# --------------------------------------------------------------------------
# Page d'un jour (et accueil)
# --------------------------------------------------------------------------


def day_page(cfg: Config, digest: Any, rows: Sequence[Any], prev_id: Optional[int],
             next_id: Optional[int], version: str, status: str = "",
             is_home: bool = False) -> str:
    created = to_local(digest["created_at"]) if digest else None
    ref = created.date() if created else date.today()
    weekly = bool(digest) and str(digest["run_date"]).startswith("semaine-")
    cats = cfg.all_categories_by_id

    if digest is None:
        body = ('<header class="top"><div><div class="eyebrow">Veille</div>'
                "<h1>Aujourd'hui</h1></div></header>" + status +
                '<div class="empty"><strong>Aucun digest pour l\'instant</strong>'
                "La première collecte aura lieu à l'heure réglée, ou lance-la depuis ici.</div>")
        return layout("Aujourd'hui", body, "day", "day", version)

    if weekly:
        heading = "Bilan de la semaine"
        eyebrow = f"Semaine du {full_day(ref - timedelta(days=6)).lower()}"
    else:
        heading = day_label(ref) if is_home else full_day(ref)
        eyebrow = "Veille" if is_home else ("Aujourd'hui" if ref == date.today() else "Digest")
    subtitle = f"{len(rows)} article{'s' if len(rows) != 1 else ''}"
    if digest["n_fetched"] and not weekly:
        subtitle += f" retenus sur {digest['n_fetched']}"

    nav = ""
    if not is_home:
        prev_html = (f'<a href="/jour/{prev_id}" aria-label="Jour précédent">‹</a>'
                     if prev_id else '<span aria-hidden="true">‹</span>')
        next_html = (f'<a href="/jour/{next_id}" aria-label="Jour suivant">›</a>'
                     if next_id else '<span aria-hidden="true">›</span>')
        nav = f'<div class="daynav">{prev_html}{next_html}</div>'
    elif prev_id:
        nav = f'<div class="daynav"><a href="/jour/{prev_id}" aria-label="Jour précédent">‹</a></div>'

    parts = [f'<header class="top"><div><div class="eyebrow">{e(eyebrow)}</div>'
             f"<h1>{e(heading)}</h1><div class=\"sub\">{e(subtitle)}</div></div>{nav}</header>",
             status]

    if not rows:
        parts.append('<div class="empty"><strong>Aucun article retenu</strong>'
                     "Rien n'a dépassé le seuil de pertinence ce jour-là.</div>")
        return layout(heading, "".join(parts), "day" if is_home else "history", "day", version)

    grouped: Dict[str, List[Any]] = {}
    for row in rows:
        grouped.setdefault(row["category"], []).append(row)
    order = [c.id for c in cfg.all_categories if c.id in grouped]
    order += [cid for cid in grouped if cid not in order]

    # --- a la une : les mieux notes, une categorie differente chacun ---
    ranked = sorted(rows, key=lambda r: r["score"] or 0, reverse=True)
    lead: List[Any] = []
    seen_cats: set = set()
    for row in ranked:
        if row["category"] not in seen_cats:
            lead.append(row)
            seen_cats.add(row["category"])
        if len(lead) == 3:
            break
    lead_ids = {r["id"] for r in lead}

    chips = ['<button class="chip" data-filter="all" aria-pressed="true">Tout'
             f'<span class="n">{len(rows)}</span></button>']
    for cid in order:
        cat = cats.get(cid)
        label = f"{cat.emoji} {cat.label.split(' - ')[0].split(' — ')[0]}" if cat else cid
        chips.append(f'<button class="chip" data-filter="{e(cid)}" aria-pressed="false">'
                     f'{e(label)}<span class="n">{len(grouped[cid])}</span></button>')
    parts.append(f'<div class="chips" role="toolbar" aria-label="Filtrer">{"".join(chips)}</div>')

    if len(rows) > 4:
        lead_cards = "".join(
            card(r, ref, lead_ids,
                 show_tag=(f"{cats[r['category']].emoji} {cats[r['category']].label}"
                           if r["category"] in cats else r["category"]))
            for r in lead)
        parts.append('<section class="section lead" data-cat-section="lead">'
                     '<div class="section-head"><h2>À la une</h2></div>'
                     f"{lead_cards}</section>")
    else:
        lead_ids = set()

    for cid in order:
        cat = cats.get(cid)
        items = grouped[cid]
        all_lead = " data-all-lead" if all(r["id"] in lead_ids for r in items) else ""
        title = f"{cat.emoji} {cat.label}" if cat else cid
        cards = "".join(card(r, ref, lead_ids) for r in items)
        parts.append(
            f'<section class="section" data-cat-section="{e(cid)}"{all_lead}>'
            f'<div class="section-head"><h2>{e(title)}</h2>'
            f'<span class="count">{len(items)}</span></div>{cards}</section>')

    mailed = any(("mailed" in r.keys() and r["mailed"]) for r in rows)
    foot = "Articles marqués ✉︎ : déjà envoyés par mail." if mailed else ""
    if foot:
        parts.append(f'<p class="foot">{foot}</p>')
    return layout(heading, "".join(parts), "day" if is_home else "history", "day", version)


def status_card(cfg: Config, next_send: str, last_result: Optional[Dict[str, Any]],
                last_tick: Optional[str], job: Dict[str, Any]) -> str:
    s = delivery.load_settings(cfg)
    freq_label = FREQ_LABELS.get(s.frequency, ("", ""))[0]
    lines = []
    if last_result:
        at = to_local(last_result.get("at"))
        when = f"{day_label(at.date(), capital=False)} à {at:%H:%M}" if at else "?"
        line = f"Dernière collecte {when} · {last_result.get('items', 0)} articles"
        if isinstance(last_result.get("sources"), int):
            line += f" · {last_result.get('sources_ok')}/{last_result['sources']} sources"
        lines.append(line)
    tick = to_local(last_tick)
    if tick is None:
        lines.append("Planificateur pas encore passé")
    elif datetime.now().astimezone() - tick > timedelta(minutes=40):
        lines.append(f"⚠︎ Planificateur silencieux depuis {day_label(tick.date(), capital=False)} "
                     f"à {tick:%H:%M} (PC en veille ?)")
    sub = "".join(f'<div class="status-sub">{e(line)}</div>' for line in lines)
    return (
        '<section class="status">'
        f'<div class="status-main">{e(next_send)}</div>'
        f'<div class="status-sub">{e(freq_label)} · collecte chaque jour à {s.hour:%H:%M}</div>'
        '<div class="status-row">'
        f"<div>{sub}</div>"
        '<button class="btn" data-action="collect" '
        'data-confirm="Lancer une collecte maintenant ? (3 à 5 min, sans envoi de mail)">'
        "Collecter</button></div>"
        f"{job_box(job)}</section>"
    )


# --------------------------------------------------------------------------
# Historique
# --------------------------------------------------------------------------


def _parse_counts(raw: Optional[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for part in (raw or "").split(","):
        if ":" in part:
            k, v = part.rsplit(":", 1)
            try:
                out[k] = int(v)
            except ValueError:
                pass
    return out


def history_page(cfg: Config, digests: Sequence[Any], mails: Sequence[Any],
                 counts7: Dict[str, int], version: str) -> str:
    cats = cfg.all_categories_by_id
    parts = ['<header class="top"><div><h1>Historique</h1>'
             f'<div class="sub">{len(digests)} digest{"s" if len(digests) != 1 else ""}</div>'
             "</div></header>"]

    if counts7:
        top = max(counts7.values()) or 1
        total = sum(counts7.values())
        bars = []
        for cat in cfg.all_categories:
            n = counts7.get(cat.id, 0)
            if not n:
                continue
            bars.append(
                f'<div class="bar {_cat_class(cat.id)}"><div class="bar-label">'
                f"<span>{e(cat.emoji)} {e(cat.label)}</span><span>{n}</span></div>"
                f'<div class="bar-track"><div class="bar-fill" style="--w:{round(100 * n / top)}%">'
                "</div></div></div>")
        parts.append('<div class="group-title">7 derniers jours</div>'
                     f'<div class="group"><div class="bars">{"".join(bars)}</div></div>'
                     f'<p class="group-note">{total} articles retenus sur la semaine.</p>')

    today = date.today()
    current_month = None
    rows_html: List[str] = []

    def flush() -> None:
        if rows_html:
            parts.append(f'<div class="group">{"".join(rows_html)}</div>')
            rows_html.clear()

    for d in digests:
        created = to_local(d["created_at"])
        if not created:
            continue
        month = (created.year, created.month)
        if month != current_month:
            flush()
            label = f"{MOIS[created.month - 1].capitalize()} {created.year}"
            parts.append(f'<div class="group-title">{e(label)}</div>')
            current_month = month
        counts = _parse_counts(d["cat_counts"])
        weekly = str(d["run_date"]).startswith("semaine-")
        title = ("Bilan de la semaine · " + day_label(created.date(), today, capital=False)
                 if weekly else day_label(created.date(), today))
        sub = f"{d['n_items']} articles"
        if d["mail_sent"]:
            sub += " · envoyé par mail"
        dots = "".join(
            f'<i class="{_cat_class(cid)}" style="flex:{n}"></i>'
            for cid, n in sorted(counts.items(),
                                 key=lambda kv: cats[kv[0]].order if kv[0] in cats else 99))
        rows_html.append(
            f'<a class="row" href="/jour/{d["id"]}"><div class="row-main">'
            f'<div class="row-title">{"📊 " if weekly else ""}{e(title)}</div>'
            f'<div class="row-sub">{e(sub)}</div>'
            f'<div class="dots">{dots}</div></div><span class="chev"></span></a>')
    flush()

    if not digests:
        parts.append('<div class="empty"><strong>Pas encore d\'historique</strong>'
                     "Les digests apparaîtront ici jour après jour.</div>")

    if mails:
        kinds = {"digest": "Digest", "weekly": "Bilan", "resend": "Renvoi", "test": "Test"}
        items = []
        for m in mails[:12]:
            sent = to_local(m["sent_at"])
            when = f"{day_label(sent.date(), today)} à {sent:%H:%M}" if sent else ""
            items.append(
                '<div class="row"><div class="row-main">'
                f'<div class="row-title">{e(kinds.get(m["kind"], m["kind"]))} · {m["n_items"]} articles</div>'
                f'<div class="row-sub">{e(when)}</div></div></div>')
        parts.append('<div class="group-title">Derniers mails</div>'
                     f'<div class="group">{"".join(items)}</div>')

    return layout("Historique", "".join(parts), "history", "history", version)


# --------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------

TYPE_LABELS = {"rss": "RSS", "reddit": "Reddit", "arxiv": "arXiv"}


def sources_page(cfg: Config, health: Dict[str, Any], version: str) -> str:
    active = len(cfg.enabled_sources)
    parts = ['<header class="top"><div><h1>Sources</h1>'
             f'<div class="sub">{active} actives sur {len(cfg.sources)}</div></div></header>']

    by_cat: Dict[str, List[Any]] = {}
    for src in cfg.sources:
        by_cat.setdefault(src.category, []).append(src)

    for cat in cfg.all_categories:
        srcs = by_cat.get(cat.id, [])
        if not srcs:
            continue
        note = "" if cat.enabled else " · catégorie désactivée"
        parts.append(f'<div class="group-title">{e(cat.emoji)} {e(cat.label)}{e(note)}</div>')
        rows = []
        for src in sorted(srcs, key=lambda s: (not s.enabled, s.name.lower())):
            h = health.get(src.id)
            if h is None:
                dot, sub = "none", f"{TYPE_LABELS.get(src.type, src.type)} · jamais interrogée"
            elif h["consecutive_errors"] >= 3:
                dot = "bad"
                sub = f"{TYPE_LABELS.get(src.type, src.type)} · {h['consecutive_errors']} échecs : {h['last_error'] or ''}"
            elif h["consecutive_errors"] > 0:
                dot = "warn"
                sub = f"{TYPE_LABELS.get(src.type, src.type)} · échec au dernier passage"
            else:
                dot = "ok"
                sub = f"{TYPE_LABELS.get(src.type, src.type)} · {h['last_n_items']} articles au dernier passage"
            if not src.enabled:
                dot = "none"
            checked = " checked" if src.enabled else ""
            rows.append(
                f'<div class="row{"" if src.enabled else " off"}">'
                f'<span class="health {dot if dot != "ok" else ""}"></span>'
                f'<div class="row-main"><div class="row-title">{e(src.name)}</div>'
                f'<div class="row-sub">{e(sub)}</div></div>'
                f'<label class="switch"><input type="checkbox" data-source="{e(src.id)}"{checked} '
                f'aria-label="Activer {e(src.name)}"><span></span></label></div>')
        parts.append(f'<div class="group">{"".join(rows)}</div>')

    parts.append('<p class="group-note">Pour ajouter une source : config/sources.yaml. '
                 "Un point orange ou rouge signale un flux qui ne répond plus.</p>")
    return layout("Sources", "".join(parts), "sources", "sources", version)


# --------------------------------------------------------------------------
# Reglages
# --------------------------------------------------------------------------


def _slider(id_: str, label: str, value: Any, lo: Any, hi: Any, step: Any,
            fmt: str = "", ends: Tuple[str, str] = ("", ""), cls: str = "") -> str:
    shown = f"{float(value):.2f}".replace(".", ",") if fmt == "score" else str(value)
    ends_html = (f'<div class="slider-ends"><span>{e(ends[0])}</span><span>{e(ends[1])}</span></div>'
                 if any(ends) else "")
    return (f'<label class="slider" for="{id_}"><div class="slider-head"><span>{e(label)}</span>'
            f'<output id="{id_}_out">{e(shown)}</output></div>'
            f'<input type="range" id="{id_}" class="{cls}" min="{lo}" max="{hi}" step="{step}" '
            f'value="{value}"{SCORE_FORMAT if fmt == "score" else ""}>{ends_html}</label>')


def settings_page(cfg: Config, next_send: str, job: Dict[str, Any], version: str,
                  user: str = "") -> str:
    s = delivery.load_settings(cfg)
    wd = delivery.WEEKDAYS[s.weekday]
    day_names = [d.capitalize() for d in JOURS]

    freq_rows = []
    for key, (label, hint) in FREQ_LABELS.items():
        checked = " checked" if key == s.frequency else ""
        freq_rows.append(
            f'<label class="row choice"><input type="radio" name="frequency" value="{key}"{checked}>'
            f'<div class="row-main"><div class="row-title">{e(label)}</div>'
            f'<div class="row-sub">{e(hint)}</div></div><span class="check">✓</span></label>')

    options = "".join(f'<option value="{delivery.WEEKDAYS[i]}"{" selected" if delivery.WEEKDAYS[i] == wd else ""}>'
                      f"{day_names[i]}</option>" for i in range(7))

    cat_cards = []
    for cat in cfg.all_categories:
        checked = " checked" if cat.enabled else ""
        cat_cards.append(
            f'<div class="group catcard{"" if cat.enabled else " off"}" data-cat="{e(cat.id)}">'
            f'<div class="row"><div class="row-main"><div class="row-title">{e(cat.emoji)} {e(cat.label)}</div></div>'
            f'<label class="switch"><input type="checkbox" class="cat-enabled"{checked} '
            f'aria-label="Activer {e(cat.label)}"><span></span></label></div>'
            + _slider(f"max_{cat.id}", "Articles maximum", cfg.max_items_for(cat.id), 1, 30, 1,
                      cls="cat-max")
            + _slider(f"score_{cat.id}", "Sélectivité", round(cfg.min_score_for(cat.id), 2),
                      0.30, 0.75, 0.01, fmt="score", ends=("Plus d'articles", "Plus strict"),
                      cls="cat-score")
            + "</div>")

    recap_checked = " checked" if s.weekly_recap else ""
    body = f"""
<header class="top"><div><h1>Réglages</h1>
<div class="sub" id="next-send">{e(next_send)}</div></div></header>

<form id="settings" onsubmit="return false">

<div class="group-title">Fréquence des mails</div>
<div class="group">{"".join(freq_rows)}</div>
<p class="group-note">La collecte a lieu chaque jour : tout reste consultable ici. Chaque mail reprend les meilleurs articles depuis le précédent, rien n'est perdu entre deux envois.</p>

<div class="group-title">Horaire</div>
<div class="group">
  <label class="row" for="hour"><div class="row-main"><div class="row-title">Heure</div>
    <div class="row-sub">Collecte quotidienne et envoi les jours prévus</div></div>
    <input type="time" id="hour" step="900" value="{s.hour:%H:%M}"></label>
  <label class="row" data-hide-for="weekly never"><div class="row-main"><div class="row-title">Bilan de la semaine</div>
    <div class="row-sub">Un mail récapitulatif chaque <span data-weekday-label>{JOURS[s.weekday]}</span></div></div>
    <span class="switch"><input type="checkbox" id="weekly_recap"{recap_checked} aria-label="Bilan de la semaine"><span></span></span></label>
  <label class="row" for="weekday" data-hide-for="never"><div class="row-main"><div class="row-title">
    <span data-show-for="weekly">Jour d'envoi</span><span data-hide-for="weekly">Jour du bilan</span></div></div>
    <select id="weekday">{options}</select></label>
</div>

<div class="group-title">Quantité</div>
<div class="group">
  {_slider("total", "Articles par mail (maximum)", int(cfg.get("digest.max_items_total", 40)), 5, 100, 5)}
  {_slider("per_source", "Articles par source (maximum)", int(cfg.get("digest.max_items_per_source", 3)), 1, 10, 1)}
  <div data-hide-for="weekly never">{_slider("weekly_total", "Articles dans le bilan", int(cfg.get("weekly.max_items_total", 25)), 5, 60, 5)}</div>
</div>
<p class="group-note">Le plafond par source garde de la variété : sans lui, une source prolifique occupe toute une catégorie.</p>

<div class="group-title">Catégories</div>
<div class="group">
  {_slider("cat_all", "Régler toutes les catégories à", int(cfg.get("digest.max_items_per_category", 10)), 1, 30, 1)}
</div>
<p class="group-note">Sélectivité : plus stricte, moins d'articles mais mieux ciblés.</p>
<div style="margin-top:12px">{"".join(cat_cards)}</div>

</form>

<div class="group-title">Actions</div>
<div class="group">
  <div class="row"><div class="row-main"><div class="row-title">Collecter maintenant</div>
    <div class="row-sub">3 à 5 min, sans envoi de mail</div></div>
    <button class="btn" data-action="collect">Lancer</button></div>
  <div class="row"><div class="row-main"><div class="row-title">Envoyer le mail maintenant</div>
    <div class="row-sub">Les articles pas encore envoyés</div></div>
    <button class="btn" data-action="send" data-confirm="Envoyer maintenant les articles pas encore envoyés ?">Envoyer</button></div>
  <div style="padding:0 16px 12px">{job_box(job)}</div>
</div>

<div class="group-title">Avancé</div>
<div class="group">
  <div class="row"><div class="row-main"><div class="row-title">Valeurs par défaut</div>
    <div class="row-sub">Oublie les réglages faits ici</div></div>
    <button class="btn danger" id="reset" type="button">Rétablir</button></div>
</div>
<p class="foot">Mots-clés et profils de chaque catégorie : config/interests.yaml{f"<br>Connecté via Tailscale : {e(user)}" if user else ""}</p>

<div class="savebar" id="savebar" hidden><button class="btn primary" id="save" type="button">Enregistrer</button></div>
"""
    return layout("Réglages", body, "settings", "settings", version)
