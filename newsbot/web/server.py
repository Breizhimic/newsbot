"""Serveur de l'interface web.

Bibliotheque standard uniquement (http.server) : un seul utilisateur, une
poignee de requetes par jour, aucune raison d'ajouter un framework.

Securite
--------
- Ecoute sur 127.0.0.1 : l'acces distant passe par `tailscale serve`, qui
  fournit le HTTPS et reserve l'acces aux appareils du tailnet.
- Toute requete POST exige l'en-tete X-NewsBot. Un site tiers ne peut pas
  l'ajouter sans pre-verification CORS, que ce serveur ne valide jamais :
  une page malveillante ouverte sur l'iPhone ne peut donc pas declencher
  d'envoi ni modifier les reglages.
- Referrer-Policy no-referrer : les sites des articles ne voient pas
  l'adresse du tailnet.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .. import delivery
from ..config import (ROOT, ConfigError, load_config, read_overrides,
                      write_overrides)
from ..runlock import read_lock
from ..store import Store
from . import views
from .icons import icon_bytes

log = logging.getLogger("newsbot.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY = 64 * 1024


# --------------------------------------------------------------------------
# Taches lancees depuis l'interface
# --------------------------------------------------------------------------


class Busy(RuntimeError):
    pass


class JobRunner:
    COMMANDS = {"collect": ["run", "--no-mail"], "send": ["send-now"]}
    LABELS = {"collect": "Collecte", "send": "Envoi du mail"}

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.log_path = data_dir / "web_job.log"
        self.proc: Optional[subprocess.Popen] = None
        self.kind: Optional[str] = None
        self.started: Optional[datetime] = None
        self._lock = threading.Lock()

    @staticmethod
    def _python() -> str:
        # Sous pythonw, on lance python.exe (sortie capturable) sans fenetre.
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe":
            candidate = exe.with_name("python.exe")
            if candidate.exists():
                return str(candidate)
        return str(exe)

    def start(self, kind: str) -> str:
        if kind not in self.COMMANDS:
            raise ValueError(kind)
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                raise Busy(f"{self.LABELS[self.kind or kind]} déjà en cours")
            if kind == "collect" and read_lock(self.data_dir):
                raise Busy("Une collecte est déjà en cours (planificateur)")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            with open(self.log_path, "w", encoding="utf-8") as logf:
                self.proc = subprocess.Popen(
                    [self._python(), "-m", "newsbot", *self.COMMANDS[kind]],
                    cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, env=env, creationflags=flags)
            self.kind = kind
            self.started = datetime.now()
            log.info("tache %s lancee (pid %s)", kind, self.proc.pid)
            return f"{self.LABELS[kind]} lancée"

    def _tail(self, n: int = 5) -> List[str]:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        lines = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or set(line) <= set("=-") or line.startswith(("INFO", "DEBUG")):
                continue
            lines.append(line[:110])
        return lines[-n:]

    def status(self) -> Dict[str, Any]:
        with self._lock:
            if self.proc is not None:
                code = self.proc.poll()
                return {
                    "running": code is None,
                    "finished": code is not None,
                    "exit_code": code,
                    "kind": self.kind,
                    "label": self.LABELS.get(self.kind or "", "Tâche"),
                    "started": self.started.isoformat(timespec="seconds") if self.started else None,
                    "lines": self._tail(),
                }
        lock = read_lock(self.data_dir)
        if lock:
            return {"running": True, "finished": False, "exit_code": None, "kind": "collect",
                    "label": "Collecte planifiée", "lines": [f"démarrée il y a {lock.get('age_s', '?')} s"]}
        return {"running": False, "finished": False, "kind": None, "label": "", "lines": []}


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------


class App:
    def __init__(self, config_dir: Optional[Path] = None):
        self.config_dir = config_dir
        cfg = load_config(config_dir)
        self.data_dir = cfg.path("paths.data_dir", "data")
        self.jobs = JobRunner(self.data_dir)
        self._static: Dict[str, Tuple[bytes, str]] = {}
        digest = hashlib.sha1()
        for name in ("app.css", "app.js"):
            data = (STATIC_DIR / name).read_bytes()
            self._static[name] = (data, "text/css" if name.endswith(".css") else "text/javascript")
            digest.update(data)
        self.version = digest.hexdigest()[:10]

    def cfg(self):
        return load_config(self.config_dir)

    def store(self, cfg) -> Store:
        return Store(cfg.path("paths.database", "data/newsbot.db"), readonly=True)


# --------------------------------------------------------------------------
# Validation des reglages envoyes par l'interface
# --------------------------------------------------------------------------


def _int(value: Any, lo: int, hi: int, name: str) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} : nombre attendu")
    return max(lo, min(hi, v))


def _float(value: Any, lo: float, hi: float, name: str) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} : nombre attendu")
    return round(max(lo, min(hi, v)), 2)


def build_overrides(payload: Dict[str, Any], cfg, current: Dict[str, Any]) -> Dict[str, Any]:
    d = payload.get("delivery") or {}
    freq = str(d.get("frequency", "daily"))
    if freq not in delivery.FREQUENCIES:
        raise ValueError("fréquence inconnue")
    weekday = str(d.get("weekday", "sunday")).lower()
    if weekday not in delivery.WEEKDAYS:
        raise ValueError("jour inconnu")
    hour = delivery.parse_hour(d.get("hour", "20:00"))

    out = json.loads(json.dumps(current or {}))
    settings = out.setdefault("settings", {})
    settings["delivery"] = {
        "frequency": freq,
        "hour": f"{hour:%H:%M}",
        "weekday": weekday,
        "weekly_recap": bool(d.get("weekly_recap", True)),
    }
    dg = payload.get("digest") or {}
    settings.setdefault("digest", {}).update({
        "max_items_total": _int(dg.get("max_items_total"), 5, 100, "articles par mail"),
        "max_items_per_source": _int(dg.get("max_items_per_source"), 1, 10, "articles par source"),
    })
    wk = payload.get("weekly") or {}
    settings.setdefault("weekly", {}).update({
        "max_items_total": _int(wk.get("max_items_total"), 5, 60, "articles du bilan"),
    })

    cats_in = payload.get("categories") or {}
    known = cfg.all_categories_by_id
    cats_out = out.setdefault("categories", {})
    for cid, values in cats_in.items():
        if cid not in known or not isinstance(values, dict):
            continue
        cats_out[cid] = {
            "enabled": bool(values.get("enabled", True)),
            "max_items": _int(values.get("max_items"), 1, 30, f"{cid} : articles"),
            "min_score": _float(values.get("min_score"), 0.30, 0.75, f"{cid} : sélectivité"),
        }
    enabled = [cid for cid in known
               if (cats_out.get(cid) or {}).get("enabled", known[cid].enabled)]
    if not enabled:
        raise ValueError("garde au moins une catégorie active")
    return out


# --------------------------------------------------------------------------
# Gestionnaire HTTP
# --------------------------------------------------------------------------


def make_handler(app: App):
    routes: List[Tuple[str, "re.Pattern[str]", str]] = []

    def route(method: str, pattern: str):
        def deco(fn: Callable):
            routes.append((method, re.compile(pattern), fn.__name__))
            return fn
        return deco

    class Handler(BaseHTTPRequestHandler):
        server_version = "NewsBot"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        # ---- infrastructure ----

        def log_message(self, fmt: str, *args: Any) -> None:  # pythonw : pas de stderr
            log.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: bytes, ctype: str,
                  cache: str = "no-store", extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                "form-action 'self'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def html(self, text: str, status: int = 200) -> None:
            self._send(status, text.encode("utf-8"), "text/html; charset=utf-8")

        def json_out(self, obj: Any, status: int = 200) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _consume_body(self) -> bytes:
            # Toujours lire le corps d'un POST, meme si la route l'ignore : en
            # HTTP/1.1 la connexion est reutilisee, et des octets non lus
            # seraient pris pour le debut de la requete suivante.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > MAX_BODY:
                self.close_connection = True
                raise ValueError("requête trop volumineuse")
            return self.rfile.read(length) if length > 0 else b""

        def read_json(self) -> Dict[str, Any]:
            raw = getattr(self, "_body", b"") or b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("objet JSON attendu")
            return data

        def post_allowed(self) -> bool:
            if self.headers.get("X-NewsBot") != "1":
                return False
            origin = self.headers.get("Origin")
            if origin:
                allowed = {self.headers.get("Host"), self.headers.get("X-Forwarded-Host")}
                if urlsplit(origin).netloc not in allowed:
                    return False
            return True

        def dispatch(self, method: str) -> None:
            path = urlsplit(self.path).path
            self._body = b""
            if method == "POST":
                try:
                    self._body = self._consume_body()
                except ValueError as exc:
                    self.json_out({"ok": False, "error": str(exc)}, 413)
                    return
            for m, rx, name in routes:
                if m != method:
                    continue
                match = rx.match(path)
                if not match:
                    continue
                if method == "POST" and not self.post_allowed():
                    self.json_out({"ok": False, "error": "requête refusée"}, 403)
                    return
                try:
                    getattr(self, name)(*match.groups())
                except ConfigError as exc:
                    log.error("configuration invalide : %s", exc)
                    if method == "GET":
                        self.html(views.error_page(str(exc), app.version), 500)
                    else:
                        self.json_out({"ok": False, "error": str(exc)}, 500)
                except (ValueError, Busy) as exc:
                    self.json_out({"ok": False, "error": str(exc)}, 400 if isinstance(exc, ValueError) else 409)
                except Exception as exc:
                    log.exception("erreur sur %s %s", method, path)
                    if method == "GET":
                        self.html(views.error_page(f"{type(exc).__name__}: {exc}", app.version), 500)
                    else:
                        self.json_out({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
                return
            if method == "GET":
                self.html(views.error_page("Page introuvable.", app.version), 404)
            else:
                self.json_out({"ok": False, "error": "introuvable"}, 404)

        def do_GET(self) -> None:
            self.dispatch("GET")

        def do_HEAD(self) -> None:
            self.dispatch("GET")

        def do_POST(self) -> None:
            self.dispatch("POST")

        # ---- pages ----

        def _status(self, cfg, store) -> str:
            raw = store.kv_get("scheduler.last_result")
            try:
                last_result = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                last_result = None
            if last_result is None:
                for d in store.history(limit=5):
                    if not str(d["run_date"]).startswith("semaine-"):
                        last_result = {"at": d["created_at"], "items": d["n_items"],
                                       "sources_ok": "?", "sources": "?"}
                        break
            return views.status_card(cfg, delivery.describe(cfg, store), last_result,
                                     store.kv_get("scheduler.last_tick"), app.jobs.status())

        @route("GET", r"^/$")
        def page_home(self) -> None:
            cfg = app.cfg()
            store = app.store(cfg)
            try:
                digest_id = store.latest_digest_id()
                digest, rows = store.get_digest(digest_id) if digest_id else (None, [])
                prev_id, _ = store.neighbour_digests(digest_id) if digest_id else (None, None)
                status = self._status(cfg, store)
            finally:
                store.close()
            self.html(views.day_page(cfg, digest, rows, prev_id, None, app.version,
                                     status=status, is_home=True))

        @route("GET", r"^/jour/(\d+)$")
        def page_day(self, raw_id: str) -> None:
            cfg = app.cfg()
            store = app.store(cfg)
            try:
                digest, rows = store.get_digest(int(raw_id))
                prev_id, next_id = store.neighbour_digests(int(raw_id))
            finally:
                store.close()
            if digest is None:
                self.html(views.error_page("Ce digest n'existe pas.", app.version), 404)
                return
            self.html(views.day_page(cfg, digest, rows, prev_id, next_id, app.version))

        @route("GET", r"^/historique$")
        def page_history(self) -> None:
            cfg = app.cfg()
            store = app.store(cfg)
            try:
                page = views.history_page(cfg, store.list_digests(180), store.mails(12),
                                          store.category_counts_since(7), app.version)
            finally:
                store.close()
            self.html(page)

        @route("GET", r"^/sources$")
        def page_sources(self) -> None:
            cfg = app.cfg()
            store = app.store(cfg)
            try:
                health = {r["source_id"]: r for r in store.health()}
            finally:
                store.close()
            self.html(views.sources_page(cfg, health, app.version))

        @route("GET", r"^/reglages$")
        def page_settings(self) -> None:
            cfg = app.cfg()
            store = app.store(cfg)
            try:
                next_send = delivery.describe(cfg, store)
            finally:
                store.close()
            user = self.headers.get("Tailscale-User-Name") or self.headers.get("Tailscale-User-Login") or ""
            self.html(views.settings_page(cfg, next_send, app.jobs.status(), app.version, user))

        # ---- fichiers statiques ----

        @route("GET", r"^/(app\.css|app\.js)$")
        def static_file(self, name: str) -> None:
            data, ctype = app._static[name]
            self._send(200, data, f"{ctype}; charset=utf-8", cache="public, max-age=31536000, immutable")

        @route("GET", r"^/icon-(180|192|512)\.png$")
        def icon(self, size: str) -> None:
            data = icon_bytes(int(size), app.data_dir / "web")
            self._send(200, data, "image/png", cache="public, max-age=604800")

        @route("GET", r"^/favicon\.ico$")
        def favicon(self) -> None:
            self._send(200, icon_bytes(192, app.data_dir / "web"), "image/png",
                       cache="public, max-age=604800")

        @route("GET", r"^/manifest\.webmanifest$")
        def manifest(self) -> None:
            body = {
                "name": "Veille — NewsBot",
                "short_name": "Veille",
                "lang": "fr",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#f2f2f7",
                "theme_color": "#2b4c7e",
                "icons": [
                    {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            }
            self._send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                       "application/manifest+json; charset=utf-8", cache="public, max-age=86400")

        # ---- API ----

        @route("GET", r"^/api/job$")
        def api_job(self) -> None:
            self.json_out(app.jobs.status())

        @route("GET", r"^/api/health$")
        def api_health(self) -> None:
            self.json_out({"ok": True, "version": app.version})

        @route("POST", r"^/api/settings$")
        def api_settings(self) -> None:
            payload = self.read_json()
            cfg = app.cfg()
            new = build_overrides(payload, cfg, read_overrides(cfg.config_dir))
            write_overrides(new, cfg.config_dir)
            cfg = app.cfg()   # relu : valide aussi que la config reste chargeable
            store = app.store(cfg)
            try:
                next_send = delivery.describe(cfg, store)
            finally:
                store.close()
            log.info("reglages mis a jour depuis l'interface")
            self.json_out({"ok": True, "next_send": next_send})

        @route("POST", r"^/api/settings/reset$")
        def api_settings_reset(self) -> None:
            cfg = app.cfg()
            current = read_overrides(cfg.config_dir)
            # On garde les choix de sources : "Retablir" vise les reglages de
            # la page Reglages, pas les flux coupes un par un.
            kept = {"sources": current["sources"]} if current.get("sources") else {}
            write_overrides(kept, cfg.config_dir)
            self.json_out({"ok": True})

        @route("POST", r"^/api/sources/([\w\-]+)$")
        def api_source(self, source_id: str) -> None:
            payload = self.read_json()
            cfg = app.cfg()
            if source_id not in {s.id for s in cfg.sources}:
                raise ValueError("source inconnue")
            current = read_overrides(cfg.config_dir)
            current.setdefault("sources", {})[source_id] = {"enabled": bool(payload.get("enabled"))}
            write_overrides(current, cfg.config_dir)
            self.json_out({"ok": True})

        @route("POST", r"^/api/actions/(collect|send)$")
        def api_action(self, kind: str) -> None:
            message = app.jobs.start(kind)
            self.json_out({"ok": True, "message": message})

    return Handler


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Port reserve a un seul processus.

    http.server active SO_REUSEADDR, qui sous Windows autorise un SECOND
    processus a ecouter sur le meme port : un `newsbot serve` lance a la
    main pendant que la tache tourne se partagerait alors les requetes au
    hasard avec elle. SO_EXCLUSIVEADDRUSE fait echouer proprement le second.
    """

    allow_reuse_address = False

    def server_bind(self) -> None:
        import socket
        flag = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if flag is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, flag, 1)
        super().server_bind()


def serve(host: str = "127.0.0.1", port: int = 8800, config_dir: Optional[Path] = None) -> None:
    app = App(config_dir)
    server = ExclusiveHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    log.info("interface web sur http://%s:%s", host, port)
    try:
        server.serve_forever(poll_interval=1.0)
    finally:
        server.server_close()
