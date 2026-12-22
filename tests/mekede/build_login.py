"""Build the separate Windows sign-in utility using a clean venv with PyInstaller."""

from __future__ import annotations

import hashlib
import importlib.metadata
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from build_plugin import PLUGIN, ROOT, SLUG

LOGIN = PLUGIN / "login"
SOURCE = LOGIN / "azom_chatgpt.py"
NAME = "AZOM ChatGPT"
OUTPUT = ROOT / "dist" / SLUG


def check(program: Path) -> None:
    subprocess.run(
        [str(program), "--self-check"],
        check=True,
        timeout=50,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def bundle(program: Path, destination: Path) -> None:
    """Only ship the single-file app, public source, instructions and third-party notices."""
    base = Path(sys.base_prefix)
    allowed = ("pyjwt", "pynacl", "cryptography", "cffi", "pycparser", "pyinstaller")
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(program, program.name)
        guide = (LOGIN / "START.txt").read_text(encoding="utf-8").replace("\n", "\r\n")
        archive.writestr("Läs först.txt", guide.encode("utf-8-sig"))
        for path in (SOURCE, LOGIN / "requirements.txt"):
            archive.write(path, "Kallkod/" + path.name)
        archive.write(base / "LICENSE.txt", "Licenser/Python.txt")
        for library in allowed:
            dist = importlib.metadata.distribution(library)
            for relative in dist.files or []:
                if relative.name.startswith(("LICENSE", "COPYING")) and ".dist-info" in str(
                    relative
                ):
                    archive.write(
                        dist.locate_file(relative),
                        f"Licenser/{dist.name}-{dist.version}/{relative.name}",
                    )
        for path in (base / "tcl").glob("tk*/demos/license.terms"):
            archive.write(path, "Licenser/Tk.txt")
        archive.writestr(
            "SHA256.txt",
            hashlib.sha256(program.read_bytes()).hexdigest() + "  " + program.name + "\r\n",
        )
    with zipfile.ZipFile(destination) as archive:
        if archive.testzip() is not None or archive.read(program.name) != program.read_bytes():
            raise ValueError("Invalid archive")
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    destination.with_suffix(".zip.sha256").write_text(
        f"{digest}  {destination.name}\n", encoding="ascii", newline="\n"
    )


def build() -> Path:
    if sys.platform != "win32" or sys.maxsize < 2**32:
        raise RuntimeError("Run on 64-bit Windows with Tk and PowerShell installed")
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        raise RuntimeError("PowerShell required to generate the application icon")
    version = re.search(
        r"^ \* Version: (\d+\.\d+\.\d+)$",
        (PLUGIN / "azom-mekede.php").read_text(encoding="utf-8"),
        re.MULTILINE,
    )[1]
    numeric = tuple(map(int, version.split("."))) + (0,)
    with tempfile.TemporaryDirectory(prefix="azmk-login-") as build_dir:
        work = Path(build_dir)
        icon = work / "studio.ico"
        script = Path(__file__).with_name("login_icon.ps1")
        subprocess.run([shell, "-NoProfile", "-File", str(script), str(icon)], check=True)
        metadata = work / "metadata.txt"
        metadata.write_text(
            f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={numeric},prodvers={numeric},mask=0x3f,flags=0,OS=0x40004,fileType=1,subtype=0,date=(0,0)),
  kids=[StringFileInfo([StringTable('041d04b0', [
    StringStruct('FileDescription','AZOM Produktstudio för azom.dk'),
    StringStruct('ProductName','AZOM Produktstudio'),
    StringStruct('OriginalFilename','{NAME}.exe'),
    StringStruct('FileVersion','{version}'),
    StringStruct('ProductVersion','{version}')
  ])]), VarFileInfo([VarStruct('Translation',[1053,1200])])])""",
            encoding="utf-8",
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--onefile",
                "--windowed",
                "--noupx",
                "--log-level",
                "WARN",
                "--name",
                NAME,
                "--icon",
                str(icon),
                "--version-file",
                str(metadata),
                str(SOURCE),
            ],
            cwd=work,
            check=True,
            timeout=300,
        )
        program = work / "dist" / (NAME + ".exe")
        check(program)
        OUTPUT.mkdir(parents=True, exist_ok=True)
        destination = OUTPUT / "AZOM-ChatGPT-Windows.zip"
        bundle(program, destination)
        return destination


if __name__ == "__main__":
    print(build())
