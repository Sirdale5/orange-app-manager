#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/Applications/AppManager"
MENU_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "${BIN_DIR}" "${APP_DIR}" "${MENU_DIR}" "${ICON_DIR}"
install -m 0755 "${SCRIPT_DIR}/universal_ubuntu_installer.py" "${BIN_DIR}/app-manager"
ln -sf app-manager "${BIN_DIR}/uui"
install -m 0644 "${SCRIPT_DIR}/packaging/universal-ubuntu-installer.svg" "${ICON_DIR}/app-manager.svg"
install -m 0644 "${SCRIPT_DIR}/packaging/universal-ubuntu-installer.svg" "${ICON_DIR}/app-manager-orange.svg"
if command -v rsvg-convert >/dev/null 2>&1; then
  for size in 16 22 24 32 48 64 128 256; do
    png_dir="${HOME}/.local/share/icons/hicolor/${size}x${size}/apps"
    mkdir -p "${png_dir}"
    rsvg-convert -w "${size}" -h "${size}" -f png \
      -o "${png_dir}/app-manager.png" \
      "${SCRIPT_DIR}/packaging/universal-ubuntu-installer.svg" || true
    rsvg-convert -w "${size}" -h "${size}" -f png \
      -o "${png_dir}/app-manager-orange.png" \
      "${SCRIPT_DIR}/packaging/universal-ubuntu-installer.svg" || true
  done
fi

cat > "${MENU_DIR}/app-manager.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=App Manager
GenericName=App Installer and Manager
Comment=Install, update, and remove apps from DEB, AppImage, Flatpak, Snap, and archive files
Exec=${BIN_DIR}/app-manager gui %F
Icon=${ICON_DIR}/app-manager-orange.svg
Terminal=false
Categories=System;
MimeType=application/vnd.debian.binary-package;application/vnd.snap;application/vnd.flatpak;application/vnd.flatpak.ref;application/vnd.flatpak.repo;application/vnd.appimage;application/x-iso9660-appimage;application/vnd.app-manager.appimage;application/vnd.app-manager.x86-64;application/x-executable;application/x-shellscript;application/x-sh;application/x-desktop;application/zip;application/x-tar;application/gzip;application/x-compressed-tar;application/x-xz-compressed-tar;application/x-bzip-compressed-tar;application/zstd;
StartupNotify=true
StartupWMClass=app-manager
DESKTOP
chmod +x "${MENU_DIR}/app-manager.desktop"
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f "${HOME}/.local/share/icons/hicolor" >/dev/null 2>&1 || true
fi
rm -f "${HOME}"/.cache/ksycoca* "${HOME}"/.cache/icon-cache.kcache 2>/dev/null || true
for command in kbuildsycoca6 kbuildsycoca5; do
  if command -v "${command}" >/dev/null 2>&1; then
    "${command}" --noincremental >/dev/null 2>&1 || true
    break
  fi
done

echo "Installed app-manager to ${BIN_DIR}/app-manager"
echo "Run: app-manager doctor"
