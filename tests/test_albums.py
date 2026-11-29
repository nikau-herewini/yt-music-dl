import unittest
from unittest.mock import patch

from yt_music_dl.albums import resolve_album, validate_album_url
from yt_music_dl.metadata import MetadataRejected, MetadataUnavailable


HOST = 'https://music.youtube.com'
BROWSE = HOST + '/browse/MPREb_example'
PLAYLIST = HOST + '/playlist?list=OLAK5uy_example'


class AlbumTests(unittest.TestCase):
    def test_share_urls(self):
        self.assertEqual(validate_album_url(BROWSE + '?si=token'), BROWSE)
        self.assertEqual(validate_album_url(PLAYLIST + '&si=token'), PLAYLIST)

    def test_rejects_non_release_urls(self):
        for url in [None, BROWSE.replace('https:', 'http:'), BROWSE.replace('.com', '.com.evil'),
                    BROWSE.replace('music.', 'me@music.'), BROWSE + '/more', BROWSE + '\n',
                    HOST + '/browse/UCexample', HOST + '/watch?v=abcdefghijk',
                    HOST + '/playlist?list=PLexample', PLAYLIST + '&list=OLAK5uy_other']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_album_url(url)

    @patch('yt_music_dl.albums.YTMusic')
    def test_playlist_snapshot(self, factory):
        api = factory.return_value
        api.get_album_browse_id.return_value = 'MPREb_example'
        track = {'title': 'One', 'videoId': 'abcdefghijk', 'artists': [{'name': 'Guest'}],
                 'discNumber': 1, 'trackNumber': 7}
        api.get_album.return_value = {
            'title': 'Release', 'audioPlaylistId': 'OLAK5uy_example', 'year': 2024,
            'artists': [{'name': 'Group'}], 'discCount': 2,
            'thumbnails': [{'url': 'https://example.org/cover'}],
            'tracks': [track, {**track, 'isAvailable': False}, {'title': 'Hidden'}, None, track],
        }
        rows = resolve_album(PLAYLIST, 'de')
        factory.assert_called_once_with(language='de')
        api.get_album_browse_id.assert_called_once_with('OLAK5uy_example')
        api.get_album.assert_called_once_with('MPREb_example')
        self.assertEqual([r.video_id for r in rows], ['abcdefghijk', 'abcdefghijk', '', '', 'abcdefghijk'])
        self.assertEqual([r.available for r in rows], [True, False, False, False, True])
        self.assertEqual(rows[2].track, '3')
        self.assertEqual(rows[2].title, 'Hidden')
        row = rows[0]
        self.assertEqual((row.album, row.album_id, row.album_artists, row.artists),
                         ('Release', 'MPREb_example', ('Group',), ('Guest',)))
        self.assertEqual((row.disc, row.track, row.year), ('1/2', '7', '2024'))
        self.assertEqual(row.artwork_urls, ('https://example.org/cover',))

    @patch('yt_music_dl.albums.YTMusic')
    def test_playlist_identity(self, factory):
        api = factory.return_value
        api.get_album_browse_id.return_value = 'PLinvalid'
        with self.assertRaises(MetadataRejected):
            resolve_album(PLAYLIST, 'en')
        api.get_album.assert_not_called()
        api.get_album_browse_id.return_value = 'MPREb_wrong'
        api.get_album.return_value = {'audioPlaylistId': 'OLAK5uy_other'}
        with self.assertRaises(MetadataRejected):
            resolve_album(PLAYLIST, 'en')

    @patch('yt_music_dl.albums.YTMusic')
    def test_direct_lookup_errors(self, factory):
        api = factory.return_value
        api.get_album.return_value = {'title': 'Empty', 'tracks': []}
        with self.assertRaises(MetadataUnavailable):
            resolve_album(BROWSE, 'en')
        api.get_album.assert_called_once_with('MPREb_example')
        api.get_album_browse_id.assert_not_called()
        api.get_album.side_effect = TimeoutError('upstream timeout')
        with self.assertRaises(MetadataUnavailable):
            resolve_album(BROWSE, 'en')
