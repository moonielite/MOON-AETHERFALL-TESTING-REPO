#!/usr/bin/env python3
"""Makes the version that needs no Python, on Windows: build_exe.py AION_WINDOWS_PY FOLDER

Needs PyInstaller and PyQt6. FOLDER gets aion-py.exe (the commands), Aion Control.exe (the window, without a console)
and the files both use. The names avoid aion.exe, which the repack's updater takes for the game."""
import os
import shutil
import sys
import tempfile

import PyInstaller.__main__

SPEC = """
a = Analysis([{source!r}], hiddenimports=["PyQt6.QtCore", "PyQt6.QtGui", "PyQt6.QtWidgets"],
             excludes=["tkinter", "PySide6", "unittest", "pydoc", "PyQt6.QtNetwork", "PyQt6.QtPdf", "PyQt6.QtSvg"])
skip = ("opengl32sw.dll", "qt6pdf.dll", "qt6network.dll", "qt6svg.dll")
a.binaries = [b for b in a.binaries if os.path.basename(b[0]).lower() not in skip]
a.datas = [d for d in a.datas if "translations" not in d[0].lower()]
pyz = PYZ(a.pure)
make = lambda name, console: EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, console=console, upx=False)
COLLECT(make("aion-py", True), make("Aion Control", False), a.binaries, a.datas, name={name!r}, upx=False)
"""


def main(source, target):
    target = os.path.abspath(target)
    with tempfile.TemporaryDirectory() as work:
        spec = os.path.join(work, "aion.spec")
        with open(spec, "w", encoding="utf-8") as f:
            f.write("import os\n" + SPEC.format(source=os.path.abspath(source), name=os.path.basename(target)))
        PyInstaller.__main__.run([spec, "--noconfirm", "--log-level", "WARN", "--distpath", os.path.join(work, "dist"),
                                  "--workpath", os.path.join(work, "build")])
        shutil.copytree(os.path.join(work, "dist", os.path.basename(target)), target, dirs_exist_ok=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
