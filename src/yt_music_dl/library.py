"""Build Jellyfin album paths and publish completed files atomically."""

import os
from pathlib import Path
import re
import shutil
import tempfile
import unicodedata

from .errors import DestinationExists
from .metadata import Metadata


def _component(text: str) -> str:
    text = unicodedata.normalize('NFC', text)
    text = re.sub(r'[\x00-\x1f\x7f/\\]', '_', text)
    text = ' '.join(text.split()).strip('. ')
    # Leave room for IDs and the extension under the Linux 255-byte limit.
    return text.encode('utf-8')[:100].decode('utf-8', errors='ignore').rstrip('. ') or 'Unknown'


def destination(root: Path, metadata: Metadata) -> Path:
    artist = ' & '.join(metadata.album_artists) or 'Unknown Album Artist'
    album = f'{_component(metadata.album)} [{_component(metadata.album_id)}]'
    track = f'{_component(metadata.title)} [{metadata.video_id}].mp3'
    return root / _component(artist) / album / track


def publish(source: Path, target: Path, *, overwrite: bool) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Staging beside the destination also works when a library folder is a mount point.
        with tempfile.TemporaryDirectory(dir=target.parent, prefix='.yt-music-dl-') as work:
            staging = Path(work) / 'track.part'
            shutil.copyfile(source, staging)
            if overwrite:
                os.replace(staging, target)
            else:
                os.link(staging, target)
    except FileExistsError as exc:
        raise DestinationExists(f'File already exists: {target}. Use --allow-overwrite to replace it.') from exc
