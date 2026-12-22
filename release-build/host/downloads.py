"""Pinned downloads, kept in the cache by sha256."""

import hashlib
import http.client
import os
import time
import urllib.request

from .common import Error, file_sha256, log, make_file

# For one file. The largest pinned one has about 150 MB.
MAX_BYTES = 1 << 30
MAX_SECONDS = 3600
# A server that sends nothing for this long is an error.
SILENCE_SECONDS = 60


def fetch(cache, url, sha256):
    """Return the path of the file at url, downloading it if it is not cached.

    The file is checked against sha256 every time it is returned, so a cached
    file that changed is caught before it is used.
    """
    path = os.path.join(cache, "downloads", sha256)
    if not os.path.exists(path):
        log(f"downloading {url}")
        try:
            make_file(path, lambda partial: _download(url, sha256, partial))
        except (OSError, http.client.HTTPException) as e:
            raise Error(f"cannot download {url}: {e}") from e
    actual = file_sha256(path)
    if actual != sha256:
        raise Error(f"cached {path} has sha256 {actual}, expected {sha256}; delete it to download it again")
    return path


def _download(url, sha256, path):
    digest = hashlib.sha256()
    size = 0
    deadline = time.monotonic() + MAX_SECONDS
    request = urllib.request.Request(url, headers={"User-Agent": "release-build"})
    with open(path, "wb") as out, urllib.request.urlopen(request, timeout=SILENCE_SECONDS) as response:
        # read1 returns what has arrived, so a slow server cannot delay the checks.
        while chunk := response.read1(1 << 20):
            size += len(chunk)
            if size > MAX_BYTES:
                raise Error(f"{url} is larger than {MAX_BYTES} bytes")
            if time.monotonic() > deadline:
                raise Error(f"{url} took longer than {MAX_SECONDS} seconds")
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != sha256:
        raise Error(f"{url} has sha256 {digest.hexdigest()}, expected {sha256}")
    os.chmod(path, 0o444)
