# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller single-file build specification for InstagramUnsave.exe."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files

_PROJECT_ROOT = Path(SPECPATH).resolve()
_FRONTEND_DIST = _PROJECT_ROOT / "frontend" / "dist"
_FRONTEND_INDEX = _FRONTEND_DIST / "index.html"
_APP_ICON = _PROJECT_ROOT / "assets" / "icon.ico"

if not _FRONTEND_INDEX.is_file():
    raise SystemExit(
        f"Missing built frontend bundle at {_FRONTEND_INDEX}. "
        "Run `npm --prefix frontend run build` before building InstagramUnsave.exe."
    )
if not _APP_ICON.is_file():
    raise SystemExit(
        f"Missing application icon at {_APP_ICON}. "
        "Run `python scripts/generate_icon.py` before building InstagramUnsave.exe."
    )

curl_datas, curl_binaries, curl_hidden = collect_all("curl_cffi")
certifi_datas = collect_data_files("certifi")

datas = [
    (str(_FRONTEND_DIST), "frontend/dist"),
    *curl_datas,
    *certifi_datas,
]

binaries = [
    *curl_binaries,
]

hiddenimports = [
    *curl_hidden,
    "_cffi_backend",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.lifespan.on",
    "backend.app.main",
]

a = Analysis(
    [str(_PROJECT_ROOT / "desktop_launcher.py")],
    pathex=[str(_PROJECT_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["websockets", "watchfiles", "yaml", "dotenv", "httptools"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="InstagramUnsave",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    icon=str(_APP_ICON),
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
