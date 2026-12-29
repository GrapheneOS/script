"""The numbers of the current OS releases, which the site shows and no source pins.

The host downloads them itself and accepts only the one form that they have, so
that nothing from the fetch VM or a damaged answer gets into the pages.
"""

import concurrent.futures
import http.client
import re
import subprocess
import urllib.request

from .common import Error, git_env, log, run
from .downloads import SILENCE_SECONDS

BASE = "https://releases.grapheneos.org"
CHANNELS = ("stable", "beta", "alpha")

DEVICE = re.compile(r"[a-z0-9]+")
# More than any answer has.
MAX_BYTES = 200
CONNECTIONS = 8


def devices(project, commit, path):
    """The device names in the file path of commit, one on each line."""
    text = run(
        ["git", "-C", project, "cat-file", "blob", f"{commit}:./{path}"],
        env=git_env(), stdout=subprocess.PIPE,
    ).stdout.decode(errors="replace")
    names = text.splitlines()
    if not names or not all(map(DEVICE.fullmatch, names)):
        raise Error(f"{path} of {commit} is not a list of device names")
    return names


def fetch(names):
    """The metadata of the current release of each device and channel, by its name on the server."""
    log(f"downloading the release numbers from {BASE}")
    pairs = [(device, channel) for device in names for channel in CHANNELS]
    with concurrent.futures.ThreadPoolExecutor(CONNECTIONS) as pool:
        texts = list(pool.map(lambda pair: _fetch_one(*pair), pairs))
    return {f"{device}-{channel}": text for (device, channel), text in zip(pairs, texts)}


def _fetch_one(device, channel):
    url = f"{BASE}/{device}-{channel}"
    try:
        with urllib.request.urlopen(url, timeout=SILENCE_SECONDS) as response:
            text = response.read(MAX_BYTES).decode("ascii", errors="replace")
    except (OSError, http.client.HTTPException) as e:
        raise Error(f"cannot download {url}: {e}") from e
    if not re.fullmatch(rf"[0-9]{{10}} [0-9]+ {device} {channel}\n", text):
        raise Error(f"{url} is not the metadata of a release: {ascii(text)}")
    return text
