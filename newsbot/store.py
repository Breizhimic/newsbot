"""Persistance SQLite : items vus, digests, cache d'embeddings, sante des sources."""

from __future__ import annotations

import array
import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .models import FetchReport, Item

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS items (
    id             TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    source_name    TEXT,
    source_type    TEXT,
    home_category  TEXT,
    category       TEXT,
    title          TEXT NOT NULL,
    url            TEXT,
    canonical_url  TEXT,
    raw_text       TEXT,
    author         TEXT,
    lang           TEXT,
    published_at   TEXT,
    fetched_at     TEXT NOT NULL,
    score          REAL,
    summary_fr     TEXT,
    summary_method TEXT,
    in_digest      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_items_fetched  ON items(fetched_at);
CREATE INDEX IF NOT EXISTS idx_items_canon    ON items(canonical_url);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);

CREATE TABLE IF NOT EXISTS digests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date    TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    n_items     INTEGER NOT NULL,
    n_fetched   INTEGER NOT NULL DEFAULT 0,
    html_path   TEXT,
    md_path     TEXT,
    mail_sent   INTEGER NOT NULL DEFAULT 0,
    categories  TEXT
);
CREATE INDEX IF NOT EXISTS idx_digests_date ON digests(run_date);

CREATE TABLE IF NOT EXISTS digest_items (
    digest_id INTEGER NOT NULL,
    item_id   TEXT NOT NULL,
    position  INTEGER NOT NULL,
    PRIMARY KEY (digest_id, item_id)
);

CREATE TABLE IF NOT EXISTS embeddings (
    key        TEXT PRIMARY KEY,
    model      TEXT NOT NULL,
    dim        INTEGER NOT NULL,
    vec        BLOB NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_health (
    source_id     TEXT PRIMARY KEY,
    source_name   TEXT,
    last_run      TEXT,
    last_ok       TEXT,
    last_error    TEXT,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    total_runs    INTEGER NOT NULL DEFAULT 0,
    total_errors  INTEGER NOT NULL DEFAULT 0,
    last_n_items  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS source_cache (
    source_id  TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    cached_at  TEXT NOT NULL
);

-- Journal des mails envoyes. Un envoi peut couvrir plusieurs jours de
-- collecte (frequence "1 jour sur 2", hebdomadaire...) : on trace donc
-- precisement quels items sont partis, pour ne jamais les renvoyer.
CREATE TABLE IF NOT EXISTS mails (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,          -- digest | weekly | resend | test
    sent_at      TEXT NOT NULL,
    period_start TEXT,
    period_end   TEXT,
    subject      TEXT,
    recipient    TEXT,
    n_items      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mails_kind_sent ON mails(kind, sent_at);

CREATE TABLE IF NOT EXISTS mail_items (
    mail_id  INTEGER NOT NULL,
    item_id  TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (mail_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_mail_items_item ON mail_items(item_id);

-- Petit magasin cle/valeur : etat du planificateur, migrations.
CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    """Toutes les ecritures passent par ici. Utilisable en context manager."""

    def __init__(self, db_path: Path | str, readonly: bool = False):
        # readonly=True (mode --dry-run) : les ecritures metier deviennent des
        # no-op, pour qu'un essai ne marque jamais un item comme "deja vu".
        # Seul le cache d'embeddings reste ecrit : c'est un cache pur, le
        # remplir accelere les runs suivants sans rien changer aux resultats.
        self.readonly = readonly
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False : les collecteurs RSS tournent dans un
        # pool de threads et alimentent le cache de secours. sqlite3 refuse
        # par defaut qu'une connexion change de thread, d'ou le verrou
        # ci-dessous qui serialise tous les acces a cette connexion unique.
        # timeout=30 : le serveur web lit pendant qu'un run ecrit ; en WAL les
        # lectures ne bloquent pas, mais deux ecrivains (planificateur et
        # bouton "collecter") doivent pouvoir s'attendre au lieu d'echouer.
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()
        if not readonly:
            self._migrate()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.commit()
            finally:
                self.conn.close()

    # ------------------------------------------------------------------
    # Deduplication inter-runs
    # ------------------------------------------------------------------

    def known_ids(self, ids: Sequence[str]) -> Set[str]:
        """Sous-ensemble des ids deja presents en base."""
        with self._lock:
            found: Set[str] = set()
            if not ids:
                return found
            # SQLite plafonne le nombre de parametres : on decoupe.
            for chunk_start in range(0, len(ids), 400):
                chunk = ids[chunk_start:chunk_start + 400]
                marks = ",".join("?" * len(chunk))
                rows = self.conn.execute(
                    f"SELECT id FROM items WHERE id IN ({marks})", tuple(chunk)
                ).fetchall()
                found.update(r["id"] for r in rows)
            return found

    def recent_fingerprints(self, days: int) -> List[Tuple[str, str, str]]:
        """(id, title, canonical_url) des items recents, pour le quasi-doublon."""
        with self._lock:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            rows = self.conn.execute(
                "SELECT id, title, canonical_url FROM items WHERE fetched_at >= ?", (since,)
            ).fetchall()
            return [(r["id"], r["title"] or "", r["canonical_url"] or "") for r in rows]

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------

    def save_items(self, items: Iterable[Item], in_digest_ids: Set[str] | None = None) -> int:
        with self._lock:
            if self.readonly:
                return 0
            in_digest_ids = in_digest_ids or set()
            rows = []
            for it in items:
                d = it.to_row()
                d["in_digest"] = 1 if it.id in in_digest_ids else 0
                rows.append(d)
            if not rows:
                return 0
            self.conn.executemany(
                """
                INSERT INTO items (id, source_id, source_name, source_type, home_category,
                                   category, title, url, canonical_url, raw_text, author,
                                   lang, published_at, fetched_at, score, summary_fr,
                                   summary_method, in_digest)
                VALUES (:id, :source_id, :source_name, :source_type, :home_category,
                        :category, :title, :url, :canonical_url, :raw_text, :author,
                        :lang, :published_at, :fetched_at, :score, :summary_fr,
                        :summary_method, :in_digest)
                ON CONFLICT(id) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    score      = MAX(items.score, excluded.score),
                    in_digest  = MAX(items.in_digest, excluded.in_digest)
                """,
                rows,
            )
            self.conn.commit()
            return len(rows)

    # ------------------------------------------------------------------
    # Digests
    # ------------------------------------------------------------------

    def save_digest(
        self,
        run_date: str,
        items: Sequence[Item],
        n_fetched: int,
        html_path: str = "",
        md_path: str = "",
        mail_sent: bool = False,
    ) -> int:
        with self._lock:
            if self.readonly:
                return -1
            cats = sorted({it.category for it in items})
            cur = self.conn.execute(
                """
                INSERT INTO digests (run_date, created_at, n_items, n_fetched,
                                     html_path, md_path, mail_sent, categories)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_date, _now(), len(items), n_fetched, html_path, md_path,
                 1 if mail_sent else 0, json.dumps(cats, ensure_ascii=False)),
            )
            digest_id = int(cur.lastrowid)
            self.conn.executemany(
                "INSERT OR REPLACE INTO digest_items (digest_id, item_id, position) VALUES (?, ?, ?)",
                [(digest_id, it.id, i) for i, it in enumerate(items)],
            )
            self.conn.commit()
            return digest_id

    def mark_mail_sent(self, digest_id: int) -> None:
        with self._lock:
            if self.readonly or digest_id < 0:
                return
            self.conn.execute("UPDATE digests SET mail_sent = 1 WHERE id = ?", (digest_id,))
            self.conn.commit()

    def history(self, limit: int = 30) -> List[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM digests ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()

    # ------------------------------------------------------------------
    # Cache d'embeddings (evite de recalculer a chaque run)
    # ------------------------------------------------------------------

    @staticmethod
    def embed_key(model: str, text: str) -> str:
        h = hashlib.sha1()
        h.update(model.encode("utf-8"))
        h.update(b"\x1f")
        h.update(text.encode("utf-8", "replace"))
        return h.hexdigest()

    def get_embeddings(self, keys: Sequence[str]) -> Dict[str, List[float]]:
        with self._lock:
            out: Dict[str, List[float]] = {}
            if not keys:
                return out
            for start in range(0, len(keys), 400):
                chunk = keys[start:start + 400]
                marks = ",".join("?" * len(chunk))
                for row in self.conn.execute(
                    f"SELECT key, vec FROM embeddings WHERE key IN ({marks})", tuple(chunk)
                ):
                    arr = array.array("f")
                    arr.frombytes(row["vec"])
                    out[row["key"]] = list(arr)
            return out

    def put_embeddings(self, model: str, pairs: Sequence[Tuple[str, List[float]]]) -> None:
        with self._lock:
            if not pairs:
                return
            rows = []
            for key, vec in pairs:
                arr = array.array("f", vec)
                rows.append((key, model, len(vec), arr.tobytes(), _now()))
            self.conn.executemany(
                "INSERT OR REPLACE INTO embeddings (key, model, dim, vec, created_at) VALUES (?,?,?,?,?)",
                rows,
            )
            self.conn.commit()

    def prune_embeddings(self, days: int = 60) -> int:
        with self._lock:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            cur = self.conn.execute("DELETE FROM embeddings WHERE created_at < ?", (cutoff,))
            self.conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------
    # Sante des sources
    # ------------------------------------------------------------------

    def record_fetch(self, rep: FetchReport) -> None:
        with self._lock:
            if self.readonly:
                return
            row = self.conn.execute(
                "SELECT consecutive_errors, total_runs, total_errors FROM source_health WHERE source_id = ?",
                (rep.source_id,),
            ).fetchone()
            prev_streak = row["consecutive_errors"] if row else 0
            total_runs = (row["total_runs"] if row else 0) + 1
            total_errors = (row["total_errors"] if row else 0) + (0 if rep.ok else 1)
            streak = 0 if rep.ok else prev_streak + 1
            now = _now()
            self.conn.execute(
                """
                INSERT INTO source_health (source_id, source_name, last_run, last_ok,
                                           last_error, consecutive_errors, total_runs,
                                           total_errors, last_n_items)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_name        = excluded.source_name,
                    last_run           = excluded.last_run,
                    last_ok            = COALESCE(excluded.last_ok, source_health.last_ok),
                    last_error         = excluded.last_error,
                    consecutive_errors = excluded.consecutive_errors,
                    total_runs         = excluded.total_runs,
                    total_errors       = excluded.total_errors,
                    last_n_items       = excluded.last_n_items
                """,
                (rep.source_id, rep.source_name, now, now if rep.ok else None,
                 rep.error, streak, total_runs, total_errors, rep.n_items),
            )
            self.conn.commit()

    def health(self) -> List[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM source_health ORDER BY consecutive_errors DESC, source_id"
            ).fetchall()

    def digest_items_since(self, days: int) -> List[Any]:
        """Items retenus dans les digests des N derniers jours, mieux notes d'abord."""
        with self._lock:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            return self.conn.execute(
                "SELECT * FROM items WHERE in_digest = 1 AND fetched_at >= ? "
                "ORDER BY score DESC", (since,)
            ).fetchall()

    def last_digest_items(self) -> Tuple[Optional[Any], List[Any]]:
        """(ligne digest, items) du dernier digest genere."""
        with self._lock:
            digest = self.conn.execute(
                "SELECT * FROM digests ORDER BY created_at DESC LIMIT 1").fetchone()
            if digest is None:
                return None, []
            rows = self.conn.execute(
                "SELECT i.* FROM items i "
                "JOIN digest_items d ON d.item_id = i.id "
                "WHERE d.digest_id = ? ORDER BY d.position", (digest["id"],)
            ).fetchall()
            return digest, rows

    # ------------------------------------------------------------------
    # Cache de secours par source (Reddit 429, flux momentanement HS)
    # ------------------------------------------------------------------

    def cache_source(self, source_id: str, payload: List[Dict[str, Any]]) -> None:
        with self._lock:
            if self.readonly:
                return
            self.conn.execute(
                "INSERT OR REPLACE INTO source_cache (source_id, payload, cached_at) VALUES (?,?,?)",
                (source_id, json.dumps(payload, ensure_ascii=False), _now()),
            )
            self.conn.commit()

    def read_source_cache(self, source_id: str, max_age_hours: float = 48.0
                          ) -> Optional[List[Dict[str, Any]]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT payload, cached_at FROM source_cache WHERE source_id = ?", (source_id,)
            ).fetchone()
            if not row:
                return None
            try:
                cached_at = datetime.fromisoformat(row["cached_at"])
            except ValueError:
                return None
            age_h = (datetime.now(timezone.utc) - cached_at).total_seconds() / 3600.0
            if age_h > max_age_hours:
                return None
            try:
                return json.loads(row["payload"])
            except json.JSONDecodeError:
                return None

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Migrations
    # ------------------------------------------------------------------

    def _migrate(self) -> None:
        """Reconstitue le journal des mails a partir des digests existants.

        Avant l'interface web, un envoi etait note par digests.mail_sent. Sans
        cette reprise, le premier envoi agrege croirait qu'aucun mail n'est
        jamais parti et renverrait tout l'historique.
        """
        with self._lock:
            done = self.conn.execute(
                "SELECT 1 FROM kv WHERE key = 'migration.mails_backfill'").fetchone()
            if done:
                return
            rows = self.conn.execute(
                "SELECT * FROM digests WHERE mail_sent = 1 ORDER BY created_at").fetchall()
            for d in rows:
                kind = "weekly" if str(d["run_date"]).startswith("semaine-") else "digest"
                cur = self.conn.execute(
                    "INSERT INTO mails (kind, sent_at, period_start, period_end, subject, "
                    "recipient, n_items) VALUES (?,?,?,?,?,?,?)",
                    (kind, d["created_at"], d["created_at"], d["created_at"],
                     f"(repris) {d['run_date']}", "", d["n_items"]))
                mail_id = int(cur.lastrowid)
                self.conn.execute(
                    "INSERT OR IGNORE INTO mail_items (mail_id, item_id, position) "
                    "SELECT ?, item_id, position FROM digest_items WHERE digest_id = ?",
                    (mail_id, d["id"]))
            self.conn.execute(
                "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?,?,?)",
                ("migration.mails_backfill", str(len(rows)), _now()))
            self.conn.commit()

    # ------------------------------------------------------------------
    # Cle / valeur
    # ------------------------------------------------------------------

    def kv_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        # Volontairement ecrit meme en readonly : l'etat du planificateur et
        # des taches lancees depuis l'interface n'est pas une donnee metier.
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?,?,?)",
                (key, value, _now()))
            self.conn.commit()

    # ------------------------------------------------------------------
    # Journal des mails
    # ------------------------------------------------------------------

    def last_mail(self, kinds: Sequence[str] = ("digest",)) -> Optional[Any]:
        with self._lock:
            marks = ",".join("?" * len(kinds))
            return self.conn.execute(
                f"SELECT * FROM mails WHERE kind IN ({marks}) ORDER BY sent_at DESC LIMIT 1",
                tuple(kinds)).fetchone()

    def log_mail(self, kind: str, subject: str, recipient: str,
                 items: Sequence[Item], period_start: str, period_end: str) -> int:
        if self.readonly:
            return -1
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO mails (kind, sent_at, period_start, period_end, subject, "
                "recipient, n_items) VALUES (?,?,?,?,?,?,?)",
                (kind, _now(), period_start, period_end, subject, recipient, len(items)))
            mail_id = int(cur.lastrowid)
            self.conn.executemany(
                "INSERT OR IGNORE INTO mail_items (mail_id, item_id, position) VALUES (?,?,?)",
                [(mail_id, it.id, i) for i, it in enumerate(items)])
            ids = [it.id for it in items]
            for start in range(0, len(ids), 400):
                chunk = ids[start:start + 400]
                marks = ",".join("?" * len(chunk))
                self.conn.execute(
                    f"UPDATE digests SET mail_sent = 1 WHERE id IN ("
                    f"SELECT DISTINCT digest_id FROM digest_items WHERE item_id IN ({marks}))",
                    tuple(chunk))
            self.conn.commit()
            return mail_id

    def unmailed_digest_items(self, since_iso: str,
                              mail_kinds: Sequence[str] = ("digest",)) -> List[Any]:
        """Items des digests quotidiens crees apres `since_iso` et jamais envoyes."""
        with self._lock:
            marks = ",".join("?" * len(mail_kinds))
            return self.conn.execute(
                f"""
                SELECT i.*, MIN(d.created_at) AS digest_created_at
                FROM items i
                JOIN digest_items di ON di.item_id = i.id
                JOIN digests d       ON d.id = di.digest_id
                WHERE d.created_at > ?
                  AND d.run_date NOT LIKE 'semaine-%'
                  AND i.id NOT IN (
                      SELECT mi.item_id FROM mail_items mi
                      JOIN mails m ON m.id = mi.mail_id
                      WHERE m.kind IN ({marks}))
                GROUP BY i.id
                ORDER BY i.score DESC
                """,
                (since_iso, *mail_kinds)).fetchall()

    def mails(self, limit: int = 30) -> List[Any]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM mails ORDER BY sent_at DESC LIMIT ?", (limit,)).fetchall()

    # ------------------------------------------------------------------
    # Lecture pour l'interface web
    # ------------------------------------------------------------------

    def list_digests(self, limit: int = 120) -> List[Any]:
        with self._lock:
            return self.conn.execute(
                """
                SELECT d.*,
                       (SELECT GROUP_CONCAT(cat || ':' || n) FROM (
                            SELECT i.category AS cat, COUNT(*) AS n
                            FROM digest_items di JOIN items i ON i.id = di.item_id
                            WHERE di.digest_id = d.id GROUP BY i.category)) AS cat_counts
                FROM digests d
                ORDER BY d.created_at DESC
                LIMIT ?
                """, (limit,)).fetchall()

    def get_digest(self, digest_id: int) -> Tuple[Optional[Any], List[Any]]:
        with self._lock:
            digest = self.conn.execute(
                "SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
            if digest is None:
                return None, []
            rows = self.conn.execute(
                """
                SELECT i.*,
                       EXISTS(SELECT 1 FROM mail_items mi WHERE mi.item_id = i.id) AS mailed
                FROM items i JOIN digest_items di ON di.item_id = i.id
                WHERE di.digest_id = ? ORDER BY di.position
                """, (digest_id,)).fetchall()
            return digest, rows

    def latest_digest_id(self, daily_only: bool = True) -> Optional[int]:
        with self._lock:
            sql = "SELECT id FROM digests"
            if daily_only:
                sql += " WHERE run_date NOT LIKE 'semaine-%'"
            row = self.conn.execute(sql + " ORDER BY created_at DESC LIMIT 1").fetchone()
            return int(row["id"]) if row else None

    def neighbour_digests(self, digest_id: int) -> Tuple[Optional[int], Optional[int]]:
        """(precedent, suivant) parmi les digests quotidiens."""
        with self._lock:
            cur = self.conn.execute(
                "SELECT created_at FROM digests WHERE id = ?", (digest_id,)).fetchone()
            if cur is None:
                return None, None
            prev_row = self.conn.execute(
                "SELECT id FROM digests WHERE created_at < ? AND run_date NOT LIKE 'semaine-%' "
                "ORDER BY created_at DESC LIMIT 1", (cur["created_at"],)).fetchone()
            next_row = self.conn.execute(
                "SELECT id FROM digests WHERE created_at > ? AND run_date NOT LIKE 'semaine-%' "
                "ORDER BY created_at ASC LIMIT 1", (cur["created_at"],)).fetchone()
            return (int(prev_row["id"]) if prev_row else None,
                    int(next_row["id"]) if next_row else None)

    def category_counts_since(self, days: int) -> Dict[str, int]:
        with self._lock:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            rows = self.conn.execute(
                """
                SELECT i.category AS cat, COUNT(DISTINCT i.id) AS n
                FROM items i JOIN digest_items di ON di.item_id = i.id
                JOIN digests d ON d.id = di.digest_id
                WHERE d.created_at >= ? AND d.run_date NOT LIKE 'semaine-%'
                GROUP BY i.category
                """, (since,)).fetchall()
            return {r["cat"]: int(r["n"]) for r in rows}

    def stats(self) -> Dict[str, int]:
        with self._lock:
            def one(sql: str) -> int:
                r = self.conn.execute(sql).fetchone()
                return int(r[0]) if r else 0

            return {
                "items": one("SELECT COUNT(*) FROM items"),
                "items_in_digest": one("SELECT COUNT(*) FROM items WHERE in_digest = 1"),
                "digests": one("SELECT COUNT(*) FROM digests"),
                "embeddings": one("SELECT COUNT(*) FROM embeddings"),
            }
