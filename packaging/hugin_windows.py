"""Fetch the pinned Hugin for Windows and lay out what the app ships.

    python packaging/hugin_windows.py app/vendor/hugin app/release/gpl-sources

The first folder gets the six tools terminus runs, their DLLs and cpfind's cloud
model. The second gets the matching source of the GPL parts, which must be
offered wherever the installer is (GPLv2 section 3).
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

SF = "https://downloads.sourceforge.net/project/"
MSI = (
    SF + "hugin/hugin/hugin-2025.0/Hugin-2025.0.1-win64.msi",
    "ba40159130200568c09b8fbe329b631b9afaff7e5fbeae3dd2812333c46e9fca",
)
HUGIN_SOURCE = (
    SF + "hugin/hugin/hugin-2025.0/hugin-2025.0.1.tar.bz2",
    "7cf8eb33a6a8848cc7f816faf4bc88389228883d5513136dccb5cb243912ab79",
)
SOURCES = [
    HUGIN_SOURCE,
    (
        SF + "panotools/libpano13/libpano13-2.9.23/libpano13-2.9.23.tar.gz",
        "e7c076d37a14c39434962115e47ddbe18452ca3de5ce40e2aaefa7cf5815ea28",
    ),
    (
        "https://github.com/Exiv2/exiv2/archive/refs/tags/v0.28.5.tar.gz",
        "e1671f744e379a87ba0c984617406fdf8c0ad0c594e5122f525b2fb7c28d394d",
    ),
]
GPL_TEXT = "hugin-2025.0.1/platforms/windows/huginsetup/Licenses/GPLv2.txt"

# The import closure of mosaic.TOOLS, read from the PE import tables.
TOOLS = "pto_gen cpfind cpclean autooptimiser nona pano_modify"
DLLS = (
    "brotlicommon brotlidec celeste deflate exiv2 glew32 huginbase Iex-3_3 IlmThread-3_3 "
    "Imath-3_2 jpeg62 lcms2-2 libexpat liblzma libpng16 localfeatures OpenEXR-3_3 "
    "OpenEXRCore-3_3 pano13 sqlite3 tiff vigraimpex zlib1"
)
# Microsoft's runtime, which a clean Windows does not have.
RUNTIME = "msvcp140 vcomp140 vcruntime140 vcruntime140_1"


def fetch(url, sha256, folder):
    name = url.rsplit("/", 1)[1]
    path = os.path.join(folder, "exiv2-" + name if "exiv2" in url else name)
    with urllib.request.urlopen(url, timeout=60) as r, open(path, "wb") as fh:
        shutil.copyfileobj(r, fh)
    with open(path, "rb") as fh:
        got = hashlib.file_digest(fh, "sha256").hexdigest()
    if got != sha256:
        raise SystemExit(f"{url}: sha256 is {got}, expected {sha256}")
    return path


def lay_out(extracted, out):
    """Copy the shipped files; a missing one raises, so a new Hugin cannot half-work."""
    os.makedirs(os.path.join(out, "bin"))
    hugin = os.path.join(extracted, "Hugin")
    files = [(os.path.join(hugin, "bin"), t + ".exe") for t in TOOLS.split()]
    files += [(os.path.join(hugin, "bin"), d + ".dll") for d in DLLS.split()]
    files += [(os.path.join(extracted, "System64"), d + ".dll") for d in RUNTIME.split()]
    for folder, name in files:
        shutil.copy2(os.path.join(folder, name), os.path.join(out, "bin", name))
    data = os.path.join("share", "hugin", "data")  # cpfind --celeste looks beside bin/
    os.makedirs(os.path.join(out, data))
    shutil.copy2(os.path.join(hugin, data, "celeste.model"), os.path.join(out, data))


def main(out, sources):
    os.makedirs(sources, exist_ok=True)
    for url, sha256 in SOURCES:
        fetch(url, sha256, sources)
    with tempfile.TemporaryDirectory() as tmp:
        msi = fetch(*MSI, tmp)
        extracted = os.path.join(tmp, "msi")
        # An administrative extract: installs nothing and touches no PATH.
        # One string: msiexec wants the quotes inside TARGETDIR="...", not around it.
        cmd = f'msiexec /a "{msi}" /qn TARGETDIR="{extracted}"'
        subprocess.run(cmd, check=True, timeout=300)
        lay_out(extracted, out)
    with tarfile.open(os.path.join(sources, os.path.basename(HUGIN_SOURCE[0]))) as tar:
        with tar.extractfile(GPL_TEXT) as src, open(os.path.join(out, "GPLv2.txt"), "wb") as dst:
            shutil.copyfileobj(src, dst)


if __name__ == "__main__":
    main(*sys.argv[1:])
