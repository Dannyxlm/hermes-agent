"""Private, device-scoped photo previews and OCR. Apple Photos owns originals."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from sqlite_support import read_only_db_uri

MAX_PREVIEW = 256 * 1024
MIN_FREE_BYTES = 5 * 1024**3
SCHEMA_VERSION = 2
_STATS_VERSION = "2"
_CACHE_SIZE_KIB = -16384  # 16 MiB page cache for multi-GB photo catalogs
_INITIALIZED = {}
_MIGRATION_LOCKS = {}
_GUARD = threading.Lock()
# How long a second writer waits for a migration before it is told to retry. The request pool has two
# workers, so one that waited for the whole backfill would leave none for reads.
_MIGRATION_WAIT = 1.0

_ROW_BYTES_NEW = "(length(new.preview)+length(CAST(new.text AS BLOB))+length(CAST(new.albums AS BLOB)))"
_ROW_BYTES_OLD = "(length(old.preview)+length(CAST(old.text AS BLOB))+length(CAST(old.albums AS BLOB)))"
_ROW_BYTES_P = "(length(p.preview)+length(CAST(p.text AS BLOB))+length(CAST(p.albums AS BLOB)))"

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS devices (
        id TEXT PRIMARY KEY, principal TEXT NOT NULL, profile TEXT NOT NULL,
        secret TEXT NOT NULL, enabled INTEGER NOT NULL, epoch TEXT,
        expected INTEGER NOT NULL DEFAULT 0, finished REAL, seen REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS manifest (
        device TEXT NOT NULL, asset TEXT NOT NULL, fingerprint TEXT NOT NULL,
        epoch TEXT NOT NULL, PRIMARY KEY(device,asset))""",
    "CREATE INDEX IF NOT EXISTS manifest_epoch ON manifest(device,epoch)",
    """CREATE TABLE IF NOT EXISTS photos (
        device TEXT NOT NULL, asset TEXT NOT NULL, fingerprint TEXT NOT NULL,
        created REAL NOT NULL, albums TEXT NOT NULL, text TEXT NOT NULL,
        favorite INTEGER NOT NULL, screenshot INTEGER NOT NULL,
        preview BLOB NOT NULL, PRIMARY KEY(device,asset))""",
    "CREATE INDEX IF NOT EXISTS photo_date ON photos(device,created DESC,asset)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS photo_text USING fts5(text, albums, content='photos', content_rowid='rowid')",
    """CREATE TRIGGER IF NOT EXISTS photo_insert AFTER INSERT ON photos BEGIN
        INSERT INTO photo_text(rowid,text,albums) VALUES(new.rowid,new.text,new.albums); END""",
    """CREATE TRIGGER IF NOT EXISTS photo_delete AFTER DELETE ON photos BEGIN
        INSERT INTO photo_text(photo_text,rowid,text,albums) VALUES('delete',old.rowid,old.text,old.albums); END""",
    """CREATE TRIGGER IF NOT EXISTS photo_update AFTER UPDATE ON photos BEGIN
        INSERT INTO photo_text(photo_text,rowid,text,albums) VALUES('delete',old.rowid,old.text,old.albums);
        INSERT INTO photo_text(rowid,text,albums) VALUES(new.rowid,new.text,new.albums); END""",
    """CREATE TABLE IF NOT EXISTS device_stats (
        device TEXT NOT NULL, epoch TEXT NOT NULL,
        photo_count INTEGER NOT NULL DEFAULT 0,
        storage_bytes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(device, epoch))""",
    "CREATE TABLE IF NOT EXISTS catalog_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"""CREATE TRIGGER IF NOT EXISTS photo_stats_insert AFTER INSERT ON photos BEGIN
        INSERT INTO device_stats(device, epoch, photo_count, storage_bytes)
        SELECT m.device, m.epoch, 1, {_ROW_BYTES_NEW}
        FROM manifest m
        WHERE m.device=new.device AND m.asset=new.asset AND m.fingerprint=new.fingerprint
        ON CONFLICT(device, epoch) DO UPDATE SET
            photo_count = photo_count + 1,
            storage_bytes = storage_bytes + excluded.storage_bytes; END""",
    f"""CREATE TRIGGER IF NOT EXISTS photo_stats_delete AFTER DELETE ON photos BEGIN
        UPDATE device_stats
        SET photo_count = photo_count - 1,
            storage_bytes = storage_bytes - {_ROW_BYTES_OLD}
        WHERE device=old.device
          AND epoch IN (SELECT m.epoch FROM manifest m WHERE m.device=old.device AND m.asset=old.asset AND m.fingerprint=old.fingerprint); END""",
    f"""CREATE TRIGGER IF NOT EXISTS photo_stats_update AFTER UPDATE ON photos BEGIN
        UPDATE device_stats
        SET photo_count = photo_count - 1,
            storage_bytes = storage_bytes - {_ROW_BYTES_OLD}
        WHERE device=old.device
          AND epoch IN (SELECT m.epoch FROM manifest m WHERE m.device=old.device AND m.asset=old.asset AND m.fingerprint=old.fingerprint);
        INSERT INTO device_stats(device, epoch, photo_count, storage_bytes)
        SELECT m.device, m.epoch, 1, {_ROW_BYTES_NEW}
        FROM manifest m
        WHERE m.device=new.device AND m.asset=new.asset AND m.fingerprint=new.fingerprint
        ON CONFLICT(device, epoch) DO UPDATE SET
            photo_count = photo_count + 1,
            storage_bytes = storage_bytes + excluded.storage_bytes; END""",
    f"""CREATE TRIGGER IF NOT EXISTS manifest_stats_insert AFTER INSERT ON manifest BEGIN
        INSERT INTO device_stats(device, epoch, photo_count, storage_bytes)
        SELECT new.device, new.epoch, 1, {_ROW_BYTES_P}
        FROM photos p
        WHERE p.device=new.device AND p.asset=new.asset AND p.fingerprint=new.fingerprint
        ON CONFLICT(device, epoch) DO UPDATE SET
            photo_count = photo_count + 1,
            storage_bytes = storage_bytes + excluded.storage_bytes; END""",
    f"""CREATE TRIGGER IF NOT EXISTS manifest_stats_delete AFTER DELETE ON manifest BEGIN
        UPDATE device_stats
        SET photo_count = photo_count - 1,
            storage_bytes = storage_bytes - (
                SELECT {_ROW_BYTES_P} FROM photos p
                WHERE p.device=old.device AND p.asset=old.asset AND p.fingerprint=old.fingerprint)
        WHERE device=old.device AND epoch=old.epoch
          AND EXISTS (SELECT 1 FROM photos p WHERE p.device=old.device AND p.asset=old.asset AND p.fingerprint=old.fingerprint); END""",
    f"""CREATE TRIGGER IF NOT EXISTS manifest_stats_update AFTER UPDATE ON manifest BEGIN
        UPDATE device_stats
        SET photo_count = photo_count - 1,
            storage_bytes = storage_bytes - (
                SELECT {_ROW_BYTES_P} FROM photos p
                WHERE p.device=old.device AND p.asset=old.asset AND p.fingerprint=old.fingerprint)
        WHERE device=old.device AND epoch=old.epoch
          AND EXISTS (SELECT 1 FROM photos p WHERE p.device=old.device AND p.asset=old.asset AND p.fingerprint=old.fingerprint);
        INSERT INTO device_stats(device, epoch, photo_count, storage_bytes)
        SELECT new.device, new.epoch, 1, {_ROW_BYTES_P}
        FROM photos p
        WHERE p.device=new.device AND p.asset=new.asset AND p.fingerprint=new.fingerprint
        ON CONFLICT(device, epoch) DO UPDATE SET
            photo_count = photo_count + 1,
            storage_bytes = storage_bytes + excluded.storage_bytes; END""",
)


_STATS_OBJECTS = (
    "catalog_meta", "device_stats",
    "photo_stats_insert", "photo_stats_delete", "photo_stats_update",
    "manifest_stats_insert", "manifest_stats_delete", "manifest_stats_update")


def _stats_ready(db):
    """Whether device_stats can be believed: backfilled by this version, and the table and every trigger
    that keeps it current are still there. The marker alone outlives a dropped table."""
    present = db.execute(
        f"SELECT count(*) FROM sqlite_master WHERE name IN ({','.join('?' for _ in _STATS_OBJECTS)})",
        _STATS_OBJECTS).fetchone()[0]
    return present == len(_STATS_OBJECTS) and db.execute(
        "SELECT 1 FROM catalog_meta WHERE key='stats_version' AND value=?", (_STATS_VERSION,)).fetchone() is not None


def _rebuild_stats(db, device=None):
    """Recompute device_stats from the rows themselves, for one device or all of them."""
    only, args = ("", ()) if device is None else (" WHERE p.device=?", (device,))
    db.execute("DELETE FROM device_stats" + only.replace("p.", ""), args)
    db.execute(
        f"""INSERT INTO device_stats(device, epoch, photo_count, storage_bytes)
        SELECT m.device, m.epoch, count(*), coalesce(sum({_ROW_BYTES_P}), 0)
        FROM photos p
        JOIN manifest m ON m.device=p.device AND m.asset=p.asset AND m.fingerprint=p.fingerprint{only}
        GROUP BY m.device, m.epoch""", args)


def _catalog_identity(path):
    if not path.is_file():
        return None
    stat = path.stat()
    return (SCHEMA_VERSION, stat.st_dev, stat.st_ino)


class PhotoError(ValueError):
    pass


class PhotoStorageFull(PhotoError):
    pass


class PhotoResetRequired(PhotoError):
    pass


class PhotoBusy(PhotoError):
    """The catalog is being upgraded; the same write succeeds shortly."""


def token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise PhotoError("Invalid identifier")
    return value


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise PhotoError("Invalid date")
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise PhotoError("Invalid count")
    return value


class PhotoCatalog:
    def __init__(self, path: Path, free_bytes=None, *, pooled=False):
        self._pooled = pooled
        self._connections = {}
        self._locks = {False: threading.Lock(), True: threading.Lock()}
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.free_bytes = free_bytes or (
            lambda: shutil.disk_usage(self.path.parent).free
        )
        if _catalog_identity(self.path) is None:
            self._migrate()
        # An existing catalog is opened by whoever uses it: a read needs neither a writable open nor the
        # current schema, and must not wait for either.
        self._identity = _catalog_identity(self.path)

    def current(self):
        return self._identity == _catalog_identity(self.path)

    def close(self):
        for readonly, lock in self._locks.items():
            with lock:
                db = self._connections.pop(readonly, None)
                if db is not None:
                    db.close()

    def _migrate(self):
        """Bring the schema up to date, once per catalog file and process, by one writer at a time."""
        key = str(self.path.absolute())

        def current():
            identity = _catalog_identity(self.path)
            return identity is not None and _INITIALIZED.get(key) == identity

        if current():
            return
        with _GUARD:
            lock = _MIGRATION_LOCKS.setdefault(key, threading.Lock())
        if not lock.acquire(timeout=_MIGRATION_WAIT):
            raise PhotoBusy("Photo catalog is being upgraded")
        try:
            if not current():
                self._initialize()
                _INITIALIZED[key] = _catalog_identity(self.path)
        finally:
            lock.release()

    def _initialize(self):
        # One transaction: no other connection ever sees triggers without their baseline.
        with self._transaction(readonly=False) as db:
            ready = _stats_ready(db)
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)
            if not ready:
                _rebuild_stats(db)
                db.execute(
                    "INSERT OR REPLACE INTO catalog_meta(key, value) VALUES('stats_version', ?)",
                    (_STATS_VERSION,),
                )
        self.path.chmod(0o600)

    def _connect(self, readonly):
        # health: allow HX015 -- private catalog.sqlite3, never a byte-probed state.db
        db = sqlite3.connect(
            read_only_db_uri(self.path) if readonly else self.path,
            uri=readonly, timeout=15, isolation_level=None, check_same_thread=not self._pooled)
        try:
            db.row_factory = sqlite3.Row
            if not readonly:
                db.execute("PRAGMA journal_mode = WAL")
                # Without this a REPLACE removes the old row without firing its delete triggers, and
                # device_stats and photo_text both keep counting it.
                db.execute("PRAGMA recursive_triggers = ON")
            db.execute("PRAGMA secure_delete = FAST")
            db.execute(f"PRAGMA cache_size = {_CACHE_SIZE_KIB}")
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def connection(self, readonly=False):
        if not readonly:
            self._migrate()
        with self._transaction(readonly) as db:
            yield db

    @contextmanager
    def _transaction(self, readonly):
        # One exclusive checkout per mode. A WAL reader can run beside the writer.
        with self._locks[readonly]:
            db = self._connections.get(readonly) or self._connect(readonly)
            try:
                db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                yield db
                db.commit()
            except BaseException:
                # Discard even if rollback itself fails. Never lend a dirty transaction.
                self._connections.pop(readonly, None)
                try:
                    db.rollback()
                finally:
                    db.close()
                raise
            else:
                if self._pooled:
                    self._connections[readonly] = db
                else:
                    db.close()

    def _device(self, db, device, profile, principal=None, secret=None, disabled=False):
        try:
            if device != str(uuid.UUID(device)):
                raise ValueError("Noncanonical device")
        except (ValueError, TypeError, AttributeError) as exc:
            raise PhotoError("Invalid device") from exc
        row = db.execute("SELECT * FROM devices WHERE id=?", (device,)).fetchone()
        if (
            not row
            or row["profile"] != profile
            or (not disabled and not row["enabled"])
            or (principal is not None and row["principal"] != principal)
            or (
                secret is not None
                and not hmac.compare_digest(
                    row["secret"], hashlib.sha256(token(secret).encode()).hexdigest()
                )
            )
        ):
            raise PhotoError("Device unavailable")
        return row

    def register(self, principal, profile, device, secret):
        try:
            if device != str(uuid.UUID(device)):
                raise ValueError("Noncanonical device")
        except (ValueError, TypeError, AttributeError) as exc:
            raise PhotoError("Invalid device") from exc
        digest = hashlib.sha256(token(secret).encode()).hexdigest()
        with self.connection() as db:
            if db.execute("SELECT 1 FROM devices WHERE id=?", (device,)).fetchone():
                self._device(db, device, profile, principal, secret)
            else:
                db.execute(
                    "INSERT INTO devices(id,principal,profile,secret,enabled,seen) VALUES(?,?,?,?,1,?)",
                    (device, principal, profile, digest, time.time()),
                )
        return self.status(profile, device, principal)

    def rebind(self, principal, profile, device, secret):
        """Explicit owner-authorized migration; prove the old device secret first.

        Disabled rows are tombstones, never revived. Catalog/epochs stay intact.
        """
        with self.connection() as db:
            self._device(db, device, profile, secret=secret)
            db.execute("UPDATE devices SET principal=? WHERE id=?", (principal, device))
        return self.status(profile, device, principal)

    def _epoch(self, db, device, profile, principal, secret, epoch):
        row = self._device(db, device, profile, principal, token(secret))
        if not isinstance(epoch, str) or not epoch or row["epoch"] != epoch:
            raise PhotoError("Sync superseded")
        return row

    def begin(self, principal, profile, device, secret, count):
        count = integer(count, 0, 10_000_000)
        epoch = str(uuid.uuid4())
        with self.connection() as db:
            self._device(db, device, profile, principal, token(secret))
            db.execute(
                "UPDATE devices SET epoch=?,expected=?,finished=NULL,seen=? WHERE id=?",
                (epoch, count, time.time(), device),
            )
        return {"ok": True, "protocol_version": 1, "epoch": epoch}

    @staticmethod
    def _manifest_pairs(items):
        if not isinstance(items, list) or len(items) > 500:
            raise PhotoError("Invalid manifest")
        pairs = [
            (token(a.get("id")), token(a.get("fingerprint")))
            for a in items
            if isinstance(a, dict)
        ]
        if len(pairs) != len(items) or len({a for a, _ in pairs}) != len(pairs):
            raise PhotoError("Invalid manifest")
        return pairs

    @staticmethod
    def _write_manifest(db, device, epoch, pairs):
        missing = []
        for asset, fingerprint in pairs:
            db.execute(
                "INSERT INTO manifest VALUES(?,?,?,?) ON CONFLICT(device,asset) DO UPDATE SET fingerprint=excluded.fingerprint,epoch=excluded.epoch",
                (device, asset, fingerprint, epoch),
            )
            old = db.execute(
                "SELECT fingerprint FROM photos WHERE device=? AND asset=?",
                (device, asset),
            ).fetchone()
            if not old or old["fingerprint"] != fingerprint:
                missing.append(asset)
        return missing

    def manifest(self, principal, profile, device, secret, epoch, items):
        pairs = self._manifest_pairs(items)
        with self.connection() as db:
            self._epoch(db, device, profile, principal, secret, epoch)
            missing = self._write_manifest(db, device, epoch, pairs)
        return {"ok": True, "protocol_version": 1, "missing": missing}

    def delta(self, principal, profile, device, secret, epoch, upserts, deletes):
        pairs = self._manifest_pairs(upserts)
        if not isinstance(deletes, list) or len(pairs) + len(deletes) > 500:
            raise PhotoError("Invalid delta")
        removed = {token(asset) for asset in deletes}
        if len(removed) != len(deletes) or removed.intersection(asset for asset, _ in pairs):
            raise PhotoError("Invalid delta")
        with self.connection() as db:
            row = self._device(db, device, profile, principal, token(secret))
            if not isinstance(epoch, str) or not epoch or row["epoch"] != epoch or row["finished"] is None:
                raise PhotoResetRequired("reset_required")
            db.executemany(
                "DELETE FROM manifest WHERE device=? AND asset=?", ((device, asset) for asset in deletes)
            )
            db.executemany(
                "DELETE FROM photos WHERE device=? AND asset=?", ((device, asset) for asset in deletes)
            )
            missing = self._write_manifest(db, device, epoch, pairs)
            db.execute(
                "UPDATE devices SET expected=(SELECT count(*) FROM manifest WHERE device=? AND epoch=?) WHERE id=?",
                (device, epoch, device),
            )
        return {"ok": True, "epoch": epoch, "missing": missing,
                "applied": {"upserts": len(pairs), "deletes": len(deletes)}}

    def put(self, principal, profile, device, secret, epoch, item):
        if not isinstance(item, dict):
            raise PhotoError("Invalid photo")
        asset, fingerprint = token(item.get("id")), token(item.get("fingerprint"))
        created = number(item.get("created"))
        albums, text = item.get("albums"), item.get("text")
        if (
            not isinstance(text, str)
            or len(text.encode()) > 65536
            or not isinstance(albums, list)
            or len(albums) > 100
            or any(not isinstance(a, str) or len(a) > 1000 for a in albums)
            or type(item.get("favorite")) is not bool
            or type(item.get("screenshot")) is not bool
        ):
            raise PhotoError("Invalid metadata")
        encoded = item.get("preview")
        if not isinstance(encoded, str) or len(encoded) > 350000:
            raise PhotoError("Invalid preview")
        try:
            preview = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise PhotoError("Invalid preview") from exc
        if (
            not 4 <= len(preview) <= MAX_PREVIEW
            or not preview.startswith(b"\xff\xd8\xff")
            or not preview.endswith(b"\xff\xd9")
        ):
            raise PhotoError("Invalid JPEG preview")
        if self.free_bytes() < MIN_FREE_BYTES + len(preview) * 3:
            raise PhotoStorageFull("Server storage low; sync paused")
        with self.connection() as db:
            self._epoch(db, device, profile, principal, secret, epoch)
            authorized = db.execute(
                "SELECT 1 FROM manifest WHERE device=? AND asset=? AND fingerprint=? AND epoch=?",
                (device, asset, fingerprint, epoch),
            ).fetchone()
            if not authorized:
                raise PhotoError("Photo not in authorized manifest")
            db.execute(
                """INSERT INTO photos VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(device,asset) DO UPDATE SET
                fingerprint=excluded.fingerprint,created=excluded.created,albums=excluded.albums,text=excluded.text,
                favorite=excluded.favorite,screenshot=excluded.screenshot,preview=excluded.preview""",
                (
                    device,
                    asset,
                    fingerprint,
                    created,
                    json.dumps(albums, ensure_ascii=False),
                    text,
                    item["favorite"],
                    item["screenshot"],
                    preview,
                ),
            )
        return {"ok": True, "protocol_version": 1}

    def finish(self, principal, profile, device, secret, epoch):
        with self.connection() as db:
            row = self._epoch(db, device, profile, principal, secret, epoch)
            count = db.execute(
                "SELECT count(*) FROM manifest WHERE device=? AND epoch=?",
                (device, epoch),
            ).fetchone()[0]
            if count != row["expected"]:
                raise PhotoError("Manifest incomplete")
            db.execute(
                "DELETE FROM photos WHERE device=? AND asset NOT IN (SELECT asset FROM manifest WHERE device=? AND epoch=?)",
                (device, device, epoch),
            )
            db.execute(
                "DELETE FROM manifest WHERE device=? AND epoch!=?", (device, epoch)
            )
            # The one pass per sync that already walks the device: any drift in its counts ends here.
            _rebuild_stats(db, device)
            db.execute(
                "UPDATE devices SET finished=?,seen=? WHERE id=?",
                (time.time(), time.time(), device),
            )
        return self.status(profile, device, principal)

    @staticmethod
    def _visible():
        return " FROM photos p JOIN manifest m ON m.device=p.device AND m.asset=p.asset AND m.fingerprint=p.fingerprint JOIN devices d ON d.id=p.device AND d.epoch=m.epoch WHERE d.enabled=1 AND d.profile=? AND d.id=? "

    def _read_stats(self, db, row):
        if not _stats_ready(db):
            # Not migrated yet, or damaged since: count the rows until a writer has rebuilt the table.
            return db.execute(
                f"SELECT count(*),coalesce(sum({_ROW_BYTES_P}),0)" + self._visible(),
                (row["profile"], row["id"]),
            ).fetchone()
        stats = db.execute(
            "SELECT photo_count, storage_bytes FROM device_stats WHERE device=? AND epoch=?",
            (row["id"], row["epoch"]),
        ).fetchone()
        return (0, 0) if stats is None else (max(0, int(stats[0])), max(0, int(stats[1])))

    def _stats(self, db, row):
        epoch = row["epoch"]
        count, size = self._read_stats(db, row) if epoch else (0, 0)
        return {
            "id": row["id"],
            "count": count,
            "total": row["expected"],
            "storage_bytes": size,
            "last_sync": row["finished"],
            "complete": row["finished"] is not None and count == row["expected"],
            "epoch": epoch,
        }

    def status(self, profile, device, principal=None):
        with self.connection(readonly=True) as db:
            row = self._device(db, device, profile, principal)
            return {"ok": True, "protocol_version": 1, **self._stats(db, row)}

    def devices(self, profile):
        with self.connection(readonly=True) as db:
            return [
                self._stats(db, row)
                for row in db.execute(
                    "SELECT * FROM devices WHERE profile=? AND enabled=1 ORDER BY seen DESC",
                    (profile,),
                ).fetchall()
            ]

    def search(self, profile, device, query, principal=None):
        if not isinstance(query, dict):
            raise PhotoError("Invalid query")
        limit = integer(query.get("limit", 30), 1, 100)
        cursor = query.get("cursor")
        text = query.get("text", "")
        if not isinstance(text, str) or len(text) > 500:
            raise PhotoError("Invalid query")
        clauses = []
        args = [profile, device]
        words = re.findall(r"\w+", text, flags=re.UNICODE)
        if words:
            clauses.append(
                "p.rowid IN (SELECT rowid FROM photo_text WHERE photo_text MATCH ?)"
            )
            args.append(" AND ".join('"' + w + '"' for w in words))
        for key, op in [("after", ">="), ("before", "<")]:
            if key in query:
                clauses.append("p.created " + op + " ?")
                args.append(number(query[key]))
        for key in ["favorite", "screenshot"]:
            if key in query:
                if type(query[key]) is not bool:
                    raise PhotoError("Invalid filter")
                clauses.append("p." + key + "=?")
                args.append(query[key])
        with self.connection(readonly=True) as db:
            row = self._device(db, device, profile, principal)
            signature = hashlib.sha256(
                json.dumps(
                    {k: v for k, v in query.items() if k != "cursor"}, sort_keys=True
                ).encode()
            ).hexdigest()
            if cursor is not None:
                if not isinstance(cursor, str) or len(cursor) > 2048:
                    raise PhotoError("Invalid cursor")
                try:
                    page = json.loads(base64.b64decode(cursor, validate=True))
                    if (
                        page["epoch"] != row["epoch"]
                        or page["device"] != device
                        or page["query"] != signature
                    ):
                        raise PhotoError("Catalog changed; restart search")
                    created = number(page["created"])
                    asset = token(page["asset"])
                except (ValueError, TypeError, KeyError) as exc:
                    raise PhotoError("Invalid cursor") from exc
                clauses.append("(p.created < ? OR (p.created = ? AND p.asset > ?))")
                args.extend([created, created, asset])
            rows = db.execute(
                "SELECT p.asset AS id,p.created,p.albums,p.text,p.favorite,p.screenshot"
                + self._visible()
                + "".join(" AND " + c for c in clauses)
                + " ORDER BY p.created DESC,p.asset LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
            items = [
                {**dict(r), "albums": json.loads(r["albums"])} for r in rows[:limit]
            ]
            return {
                "ok": True,
                "protocol_version": 1,
                "items": items,
                "next_cursor": base64.b64encode(
                    json.dumps(
                        {
                            "epoch": row["epoch"],
                            "device": device,
                            "query": signature,
                            "created": items[-1]["created"],
                            "asset": items[-1]["id"],
                        }
                    ).encode()
                ).decode()
                if len(rows) > limit
                else None,
                "catalog": self._stats(db, row),
                "search_kind": "metadata_and_ocr",
            }

    def preview(self, profile, device, asset, principal=None):
        token(asset)
        with self.connection(readonly=True) as db:
            self._device(db, device, profile, principal)
            row = db.execute(
                "SELECT p.preview" + self._visible() + " AND p.asset=?",
                (profile, device, asset),
            ).fetchone()
            if not row:
                raise PhotoError("Photo unavailable")
            return row["preview"]

    def disconnect(self, principal, profile, device, secret):
        with self.connection() as db:
            self._device(db, device, profile, principal, token(secret), disabled=True)
            db.execute("UPDATE devices SET enabled=0 WHERE id=?", (device,))
            db.execute("DELETE FROM photos WHERE device=?", (device,))
            db.execute("DELETE FROM manifest WHERE device=?", (device,))
            db.execute("DELETE FROM device_stats WHERE device=?", (device,))
        return {"ok": True, "protocol_version": 1}
