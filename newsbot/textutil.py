"""Utilitaires texte : nettoyage HTML, normalisation, URLs, similarite lexicale."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from html import unescape
from typing import Iterable, List, Set
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# --------------------------------------------------------------------------
# Nettoyage HTML
# --------------------------------------------------------------------------

_SCRIPT_STYLE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_BR = re.compile(r"<br\s*/?>|</p>|</div>|</li>", re.I)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")
_NL = re.compile(r"\n{3,}")


def strip_html(raw: str | None) -> str:
    """Transforme un fragment HTML de flux RSS en texte brut lisible."""
    if not raw:
        return ""
    txt = _SCRIPT_STYLE.sub(" ", raw)
    txt = _BR.sub("\n", txt)
    txt = _TAG.sub(" ", txt)
    txt = unescape(txt)
    txt = txt.replace(" ", " ")
    txt = _WS.sub(" ", txt)
    txt = _NL.sub("\n\n", txt)
    return txt.strip()


def truncate(text: str, limit: int, ellipsis: str = "...") -> str:
    """Tronque sur une frontiere de mot."""
    if not text or len(text) <= limit:
        return text or ""
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-") + ellipsis


# --------------------------------------------------------------------------
# Normalisation (pour la comparaison de mots-cles et de titres)
# --------------------------------------------------------------------------

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize(text: str | None) -> str:
    """Minuscules, sans accents, ponctuation reduite a des espaces.

    "L'IA generative, c'est fou !" -> "l ia generative c est fou"
    """
    if not text:
        return ""
    txt = unicodedata.normalize("NFKD", text)
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    txt = txt.lower()
    txt = _NON_ALNUM.sub(" ", txt)
    return " ".join(txt.split())


# Mots trop frequents pour porter du sens lors de la comparaison de titres.
_STOPWORDS: Set[str] = {
    # francais
    "le", "la", "les", "un", "une", "des", "de", "du", "au", "aux", "et", "ou",
    "a", "en", "dans", "sur", "pour", "par", "avec", "sans", "ce", "cet",
    "cette", "ces", "son", "sa", "ses", "leur", "leurs", "qui", "que", "quoi",
    "dont", "est", "sont", "ete", "plus", "moins", "tout", "tous", "toute",
    "ne", "pas", "se", "il", "elle", "ils", "on", "nous", "vous", "y",
    # anglais
    "the", "a", "an", "of", "to", "in", "on", "for", "with", "by", "from",
    "at", "as", "is", "are", "was", "were", "be", "been", "this", "that",
    "these", "those", "it", "its", "and", "or", "but", "not", "can", "will",
    "has", "have", "had", "you", "your", "we", "they", "s", "t",
}


def tokens(text: str | None, drop_stopwords: bool = True, min_len: int = 2) -> Set[str]:
    """Ensemble de tokens normalises, utilise pour Jaccard."""
    words = normalize(text).split()
    out = {w for w in words if len(w) >= min_len}
    if drop_stopwords:
        out -= _STOPWORDS
    return out


def jaccard(a: Set[str], b: Set[str]) -> float:
    """Similarite de Jaccard entre deux ensembles de tokens."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


# --------------------------------------------------------------------------
# URLs
# --------------------------------------------------------------------------

# Parametres de tracking a jeter : deux URLs qui ne different que par ca
# pointent vers le meme article.
_TRACKING_PREFIXES = ("utm_", "mc_", "pk_", "ref_", "_hs")
_TRACKING_EXACT = {
    "fbclid", "gclid", "dclid", "msclkid", "igshid", "ref", "referrer",
    "source", "src", "cmpid", "ncid", "at_medium", "at_campaign", "spm",
    "share_id", "share_source", "yclid", "twclid", "s_cid", "smid",
}


def canonical_url(url: str | None) -> str:
    """Forme canonique d'une URL, pour la deduplication.

    - schema force en https, hote en minuscules, "www." retire
    - parametres de tracking supprimes, le reste trie
    - fragment (#...) et slash final supprimes
    """
    if not url:
        return ""
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url

    scheme = "https" if parts.scheme in ("http", "https", "") else parts.scheme
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if netloc.endswith(":443"):
        netloc = netloc[:-4]
    if netloc.endswith(":80"):
        netloc = netloc[:-3]

    kept = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not (k.lower() in _TRACKING_EXACT or k.lower().startswith(_TRACKING_PREFIXES))
    ]
    query = urlencode(sorted(kept))

    path = parts.path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, query, ""))


def domain_of(url: str | None) -> str:
    if not url:
        return ""
    try:
        host = urlsplit(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def item_hash(*parts: str) -> str:
    """Identifiant stable d'un item (sha1 tronque, suffisant ici)."""
    h = hashlib.sha1()
    for p in parts:
        h.update((p or "").encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()[:20]


# --------------------------------------------------------------------------
# Phrases (resume extractif de secours)
# --------------------------------------------------------------------------

_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+(?=[A-ZÀ-ÖØ-Þ0-9\"'(])")


def sentences(text: str, min_len: int = 25) -> List[str]:
    """Decoupe grossiere en phrases, suffisante pour du resume extractif."""
    if not text:
        return []
    text = " ".join(text.split())
    out: List[str] = []
    for chunk in _SENT_SPLIT.split(text):
        chunk = chunk.strip()
        if len(chunk) >= min_len:
            out.append(chunk)
    if not out and text:
        out = [text]
    return out


# --------------------------------------------------------------------------
# Detection de langue (heuristique, sans dependance)
# --------------------------------------------------------------------------

_FR_MARKERS = {
    "le", "la", "les", "des", "une", "est", "dans", "pour", "avec", "sur",
    "qui", "que", "pas", "plus", "son", "ses", "aux", "par", "sont", "cette",
    "nous", "vous", "leur", "mais", "tout", "ete", "aussi", "chez",
}
_EN_MARKERS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "has",
    "are", "was", "were", "will", "would", "your", "you", "they", "their",
    "about", "which", "been", "more", "into", "than",
}


def detect_lang(text: str) -> str:
    """Renvoie 'fr', 'en' ou 'xx'. Heuristique par mots outils."""
    words = normalize(text).split()
    if len(words) < 4:
        return "xx"
    sample = set(words[:120])
    fr = len(sample & _FR_MARKERS)
    en = len(sample & _EN_MARKERS)
    if fr > en:
        return "fr"
    if en > fr:
        return "en"
    return "xx"
