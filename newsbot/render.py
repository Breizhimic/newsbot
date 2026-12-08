"""Rendu du digest : page HTML locale, HTML e-mail, Markdown, index d'historique.

Deux rendus HTML distincts, volontairement :
  - la page locale utilise une feuille de styles moderne (clair/sombre) ;
  - la version e-mail est en tableaux avec styles *inline*, parce que Gmail
    et Outlook retirent ou ignorent une partie des regles CSS d'en-tete.
"""

from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

from .config import Category, Config
from .models import FetchReport, Item

MOIS_FR = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet",
           "aout", "septembre", "octobre", "novembre", "decembre"]


def date_longue(d: datetime) -> str:
    return f"{d.day} {MOIS_FR[d.month - 1]} {d.year}"


def e(text: str | None) -> str:
    return html.escape(text or "", quote=True)


def group_by_category(items: Sequence[Item], cfg: Config
                      ) -> List[Tuple[Category, List[Item]]]:
    """Regroupe les items par categorie, dans l'ordre defini par interests.yaml.

    Renvoie une liste de couples plutot qu'un dict : Category est une
    dataclass mutable, donc non hashable, et l'ordre compte ici.
    """
    buckets: Dict[str, List[Item]] = {}
    for it in items:
        buckets.setdefault(it.category, []).append(it)

    grouped: List[Tuple[Category, List[Item]]] = []
    # all_categories : une categorie desactivee depuis l'interface doit
    # garder son libelle dans les digests passes.
    for cat in (cfg.all_categories or cfg.categories):
        rows = buckets.pop(cat.id, [])
        if rows:
            rows.sort(key=lambda i: i.score, reverse=True)
            grouped.append((cat, rows))
    # categorie orpheline (id retire d'interests.yaml apres coup)
    for leftover, rows in buckets.items():
        grouped.append((Category(id=leftover, label=leftover), rows))
    return grouped


# ==========================================================================
# Page HTML locale
# ==========================================================================

PAGE_CSS = """
:root{
  --bg:#f6f7f9; --card:#ffffff; --ink:#14171a; --muted:#5b6570;
  --line:#e3e7ec; --accent:#2b6cb0; --chip:#eef2f7; --shadow:0 1px 2px rgba(16,24,40,.06);
}
@media (prefers-color-scheme:dark){
  :root{
    --bg:#14171b; --card:#1c2026; --ink:#e8ecef; --muted:#98a3ae;
    --line:#2a3038; --accent:#7fb3e8; --chip:#252b33; --shadow:none;
  }
}
*{box-sizing:border-box}
body{margin:0;padding:0;background:var(--bg);color:var(--ink);
  font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;}
.wrap{max-width:760px;margin:0 auto;padding:32px 20px 64px}
header{margin-bottom:28px;padding-bottom:20px;border-bottom:2px solid var(--line)}
h1{margin:0 0 6px;font-size:27px;letter-spacing:-.02em}
.sub{color:var(--muted);font-size:14px}
h2{margin:36px 0 14px;font-size:19px;display:flex;align-items:baseline;gap:9px;
  padding-bottom:8px;border-bottom:1px solid var(--line)}
h2 .count{font-size:13px;font-weight:400;color:var(--muted);margin-left:auto}
article{background:var(--card);border:1px solid var(--line);border-radius:10px;
  padding:15px 17px;margin-bottom:11px;box-shadow:var(--shadow)}
article h3{margin:0 0 7px;font-size:16.5px;line-height:1.4;font-weight:600}
article h3 a{color:var(--ink);text-decoration:none}
article h3 a:hover{color:var(--accent);text-decoration:underline}
.meta{font-size:12.5px;color:var(--muted);margin-bottom:9px;
  display:flex;flex-wrap:wrap;gap:7px;align-items:center}
.chip{background:var(--chip);border-radius:20px;padding:2px 9px;font-size:11.5px}
.score{font-variant-numeric:tabular-nums}
.summary{margin:0;font-size:14.7px;color:var(--ink);opacity:.92}
.tag-extr{color:#b7791f}
footer{margin-top:46px;padding-top:18px;border-top:1px solid var(--line);
  font-size:12.5px;color:var(--muted)}
footer details{margin-top:10px}
footer summary{cursor:pointer}
footer li{margin:3px 0}
.empty{background:var(--card);border:1px dashed var(--line);border-radius:10px;
  padding:26px;text-align:center;color:var(--muted)}
a.back{color:var(--accent);text-decoration:none;font-size:13px}
"""


def _score_chip(item: Item) -> str:
    return f'<span class="chip score">{item.score * 100:.0f}%</span>'


def render_page(items: Sequence[Item], cfg: Config, run_dt: datetime,
                reports: Sequence[FetchReport] = (), n_fetched: int = 0,
                n_dupes: int = 0, title: str = "") -> str:
    grouped = group_by_category(items, cfg)
    title = title or str(cfg.get("digest.title", "Veille du {date}")).format(
        date=run_dt.strftime("%d/%m/%Y"))

    parts: List[str] = [
        "<!doctype html><html lang=\"fr\"><head><meta charset=\"utf-8\">",
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{e(title)}</title><style>{PAGE_CSS}</style></head><body><div class=\"wrap\">",
        "<header>",
        f"<h1>{e(title)}</h1>",
        f'<div class="sub">{len(items)} items retenus sur {n_fetched} collectes '
        f"&middot; {len(grouped)} categories &middot; genere le "
        f"{date_longue(run_dt)} a {run_dt.strftime('%H:%M')}</div>",
        '<div class="sub" style="margin-top:8px"><a class="back" href="index.html">'
        "&larr; historique des digests</a></div>",
        "</header>",
    ]

    if not items:
        parts.append('<div class="empty">Aucun item ne depasse le seuil de '
                     "pertinence aujourd'hui.</div>")

    for cat, rows in grouped:
        parts.append(
            f"<h2>{e(cat.emoji)} {e(cat.label)}"
            f'<span class="count">{len(rows)} item{"s" if len(rows) > 1 else ""}</span></h2>'
        )
        for it in rows:
            meta = [f'<span class="chip">{e(it.source_name)}</span>']
            if it.published_at:
                meta.append(f"<span>{e(it.published_label())}</span>")
            meta.append(_score_chip(it))
            if it.summary_method == "extractive":
                meta.append('<span class="tag-extr" title="resume sans LLM">extrait</span>')
            parts.append(
                "<article>"
                f'<h3><a href="{e(it.url)}" target="_blank" rel="noopener">{e(it.title)}</a></h3>'
                f'<div class="meta">{"".join(meta)}</div>'
                f'<p class="summary">{e(it.summary_fr)}</p>'
                "</article>"
            )

    failed = [r for r in reports if not r.ok]
    parts.append("<footer>")
    parts.append(
        f"{n_fetched} items collectes &middot; {n_dupes} doublons ecartes &middot; "
        f"{len(reports) - len(failed)}/{len(reports)} sources OK"
    )
    if failed:
        parts.append("<details><summary>{} source(s) en erreur</summary><ul>".format(len(failed)))
        for r in failed:
            parts.append(f"<li><strong>{e(r.source_name)}</strong> &mdash; {e(r.error)}</li>")
        parts.append("</ul></details>")
    parts.append("</footer></div></body></html>")
    return "\n".join(parts)


# ==========================================================================
# HTML e-mail (styles inline, tableaux)
# ==========================================================================

_INK = "#14171a"
_MUTED = "#6b7580"
_LINE = "#e3e7ec"
_ACCENT = "#1f5f9e"


def render_email(items: Sequence[Item], cfg: Config, run_dt: datetime,
                 reports: Sequence[FetchReport] = (), n_fetched: int = 0,
                 title: str = "") -> str:
    grouped = group_by_category(items, cfg)
    title = title or str(cfg.get("digest.title", "Veille du {date}")).format(
        date=run_dt.strftime("%d/%m/%Y"))
    failed = [r for r in reports if not r.ok]

    font = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif")
    rows: List[str] = []

    rows.append(
        f'<tr><td style="padding:0 0 18px;border-bottom:2px solid {_LINE};">'
        f'<div style="font:700 24px/1.3 {font};color:{_INK};">{e(title)}</div>'
        f'<div style="font:400 13px/1.5 {font};color:{_MUTED};padding-top:5px;">'
        f"{len(items)} items retenus sur {n_fetched} collectes &middot; "
        f"{len(grouped)} categories</div></td></tr>"
    )

    if not items:
        rows.append(
            f'<tr><td style="padding:26px 0;font:400 15px/1.5 {font};color:{_MUTED};'
            'text-align:center;">Aucun item ne depasse le seuil de pertinence '
            "aujourd'hui.</td></tr>"
        )

    for cat, cat_items in grouped:
        rows.append(
            f'<tr><td style="padding:26px 0 10px;">'
            f'<div style="font:700 17px/1.3 {font};color:{_INK};'
            f'border-bottom:1px solid {_LINE};padding-bottom:7px;">'
            f"{e(cat.emoji)} {e(cat.label)} "
            f'<span style="font-weight:400;font-size:13px;color:{_MUTED};">'
            f"({len(cat_items)})</span></div></td></tr>"
        )
        for it in cat_items:
            meta_bits = [e(it.source_name)]
            if it.published_at:
                meta_bits.append(e(it.published_label()))
            meta_bits.append(f"{it.score * 100:.0f}%")
            rows.append(
                f'<tr><td style="padding:0 0 12px;">'
                f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
                f'width="100%" style="background:#ffffff;border:1px solid {_LINE};'
                'border-radius:8px;"><tr><td style="padding:13px 15px;">'
                f'<div style="font:600 16px/1.4 {font};margin-bottom:6px;">'
                f'<a href="{e(it.url)}" style="color:{_INK};text-decoration:none;">'
                f"{e(it.title)}</a></div>"
                f'<div style="font:400 12px/1.4 {font};color:{_MUTED};margin-bottom:7px;">'
                f"{' &middot; '.join(meta_bits)}</div>"
                f'<div style="font:400 14.5px/1.55 {font};color:#2c3238;">'
                f"{e(it.summary_fr)}</div>"
                "</td></tr></table></td></tr>"
            )

    footer = (f"{n_fetched} items collectes &middot; "
              f"{len(reports) - len(failed)}/{len(reports)} sources OK")
    if failed:
        footer += f" &middot; {len(failed)} en erreur"
    rows.append(
        f'<tr><td style="padding:24px 0 0;border-top:1px solid {_LINE};'
        f'font:400 12px/1.5 {font};color:{_MUTED};">{footer}<br>'
        "Genere localement par NewsBot &middot; Ollama + RSS, aucun service externe."
        "</td></tr>"
    )

    return (
        '<!doctype html><html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{e(title)}</title></head>"
        '<body style="margin:0;padding:0;background:#f6f7f9;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        'style="background:#f6f7f9;"><tr><td align="center" style="padding:24px 12px;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="640" '
        'style="max-width:640px;width:100%;">'
        + "".join(rows) +
        "</table></td></tr></table></body></html>"
    )


def render_email_text(items: Sequence[Item], cfg: Config, run_dt: datetime,
                      title: str = "") -> str:
    """Version texte brut, pour les clients qui n'affichent pas le HTML."""
    grouped = group_by_category(items, cfg)
    lines = [title or str(cfg.get("digest.title", "Veille du {date}")).format(
        date=run_dt.strftime("%d/%m/%Y")), "=" * 50, ""]
    for cat, rows in grouped:
        lines.append(f"{cat.label.upper()} ({len(rows)})")
        lines.append("-" * 50)
        for it in rows:
            lines.append(f"* {it.title}")
            lines.append(f"  {it.source_name} - {it.score * 100:.0f}%")
            lines.append(f"  {it.summary_fr}")
            lines.append(f"  {it.url}")
            lines.append("")
        lines.append("")
    return "\n".join(lines)


# ==========================================================================
# Markdown
# ==========================================================================


def render_markdown(items: Sequence[Item], cfg: Config, run_dt: datetime,
                    reports: Sequence[FetchReport] = (), n_fetched: int = 0,
                    title: str = "") -> str:
    grouped = group_by_category(items, cfg)
    title = title or str(cfg.get("digest.title", "Veille du {date}")).format(
        date=run_dt.strftime("%d/%m/%Y"))
    out = [f"# {title}", "",
           f"*{len(items)} items retenus sur {n_fetched} collectes, "
           f"genere le {date_longue(run_dt)} a {run_dt.strftime('%H:%M')}*", ""]

    if not items:
        out.append("_Aucun item ne depasse le seuil de pertinence aujourd'hui._")

    for cat, rows in grouped:
        out.append(f"## {cat.emoji} {cat.label} ({len(rows)})")
        out.append("")
        for it in rows:
            out.append(f"### [{it.title}]({it.url})")
            meta = [it.source_name]
            if it.published_at:
                meta.append(it.published_label())
            meta.append(f"score {it.score * 100:.0f}%")
            if it.summary_method == "extractive":
                meta.append("resume extractif")
            out.append(f"`{' | '.join(meta)}`")
            out.append("")
            out.append(it.summary_fr)
            out.append("")

    failed = [r for r in reports if not r.ok]
    out.append("---")
    out.append(f"*{len(reports) - len(failed)}/{len(reports)} sources OK*")
    if failed:
        out.append("")
        out.append("<details><summary>Sources en erreur</summary>")
        out.append("")
        for r in failed:
            out.append(f"- **{r.source_name}** : {r.error}")
        out.append("")
        out.append("</details>")
    return "\n".join(out)


# ==========================================================================
# Index d'historique
# ==========================================================================


def render_index(rows: Iterable[Dict[str, object]], cfg: Config) -> str:
    """Page listant tous les digests generes, du plus recent au plus ancien."""
    items_html: List[str] = []
    for row in rows:
        fname = str(row.get("file", ""))
        label = str(row.get("label", fname))
        n = row.get("n_items", "")
        cats = str(row.get("categories", ""))
        mail = " &middot; envoye par mail" if row.get("mail_sent") else ""
        items_html.append(
            "<article>"
            f'<h3><a href="{e(fname)}">{e(label)}</a></h3>'
            f'<div class="meta"><span class="chip">{e(str(n))} items</span>'
            f"<span>{e(cats)}</span><span>{mail}</span></div>"
            "</article>"
        )

    body = "".join(items_html) or (
        '<div class="empty">Aucun digest pour l\'instant.</div>')
    return (
        '<!doctype html><html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>NewsBot &mdash; historique</title><style>{PAGE_CSS}</style></head>"
        '<body><div class="wrap"><header><h1>Historique des digests</h1>'
        f'<div class="sub">{len(items_html)} digest(s) archive(s)</div></header>'
        f"{body}</div></body></html>"
    )


def write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path
