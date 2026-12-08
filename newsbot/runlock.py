"""Verrou fichier : une seule collecte a la fois.

Le planificateur (toutes les 15 min) et le bouton "Collecter" de
l'interface peuvent se croiser. Deux collectes simultanees marqueraient
les memes articles comme vus et produiraient deux digests incomplets.

Le verrou est un fichier cree de facon atomique (O_EXCL). Un verrou plus
vieux que STALE_AFTER est considere comme abandonne (PC mis en veille ou
processus tue en cours de run) : un run complet prend moins de 10 minutes.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

STALE_AFTER = 90 * 60


class RunLocked(RuntimeError):
    """Une collecte est deja en cours."""


def lock_path(data_dir: Path) -> Path:
    return Path(data_dir) / "run.lock"


def read_lock(data_dir: Path) -> Optional[Dict[str, Any]]:
    """Contenu du verrou s'il est actif, None sinon."""
    path = lock_path(data_dir)
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return None
    if age > STALE_AFTER:
        return None
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        info = {}
    info["age_s"] = int(age)
    return info


class RunLock:
    def __init__(self, data_dir: Path, label: str = "collecte"):
        self.path = lock_path(data_dir)
        self.label = label
        self.held = False

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"pid": os.getpid(), "label": self.label,
                              "started": datetime.now().isoformat(timespec="seconds")})
        for attempt in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if attempt == 0 and read_lock(self.path.parent) is None:
                    # verrou perime : on le retire et on retente une fois
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                info = read_lock(self.path.parent) or {}
                raise RunLocked(
                    f"{info.get('label', 'collecte')} deja en cours depuis "
                    f"{info.get('age_s', '?')} s (pid {info.get('pid', '?')})")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            self.held = True
            return self
        raise RunLocked("verrou indisponible")

    def __exit__(self, *exc: Any) -> None:
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.held = False
