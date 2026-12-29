import base64
import hashlib
import importlib.util
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

GUEST = Path(__file__).resolve().parents[1] / "guest"
spec = importlib.util.spec_from_file_location("depfilter", GUEST / "depfilter.py")
depfilter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(depfilter)

DIST = b"gradle distribution"
JS_JODA = b"js-joda tarball"
KARMA = b"karma tarball"


def sha(data, algo="sha512"):
    return hashlib.new(algo, data).hexdigest()


def integrity(data):
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def lock_entry(name, url, data=None):
    text = f'"{name}":\n  version "1"\n  resolved "{url}"\n'
    if data is not None:
        text += f"  integrity {integrity(data)}\n"
    return text + "\n"


def kgp_jar(lock_text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as jar:
        jar.writestr(depfilter.KGP_YARN_LOCK, lock_text)
    return buf.getvalue()


def write_source(root, artifacts, js_lock=""):
    """artifacts: list of (group, name, version, artifact name, content or {algorithm: digest})."""
    components = {}
    for group, name, version, artifact, data in artifacts:
        digests = data if isinstance(data, dict) else {"sha512": sha(data)}
        hashes = "".join(f'<{algo} value="{digest}" origin="test"/>' for algo, digest in digests.items())
        components.setdefault((group, name, version), []).append(f'<artifact name="{artifact}">{hashes}</artifact>')
    xml = "".join(
        f'<component group="{g}" name="{n}" version="{v}">{"".join(a)}</component>'
        for (g, n, v), a in components.items()
    )
    gradle = root / "gradle"
    (gradle / "wrapper").mkdir(parents=True)
    (gradle / "verification-metadata.xml").write_text(
        '<verification-metadata xmlns="https://schema.gradle.org/dependency-verification">'
        f"<components>{xml}</components></verification-metadata>"
    )
    (gradle / "wrapper" / "gradle-wrapper.properties").write_text(
        "distributionUrl=https\\://services.gradle.org/distributions/gradle-9.9.3-bin.zip\n"
        f"distributionSha256Sum={sha(DIST, 'sha256')}\n"
    )
    store = root / "kotlin-js-store" / "wasm"
    store.mkdir(parents=True)
    (store / "yarn.lock").write_text(js_lock)


def write_input(path, files, links=()):
    with tarfile.open(path, "w") as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in links:
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)


def run_filter(tmp_path, pins=None):
    pins_path = tmp_path / "pins.txt"
    pins_path.write_text(pins or "")
    out = tmp_path / "out"
    code = depfilter.main(
        [
            "--source", str(tmp_path / "src"),
            "--input", str(tmp_path / "in.tar"),
            "--output", str(out),
            "--npm-pins", str(pins_path),
        ]
    )
    return code, out


def files(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if not path.is_dir())


def test_places_files_by_hash_and_ignores_archive_names(tmp_path, capsys):
    jar = b"library jar"
    write_source(tmp_path / "src", [("com.example", "lib", "1.0", "lib-1.0.jar", jar)])
    write_input(
        tmp_path / "in.tar",
        [
            ("../../outside/lib-1.0.jar", jar),
            ("caches/other-component/lib-1.0.jar", jar),
            ("gradle-9.9.3-bin.zip", DIST),
            ("caches/com.example/lib/1.0/x/lib-1.0.jar", b"tampered jar"),
            ("extra.jar", b"not listed anywhere"),
        ],
        links=[("link.jar", "/etc/passwd")],
    )

    code, out = run_filter(tmp_path)

    assert code == 0
    assert (out / "maven/com/example/lib/1.0/lib-1.0.jar").read_bytes() == jar
    assert (out / "gradle/gradle-9.9.3-bin.zip").read_bytes() == DIST
    # Nothing else is written: the build must not see the names in the archive.
    assert files(out) == ["gradle/gradle-9.9.3-bin.zip", "maven/com/example/lib/1.0/lib-1.0.jar"]
    assert not (tmp_path / "outside").exists()
    # The second copy of the accepted jar and the link do not count as dropped files.
    err = capsys.readouterr().err
    assert "accepted 1 Gradle files, 0 npm tarballs" in err and "dropped 2 files" in err
    assert "extra.jar" not in err


def test_artifact_with_two_hashes_of_one_file(tmp_path):
    jar = b"library jar"
    digests = {"sha256": sha(jar, "sha256"), "sha512": sha(jar)}
    write_source(tmp_path / "src", [("com.example", "lib", "1.0", "lib-1.0.jar", digests)])
    write_input(tmp_path / "in.tar", [("gradle-9.9.3-bin.zip", DIST), ("a.jar", jar), ("copy-of-a.jar", jar)])

    code, out = run_filter(tmp_path)

    assert code == 0
    assert (out / "maven/com/example/lib/1.0/lib-1.0.jar").read_bytes() == jar


def test_artifact_with_hashes_of_two_files_is_rejected(tmp_path, capsys):
    digests = {"sha256": sha(b"one jar", "sha256"), "sha512": sha(b"another jar")}
    write_source(tmp_path / "src", [("com.example", "lib", "1.0", "lib-1.0.jar", digests)])
    write_input(tmp_path / "in.tar", [("gradle-9.9.3-bin.zip", DIST), ("a.jar", b"one jar"), ("b.jar", b"another jar")])

    code, _ = run_filter(tmp_path)

    assert code == 1
    assert "two different files want maven/com/example/lib/1.0/lib-1.0.jar" in capsys.readouterr().err


def test_input_that_changes_after_the_scan_is_rejected(tmp_path):
    jar = b"library jar"
    write_input(tmp_path / "in.tar", [("lib.jar", jar)])
    inp = depfilter.Input(tmp_path / "in.tar")
    inp.scan()
    location = inp.by_hash["sha512", sha(jar)]
    with open(tmp_path / "in.tar", "r+b") as f:
        f.seek(location[0])
        f.write(b"LIBRARY")

    with pytest.raises(depfilter.FilterError, match="changed while copying"):
        inp.copy(location, "sha512", sha(jar), tmp_path / "lib.jar")

    assert not (tmp_path / "lib.jar").exists()


def test_requires_the_gradle_distribution(tmp_path, capsys):
    write_source(tmp_path / "src", [])
    write_input(tmp_path / "in.tar", [("gradle-9.9.3-bin.zip", b"other distribution")])

    code, _ = run_filter(tmp_path)

    assert code == 1
    assert "no Gradle distribution" in capsys.readouterr().err


def test_ivy_layouts_for_kotlin_web_tooling(tmp_path):
    node = b"node tarball"
    binaryen = b"binaryen tarball"
    write_source(
        tmp_path / "src",
        [
            ("org.nodejs", "node", "24.22.1", "node-24.22.1-linux-x64.tar.gz", node),
            ("com.github.webassembly", "binaryen", "133", "binaryen-133-x86_64-linux.tar.gz", binaryen),
        ],
    )
    write_input(tmp_path / "in.tar", [("a", node), ("b", binaryen), ("c", DIST)])

    code, out = run_filter(tmp_path)

    assert code == 0
    assert (out / "ivy/nodejs/v24.22.1/node-v24.22.1-linux-x64.tar.gz").read_bytes() == node
    assert (out / "ivy/binaryen/version_133/binaryen-version_133-x86_64-linux.tar.gz").read_bytes() == binaryen
    assert (out / "maven/org/nodejs/node/24.22.1/node-24.22.1-linux-x64.tar.gz").samefile(
        out / "ivy/nodejs/v24.22.1/node-v24.22.1-linux-x64.tar.gz"
    )


def test_links_gradle_module_redirects(tmp_path):
    android_jar = b"guava android"
    klib = b"klib"
    module = json.dumps(
        {
            "variants": [
                {"files": [{"name": "guava-1-android.jar", "url": "../1-android/guava-1-android.jar"}]},
                {"files": [{"name": "library-1.klib", "url": "guava-1.klib"}]},
                {"files": [{"name": "guava-1-android.jar", "url": "../../../../../../escape.jar"}]},
            ]
        }
    ).encode()
    write_source(
        tmp_path / "src",
        [
            ("com.google.guava", "guava", "1-jre", "guava-1-jre.module", module),
            ("com.google.guava", "guava", "1-jre", "guava-1-android.jar", android_jar),
            ("com.google.guava", "guava", "1-jre", "library-1.klib", klib),
        ],
    )
    write_input(tmp_path / "in.tar", [("m", module), ("j", android_jar), ("k", klib), ("d", DIST)])

    code, out = run_filter(tmp_path)

    assert code == 0
    assert (out / "maven/com/google/guava/guava/1-android/guava-1-android.jar").read_bytes() == android_jar
    assert (out / "maven/com/google/guava/guava/1-jre/guava-1.klib").read_bytes() == klib
    assert not list(tmp_path.rglob("escape.jar"))


def test_yarn_lock_comes_only_from_the_pinned_plugin_jar(tmp_path):
    # The module file of another component puts its jar where the plugin's jar would be.
    jar = kgp_jar(lock_entry("evil", "https://registry.yarnpkg.com/evil/-/evil-1.0.0.tgz", b"evil"))
    plugin = "org/jetbrains/kotlin/kotlin-gradle-plugin/2.5.0/kotlin-gradle-plugin-2.5.0.jar"
    module = json.dumps({"variants": [{"files": [{"name": "lib-1.jar", "url": f"../../../../{plugin}"}]}]}).encode()
    write_source(
        tmp_path / "src",
        [("com.example", "lib", "1", "lib-1.module", module), ("com.example", "lib", "1", "lib-1.jar", jar)],
    )
    write_input(tmp_path / "in.tar", [("m", module), ("j", jar), ("d", DIST), ("evil", b"evil")])

    code, out = run_filter(tmp_path)

    assert code == 0
    assert (out / "maven" / plugin).read_bytes() == jar
    assert not (out / "npm").exists()


def test_npm_tarballs_from_project_lock_kgp_lock_and_pins(tmp_path, capsys):
    karma_url = "https://codeload.github.com/Kotlin/karma/tar.gz/239a8fc"
    unpinned_url = "https://codeload.github.com/example/unpinned/tar.gz/abc"
    jar = kgp_jar(
        lock_entry("karma", karma_url)
        + lock_entry("other", unpinned_url)
        + lock_entry("unused", "https://registry.yarnpkg.com/unused/-/unused-1.0.0.tgz", b"not fetched")
    )
    js_lock = lock_entry(
        "@js-joda/core@3.2.0",
        "https://registry.yarnpkg.com/@js-joda/core/-/core-3.2.0.tgz#0123",
        JS_JODA,
    ) + lock_entry("missing", "https://registry.yarnpkg.com/missing/-/missing-1.0.0.tgz", b"absent")
    write_source(
        tmp_path / "src",
        [("org.jetbrains.kotlin", "kotlin-gradle-plugin", "2.5.0", "kotlin-gradle-plugin-2.5.0-gradle96.jar", jar)],
        js_lock,
    )
    write_input(
        tmp_path / "in.tar",
        [("jar", jar), ("dist", DIST), ("joda", JS_JODA), ("karma", KARMA), ("junk.tgz", b"junk")],
    )

    code, out = run_filter(tmp_path, pins=f"# comment\n{karma_url} {sha(KARMA)}\n")

    assert code == 0
    assert (out / "npm/@js-joda-core-3.2.0.tgz").read_bytes() == JS_JODA
    assert (out / "npm/239a8fc").read_bytes() == KARMA
    assert sorted(p.name for p in (out / "npm").iterdir()) == ["239a8fc", "@js-joda-core-3.2.0.tgz"]
    err = capsys.readouterr().err
    assert f"no integrity for {unpinned_url}" in err
    # Only a missing tarball of the project's own lock is worth a warning.
    assert "1 of 2 tarballs of kotlin-js-store/wasm/yarn.lock were not fetched" in err
    assert "gradle96.jar were not fetched" not in err


def test_yarn_lock_dependencies_are_not_fields_of_the_entry():
    lock = (
        'a@^1:\n  version "1"\n  resolved "https://x.test/a.tgz"\n  integrity sha512-aaaa\n'
        '  dependencies:\n    integrity "^2"\n    resolved "^3"\n\n'
        'b@^1:\n  version "1"\n  resolved "https://x.test/b.tgz"\n'
    )
    assert depfilter.parse_yarn_lock(lock) == [
        ("https://x.test/a.tgz", "sha512-aaaa"), ("https://x.test/b.tgz", None),
    ]


def test_refuses_existing_output(tmp_path, capsys):
    write_source(tmp_path / "src", [])
    write_input(tmp_path / "in.tar", [("d", DIST)])
    (tmp_path / "out").mkdir()

    code, out = run_filter(tmp_path)

    assert code == 1
    assert "already exists" in capsys.readouterr().err
    assert list(out.iterdir()) == []


@pytest.mark.parametrize(
    "url, name",
    [
        ("https://registry.yarnpkg.com/webpack/-/webpack-5.0.0.tgz", "webpack-5.0.0.tgz"),
        ("https://registry.yarnpkg.com/@babel/core/-/core-7.0.0.tgz", "@babel-core-7.0.0.tgz"),
        ("https://registry.npmjs.org/@scope%2fpkg/-/pkg-1.0.0.tgz", "@scope-pkg-1.0.0.tgz"),
        ("https://codeload.github.com/Kotlin/karma/tar.gz/239a8fc", "239a8fc"),
    ],
)
def test_yarn_mirror_names(url, name):
    assert depfilter.yarn_mirror_name(url) == name


@pytest.mark.parametrize("value", ["", ".", "..", "a/b", "a\\b", "a\0b", "a\nb"])
def test_rejects_unsafe_components(value):
    with pytest.raises(depfilter.FilterError):
        depfilter.safe_component(value, "test")


# package-lock.json and requirements.txt


def wheel(name="lib_x-1.0", tags=("cp314-cp314-manylinux2014_x86_64", "cp314-cp314-manylinux_2_17_x86_64")):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(f"{name}.dist-info/WHEEL", "Wheel-Version: 1.0\n" + "".join(f"Tag: {tag}\n" for tag in tags))
    return buf.getvalue()


def run_packages(tmp_path, packages, requirements, fetched):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/package-lock.json").write_text(json.dumps({"packages": {"": {"name": "site"}} | packages}))
    (tmp_path / "src/requirements.txt").write_text(requirements)
    write_input(tmp_path / "in.tar", fetched)
    out = tmp_path / "out"
    code = depfilter.main([
        "--source", str(tmp_path / "src"), "--input", str(tmp_path / "in.tar"), "--output", str(out), "--pins", "packages",
    ])
    return code, out


def npm_package(path, data, **fields):
    return {"resolved": f"https://registry.npmjs.org/{path}", "integrity": integrity(data)} | fields


def test_packages_are_accepted_by_hash_only(tmp_path, capsys):
    good = wheel()
    code, out = run_packages(
        tmp_path,
        {
            "node_modules/@s/a": npm_package("@s/a/-/a-1.tgz", b"a"),
            "node_modules/b": npm_package("b/-/b-1.tgz", b"b"),
            "node_modules/mac": npm_package("mac/-/mac-1.tgz", b"mac", optional=True),
        },
        f"lib-x==1.0 \\\n    --hash=sha256:{sha(b'other platform', 'sha256')} \\\n    --hash=sha256:{sha(good, 'sha256')}\n"
        f"# --hash=sha256:{sha(b'comment', 'sha256')}\n",
        [("x/1", b"a"), ("x/2", b"tampered b"), ("x/3", good), ("x/4", wheel("evil-1.0")), ("x/5", b"comment")],
    )

    assert code == 0
    assert (out / "npm-registry/@s/a/-/a-1.tgz").read_bytes() == b"a"
    name = "lib_x-1.0-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
    assert (out / "wheels" / name).read_bytes() == good
    assert files(out) == [
        "npm-registry/@s/a/-/a-1.tgz", f"python/sha256-{sha(good, 'sha256')}", f"wheels/{name}",
    ]
    err = capsys.readouterr().err
    assert "accepted 1 npm tarballs and 1 Python wheels; dropped 3 files" in err
    assert "warning: npm: 1 of 2 tarballs" in err


@pytest.mark.parametrize("package", [
    {"resolved": "https://registry.npmjs.org/a/-/a-1.tgz"},
    {"resolved": "git+ssh://git@github.com/a/a.git#1", "integrity": integrity(b"a")},
    {"integrity": integrity(b"a")},
])
def test_package_without_hash_or_registry_is_not_accepted(tmp_path, capsys, package):
    code, out = run_packages(tmp_path, {"node_modules/a": package}, "", [("a", b"a")])
    assert code == 0 and files(out) == []
    assert "has no hash or no address in https://registry.npmjs.org/ for node_modules/a" in capsys.readouterr().err


def test_lock_file_cannot_place_a_tarball_elsewhere(tmp_path):
    code, _ = run_packages(tmp_path, {"node_modules/a": npm_package("../../a.tgz", b"a")}, "", [("a", b"a")])
    assert code == 1 and not (tmp_path / "a.tgz").exists()


@pytest.mark.parametrize("data", [b"not a zip", wheel(tags=()), wheel(tags=("py3-none",)), wheel(name="a/b-1")])
def test_pinned_file_that_is_not_a_wheel(tmp_path, capsys, data):
    code, _ = run_packages(tmp_path, {}, f"a==1 --hash=sha256:{sha(data, 'sha256')}", [("a", data)])
    assert code == 1 and "is not a wheel" in capsys.readouterr().err
