"""Persistent album snapshots and track progress. All state changes are transactional."""

from dataclasses import asdict
import json
import time
from uuid import uuid4

from .metadata import Metadata


SCHEMA = '''
    CREATE TABLE IF NOT EXISTS albums (
        id TEXT PRIMARY KEY, url TEXT NOT NULL, request_key TEXT UNIQUE,
        status TEXT NOT NULL DEFAULT 'queued', error TEXT, finished_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS album_tracks (
        album_id TEXT NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
        position INTEGER NOT NULL, metadata TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued', path TEXT, error TEXT,
        PRIMARY KEY(album_id, position)
    );
'''


class AlbumJobs:
    def __init__(self, connect):
        self.connect = connect
        with connect() as db:
            db.executescript(SCHEMA)

    def submit(self, url, key):
        from .jobs import KeyConflict, check_capacity
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,url FROM albums WHERE request_key=?', (key,)).fetchone()
            if row:
                if row['url'] != url:
                    raise KeyConflict
                return row['id']
            check_capacity(db)
            job_id = uuid4().hex
            db.execute('INSERT INTO albums(id,url,request_key) VALUES(?,?,?)', (job_id, url, key))
            return job_id

    def get(self, job_id):
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT id,url AS album_url,status,error FROM albums WHERE id=?', (job_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            tracks = []
            counts = dict.fromkeys(('queued', 'running', 'succeeded', 'failed', 'skipped'), 0)
            for item in db.execute('SELECT * FROM album_tracks WHERE album_id=? ORDER BY position', (job_id,)):
                track = json.loads(item['metadata'])
                track.pop('artwork_urls', None)
                track.update({k: item[k] for k in ('position', 'status', 'path', 'error') if item[k] is not None})
                counts[item['status']] += 1
                tracks.append(track)
            result.update(tracks=tracks, counts=counts)
            return result

    def retry(self, job_id):
        from .jobs import check_capacity
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT status FROM albums WHERE id=?', (job_id,)).fetchone()
            if not row:
                return None
            if row[0] not in ('failed', 'partial'):
                return False
            check_capacity(db)
            rows = db.execute("UPDATE album_tracks SET status='queued', error=NULL WHERE album_id=? AND status='failed'", (job_id,))
            db.execute('UPDATE albums SET status=?,error=NULL,finished_at=NULL WHERE id=?',
                       ('running' if rows.rowcount else 'queued', job_id))
            return True

    def claim_resolution(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT id,url FROM albums WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE albums SET status='resolving' WHERE id=?", (row['id'],))
                return tuple(row)

    def resolved(self, job_id, tracks):
        with self.connect() as db:
            db.executemany('INSERT INTO album_tracks(album_id,position,metadata) VALUES(?,?,?)',
                           ((job_id, i, json.dumps(asdict(m))) for i, m in enumerate(tracks, 1)))
            db.execute("UPDATE albums SET status='running' WHERE id=?", (job_id,))

    def rejected(self, job_id, message):
        with self.connect() as db:
            db.execute("UPDATE albums SET status='failed',error=?,finished_at=? WHERE id=?",
                       (message, int(time.time()), job_id))

    def claim_track(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT album_id,position,metadata FROM album_tracks WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                album_id, pos, data = row
                db.execute("UPDATE album_tracks SET status='running' WHERE album_id=? AND position=?", (album_id, pos))
                values = json.loads(data)
                for key in ('artists', 'album_artists', 'artwork_urls'):
                    values[key] = tuple(values[key])
                return album_id, pos, Metadata(**values)

    def finish(self, job_id, position, *, path=None, error=None, skipped=False):
        with self.connect() as db:
            db.execute('UPDATE album_tracks SET status=?,path=?,error=? WHERE album_id=? AND position=?',
                       ('failed' if error else 'skipped' if skipped else 'succeeded', path, error, job_id, position))
            states = {r[0] for r in db.execute('SELECT DISTINCT status FROM album_tracks WHERE album_id=?', (job_id,))}
            if not states.intersection({'queued', 'running'}):
                status = 'succeeded' if 'failed' not in states else 'failed' if states == {'failed'} else 'partial'
                db.execute('UPDATE albums SET status=?, finished_at=? WHERE id=?',
                           (status, int(time.time()), job_id))
