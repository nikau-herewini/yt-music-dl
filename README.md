# yt-music-dl

A Linux-first CLI that saves a public YouTube video as an ID3-tagged MP3 in a Jellyfin music library. Only download audio you have permission to save.

## Install

Use Python 3.10 or newer and install FFmpeg with the `libmp3lame` encoder (for example, the `ffmpeg` package on Ubuntu). For YouTube downloads, install [Deno](https://docs.deno.com/runtime/getting_started/installation/) and put it on your PATH. The Python package installs yt-dlp with its [EJS components](https://github.com/yt-dlp/yt-dlp/wiki/EJS).

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

## Use

```sh
yt-music-dl VIDEO_ID --output-dir /path/to/Music --language en
```

- Replace `VIDEO_ID` with the 11-character ID, not the URL. For an ID that starts with `-`, put the options first and pass the ID after `--`.
- `--output-dir` defaults to the current directory. Point Jellyfin's Music library at this root.
- `--language` defaults to `en` and changes the metadata locale, not the audio track. YouTube Music may return untranslated fields. Changing locales can create another path for the same video.
- The final path is printed to stdout. Progress, warnings, and errors go to stderr.

```text
Music/Album Artist/Album Title [album ID]/Track Title [video ID].mp3
```

The CLI downloads a source stream with yt-dlp and converts it to MP3 at LAME VBR quality 2. It only saves the result if YouTube Music confirms the exact ID and its album. Another upload of the same song is not a match. Public videos without a verified album, and those that need an account, are not supported.

Mutagen writes ID3v2.4 tags; available release year and track/disc numbers are included. JPEG or PNG cover art is embedded when available. All discs share one album folder. If the album artist is missing, the folder is named `Unknown Album Artist` and the tag is omitted.

Use `--allow-overwrite` to replace an existing MP3 only after the new file is complete. Without this flag, the destination filesystem must support hard links for atomic no-overwrite publication. Keep temporary space available for the source and converted audio.

## Test

```sh
python -m unittest discover -s tests -v
```

Tests mock YouTube services and use FFmpeg to generate and convert a local tone, then verify the MP3 and its tags. The suite does not require Deno or network access after installation.
