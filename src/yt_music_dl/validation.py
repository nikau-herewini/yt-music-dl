"""Input shared by the CLI and job API."""

import re


def valid_video_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', value) is not None
