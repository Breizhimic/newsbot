"""Icones PNG de l'application, dessinees sans dependance.

iOS exige un PNG pour l'icone d'ecran d'accueil (apple-touch-icon). Plutot
que d'ajouter Pillow pour trois images, on les rasterise ici avec des champs
de distance signee : l'anticorrenelage est analytique, donc net a toute
taille sans sur-echantillonnage.

Motif : trois lignes de texte de longueur decroissante et un point ambre,
lisible meme reduit a 60 px sur l'ecran d'accueil. iOS arrondit lui-meme
les coins, on remplit donc tout le carre.
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path
from typing import Tuple

TOP = (0x2B, 0x4C, 0x7E)
BOTTOM = (0x14, 0x24, 0x3F)
INK = (0xF4, 0xF6, 0xFA)
AMBER = (0xFF, 0xB5, 0x47)


def _coverage(distance: float) -> float:
    """Distance signee (px) -> couverture du pixel, anticrenelage sur 1 px."""
    return max(0.0, min(1.0, 0.5 - distance))


def _mix(a: Tuple[float, float, float], b: Tuple[int, int, int], t: float):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def render_icon(size: int) -> bytes:
    n = float(size)
    # (x debut, x fin, y, epaisseur, opacite) en fractions de la taille
    bars = [
        (0.23, 0.72, 0.43, 0.085, 1.00),
        (0.23, 0.62, 0.58, 0.085, 0.82),
        (0.23, 0.48, 0.73, 0.085, 0.64),
    ]
    dot = (0.735, 0.255, 0.078)

    raw = bytearray()
    for py in range(size):
        raw.append(0)  # filtre PNG "None"
        y = py + 0.5
        t = py / max(size - 1, 1)
        bg = _mix(TOP, BOTTOM, t)
        for px in range(size):
            x = px + 0.5
            color = bg
            for x0, x1, yc, thick, alpha in bars:
                r = thick * n / 2
                dx = max(x0 * n + r - x, 0.0, x - (x1 * n - r))
                dy = y - yc * n
                cov = _coverage(math.hypot(dx, dy) - r) * alpha
                if cov > 0:
                    color = _mix(color, INK, cov)
            cx, cy, cr = dot
            cov = _coverage(math.hypot(x - cx * n, y - cy * n) - cr * n)
            if cov > 0:
                color = _mix(color, AMBER, cov)
            raw += bytes((int(color[0] + 0.5), int(color[1] + 0.5), int(color[2] + 0.5)))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # RGB 8 bits
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def icon_bytes(size: int, cache_dir: Path) -> bytes:
    """Icone en cache disque : le rendu 512 px prend environ une seconde."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"icon-{size}.png"
    if path.exists():
        return path.read_bytes()
    data = render_icon(size)
    path.write_bytes(data)
    return data
