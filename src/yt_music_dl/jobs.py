"""Persistent verification and download queues with one worker per stage."""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .album_jobs import AlbumJobs
from .metadata import Metadata


RETENTION_SECONDS = 30 * 24 * 60 * 60
RECENT_FAILURE_SECONDS = 24 * 60 * 60
RECENT_FAILURE_LIMIT = 20
MAX_PENDING = 100
RETRY_DELAYS = (15, 60)
PUBLIC_FIELDS = 'id, video_id, status, stage, created_at, finished_at, path, error, error_code, metadata, retry_at'


class QueueFull(Exception):
    pass


class KeyConflict(Exception):
    pass


def check_capacity(db):
    pending = db.execute('''SELECT (SELECT count(*) FROM jobs WHERE status IN ('queued','running'))
                            + (SELECT count(*) FROM albums WHERE finished_at IS NULL)''').fetchone()[0]
    if pending >= MAX_PENDING:
        raise QueueFull


def _public(job: sqlite3.Row) -> dict:
    result = {key: job[key] for key in job.keys() if job[key] is not None and key != 'metadata'}
    if result['status'] in ('succeeded', 'failed'):
        result.pop('stage', None)
    for key in ('created_at', 'finished_at', 'retry_at'):
        if key in result:
            result[key] = datetime.fromtimestamp(result[key], timezone.utc).isoformat()
    if job['metadata'] is not None:
        metadata = json.loads(job['metadata'])
        result.update((key, metadata[key]) for key in ('title', 'artists', 'album'))
    return result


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
            db.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
            for name, definition in (
                ('stage', "TEXT DEFAULT 'pending_verification'"),
                ('metadata', 'TEXT'),
                ('retry_count', 'INTEGER NOT NULL DEFAULT 0'),
                ('retry_at', 'INTEGER'),
                ('error_code', 'TEXT'),
            ):
                if name not in columns:
                    db.execute(f'ALTER TABLE jobs ADD COLUMN {name} {definition}')

        self.albums = AlbumJobs(self.connect)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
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
            check_capacity(db)
            job_id = uuid4().hex
            db.execute('INSERT INTO jobs (id, video_id, request_key, created_at) VALUES (?, ?, ?, ?)',
                       (job_id, video_id, key, int(time.time())))
            return job_id

    def get(self, job_id: str) -> dict | None:
        with self.connect() as db:
            job = db.execute(f'SELECT {PUBLIC_FIELDS} FROM jobs WHERE id = ?', (job_id,)).fetchone()
        return _public(job) if job is not None else None

    def overview(self) -> dict:
        with self.connect() as db:
            db.execute('BEGIN')  # Use one snapshot for both lists.
            active = db.execute(f'''SELECT {PUBLIC_FIELDS} FROM jobs
                WHERE status IN ('queued', 'running')
                ORDER BY CASE WHEN status = 'running' THEN 0 WHEN stage = 'ready' THEN 1 ELSE 2 END, seq
            ''').fetchall()
            failures = db.execute(f'''SELECT {PUBLIC_FIELDS} FROM jobs
                WHERE status = 'failed' AND finished_at >= ?
                ORDER BY finished_at DESC, seq DESC LIMIT ?
            ''', (int(time.time()) - RECENT_FAILURE_SECONDS, RECENT_FAILURE_LIMIT)).fetchall()
        return {'active': [_public(job) for job in active], 'recent_failures': [_public(job) for job in failures]}

    def recover(self) -> None:
        with self.connect() as db:
            db.execute("UPDATE albums SET status='queued' WHERE status='resolving'")
            db.execute("UPDATE album_tracks SET status='queued' WHERE status='running'")
            db.execute('''UPDATE jobs SET status = 'queued',
                stage = CASE WHEN metadata IS NULL THEN 'pending_verification' ELSE 'ready' END
                WHERE status = 'running' OR stage = 'verifying'
            ''')

    def prune(self) -> None:
        with self.connect() as db:
            db.execute('DELETE FROM albums WHERE finished_at <= ?', (int(time.time()) - RETENTION_SECONDS,))
            db.execute('DELETE FROM jobs WHERE finished_at <= ?', (int(time.time()) - RETENTION_SECONDS,))

    def claim_verification(self) -> tuple[str, str, int] | None:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('''SELECT id, video_id, retry_count FROM jobs WHERE status = 'queued'
                AND (stage = 'pending_verification' OR (stage = 'waiting_to_retry' AND retry_at <= ?))
                ORDER BY seq LIMIT 1
            ''', (int(time.time()),)).fetchone()
            if job is None:
                return None
            db.execute("UPDATE jobs SET stage = 'verifying', retry_at = NULL WHERE id = ?", (job['id'],))
            return job['id'], job['video_id'], job['retry_count']

    def mark_verified(self, job_id: str, metadata: Metadata) -> None:
        with self.connect() as db:
            db.execute("UPDATE jobs SET stage = 'ready', metadata = ? WHERE id = ?",
                       (json.dumps(asdict(metadata)), job_id))

    def retry_verification(self, job_id: str, retry_count: int) -> None:
        with self.connect() as db:
            db.execute('''UPDATE jobs SET stage = 'waiting_to_retry', retry_count = ?, retry_at = ? WHERE id = ?''',
                       (retry_count + 1, int(time.time()) + RETRY_DELAYS[retry_count], job_id))

    def claim_download(self) -> tuple[str, Metadata] | None:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute("SELECT id, metadata FROM jobs WHERE status = 'queued' AND stage = 'ready' "
                             "ORDER BY seq LIMIT 1").fetchone()
            if job is None:
                return None
            values = json.loads(job['metadata'])
            for key in ('artists', 'album_artists', 'artwork_urls'):
                values[key] = tuple(values[key])
            db.execute("UPDATE jobs SET status = 'running', stage = 'downloading' WHERE id = ?", (job['id'],))
            return job['id'], Metadata(**values)

    def finish(self, job_id: str, *, path: str | None = None, error: str | None = None,
               error_code: str | None = None) -> None:
        if (path is None) == (error is None):
            raise ValueError('expected exactly one of path or error')
        with self.connect() as db:
            db.execute('''UPDATE jobs SET status = ?, stage = NULL, path = ?, error = ?, error_code = ?,
                finished_at = ? WHERE id = ?
            ''', ('failed' if error is not None else 'succeeded', path, error, error_code, int(time.time()), job_id))
