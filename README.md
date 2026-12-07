# CZUR Scan Helper

This is a Python application built using PyQt6 GUI to enable the CZUR Aura Pro scanner to be used on any operating system.

The original software only supports Windows and MacOS, with Linux support available only for the high-end scanner models. So I reversed engineer the scanner protocol and written this Python application that works on any OS without relying on proprietary software.

The protocol is described here: [PROTOCOL.md](PROTOCOL.md). The protocol might be extended to support the other CZUR scanner models as well. It was tested and confirmed working only wich CZUR Aura Pro.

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

## Settings

Settings are persisted in a plain JSON file (`settings.json`) created on first run:

| OS      | Location                                                          |
|---------|-------------------------------------------------------------------|
| Windows | `%APPDATA%\czur-scan-helper\settings.json`                        |
| macOS   | `~/Library/Application Support/czur-scan-helper/settings.json`    |
| Linux   | `~/.config/czur-scan-helper/settings.json` (or `$XDG_CONFIG_HOME/czur-scan-helper/settings.json`) |

Delete the file to reset the application to its default settings.
