# Quest APK Renamer
[![Latest release](https://img.shields.io/github/v/release/NotYetFound/Quest-APK-Renamer?display_name=tag&sort=semver)](https://github.com/NotYetFound/Quest-APK-Renamer/releases/latest)
[![Tests](https://github.com/NotYetFound/Quest-APK-Renamer/actions/workflows/test.yml/badge.svg)](https://github.com/NotYetFound/Quest-APK-Renamer/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Quest APK Renamer creates a second copy of a Meta Quest APK with a different Android package ID, allowing it to be installed beside the original game.
It can rename, rebuild, sign, verify, and install APKs and their OBB files directly to your Quest.

Available for Windows, Linux, and macOS. Release packages include the required Android tools, so no Android SDK setup is needed.
> This project was made with AI assistance. Expect bugs.

![Quest APK Renamer dashboard](docs/screenshots/dashboard.png)
## Download
Download the latest version from the [GitHub Releases page](https://github.com/NotYetFound/Quest-APK-Renamer/releases/latest).
| Platform | Download |
| --- | --- |
| Windows 10/11 x64 | Installer or portable ZIP |
| Linux x86_64 | AppImage or portable tarball |
| Apple Silicon macOS | ARM64 DMG |
| Intel macOS | x86_64 DMG |
> Windows builds are currently unsigned and macOS builds are not notarized, so your operating system may show an unknown developer warning.
## Quick Start
For updates, connect the Quest **before building** and select the installed app in
**Library** so QAPKR can reuse its signing key. For a new copy:

1. Click **Browse…** to select a game folder, or drag an APK onto the source field.
2. Choose the new package ID. A safe suggestion is created automatically.
3. Click **Build renamed copy**.
4. Connect your Quest and approve USB debugging.
5. Click **Install to Quest** at the top of the Dashboard. Connecting the headset never starts an installation automatically.

The renamed APK and OBB files are saved in a separate ` - Renamed` folder. Your original files are not modified unless **Rename in place** is enabled. That option turns your original folder into the renamed copy: OBBs and other game files are moved instead of copied, and only the original APK and leftover files go to Trash. It is faster and needs less space, but you won't have a complete copy of the original game.

You can also select or drop a ZIP containing one APK and its game files. QAPKR extracts it into its cache and saves the renamed folder beside the ZIP. Turn off **Rename in place** for ZIPs. The original archive stays untouched.

OBBs can sit beside the APK or in `<package>/`, `obb/<package>/`, or `Android/obb/<package>/` inside the game folder. Use the original app ID for `<package>`. Keep nested files in their original subfolders. Linked OBB files and linked package folders are supported. Only direct OBBs are read through linked folders. QAPKR warns you about any other linked files it leaves out. Leave **Rename in place** off when using links.

Keep separate app data in `data/<package>/` or `Android/data/<package>/`. Include only one copy of each type of folder. QAPKR installs app data under `Android/data/<new package>/` when the headset allows it. If a file there differs, the transfer stops to protect existing saves and settings. QAPKR does not run install scripts.
## Main Features
- Optional first-launch tutorial, replayable from Settings
- Rename Quest APK package IDs
- Install renamed copies beside the original game
- Automatic APK and OBB handling
- Preserve and install extra game data, with verification and selective retry
- After a verified full update, remove obsolete OBB-folder extras only when this computer previously uploaded them to the same Quest and their contents are unchanged. App data is never pruned.
- APK rebuilding, signing, and verification
- USB and wireless ADB support
- Automatic Quest detection
- APK Inspector
- Drop multiple games anywhere to open the Bulk queue. Use **More…** to override a game's app ID, or retry failed builds and installs from the queue summary.
- Optional desktop notifications and a storage check in Settings. Clearing old temporary files leaves signing keys, recovery data and current work alone.
- Live Library of apps installed on the connected Quest
- Per-app update identities stored on the connected Quest
- Per-app signing identity export, restore, replacement, and removal
- Automatic Android tool checks and repair
- Build and installation progress
- Detailed logs and support information
- And more...
## Wireless Quest Connection
You can connect using USB or wireless ADB.
Connect the Quest over USB first and use **Enable wireless ADB over USB** to switch it to Wi-Fi. Saved Quest addresses can then be reconnected from the app.
You can also manually add an `ip:port` address from the Quest's Wireless Debugging screen.
## Updating Renamed Games
The **Library** is a live view of apps installed on your connected Quest. Select an app, then choose an APK, ZIP or complete game folder. Publisher-signed apps update directly; renamed apps are rebuilt with the update identity stored for that installation on the same headset.

If you select an older version, back up your saves first. QAPKR asks before attempting a downgrade and never automatically uninstalls the existing app. Android may reject the downgrade.

After a renamed install is verified, its identity is stored automatically under `/sdcard/QAPKR/identities/<package-id>`. From the selected app, you can export a private `.qarlib` recovery archive, restore or replace its identity, or remove the saved identity without uninstalling the app. Losing that identity means Android will not allow a future build to update the existing renamed installation.
## Platform Notes
### Windows
The installer adds Quest APK Renamer to the Start Menu. SmartScreen may warn about an unknown publisher because the application is not currently code-signed.
### macOS
The DMGs are not currently notarized. You may need to Control-click the app, choose **Open**, and confirm the warning on first launch.
### Linux
Use the AppImage or portable tarball. Some Linux distributions may require an Android udev rule before ADB can access the Quest.
Developer Mode and USB debugging must be enabled on the headset.
## Safety
Only use Quest APK Renamer with applications you own or have permission to modify.
Quest APK Renamer does not bypass:
- Meta entitlements
- Game accounts
- Licensing
- DRM
- Platform security
Renamed APKs are re-signed with a different certificate, so they are treated by Android as separate builds.
Keep backups of important APKs, OBB files, and any exported QAPKR identity archives.
The headset stores each managed app's signing key and password together. Keep the
[identity folder](docs/LIBRARY_AND_UPDATES.md) and exported backups private.
## Problems or Bugs
If something goes wrong, use **Copy support info** from the Logs window and [open a GitHub issue](https://github.com/NotYetFound/Quest-APK-Renamer/issues/new/choose).
## Run From Source
Python 3.11 or newer is required.
~~~bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -e '.[dev]'
quest-renamer
~~~
Run the project checks with:
~~~bash
ruff check src tests scripts
mypy src
pytest -q
QT_QPA_PLATFORM=offscreen quest-renamer --smoke-test
~~~
Release builds bundle the required Java, ADB, Apktool, and signing tools. Source checkouts require compatible tools to be available on the system.
## Documentation
- [Architecture](docs/ARCHITECTURE.md)
- [Packaging](docs/PACKAGING.md)
- [Release checklist](docs/RELEASING.md)
- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Third-party notices](THIRD_PARTY_NOTICES.md)
Quest APK Renamer is released under the [MIT License](LICENSE).
