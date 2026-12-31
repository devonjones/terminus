# PyInstaller spec: terminus.server and its Python as one folder, for the desktop app.
#   uv run --group package pyinstaller packaging/engine.spec
from PyInstaller.utils.hooks import collect_data_files, copy_metadata

# The packages' dist-info carries the licence texts their licences ask us to ship.
PACKAGES = ["astropy", "astropy-iers-data", "cryptography", "numpy", "pillow", "pyerfa", "pyyaml", "scipy"]  # fmt: skip

a = Analysis(
    ["engine.py"],
    pathex=["../src"],
    datas=collect_data_files("terminus") + [d for p in PACKAGES for d in copy_metadata(p)],
    # Never in the installer: the SegFormer weights these load are licensed for
    # research and evaluation only. Without them the engine reads sky by colour.
    excludes=["torch", "torchvision", "transformers", "matplotlib", "tkinter", "pytest"],
)
exe = EXE(
    PYZ(a.pure),
    a.scripts,
    exclude_binaries=True,
    name="terminus-engine",
    console=True,  # the app talks to it over stdin and stdout, and hides the window
)
COLLECT(exe, a.binaries, a.datas, name="terminus-engine")
