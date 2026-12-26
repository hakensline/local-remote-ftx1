# -*- mode: python ; coding: utf-8 -*-
# Recette PyInstaller : LOCAL REMOTE FTX-1 en un dossier « ftx1 » avec ftx1.exe (Windows) ou ftx1 (Linux).
#   pip install -r ftx1/requirements.txt pyinstaller
#   pyinstaller ftx1.spec
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = [("ftx1/index.html", "."), ("ftx1/traductions.tsv", ".")]
binaries = []
hiddenimports = (collect_submodules("uvicorn") + collect_submodules("websockets")
                 + ["ft8_engine", "ft8_qso", "ft8_tx", "audio_hub", "platform_util"])
for pkg in ("aiortc", "av", "ft8lib", "aioice", "pylibsrtp", "sounddevice"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

a = Analysis(["ftx1/server.py"], pathex=["ftx1"], binaries=binaries, datas=datas,
             hiddenimports=hiddenimports, excludes=["tkinter", "matplotlib", "PyQt5", "PySide6"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ftx1", console=True,
          icon="ftx1/ftx1.ico", upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="ftx1", upx=False)
