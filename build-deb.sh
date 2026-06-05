#!/usr/bin/env bash
set -euo pipefail
umask 022

PACKAGE="app-manager"
VERSION="$(tr -d '[:space:]' < VERSION)"
ARCH="all"
BUILD_PARENT="build"
DIST_DIR="dist"
mkdir -p "${BUILD_PARENT}" "${DIST_DIR}"

BUILD_ROOT="$(mktemp -d -p "${BUILD_PARENT}" "${PACKAGE}.${VERSION}.XXXXXX")"
chmod 0755 "${BUILD_ROOT}"
DEB_DIR="${BUILD_ROOT}/DEBIAN"
DOC_DIR="${BUILD_ROOT}/usr/share/doc/${PACKAGE}"
DEB_PATH="${DIST_DIR}/${PACKAGE}_${VERSION}_${ARCH}.deb"

install -d -m 0755 "${DEB_DIR}" "${DOC_DIR}"

install -D -m 0755 universal_ubuntu_installer.py "${BUILD_ROOT}/usr/bin/app-manager"
ln -s app-manager "${BUILD_ROOT}/usr/bin/uui"
install -D -m 0644 VERSION "${DOC_DIR}/VERSION"
install -D -m 0644 README.md "${DOC_DIR}/README.md"
install -D -m 0644 packaging/universal-ubuntu-installer.desktop \
  "${BUILD_ROOT}/usr/share/applications/app-manager.desktop"
install -D -m 0644 packaging/universal-ubuntu-installer.svg \
  "${BUILD_ROOT}/usr/share/icons/hicolor/scalable/apps/app-manager.svg"
install -D -m 0644 packaging/universal-ubuntu-installer.svg \
  "${BUILD_ROOT}/usr/share/icons/hicolor/scalable/apps/app-manager-bag-crisp.svg"
install -D -m 0644 packaging/universal-ubuntu-installer.svg \
  "${BUILD_ROOT}/usr/share/icons/hicolor/scalable/apps/app-manager-bag.svg"
install -D -m 0644 packaging/universal-ubuntu-installer.svg \
  "${BUILD_ROOT}/usr/share/icons/hicolor/scalable/apps/app-manager-orange.svg"
install -D -m 0644 packaging/orangeos-logo.svg \
  "${DOC_DIR}/orangeos-logo.svg"
install -D -m 0644 packaging/app-manager-window.png \
  "${BUILD_ROOT}/usr/share/pixmaps/app-manager-window.png"
install -D -m 0644 packaging/app-manager-window.png \
  "${BUILD_ROOT}/usr/share/icons/hicolor/256x256/apps/app-manager-window.png"
if command -v rsvg-convert >/dev/null 2>&1; then
  for size in 16 22 24 32 48 64 128 256; do
    install -d -m 0755 "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps"
    rsvg-convert -w "${size}" -h "${size}" -f png \
      -o "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager.png" \
      packaging/universal-ubuntu-installer.svg
    chmod 0644 "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager.png"
    rsvg-convert -w "${size}" -h "${size}" -f png \
      -o "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-bag-crisp.png" \
      packaging/universal-ubuntu-installer.svg
    chmod 0644 "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-bag-crisp.png"
    rsvg-convert -w "${size}" -h "${size}" -f png \
      -o "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-bag.png" \
      packaging/universal-ubuntu-installer.svg
    chmod 0644 "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-bag.png"
    rsvg-convert -w "${size}" -h "${size}" -f png \
      -o "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-orange.png" \
      packaging/universal-ubuntu-installer.svg
    chmod 0644 "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-orange.png"
  done
  for size in 16 22 24 32; do
    if [ -f "packaging/small-icons/app-manager-bag-crisp-${size}.png" ]; then
      install -m 0644 "packaging/small-icons/app-manager-bag-crisp-${size}.png" \
        "${BUILD_ROOT}/usr/share/icons/hicolor/${size}x${size}/apps/app-manager-bag-crisp.png"
    fi
  done
  install -d -m 0755 "${BUILD_ROOT}/usr/share/pixmaps"
  rsvg-convert -w 256 -h 256 -f png \
    -o "${BUILD_ROOT}/usr/share/pixmaps/app-manager-bag-crisp.png" \
    packaging/universal-ubuntu-installer.svg
  chmod 0644 "${BUILD_ROOT}/usr/share/pixmaps/app-manager-bag-crisp.png"
  rsvg-convert -w 256 -h 256 -f png \
    -o "${BUILD_ROOT}/usr/share/pixmaps/app-manager-bag.png" \
    packaging/universal-ubuntu-installer.svg
  chmod 0644 "${BUILD_ROOT}/usr/share/pixmaps/app-manager-bag.png"
fi
install -D -m 0644 packaging/universal-ubuntu-installer-mime.xml \
  "${BUILD_ROOT}/usr/share/mime/packages/app-manager.xml"
install -D -m 0644 packaging/copyright "${DOC_DIR}/copyright"
install -m 0755 packaging/postinst "${DEB_DIR}/postinst"
install -m 0755 packaging/postrm "${DEB_DIR}/postrm"

gzip -cn9 packaging/changelog > "${DOC_DIR}/changelog.gz"

cat > "${DEB_DIR}/control" <<CONTROL
Package: ${PACKAGE}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Maintainer: OrangeOS Team <packages@orangeos.local>
Depends: python3 (>= 3.10~), python3-pyqt6, python3-tk, apt, dpkg, sudo, pkexec | policykit-1, xdg-utils, shared-mime-info, desktop-file-utils, ubuntu-drivers-common, software-properties-qt | software-properties-gtk, librsvg2-bin
Recommends: flatpak, snapd, imagemagick, libnotify-bin
Provides: universal-ubuntu-installer
Breaks: universal-ubuntu-installer
Conflicts: universal-ubuntu-installer
Replaces: universal-ubuntu-installer
Description: app manager for Kubuntu and Ubuntu-based distros
 Installs, registers, and removes common Linux application formats.
 It supports Debian packages, Flatpaks, snaps, AppImages, portable executables,
 archives, app directories, and already-installed desktop applications while
 keeping a single launcher folder for access to applications.
CONTROL

dpkg-deb --build --root-owner-group "${BUILD_ROOT}" "${DEB_PATH}"
echo "${DEB_PATH}"
