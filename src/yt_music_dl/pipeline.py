"""Run the download pipeline without depending on an interactive CLI."""

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from .errors import DownloadError
from .library import destination, publish
from .media import convert, download
from .metadata import lookup
from .tags import write_tags


def save_track(video_id: str, *, language: str, output_dir: Path, overwrite: bool, report, warn,
               scratch_dir: Path | None = None) -> Path:
    if not shutil.which('ffmpeg'):
        raise DownloadError('FFmpeg is not on PATH. Install a build with libmp3lame.')
    with TemporaryDirectory(prefix='yt-music-dl-', dir=scratch_dir) as temp:
        work = Path(temp)
        report(f'Downloading {video_id}...')
        source = download(video_id, work, warn)
        report('Converting to MP3...')
        mp3 = work / 'converted.mp3'
        convert(source, mp3)
        report('Verifying YouTube Music album metadata...')
        metadata = lookup(video_id, language)
        target = destination(output_dir, metadata)
        if not overwrite and (target.exists() or target.is_symlink()):
            raise DownloadError(f'File already exists: {target}. Use --allow-overwrite to replace it.')
        report('Writing ID3 tags...')
        write_tags(mp3, metadata, warn)
        publish(mp3, target, overwrite=overwrite)
    return target
