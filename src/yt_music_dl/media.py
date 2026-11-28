"""Download a single source stream and convert it to MP3."""

from pathlib import Path
import subprocess

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpError

from .errors import DownloadError


def _source_format(context):
    # yt-dlp supplies formats in ascending order of preference.
    audio = [f for f in context['formats'] if f.get('acodec') not in (None, 'none')]
    if not audio:
        return
    defaults = [f for f in audio if '(default)' in (f.get('format_note') or '')]
    if defaults:
        audio = defaults
    else:
        preferred = max(f.get('language_preference') or 0 for f in audio)
        if preferred > 0:
            audio = [f for f in audio if f.get('language_preference') == preferred]
    audio_only = [f for f in audio if f.get('vcodec') == 'none']
    yield (audio_only or audio)[-1]


class _Logger:
    def __init__(self, warn):
        self.warn = warn

    def debug(self, message):
        pass

    def info(self, message):
        pass

    def warning(self, message):
        self.warn(message)

    def error(self, message):
        # The exception is reported once by the CLI.
        pass


def download(video_id: str, workspace: Path, warn) -> Path:
    opts = {
        'format': _source_format,
        'outtmpl': str(workspace / 'source.%(ext)s'),
        'noplaylist': True,
        'logger': _Logger(warn),
        'noprogress': True,
        'socket_timeout': 30,
    }
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f'https://www.youtube.com/watch?v={video_id}', download=True)
            if info.get('id') != video_id:
                raise DownloadError('yt-dlp returned a different video ID.')
            source = Path(ydl.prepare_filename(info))
    except YtDlpError as exc:
        raise DownloadError(f'yt-dlp download failed: {exc}') from exc
    if not source.is_file():
        raise DownloadError('yt-dlp did not produce a source file.')
    return source


def convert(source: Path, target: Path) -> None:
    try:
        subprocess.run(
            ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-n',
             '-i', str(source), '-map', '0:a:0', '-map_metadata', '-1',
             '-c:a', 'libmp3lame', '-q:a', '2', str(target)],
            check=True, capture_output=True, text=True, errors='replace',
        )
    except subprocess.CalledProcessError as exc:
        raise DownloadError(f'FFmpeg conversion failed: {exc.stderr.strip()}') from exc
    except OSError as exc:
        raise DownloadError(f'Could not run FFmpeg: {exc}') from exc
