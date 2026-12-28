# -*- mode: python ; coding: utf-8 -*-
"""
packaging/kikyo.spec
『棋響 (Kikyo)』Windows 向け PyInstaller (--onedir) ビルド定義。
"""

from pathlib import Path

ROOT_DIR = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT_DIR / "coach_gui" / "static"), "coach_gui/static"),
]
floodgate_db = ROOT_DIR / "floodgate_signatures.json"
if floodgate_db.is_file():
    datas.append((str(floodgate_db), "."))

hiddenimports = []

excludes = [
    "tkinter",
    "_tkinter",
    "unittest",
    "pytest",
    "numpy",
    "scipy",
    "matplotlib",
    "PIL",
    "pandas",
    "sklearn",
    "torch",
    "IPython",
    "jupyter",
]

a = Analysis(
    [str(ROOT_DIR / "shogi_coach_gui.py")],
    pathex=[str(ROOT_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Kikyo",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Kikyo",
)
