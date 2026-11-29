from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yt_music_dl.jobs import Jobs
from yt_music_dl.metadata import Metadata, MetadataUnavailable
from yt_music_dl.server import create_app, run_next, verify_next


BASE = '/v1/albums'
URL = 'https://music.youtube.com/browse/MPRE_example'
TRACKS = [Metadata(video, str(i), ('Artist',), 'MPRE_example', 'Album')
          for i, video in enumerate(('abcdefghijk', 'ABCDEFGHIJK', '01234567890'), 1)]


class AlbumServiceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'jobs.sqlite3'
        self.jobs = Jobs(self.db)
        self.client = create_app(self.jobs).test_client()

    def submit(self, url=URL):
        return self.client.post(BASE, json={'album_url': url}, headers={'Idempotency-Key': 'album:1'})

    def test_validation_idempotency_and_shared_limit(self):
        for url in (None, 3, 'https://example.org/'):
            self.assertEqual(self.submit(url).status_code, 400)
        with patch('yt_music_dl.jobs.MAX_PENDING', 1):
            first = self.submit()
            self.assertEqual(first.status_code, 202)
            self.assertEqual(self.submit(URL + '?si=x').json, first.json)
            self.assertEqual(self.submit(URL + '2').status_code, 409)
            self.assertEqual(self.client.post('/v1/downloads', json={'video_id': 'abcdefghijk'}).status_code, 429)
        self.assertEqual(self.client.get(BASE + '/unknown').status_code, 404)
        self.assertEqual(self.client.post(BASE + '/unknown/retry').status_code, 404)

    @patch('yt_music_dl.server.save_album_track')
    @patch('yt_music_dl.server.resolve_album')
    def test_lookup_failure_and_unavailable_row(self, resolve, save):
        resolve.side_effect = [MetadataUnavailable('upstream unavailable'), [replace(TRACKS[0], available=False)]]
        url = self.submit().json['status_url']
        self.assertTrue(verify_next(self.jobs, 'en'))
        self.assertEqual(self.client.get(url).json['status'], 'failed')
        self.assertFalse(verify_next(self.jobs, 'en'))
        self.assertEqual(self.client.post(url + '/retry').status_code, 202)
        self.assertTrue(verify_next(self.jobs, 'en'))
        self.assertTrue(run_next(self.jobs, self.root, self.root))
        self.assertEqual(self.client.get(url).json['counts']['failed'], 1)
        save.assert_not_called()

    @patch('yt_music_dl.server.resolve_album', return_value=TRACKS)
    @patch('yt_music_dl.server.save_album_track')
    def test_recovery_and_partial_retry(self, save, resolve):
        job = self.submit().json
        url = job['status_url']
        self.assertEqual(self.jobs.albums.claim_resolution(), (job['id'], URL))
        self.jobs = Jobs(self.db)
        self.jobs.recover()
        self.assertTrue(verify_next(self.jobs, 'en'))
        save.side_effect = [(self.root / 'one', False), OSError(), (self.root / 'three', True),
                            (self.root / 'two', False)]
        self.assertTrue(run_next(self.jobs, self.root, self.root))
        self.assertEqual(self.jobs.albums.claim_track()[1], 2)
        self.jobs = Jobs(self.db)
        self.jobs.recover()
        self.assertFalse(verify_next(self.jobs, 'en'))
        for _ in range(2):
            self.assertTrue(run_next(self.jobs, self.root, self.root))
        status = self.client.get(url).json
        self.assertEqual(status['status'], 'partial')
        self.assertEqual(status['counts'], dict(succeeded=1, skipped=1, failed=1, running=0, queued=0))
        self.assertEqual(self.client.post(url + '/retry').status_code, 202)
        self.assertEqual(self.client.post(url + '/retry').status_code, 409)
        self.assertTrue(run_next(self.jobs, self.root, self.root))
        self.assertFalse(run_next(self.jobs, self.root, self.root))
        status = self.client.get(url).json
        self.assertEqual(status['status'], 'succeeded')
        self.assertEqual([t['path'] for t in status['tracks']], ['one', 'two', 'three'])
        self.assertEqual([c.args[0] for c in save.call_args_list], TRACKS + TRACKS[1:2])
        resolve.assert_called_once_with(URL, 'en')
        with self.jobs.connect() as db:
            db.execute('UPDATE albums SET finished_at=0')
        self.jobs.prune()
        self.assertEqual(self.client.get(url).status_code, 404)
        with self.jobs.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM album_tracks').fetchone()[0], 0)
