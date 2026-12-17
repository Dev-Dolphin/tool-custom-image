# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for Batch Image Studio (Windows Portable --onedir).

Builds `dist/BatchImageStudio/BatchImageStudio.exe`:
- Fast 1-2s startup (no slow --onefile DLL unpacking into %TEMP%)
- Clean no-console GUI launch (auto-opens browser + Windows System Tray icon)
- Keeps `models/` external next to the .exe so AI .onnx weights persist cleanly
"""

import os
import sys
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

IS_MACOS = sys.platform == "darwin"

datas = [
    ("templates", "templates"),
    ("static", "static"),
]
binaries = []
hiddenimports = [
    "app",
    "ai_bg_provider",
    "waitress",
    "pystray",
    "pystray._darwin" if IS_MACOS else "pystray._win32",
    "onnxruntime",
    "onnxruntime.capi._pybind_state",
    "pooch",
    "pymatting",
    "scipy.ndimage",
    "scipy.special.cython_special",
]
if IS_MACOS:
    hiddenimports += ["AppKit", "Foundation", "objc"]

for pkg in ("rembg", "onnxruntime"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

for pkg in ("onnxruntime",):
    try:
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

for pkg in ("rembg", "pystray"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

for meta_pkg in ("rembg", "onnxruntime", "pooch", "pymatting", "scikit-image", "scipy", "Pillow", "Flask"):
    try:
        datas += copy_metadata(meta_pkg)
    except Exception:
        pass

icon_file = os.path.join("build", "app_icon.icns" if IS_MACOS else "app_icon.ico")
icon_arg = icon_file if os.path.isfile(icon_file) else None

a = Analysis(
    ["desktop_launcher.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "pytest",
        "IPython",
        "jupyter",
        "notebook",
        "PyQt5",
        "PyQt6",
        "PySide6",
        "wx",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BatchImageStudio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_arg,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="BatchImageStudio",
)

if IS_MACOS:
    app = BUNDLE(
        coll,
        name="BatchImageStudio.app",
        icon=icon_arg,
        bundle_identifier="com.devdolphin.batchimagestudio",
        info_plist={
            "CFBundleName": "Batch Image Studio",
            "CFBundleDisplayName": "Batch Image Studio",
            "CFBundleShortVersionString": "1.0.0",
            "NSHighResolutionCapable": True,
            "LSUIElement": True,
        },
    )
