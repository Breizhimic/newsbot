"""Selection finale d'items sous quotas.

Partage par trois usages : le digest quotidien, le mail agrege (qui peut
couvrir plusieurs jours) et le bilan hebdomadaire. Les trois appliquent la
meme logique, seuls les plafonds changent.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .config import Config
from .models import Item


def apply_quotas(
    items: List[Item],
    cfg: Config,
    total: Optional[int] = None,
    per_category: Optional[int] = None,
    per_source: Optional[int] = None,
) -> Tuple[List[Item], List[Item]]:
    """Renvoie (retenus, ecartes).

    Ordre des plafonds : par source, puis par categorie, puis global.
      - total        : defaut digest.max_items_total
      - per_category : plafond supplementaire ; le quota propre a chaque
                       categorie (interface ou interests.yaml) s'applique
                       toujours, on garde le plus petit des deux
      - per_source   : idem, combine au plafond propre a chaque source

    Le plafond global se fait en tourniquet entre categories : une
    categorie bavarde ne peut pas faire disparaitre le golf du digest.
    """
    total_cap = int(total if total is not None else cfg.get("digest.max_items_total", 40))

    by_cat: Dict[str, List[Item]] = {}
    for it in items:
        by_cat.setdefault(it.category, []).append(it)

    overflow: List[Item] = []

    # --- plafond par source ---
    # Sans lui, une source a fort volume et a vocabulaire dense rafle la
    # categorie entiere : les preprints arXiv saturent les mots-cles ET
    # collent au profil semantique, si bien qu'ils occupaient 10 des 12
    # places de "Tech & IA" et evinçaient Hacker News ou Ars Technica.
    for cid, rows in by_cat.items():
        rows.sort(key=lambda i: i.score, reverse=True)
        used: Dict[str, int] = {}
        keep_rows: List[Item] = []
        for item in rows:
            cap = cfg.max_per_source(item.source_id)
            if per_source is not None:
                cap = min(cap, int(per_source))
            n = used.get(item.source_id, 0)
            if n >= cap:
                item.rejected_by = f"plafond source ({cap})"
                overflow.append(item)
                continue
            used[item.source_id] = n + 1
            keep_rows.append(item)
        by_cat[cid] = keep_rows

    # --- plafond par categorie ---
    for cid, rows in by_cat.items():
        cap = cfg.max_items_for(cid)
        if per_category is not None:
            cap = min(cap, int(per_category))
        if len(rows) > cap:
            for item in rows[cap:]:
                item.rejected_by = f"plafond categorie ({cap})"
            overflow.extend(rows[cap:])
            by_cat[cid] = rows[:cap]

    # --- plafond global, en tourniquet ---
    order = [c.id for c in cfg.all_categories or cfg.categories if c.id in by_cat]
    order += [cid for cid in by_cat if cid not in order]

    selected: List[Item] = []
    rank = 0
    while len(selected) < total_cap:
        added = False
        for cid in order:
            rows = by_cat[cid]
            if rank < len(rows):
                selected.append(rows[rank])
                added = True
                if len(selected) >= total_cap:
                    break
        if not added:
            break
        rank += 1

    chosen = {i.id for i in selected}
    for rows in by_cat.values():
        for item in rows:
            if item.id not in chosen:
                item.rejected_by = item.rejected_by or f"plafond global ({total_cap})"
                overflow.append(item)

    selected.sort(key=lambda i: i.score, reverse=True)
    return selected, overflow
