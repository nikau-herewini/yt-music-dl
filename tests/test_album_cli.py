import contextlib
from dataclasses import replace
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yt_music_dl.album_pipeline import save_album_track
from yt_music_dl.cli import main
from yt_music_dl.errors import DownloadError
from yt_music_dl.library import destination, publish
from yt_music_dl.metadata import Metadata


TRACK = Metadata('abcdefghijk', 'Song', ('Artist',), 'MPREb_release', 'Album')
URL = 'https://music.youtube.com/browse/MPREb_release'


class AlbumCliTests(unittest.TestCase):
    @patch('yt_music_dl.album_pipeline.save_verified_track')
    def test_skip_only_matching_release_and_id(self, save):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            options = dict(output_dir=root, report=print, warn=print)
            for metadata in [replace(TRACK, album_id='MPREb_other'), replace(TRACK, video_id='zzzzzzzzzzz')]:
                path = destination(root, metadata)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            result = save_album_track(TRACK, **options)
            self.assertEqual(result, (save.return_value, False))
            self.assertFalse(save.call_args.kwargs['overwrite'])
            existing = destination(root, replace(TRACK, album='Old', title='Renamed', album_artists=('Other',)))
            existing.parent.mkdir(parents=True)
            existing.touch()
            self.assertEqual(save_album_track(TRACK, **options), (existing, True))
            save.assert_called_once()

    @patch('yt_music_dl.album_pipeline.save_verified_track')
    def test_concurrent_publication_keeps_winner(self, save):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            target = destination(root, TRACK)
            source = root / 'new'
            source.write_bytes(b'new')

            def race(_, **kwargs):
                target.parent.mkdir(parents=True)
                target.write_bytes(b'winner')
                publish(source, target, overwrite=kwargs['overwrite'])

            save.side_effect = race
            self.assertEqual(save_album_track(TRACK, output_dir=root, report=print, warn=print), (target, True))
            self.assertEqual(target.read_bytes(), b'winner')

    @patch('yt_music_dl.cli.save_album_track')
    @patch('yt_music_dl.cli.albums.resolve_album')
    def test_album_continues_after_failed_track(self, resolve, save):
        resolve.return_value = (TRACK, replace(TRACK, video_id='zzzzzzzzzzz'))
        save.side_effect = [DownloadError('failed'), (Path('second.mp3'), False)]
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['--album', URL, '--language', 'es']), 1)
        resolve.assert_called_once_with(URL, 'es')
        self.assertIn(TRACK.video_id, err.getvalue())
        self.assertIn('1 saved, 0 skipped, 1 failed', err.getvalue())
        self.assertEqual(out.getvalue().strip(), 'second.mp3')

    @patch('yt_music_dl.album_pipeline._existing')
    def test_unavailable_row_fails_without_scanning(self, scan):
        for row in (replace(TRACK, video_id='', track='2'), replace(TRACK, available=False, track='2')):
            with self.assertRaisesRegex(DownloadError, 'track 2'):
                save_album_track(row, output_dir=Path('.'), report=print, warn=print)
        scan.assert_not_called()

    def test_invalid_url_is_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            main(['--album', 'https://example.com/'])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn('release URL', err.getvalue())

    def test_rejects_mixed_sources(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            main([TRACK.video_id, '--album', URL])
        self.assertEqual(exc.exception.code, 2)
