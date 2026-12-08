"""Scoring de pertinence, 100% local.

Quatre composantes combinees, ponderees dans settings.yaml :

  embedding : similarite cosinus entre le vecteur de l'article et le
              vecteur moyen des phrases 'profile' de la categorie (bge-m3
              via Ollama). C'est le filtre semantique : il attrape un
              article pertinent meme s'il n'emploie aucun de tes mots-cles.
  keywords  : somme ponderee des termes 'boost' presents dans le texte,
              ramenee dans [0,1]. Filtre lexical, precis et explicable.
  source    : confiance accordee a la source (weight dans sources.yaml).
  freshness : decroissance exponentielle avec l'age de l'article.

Les termes 'exclude' sont eliminatoires : un article qui en contient un
ne peut pas etre retenu dans cette categorie, quel que soit son score.

Si Ollama est indisponible, la composante embedding est retiree et les
autres poids sont renormalises : le systeme continue de fonctionner.
"""

from __future__ import annotations

import logging
import math
from typing import Dict, List, Optional, Sequence, Tuple

from .config import Category, Config
from .models import Item
from .ollama_client import OllamaClient, cosine, mean_vector
from .store import Store
from .textutil import normalize, truncate

log = logging.getLogger("newsbot.score")

# Texte soumis a l'embedding : titre + debut du resume.
EMBED_TEXT_CHARS = 420


class Scorer:
    def __init__(self, cfg: Config, client: Optional[OllamaClient] = None,
                 store: Optional[Store] = None):
        self.cfg = cfg
        self.client = client
        self.store = store
        self.profiles: Dict[str, List[float]] = {}
        self.use_embeddings = False
        # vecteurs des items du dernier lot score, reutilises par la dedup
        self.item_vectors: Dict[str, List[float]] = {}

    # ------------------------------------------------------------------
    # Profils de categories
    # ------------------------------------------------------------------

    def prepare(self) -> bool:
        """Calcule (ou relit du cache) le vecteur moyen de chaque categorie."""
        if self.client is None or not self.client.available:
            log.info("Embeddings desactives : scoring lexical uniquement.")
            self.use_embeddings = False
            return False

        model = self.client.embed_model
        all_sentences: List[str] = []
        index: Dict[str, Tuple[int, int]] = {}
        for cat in self.cfg.categories:
            start = len(all_sentences)
            all_sentences.extend(cat.profile)
            index[cat.id] = (start, len(all_sentences))

        vectors = self._embed_cached(all_sentences, model)

        ok = 0
        for cat in self.cfg.categories:
            start, end = index[cat.id]
            vecs = [v for v in vectors[start:end] if v]
            mean = mean_vector(vecs)
            if mean:
                self.profiles[cat.id] = mean
                ok += 1
            else:
                log.warning("Profil d'embedding indisponible pour '%s'", cat.id)

        self.use_embeddings = ok > 0
        if not self.use_embeddings:
            log.warning("Aucun profil vectorise : repli sur le scoring lexical.")
        return self.use_embeddings

    def _embed_cached(self, texts: Sequence[str], model: str) -> List[Optional[List[float]]]:
        """Vectorise en ne rappelant Ollama que pour ce qui manque au cache."""
        if not texts:
            return []
        keys = [Store.embed_key(model, t) for t in texts]

        cached: Dict[str, List[float]] = {}
        if self.store is not None:
            cached = self.store.get_embeddings(keys)

        todo_idx = [i for i, k in enumerate(keys) if k not in cached]
        if todo_idx and self.client is not None:
            fresh = self.client.embed([texts[i] for i in todo_idx])
            to_persist: List[Tuple[str, List[float]]] = []
            for slot, vec in zip(todo_idx, fresh):
                if vec:
                    cached[keys[slot]] = vec
                    to_persist.append((keys[slot], vec))
            if self.store is not None and to_persist:
                self.store.put_embeddings(model, to_persist)

        return [cached.get(k) for k in keys]

    # ------------------------------------------------------------------
    # Composantes
    # ------------------------------------------------------------------

    @staticmethod
    def keyword_score(norm_text: str, cat: Category,
                      tau: float = 3.0) -> Tuple[float, List[str]]:
        """Somme des poids des termes 'boost' presents, saturee dans [0,1].

        On utilise 1 - exp(-total/tau) plutot qu'un simple ratio : le
        premier mot-cle fort doit deja peser lourd (un titre "Mizuno
        devoile un nouveau putter" ne contient qu'un terme, mais il est
        decisif), tandis que les suivants apportent de moins en moins.
        Avec tau=3 : total=2.5 -> 0.57, total=5 -> 0.81, total=10 -> 0.96.
        """
        if not cat.boost_norm or not norm_text:
            return 0.0, []
        total = 0.0
        hits: List[str] = []
        for term, weight in cat.boost_norm:
            if term and term in norm_text:
                total += weight
                hits.append(term)
        if not hits:
            return 0.0, []
        return 1.0 - math.exp(-total / max(tau, 0.1)), hits

    @staticmethod
    def excluded_by(norm_text: str, cat: Category) -> str:
        for term, original in cat.exclude_norm:
            if term and term in norm_text:
                return original
        return ""

    def freshness_score(self, item: Item) -> float:
        if item.published_at is None:
            return 0.5  # date inconnue : ni bonus ni malus
        max_age_h = float(self.cfg.get("fetch.max_age_days", 2)) * 24.0
        tau = max(max_age_h / 2.0, 1.0)
        return math.exp(-item.age_hours / tau)

    # ------------------------------------------------------------------
    # Scoring d'un lot
    # ------------------------------------------------------------------

    @staticmethod
    def _choose_category(item: Item, evaluated: Dict[str, Dict[str, float]],
                         margin: float) -> Tuple[str, Dict[str, float]]:
        """Choisit la categorie finale de l'item.

        La categorie declaree par la source garde la main par defaut. Une
        categorie etrangere ne l'emporte que si elle est mieux placee
        *semantiquement* (embedding strictement superieur) ET qu'elle prend
        une marge nette sur le score total.

        Sans cette double condition, un simple mot generique suffit a faire
        deriver un article : "Pinehurst annonce la date d'ouverture de son
        nouveau parcours" basculait dans 'jeux video' parce que "annonce"
        y vaut 3.0. L'embedding, lui, ne s'y trompe pas.
        """
        home = evaluated.get(item.home_category)

        if home is None:
            # Categorie d'origine exclue par mot-cle : on autorise la
            # migration, mais seulement vers une categorie que l'embedding
            # soutient reellement.
            viable = {k: v for k, v in evaluated.items() if v["embedding"] >= 0.25}
            pool = viable or evaluated
            cid = max(pool, key=lambda k: pool[k]["total"])
            return cid, pool[cid]

        eligible = [
            (cid, sc) for cid, sc in evaluated.items()
            if cid != item.home_category
            and sc["embedding"] > home["embedding"]
            and sc["total"] >= home["total"] + margin
        ]
        if not eligible:
            return item.home_category, home
        return max(eligible, key=lambda t: t[1]["total"])

    def score_all(self, items: List[Item]) -> List[Item]:
        """Remplit category / score / score_parts / rejected_by pour chaque item."""
        if not items:
            return items

        weights = dict(self.cfg.get("scoring.weights", {}) or {})
        w_emb = float(weights.get("embedding", 0.45))
        w_kw = float(weights.get("keywords", 0.35))
        w_src = float(weights.get("source", 0.10))
        w_fresh = float(weights.get("freshness", 0.10))

        if not self.use_embeddings:
            # On redistribue le poids de l'embedding sur les autres composantes.
            rest = w_kw + w_src + w_fresh
            if rest > 0:
                factor = 1.0 / rest
                w_kw, w_src, w_fresh = w_kw * factor, w_src * factor, w_fresh * factor
            w_emb = 0.0

        floor = float(self.cfg.get("scoring.embedding_floor", 0.42))
        ceiling = float(self.cfg.get("scoring.embedding_ceiling", 0.60))
        tau = float(self.cfg.get("scoring.keyword_saturation", 3.0))
        span = max(ceiling - floor, 1e-6)
        cross = bool(self.cfg.get("scoring.cross_category", True))
        home_bonus = float(self.cfg.get("scoring.home_category_bonus", 0.05))
        margin = float(self.cfg.get("scoring.cross_category_margin", 0.05))

        # --- vecteurs des items (une seule passe, cache inclus) ---
        item_vectors: List[Optional[List[float]]] = [None] * len(items)
        if self.use_embeddings and self.client is not None:
            texts = [truncate(it.text_for_analysis, EMBED_TEXT_CHARS, "") for it in items]
            item_vectors = self._embed_cached(texts, self.client.embed_model)
            # conserves pour la detection de quasi-doublons, qui evite ainsi
            # de recalculer les memes vecteurs
            self.item_vectors = {
                it.id: vec for it, vec in zip(items, item_vectors) if vec
            }

        source_weights = {s.id: s.weight for s in self.cfg.sources}
        cats_by_id = self.cfg.categories_by_id

        for idx, item in enumerate(items):
            norm_text = normalize(item.text_for_analysis)
            fresh = self.freshness_score(item)
            src_w = float(source_weights.get(item.source_id, 0.6))
            vec = item_vectors[idx]

            candidates = self.cfg.categories if cross else [cats_by_id.get(item.home_category)]
            evaluated: Dict[str, Dict[str, float]] = {}
            exclusions: Dict[str, str] = {}

            for cat in candidates:
                if cat is None:
                    continue
                blocked = self.excluded_by(norm_text, cat)
                if blocked:
                    exclusions[cat.id] = blocked
                    continue

                kw, _hits = self.keyword_score(norm_text, cat, tau)

                emb = 0.0
                if w_emb > 0 and vec is not None:
                    raw = cosine(vec, self.profiles.get(cat.id))
                    emb = min(max((raw - floor) / span, 0.0), 1.0)

                total = w_emb * emb + w_kw * kw + w_src * src_w + w_fresh * fresh
                if cat.id == item.home_category:
                    total += home_bonus

                evaluated[cat.id] = {
                    "total": min(total, 1.0), "embedding": emb, "keywords": kw,
                    "source": src_w, "freshness": fresh,
                }

            item.category_scores = {k: round(v["total"], 4) for k, v in evaluated.items()}

            if not evaluated:
                # Exclu partout : on retient le motif de sa categorie d'origine.
                item.category = item.home_category
                item.score = 0.0
                item.rejected_by = "exclude:" + exclusions.get(
                    item.home_category, next(iter(exclusions.values()), "?"))
                continue

            chosen_id, chosen = self._choose_category(item, evaluated, margin)
            item.category = chosen_id
            item.score = max(chosen["total"], 0.0)
            item.score_parts = {
                "embedding": round(chosen["embedding"], 4),
                "keywords": round(chosen["keywords"], 4),
                "source": round(chosen["source"], 4),
                "freshness": round(chosen["freshness"], 4),
            }

        return items

    # ------------------------------------------------------------------

    def select(self, items: List[Item]) -> Tuple[List[Item], List[Item]]:
        """Separe les items retenus (au-dessus du seuil de leur categorie)."""
        kept: List[Item] = []
        dropped: List[Item] = []
        for item in items:
            if item.rejected_by:
                dropped.append(item)
                continue
            threshold = self.cfg.min_score_for(item.category)
            if item.score >= threshold:
                kept.append(item)
            else:
                item.rejected_by = f"score {item.score:.3f} < {threshold:.2f}"
                dropped.append(item)
        kept.sort(key=lambda i: i.score, reverse=True)
        return kept, dropped
