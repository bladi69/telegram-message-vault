"""Durable archive and notification queue, keyed by connection/chat/message."""

import hashlib
import json
import os
import sqlite3
import time

from .vault import Vault, check_file


class Store:
    def __init__(self, vault: Vault, *, retention_days=7, max_bytes=1024**3, max_messages=50000):
        self.vault = vault
        self.retention_seconds = retention_days * 86400
        self.max_bytes = max_bytes
        self.max_messages = max_messages
        path = vault.root / "business.sqlite"
        if path.exists() or path.is_symlink():
            check_file(path)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA secure_delete=ON;
            PRAGMA journal_mode=DELETE;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS messages (
                connection TEXT NOT NULL, chat INTEGER NOT NULL, message INTEGER NOT NULL,
                received REAL NOT NULL, revision INTEGER NOT NULL, payload BLOB NOT NULL,
                media BLOB, media_state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(connection,chat,message)
            );
            CREATE TABLE IF NOT EXISTS outbox (
                connection TEXT NOT NULL, chat INTEGER NOT NULL, message INTEGER NOT NULL,
                kind TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(connection,chat,message,kind),
                FOREIGN KEY(connection,chat,message) REFERENCES messages ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS sent (
                connection TEXT NOT NULL, chat INTEGER NOT NULL, message INTEGER NOT NULL,
                kind TEXT NOT NULL, delivered REAL NOT NULL, PRIMARY KEY(connection,chat,message,kind)
            );
            CREATE TABLE IF NOT EXISTS connections (id TEXT PRIMARY KEY, payload BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        """)

    def close(self):
        self.db.close()

    @staticmethod
    def key(connection: str, chat: int, message: int) -> tuple:
        return connection, chat, message

    @staticmethod
    def purpose(key: tuple, name: str) -> str:
        digest = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
        return f"business:{name}:{digest}"

    def get(self, key: tuple):
        return self.db.execute("SELECT * FROM messages WHERE connection=? AND chat=? AND message=?", key).fetchone()

    def record(self, row):
        key = self.key(row["connection"], row["chat"], row["message"])
        return json.loads(self.vault.decrypt(row["payload"], self.purpose(key, "message")))

    def media(self, row):
        if row["media"] is None:
            return None
        key = self.key(row["connection"], row["chat"], row["message"])
        return self.vault.decrypt(row["media"], self.purpose(key, f"media:{row['revision']}"))

    def put(self, key: tuple, record: dict, state: str, *, from_reply=False):
        old = self.get(key)
        if self.was_sent(key, "deleted") or (old and old["deleted"]):
            return
        # A nested original message must not replace a newer edit or re-download
        # bytes we already have. Poll replays are likewise idempotent.
        if old:
            saved = self.record(old)
            if from_reply:
                if old["media_state"] == "ready":
                    return
                # A reply can expose a fresh file handle after an earlier failure.
                # Keep the latest text but use the newly provided attachment.
                record = {**saved, "media": record["media"]}
                if old["media_state"] == "pending" and saved == record:
                    with self.db:
                        self.db.execute("UPDATE messages SET next_attempt=0 WHERE connection=? AND chat=? AND message=?", key)
                    return
            elif saved == record:
                return
        revision = old["revision"] + 1 if old else 1
        encrypted = self.vault.encrypt(json.dumps(record, ensure_ascii=False).encode(), self.purpose(key, "message"))
        with self.db:
            self.db.execute("""INSERT INTO messages
                (connection,chat,message,received,revision,payload,media_state) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(connection,chat,message) DO UPDATE SET revision=excluded.revision,
                payload=excluded.payload,media=NULL,media_state=excluded.media_state,attempts=0,next_attempt=0""",
                (*key, time.time(), revision, encrypted, state))
        self.enforce_quota()

    def queue(self, key: tuple, kind: str):
        if self.was_sent(key, kind) or self.get(key) is None:
            return
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO outbox(connection,chat,message,kind) VALUES (?,?,?,?)", (*key, kind))

    def cancel_reply(self, key: tuple):
        # Keep the archive and deletion queue; only suppress the immediate copy.
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE connection=? AND chat=? AND message=? AND kind='reply'", key)

    def queued(self, key: tuple, kind: str) -> bool:
        return self.db.execute("SELECT 1 FROM outbox WHERE connection=? AND chat=? AND message=? AND kind=?",
                               (*key, kind)).fetchone() is not None

    def reply_rows(self):
        return self.db.execute("SELECT m.* FROM messages m JOIN outbox o USING(connection,chat,message) "
                               "WHERE o.kind='reply'").fetchall()

    def mark_deleted(self, key: tuple):
        with self.db:
            self.db.execute("UPDATE messages SET deleted=1 WHERE connection=? AND chat=? AND message=?", key)
        self.queue(key, "deleted")

    def was_sent(self, key: tuple, kind: str) -> bool:
        return self.db.execute("SELECT 1 FROM sent WHERE connection=? AND chat=? AND message=? AND kind=?", (*key, kind)).fetchone() is not None

    def next_download(self):
        return self.db.execute("""SELECT m.* FROM messages m WHERE media_state='pending' AND next_attempt<=?
            ORDER BY EXISTS(SELECT 1 FROM outbox o WHERE o.connection=m.connection AND o.chat=m.chat
                            AND o.message=m.message AND o.kind='reply') DESC,
                     deleted DESC,received LIMIT 1""", (time.time(),)).fetchone()

    def finish_media(self, key: tuple, revision: int, *, data=None, state="unavailable", retry_after=None):
        row = self.get(key)
        if not row or row["revision"] != revision:
            return
        encrypted = None
        if data is not None:
            encrypted = self.vault.encrypt(data, self.purpose(key, f"media:{revision}"))
            state = "ready"
            if len(encrypted) + len(row["payload"]) > self.max_bytes:
                encrypted, state = None, "quota"
        attempts = row["attempts"] + 1
        if retry_after is not None and attempts < 3:
            state = "pending"
        with self.db:
            self.db.execute("""UPDATE messages SET media=?,media_state=?,attempts=?,next_attempt=?
                               WHERE connection=? AND chat=? AND message=? AND revision=?""",
                            (encrypted, state, attempts, time.time() + (retry_after or 0), *key, revision))
        self.enforce_quota()

    def next_notification(self):
        return self.db.execute("""SELECT m.*,o.kind,o.step FROM outbox o JOIN messages m USING(connection,chat,message)
            WHERE m.media_state!='pending' AND o.next_attempt<=? ORDER BY m.received,o.kind LIMIT 1""",
                               (time.time(),)).fetchone()

    def advance(self, key: tuple, kind: str, step: int):
        with self.db:
            self.db.execute("UPDATE outbox SET step=? WHERE connection=? AND chat=? AND message=? AND kind=?",
                            (step, *key, kind))

    def retry_notification(self, key: tuple, kind: str, delay: int):
        with self.db:
            self.db.execute("UPDATE outbox SET next_attempt=? WHERE connection=? AND chat=? AND message=? AND kind=?",
                            (time.time() + delay, *key, kind))

    def complete(self, key: tuple, kind: str):
        row = self.get(key)
        with self.db:
            # A failed manual save may be retried by another explicit reply.
            if kind == "deleted" or (row and row["media_state"] == "ready"):
                self.db.execute("INSERT OR REPLACE INTO sent VALUES (?,?,?,?,?)", (*key, kind, time.time()))
            self.db.execute("DELETE FROM outbox WHERE connection=? AND chat=? AND message=? AND kind=?", (*key, kind))
            if kind == "deleted":
                self.db.execute("DELETE FROM messages WHERE connection=? AND chat=? AND message=?", key)

    def connection(self, connection_id: str):
        row = self.db.execute("SELECT payload FROM connections WHERE id=?", (connection_id,)).fetchone()
        if row:
            return json.loads(self.vault.decrypt(row[0], f"connection:{connection_id}"))

    def save_connection(self, connection: dict):
        connection_id = connection["id"]
        payload = self.vault.encrypt(json.dumps(connection).encode(), f"connection:{connection_id}")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO connections VALUES (?,?)", (connection_id, payload))

    def connections(self):
        return [row[0] for row in self.db.execute("SELECT id FROM connections")]

    def purge_connection(self, connection_id: str):
        with self.db:
            self.db.execute("DELETE FROM messages WHERE connection=?", (connection_id,))
            self.db.execute("DELETE FROM sent WHERE connection=?", (connection_id,))
            self.db.execute("DELETE FROM connections WHERE id=?", (connection_id,))

    def offset(self):
        row = self.db.execute("SELECT value FROM state WHERE name='offset'").fetchone()
        last = self.db.execute("SELECT value FROM state WHERE name='last_update'").fetchone()
        # Telegram may randomize update IDs after a week without updates. A stale
        # persisted offset must not discard the next lower-numbered update.
        if not last or time.time() - last[0] >= 7 * 86400 - 3600:
            return None
        return row[0] if row else None

    def set_offset(self, value: int):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES ('offset',?)", (value,))
            self.db.execute("INSERT OR REPLACE INTO state VALUES ('last_update',?)", (int(time.time()),))

    def usage(self):
        return self.db.execute("SELECT COALESCE(SUM(length(payload)+COALESCE(length(media),0)),0) FROM messages").fetchone()[0]

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    def enforce_quota(self):
        while self.usage() > self.max_bytes or self.count() > self.max_messages:
            row = self.db.execute("SELECT connection,chat,message FROM messages ORDER BY received LIMIT 1").fetchone()
            if row is None:
                break
            with self.db:
                self.db.execute("DELETE FROM messages WHERE connection=? AND chat=? AND message=?", tuple(row))

    def expire(self, *, now=None):
        cutoff = (time.time() if now is None else now) - self.retention_seconds
        with self.db:
            self.db.execute("DELETE FROM messages WHERE received<?", (cutoff,))
            self.db.execute("DELETE FROM sent WHERE delivered<?", (cutoff,))
        self.enforce_quota()
        self.db.execute("VACUUM")
