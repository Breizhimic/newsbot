"""Deduplication a trois niveaux.

1. Exacte, entre les runs : l'id d'un item est le hash de son URL
   canonique (parametres de tracking retires). Un item deja en base ne
   repasse jamais dans un digest.
2. Quasi-doublon contre l'historique : meme sujet republie sous un titre
   legerement different dans les derniers jours -> similarite de Jaccard
   sur les tokens du titre.
3. Quasi-doublon dans le lot courant : la meme actualite reprise par
   cinq sites. On garde la meilleure occurrence (score, puis source la
   plus fiable) et on note les autres comme reprises.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .config import Config
from .models import Item
from .ollama_client import cosine
from .store import Store
from .textutil import jaccard, tokens

log = logging.getLogger("newsbot.dedup")


def drop_already_seen(items: List[Item], store: Optional[Store]
                      ) -> Tuple[List[Item], int]:
    """Niveau 1 : retire ce qui est deja en base (URL canonique identique)."""
    if store is None or not items:
        return items, 0

    # Dedoublonnage interne au lot d'abord (deux sources, meme URL).
    unique: Dict[str, Item] = {}
    for it in items:
        current = unique.get(it.id)
        if current is None:
            unique[it.id] = it
        else:
            # a URL egale, on prefere l'item au texte le plus fourni
            if len(it.raw_text) > len(current.raw_text):
                unique[it.id] = it
    batch = list(unique.values())

    known = store.known_ids([it.id for it in batch])
    fresh = [it for it in batch if it.id not in known]
    return fresh, len(items) - len(fresh)


def drop_similar_to_history(items: List[Item], store: Optional[Store], cfg: Config
                            ) -> Tuple[List[Item], int]:
    """Niveau 2 : titre trop proche d'un item deja traite recemment."""
    if store is None or not items:
        return items, 0

    lookback = int(cfg.get("dedup.lookback_days", 10))
    threshold = float(cfg.get("dedup.history_jaccard", 0.85))

    history = store.recent_fingerprints(lookback)
    if not history:
        return items, 0

    hist_tokens = [(hid, tokens(title)) for hid, title, _url in history]
    hist_tokens = [(hid, tk) for hid, tk in hist_tokens if len(tk) >= 3]
    if not hist_tokens:
        return items, 0

    kept: List[Item] = []
    removed = 0
    for it in items:
        tk = tokens(it.title)
        if len(tk) < 3:
            kept.append(it)
            continue
        duplicate = False
        for _hid, htk in hist_tokens:
            if jaccard(tk, htk) >= threshold:
                duplicate = True
                break
        if duplicate:
            removed += 1
            log.debug("doublon historique : %s", it.title[:70])
        else:
            kept.append(it)
    return kept, removed


def _quality(item: Item, source_weights: Dict[str, float]) -> Tuple[float, float, int]:
    """Cle de tri pour choisir le representant d'un groupe de doublons."""
    return (
        item.score,
        source_weights.get(item.source_id, 0.0),
        len(item.raw_text),
    )


def collapse_duplicates(
    items: List[Item],
    cfg: Config,
    vectors: Optional[Dict[str, Sequence[float]]] = None,
) -> Tuple[List[Item], List[Item]]:
    """Niveau 3 : regroupe les reprises d'une meme actu dans le lot courant.

    Renvoie (representants, doublons_ecartes).
    """
    if len(items) < 2:
        return items, []

    # Seuils distincts selon que les deux articles viennent ou non du meme
    # site. Mesure faite sur ~170 articles reels vectorises avec bge-m3 :
    #   - deux articles DIFFERENTS d'un MEME site sur un meme sujet
    #     ("What Putter..." / "What Driver Every Player Is Using") montent
    #     jusqu'a 0.88 de cosinus et 0.80 de Jaccard : un site ne republie
    #     pas deux fois la meme actu, donc a forte similarite ce sont des
    #     articles distincts qu'il ne faut PAS fusionner.
    #   - deux articles de sites DIFFERENTS au-dessus de 0.84 sont en
    #     pratique la meme actu reprise, y compris entre langues
    #     (McIlroy Predicts LIV Departures / Le DP World Tour grand gagnant).
    same_jac = float(cfg.get("dedup.same_source_jaccard", 0.88))
    cross_jac = float(cfg.get("dedup.cross_source_jaccard", 0.75))
    cross_emb = float(cfg.get("dedup.cross_source_embedding", 0.84))
    source_weights = {s.id: s.weight for s in cfg.sources}

    # Du meilleur au moins bon : le premier arrive devient le representant.
    ordered = sorted(items, key=lambda i: _quality(i, source_weights), reverse=True)

    token_cache: Dict[str, Set[str]] = {it.id: tokens(it.title) for it in ordered}

    representatives: List[Item] = []
    duplicates: List[Item] = []

    for item in ordered:
        tk = token_cache[item.id]
        vec = (vectors or {}).get(item.id)
        matched: Optional[Item] = None

        for rep in representatives:
            same_source = rep.source_id == item.source_id
            jac = jaccard(tk, token_cache[rep.id]) if len(tk) >= 3 else 0.0

            if same_source:
                # Meme site : seul un titre quasi identique compte comme
                # doublon. L'URL exacte est deja traitee en amont.
                if jac >= same_jac:
                    matched = rep
                    break
                continue

            if jac >= cross_jac:
                matched = rep
                break
            if vec is not None:
                rep_vec = (vectors or {}).get(rep.id)
                if rep_vec is not None and cosine(vec, rep_vec) >= cross_emb:
                    matched = rep
                    break

        if matched is None:
            representatives.append(item)
        else:
            item.rejected_by = f"reprise de [{matched.source_name}]"
            duplicates.append(item)
            log.debug("reprise : %s  ==  %s", item.title[:55], matched.title[:55])

    representatives.sort(key=lambda i: i.score, reverse=True)
    return representatives, duplicates
