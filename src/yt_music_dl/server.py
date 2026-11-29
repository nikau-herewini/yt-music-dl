"""Private HTTP API with persistent verification and download workers."""

import logging
import os
from pathlib import Path
import re
import shutil
import signal
from threading import Thread
import time

from flask import Flask, jsonify, request
from waitress import serve
from ytmusicapi.constants import SUPPORTED_LANGUAGES

from .albums import resolve_album, validate_album_url
from .album_pipeline import save_album_track
from .errors import DownloadError
from .jobs import Jobs, KeyConflict, QueueFull, RETRY_DELAYS
from .metadata import MetadataRejected, MetadataUnavailable, lookup
from .pipeline import save_verified_track
from .validation import valid_video_id


LIBRARY = Path('/music')
STATE = Path('/var/lib/yt-music-dl')
SCRATCH = Path('/tmp/yt-music-dl')
BODY_LIMIT = 1024
LOG = logging.getLogger(__name__)


def create_app(jobs: Jobs) -> Flask:
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = BODY_LIMIT

    @app.errorhandler(413)
    def too_large(_):
        return jsonify(error='Request body is too large.'), 413

    @app.post('/v1/downloads')
    def submit():
        if not request.is_json:
            return jsonify(error='Send a JSON request body.'), 415
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.keys() != {'video_id'} or not valid_video_id(body['video_id']):
            return jsonify(error='Send only video_id: an 11-character YouTube video ID, not a URL.'), 400
        key = request.headers.get('Idempotency-Key')
        if key is not None and not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', key):
            return jsonify(error='Invalid Idempotency-Key. Use 1-128 letters, digits, or ._:-'), 400
        try:
            job_id = jobs.submit(body['video_id'], key)
        except KeyConflict:
            return jsonify(error='Idempotency-Key is already used for another video ID.'), 409
        except QueueFull:
            return jsonify(error='Download queue is full.'), 429, {'Retry-After': '60'}
        url = f'/v1/downloads/{job_id}'
        return jsonify(id=job_id, status_url=url), 202, {'Location': url}

    @app.get('/v1/downloads')
    def overview():
        return jsonify(jobs.overview()), 200, {'Cache-Control': 'no-store'}

    @app.get('/v1/downloads/<job_id>')
    def status(job_id):
        result = jobs.get(job_id)
        if result is None:
            return jsonify(error='Job not found.'), 404
        return jsonify(result), 200, {'Cache-Control': 'no-store'}

    def accepted_album(job_id):
        url = f'/v1/albums/{job_id}'
        return jsonify(id=job_id, status_url=url), 202, {'Location': url}

    @app.post('/v1/albums')
    def submit_album():
        if not request.is_json:
            return jsonify(error='Send a JSON request body.'), 415
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.keys() != {'album_url'}:
            return jsonify(error='Send only album_url.'), 400
        try:
            canonical = validate_album_url(body['album_url'])
        except ValueError:
            return jsonify(error='Expected a YouTube Music release URL.'), 400
        key = request.headers.get('Idempotency-Key')
        if key is not None and not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', key):
            return jsonify(error='Invalid Idempotency-Key.'), 400
        try:
            job_id = jobs.albums.submit(canonical, key)
        except KeyConflict:
            return jsonify(error='Idempotency-Key is already used for another album.'), 409
        except QueueFull:
            return jsonify(error='Album queue is full.'), 429, {'Retry-After': '60'}
        return accepted_album(job_id)

    @app.get('/v1/albums/<job_id>')
    def album_status(job_id):
        result = jobs.albums.get(job_id)
        if result is None:
            return jsonify(error='Album job not found.'), 404
        return jsonify(result), 200, {'Cache-Control': 'no-store'}

    @app.post('/v1/albums/<job_id>/retry')
    def retry_album(job_id):
        try:
            retried = jobs.albums.retry(job_id)
        except QueueFull:
            return jsonify(error='Album queue is full.'), 429, {'Retry-After': '60'}
        if retried is None:
            return jsonify(error='Album job not found.'), 404
        if not retried:
            return jsonify(error='The album has no completed failure to retry.'), 409
        return accepted_album(job_id)

    return app


def verify_next(jobs: Jobs, language: str) -> bool:
    claim = jobs.claim_verification()
    if claim is None:
        claim = jobs.albums.claim_resolution()
        if claim is None:
            return False
        job_id, url = claim
        try:
            tracks = resolve_album(url, language)
        except (MetadataRejected, MetadataUnavailable):
            LOG.exception('%s: album verification failed', job_id)
            jobs.albums.rejected(job_id, 'YouTube Music could not verify this release.')
        else:
            jobs.albums.resolved(job_id, tracks)
        return True
    job_id, video_id, retry_count = claim
    try:
        metadata = lookup(video_id, language)
    except MetadataRejected as exc:
        LOG.info('%s: %s', job_id, exc)
        jobs.finish(job_id, error=str(exc), error_code='metadata_rejected')
    except MetadataUnavailable as exc:
        LOG.warning('%s: %s', job_id, exc)
        if retry_count < len(RETRY_DELAYS):
            jobs.retry_verification(job_id, retry_count)
        else:
            jobs.finish(job_id, error='YouTube Music lookup failed after retries.', error_code='metadata_unavailable')
    else:
        jobs.mark_verified(job_id, metadata)
    return True


def run_next(jobs: Jobs, library: Path, scratch: Path) -> bool:
    claim = jobs.claim_download()
    if claim is None:
        item = jobs.albums.claim_track()
        if item is None:
            return False
        job_id, position, metadata = item
        if not metadata.video_id or not metadata.available:
            jobs.albums.finish(job_id, position, error='Release lists an unavailable or invalid track.')
            return True
        try:
            path, skipped = save_album_track(metadata, output_dir=library, scratch_dir=scratch,
                                             report=LOG.info, warn=LOG.warning)
            result = path.relative_to(library).as_posix()
        except Exception:
            LOG.exception('%s track %s: download failed', job_id, position)
            jobs.albums.finish(job_id, position, error='Download failed. See server logs.')
        else:
            jobs.albums.finish(job_id, position, path=result, skipped=skipped)
        return True
    job_id, metadata = claim
    progress = 'Starting download.'

    def report(message):
        nonlocal progress
        progress = message
        LOG.info('%s: %s', job_id, message)

    try:
        path = save_verified_track(metadata, output_dir=library, overwrite=True, scratch_dir=scratch,
                                   report=report, warn=lambda message: LOG.warning('%s: %s', job_id, message))
        result = path.relative_to(library).as_posix()
    except (DownloadError, OSError) as exc:
        LOG.error('%s: %s', job_id, exc)
        jobs.finish(job_id, error=f'Download failed. Last step: {progress}', error_code='download_failed')
    except Exception:
        LOG.exception('%s: unexpected download failure', job_id)
        jobs.finish(job_id, error='Unexpected download failure. See server logs.', error_code='download_failed')
    else:
        jobs.finish(job_id, path=result)
    return True


def run_worker(step, *, prune=None) -> None:
    try:
        next_prune = time.monotonic() + 3600
        while True:
            if prune is not None and time.monotonic() >= next_prune:
                prune()
                next_prune = time.monotonic() + 3600
            if not step():
                time.sleep(1)
    except Exception:
        LOG.exception('Job queue unavailable; stopping service.')
        os.kill(os.getpid(), signal.SIGTERM)


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


def main() -> int:
    import fcntl

    signal.signal(signal.SIGTERM, _terminate)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    language = os.environ.get('YT_MUSIC_DL_LANGUAGE', 'en')
    if language not in SUPPORTED_LANGUAGES:
        LOG.error('Unsupported YT_MUSIC_DL_LANGUAGE: %r', language)
        return 1
    if not LIBRARY.is_dir() or not os.access(LIBRARY, os.W_OK | os.X_OK):
        LOG.error('%s must be a writable library directory.', LIBRARY)
        return 1
    try:
        with (STATE / 'worker.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                LOG.error('%s is already in use by another worker.', STATE)
                return 1
            SCRATCH.mkdir(mode=0o700, exist_ok=True)
            for entry in SCRATCH.glob('yt-music-dl-*'):
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
            jobs = Jobs(STATE / 'jobs.sqlite3')
            jobs.recover()
            jobs.prune()
            Thread(target=run_worker, args=(lambda: verify_next(jobs, language),),
                   daemon=True, name='metadata').start()
            Thread(target=run_worker, args=(lambda: run_next(jobs, LIBRARY, SCRATCH),),
                   kwargs={'prune': jobs.prune}, daemon=True, name='downloads').start()
            serve(create_app(jobs), host='0.0.0.0', port=8080, max_request_body_size=BODY_LIMIT,
                  max_request_header_size=8192, clear_untrusted_proxy_headers=True)
    except OSError as exc:
        LOG.error('Cannot start service: %s', exc)
        return 1
    return 0
