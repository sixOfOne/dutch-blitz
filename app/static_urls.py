"""Cache-busting URLs for the files served under /static.

Cloudflare caches /static/* for four hours and keeps the query string in
its cache key. A link like /static/style.css?v=<hash of the file> therefore
gets a fresh copy from the origin as soon as the file's contents change,
instead of the old stylesheet Cloudflare kept after a deploy.
"""

import hashlib
from functools import cache
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"
VERSION_LENGTH = 10


@cache
def _file_version(name: str) -> str | None:
    """First 10 hex digits of the SHA-256 of one static file, or None if unreadable.

    Hashes are cached for the life of the process. The files ship inside the
    image, so they only change with a new deploy, which starts a new process.
    """
    root = STATIC_DIR.resolve()
    path = (root / name).resolve()
    # Only files inside the static directory get a version.
    if root not in path.parents:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()[:VERSION_LENGTH]


def static_url(name: str) -> str:
    """Return /static/<name>?v=<hash>, or the plain path if the file is missing."""
    version = _file_version(name)
    if version is None:
        return f"/static/{name}"
    return f"/static/{name}?v={version}"
