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

The CLI downloads a source stream with yt-dlp and converts it to MP3 at LAME VBR quality 2. Before downloading, it checks that YouTube Music confirms the exact ID and its album. Another upload of the same song is not a match. Public videos without a verified album, and those that need an account, are not supported.

Mutagen writes ID3v2.4 tags; available release year and track/disc numbers are included. JPEG or PNG cover art is embedded when available. All discs share one album folder. If the album artist is missing, the folder is named `Unknown Album Artist` and the tag is omitted.

Use `--allow-overwrite` to replace an existing MP3 only after the new file is complete. Without this flag, the destination filesystem must support hard links for atomic no-overwrite publication. Keep temporary space available for the source and converted audio.

## Whole albums

Pass a YouTube Music album link instead of a video ID to download a whole release:

```sh
yt-music-dl --album 'https://music.youtube.com/playlist?list=OLAK5uy_l-SgYvtF-q0473CYNwrZcfyycBYKmCI8Q' --output-dir /path/to/Music
```

Use a YouTube Music album browse URL or an album playlist URL. Ordinary playlists are not albums. Album mode reads the release listing and uses its track IDs, order, and album metadata. It does not ask each video's watch page to identify its album. If the release lists a music video, the downloader uses that exact video; it does not search for a studio recording. Existing tracks for the same release are skipped by default, and a failed track does not stop subsequent tracks.

## Docker service

The `linux/amd64` image is `ghcr.io/nikau-herewini/yt-music-dl:latest`. Successful default-branch builds also publish a `sha-<full commit SHA>` tag. The image starts the REST service by default. To run the CLI instead, pass `yt-music-dl` and its arguments as the container command.

The API has **no authentication**. Run one replica on a trusted network shared with the scheduler. Do not publish the port or route public traffic to it. The service needs outbound internet access to YouTube.

Create a Docker network with `docker network create music-agents`, attach the scheduler to it, and use this Compose configuration:

```yaml
services:
  downloader:
    image: ghcr.io/nikau-herewini/yt-music-dl:latest
    init: true
    restart: unless-stopped
    environment:
      YT_MUSIC_DL_LANGUAGE: en
    volumes:
      - /srv/jellyfin/Music:/music
      - download-state:/var/lib/yt-music-dl
    networks:
      - music-agents
volumes:
  download-state:
networks:
  music-agents:
    external: true
```

| Container path | Purpose |
| --- | --- |
| `/music` | Persistent library bind mount. Create the host directory before deployment. The image runs as UID/GID `10001:10001`; grant it write access to the library and Jellyfin read access. Use a dedicated library directory, without symlinks to other mounts. |
| `/var/lib/yt-music-dl` | Persistent state volume. `jobs.sqlite3`, SQLite sidecars, and `worker.lock` live here. Do not share it between replicas. Stop the service before taking a filesystem backup of the whole volume. |
| `/tmp/yt-music-dl` | Disposable, disk-backed work area. No backup required. The service removes stale download directories here at startup. Allow space for both source and converted audio. |

For single-video jobs, server mode always atomically replaces an existing MP3 **at the computed path** after the new file is ready. A failure before replacement leaves the existing file intact. Changes to metadata can cause a new path; the service does not remove the old one. The final copy is staged in the destination album directory, so the library also needs room for that copy. After an unclean stop, hidden `.yt-music-dl-*` staging directories in albums may be removed while the service is stopped. Jellyfin indexes files through its own library scans.

### Schedule a download

Use Pi Pocket or another scheduler to make this request when the download is due. Use one idempotency key per scheduled occurrence and reuse it when retrying that occurrence:

```sh
curl -fsS http://downloader:8080/v1/downloads \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: music-task-2026-12-01T0800' \
  --data '{"video_id":"abcdefghijk"}'
```

The response is `202 Accepted` with `id` and `status_url`. Poll that URL with `GET` for `queued`, `running`, `succeeded`, or `failed`. A successful job reports `path` relative to `/music`. A failed job reports `error` and, for new failures, an `error_code`: `metadata_rejected`, `metadata_unavailable`, or `download_failed`. See the container logs for details.

### Schedule a whole album

```sh
curl -fsS http://downloader:8080/v1/albums \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: release-task-2026-12-01T0800' \
  --data '{"album_url":"https://music.youtube.com/playlist?list=OLAK5uy_l-SgYvtF-q0473CYNwrZcfyycBYKmCI8Q"}'
```

Poll `GET /v1/albums/{id}` for the batch result and per-track progress. Batch status moves from `queued` to `resolving`, then `running`. Terminal statuses are `succeeded` (including already-present tracks), `partial` (some tracks failed), and `failed`. The `counts` object distinguishes `succeeded` from `skipped` tracks. Acceptance is not evidence of a verified album or a saved MP3. After verification the service persists the release snapshot: a restart or track retry does not replace it with a newer listing. Use `POST /v1/albums/{id}/retry` to retry failed tracks without resubmitting successful tracks. Keep the original idempotency key when retrying the initial submission.

### Inspect the queue

```sh
curl -fsS http://downloader:8080/v1/downloads
```

The response contains `active` and `recent_failures` arrays. `active` lists the current download first, then ready jobs in submission order, then jobs awaiting or undergoing verification. `recent_failures` lists up to 20 failures from the last 24 hours, newest first. Older jobs can still be checked by ID until they expire.

Active jobs also report `stage` on both endpoints: `pending_verification`, `verifying`, `waiting_to_retry`, `ready`, or `downloading`. `waiting_to_retry` includes `retry_at`. Once verified, jobs include `title`, `artists`, and `album`. Verified metadata confirms the exact track and album, not that the audio can be downloaded.

- Only `video_id` is accepted in the request body. Configure the locale server-side with `YT_MUSIC_DL_LANGUAGE` (default `en`).
- A repeated key and video ID return the existing job. Using the same key for a different video returns `409`. To submit an intentional new download, use a new key or omit it.
- The queue accepts up to 100 unfinished jobs across both workers. At capacity it returns `429` with `Retry-After`.
- One worker verifies metadata while another downloads. Unsupported tracks fail before download. An unavailable metadata lookup retries after 15 seconds, then after 60 seconds. Ready jobs can pass jobs awaiting retries.
- Queued jobs and verified metadata survive restarts. Interrupted verification runs again; an interrupted download starts again using the stored metadata. A restart after file replacement but before the success record is written can repeat the replacement. Finished records and their keys are kept for about 30 days. Expiration never deletes MP3s.

## Test

```sh
python -m pip install '.[server]'
python -m unittest discover -s tests -v
```

Tests mock YouTube services and use FFmpeg to generate and convert a local tone, then verify the MP3 and its tags. The suite does not require Deno or network access after installation.
