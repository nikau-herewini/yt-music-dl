"""Persistent FIFO queue for one download worker."""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_PENDING = 100


class QueueFull(Exception):
    pass


class KeyConflict(Exception):
    pass


class Jobs:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL').fetchone()
            db.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY,
                    id TEXT UNIQUE NOT NULL,
                    video_id TEXT NOT NULL,
                    request_key TEXT UNIQUE,
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at INTEGER NOT NULL,
                    finished_at INTEGER,
                    path TEXT,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS jobs_status_seq ON jobs(status, seq);
                CREATE INDEX IF NOT EXISTS jobs_finished ON jobs(finished_at);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def submit(self, video_id: str, key: str | None) -> str:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if key is not None:
                job = db.execute('SELECT id, video_id FROM jobs WHERE request_key = ?', (key,)).fetchone()
                if job is not None:
                    if job['video_id'] != video_id:
                        raise KeyConflict
                    return job['id']
            pending = db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued', 'running')").fetchone()[0]
            if pending >= MAX_PENDING:
                raise QueueFull
            job_id = uuid4().hex
            db.execute('INSERT INTO jobs (id, video_id, request_key, created_at) VALUES (?, ?, ?, ?)',
                       (job_id, video_id, key, int(time.time())))
            return job_id

    def get(self, job_id: str) -> dict | None:
        with self.connect() as db:
            job = db.execute('SELECT id, video_id, status, created_at, finished_at, path, error '
                             'FROM jobs WHERE id = ?', (job_id,)).fetchone()
        if job is None:
            return None
        result = {key: job[key] for key in job.keys() if job[key] is not None}
        for key in ('created_at', 'finished_at'):
            if key in result:
                result[key] = datetime.fromtimestamp(result[key], timezone.utc).isoformat()
        return result

    def recover(self) -> None:
        with self.connect() as db:
            db.execute("UPDATE jobs SET status = 'queued' WHERE status = 'running'")

    def prune(self) -> None:
        with self.connect() as db:
            db.execute('DELETE FROM jobs WHERE finished_at <= ?', (int(time.time()) - RETENTION_SECONDS,))

    def claim(self) -> tuple[str, str] | None:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute("SELECT id, video_id FROM jobs WHERE status = 'queued' ORDER BY seq LIMIT 1").fetchone()
            if job is None:
                return None
            db.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job['id'],))
            return job['id'], job['video_id']

    def finish(self, job_id: str, *, path: str | None = None, error: str | None = None) -> None:
        if (path is None) == (error is None):
            raise ValueError('expected exactly one of path or error')
        with self.connect() as db:
            db.execute('UPDATE jobs SET status = ?, path = ?, error = ?, finished_at = ? WHERE id = ?',
                       ('failed' if error else 'succeeded', path, error, int(time.time()), job_id))
