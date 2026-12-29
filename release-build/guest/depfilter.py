#!/usr/bin/python3 -I
"""Keep only the fetched files whose content the release source pins.

The fetch VM has network access and runs the project's own build, so its
output is untrusted. This filter reads that output as a tar archive and
accepts a file only when its hash is listed in a file that the source tree
of the release controls:

- gradle/verification-metadata.xml for Maven and Ivy artifacts;
- gradle/wrapper/gradle-wrapper.properties for the Gradle distribution;
- the yarn.lock files under kotlin-js-store and the yarn.lock embedded in
  the verified Kotlin Gradle plugin jar for npm tarballs;

or, for lock entries without an integrity, in npm-pins.txt next to this script.
For a project without Gradle, the lists are package-lock.json and
requirements.txt.

Names and paths inside the archive are never used: every accepted file is
placed at a path derived from the trusted lists, or for a Python wheel, whose
name requirements.txt does not have, from its content. Nothing else about the
archive reaches the output, which the build can read.
"""

import argparse
import base64
import binascii
import email
import hashlib
import json
import os
import posixpath
import re
import sys
import tarfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

VERIFICATION_NS = "{https://schema.gradle.org/dependency-verification}"

# The Kotlin Gradle plugin downloads Node.js, Yarn and Binaryen from Ivy
# repositories with their own layouts. offline.init.gradle.kts points each
# repository at the matching directory here.
IVY_LAYOUTS = {
    ("org.nodejs", "node"): ("nodejs", "v{version}", "node-v{version}"),
    ("com.yarnpkg", "yarn"): ("yarn", "v{version}", "yarn-v{version}"),
    ("com.github.webassembly", "binaryen"): (
        "binaryen",
        "version_{version}",
        "binaryen-version_{version}",
    ),
}

KGP_GROUP = "org.jetbrains.kotlin"
KGP_NAME = "kotlin-gradle-plugin"
KGP_YARN_LOCK = "org/jetbrains/kotlin/gradle/targets/js/yarn/yarn.lock"

# Yarn 1 names offline mirror files with this pattern
# (TarballFetcher.getTarballMirrorPath in yarn 1.22).
YARN_MIRROR_NAME = re.compile(
    r"/(?:(@[^/]+)(?:/|%2f))?[^/]+/(?:-|_attachments)/(?:@[^/]+/)?([^/]+)$"
)

NPM_REGISTRY = "https://registry.npmjs.org/"

HASHES = ("sha256", "sha512")
CHUNK = 1 << 20


class FilterError(Exception):
    pass


def safe_component(value, what):
    if (
        not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\0" in value
        or any(ord(c) < 0x20 for c in value)
    ):
        raise FilterError(f"unsafe {what}: {value!r}")
    return value


def safe_relpath(*parts):
    for part in parts:
        for piece in part.split("/"):
            safe_component(piece, "path component")
    return "/".join(parts)


def maven_path(group, name, version, artifact):
    group_dirs = [safe_component(g, "group") for g in group.split(".")]
    return safe_relpath(
        "maven",
        *group_dirs,
        safe_component(name, "module name"),
        safe_component(version, "version"),
        safe_component(artifact, "artifact name"),
    )


def ivy_path(group, name, version, artifact):
    layout = IVY_LAYOUTS.get((group, name))
    if layout is None:
        return None
    subdir, dir_pattern, prefix_pattern = layout
    expected = f"{name}-{version}"
    if not artifact.startswith(expected):
        return None
    suffix = artifact[len(expected):]
    return safe_relpath(
        "ivy",
        subdir,
        safe_component(dir_pattern.format(version=version), "version directory"),
        safe_component(prefix_pattern.format(version=version) + suffix, "artifact"),
    )


class Wanted:
    """Placements keyed by (hash algorithm, lowercase hex digest)."""

    def __init__(self):
        self.by_hash = {}

    def add(self, algo, digest, path):
        digest = digest.lower()
        if algo not in HASHES or not re.fullmatch(r"[0-9a-f]+", digest):
            raise FilterError(f"bad {algo} digest for {path}: {digest!r}")
        paths = self.by_hash.setdefault((algo, digest), [])
        if path not in paths:
            paths.append(path)


def load_gradle_metadata(path, wanted):
    """Index every artifact hash that verification-metadata.xml lists."""
    tree = ET.parse(path)
    root = tree.getroot()
    components = root.find(f"{VERIFICATION_NS}components")
    if components is None:
        return
    for component in components.findall(f"{VERIFICATION_NS}component"):
        group = component.get("group")
        name = component.get("name")
        version = component.get("version")
        for artifact in component.findall(f"{VERIFICATION_NS}artifact"):
            artifact_name = artifact.get("name")
            paths = [maven_path(group, name, version, artifact_name)]
            ivy = ivy_path(group, name, version, artifact_name)
            if ivy is not None:
                paths.append(ivy)
            for algo in HASHES:
                for element in artifact.findall(f"{VERIFICATION_NS}{algo}"):
                    digests = [element.get("value")]
                    digests += [
                        extra.get("value")
                        for extra in element.findall(f"{VERIFICATION_NS}also-trust")
                    ]
                    for digest in digests:
                        for placement in paths:
                            wanted.add(algo, digest, placement)


def read_properties(path):
    """Read the simple key=value subset of Java properties files."""
    props = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line[0] in "#!":
                continue
            match = re.match(r"((?:[^=:\s\\]|\\.)+)\s*[=:\s]\s*(.*)$", line)
            if not match:
                continue
            key, value = (re.sub(r"\\(.)", r"\1", m) for m in match.groups())
            props[key] = value
    return props


def load_wrapper(path, wanted):
    props = read_properties(path)
    url = props.get("distributionUrl")
    digest = props.get("distributionSha256Sum")
    if not url or not digest:
        raise FilterError(f"{path} must set distributionUrl and distributionSha256Sum")
    basename = posixpath.basename(urllib.parse.urlsplit(url).path)
    placement = safe_relpath("gradle", safe_component(basename, "distribution name"))
    wanted.add("sha256", digest, placement)
    return placement


def parse_yarn_lock(text):
    """Return (resolved URL, integrity or None) for each yarn.lock v1 entry."""
    entries = []
    resolved = integrity = None
    for line in text.splitlines() + [""]:
        if line.startswith("   "):
            continue  # a dependency of the entry, which may be called "resolved" or "integrity"
        if not line.startswith(" "):
            if resolved is not None:
                entries.append((resolved, integrity))
            resolved = integrity = None
            continue
        key, _, value = line.strip().partition(" ")
        if key == "resolved":
            resolved = value.strip('"')
        elif key == "integrity":
            integrity = value.strip('"')
    return entries


def yarn_mirror_name(url):
    pathname = urllib.parse.urlsplit(url).path
    match = YARN_MIRROR_NAME.search(pathname)
    if match:
        scope, basename = match.groups()
        name = f"{scope}-{basename}" if scope else basename
    else:
        name = posixpath.basename(pathname)
    return safe_component(name, "npm tarball name")


def integrity_digests(integrity):
    digests = []
    for token in (integrity or "").split():
        algo, _, value = token.partition("-")
        if algo in HASHES:
            try:
                raw = base64.b64decode(value.split("?")[0], validate=True)
            except binascii.Error as e:
                raise FilterError(f"bad integrity {token!r}") from e
            digests.append((algo, raw.hex()))
    return digests


def load_pins(path):
    pins = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            url, digest = line.split()
            pins[url] = digest.lower()
    return pins


def add_npm_lock(text, source, wanted, pins, problems):
    placements = set()
    for resolved, integrity in parse_yarn_lock(text):
        url = resolved.split("#", 1)[0]
        placement = safe_relpath("npm", yarn_mirror_name(url))
        digests = integrity_digests(integrity)
        if not digests and url in pins:
            digests = [("sha512", pins[url])]
        if not digests:
            problems.append(f"npm: {source} has no integrity for {url} and npm-pins.txt has no pin")
            continue
        for algo, digest in digests:
            wanted.add(algo, digest, placement)
        placements.add(placement)
    return placements


def add_package_lock(path, wanted, problems):
    """Index the tarballs of an npm lock file at their paths in the registry.

    Returns the paths of those that npm installs on every system.
    """
    with open(path, encoding="utf-8") as f:
        packages = json.load(f).get("packages", {})
    needed = set()
    for name, package in packages.items():
        url = package.get("resolved")
        if name == "" or package.get("link"):
            continue  # the project itself, or a directory in it
        digests = integrity_digests(package.get("integrity"))
        if not digests or not url or not url.startswith(NPM_REGISTRY):
            problems.append(f"npm: package-lock.json has no hash or no address in {NPM_REGISTRY} for {name}")
            continue
        placement = safe_relpath("npm-registry", url.removeprefix(NPM_REGISTRY))
        for algo, digest in digests:
            wanted.add(algo, digest, placement)
        if not package.get("optional"):
            needed.add(placement)
    return needed


def add_requirements(path, wanted):
    """Index the files that a pip requirements file accepts, at paths made of their hashes."""
    with open(path, encoding="utf-8") as f:
        lines = [line for line in f if not line.lstrip().startswith("#")]
    for algo, digest in re.findall(r"--hash=(\w+):(\w+)", "".join(lines)):
        if algo in HASHES:
            wanted.add(algo, digest, f"python/{algo}-{digest}")


def wheel_name(path):
    """The file name of a wheel, which pip needs and which says what is in it already."""
    try:
        with zipfile.ZipFile(path) as wheel:
            [info] = [name for name in wheel.namelist() if re.fullmatch(r"[^/]+\.dist-info/WHEEL", name)]
            tags = email.message_from_bytes(wheel.read(info)).get_all("Tag", [])
        columns = zip(*(tag.strip().split("-") for tag in tags), strict=True)
        python, abi, platform = (".".join(sorted(set(column))) for column in columns)
    except (zipfile.BadZipFile, ValueError) as e:
        raise FilterError(f"{path} is not a wheel") from e
    return safe_component(f"{info.removesuffix('.dist-info/WHEEL')}-{python}-{abi}-{platform}.whl", "wheel name")


class Input:
    """A tar archive read by member offsets, so accepted files can be re-read."""

    def __init__(self, path):
        self.path = path
        self.by_hash = {}
        self.members = []  # the sha512 of each regular file
        self.sha512_at = {}
        self.accepted = set()

    def scan(self):
        with open(self.path, "rb") as raw, tarfile.open(fileobj=raw, mode="r:") as tar:
            for member in tar:
                if not member.isreg() or member.issparse():
                    continue
                digests = self._hash(raw, member.offset_data, member.size)
                location = (member.offset_data, member.size)
                for algo in HASHES:
                    self.by_hash.setdefault((algo, digests[algo]), location)
                self.sha512_at[location] = digests["sha512"]
                self.members.append(digests["sha512"])

    def dropped(self):
        """The number of files whose content was not accepted."""
        return sum(sha512 not in self.accepted for sha512 in self.members)

    @staticmethod
    def _hash(raw, offset, size):
        hashers = {algo: hashlib.new(algo) for algo in HASHES}
        here = raw.tell()
        raw.seek(offset)
        left = size
        while left:
            chunk = raw.read(min(CHUNK, left))
            if not chunk:
                raise FilterError("input archive is truncated")
            for h in hashers.values():
                h.update(chunk)
            left -= len(chunk)
        raw.seek(here)
        return {algo: h.hexdigest() for algo, h in hashers.items()}

    def copy(self, location, algo, digest, dest):
        """Copy a member to dest, checking the hash again while copying."""
        offset, size = location
        h = hashlib.new(algo)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            with open(self.path, "rb") as raw, os.fdopen(fd, "wb") as out:
                fd = None
                raw.seek(offset)
                left = size
                while left:
                    chunk = raw.read(min(CHUNK, left))
                    if not chunk:
                        raise FilterError("input archive is truncated")
                    h.update(chunk)
                    out.write(chunk)
                    left -= len(chunk)
            if h.hexdigest() != digest:
                raise FilterError(f"input changed while copying {dest}")
        except BaseException:
            if fd is not None:
                os.close(fd)
            if os.path.lexists(dest):
                os.unlink(dest)
            raise


class Output:
    def __init__(self, root):
        self.root = root
        try:
            os.mkdir(root, 0o755)
        except FileExistsError:
            raise FilterError(f"output {root} already exists") from None
        self.placed = {}
        self.first = {}

    def path(self, rel):
        return os.path.join(self.root, *rel.split("/"))

    def make_parent(self, rel):
        os.makedirs(os.path.dirname(self.path(rel)), mode=0o755, exist_ok=True)

    def place(self, rel, inp, location, algo, digest):
        if rel in self.placed:
            # An artifact can be listed with several hashes of the same file.
            if inp.by_hash.get(self.placed[rel]) != location:
                raise FilterError(f"two different files want {rel}")
            return
        self.make_parent(rel)
        first = self.first.get((algo, digest))
        if first is None:
            inp.copy(location, algo, digest, self.path(rel))
            self.first[(algo, digest)] = rel
        else:
            os.link(self.path(first), self.path(rel))
        self.placed[rel] = (algo, digest)

    def link(self, src_rel, dest_rel):
        if dest_rel in self.placed or os.path.lexists(self.path(dest_rel)):
            return
        self.make_parent(dest_rel)
        os.link(self.path(src_rel), self.path(dest_rel))
        self.placed[dest_rel] = self.placed[src_rel]


def place_wanted(wanted, inp, out):
    for (algo, digest), paths in wanted.by_hash.items():
        location = inp.by_hash.get((algo, digest))
        if location is None:
            continue
        for rel in paths:
            out.place(rel, inp, location, algo, digest)
            inp.accepted.add(inp.sha512_at[location])


def link_module_redirects(out):
    """Link files to the url that their Gradle module file gives.

    verification-metadata.xml names a file by the module file's "name", but
    Gradle downloads it from "url", which may differ: Compose resources list
    library-wasm-js-1.13.0.klib at components-resources-wasmJs-1.13.0.klib,
    and Guava's jre version lists its android jar at
    ../33.7.2-android/guava-33.7.2-android.jar. "files value" in
    https://github.com/gradle/gradle/blob/master/platforms/documentation/docs/src/docs/design/gradle-module-metadata-latest-specification.md
    describes both fields.
    """
    for rel in sorted(out.placed):
        if not (rel.startswith("maven/") and rel.endswith(".module")):
            continue
        component_dir = posixpath.dirname(rel)
        try:
            with open(out.path(rel), encoding="utf-8") as f:
                module = json.load(f)
        except (OSError, ValueError):
            continue
        for variant in module.get("variants", []):
            for file in variant.get("files", []):
                name, url = file.get("name"), file.get("url")
                if not isinstance(name, str) or not isinstance(url, str) or name == url:
                    continue
                target = posixpath.normpath(posixpath.join(component_dir, url))
                if not target.startswith("maven/") or ".." in target.split("/"):
                    continue
                source = posixpath.join(component_dir, name)
                if source in out.placed:
                    out.link(source, safe_relpath(target))


def kgp_yarn_locks(out):
    """The yarn.lock files in the placed Kotlin Gradle plugin jars, with the paths of the jars."""
    for rel in sorted(out.placed):
        parts = rel.split("/")
        if parts[0] != "maven" or not rel.endswith(".jar"):
            continue
        group = ".".join(parts[1:-3])
        name = parts[-3]
        if group != KGP_GROUP or name != KGP_NAME:
            continue
        with zipfile.ZipFile(out.path(rel)) as jar:
            try:
                data = jar.read(KGP_YARN_LOCK)
            except KeyError:
                continue
        yield rel, data.decode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="project source tree of the release")
    parser.add_argument("--input", required=True, help="tar archive from the fetch step")
    parser.add_argument("--output", required=True, help="new directory for accepted files")
    parser.add_argument("--pins", choices=["gradle", "packages"], default="gradle",
                        help="where the source has its hashes: the files of Gradle, or of npm and pip")
    parser.add_argument(
        "--npm-pins",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "npm-pins.txt"),
    )
    args = parser.parse_args(argv)

    try:
        return {"gradle": run, "packages": run_packages}[args.pins](args)
    except FilterError as e:
        print(f"depfilter: {e}", file=sys.stderr)
        return 1


def run(args):
    source = args.source
    problems = []
    wanted = Wanted()
    load_gradle_metadata(os.path.join(source, "gradle", "verification-metadata.xml"), wanted)
    distribution = load_wrapper(
        os.path.join(source, "gradle", "wrapper", "gradle-wrapper.properties"), wanted
    )

    inp = Input(args.input)
    inp.scan()
    out = Output(args.output)
    place_wanted(wanted, inp, out)
    if distribution not in out.placed:
        raise FilterError(f"the input has no Gradle distribution matching {distribution}")
    # Before the links, which could put another component's jar at the plugin's path.
    kgp_locks = list(kgp_yarn_locks(out))
    link_module_redirects(out)

    pins = load_pins(args.npm_pins)
    npm_wanted = Wanted()
    project_locks = []
    store = os.path.join(source, "kotlin-js-store")
    for dirpath, _, filenames in os.walk(store):
        for filename in sorted(filenames):
            if filename == "yarn.lock":
                lock = os.path.join(dirpath, filename)
                with open(lock, encoding="utf-8") as f:
                    rel = os.path.relpath(lock, source)
                    project_locks.append((rel, add_npm_lock(f.read(), rel, npm_wanted, pins, problems)))
    for rel, text in kgp_locks:
        add_npm_lock(text, rel, npm_wanted, pins, problems)
    place_wanted(npm_wanted, inp, out)

    # A tarball that the build needs and the fetch step did not fetch makes
    # the offline yarn install fail. The lock in the Kotlin Gradle plugin lists
    # tooling for every kind of JS task, and the release tasks need only part of
    # it, so what is missing there is not worth a warning.
    for rel, placements in project_locks:
        missing = placements - set(out.placed)
        if missing:
            problems.append(f"npm: {len(missing)} of {len(placements)} tarballs of {rel} were not fetched")

    placed_gradle = sum(1 for rel in out.placed if rel.startswith(("maven/", "ivy/")))
    print(
        f"depfilter: accepted {placed_gradle} Gradle files, "
        f"{sum(1 for rel in out.placed if rel.startswith('npm/'))} npm tarballs and "
        f"{distribution}; dropped {inp.dropped()} files",
        file=sys.stderr,
    )
    warn(problems)
    return 0


def run_packages(args):
    problems = []
    wanted = Wanted()
    needed = add_package_lock(os.path.join(args.source, "package-lock.json"), wanted, problems)
    add_requirements(os.path.join(args.source, "requirements.txt"), wanted)

    inp = Input(args.input)
    inp.scan()
    out = Output(args.output)
    place_wanted(wanted, inp, out)
    wheels = [rel for rel in out.placed if rel.startswith("python/")]
    for rel in wheels:
        out.link(rel, f"wheels/{wheel_name(out.path(rel))}")

    missing = needed - set(out.placed)
    if missing:
        problems.append(f"npm: {len(missing)} of {len(needed)} tarballs of package-lock.json were not fetched")
    print(
        f"depfilter: accepted {sum(rel.startswith('npm-registry/') for rel in out.placed)} npm tarballs and "
        f"{len(wheels)} Python wheels; dropped {inp.dropped()} files",
        file=sys.stderr,
    )
    warn(problems)
    return 0


def warn(problems):
    for problem in problems:
        print(f"depfilter: warning: {problem}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
