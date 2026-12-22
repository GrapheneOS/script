"""Android SDK packages installed from pinned zips, without sdkmanager.

AGP finds installed packages by their package.xml, which sdkmanager writes and
the zips do not contain. install() writes a minimal one from the package's
source.properties.
"""

import os
import shutil
import stat
import tempfile
import zipfile
from xml.sax.saxutils import escape, quoteattr

from guest.depfilter import read_properties

from .common import Error

# Change this when package_xml() changes, so that cached images are rebuilt.
PACKAGE_XML_VERSION = 1


def revision_xml(revision):
    parts = revision.split()[0].split(".") if revision.strip() else []
    if not 1 <= len(parts) <= 3 or not all(part.isascii() and part.isdigit() for part in parts):
        raise Error(f"unexpected Pkg.Revision {revision!r}")
    fields = "".join(f"<{name}>{int(part)}</{name}>" for name, part in zip(["major", "minor", "micro"], parts))
    return f"<revision>{fields}</revision>"


def package_xml(package, properties):
    """The package.xml of an installed SDK package such as "platforms;android-37.1"."""
    xsi = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
    if package.split(";")[0] == "platforms":
        details = (
            f'<type-details {xsi} xsi:type="ns6:platformDetailsType">'
            f"<api-level>{escape(properties['AndroidVersion.ApiLevel'])}</api-level>"
            f"<codename>{escape(properties.get('AndroidVersion.CodeName', ''))}</codename>"
        )
        if properties.get("AndroidVersion.ExtensionLevel"):
            details += f"<extension-level>{int(properties['AndroidVersion.ExtensionLevel'])}</extension-level>"
        if properties.get("AndroidVersion.IsBaseSdk"):
            details += f"<base-extension>{escape(properties['AndroidVersion.IsBaseSdk'])}</base-extension>"
        details += f"<layoutlib api={quoteattr(properties['Layoutlib.Api'])}/></type-details>"
    else:
        details = f'<type-details {xsi} xsi:type="ns5:genericDetailsType"/>'
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<ns2:repository xmlns:ns2="http://schemas.android.com/repository/android/common/02"'
        ' xmlns:ns5="http://schemas.android.com/repository/android/generic/02"'
        ' xmlns:ns6="http://schemas.android.com/sdk/android/repo/repository2/04">'
        f'<localPackage path={quoteattr(package)} obsolete="false">'
        f"{details}{revision_xml(properties['Pkg.Revision'])}"
        f"<display-name>{escape(properties.get('Pkg.Desc', package))}</display-name>"
        "</localPackage></ns2:repository>\n"
    )


def install(archive, package, sdk_root):
    """Unpack the zip of package into sdk_root and write its package.xml."""
    parts = package.split(";")
    if any(part in ("", ".", "..") or "/" in part for part in parts):
        raise Error(f"unexpected SDK package name {package!r}")
    target = os.path.join(sdk_root, *parts)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    work = tempfile.mkdtemp(dir=sdk_root, prefix=".unpack-")
    try:
        links = []
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                extracted = z.extract(info, work)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    links.append((z.read(info), extracted))
                elif not info.is_dir():
                    os.chmod(extracted, 0o755 if mode & 0o111 else 0o644)
        # zipfile writes a link, such as llvm-strip in the NDK, as a file that contains the path of its target.
        for content, path in links:
            os.unlink(path)
            os.symlink(content, os.fsencode(path))
        tops = os.listdir(work)
        if len(tops) != 1:
            raise Error(f"{archive} for {package} has {len(tops)} top-level entries, expected one")
        os.rename(os.path.join(work, tops[0]), target)
    finally:
        shutil.rmtree(work)
    properties = read_properties(os.path.join(target, "source.properties"))
    with open(os.path.join(target, "package.xml"), "w", encoding="utf-8") as f:
        f.write(package_xml(package, properties))
