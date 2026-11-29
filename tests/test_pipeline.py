import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from mutagen.id3 import ID3
from mutagen.mp3 import MP3
import requests

from yt_music_dl.cli import main
from yt_music_dl.errors import DownloadError
from yt_music_dl.library import destination, publish
from yt_music_dl.media import _source_format, download
from yt_music_dl.metadata import Metadata, MetadataRejected, MetadataUnavailable, lookup


VIDEO = 'abcdefghijk'
OTHER = 'ABCDEFGHIJK'
ALBUM = 'MPREb_example'
ART = 'https://example.test/cover.png'
PNG = b'\x89PNG\r\n\x1a\n'


def music_fixture():
    client = Mock()
    client.get_song.return_value = {'videoDetails': {'videoId': VIDEO, 'title': 'Raw title', 'author': 'Channel'}}
    client.get_watch_playlist.return_value = {'tracks': [
        {'videoId': OTHER, 'album': {'id': 'MPREb_other'}},
        {'videoId': VIDEO, 'artists': [{'name': 'A'}, {'name': 'B'}], 'album': {'id': ALBUM}},
    ]}
    client.get_album.return_value = {
        'title': 'Colección', 'artists': [{'name': 'Various Artists'}], 'year': '2024',
        'tracks': [{'videoId': VIDEO, 'title': 'Canción / Uno', 'trackNumber': 4, 'discNumber': 2}],
        'discCount': 3, 'thumbnails': [{'url': ART, 'width': 500, 'height': 500}],
    }
    return client


def run_cli(args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = main(args)
    return result, out.getvalue(), err.getvalue()


class MetadataTests(unittest.TestCase):
    @patch('yt_music_dl.metadata.YTMusic')
    def test_exact_album_and_locale(self, service):
        client = music_fixture()
        service.return_value = client
        result = lookup(VIDEO, 'es')
        service.assert_called_once_with(language='es')
        client.get_album.assert_called_once_with(ALBUM)
        self.assertEqual(result.album, 'Colección')
        self.assertEqual(result.artists, ('A', 'B'))
        self.assertEqual(result.artwork_urls, (ART,))
        self.assertEqual((result.track, result.disc), ('4', '2/3'))

    @patch('yt_music_dl.metadata.YTMusic')
    def test_rejects_different_song_and_related_or_album_counterpart(self, service):
        for stage in ('song', 'watch', 'album'):
            with self.subTest(stage=stage):
                client = service.return_value = music_fixture()
                if stage == 'song':
                    client.get_song.return_value['videoDetails']['videoId'] = OTHER
                elif stage == 'watch':
                    client.get_watch_playlist.return_value['tracks'].pop()
                else:
                    client.get_album.return_value['tracks'][0]['videoId'] = OTHER
                with self.assertRaises(MetadataRejected):
                    lookup(VIDEO, 'en')

    @patch('yt_music_dl.metadata.YTMusic')
    def test_treats_upstream_errors_and_incomplete_responses_as_unavailable(self, service):
        client = service.return_value = music_fixture()
        client.get_song.side_effect = requests.Timeout('timed out')
        with self.assertRaises(MetadataUnavailable):
            lookup(VIDEO, 'en')
        client.get_song.side_effect = None
        client.get_album.return_value = {'title': 'Album'}
        with self.assertRaises(MetadataUnavailable):
            lookup(VIDEO, 'en')

    @patch('yt_music_dl.metadata.YTMusic')
    def test_missing_optional_fields_uses_channel_but_not_guessed_numbers(self, service):
        client = service.return_value = music_fixture()
        client.get_watch_playlist.return_value['tracks'][1].pop('artists')
        client.get_album.return_value['tracks'][0].update(trackNumber=0, discNumber=None)
        result = lookup(VIDEO, 'en')
        self.assertEqual(result.artists, ('Channel',))
        self.assertIsNone(result.track)
        self.assertIsNone(result.disc)


class MediaTests(unittest.TestCase):
    def test_audio_selection_respects_default_and_prefers_audio_only(self):
        audio = {'acodec': 'opus', 'vcodec': 'none', 'format_note': 'English (default)'}
        combined = dict(audio, vcodec='h264')
        dubbed = dict(audio, format_note='Spanish', language_preference=10)
        self.assertEqual(list(_source_format({'formats': [audio, combined, dubbed]})), [audio])
        self.assertEqual(list(_source_format({'formats': [combined]})), [combined])
        self.assertEqual(list(_source_format({'formats': [{'acodec': 'none'}]})), [])

    @patch('yt_music_dl.media.YoutubeDL')
    def test_requests_one_canonical_video_and_uses_local_download(self, ydl):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            source = work / 'source.webm'
            source.touch()
            client = ydl.return_value.__enter__.return_value
            client.extract_info.return_value = {'id': VIDEO}
            client.prepare_filename.return_value = str(source)
            self.assertEqual(download(VIDEO, work, Mock()), source)
            client.extract_info.assert_called_once_with(f'https://www.youtube.com/watch?v={VIDEO}', download=True)
            self.assertTrue(ydl.call_args.args[0]['noplaylist'])


class LibraryTests(unittest.TestCase):
    def test_locale_paths_and_safe_components(self):
        root = Path('Music')
        english = Metadata(VIDEO, 'A Song', ('Soloist',), ALBUM, 'Album', ('Collection Artist',))
        translated = Metadata(VIDEO, '../' + '曲' * 200, ('Soloist',), ALBUM, '/Colección', ('Collection Artist',))
        expected = root / 'Collection Artist' / f'Album [{ALBUM}]' / f'A Song [{VIDEO}].mp3'
        self.assertEqual(destination(root, english), expected)
        path = destination(root, translated)
        self.assertNotEqual(path, expected)
        self.assertEqual(len(path.relative_to(root).parts), 3)
        self.assertTrue(path.name.endswith(f' [{VIDEO}].mp3'))
        self.assertLessEqual(len(path.name.encode()), 255)

    def test_atomic_publish_refuses_collision_and_can_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, target = root / 'in', root / 'album' / 'out.mp3'
            source.write_bytes(b'first')
            publish(source, target, overwrite=False)
            source.write_bytes(b'second')
            with self.assertRaisesRegex(DownloadError, 'already exists'):
                publish(source, target, overwrite=False)
            self.assertEqual(target.read_bytes(), b'first')
            publish(source, target, overwrite=True)
            self.assertEqual(target.read_bytes(), b'second')
            with patch('yt_music_dl.library.shutil.copyfile', side_effect=OSError('copy failed')):
                with self.assertRaises(OSError):
                    publish(source, target, overwrite=True)
            self.assertEqual(target.read_bytes(), b'second')
            self.assertEqual(list(target.parent.iterdir()), [target])


class CliTests(unittest.TestCase):
    @patch('yt_music_dl.metadata.YTMusic', side_effect=AssertionError('standalone lookup'))
    @patch('yt_music_dl.albums.YTMusic')
    @patch('yt_music_dl.pipeline.download')
    def test_new_boy_from_release_listing(self, download_audio, album_api, standalone):
        playlist = 'OLAK5uy_l-SgYvtF-q0473CYNwrZcfyycBYKmCI8Q'
        release = 'MPREb_NfJJ2Y0w619'
        video = '6e5Ni9_LhU8'
        client = album_api.return_value
        client.get_watch_playlist.side_effect = AssertionError('unexpected watch lookup')
        client.get_album_browse_id.return_value = release
        client.get_album.return_value = {
            'audioPlaylistId': playlist, 'title': '我去2000年（NEW XRCD）',
            'artists': [{'name': '朴樹'}], 'tracks': [{'videoId': video, 'title': 'New Boy'}],
        }

        def generate(listed_id, workspace, warn):
            self.assertEqual(listed_id, video)
            source = workspace / 'tone.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=0.1', str(source)], check=True)
            return source

        download_audio.side_effect = generate
        with tempfile.TemporaryDirectory() as root:
            args = ['--album', f'https://music.youtube.com/playlist?list={playlist}', '--output-dir', root]
            code, stdout, stderr = run_cli(args)
            self.assertEqual(code, 0, stderr)
            path = Path(stdout.strip())
            tags = ID3(path)
            self.assertEqual(str(tags['TALB']), '我去2000年（NEW XRCD）')
            self.assertEqual(str(tags['TRCK']), '1')
            before = path.read_bytes()
            self.assertEqual(run_cli(args)[0], 0)
            self.assertEqual(path.read_bytes(), before)
        download_audio.assert_called_once()

    def test_rejects_url_and_unsupported_locale(self):
        for args in (['https://youtu.be/abcdefghijk'], [VIDEO, '--language', 'not-a-language']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                main(args)
            self.assertEqual(raised.exception.code, 2)

    @patch('yt_music_dl.pipeline.download')
    @patch('yt_music_dl.metadata.YTMusic')
    @patch('yt_music_dl.tags.requests.get')
    def test_generated_audio_tagged_and_saved(self, get, service, download_mock):
        self.assertIsNotNone(shutil.which('ffmpeg'), 'Install FFmpeg to run the integration test')
        client = service.return_value = music_fixture()
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [PNG]

        def generate(_, workspace, warn):
            source = workspace / 'source.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=0.25', str(source)], check=True)
            return source

        download_mock.side_effect = generate
        with tempfile.TemporaryDirectory() as temp:
            args = [VIDEO, '--output-dir', temp, '--language', 'es']
            code, out, err = run_cli(args)
            self.assertEqual(code, 0, err)
            path = Path(out.strip())
            self.assertEqual(path.parent.parent.name, 'Various Artists')
            self.assertEqual(path.parent.name, f'Colección [{ALBUM}]')
            self.assertEqual(path.name, f'Canción _ Uno [{VIDEO}].mp3')
            self.assertGreater(MP3(path).info.length, 0.2)
            tags = ID3(path)
            self.assertEqual(tags.version, (2, 4, 0))
            self.assertEqual(tags['TIT2'].text, ['Canción / Uno'])
            self.assertEqual(tags['TALB'].text, ['Colección'])
            self.assertEqual(tags['TPE1'].text, ['A', 'B'])
            self.assertEqual(tags['TPE2'].text, ['Various Artists'])
            self.assertEqual(str(tags['TDRC']), '2024')
            self.assertEqual(str(tags['TRCK']), '4')
            self.assertEqual(str(tags['TPOS']), '2/3')
            self.assertEqual(tags.getall('APIC')[0].data, PNG)
            original = path.read_bytes()
            code, out, err = run_cli(args)
            self.assertEqual((code, out), (1, ''))
            self.assertIn('already exists', err)
            self.assertEqual(path.read_bytes(), original)

            get.side_effect = requests.ConnectionError('offline')
            code, out, err = run_cli(args + ['--allow-overwrite'])
            self.assertEqual(code, 0, err)
            self.assertIn('Could not embed cover art', err)
            self.assertFalse(ID3(path).getall('APIC'))
            current = path.read_bytes()
            client.get_album.return_value['tracks'] = []
            download_mock.reset_mock()
            code, out, err = run_cli(args + ['--allow-overwrite'])
            download_mock.assert_not_called()
            self.assertEqual((code, out), (1, ''))
            self.assertIn('could not verify the album', err)
            self.assertEqual(path.read_bytes(), current)
            self.assertEqual(list(Path(temp).rglob('*.mp3')), [path])
