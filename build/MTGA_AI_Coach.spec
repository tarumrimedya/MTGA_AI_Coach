# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "app" / "static"), "app/static"),
    (str(ROOT / "app" / "mtga" / "seed_formats.json"), "app/mtga"),
]

# Kritik dist-info metadata (httpx2, httpcore2, opentelemetry-api, google-genai)
for pkg in ("httpx2", "httpcore2", "opentelemetry-api", "google-genai"):
    try:
        datas += copy_metadata(pkg)
    except Exception:
        pass

for pkg in ("certifi", "webview", "pythonnet", "clr_loader"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

binaries = []
for pkg in ("webview", "clr_loader"):
    try:
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.lifespan.on",
    "clr",
    "clr_loader",
    "cffi",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
]

for pkg in ("google.genai", "httpx2", "httpcore2", "opentelemetry", "truststore", "anyio"):
    try:
        mods = collect_submodules(pkg)
        if pkg == "google.genai":
            mods = [m for m in mods if not m.startswith("google.genai.tests")]
        hiddenimports += mods
    except Exception:
        pass

a = Analysis(
    [str(ROOT / "desktop.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["google.genai.tests", "pytest", "tkinter", "matplotlib", "numpy", "scipy", "pandas"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MTGA_AI_Coach",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "build" / "icon.ico"),
    version=str(ROOT / "build" / "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MTGA_AI_Coach",
)
