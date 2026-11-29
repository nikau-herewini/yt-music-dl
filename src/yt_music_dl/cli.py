"""Command-line interface for yt-music-dl."""

import argparse
from pathlib import Path
import sys

from ytmusicapi.constants import SUPPORTED_LANGUAGES

from . import albums
from .album_pipeline import save_album_track
from .errors import DownloadError
from .pipeline import save_track
from .validation import valid_video_id


def _video_id(value):
    if not valid_video_id(value):
        raise argparse.ArgumentTypeError('expected an 11-character YouTube video ID, not a URL')
    return value


def _album_url(value):
    try:
        return albums.validate_album_url(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _language(value):
    if value not in SUPPORTED_LANGUAGES:
        raise argparse.ArgumentTypeError(f'unsupported locale {value!r}; choose from {", ".join(sorted(SUPPORTED_LANGUAGES))}')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description='Save a tagged MP3 in a Jellyfin album folder.')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('video_id', metavar='VIDEO_ID', nargs='?', type=_video_id)
    source.add_argument('--album', metavar='URL', type=_album_url, help='save the tracks from a YouTube Music album')
    parser.add_argument('--language', metavar='LOCALE', type=_language, default='en',
                        help='YouTube Music metadata and path locale (default: en)')
    parser.add_argument('--output-dir', metavar='DIR', type=Path, default=Path('.'),
                        help='Jellyfin music library root (default: current directory)')
    parser.add_argument('--allow-overwrite', action='store_true', help='replace an existing MP3 on success')
    args = parser.parse_args(argv)

    if args.album is not None and args.allow_overwrite:
        parser.error('--allow-overwrite is not supported with --album')

    def report(message):
        print(message, file=sys.stderr)

    try:
        if args.album is not None:
            tracks = albums.resolve_album(args.album, args.language)
            saved = skipped_count = failures = 0
            for track in tracks:
                try:
                    path, skipped = save_album_track(track, output_dir=args.output_dir, report=report,
                                                     warn=lambda message: report(f'Warning: {message}'))
                except (DownloadError, OSError) as exc:
                    report(f'Error ({track.video_id or track.title or track.track}): {exc}')
                    failures += 1
                    continue
                if skipped:
                    skipped_count += 1
                    report(f'Skipped existing track: {track.video_id}')
                else:
                    saved += 1
                print(path)
            report(f'Album: {saved} saved, {skipped_count} skipped, {failures} failed.')
            return int(bool(failures))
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
