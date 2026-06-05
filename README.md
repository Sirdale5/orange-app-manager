# App Manager

App Manager is an installer/remover for Kubuntu and other Ubuntu-based distros.
It includes a beginner-friendly desktop GUI and a terminal command. It uses the
native system tools for system package formats, stores portable apps in one
managed folder, scans apps that are already installed, and creates one unified
`~/Applications/AppManager` launcher folder.

## What It Handles

- `.deb` files with `apt install ./file.deb`
- `.snap` files with `snap install --dangerous ./file.snap`
- Flatpak `.flatpak`, `.flatpakref`, and `.flatpakrepo` files
- AppImage files
- `.x86_64`, `.run`, `.bin`, and `.sh` executables
- `.tar.gz`, `.tgz`, `.tar.xz`, `.tar.zst`, `.tar.bz2`, `.tar`, and `.zip` archives
- Existing app directories with a launchable executable inside
- Package specs such as `apt:vlc`, `snap:spotify`, and `flatpak:org.videolan.VLC`
- Already-installed APT, Flatpak, and Snap apps in the Installed Apps tab
- Driver scanning and recommended driver installs through Ubuntu's driver tools

## Folder Layout

By default it creates:

```text
~/Applications/AppManager/
  AppName-abc123/             portable apps and extracted archives
  app-manager-appname.desktop unified launcher files
  .app-manager/               hidden receipts and bookkeeping
```

It also writes menu launchers to:

```text
~/.local/share/applications/
```

That means portable apps and launcher files appear in one predictable folder,
while APT, Snap, and Flatpak apps can remain in their normal system locations.
When upgrading from an older App Manager build, the old visible `apps`,
`All Apps`, `receipts`, and `sources` folders are migrated into the flatter
layout the next time App Manager opens or installs an app.

## Install The Tool Locally

From this folder:

```bash
chmod +x install-local.sh universal_ubuntu_installer.py
./install-local.sh
```

Then check your system:

```bash
app-manager --version
app-manager doctor
```

## Build A Debian Package

From this folder:

```bash
./build-deb.sh
```

The package will be written to:

```bash
echo "dist/app-manager_$(cat VERSION)_all.deb"
```

Install it with:

```bash
sudo apt install "./dist/app-manager_$(cat VERSION)_all.deb"
```

Installing a newer `app-manager` package upgrades the previous installed version
automatically. It also replaces the older `universal-ubuntu-installer` package
name and cleans up old system launchers from that name.

To remove both package names and old duplicated native-app menu mirrors:

```bash
sudo apt remove --purge app-manager universal-ubuntu-installer
rm -f ~/.local/bin/app-manager ~/.local/bin/uui ~/.local/bin/universal-ubuntu-installer ~/.local/share/applications/app-manager.desktop ~/.local/share/applications/universal-ubuntu-installer.desktop ~/.local/share/applications/app-manager-existing-*.desktop ~/.local/share/applications/app-manager-mirrored-*.desktop ~/.local/share/applications/app-manager-deb-*.desktop ~/.local/share/applications/app-manager-snap-*.desktop ~/.local/share/applications/universal-ubuntu-installer*.desktop
kbuildsycoca6 2>/dev/null || kbuildsycoca5 2>/dev/null || true
```

## Usage

Dry-run first if you want to see exactly what it would do:

```bash
app-manager --dry-run install ~/Downloads/MyApp.AppImage
```

Install or register local application files:

```bash
app-manager install ~/Downloads/app.deb
app-manager install ~/Downloads/App.AppImage
app-manager install ~/Downloads/game.x86_64
app-manager install ~/Downloads/tool.tar.gz
```

Install app names through native managers:

```bash
app-manager install apt:vlc
app-manager install snap:spotify
app-manager install flatpak:org.videolan.VLC
```

Open the GUI:

```bash
app-manager gui
```

The older `uui` command is kept as a compatibility alias.

The Debian package requires Python 3.10 or newer and depends on `python3-pyqt6`
for the modern desktop GUI. It also keeps `python3-tk` installed as a fallback
interface available with `app-manager gui --tk`. When launched from the app
menu, admin installs use the desktop authorization prompt.

You can also right-click a supported app file in your file manager and choose
**Open With App Manager**. App Manager opens with that file already listed.

The default GUI has four main sections:

- **Store** for popular apps plus searching APT, Snap, and Flatpak app sources
  from one place. It opens with common desktop apps ready to install, searches
  sources in parallel, caches recent searches, and gives each result its own
  Install button and preview icon through App Manager's normal verified flow.
  Exact name matches are sorted as APT/.deb first, then Flatpak, then Snap,
  followed by other related options. Store search has a visible **Apps only**
  filter that hides dependency pieces such as libraries, language bindings,
  plugins, runtimes, and dev/doc packages by default, so the visible choices
  stay focused on apps users should install; APT, Snap, and Flatpak still
  install needed dependencies automatically. Turning the filter off shows raw
  package parts when needed. Store results that are already installed are
  grayed out and marked as Installed.
- **Installed Apps** for normal apps a user can usually remove, including apps installed
  by App Manager and already-installed APT, Flatpak, and Snap apps it can
  detect. This includes user-facing apps such as Chrome, other browsers, games,
  chat apps, media apps, and office apps. Related helpers and sublaunchers are
  bundled under the main app with a related-item count. Protected system tools,
  drivers, dependencies, XDG utilities, portals, MIME support, and other support
  packages are shown in this same list with a clear **Protected** status and a
  stronger remove confirmation. Installed Apps does not use category filters or
  sort controls; it keeps the scanner's discovered app order, and only the
  search field narrows the visible rows.
- **Install App** for files opened from your file manager and app names. App
  Manager auto-detects the type instead of asking you to choose it.
- **Drivers** for scanning optional/proprietary drivers, installing recommended
  drivers, or opening the native Kubuntu/Ubuntu driver tool. This tab includes
  search.

Logs and advanced options are hidden behind the **Advanced** toggle.
The Qt Advanced drawer uses a bounded scrollable panel so controls and logs
stay reachable on smaller windows.
If the advanced trusted-installer option is enabled, the GUI asks for a clear
confirmation before running local `.run`, `.bin`, or `.sh` installer scripts.

During app installs, removals, and updates, the top progress bar moves while
work is active and sits inside the header status strip with a percentage or
working state.
The default GUI is a Qt interface that follows the current OS light/dark theme
at startup, opens to the Store page, and uses a KDE Discover-style toolbar,
richer page headers, count badges, cleaner search rows, and a wider balanced
navigation rail with a custom content surface. Major actions use native Qt
rounded buttons with readable hover and pressed states. App rows show their own
Update button only when App Manager has found an update that can actually be
installed. Installed-app removal and selected-app updates live in the selected
actions row so the large installed list stays light and scrolls smoothly.
Vertical scrollbars are styled as slim Qt controls that blend into list
surfaces instead of using dated stock arrow buttons.
The Installed Apps list uses larger KDE-launcher-style rows, bigger icons, clearer Type
and Status columns, padded search fields, alternating row backgrounds, and
update highlighting to make installed apps easier to scan. The list preserves
the scanner's discovered app order while keeping all detected installed apps
visible.
Installed Apps and Drivers search fields wait briefly after typing before rebuilding
large result lists, so typing stays responsive even on systems with many apps.
Qt result lists use uniform row heights, per-pixel scrolling, cached icon
lookups, repaint-free rebuilds, lightweight installed-app rows, smaller batched
large-list drawing, and hidden-list redraw skipping to keep the interface
responsive while scanning apps.
Store results and app rows use theme icons, app-provided icon paths, or the App
Manager fallback icon so result lists do not look empty.
Selecting an app shows a compact detail strip with its source, status, related
entries, and uninstall target before you act on it.
The installed launcher, in-app header, taskbar/window icon, and notifications
use the same orange app-bag icon with a white OrangeOS-style ring-and-leaves
mark so the app is easy to recognize on light and dark panels. The standalone
OrangeOS logo source is included as `packaging/orangeos-logo.svg`.
The package installs SVG and PNG icon sizes under a fresh `app-manager-orange`
icon identity, refreshes KDE's app cache for each user when possible, and clears
stale KDE icon/menu cache files so the start menu does not keep using an older
cached icon.
APT update runs batch `apt update` and
`apt install --only-upgrade` with Snap refreshes under one admin authorization
prompt when possible. Update All includes marked updates from both Installed Apps and
protected system/support items. Portable app icons are copied or generated into the user's
icon theme so the start menu can show them. App lists search normal theme,
Flatpak, Snap, and XDG icon folders, prefer GUI-friendly bitmap icons, and
convert SVG/XPM icons for display when the converter tools are installed.

Flatpak scanning uses visible desktop launchers, both scoped and unscoped
`flatpak list` output, user/system Flatpak export folders, and per-app Flatpak
installation folders, so user-only and system-wide Flatpaks are picked up even
when one Flatpak command format is unavailable on a distro.
App scanning batches package-owner lookups, scans XDG app locations, keeps
hidden helper launchers bundled with their main app, and limits deep `/opt`
walking so refreshes finish faster.
The GUI shows the last scan immediately when a cache is available, then
refreshes the app list in the background. App list icons use fast lookup while
the list is being drawn so the window stays responsive. Normal user-facing apps
show as regular apps, while dependencies and support packages such as
`xdg-utils`, desktop portals, MIME helpers, and icon theme support are marked
Protected inside Installed Apps. APT packages that appear to be auto-installed
dependencies are also marked Protected, and APT removals run `apt autoremove -y`
after a successful remove so unused dependencies are cleaned up. App Manager
keeps user-facing virtualization frontends such as VirtualBox, GNOME Boxes,
Virtual Machine Manager, VMware tools, Quickemu, and QEMU GUI tools in Installed Apps,
while virtualization backend pieces such as DKMS modules, daemons, and support
packages stay out of the normal app bucket. App Manager also checks for
available APT, Snap, and Flatpak updates in the background,
marks rows that have updates, and uses Update All only on apps marked as needing
updates. It can show desktop notifications for app updates and recommended
driver updates when the Advanced notification option is enabled.

After an install command returns, App Manager verifies the app through the
native package manager or checks that the managed file and launcher were
actually created before it reports success. If a package installs but does not
provide a menu launcher, App Manager creates a fallback launcher when it can
find the installed executable.

If App Manager can tell that a target is already installed, it shows a separate
"already installed" message instead of a generic install error.

To refresh the unified app folder from the terminal:

```bash
app-manager sync
```

To update package-managed apps from the terminal:

```bash
app-manager update all
app-manager update apt:vlc snap:spotify flatpak:org.videolan.VLC
```

To check drivers from the terminal:

```bash
app-manager drivers scan
app-manager drivers install
```

## Safety Notes

`.deb`, Snap, and Flatpak installs use the distro tools because those formats are
supposed to be managed by the OS. AppImage files, `.x86_64` files, generic ELF
binaries, scripts, extracted archives, and similar portable formats are copied
under `~/Applications/AppManager`.

`.run`, `.bin`, and `.sh` files are registered as portable executables by default.
That is the safer beginner-friendly behavior because App Manager does not run
unknown installer scripts unless you explicitly ask it to. To execute one of
those files as an installer script from the terminal, pass:

```bash
app-manager --trust-installers install ~/Downloads/vendor-installer.run
```

Only use that option for files you trust. In the desktop app, trusted installer
mode shows a confirmation dialog with the file names and short SHA-256
fingerprints before anything is run. In the terminal, App Manager also asks you
to type `RUN` for each trusted installer. For automation, `--yes` skips that
extra prompt after you have already passed `--trust-installers`. Trusted
installer executions are recorded in a private per-user audit log under
`${XDG_STATE_HOME:-~/.local/state}/app-manager/trusted-installers.log`.
The log is owner-only and rotates at 1 MiB, keeping three backups.

Updates are handled through the native package manager for APT/deb-owned apps,
Snaps, and Flatpaks. Portable apps such as AppImages and extracted archives do
not have one universal update method, so App Manager does not auto-update them.
