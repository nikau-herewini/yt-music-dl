"""Command-line interface for yt-music-dl."""

import argparse
from pathlib import Path
import sys

from ytmusicapi.constants import SUPPORTED_LANGUAGES

from .errors import DownloadError
from .pipeline import save_track
from .validation import valid_video_id


def _video_id(value):
    if not valid_video_id(value):
        raise argparse.ArgumentTypeError('expected an 11-character YouTube video ID, not a URL')
    return value


def _language(value):
    if value not in SUPPORTED_LANGUAGES:
        raise argparse.ArgumentTypeError(f'unsupported locale {value!r}; choose from {", ".join(sorted(SUPPORTED_LANGUAGES))}')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description='Save a tagged MP3 in a Jellyfin album folder.')
    parser.add_argument('video_id', metavar='VIDEO_ID', type=_video_id)
    parser.add_argument('--language', metavar='LOCALE', type=_language, default='en',
                        help='YouTube Music metadata and path locale (default: en)')
    parser.add_argument('--output-dir', metavar='DIR', type=Path, default=Path('.'),
                        help='Jellyfin music library root (default: current directory)')
    parser.add_argument('--allow-overwrite', action='store_true', help='replace an existing MP3 on success')
    args = parser.parse_args(argv)

    def report(message):
        print(message, file=sys.stderr)

    try:
        path = save_track(args.video_id, language=args.language, output_dir=args.output_dir,
                          overwrite=args.allow_overwrite, report=report,
                          warn=lambda message: report(f'Warning: {message}'))
    except (DownloadError, OSError) as exc:
        report(f'Error: {exc}')
        return 1
    except KeyboardInterrupt:
        report('Interrupted.')
        return 130
    print(path)
    return 0
