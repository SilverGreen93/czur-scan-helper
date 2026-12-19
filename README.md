# CZUR Scan Helper

[![GitHub release (latest by date)](https://img.shields.io/github/v/release/SilverGreen93/czur-scan-helper)](https://github.com/SilverGreen93/czur-scan-helper/releases/latest) [![Downloads (Latest Release)](https://img.shields.io/github/downloads/SilverGreen93/czur-scan-helper/latest/total?label=latest%20release%20downloads)](https://github.com/SilverGreen93/czur-scan-helper/releases/latest) ![GitHub all releases](https://img.shields.io/github/downloads/SilverGreen93/czur-scan-helper/total?label=total%20downloads)

This is a Python application built using PyQt6 GUI to enable the CZUR Aura Pro scanner to be used on any operating system.

The original software only supports Windows and MacOS, with Linux support available only for the high-end scanner models. So I reversed engineer the scanner protocol and written this Python application that works on any OS without relying on proprietary software.

The protocol is described here: [PROTOCOL.md](PROTOCOL.md). The protocol might be extended to support the other CZUR scanner models as well. It was tested and confirmed working only wich CZUR Aura Pro.

Prebuilt Windows builds come as a portable zip and a per-user MSI; Linux gets `.deb` and `.pkg.tar.zst`, macOS a `.dmg`. See [Releases](https://github.com/SilverGreen93/czur-scan-helper/releases/latest).

## Key advantages

- Works natively on Linux (or any other OS: Windows, MacOS) without the need of any proprietary software or drivers.
- No microphone access. CZUR software can't listen to you. The Aura Pro scanner has a built-in microphone. This Python application ignores it completely.
- Does not require registration or entering of serial number.

## Features

### Currently implemented

- Live preview
- Saving stills to disk automatically
- Session stills list
- Laser
- Pedal trigger
- Auto-cropping of single page
- Auto-cropping of double page
- Auto-straightening with laser
- Auto-cropping with finger cots
- Packaging for release

## Running from source

The dependencies are declared in `pyproject.toml`, so an editable install of the
project brings them in:

```
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[gui,test]"
python main.py
```

`python main.py` is a shim over `gui/__main__.py`, which is what the packaged
app runs (`python3 -m gui`).

## Building

PyInstaller cannot cross-compile, so `build.py` builds what its host OS
supports:

| Host    | Artifact                                              | Needs                                     |
|---------|-------------------------------------------------------|-------------------------------------------|
| Windows | `dist/CZURScanHelper-<ver>-windows.zip`               | `pip install -e ".[gui,build]"`           |
| Windows | `dist\CZURScanHelper-<ver>.msi`                       | WiX v5, `installer\build.ps1` (below)     |
| macOS   | `dist/CZURScanHelper-<ver>-macos.dmg`                 | `pip install -e ".[gui,build]"`           |
| Linux   | `dist/czur-scan-helper_<ver>_amd64.deb`               | `pip install -e ".[build]"` and [fpm]     |
| Linux   | `dist/czur-scan-helper-<ver>-x86_64.pkg.tar.zst`      | fpm, plus `bsdtar` (see [Linux packages](#linux-packages)) |

```
python build.py                    # everything this host can do
python build.py --only exe         # or dmg, deb, zst
```

The Windows and macOS artifacts carry Python, Qt and the image libraries with
them. The Linux packages ship only this repository's Python code and depend on
the distribution's own `python3-pyqt6`, `python3-opencv`, `python3-numpy`,
`python3-pil` and `python3-libusb1`, which keeps them small and lets the distro
patch Qt.

The release number is written in exactly one place, `czur/__init__.py`
(`__version__`), and `pyproject.toml` repeats it for `pip`. `build.py` compares
the two before it starts, because the artifact names, the exe's version resource
and the installer are all built from it.

Cutting a release is `git tag v<ver> && git push --tags`: the tag runs
`.github/workflows/release.yml`, which builds all four artifacts and the MSI on
GitHub's runners and attaches them to the release. The tag is only a label - the
number inside the artifacts is `czur.__version__`, so bump it (and
`pyproject.toml`) in the commit before the tag.

### Linux packages

Both packages are built with [fpm], a Ruby gem. On **Arch / Manjaro** Ruby's
standard library is split into several packages, and fpm fails to start
(`cannot load such file -- erb`) until the missing one is installed:

```
sudo pacman -S ruby ruby-erb libarchive     # libarchive provides bsdtar, which the .pkg.tar.zst needs
gem install --user-install fpm              # a user gem: no sudo, nothing in /usr
```

`gem` puts the `fpm` command in `~/.local/share/gem/ruby/<version>/bin`, which is
not on the `PATH`. Add it to your shell's startup file (`~/.bashrc` or `~/.zshrc`)
and open a new terminal:

```
export PATH="$(ruby -e 'puts Gem.user_dir')/bin:$PATH"
```

Check it with `fpm --version`. If it complains about another
`cannot load such file -- <name>`, install `ruby-<name>` the same way. On
Debian / Ubuntu it is `sudo apt install ruby` and the same `gem install` line,
and for the `.pkg.tar.zst` there, `sudo apt install libarchive-tools`.

Then build with `python build.py --only deb` or `python build.py --only zst`. Both
packages install the udev rule (`udev/70-czur.rules`) that lets a normal user open
the scanner.

### Windows installer

`installer/build.ps1` wraps the exe in a per-user MSI (no administrator
password: the program goes to `%LOCALAPPDATA%\Programs\CZURScanHelper`, the
shortcut to the current user's Start Menu). It needs [WiX v5] and PowerShell 7:

```
dotnet tool install --global wix
wix extension add -g WixToolset.UI.wixext

python build.py --only exe
installer\build.ps1              # -> dist\CZURScanHelper-<ver>.msi
```

The script reads the version from `pyproject.toml`, trims it to the `Major.Minor`
an MSI can carry, and refuses to build if `dist\CZURScanHelper.exe` reports a
different one, so an installer can never claim to be a version its payload is
not.

[WiX v5]: https://wixtoolset.org/documentation/
[fpm]: https://fpm.readthedocs.io/en/latest/installing.html

## Troubleshooting

**"Scanner needs a different driver" on Windows.** Windows picks the driver the
moment a device is plugged in, and for the Aura Pro it picks the stock video
driver (or CZUR's own). libusb cannot talk to a device through either, so no
raw-USB application - this one included - can see the scanner until the driver is
replaced. Run [Zadig], pick the scanner, install **libusbK** (if the scanner is
not in the list, turn on *Options -> List All Devices*), then unplug the scanner
and plug it back in. The app looks for the scanner every few seconds and picks it
up by itself, so no restart is needed, and saved settings are untouched.

The app reports what it found - the scanner's device nodes and the driver each is
on - so `not plugged in` and `plugged in but unavailable` never look the same.

**"Scanner access denied" on Linux.** Nothing needs installing - the app takes the
scanner over from the kernel's `uvcvideo` driver by itself - but a normal user may
not open USB devices until a udev rule says so. The `.deb` and `.pkg.tar.zst`
packages install that rule themselves, so this only happens with a source or pip
install. The dialog has a *Copy commands* button for it. By hand:

```
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="04fc", ATTR{idProduct}=="1101", MODE="0666"' | sudo tee /etc/udev/rules.d/70-czur.rules
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Unplug and replug the scanner if it still does not work; the app picks it up
without a restart. While the app has the scanner it disappears from `/dev/video*`
and comes back when the app lets go, so **"Scanner is in use"** means another
program (a second copy of this app, a video call, OBS) has it. If neither dialog
appears, check that `lsusb` lists `04fc:1101`.

**On macOS, "CZURScanHelper is damaged and can't be opened".** Nothing about the
scanner is wrong: the `.dmg` is unsigned and un-notarised, so Gatekeeper blocks it
before the app starts. Right-click the app and choose *Open*. Otherwise macOS needs
no setup at all - no driver, no permissions - and `ioreg -p IOUSB` is the macOS
equivalent of the `lsusb` check above.

[Zadig]: https://zadig.akeo.ie

## Settings

Settings are persisted in a plain JSON file (`settings.json`) created on first run:

| OS      | Location                                                          |
|---------|-------------------------------------------------------------------|
| Windows | `%APPDATA%\czur-scan-helper\settings.json`                        |
| macOS   | `~/Library/Application Support/czur-scan-helper/settings.json`    |
| Linux   | `~/.config/czur-scan-helper/settings.json` (or `$XDG_CONFIG_HOME/czur-scan-helper/settings.json`) |

Delete the file to reset the application to its default settings.
