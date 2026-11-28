"""Write verified music tags and optional embedded cover art."""

from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK
import requests

from .errors import DownloadError

_MAX_ARTWORK_BYTES = 8 * 1024 * 1024


def _cover(urls, warn):
    for url in urls:
        try:
            with requests.get(url, timeout=(5, 10), stream=True, allow_redirects=False) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    continue
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > _MAX_ARTWORK_BYTES:
                        break
                else:
                    if data.startswith(b'\xff\xd8\xff'):
                        return 'image/jpeg', bytes(data)
                    if data.startswith(b'\x89PNG\r\n\x1a\n'):
                        return 'image/png', bytes(data)
        except requests.RequestException:
            continue
    if urls:
        warn('Could not embed cover art. Expected a JPEG or PNG up to 8 MiB.')
    return None


def write_tags(path, metadata, warn):
    tags = ID3()
    for frame, value in (
        (TIT2, metadata.title), (TPE1, metadata.artists), (TALB, metadata.album),
        (TPE2, metadata.album_artists), (TDRC, metadata.year),
        (TRCK, metadata.track), (TPOS, metadata.disc),
    ):
        if value:
            tags.add(frame(encoding=3, text=[value] if isinstance(value, str) else list(value)))
    if cover := _cover(metadata.artwork_urls, warn):
        mime, data = cover
        tags.add(APIC(encoding=3, mime=mime, type=3, desc='Cover', data=data))
    try:
        tags.save(path, v1=0, v2_version=4)
    except OSError as exc:
        raise DownloadError(f'Could not write ID3 tags: {exc}') from exc
