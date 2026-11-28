from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yt_music_dl.errors import DownloadError
from yt_music_dl.jobs import Jobs, RETENTION_SECONDS
from yt_music_dl.server import create_app, run_next


VIDEO = 'abcdefghijk'
OTHER = 'ABCDEFGHIJK'
BASE = '/v1/downloads'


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
        self.assertEqual(self.jobs.claim(), (ids[0], VIDEO))
        self.assertIsNone(self.jobs.claim())

    @patch('yt_music_dl.server.save_track')
    def test_restarts_interrupted_job_in_order_and_returns_relative_path(self, save):
        first = self.jobs.submit(VIDEO, 'scheduled')
        second = self.jobs.submit(OTHER, None)
        self.assertEqual(self.jobs.claim(), (first, VIDEO))
        restarted = Jobs(self.db)
        self.assertEqual(restarted.get(first)['status'], 'running')
        restarted.recover()
        self.assertEqual(restarted.get(first)['status'], 'queued')
        self.assertEqual(restarted.submit(VIDEO, 'scheduled'), first)
        library = self.root / 'music'
        scratch = self.root / 'scratch'
        save.return_value = library / 'Artist' / 'Album' / 'Track.mp3'
        self.assertTrue(run_next(restarted, library, scratch, 'es'))
        self.assertEqual(save.call_args.args, (VIDEO,))
        self.assertEqual(save.call_args.kwargs['output_dir'], library)
        self.assertEqual(save.call_args.kwargs['scratch_dir'], scratch)
        self.assertEqual(save.call_args.kwargs['language'], 'es')
        self.assertIs(save.call_args.kwargs['overwrite'], True)
        status = self.client.get(f'{BASE}/{first}').json
        self.assertEqual(status['status'], 'succeeded')
        self.assertEqual(status['path'], 'Artist/Album/Track.mp3')
        self.assertEqual(self.jobs.claim(), (second, OTHER))

    @patch('yt_music_dl.server.save_track', side_effect=DownloadError('private error details'))
    def test_failure_is_visible_without_internal_error_details(self, _):
        job = self.jobs.submit(VIDEO, None)
        with self.assertLogs('yt_music_dl.server', level='ERROR') as logs:
            self.assertTrue(run_next(self.jobs, self.root, self.root, 'en'))
        self.assertIn('private error details', logs.output[0])
        status = self.client.get(f'{BASE}/{job}').json
        self.assertEqual(status['status'], 'failed')
        self.assertIn('Download failed', status['error'])
        self.assertNotIn('private error details', status['error'])
        self.assertNotIn('path', status)
        self.assertFalse(run_next(self.jobs, self.root, self.root, 'en'))

    def test_retention_prunes_only_finished_jobs_and_releases_key(self):
        with patch('yt_music_dl.jobs.time.time', return_value=100):
            old = self.jobs.submit(VIDEO, 'key')
            self.jobs.claim()
            self.jobs.finish(old, error='failed')
            running = self.jobs.submit(OTHER, None)
            self.jobs.claim()
            queued = self.jobs.submit(OTHER, None)
        with patch('yt_music_dl.jobs.time.time', return_value=100 + RETENTION_SECONDS):
            self.jobs.prune()
        self.assertIsNone(self.jobs.get(old))
        self.assertEqual(self.jobs.get(running)['status'], 'running')
        self.assertEqual(self.jobs.get(queued)['status'], 'queued')
        self.assertNotEqual(self.jobs.submit(VIDEO, 'key'), old)
