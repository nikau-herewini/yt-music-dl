class DownloadError(Exception):
    """An operation could not produce a finished MP3."""


class DestinationExists(DownloadError):
    """No-overwrite publication found an existing destination."""
