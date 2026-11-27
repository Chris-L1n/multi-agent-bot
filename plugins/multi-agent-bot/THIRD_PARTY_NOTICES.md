# Third-party notices

This plugin (its skills, manifests and the program's own code, whose source is in the Multi-Agent Bot repository)
is released under the MIT License in [LICENSE](LICENSE).

The prebuilt program `bin/multi-agent-bot.exe` is made with PyInstaller and also contains the following
third-party software, each under its own license:

| Component | Version | License | Full text |
|---|---|---|---|
| Python runtime and standard library (`python312.dll`, `*.pyd`, library modules) | 3.12.7 | Python Software Foundation License Version 2 | [third_party/Python-LICENSE.txt](third_party/Python-LICENSE.txt) |
| Libraries shipped with the Windows build of Python: OpenSSL 3 (`libssl-3.dll`, `libcrypto-3.dll`), libffi (`libffi-8.dll`), SQLite (`sqlite3.dll`), bzip2, xz/liblzma, expat, mpdecimal, zlib | as shipped with this Conda Python 3.12.7 environment | their own licenses (Apache-2.0, MIT, public domain, BSD-style and others) | [Conda runtime license inventory](third_party/Conda-runtime-notices.md) |
| PyInstaller bootloader and runtime hooks | 6.20.0 | GPL-2.0-or-later with the Bootloader Exception (permits distributing the bundled program under any license) | [third_party/PyInstaller-COPYING.txt](third_party/PyInstaller-COPYING.txt) |
| Microsoft Visual C++ runtime and Universal C runtime (`VCRUNTIME140*.dll`, `ucrtbase.dll`, `api-ms-win-*.dll`) | as shipped with this Conda Python 3.12.7 environment | Microsoft redistributable components | redistributed as part of the Python runtime |

Nothing else is bundled: the program uses only the Python standard library. Microsoft Edge or Google Chrome,
Claude Code and Codex are not included; the program starts the copies already installed on the user's
computer.
