"""Resolve YouTube Music metadata without substituting another upload."""

from dataclasses import dataclass

from ytmusicapi import YTMusic

from .errors import DownloadError


class MetadataRejected(DownloadError):
    """YouTube Music returned a track that does not meet our requirements."""


class MetadataUnavailable(DownloadError):
    """The lookup did not produce a usable upstream response."""


@dataclass(frozen=True)
class Metadata:
    video_id: str
    title: str
    artists: tuple[str, ...]
    album_id: str
    album: str
    album_artists: tuple[str, ...] = ()
    year: str | None = None
    track: str | None = None
    disc: str | None = None
    artwork_urls: tuple[str, ...] = ()
    available: bool = True


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _names(items):
    return tuple(name for item in items or () if (name := _text(item.get("name"))))


def _exact_track(tracks, video_id):
    return next((track for track in tracks or () if track.get("videoId") == video_id), None)


def _number(value):
    value = str(value)
    return value if value.isascii() and value.isdecimal() and value.lstrip("0") else None


def _position(number, total):
    number, total = _number(number), _number(total)
    if number and total and int(total) >= int(number):
        return f"{number}/{total}"
    return number


def _artwork(*groups):
    urls = []
    for group in groups:
        images = sorted(
            group or (),
            key=lambda img: int(_number(img.get("width")) or 0)
            * int(_number(img.get("height")) or 0),
            reverse=True,
        )
        urls.extend(url for img in images if (url := _text(img.get("url"))).startswith("https://"))
    return tuple(dict.fromkeys(urls))


def lookup(video_id: str, language: str) -> Metadata:
    try:
        return _lookup(YTMusic(language=language), video_id)
    except (MetadataRejected, MetadataUnavailable):
        raise
    except Exception as exc:
        # ytmusicapi can also raise parser errors when YouTube changes its responses.
        raise MetadataUnavailable(f"YouTube Music lookup failed: {exc}") from exc


def _lookup(client, video_id):
    song = client.get_song(video_id)
    details = song.get("videoDetails") or {}
    returned_id = details.get("videoId")
    if returned_id != video_id:
        playability = (song.get("playabilityStatus") or {}).get("status")
        if not returned_id and playability not in ("ERROR", "UNPLAYABLE", "LOGIN_REQUIRED"):
            raise MetadataUnavailable(f"YouTube Music returned incomplete song data for {video_id}.")
        raise MetadataRejected(f"YouTube Music did not return a record for {video_id}.")

    watch = client.get_watch_playlist(videoId=video_id, limit=1)
    if not isinstance(watch.get("tracks"), list):
        raise MetadataUnavailable(f"YouTube Music returned incomplete track data for {video_id}.")
    watch_track = _exact_track(watch.get("tracks"), video_id) or {}
    album_id = _text((watch_track.get("album") or {}).get("id"))
    if not album_id.startswith("MPRE"):
        raise MetadataRejected(f"YouTube Music has no album for the exact video ID {video_id}.")

    album = client.get_album(album_id)
    album_title = _text(album.get("title"))
    album_tracks = album.get("tracks")
    if not album_title or not isinstance(album_tracks, list):
        raise MetadataUnavailable(f"YouTube Music returned incomplete album data for {video_id}.")
    track = _exact_track(album_tracks, video_id)
    if track is None:
        raise MetadataRejected(f"YouTube Music could not verify the album for {video_id}.")

    title = _text(track.get("title")) or _text(watch_track.get("title")) or _text(details.get("title"))
    channel = _text(details.get("author"))
    artists = _names(watch_track.get("artists")) or _names(track.get("artists")) or ((channel,) if channel else ())
    if not title or not artists:
        raise MetadataRejected(f"YouTube Music has no title or artist for {video_id}.")

    year = _number(album.get("year"))
    disc = _position(track.get("discNumber"), album.get("discCount"))
    return Metadata(
        video_id=video_id,
        title=title,
        artists=artists,
        album_id=album_id,
        album=album_title,
        album_artists=_names(album.get("artists")),
        year=year if year and len(year) == 4 else None,
        track=_number(track.get("trackNumber")),
        disc=disc,
        artwork_urls=_artwork(
            album.get("thumbnails"),
            track.get("thumbnails"),
            watch_track.get("thumbnail"),
            (details.get("thumbnail") or {}).get("thumbnails"),
        ),
    )
