# PyInstaller spec: terminus.server and its Python as one folder, for the desktop app.
#   uv sync --no-dev --group package && uv run --no-sync pyinstaller packaging/engine.spec
import sys
import sysconfig
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

# The packages' dist-info carries the licence texts their licences ask us to ship.
PACKAGES = """astropy astropy-iers-data cffi cryptography numpy packaging pillow pycparser
    pyerfa pyyaml scipy setuptools""".split()
# CPython's own licence: beside python.exe on Windows, in the stdlib folder elsewhere.
PYTHON_LICENSE = next(
    str(p)
    for d in (sys.base_prefix, sysconfig.get_path("stdlib"))
    if (p := Path(d) / "LICENSE.txt").is_file()
)

a = Analysis(
    ["engine.py"],
    pathex=["../src"],
    datas=collect_data_files("terminus")
    + [d for p in PACKAGES for d in copy_metadata(p)]
    + [(PYTHON_LICENSE, "python-license")],
    # Never in the installer: the SegFormer weights these load are licensed for
    # research and evaluation only. Without them the engine reads sky by colour.
    excludes=["torch", "torchvision", "transformers", "matplotlib", "tkinter", "pytest"],
)
exe = EXE(
    PYZ(a.pure),
    a.scripts,
    # UTF-8 files and output: Windows' own code page cannot spell every user folder.
    [("X utf8=1", None, "OPTION")],
    exclude_binaries=True,
    name="terminus-engine",
    console=True,  # the app talks to it over stdin and stdout, and hides the window
)
COLLECT(exe, a.binaries, a.datas, name="terminus-engine")
