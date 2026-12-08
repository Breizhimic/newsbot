"""Resume en francais, 2 a 3 phrases, 100% local.

Deux methodes, dans cet ordre :
  llm        : Ollama (qwen2.5:7b par defaut). Traduit et reformule, y
               compris depuis l'anglais. C'est la qualite nominale.
  extractive : selection des phrases les plus informatives du flux, sans
               modele. Utilise si Ollama est absent, en echec, ou si
               --no-llm est passe. Pas de traduction : le texte reste
               dans sa langue d'origine.
"""

from __future__ import annotations

import concurrent.futures as cf
import logging
import re
from typing import List, Optional, Sequence, Set

from .config import Config
from .models import Item
from .ollama_client import OllamaClient
from .textutil import normalize, sentences, tokens, truncate

log = logging.getLogger("newsbot.summary")

SYSTEM_PROMPT = (
    "Tu es un assistant de veille documentaire. Tu resumes des articles en "
    "francais, quelle que soit leur langue d'origine.\n"
    "Regles imperatives :\n"
    "- 2 a 3 phrases maximum, denses et factuelles.\n"
    "- Uniquement en francais, meme si l'article est en anglais.\n"
    "- Va droit au fait. N'ecris jamais 'Cet article', 'L'auteur explique', "
    "'Ce post', ni aucune formule d'introduction.\n"
    "- Commence par le SUJET (le produit, l'equipe, l'etude, le jeu), jamais "
    "par un pronom seul : ecris 'MARS, un cadre multi-agent, ameliore...' et "
    "non 'Il propose MARS...'. Le lecteur n'a pas lu l'article.\n"
    "- Conserve les noms propres, chiffres, versions et dates.\n"
    "- N'invente rien : si le texte fourni est trop court, resume seulement "
    "ce qu'il contient.\n"
    "- Reponds uniquement par le resume, sans titre ni preambule."
)

# Nettoyages de sortie
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_LEAD_LABEL = re.compile(
    r"^\s*(resume|résumé|summary|traduction)\s*(en francais|en français)?\s*[:\-–]\s*",
    re.I)
_BOILERPLATE = re.compile(
    r"^\s*(cet article|ce post|l'article|cette actualite|cette actualité|"
    r"l'auteur|le texte)\b[^.]*\.\s*", re.I)


class Summarizer:
    def __init__(self, cfg: Config, client: Optional[OllamaClient] = None):
        self.cfg = cfg
        self.client = client
        self.max_input = int(cfg.get("llm.max_input_chars", 3000))
        self.allow_llm = bool(cfg.get("llm.enabled", True)) and client is not None

    # ------------------------------------------------------------------

    @property
    def llm_ready(self) -> bool:
        return bool(self.allow_llm and self.client and self.client.available)

    def summarize_all(self, items: List[Item], progress=None) -> List[Item]:
        """Resume tous les items. Aucun echec ne fait tomber le run."""
        if not items:
            return items

        if not self.llm_ready:
            for it in items:
                it.summary_fr = self.extractive(it)
                it.summary_method = "extractive"
                if progress:
                    progress(it)
            return items

        self.client.warmup()
        workers = max(1, int(self.cfg.get("llm.max_concurrent", 2)))

        def work(item: Item) -> Item:
            try:
                text = self.llm(item)
            except Exception as exc:
                log.warning("resume LLM en echec pour '%s' : %s", item.title[:50], exc)
                text = None
            if text:
                item.summary_fr = text
                item.summary_method = "llm"
            else:
                item.summary_fr = self.extractive(item)
                item.summary_method = "extractive"
            if progress:
                progress(item)
            return item

        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(work, items))
        return items

    # ------------------------------------------------------------------
    # Methode 1 : LLM local
    # ------------------------------------------------------------------

    def llm(self, item: Item) -> Optional[str]:
        body = truncate(item.raw_text, self.max_input, "")
        if not body:
            body = "(pas de contenu fourni par le flux, resume le titre seul)"

        user = (
            f"Source : {item.source_name}\n"
            f"Titre : {item.title}\n"
            f"Contenu :\n{body}\n\n"
            "Resume en 2 a 3 phrases, en francais."
        )
        raw = self.client.chat(SYSTEM_PROMPT, user)
        return self._clean(raw, item)

    def _clean(self, raw: Optional[str], item: Item) -> Optional[str]:
        if not raw:
            return None
        txt = _THINK.sub("", raw).strip()
        # Les guillemets d'abord : un modele qui repond «Resume : ...» doit
        # perdre ses guillemets AVANT qu'on cherche l'etiquette en tete,
        # sinon le regex ancre sur ^ ne matche pas.
        # Attention aussi : strip("«».") retirerait le POINT FINAL de chaque
        # resume — l'argument de strip() est un ENSEMBLE de caracteres, pas
        # un suffixe. On ne retire donc que les guillemets.
        txt = txt.strip('"').strip().strip("«»").strip()
        txt = _LEAD_LABEL.sub("", txt)
        txt = _BOILERPLATE.sub("", txt)
        txt = txt.strip('"').strip().strip("«»").strip()
        txt = " ".join(txt.split())

        if len(txt) < 40:
            return None

        # Un modele qui recopie le titre n'apporte rien.
        if normalize(txt) == normalize(item.title):
            return None

        # Plafond a 3 phrases, pour garder un digest lisible.
        parts = sentences(txt, min_len=12)
        if len(parts) > 3:
            txt = " ".join(parts[:3])

        return truncate(self._finish_sentence(txt), 700)

    @staticmethod
    def _finish_sentence(txt: str) -> str:
        """Evite de laisser une phrase en plan si num_predict a coupe court.

        On revient a la derniere phrase complete ; s'il n'en reste aucune
        d'utilisable, on assume la coupure avec des points de suspension
        plutot que de laisser le lecteur sur un mot orphelin.
        """
        txt = txt.rstrip()
        if not txt or txt.endswith((".", "!", "?", "…")):
            return txt
        cut = max(txt.rfind("."), txt.rfind("!"), txt.rfind("?"))
        if cut >= 60:                      # il reste une phrase complete utile
            return txt[:cut + 1]
        return txt.rstrip(" ,;:-") + "…"

    # ------------------------------------------------------------------
    # Methode 2 : extractif, sans modele
    # ------------------------------------------------------------------

    def extractive(self, item: Item, max_sentences: int = 2) -> str:
        """Selectionne les phrases les plus proches du titre et du debut."""
        body = item.raw_text.strip()
        if not body:
            return truncate(item.title, 300, "")

        parts = sentences(body, min_len=30)
        if not parts:
            return truncate(body, 320)
        if len(parts) <= max_sentences:
            return truncate(" ".join(parts), 420)

        title_tk: Set[str] = tokens(item.title)
        scored = []
        for pos, sentence in enumerate(parts[:12]):
            stk = tokens(sentence)
            overlap = len(title_tk & stk) / max(len(title_tk), 1)
            position_bonus = 1.0 / (1.0 + pos)          # le debut porte l'essentiel
            length_fit = min(len(sentence) / 160.0, 1.0)
            scored.append((overlap * 0.5 + position_bonus * 0.35 + length_fit * 0.15,
                           pos, sentence))

        scored.sort(key=lambda t: t[0], reverse=True)
        chosen = sorted(scored[:max_sentences], key=lambda t: t[1])  # ordre d'origine
        return truncate(" ".join(s for _, _, s in chosen), 420)
