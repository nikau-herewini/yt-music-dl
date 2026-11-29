"""Resolve a YouTube Music release without searching or substituting tracks."""

import re
from urllib.parse import parse_qs, urlsplit

from ytmusicapi import YTMusic

from .metadata import (Metadata, MetadataRejected, MetadataUnavailable, _artwork,
                       _names, _number, _position, _text)
from .validation import valid_video_id

_HOST = 'music.youtube.com'
_BROWSE = re.compile(r'MPRE[A-Za-z0-9_-]+')
_PLAYLIST = re.compile(r'OLAK5uy_[A-Za-z0-9_-]+')


def validate_album_url(url: str) -> str:
    """Return the canonical release URL. Never follow a caller-supplied URL."""
    error = ValueError('Expected an HTTPS YouTube Music release URL (MPRE browse or OLAK5uy_ playlist).')
    if not isinstance(url, str) or not url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise error
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc.lower() != _HOST:
        raise error
    query = parse_qs(parts.query, keep_blank_values=True)
    if parts.path.startswith('/browse/') and _BROWSE.fullmatch(parts.path[8:]):
        return f'https://{_HOST}{parts.path}'
    ids = query.get('list', [])
    if parts.path == '/playlist' and len(ids) == 1 and _PLAYLIST.fullmatch(ids[0]):
        return f'https://{_HOST}/playlist?list={ids[0]}'
    raise error


def resolve_album(url: str, language: str) -> list[Metadata]:
    """Read one release snapshot. Keep listed IDs even when a row is unavailable."""
    canonical = validate_album_url(url)
    try:
        client = YTMusic(language=language)
        playlist = None
        if '/playlist?' in canonical:
            playlist = canonical.split('=', 1)[1]
            browse = client.get_album_browse_id(playlist)
            if not isinstance(browse, str) or not _BROWSE.fullmatch(browse):
                raise MetadataRejected('YouTube Music could not verify this album playlist.')
        else:
            browse = canonical.rsplit('/', 1)[1]
        album = client.get_album(browse)
        if playlist and album.get('audioPlaylistId') != playlist:
            raise MetadataRejected('The release does not match the requested album playlist.')
        title = _text(album.get('title'))
        tracks = album.get('tracks')
        if not title or not isinstance(tracks, list) or not tracks:
            raise MetadataUnavailable('YouTube Music returned incomplete album data.')
        artists = _names(album.get('artists'))
        year = _number(album.get('year'))
        rows = []
        for index, row in enumerate(tracks, 1):
            row = row if isinstance(row, dict) else {}
            video_id = row.get('videoId')
            name = _text(row.get('title'))
            credited = _names(row.get('artists')) or artists
            listed_id = video_id if valid_video_id(video_id) else ''
            available = row.get('isAvailable', True) is True and bool(listed_id and name and credited)
            rows.append(Metadata(
                video_id=listed_id, available=available, title=name, artists=credited,
                album_id=browse, album=title, album_artists=artists,
                year=year if year and len(year) == 4 else None,
                track=_number(row.get('trackNumber')) or str(index),
                disc=_position(row.get('discNumber'), album.get('discCount')),
                artwork_urls=_artwork(album.get('thumbnails'), row.get('thumbnails')),
            ))
        return rows
    except (MetadataRejected, MetadataUnavailable):
        raise
    except Exception as exc:
        raise MetadataUnavailable(f'YouTube Music album lookup failed: {exc}') from exc
