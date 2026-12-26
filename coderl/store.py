"""Durable job queue, delivery deduplication and repository-scoped feedback."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews(
    id TEXT PRIMARY KEY, repo TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, revision TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL, ready_at BIGINT NOT NULL, attempts INTEGER NOT NULL,
    lease TEXT NOT NULL, created BIGINT NOT NULL, updated BIGINT NOT NULL,
    result TEXT NOT NULL, error TEXT NOT NULL, published TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS recent_reviews ON reviews(repo, created DESC);
CREATE INDEX IF NOT EXISTS ready_jobs ON reviews(state, ready_at);
CREATE TABLE IF NOT EXISTS feedback(
    review TEXT NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    finding INTEGER NOT NULL, repo TEXT NOT NULL, path TEXT NOT NULL, rule TEXT NOT NULL,
    decision TEXT NOT NULL, note TEXT NOT NULL, author TEXT NOT NULL, created BIGINT NOT NULL,
    PRIMARY KEY(review, finding)
);
CREATE INDEX IF NOT EXISTS recent_feedback ON feedback(repo, created DESC);
CREATE TABLE IF NOT EXISTS deliveries(
    id TEXT PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS audit(
    id TEXT PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    finding INTEGER NOT NULL, decision TEXT NOT NULL, author TEXT NOT NULL, created BIGINT NOT NULL
)
"""


def now():
    return int(time.time())


class Store:
    def __init__(self, path=None):
        self.dsn = str(path or os.getenv("CODERL_DB", ".coderl/reviews.db"))
        self.pg = self.dsn.startswith(("postgresql://", "postgres://"))
        if not self.pg:
            if self.dsn == ":memory:":
                raise ValueError("use a persistent database file")
            path = Path(self.dsn)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.touch(mode=0o600, exist_ok=True)
            with self.connection() as db:
                db.execute("PRAGMA journal_mode=WAL")
        with self.connection(True) as db:
            if self.pg:
                db.execute("SELECT pg_advisory_xact_lock(172635498)")
            for statement in SCHEMA.split(";"):
                db.execute(statement)

    @contextmanager
    def connection(self, write=False):
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row
            db = psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)
        else:
            db = sqlite3.connect(self.dsn, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            db.commit()
        finally:
            db.close()

    def sql(self, db, query, *args):
        return db.execute(query.replace("?", "%s") if self.pg else query, args)

    def enqueue(self, repo, kind, title, revision, payload, *, key=None, delivery=None, immediate=False):
        rid = uuid.uuid5(uuid.NAMESPACE_URL, key).hex if key else uuid.uuid4().hex
        ts = now()
        with self.connection(True) as db:
            if delivery:
                row = self.sql(db, "SELECT review FROM deliveries WHERE id=?", delivery).fetchone()
                if row:
                    return row["review"], False
            if kind == "manual":
                limit = self.sql(db, "SELECT count(*) AS n FROM reviews WHERE repo=? AND state IN ('queued','running')",
                                 repo).fetchone()["n"]
                if limit >= 20:
                    raise ValueError("queue full")
            inserted = self.sql(db, """INSERT INTO reviews
                (id,repo,kind,title,revision,payload,state,ready_at,attempts,lease,created,updated,result,error)
                VALUES (?,?,?,?,?,?,'queued',?,0,'',?,?,'{}','') ON CONFLICT(id) DO NOTHING""",
                rid, repo, kind, title[:180], revision, json.dumps(payload), ts, ts, ts).rowcount
            if immediate and inserted:
                self.sql(db, "UPDATE reviews SET state='running',attempts=1,lease=?,ready_at=? WHERE id=?",
                         rid, ts+1200, rid)
            if delivery:
                self.sql(db, "INSERT INTO deliveries VALUES(?,?) ON CONFLICT(id) DO NOTHING", delivery, rid)
            return rid, bool(inserted)

    def claim(self, lease_seconds=600):
        ts, lease = now(), uuid.uuid4().hex
        with self.connection(True) as db:
            self.sql(db, """UPDATE reviews SET state='failed',error='Worker lease expired',updated=?,
                payload='{}' WHERE state='running' AND ready_at<=? AND attempts>=3""", ts, ts)
            row = self.sql(db, """SELECT * FROM reviews
                WHERE state IN ('queued','running') AND ready_at<=? AND attempts<3
                ORDER BY created,id LIMIT 1""" + (" FOR UPDATE SKIP LOCKED" if self.pg else ""), ts).fetchone()
            if not row:
                return None
            self.sql(db, """UPDATE reviews SET state='running',attempts=attempts+1,lease=?,ready_at=?,
                updated=? WHERE id=?""", lease, ts+lease_seconds, ts, row["id"])
            return dict(dict(row), lease=lease, attempts=row["attempts"]+1, payload=json.loads(row["payload"]))

    def complete(self, job, result=None, error="", retry=False, published=""):
        state = "failed" if error else "done"
        if retry and job["attempts"] < 3:
            state = "queued"
        ts = now()
        with self.connection(True) as db:
            updated = self.sql(db, """UPDATE reviews SET result=?,state=?,error=?,ready_at=?,updated=?,
                payload=?,lease='',published=? WHERE id=? AND lease=? AND state='running'""",
                json.dumps(result or {}), state, error, ts+15*job["attempts"], ts,
                json.dumps(job["payload"]) if state == "queued" else "{}",
                published, job["id"], job["lease"])
            return updated.rowcount == 1

    def locals(self):
        with self.connection() as db:
            return {row["repo"] for row in self.sql(db,"SELECT DISTINCT repo FROM reviews WHERE repo LIKE ?", "local:%")}

    def list(self, repos):
        with self.connection() as db:
            if not repos:
                return []
            keys = ("status","counts","total","failed","passed","duration_ms","skipped")
            columns = ", ".join(
                f"(result::jsonb -> '{key}') AS {key}" if self.pg
                else f"json_extract(result, '$.{key}') AS {key}" for key in keys)
            rows = self.sql(db, """SELECT id,repo,kind,title,revision,state,created,updated,error,
                attempts,published,""" + columns + " FROM reviews WHERE repo IN (" + ",".join("?" for _ in repos)
                + ") ORDER BY created DESC, id DESC LIMIT 100", *repos)
            summaries = []
            for row in rows:
                item = {k:v for k,v in dict(row).items() if v is not None}
                if "counts" in item and isinstance(item["counts"],str):
                    item["counts"] = json.loads(item["counts"])
                summaries.append(item)
            return summaries

    def get(self, rid, repos):
        with self.connection() as db:
            row = self.sql(db, """SELECT id,repo,kind,title,revision,state,created,updated,result,error,
                            attempts,published FROM reviews WHERE id=?""", rid).fetchone()
            if not row or row["repo"] not in repos:
                return None
            feedback = [dict(r) for r in self.sql(db, "SELECT * FROM feedback WHERE review=?", rid)]
            return dict(dict(row), result=json.loads(row["result"]), feedback=feedback)

    def decide(self, rid, fid, repos, author, decision, note):
        item = self.get(rid, repos)
        if not item or item["state"] != "done":
            raise LookupError
        f = next((f for file in item["result"].get("files", []) for f in file["findings"]
                  if f["id"] == fid), None)
        if not f:
            raise LookupError
        if decision not in ("accepted", "rejected") or len(note) > 300:
            raise ValueError("invalid feedback")
        with self.connection(True) as db:
            self.sql(db, """INSERT INTO feedback VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(review,finding) DO UPDATE SET decision=excluded.decision,note=excluded.note,
                author=excluded.author,created=excluded.created""",
                rid, fid, item["repo"], f["path"], f["rule"], decision, note, author, now())
            self.sql(db, "INSERT INTO audit VALUES(?,?,?,?,?,?)",
                     uuid.uuid4().hex, rid, fid, decision, author, now())

    def memory(self, repo):
        with self.connection() as db:
            return [dict(r) for r in self.sql(db, """SELECT path,rule,decision,note FROM feedback
                WHERE repo=? ORDER BY created DESC LIMIT 200""", repo)]

    def training(self, repo):
        with self.connection() as db:
            for row in self.sql(db, """SELECT f.review,f.finding,f.decision,r.result,r.revision FROM feedback f
                JOIN reviews r ON f.review=r.id WHERE f.repo=? ORDER BY r.created, f.review, f.finding""", repo):
                for file in json.loads(row["result"])["files"]:
                    for f in file["findings"]:
                        if f["id"] == row["finding"]:
                            yield row["revision"] or row["review"], f, row["decision"] == "accepted"

    def prune(self, days):
        if days < 1:
            raise ValueError("retention must be positive")
        with self.connection(True) as db:
            return self.sql(db, "DELETE FROM reviews WHERE state IN ('done','failed') AND updated<?",
                            now()-days*86400).rowcount
