"""Save an album track without replacing an existing copy."""

from .errors import DestinationExists, DownloadError
from .library import destination
from .pipeline import save_verified_track


def _existing(root, metadata):
    album_suffix = f' [{metadata.album_id}]'
    track_suffix = f' [{metadata.video_id}].mp3'
    for artist in root.iterdir() if root.is_dir() else ():
        if artist.is_symlink() or not artist.is_dir():
            continue
        for album in artist.iterdir():
            if album.name.endswith(album_suffix) and not album.is_symlink() and album.is_dir():
                for track in album.iterdir():
                    if track.name.endswith(track_suffix) and not track.is_symlink() and track.is_file():
                        return track
    return None


def save_album_track(metadata, *, output_dir, report, warn, scratch_dir=None):
    """Return (path, skipped). Match release and video IDs even if titles change."""
    if not metadata.video_id or not metadata.available:
        raise DownloadError(f'Album track {metadata.track} has no available verified video.')
    if (path := _existing(output_dir, metadata)) is not None:
        return path, True
    try:
        path = save_verified_track(metadata, output_dir=output_dir, overwrite=False,
                                   report=report, warn=warn, scratch_dir=scratch_dir)
    except DestinationExists:
        # Another process may have published the same track after the check.
        target = destination(output_dir, metadata)
        if not target.is_symlink() and target.is_file():
            return target, True
        raise
    return path, False
