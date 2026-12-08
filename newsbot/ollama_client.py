"""Client Ollama : embeddings et generation, 100% local, aucun cout.

Si Ollama n'est pas joignable, `available` passe a False et le pipeline
bascule automatiquement sur les methodes sans modele (mots-cles + resume
extractif). Le run n'echoue jamais a cause du LLM.
"""

from __future__ import annotations

import logging
import math
from typing import Dict, List, Optional, Sequence

import requests

log = logging.getLogger("newsbot.ollama")


class OllamaClient:
    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "qwen2.5:7b",
        embed_model: str = "bge-m3",
        embed_batch_size: int = 128,
        timeout: float = 120.0,
        keep_alive: str = "10m",
        temperature: float = 0.2,
        num_predict: int = 220,
        num_ctx: int = 4096,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.embed_model = embed_model
        self.embed_batch_size = embed_batch_size
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.temperature = temperature
        self.num_predict = num_predict
        self.num_ctx = num_ctx

        self._available: Optional[bool] = None
        self._tags: List[str] = []
        self._embed_endpoint: Optional[str] = None

    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        if self._available is None:
            self._available = self._probe()
        return self._available

    def _probe(self) -> bool:
        try:
            resp = requests.get(f"{self.base_url}/api/tags", timeout=5)
            resp.raise_for_status()
            self._tags = [m.get("name", "") for m in resp.json().get("models", [])]
            return True
        except Exception as exc:
            log.warning("Ollama injoignable sur %s (%s) - repli sans LLM",
                        self.base_url, type(exc).__name__)
            return False

    def missing_models(self) -> List[str]:
        """Modeles configures mais absents localement (compare aussi sans le tag)."""
        if not self.available:
            return []
        have = set(self._tags) | {t.split(":")[0] for t in self._tags}
        missing = []
        for m in (self.model, self.embed_model):
            if m not in have and m.split(":")[0] not in have:
                missing.append(m)
        return missing

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------

    def embed(self, texts: Sequence[str],
              batch_size: Optional[int] = None) -> List[Optional[List[float]]]:
        """Vectorise une liste de textes. None pour un texte en echec.

        La taille de lot compte enormement : le cout fixe d'un aller-retour
        HTTP + planification GPU domine sur les petits lots. Mesure sur
        RTX 4080 Laptop avec bge-m3, GPU libre :
            batch   8 -> 310 ms/texte      batch  32 ->  77 ms/texte
            batch  16 -> 145 ms/texte      batch  64 ->  74 ms/texte
                                           batch 128 ->  56 ms/texte
        Soit, pour 1100 articles : 159 s en lots de 16, 61 s en lots de 128.
        A reduire si le GPU est plus petit ou si les requetes expirent.
        """
        if not texts:
            return []
        if not self.available:
            return [None] * len(texts)

        batch_size = batch_size or self.embed_batch_size
        out: List[Optional[List[float]]] = []
        for start in range(0, len(texts), batch_size):
            chunk = list(texts[start:start + batch_size])
            vecs = self._embed_batch(chunk)
            out.extend(vecs)
        return out

    def _embed_batch(self, chunk: List[str]) -> List[Optional[List[float]]]:
        # API recente : /api/embed accepte une liste et renvoie "embeddings"
        if self._embed_endpoint in (None, "embed"):
            try:
                resp = requests.post(
                    f"{self.base_url}/api/embed",
                    json={"model": self.embed_model, "input": chunk,
                          "keep_alive": self.keep_alive},
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    vecs = data.get("embeddings")
                    if isinstance(vecs, list) and len(vecs) == len(chunk):
                        self._embed_endpoint = "embed"
                        return [v if isinstance(v, list) else None for v in vecs]
            except Exception as exc:
                log.debug("/api/embed indisponible : %s", exc)
            if self._embed_endpoint is None:
                self._embed_endpoint = "embeddings"

        # API historique : /api/embeddings, un texte a la fois
        out: List[Optional[List[float]]] = []
        for text in chunk:
            try:
                resp = requests.post(
                    f"{self.base_url}/api/embeddings",
                    json={"model": self.embed_model, "prompt": text,
                          "keep_alive": self.keep_alive},
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                vec = resp.json().get("embedding")
                out.append(vec if isinstance(vec, list) else None)
            except Exception as exc:
                log.debug("embedding en echec : %s", exc)
                out.append(None)
        return out

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------

    def chat(self, system: str, user: str, num_predict: Optional[int] = None) -> Optional[str]:
        """Un tour de dialogue, sans streaming. None si echec."""
        if not self.available:
            return None
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": self.temperature,
                "num_predict": num_predict or self.num_predict,
                "num_ctx": self.num_ctx,
                "top_p": 0.9,
                "repeat_penalty": 1.05,
            },
        }
        try:
            resp = requests.post(f"{self.base_url}/api/chat", json=payload,
                                 timeout=self.timeout)
            resp.raise_for_status()
            content = (resp.json().get("message") or {}).get("content", "")
            return content.strip() or None
        except Exception as exc:
            log.warning("generation en echec (%s) - repli extractif", type(exc).__name__)
            return None

    def warmup(self) -> None:
        """Charge le modele en VRAM pour que le premier item ne paie pas l'attente."""
        if not self.available:
            return
        try:
            requests.post(
                f"{self.base_url}/api/chat",
                json={"model": self.model, "messages": [{"role": "user", "content": "ok"}],
                      "stream": False, "keep_alive": self.keep_alive,
                      "options": {"num_predict": 1}},
                timeout=self.timeout,
            )
        except Exception:
            pass


# --------------------------------------------------------------------------
# Algebre vectorielle (pas de numpy : stdlib suffit a cette echelle)
# --------------------------------------------------------------------------


def cosine(a: Sequence[float] | None, b: Sequence[float] | None) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def mean_vector(vectors: Sequence[Sequence[float]]) -> Optional[List[float]]:
    vectors = [v for v in vectors if v]
    if not vectors:
        return None
    dim = len(vectors[0])
    acc = [0.0] * dim
    used = 0
    for vec in vectors:
        if len(vec) != dim:
            continue
        for i, val in enumerate(vec):
            acc[i] += val
        used += 1
    if not used:
        return None
    return [v / used for v in acc]


# --------------------------------------------------------------------------
# Demarrage automatique
# --------------------------------------------------------------------------


def ensure_server(base_url: str = "http://localhost:11434", wait_seconds: float = 45.0) -> bool:
    """Verifie qu'Ollama repond ; sinon lance `ollama serve` en arriere-plan.

    Le planificateur tourne sans console (pythonw) : si l'application Ollama
    n'a pas demarre avec la session, on la lance nous-memes plutot que de
    degrader tout le digest en mode extractif.
    """
    import shutil
    import subprocess
    import time as _time

    def up() -> bool:
        try:
            return requests.get(f"{base_url.rstrip('/')}/api/tags", timeout=4).ok
        except Exception:
            return False

    if up():
        return True
    exe = shutil.which("ollama")
    if not exe:
        log.warning("Ollama absent du PATH : impossible de le demarrer")
        return False
    flags = 0
    for name in ("CREATE_NO_WINDOW", "DETACHED_PROCESS"):
        flags |= getattr(subprocess, name, 0)
    try:
        subprocess.Popen([exe, "serve"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
    except OSError as exc:
        log.warning("echec du lancement d'Ollama : %s", exc)
        return False
    deadline = _time.monotonic() + wait_seconds
    while _time.monotonic() < deadline:
        _time.sleep(2)
        if up():
            log.info("Ollama demarre automatiquement")
            return True
    return False
