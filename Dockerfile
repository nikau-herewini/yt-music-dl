FROM denoland/deno:bin AS deno

FROM python:3.12-slim-bookworm
LABEL org.opencontainers.image.source="https://github.com/nikau-herewini/yt-music-dl"
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/downloader
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 downloader \
    && useradd --uid 10001 --gid 10001 --create-home downloader \
    && install -d -o 10001 -g 10001 /music /var/lib/yt-music-dl
COPY --from=deno /deno /usr/local/bin/deno
WORKDIR /opt/yt-music-dl
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir '.[server]' \
    && deno --version
USER 10001:10001
WORKDIR /music
EXPOSE 8080
CMD ["yt-music-dl-server"]
