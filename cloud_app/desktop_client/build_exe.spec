# PyInstaller spec for DAVIN Autoposter Desktop Client (NO secrets / NO .env bundled!)
from pathlib import Path

block_cipher = None
root = Path(SPECPATH)

a = Analysis(
    [str(root / "__main__.py")],
    pathex=[str(root.parent.parent)],
    binaries=[],
    datas=[
        (str(root / "static"), "cloud_app/desktop_client/static"),
        (str(root / "integrity_manifest.json"), "cloud_app/desktop_client"),
    ],
    hiddenimports=[
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["cloud_app.auth_server"],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DAVINAutoposterDesktop",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="DAVINAutoposterDesktop",
)
