from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yt_music_dl.errors import DownloadError
from yt_music_dl.jobs import Jobs, RECENT_FAILURE_SECONDS, RETENTION_SECONDS, RETRY_DELAYS
from yt_music_dl.metadata import Metadata, MetadataRejected, MetadataUnavailable
from yt_music_dl.server import create_app, run_next, verify_next


VIDEO = 'abcdefghijk'
OTHER = 'ABCDEFGHIJK'
BASE = '/v1/downloads'
TRACK = Metadata(VIDEO, 'Teardrop', ('Massive Attack',), 'MPRE_example', 'Mezzanine',
                 artwork_urls=('https://example.test/art.png',))


class ServerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'jobs.sqlite3'
        self.jobs = Jobs(self.db)
        self.client = create_app(self.jobs).test_client()

    def test_api_submission_lookup_and_idempotency(self):
        headers = {'Idempotency-Key': 'scheduled-task:1'}
        first = self.client.post(BASE, json={'video_id': VIDEO}, headers=headers)
        self.assertEqual(first.status_code, 202)
        url = first.json['status_url']
        self.assertEqual(url, first.headers['Location'])
        self.assertEqual(self.client.get(url).json['status'], 'queued')
        self.assertEqual(self.client.get(url).json['video_id'], VIDEO)
        self.assertEqual(self.client.post(BASE, json={'video_id': VIDEO}, headers=headers).json, first.json)
        self.assertEqual(self.client.post(BASE, json={'video_id': OTHER}, headers=headers).status_code, 409)
        self.assertEqual(self.client.get(f'{BASE}/missing').status_code, 404)
        self.assertNotEqual(self.client.post(BASE, json={'video_id': VIDEO}).json['id'], first.json['id'])

    def test_rejects_extra_inputs_and_large_bodies(self):
        for body in ([], {}, {'video_id': None}, {'video_id': 'https://youtu.be/' + VIDEO},
                     {'video_id': VIDEO, 'overwrite': False}, {'video_id': VIDEO, 'language': 'es'},
                     {'video_id': VIDEO, 'output_dir': '/tmp'}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post(BASE, json=body).status_code, 400)
        self.assertEqual(self.client.post(BASE, data='not JSON').status_code, 415)
        self.assertEqual(self.client.post(BASE, json={'video_id': 'x' * 2000}).status_code, 413)
        self.assertEqual(self.client.post(BASE, json={'video_id': VIDEO},
                                          headers={'Idempotency-Key': 'bad key'}).status_code, 400)

    def test_pending_limit_and_idempotency_at_capacity(self):
        with patch('yt_music_dl.jobs.MAX_PENDING', 1):
            headers = {'Idempotency-Key': 'task-1'}
            first = self.client.post(BASE, json={'video_id': VIDEO}, headers=headers)
            self.assertEqual(first.status_code, 202)
            self.assertEqual(self.client.post(BASE, json={'video_id': OTHER}).status_code, 429)
            self.assertEqual(self.client.post(BASE, json={'video_id': VIDEO}, headers=headers).json, first.json)

    def test_simultaneous_submission_creates_one_job_for_a_key(self):
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(lambda _: self.jobs.submit(VIDEO, 'same-key'), range(8)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.jobs.claim_verification(), (ids[0], VIDEO, 0))
        self.assertIsNone(self.jobs.claim_verification())

    @patch('yt_music_dl.server.lookup', return_value=TRACK)
    @patch('yt_music_dl.server.save_verified_track')
    def test_restarts_interrupted_workers_without_reverifying_download(self, save, lookup):
        first = self.jobs.submit(VIDEO, 'scheduled')
        second = self.jobs.submit(OTHER, None)
        self.assertFalse(run_next(self.jobs, self.root, self.root))
        save.assert_not_called()
        self.assertTrue(verify_next(self.jobs, 'es'))
        self.assertEqual(self.jobs.claim_download(), (first, TRACK))
        self.assertEqual(self.jobs.claim_verification(), (second, OTHER, 0))
        restarted = Jobs(self.db)
        self.assertEqual(restarted.get(first)['status'], 'running')
        restarted.recover()
        self.assertEqual(restarted.get(first)['stage'], 'ready')
        self.assertEqual(restarted.get(second)['stage'], 'pending_verification')
        self.assertEqual(restarted.submit(VIDEO, 'scheduled'), first)
        library = self.root / 'music'
        scratch = self.root / 'scratch'
        save.return_value = library / 'Artist' / 'Album' / 'Track.mp3'
        self.assertTrue(run_next(restarted, library, scratch))
        self.assertEqual(save.call_args.args, (TRACK,))
        self.assertEqual(save.call_args.kwargs['output_dir'], library)
        self.assertEqual(save.call_args.kwargs['scratch_dir'], scratch)
        self.assertIs(save.call_args.kwargs['overwrite'], True)
        lookup.assert_called_once_with(VIDEO, 'es')
        status = self.client.get(f'{BASE}/{first}').json
        self.assertEqual(status['status'], 'succeeded')
        self.assertEqual(status['path'], 'Artist/Album/Track.mp3')
        self.assertNotIn('stage', status)
        self.assertEqual(restarted.claim_verification(), (second, OTHER, 0))

    @patch('yt_music_dl.server.save_verified_track', side_effect=DownloadError('private error details'))
    def test_download_failure_is_visible_without_internal_error_details(self, _):
        job = self.jobs.submit(VIDEO, None)
        self.jobs.claim_verification()
        self.jobs.mark_verified(job, TRACK)
        with self.assertLogs('yt_music_dl.server', level='ERROR') as logs:
            self.assertTrue(run_next(self.jobs, self.root, self.root))
        self.assertIn('private error details', logs.output[0])
        status = self.client.get(f'{BASE}/{job}').json
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(status['error_code'], 'download_failed')
        self.assertNotIn('private error details', status['error'])
        self.assertNotIn('path', status)
        self.assertEqual(self.client.get(BASE).json, {'active': [], 'recent_failures': [status]})

    @patch('yt_music_dl.server.lookup', side_effect=MetadataRejected('No album for exact video ID.'))
    def test_metadata_rejection_is_terminal_and_keeps_idempotency_key(self, lookup):
        job = self.jobs.submit(VIDEO, 'same-key')
        self.assertTrue(verify_next(self.jobs, 'en'))
        self.assertFalse(verify_next(self.jobs, 'en'))
        lookup.assert_called_once_with(VIDEO, 'en')
        self.assertIsNone(self.jobs.claim_download())
        self.assertEqual(self.jobs.submit(VIDEO, 'same-key'), job)
        failure, = self.client.get(BASE).json['recent_failures']
        self.assertEqual(failure['error_code'], 'metadata_rejected')
        self.assertEqual(failure['error'], 'No album for exact video ID.')

    @patch('yt_music_dl.server.lookup')
    def test_backoff_persists_and_ready_jobs_can_pass_failed_lookup(self, lookup):
        second_track = Metadata(OTHER, 'Next Track', ('Next Artist',), 'MPRE_next', 'Next Album')
        lookup.side_effect = [MetadataUnavailable('private'), second_track,
                              MetadataUnavailable('private'), MetadataUnavailable('private')]
        with patch('yt_music_dl.jobs.time.time', return_value=100):
            first = self.jobs.submit(VIDEO, None)
            second = self.jobs.submit(OTHER, None)
            with self.assertLogs('yt_music_dl.server', level='WARNING'):
                self.assertTrue(verify_next(self.jobs, 'en'))
            self.assertEqual(self.jobs.get(first)['stage'], 'waiting_to_retry')
            self.assertEqual(self.jobs.get(first)['retry_at'], '1970-01-01T00:01:55+00:00')
            self.assertTrue(verify_next(self.jobs, 'en'))
            self.assertFalse(verify_next(self.jobs, 'en'))
            self.assertEqual(self.jobs.claim_download(), (second, second_track))
        restarted = Jobs(self.db)
        restarted.recover()
        for now in (100 + RETRY_DELAYS[0], 100 + sum(RETRY_DELAYS)):
            with patch('yt_music_dl.jobs.time.time', return_value=now - 1):
                self.assertFalse(verify_next(restarted, 'en'))
            with patch('yt_music_dl.jobs.time.time', return_value=now):
                with self.assertLogs('yt_music_dl.server', level='WARNING'):
                    self.assertTrue(verify_next(restarted, 'en'))
        self.assertEqual(lookup.call_count, 4)
        failed = restarted.get(first)
        self.assertEqual(failed['error_code'], 'metadata_unavailable')
        self.assertNotIn('private', failed['error'])
        self.assertNotIn('retry_at', failed)

    def test_active_overview_and_verification_while_download_running(self):
        self.assertEqual(self.client.get(BASE).json, {'active': [], 'recent_failures': []})
        first = self.jobs.submit(VIDEO, 'hidden-key')
        second = self.jobs.submit(VIDEO, None)
        third = self.jobs.submit(OTHER, None)
        with patch('yt_music_dl.server.lookup', return_value=TRACK):
            verify_next(self.jobs, 'en')
            self.assertEqual(self.jobs.claim_download(), (first, TRACK))
            verify_next(self.jobs, 'en')
        self.assertEqual(self.jobs.claim_verification(), (third, OTHER, 0))
        response = self.client.get(BASE)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        active = response.json['active']
        self.assertEqual([(job['id'], job['status'], job['stage']) for job in active],
                         [(first, 'running', 'downloading'), (second, 'queued', 'ready'),
                          (third, 'queued', 'verifying')])
        self.assertEqual([active[1][key] for key in ('title', 'artists', 'album')],
                         [TRACK.title, list(TRACK.artists), TRACK.album])
        self.assertNotIn('title', active[2])
        self.assertNotIn('hidden-key', response.text)
        self.assertNotIn('artwork_urls', response.text)

    def test_overview_limits_recent_failures_but_keeps_old_check_by_id(self):
        now = 100_000
        with patch('yt_music_dl.jobs.time.time', return_value=now - RECENT_FAILURE_SECONDS - 1):
            old = self.jobs.submit(VIDEO, None)
            self.jobs.finish(old, error='Old failure')
        with patch('yt_music_dl.jobs.time.time', return_value=now):
            self.assertEqual(self.client.get(BASE).json['recent_failures'], [])
            failures = [self.jobs.submit(VIDEO, None) for _ in range(22)]
            for job in failures:
                self.jobs.finish(job, error='Recent failure')
            success = self.jobs.submit(OTHER, None)
            self.jobs.finish(success, path='song.mp3')
            overview = self.client.get(BASE).json
        self.assertEqual(overview['active'], [])
        self.assertEqual([job['id'] for job in overview['recent_failures']], failures[:1:-1])
        self.assertEqual(self.client.get(f'{BASE}/{old}').json['error'], 'Old failure')

    def test_upgrade_preserves_legacy_jobs_and_keys(self):
        legacy_path = self.root / 'legacy.sqlite3'
        with sqlite3.connect(legacy_path) as db:
            db.executescript('''CREATE TABLE jobs (
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, video_id TEXT NOT NULL,
                request_key TEXT UNIQUE, status TEXT NOT NULL DEFAULT 'queued',
                created_at INTEGER NOT NULL, finished_at INTEGER, path TEXT, error TEXT
            );''')
            for state in ('running', 'queued', 'succeeded'):
                db.execute('INSERT INTO jobs (id, video_id, request_key, status, created_at) VALUES (?, ?, ?, ?, 100)',
                           (state, VIDEO, state, state))
        upgraded = Jobs(legacy_path)
        upgraded.recover()
        self.assertEqual(upgraded.submit(VIDEO, 'queued'), 'queued')
        self.assertEqual(upgraded.claim_verification(), ('running', VIDEO, 0))
        self.assertEqual(upgraded.claim_verification(), ('queued', VIDEO, 0))
        self.assertIsNone(upgraded.claim_download())
        self.assertEqual(upgraded.get('succeeded')['status'], 'succeeded')
        self.assertNotIn('stage', upgraded.get('succeeded'))

    def test_retention_prunes_only_finished_jobs_and_releases_key(self):
        with patch('yt_music_dl.jobs.time.time', return_value=100):
            old = self.jobs.submit(VIDEO, 'key')
            self.jobs.finish(old, error='failed')
            running = self.jobs.submit(VIDEO, None)
            self.jobs.claim_verification()
            self.jobs.mark_verified(running, TRACK)
            self.jobs.claim_download()
            queued = self.jobs.submit(OTHER, None)
        with patch('yt_music_dl.jobs.time.time', return_value=100 + RETENTION_SECONDS):
            self.jobs.prune()
        self.assertIsNone(self.jobs.get(old))
        self.assertEqual(self.jobs.get(running)['status'], 'running')
        self.assertEqual(self.jobs.get(queued)['status'], 'queued')
        self.assertNotEqual(self.jobs.submit(VIDEO, 'key'), old)
