#!/usr/bin/env python3
"""Build distributable packages for CZUR Scan Helper.

PyInstaller cannot cross-compile, so this script builds what its host OS
supports:

    Windows       -> dist/CZURScanHelper.exe               (one-file, GUI)
                     dist/CZURScanHelper-<ver>-windows.zip (released)
    macOS         -> dist/CZURScanHelper-<ver>-macos.dmg   (.app bundle, hdiutil)
    Linux (deb)   -> dist/czur-scan-helper_<ver>_amd64.deb    (needs fpm)
    Linux (zst)   -> dist/czur-scan-helper-<ver>-x86_64.pkg.tar.zst (needs fpm)

Usage:
    python build.py            # build all artifacts available on this host
    python build.py --only exe|dmg|deb|zst   # build one artifact

The version is read from ``czur/__init__.py``; it has to match pyproject.toml,
which is checked rather than trusted, because every artifact name, the exe's
version resource and the installer are built from it.

The Windows and macOS artifacts are self-contained: PyInstaller bundles Python,
Qt and the image libraries, because a person double-clicking them has none of
that. The Linux packages are the opposite: they ship the pure-Python app only
and depend on the distro's own python3-pyqt6 / python3-opencv / ... , which
keeps them a few hundred kilobytes and lets the distro patch Qt.
"""

from __future__ import annotations

import argparse
import datetime
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
APP_NAME = "CZURScanHelper"
#: the name a person reads: the product name and description stamped into the
#: exe, the name the Linux menu entry shows and the Start Menu shortcut is
#: called.  APP_NAME is the same name for typing: the exe, the folders, the
#: registry keys and the MSI file are all spelled without a space, and
#: installer/Product.wxs repeats the pair.  (The settings folder has always been
#: the third spelling, "czur-scan-helper", and stays that way - renaming it
#: would orphan everyone's saved settings.)
DISPLAY_NAME = "CZUR Scan Helper"
PACKAGE = "czur-scan-helper"
AUTHOR = "SilverGreen93"
MAINTAINER = "SilverGreen93 <noreply@github.com>"
URL = "https://github.com/SilverGreen93/czur-scan-helper"
SUMMARY = "CZUR Aura Pro book scanner (GUI)"
ICON_DIR = ROOT / "assets"
ICON_ICO = ICON_DIR / "app_icon.ico"
ICON_PNG = ICON_DIR / "app_icon.png"       # for the .desktop entry / dmg (optional)
ICON_SET = ICON_DIR / "icons"              # appicon-<px>.png, see tools/make_app_icon.py
GUI_ENTRY = ROOT / "main.py"
DIST = ROOT / "dist"


def read_version() -> str:
    """The version, taken from the package rather than repeated here.

    Read as text rather than by importing: czur/__init__.py pulls in the USB
    layer, which a machine that only packages a release does not have.
    """
    text = (ROOT / "czur" / "__init__.py").read_text(encoding="utf-8")
    found = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not found:
        raise SystemExit(f"__version__ is nowhere in czur/__init__.py: {found}")
    return found.group(1)


def check_version(version: str) -> None:
    """Stop a release whose two version numbers have drifted apart.

    ``pyproject.toml`` decides what ``pip`` installs and what the Linux package
    is called; the value here decides the artifact names, the exe's version
    resource and the installer.  When the two disagree the release is a
    half-built thing, so it is better to say so before an hour of PyInstaller.
    """
    kept = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    found = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', kept, re.MULTILINE)
    if not found:
        raise SystemExit("pyproject.toml declares no version")
    if found.group(1) != version:
        raise SystemExit(
            f"czur/__init__.py says {version}, pyproject.toml says {found.group(1)}"
        )


VERSION = read_version()


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("+", " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def have(prog: str) -> bool:
    return shutil.which(prog) is not None


def _pyinstaller(name: str, entry: Path, extra: list[str]) -> None:
    icon = ["--icon", str(ICON_ICO)] if ICON_ICO.is_file() else []
    hooks_dir = ["--additional-hooks-dir", str(ROOT / "hooks")] if (ROOT / "hooks").is_dir() else []
    # make the two packages importable even when they are not installed here
    pypath = [str(ROOT)]
    if env_pp := os.environ.get("PYTHONPATH"):
        pypath.append(env_pp)
    run([
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", name,
        "--distpath", str(DIST),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
        *icon,
        *hooks_dir,
        *extra,
        str(entry),
    ], env={**os.environ, "PYTHONPATH": os.pathsep.join(pypath)})


def bundled_assets() -> list[str]:
    """Ship assets/ inside the bundle, under the same relative path.

    --icon only stamps the exe file itself; the running window (titlebar and
    taskbar) loads the icon through gui.main_window.app_icon(), which looks for
    assets/icons/appicon-<px>.png next to the sources - or inside sys._MEIPASS
    when frozen, which is what this puts them in.
    """
    flags: list[str] = []
    if ICON_DIR.is_dir():
        flags += ["--add-data", f"{ICON_DIR}{os.pathsep}assets"]
    return flags


def _version_parts(count: int = 4) -> tuple[int, ...]:
    """VERSION as a zero padded tuple of ints: the PE version resource wants
    four numbers, so "1.0" becomes (1, 0, 0, 0)."""
    numbers = [int(part) for part in VERSION.split(".") if part.isdigit()]
    return tuple((numbers + [0] * count)[:count])


def version_file(name: str, description: str) -> list[str]:
    """--version-file flags, so the exe carries file/product version and name.

    Windows shows these in the file's Properties dialog and in the taskbar
    group name; without a version resource the exe reports nothing at all.
    """
    from PyInstaller.utils.win32 import versioninfo as vi

    path = ROOT / "build" / f"{name}.version.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    info = vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(
            filevers=_version_parts(),
            prodvers=_version_parts(),
            mask=0x3F,
            flags=0x0,
            OS=0x40004,  # VOS_NT_WINDOWS32
            fileType=0x1,  # VFT_APP
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            vi.StringFileInfo([
                vi.StringTable("040904B0", [
                    vi.StringStruct("FileDescription", description),
                    vi.StringStruct("FileVersion", VERSION),
                    vi.StringStruct("InternalName", name),
                    vi.StringStruct("OriginalFilename", f"{name}.exe"),
                    vi.StringStruct("ProductName", DISPLAY_NAME),
                    vi.StringStruct("ProductVersion", VERSION),
                    vi.StringStruct("CompanyName", AUTHOR),
                    vi.StringStruct("LegalCopyright",
                                    f"© {datetime.date.today().year} {AUTHOR}"),
                ]),
            ]),
            vi.VarFileInfo([vi.VarStruct("Translation", [0x409, 1200])]),
        ],
    )
    # str(info) is the format PyInstaller reads back with eval() in
    # load_version_info_from_text_file (repr() qualifies the names and fails).
    path.write_text(str(info), encoding="utf-8")
    return ["--version-file", str(path)]


# Qt modules we don't use (widgets-only app: QtCore/QtGui/QtWidgets). Excluding
# them prevents PyInstaller from bundling Qt6Qml, Qt6Quick, Qt6QuickControls2*,
# Qt6Designer, Qt6Network + OpenSSL, etc. (~30 MB on Windows).
_EXCLUDED_QT = [
    "PyQt6.QtQml",
    "PyQt6.QtQuick",
    "PyQt6.QtQuickControls2",
    "PyQt6.QtQuickWidgets",
    "PyQt6.QtDesigner",
    "PyQt6.QtTest",
    "PyQt6.QtNetwork",
]


def _excludes() -> list[str]:
    flags: list[str] = []
    for mod in _EXCLUDED_QT:
        flags += ["--exclude-module", mod]
    return flags


# --------------------------------------------------------------------------
# Windows: one one-file exe - CZURScanHelper.exe
# --------------------------------------------------------------------------

def build_exe() -> list[Path]:
    # --windowed: double-clicking opens the scanner window with no terminal
    # flash. There is no command-line counterpart to build, unlike the sibling
    # projects: this app is only ever the window.
    _pyinstaller(APP_NAME, GUI_ENTRY,
                 ["--onefile", "--windowed", *bundled_assets(),
                  *version_file(APP_NAME, f"{DISPLAY_NAME} - {SUMMARY}"),
                  *_excludes()])
    exe = DIST / f"{APP_NAME}.exe"
    if not exe.is_file():
        raise SystemExit(f"PyInstaller did not produce {exe}")
    # release ships one zip (like dmg/deb/zst do); the loose exe stays in
    # dist for local testing, the workflow uploads only the zip for Windows
    zip_path = DIST / f"{APP_NAME}-{VERSION}-windows.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(exe, exe.name)
    return [exe, zip_path]


# --------------------------------------------------------------------------
# macOS: .app bundle -> .dmg
# --------------------------------------------------------------------------

def build_dmg() -> Path:
    # No --onefile here: macOS wants a real .app bundle, which PyInstaller
    # builds by default, and Gatekeeper/`open` only work on the directory form.
    _pyinstaller(APP_NAME, GUI_ENTRY, ["--windowed", *bundled_assets()])
    app = DIST / f"{APP_NAME}.app"
    if not app.is_dir():
        raise SystemExit(f"PyInstaller did not produce {app}")

    dmg = DIST / f"{APP_NAME}-{VERSION}-macos.dmg"
    staging = Path(tempfile.mkdtemp())
    try:
        shutil.copytree(app, staging / (APP_NAME + ".app"))
        if ICON_PNG.is_file():
            # a simple background image for the dmg window
            shutil.copy(ICON_PNG, staging / "background.png")
        hdiutil = ["hdiutil", "create", "-volname", APP_NAME,
                   "-srcfolder", str(staging), "-ov", "-format", "UDZO", str(dmg)]
        run(hdiutil)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if not dmg.is_file():
        raise SystemExit("hdiutil did not produce the dmg")
    return dmg


# --------------------------------------------------------------------------
# Linux: .deb and .pkg.tar.zst via fpm
# --------------------------------------------------------------------------

# Distro- and Python-version-neutral home for the pure-Python app inside the
# Linux packages. Distro site dirs are all different (Debian/Ubuntu:
# /usr/lib/python3/dist-packages, Arch & co: /usr/lib/python3.X/site-packages,
# and X changes every Python release), so we install here and put the dir on
# sys.path via PYTHONPATH from the launcher script instead.
APP_PYDIR = "share/czur-scan-helper/python"

# The runtime dependencies, spelled the way each distro spells them. The app
# itself is pure Python (see _stage_unix_root), so these are the packages it
# imports: libusb1 for the scanner, numpy + opencv + Pillow for the image
# pipeline, PyQt6 for the window.
#
# Ubuntu's python3-libusb1 trails pyproject's "libusb1>=3.3" (2.0.1 on 24.04)
# and still runs this code: the only name the app uses that 2.x lacks,
# usb1.DeviceHandle, appears in a `from __future__ import annotations` annotation,
# which is never evaluated. Arch's python-libusb1 is current.
# The udev rule that lets a normal user open the scanner, and the script that makes
# udev notice it on install. Both live in udev/ as plain files so that the package,
# the README, the first-connection dialog (czur.access) and PROTOCOL.md can be
# checked against one another (tests/test_access.py).
UDEV_DIR = ROOT / "udev"
UDEV_RULE = UDEV_DIR / "70-czur.rules"
UDEV_AFTER_INSTALL = UDEV_DIR / "after-install.sh"

DEB_DEPENDS = ["python3", "python3-libusb1", "python3-numpy", "python3-opencv",
               "python3-pil", "python3-pyqt6"]
ZST_DEPENDS = ["python", "python-libusb1", "python-numpy", "python-opencv",
               "python-pillow", "python-pyqt6"]


def _install_tree(prefix: Path) -> None:
    """Install the app into a prefix for packaging.

    Builds a wheel with pip, then extracts the package files into
    /usr/share/<app>/python under the prefix (see APP_PYDIR).
    """
    tmp = Path(tempfile.mkdtemp())
    try:
        run([sys.executable, "-m", "pip", "wheel", "--no-deps",
             "--wheel-dir", str(tmp), str(ROOT)])
        wheels = list(tmp.glob("*.whl"))
        if not wheels:
            raise RuntimeError("pip wheel produced no wheel file")

        # prefix already ends with /usr
        target = prefix / APP_PYDIR
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheels[0]) as zf:
            for name in zf.namelist():
                parts = PurePosixPath(name).parts
                # no path traversal; skip directories and root-level files
                if not parts or ".." in parts or len(parts) < 2 or name.endswith("/"):
                    continue
                # skip dist-info / data metadata, keep only the package itself
                if parts[0].endswith((".dist-info", ".data")):
                    continue
                dest = target.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _fpm_common(target: str, arch: str, out: Path) -> list[str]:
    """The fpm arguments shared by the deb and pacman backends.

    The full output path goes through -p: without it fpm drops the package in
    the current directory (the source tree) and the caller's check for it at
    *out* is simply false.
    """
    args = ["fpm", "-s", "dir", "-t", target,
            "-n", PACKAGE, "--version", VERSION,
            "--architecture", arch,
            "--description", SUMMARY,
            "--maintainer", MAINTAINER,
            "--url", URL,
            "-p", str(out),
            # Make udev pick up the shipped rule for a scanner that is already
            # plugged in (see _install_udev_rule).
            "--after-install", str(UDEV_AFTER_INSTALL),
            # No --license on purpose: this repository has no LICENSE file yet,
            # so there is nothing true to put in the package metadata.
            ]
    for dep in (DEB_DEPENDS if target == "deb" else ZST_DEPENDS):
        args += ["--depends", dep]
    return args


def build_deb() -> Path:
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), "amd64")
    pkg_dir = DIST / f"{APP_NAME}-{VERSION}-linux-{arch}"

    if not have("fpm"):
        raise RuntimeError(
            "fpm not found - install it (gem install fpm or apt install fpm) "
            "to build the .deb"
        )

    _stage_unix_root(pkg_dir)
    # fpm refuses to overwrite an existing package file, so remove any stale
    # artifact first; give it the full output path via -p so nothing lands in
    # the source tree.
    deb = DIST / f"{PACKAGE}_{VERSION}_{arch}.deb"
    deb.unlink(missing_ok=True)
    run([*_fpm_common("deb", arch, deb),
         # remap the staging root's ./usr to /usr inside the package; fpm is
         # finicky about "./usr" with a leading dot, plain "usr" works
         "-C", str(pkg_dir),
         "usr=/"])

    if not deb.is_file():
        raise RuntimeError("fpm did not produce a .deb file")
    return deb


def build_zst() -> Path:
    arch = platform.machine()  # x86_64 / aarch64
    pkg_dir = DIST / f"{APP_NAME}-{VERSION}-linux-{arch}"

    if not have("fpm"):
        raise RuntimeError(
            "fpm not found - install it (gem install fpm) to build the "
            ".pkg.tar.zst"
        )
    if not have("bsdtar"):
        # fpm's pacman backend shells out to bsdtar for both the mtree and the
        # archive itself; zstd support is compiled into its libarchive, so the
        # zstd command line tool is not needed.
        raise RuntimeError(
            "bsdtar not found - fpm's pacman backend needs it "
            "(apt install libarchive-tools / pacman -S libarchive)"
        )

    _stage_unix_root(pkg_dir)
    # full output path via -p, see build_deb
    out = DIST / f"{PACKAGE}-{VERSION}-{arch}.pkg.tar.zst"
    out.unlink(missing_ok=True)
    run([*_fpm_common("pacman", arch, out),
         # zstd is fpm's default for this backend, but pinning it keeps the
         # archive's real compression tied to the .pkg.tar.zst name above even
         # if a future fpm changes the default (its extension follows this).
         "--pacman-compression", "zstd",
         # remap the staging root's ./usr to /usr inside the package; fpm is
         # finicky about "./usr" with a leading dot, plain "usr" works
         "-C", str(pkg_dir),
         "usr=/"])

    if not out.is_file():
        raise RuntimeError("fpm did not produce a .pkg.tar.zst file")
    return out


def _stage_unix_root(pkg_dir: Path) -> None:
    """Build a ./usr prefix tree with the app installed under it.

    The app itself is pure Python; PyQt6, OpenCV and the rest are expected from
    the system python (dependencies of the package), which keeps the packages
    small and avoids bundling Qt twice.
    """
    if pkg_dir.exists():
        shutil.rmtree(pkg_dir)
    prefix = pkg_dir

    _install_tree(prefix / "usr")

    # pip --prefix also drops bin/Scripts script stubs; remove them (they are
    # tied to the build interpreter), we ship our own wrapper below
    for junk in ("bin", "Scripts"):
        shutil.rmtree(prefix / "usr" / junk, ignore_errors=True)
        shutil.rmtree(prefix / junk, ignore_errors=True)

    # One command, `czur-scan-helper`, for one program: the window. The
    # PYTHONPATH line is what makes the app importable on every distro (it is
    # installed under /usr/share, not a distro site dir); `python3 -m gui` is
    # the package's own entry point - see gui/__main__.py.
    bindir = prefix / "usr" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    app_py = "/usr/" + APP_PYDIR
    wrapper = bindir / PACKAGE
    wrapper.write_text(
        "#!/bin/sh\n"
        f'PYTHONPATH="{app_py}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
        "export PYTHONPATH\n"
        "exec python3 -m gui \"$@\"\n",
        newline="\n",
    )
    wrapper.chmod(0o755)

    # desktop entry for the GUI
    share = prefix / "usr" / "share"
    apps = share / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    (apps / f"{PACKAGE}.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={DISPLAY_NAME}\n"
        f"Comment={SUMMARY}\n"
        f"Exec={PACKAGE}\n"
        f"Icon={PACKAGE}\n"
        "Categories=Graphics;Utility;\n",
        newline="\n",
    )
    _install_icons(share)
    _install_udev_rule(prefix / "usr")


def _install_udev_rule(usr: Path) -> None:
    """Ship the udev rule, so a fresh install can open the scanner at once.

    Without it the first connection fails with "access denied" until the user
    creates the rule by hand (the app explains how, see czur.access). It goes to
    /usr/lib/udev/rules.d, where packages put theirs: /etc/udev/rules.d stays the
    administrator's, and a rule of the same name there overrides this one.
    """
    if not UDEV_RULE.is_file():
        raise RuntimeError("%s is missing - the Linux packages need it" % UDEV_RULE)
    dest = usr / "lib" / "udev" / "rules.d"
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(UDEV_RULE, dest / UDEV_RULE.name)
    (dest / UDEV_RULE.name).chmod(0o644)


def _install_icons(share: Path) -> None:
    """Copy the generated icon into the hicolor theme, one dir per size.

    tools/make_app_icon.py renders 16..512 px into assets/icons, and hicolor
    wants exactly that - a <N>x<N>/apps/<name>.png per size - so the panel, the
    alt-tab switcher and the 16 px menu icons each get a bitmap made for them
    instead of one scaled by hand.
    """
    sizes = {}
    for path in ICON_SET.glob("appicon-*.png"):
        stem = path.stem                      # appicon-256
        digits = stem.rsplit("-", 1)[-1]
        if digits.isdigit():
            sizes[int(digits)] = path
    if not sizes:
        if not ICON_PNG.is_file():
            return
        sizes = {256: ICON_PNG}               # only the master is checked in
    for size, path in sizes.items():
        dest = share / "icons" / "hicolor" / f"{size}x{size}" / "apps"
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, dest / f"{PACKAGE}.png")


# --------------------------------------------------------------------------

BUILDERS = {
    "exe": ("Windows one-file exe", lambda: sys.platform == "win32"),
    "dmg": ("macOS dmg", lambda: sys.platform == "darwin"),
    "deb": ("Linux .deb (needs fpm)", lambda: sys.platform.startswith("linux")),
    "zst": ("Linux .pkg.tar.zst (needs fpm)", lambda: sys.platform.startswith("linux")),
}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", choices=sorted(BUILDERS), help="build a single artifact")
    args = parser.parse_args(argv)

    check_version(VERSION)
    DIST.mkdir(exist_ok=True)
    targets = [args.only] if args.only else list(BUILDERS)
    built: list[Path] = []

    for target in targets:
        desc, supported = BUILDERS[target]
        if not supported():
            print(f"[skip] {desc}: not supported on this host ({platform.system()})")
            continue
        print(f"[build] {desc}")
        builder = {"exe": build_exe, "dmg": build_dmg,
                   "deb": build_deb, "zst": build_zst}[target]
        try:
            result = builder()
            built.extend(result if isinstance(result, list) else [result])
        except Exception as exc:  # noqa: BLE001
            print(f"[error] {desc}: {exc}", file=sys.stderr)

    if not built:
        return 1

    print("\nArtifacts:")
    for artifact in built:
        print(" ", artifact)
    return 0


if __name__ == "__main__":
    sys.exit(main())
