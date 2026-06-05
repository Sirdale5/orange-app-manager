#!/usr/bin/env python3
"""App Manager for Ubuntu/Kubuntu application files.

This program installs or registers common Linux application formats while
keeping a single user-facing apps folder of launchers.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import configparser
import contextlib
import dataclasses
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import textwrap
import time
import zipfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from urllib.parse import unquote, urlparse


APP_NAME = "App Manager"
APP_ID = "app-manager"
APP_VERSION_FALLBACK = "0.91.0"
DEFAULT_ROOT = Path.home() / "Applications" / "AppManager"
DEFAULT_MENU_DIR = Path.home() / ".local" / "share" / "applications"
GENERIC_APP_ICON = APP_ID
LEGACY_ROOTS = (Path.home() / "Applications" / "UniversalUbuntuInstaller",)

ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".txz",
    ".tar.zst",
    ".tzst",
    ".tar.bz2",
    ".tbz2",
    ".tar.lzma",
    ".tar",
    ".zip",
)

PORTABLE_SUFFIXES = (
    ".appimage",
    ".x86_64",
    ".run",
    ".bin",
    ".sh",
)

EXECUTABLE_HINT_SUFFIXES = PORTABLE_SUFFIXES + (
    ".bundle",
)

ICON_SUFFIXES = (".png", ".svg", ".xpm", ".gif")
GUI_ICON_SUFFIXES = (".png", ".gif", ".ppm", ".pgm")
GUI_ICON_PREFERRED_SUFFIXES = (*GUI_ICON_SUFFIXES, ".svg", ".xpm")
GUI_ICON_SIZE = 44
GUI_LIST_ROW_HEIGHT = 60
COMMAND_SCAN_TIMEOUT = 5
STORE_SEARCH_COMMAND_TIMEOUT = 3
STORE_SEARCH_CACHE_TTL_SECONDS = 300
PACKAGE_OWNER_CHUNK_SIZE = 80
UNKNOWN_PACKAGE_OWNER = object()
APP_SCAN_CACHE_VERSION = 1
APP_SCAN_CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
AUDIT_LOG_MAX_BYTES = 1024 * 1024
AUDIT_LOG_BACKUPS = 3
FLATPAK_RUN_VALUE_OPTIONS = {
    "--arch",
    "--branch",
    "--command",
    "--device",
    "--env",
    "--filesystem",
    "--own-name",
    "--persist",
    "--remove-policy",
    "--share",
    "--socket",
    "--system-talk-name",
    "--talk-name",
    "--unset-env",
}


class InstallerError(RuntimeError):
    """Expected installer failure with a user-readable message."""


class AppAlreadyInstalled(InstallerError):
    """Raised when App Manager can tell the target is already installed."""


@dataclasses.dataclass
class InstallResult:
    target: str
    kind: str
    status: str
    message: str
    launchers: list[Path]
    managed_path: Path | None = None
    metadata: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ManagedApp:
    app_id: str
    name: str
    kind: str
    source: str
    removable: bool
    remove_target: str
    desktop_path: Path | None = None
    receipt_path: Path | None = None
    scope: str = "system"
    protected: bool = False
    protected_reason: str = ""
    icon: str = ""
    helper: bool = False
    related_names: tuple[str, ...] = ()
    related_desktop_paths: tuple[Path, ...] = ()
    update_available: bool = False


@dataclasses.dataclass(frozen=True)
class FlatpakInstallation:
    scope: str
    root: Path
    label: str
    command_args: tuple[str, ...]


@dataclasses.dataclass
class TargetInfo:
    target: str
    kind: str
    label: str
    detail: str


@dataclasses.dataclass(frozen=True)
class StoreApp:
    name: str
    summary: str
    source: str
    target: str
    kind: str


POPULAR_STORE_QUERY = "Popular Apps"

POPULAR_STORE_APPS: tuple[StoreApp, ...] = (
    StoreApp("VLC", "Play videos, music, DVDs, streams, and almost any media file.", "APT", "apt:vlc", "apt"),
    StoreApp("Firefox", "Browse the web with Mozilla Firefox.", "APT", "apt:firefox", "apt"),
    StoreApp("LibreOffice", "Create documents, spreadsheets, presentations, and more.", "APT", "apt:libreoffice", "apt"),
    StoreApp("GIMP", "Edit images, retouch photos, and create graphics.", "APT", "apt:gimp", "apt"),
    StoreApp("Krita", "Paint, draw, and create digital art.", "APT", "apt:krita", "apt"),
    StoreApp("Kdenlive", "Edit videos with a full-featured KDE video editor.", "APT", "apt:kdenlive", "apt"),
    StoreApp("OBS Studio", "Record video and stream live to online services.", "APT", "apt:obs-studio", "apt"),
    StoreApp("Blender", "Create 3D art, animation, models, and scenes.", "APT", "apt:blender", "apt"),
    StoreApp("Inkscape", "Create vector art, logos, diagrams, and illustrations.", "APT", "apt:inkscape", "apt"),
    StoreApp("Audacity", "Record, edit, and process audio.", "APT", "apt:audacity", "apt"),
    StoreApp("Thunderbird", "Read email, calendars, and contacts.", "APT", "apt:thunderbird", "apt"),
    StoreApp("Telegram Desktop", "Send messages and join chats on Telegram.", "APT", "apt:telegram-desktop", "apt"),
    StoreApp("Chromium", "Browse the web with the open-source Chromium browser.", "Snap", "snap:chromium", "snap"),
    StoreApp("Spotify", "Listen to music and podcasts.", "Snap", "snap:spotify", "snap"),
    StoreApp("Discord", "Chat with communities, friends, and teams.", "Snap", "snap:discord", "snap"),
    StoreApp("Steam", "Install and play games from Steam.", "Flatpak", "flatpak:com.valvesoftware.Steam", "flatpak"),
)

STORE_IDENTITY_STOPWORDS = frozenset(
    {
        "app",
        "apps",
        "application",
        "apt",
        "client",
        "com",
        "deb",
        "desktop",
        "edition",
        "flatpak",
        "free",
        "gtk",
        "linux",
        "main",
        "manager",
        "open",
        "org",
        "io",
        "package",
        "portal",
        "qt",
        "snap",
        "stable",
        "viewer",
        "web",
        "net",
    }
)

STORE_ALIAS_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"vlc", "videolan", "orgvideolanvlc"}),
    frozenset({"firefox", "mozillafirefox"}),
    frozenset({"libreoffice", "libreofficewriter", "libreofficecalc", "libreofficeimpress", "soffice"}),
    frozenset({"gimp", "gnugimp"}),
    frozenset({"krita"}),
    frozenset({"kdenlive"}),
    frozenset({"obs", "obsstudio", "comobsprojectstudio"}),
    frozenset({"blender"}),
    frozenset({"inkscape"}),
    frozenset({"audacity"}),
    frozenset({"thunderbird", "mozillathunderbird"}),
    frozenset({"telegram", "telegramdesktop"}),
    frozenset({"chromium", "chromiumbrowser"}),
    frozenset({"spotify", "comspotifyclient"}),
    frozenset({"discord", "discordapp", "comdiscordappdiscord"}),
    frozenset({"steam", "comvalvesoftwaresteam"}),
    frozenset({"chrome", "googlechrome", "googlechromestable"}),
)

STORE_ICON_ALIASES: dict[str, tuple[str, ...]] = {
    "vlc": ("vlc", "org.videolan.VLC"),
    "firefox": ("firefox", "mozilla-firefox"),
    "libreoffice": ("libreoffice-startcenter", "libreoffice", "libreoffice-main"),
    "gimp": ("gimp", "org.gimp.GIMP"),
    "krita": ("krita", "org.kde.krita"),
    "kdenlive": ("kdenlive", "org.kde.kdenlive"),
    "obs": ("obs-studio", "com.obsproject.Studio"),
    "blender": ("blender", "org.blender.Blender"),
    "inkscape": ("inkscape", "org.inkscape.Inkscape"),
    "audacity": ("audacity", "org.audacityteam.Audacity"),
    "thunderbird": ("thunderbird", "mozilla-thunderbird"),
    "telegram": ("telegram", "telegram-desktop", "org.telegram.desktop"),
    "chromium": ("chromium", "chromium-browser"),
    "spotify": ("spotify", "com.spotify.Client"),
    "discord": ("discord", "com.discordapp.Discord"),
    "steam": ("steam", "com.valvesoftware.Steam"),
    "chrome": ("google-chrome", "google-chrome-stable", "chromium"),
}


def store_target_key(kind: str, target: str) -> tuple[str, str]:
    normalized_kind = kind.strip().lower()
    identifier = target.strip()
    if ":" in identifier:
        scheme, detail = identifier.split(":", 1)
        scheme = scheme.strip().lower()
        if scheme in {"apt", "deb", "snap", "flatpak"}:
            normalized_kind = scheme
            identifier = detail
    if normalized_kind == "deb":
        normalized_kind = "apt"
    identifier = identifier.strip().lower()
    if normalized_kind == "apt":
        identifier = re.sub(r":(?:amd64|arm64|armhf|i386|all)$", "", identifier)
    return normalized_kind, identifier


def store_app_key(app: StoreApp) -> tuple[str, str]:
    return store_target_key(app.kind, app.target)


def managed_app_store_key(app: ManagedApp) -> tuple[str, str]:
    return store_target_key(app.kind, app.remove_target or app.app_id)


def identity_tokens_from_text(value: str) -> set[str]:
    value = value.strip().lower()
    if not value:
        return set()
    parts = [part for part in re.split(r"[^a-z0-9]+", value) if part]
    tokens = {
        part
        for part in parts
        if len(part) >= 3 and part not in STORE_IDENTITY_STOPWORDS
    }
    compact = "".join(parts)
    if len(compact) >= 3 and compact not in STORE_IDENTITY_STOPWORDS:
        tokens.add(compact)
    return tokens


def expand_store_identity_aliases(tokens: set[str]) -> set[str]:
    expanded = set(tokens)
    changed = True
    while changed:
        changed = False
        for group in STORE_ALIAS_GROUPS:
            if expanded & group and not group <= expanded:
                expanded.update(group)
                changed = True
    return expanded


def store_app_identity_tokens(app: StoreApp) -> set[str]:
    kind, identifier = store_app_key(app)
    tokens = identity_tokens_from_text(app.name)
    tokens.update(identity_tokens_from_text(app.target))
    tokens.update(identity_tokens_from_text(identifier))
    return expand_store_identity_aliases(tokens)


def managed_app_identity_tokens(app: ManagedApp) -> set[str]:
    values = [app.name, app.app_id, app.remove_target]
    if app.icon and "/" not in app.icon:
        values.append(app.icon)
    if app.desktop_path:
        values.append(app.desktop_path.stem)
    values.extend(app.related_names)
    tokens: set[str] = set()
    for value in values:
        tokens.update(identity_tokens_from_text(str(value)))
    return expand_store_identity_aliases(tokens)


def store_app_matches_installed(
    app: StoreApp,
    installed_keys: set[tuple[str, str]],
    installed_tokens: set[str],
) -> bool:
    if store_app_key(app) in installed_keys:
        return True
    app_tokens = store_app_identity_tokens(app)
    return bool(app_tokens & installed_tokens)


def store_icon_theme_candidates(app: StoreApp) -> list[str]:
    kind, identifier = store_app_key(app)
    raw_candidates = [app.name, identifier, app.target.split(":", 1)[-1]]
    tokens = store_app_identity_tokens(app)
    for token in sorted(tokens):
        raw_candidates.append(token)
        raw_candidates.extend(STORE_ICON_ALIASES.get(token, ()))
    candidates: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        candidate = candidate.strip()
        if not candidate:
            continue
        variants = (
            candidate,
            candidate.lower(),
            re.sub(r"[^A-Za-z0-9_.-]+", "-", candidate).strip("-").lower(),
        )
        for variant in variants:
            if variant and variant not in seen:
                candidates.append(variant)
                seen.add(variant)
    return candidates


def app_display_name(app: ManagedApp) -> str:
    if not app.related_names:
        return app.name
    count = len(app.related_names)
    suffix = "related item" if count == 1 else "related items"
    return f"{app.name} (+{count} {suffix})"


def app_related_text(app: ManagedApp) -> str:
    if not app.related_names:
        return ""
    count = len(app.related_names)
    return "1 related" if count == 1 else f"{count} related"


def app_source_label(app: ManagedApp) -> str:
    if app.source:
        return app.source
    labels = {
        "apt": "APT",
        "deb": "APT",
        "snap": "Snap",
        "flatpak": "Flatpak",
        "portable": "Portable",
        "archive": "Archive",
        "directory": "Folder",
        "launcher": "Launcher",
    }
    return labels.get(app.kind, app.kind.title())


def managed_app_status(app: ManagedApp) -> str:
    if app.update_available:
        return "Update available"
    if app.protected:
        return "Protected"
    if app.kind == "launcher":
        return "Launcher only"
    if app.removable and app.kind in {"apt", "deb", "snap", "flatpak"}:
        return "Installed"
    if app.removable:
        return "Removable"
    return "Launcher only"


def install_completion_message(failures: int, already_installed: int) -> str:
    parts: list[str] = []
    if failures:
        parts.append(f"Finished with {failures} failure(s).")
    if already_installed:
        parts.append(f"{already_installed} app(s) already installed.")
    return " ".join(parts) if parts else "Finished successfully."


@dataclasses.dataclass
class InstallPaths:
    root: Path
    menu_dir: Path
    icon_theme_dir: Path | None = None

    @property
    def apps_dir(self) -> Path:
        return self.root

    @property
    def launchers_dir(self) -> Path:
        return self.root

    @property
    def metadata_dir(self) -> Path:
        return self.root / ".app-manager"

    @property
    def sources_dir(self) -> Path:
        return self.metadata_dir / "sources"

    @property
    def receipts_dir(self) -> Path:
        return self.metadata_dir / "receipts"

    @property
    def icons_dir(self) -> Path:
        return self.icon_theme_dir or Path.home() / ".local" / "share" / "icons" / "hicolor"

    def ensure(self) -> None:
        for path in (
            self.root,
            self.metadata_dir,
            self.sources_dir,
            self.receipts_dir,
            self.menu_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        self.migrate_legacy_layout()

    def migrate_legacy_layout(self) -> None:
        moved_paths: dict[Path, Path] = {}
        moved_paths.update(self.move_legacy_children(self.root / "apps", self.root))
        launcher_moves = self.move_legacy_children(self.root / "All Apps", self.root)
        moved_paths.update(launcher_moves)
        self.rewrite_migrated_launchers(launcher_moves.values(), moved_paths)
        self.migrate_legacy_receipts(self.root / "receipts", moved_paths)
        self.move_legacy_children(self.root / "sources", self.sources_dir)

    def move_legacy_children(self, source_dir: Path, destination_dir: Path) -> dict[Path, Path]:
        moved: dict[Path, Path] = {}
        if not source_dir.exists() or not source_dir.is_dir() or source_dir.is_symlink():
            return moved
        if source_dir.resolve() == destination_dir.resolve():
            return moved
        destination_dir.mkdir(parents=True, exist_ok=True)
        for child in sorted(source_dir.iterdir()):
            destination = self.available_child_path(destination_dir / child.name)
            shutil.move(str(child), str(destination))
            moved[child] = destination
        self.remove_empty_legacy_dir(source_dir)
        return moved

    def migrate_legacy_receipts(self, source_dir: Path, moved_paths: dict[Path, Path]) -> None:
        if not source_dir.exists() or not source_dir.is_dir() or source_dir.is_symlink() or source_dir.resolve() == self.receipts_dir.resolve():
            return
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        for receipt in sorted(source_dir.glob("*.json")):
            destination = self.available_child_path(self.receipts_dir / receipt.name)
            try:
                data = json.loads(receipt.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                shutil.move(str(receipt), str(destination))
                continue
            managed_path = data.get("managed_path")
            if isinstance(managed_path, str):
                data["managed_path"] = self.rewrite_migrated_path(managed_path, moved_paths)
            launchers = data.get("launchers")
            if isinstance(launchers, list):
                data["launchers"] = [
                    self.rewrite_migrated_path(str(launcher), moved_paths)
                    for launcher in launchers
                ]
            atomic_write_text(destination, json.dumps(data, indent=2, sort_keys=True) + "\n")
            receipt.unlink(missing_ok=True)
        self.remove_empty_legacy_dir(source_dir)

    def rewrite_migrated_launchers(self, launchers: object, moved_paths: dict[Path, Path]) -> None:
        for launcher in launchers:
            launcher_path = Path(launcher)
            if launcher_path.suffix.lower() != ".desktop" or not launcher_path.is_file():
                continue
            try:
                content = launcher_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rewritten = self.rewrite_migrated_text(content, moved_paths)
            if rewritten != content:
                atomic_write_text(launcher_path, rewritten)

    def rewrite_migrated_text(self, text: str, moved_paths: dict[Path, Path]) -> str:
        for old_path, new_path in sorted(moved_paths.items(), key=lambda item: len(str(item[0])), reverse=True):
            text = self.rewrite_path_occurrences(text, str(old_path), str(new_path))
        return text

    @staticmethod
    def rewrite_path_occurrences(text: str, old_text: str, new_text: str) -> str:
        # Replace an exact path prefix without touching similarly named siblings.
        pattern = re.compile(rf"{re.escape(old_text)}(?=$|[/\s\"'`;])")
        return pattern.sub(new_text, text)

    def rewrite_migrated_path(self, value: str, moved_paths: dict[Path, Path]) -> str:
        for old_path, new_path in sorted(moved_paths.items(), key=lambda item: len(str(item[0])), reverse=True):
            old_text = str(old_path)
            if value == old_text:
                return str(new_path)
            if value.startswith(old_text + os.sep):
                return str(new_path / value[len(old_text) + 1 :])
        return value

    def available_child_path(self, path: Path) -> Path:
        if not path.exists() and not path.is_symlink():
            return path
        for index in range(1, 1000):
            candidate = path.with_name(f"{path.stem}-legacy-{index}{path.suffix}")
            if not candidate.exists() and not candidate.is_symlink():
                return candidate
        raise InstallerError(f"Could not choose a safe migration name for {path.name}")

    def remove_empty_legacy_dir(self, path: Path) -> None:
        try:
            path.rmdir()
        except OSError:
            return


class CommandRunner:
    def __init__(self, dry_run: bool = False, verbose: bool = False, gui_auth: bool = False) -> None:
        self.dry_run = dry_run
        self.verbose = verbose
        self.gui_auth = gui_auth
        self.commands: list[list[str]] = []

    def run(
        self,
        cmd: list[str],
        *,
        sudo: bool = False,
        capture: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        if sudo:
            if (self.gui_auth or not sys.stdin.isatty()) and shutil.which("pkexec"):
                command_path = shutil.which(cmd[0]) or cmd[0]
                full_cmd = ["pkexec", command_path, *cmd[1:]]
            elif shutil.which("sudo"):
                full_cmd = ["sudo", *cmd]
            else:
                raise InstallerError(
                    "Administrator permission is needed, but App Manager could not find pkexec or sudo."
                )
        else:
            full_cmd = list(cmd)
        self.commands.append(full_cmd)
        if self.verbose or self.dry_run:
            print("$ " + " ".join(shlex.quote(part) for part in full_cmd))
        if self.dry_run:
            return subprocess.CompletedProcess(full_cmd, 0, stdout="", stderr="")

        completed = subprocess.run(
            full_cmd,
            text=True,
            capture_output=capture,
            check=False,
        )
        if check and completed.returncode != 0:
            raise InstallerError(f"Command failed: {self.failure_detail(completed)}")
        return completed

    def run_admin_shell(
        self,
        script: str,
        *,
        capture: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        shell = shutil.which("sh") or "/bin/sh"
        if (self.gui_auth or not sys.stdin.isatty()) and shutil.which("pkexec"):
            full_cmd = ["pkexec", shell, "-c", script]
        elif shutil.which("sudo"):
            full_cmd = ["sudo", shell, "-c", script]
        else:
            raise InstallerError(
                "Administrator permission is needed, but App Manager could not find pkexec or sudo."
            )
        self.commands.append(full_cmd)
        if self.verbose or self.dry_run:
            print("$ " + " ".join(shlex.quote(part) for part in full_cmd))
        if self.dry_run:
            return subprocess.CompletedProcess(full_cmd, 0, stdout="", stderr="")

        completed = subprocess.run(
            full_cmd,
            text=True,
            capture_output=capture,
            check=False,
        )
        if check and completed.returncode != 0:
            raise InstallerError(f"Command failed: {self.failure_detail(completed)}")
        return completed

    @staticmethod
    def failure_detail(completed: subprocess.CompletedProcess[str]) -> str:
        parts = []
        stderr = completed.stderr.strip() if completed.stderr else ""
        stdout = completed.stdout.strip() if completed.stdout else ""
        if stderr:
            parts.append(f"stderr: {stderr}")
        if stdout:
            parts.append(f"stdout: {stdout}")
        return "; ".join(parts) or f"exit code {completed.returncode}"


def slugify(value: str, fallback: str = "app") -> str:
    slug = re.sub(r"[^A-Za-z0-9._+-]+", "-", value.strip()).strip("-._")
    return slug.lower() or fallback


def friendly_name_from_file(path: Path) -> str:
    name = strip_archive_suffix(path.name)
    for suffix in (".AppImage", ".appimage", ".x86_64", ".run", ".bin", ".sh", ".deb", ".snap", ".flatpak"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    name = re.sub(r"[-_.]+", " ", name).strip()
    return " ".join(part.capitalize() if part.islower() else part for part in name.split()) or path.stem


def strip_archive_suffix(name: str) -> str:
    lowered = name.lower()
    for suffix in ARCHIVE_SUFFIXES:
        if lowered.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


def file_hash(path: Path, length: int = 10) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()[:length]


def trusted_installer_summary(path: str) -> str:
    installer_path = Path(path)
    try:
        digest = file_hash(installer_path, length=16)
    except OSError:
        return installer_path.name
    return f"{installer_path.name} (SHA-256 {digest})"


def path_id(path: Path, length: int = 10) -> str:
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:length]


def desktop_quote(value: str | Path) -> str:
    text = desktop_entry_value(value)
    if not text:
        return '""'
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
        .replace("%", "%%")
    )
    return f'"{escaped}"'


def desktop_entry_value(value: object) -> str:
    return str(value).replace("\0", "").replace("\r", " ").replace("\n", " ").strip()


def atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.chmod(mode)
        temp_path.replace(path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp_path.unlink()


def append_private_jsonl(path: Path, record: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    data = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    rotate_private_log(path, len(data), max_bytes=AUDIT_LOG_MAX_BYTES, backups=AUDIT_LOG_BACKUPS)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def rotate_private_log(
    path: Path,
    incoming_size: int = 0,
    *,
    max_bytes: int = AUDIT_LOG_MAX_BYTES,
    backups: int = AUDIT_LOG_BACKUPS,
) -> None:
    if max_bytes <= 0 or backups <= 0:
        return
    try:
        current_size = path.stat().st_size
    except FileNotFoundError:
        return
    if current_size + incoming_size <= max_bytes:
        return
    oldest = path.with_name(f"{path.name}.{backups}")
    with contextlib.suppress(FileNotFoundError):
        oldest.unlink()
    for index in range(backups - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        if source.exists():
            source.replace(path.with_name(f"{path.name}.{index + 1}"))
    path.replace(path.with_name(f"{path.name}.1"))


def make_executable(path: Path) -> None:
    current = path.stat().st_mode
    path.chmod(current | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def is_archive(path: Path) -> bool:
    return path.name.lower().endswith(ARCHIVE_SUFFIXES)


def is_portable_executable(path: Path) -> bool:
    lowered = path.name.lower()
    return lowered.endswith(PORTABLE_SUFFIXES) or os.access(path, os.X_OK) or looks_like_appimage(path) or looks_like_generic_binary(path)


def looks_like_appimage(path: Path) -> bool:
    if path.name.lower().endswith(".appimage"):
        return True
    try:
        with path.open("rb") as handle:
            header = handle.read(4096)
    except OSError:
        return False
    if not header.startswith(b"\x7fELF"):
        return False
    return header[8:10] == b"AI" or b"AppImage" in header


def looks_like_generic_binary(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            header = handle.read(8)
    except OSError:
        return False
    return header.startswith(b"\x7fELF") or header.startswith(b"#!")


def detect_target(target: str) -> TargetInfo:
    normalized = normalize_target(target)
    if ":" in normalized and not Path(normalized).expanduser().exists():
        prefix, value = normalized.split(":", 1)
        prefix = prefix.lower()
        if prefix == "apt":
            return TargetInfo(normalized, "apt", "APT package", value)
        if prefix == "snap":
            return TargetInfo(normalized, "snap", "Snap package", value)
        if prefix == "flatpak":
            return TargetInfo(normalized, "flatpak", "Flatpak app", value)

    path = Path(normalized).expanduser()
    lowered = path.name.lower()
    if path.is_dir():
        return TargetInfo(normalized, "directory", "App folder", path.name)
    if lowered.endswith(".deb"):
        return TargetInfo(normalized, "deb", "Debian package", path.name)
    if lowered.endswith(".snap"):
        return TargetInfo(normalized, "snap-file", "Snap file", path.name)
    if lowered.endswith(".flatpakrepo"):
        return TargetInfo(normalized, "flatpakrepo", "Flatpak repository", path.name)
    if lowered.endswith((".flatpakref", ".flatpak")):
        return TargetInfo(normalized, "flatpak-file", "Flatpak file", path.name)
    if lowered.endswith(".desktop"):
        return TargetInfo(normalized, "desktop", "App launcher", path.name)
    if is_archive(path) or lowered.endswith(ARCHIVE_SUFFIXES):
        return TargetInfo(normalized, "archive", "Archive app", path.name)
    if looks_like_appimage(path):
        return TargetInfo(normalized, "appimage", "AppImage", path.name)
    if lowered.endswith(".x86_64"):
        return TargetInfo(normalized, "generic-binary", "Linux binary", path.name)
    if lowered.endswith((".run", ".bin", ".sh")):
        return TargetInfo(normalized, "installer-or-binary", "Portable installer/binary", path.name)
    if path.exists() and looks_like_generic_binary(path):
        return TargetInfo(normalized, "generic-binary", "Generic Linux binary", path.name)
    return TargetInfo(normalized, "unknown", "Unknown file", path.name or normalized)


def autodetect_text_target(target: str) -> str | None:
    normalized = normalize_target(target)
    if not normalized:
        return None
    if normalized.startswith(("apt:", "snap:", "flatpak:")):
        return normalized
    expanded = Path(normalized).expanduser()
    if normalized.startswith("file://") or expanded.exists():
        return normalized
    if "/" in normalized or normalized.startswith(("~", ".")):
        return normalized
    lowered = normalized.lower()
    known_suffixes = PORTABLE_SUFFIXES + ARCHIVE_SUFFIXES + (
        ".deb",
        ".snap",
        ".flatpak",
        ".flatpakref",
        ".flatpakrepo",
        ".desktop",
    )
    if lowered.endswith(known_suffixes):
        return normalized
    if re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_+-]+){2,}", normalized):
        return f"flatpak:{normalized}"
    return f"apt:{normalized}"


def parse_desktop_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("["):
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    except OSError:
        return {}
    return values


def icon_search_roots(extra_roots: tuple[Path, ...] = ()) -> tuple[Path, ...]:
    xdg_data_home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    xdg_data_dirs = [
        Path(value)
        for value in os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")
        if value
    ]
    roots = [
        *extra_roots,
        xdg_data_home / "icons",
        Path.home() / ".icons",
        xdg_data_home / "flatpak" / "exports" / "share" / "icons",
        Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "icons",
        Path("/var/lib/flatpak/exports/share/icons"),
        Path("/var/lib/snapd/desktop/icons"),
        Path("/usr/local/share/icons"),
        Path("/usr/local/share/pixmaps"),
        Path("/usr/share/icons"),
        Path("/usr/share/pixmaps"),
    ]
    for data_dir in xdg_data_dirs:
        roots.extend([data_dir / "icons", data_dir / "pixmaps"])

    unique: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            normalized = root.expanduser()
        except RuntimeError:
            normalized = root
        if normalized in seen:
            continue
        unique.append(normalized)
        seen.add(normalized)
    return tuple(unique)


def icon_match_sort_key(path: Path) -> tuple[int, int, int, int]:
    lowered = str(path).lower()
    app_rank = 0 if "/apps/" in lowered else 1
    size_order = ("512", "256", "128", "96", "64", "48", "32", "24", "22", "16")
    size_rank = next((index for index, size in enumerate(size_order) if size in lowered), len(size_order))
    scalable_rank = 0 if "scalable" in lowered else 1
    return (app_rank, size_rank, scalable_rank, len(str(path)))


def icon_suffix_order(icon_value: str, preferred_suffixes: tuple[str, ...] | None) -> tuple[str, ...]:
    suffix = Path(icon_value).suffix.lower()
    if suffix in ICON_SUFFIXES:
        return (suffix,)
    if not preferred_suffixes:
        return ICON_SUFFIXES
    ordered: list[str] = []
    for candidate in (*preferred_suffixes, *ICON_SUFFIXES):
        normalized = candidate.lower()
        if normalized in ICON_SUFFIXES and normalized not in ordered:
            ordered.append(normalized)
    return tuple(ordered)


def resolve_icon_path(
    icon_value: str | None,
    *,
    extra_roots: tuple[Path, ...] = (),
    preferred_suffixes: tuple[str, ...] | None = None,
    deep_search: bool = True,
) -> Path | None:
    if not icon_value:
        return None
    icon_value = icon_value.strip()
    if not icon_value:
        return None
    icon_path = Path(icon_value).expanduser()
    if icon_path.is_absolute() and icon_path.exists():
        return icon_path

    roots = icon_search_roots(extra_roots)
    name = Path(icon_value).stem if Path(icon_value).suffix.lower() in ICON_SUFFIXES else icon_value
    suffixes = icon_suffix_order(icon_value, preferred_suffixes)

    direct_candidates: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for suffix in suffixes:
            direct_candidates.extend(
                [
                    root / f"{name}{suffix}",
                    root / "hicolor" / "scalable" / "apps" / f"{name}{suffix}",
                    root / "hicolor" / "256x256" / "apps" / f"{name}{suffix}",
                    root / "hicolor" / "128x128" / "apps" / f"{name}{suffix}",
                    root / "hicolor" / "64x64" / "apps" / f"{name}{suffix}",
                    root / "hicolor" / "48x48" / "apps" / f"{name}{suffix}",
                ]
            )
    for candidate in direct_candidates:
        if candidate.exists():
            return candidate

    if not deep_search:
        return None

    for root in roots:
        if not root.exists():
            continue
        for suffix in suffixes:
            matches = sorted(root.rglob(f"{name}{suffix}"), key=icon_match_sort_key)
            if matches:
                return matches[0]
    return None


def parse_flatpakref(path: Path) -> str | None:
    data = parse_desktop_file(path)
    name = data.get("Name")
    if name and "." in name:
        return name
    return None


def normalize_target(target: str) -> str:
    target = target.strip()
    if target.startswith("file://"):
        parsed = urlparse(target)
        return unquote(parsed.path)
    if target.startswith("/") and "%" in target:
        return unquote(target)
    return target


def app_version() -> str:
    candidates = [
        Path(__file__).resolve().with_name("VERSION"),
        Path("/usr/share/doc/app-manager/VERSION"),
        Path.cwd() / "VERSION",
    ]
    for candidate in candidates:
        try:
            version = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if version:
            return version
    return APP_VERSION_FALLBACK


class UniversalInstaller:
    _store_search_cache: dict[tuple[str, int, int], tuple[float, list[StoreApp]]] = {}
    _store_search_cache_lock = threading.Lock()

    def __init__(
        self,
        paths: InstallPaths,
        *,
        dry_run: bool = False,
        verbose: bool = False,
        flatpak_scope: str = "user",
        trust_installers: bool = False,
        trusted_installers_confirmed: bool = False,
        gui_auth: bool = False,
    ) -> None:
        self.paths = paths
        self.dry_run = dry_run
        self.verbose = verbose
        self.flatpak_scope = flatpak_scope
        self.trust_installers = trust_installers
        self.trusted_installers_confirmed = trusted_installers_confirmed
        self.runner = CommandRunner(dry_run=dry_run, verbose=verbose, gui_auth=gui_auth)
        self._apt_cache_refreshed = False
        self._protected_reason_cache: dict[str, str] = {}
        self._package_owner_cache: dict[str, str | None] = {}

    @staticmethod
    def parse_apt_store_search(output: str, limit: int = 25) -> list[StoreApp]:
        results: list[StoreApp] = []
        for line in output.splitlines():
            line = line.strip()
            if not line or " - " not in line:
                continue
            package, summary = line.split(" - ", 1)
            package = package.strip()
            summary = summary.strip()
            if not package:
                continue
            package = package.split("/", 1)[0]
            results.append(StoreApp(package, summary or "APT package", "APT", f"apt:{package}", "apt"))
            if len(results) >= limit:
                break
        return results

    @staticmethod
    def parse_snap_store_search(output: str, limit: int = 25) -> list[StoreApp]:
        results: list[StoreApp] = []
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped or stripped.lower().startswith("name ") or "no matching snaps" in stripped.lower():
                continue
            parts = stripped.split(None, 4)
            if len(parts) < 5:
                continue
            name, _version, _publisher, _notes, summary = parts
            results.append(StoreApp(name, summary.strip() or "Snap app", "Snap", f"snap:{name}", "snap"))
            if len(results) >= limit:
                break
        return results

    @staticmethod
    def parse_flatpak_store_search(output: str, limit: int = 25) -> list[StoreApp]:
        results: list[StoreApp] = []
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if "\t" in stripped:
                parts = [part.strip() for part in stripped.split("\t")]
            else:
                parts = re.split(r"\s{2,}", stripped)
            if len(parts) < 2:
                continue
            app_id = parts[0]
            name = parts[1] or app_id
            summary = parts[2] if len(parts) > 2 else "Flatpak app"
            if "." not in app_id:
                continue
            results.append(StoreApp(name, summary.strip() or "Flatpak app", "Flatpak", f"flatpak:{app_id}", "flatpak"))
            if len(results) >= limit:
                break
        return results

    def search_apt_store(self, query: str, limit: int = 25, *, apps_only: bool = True) -> list[StoreApp]:
        if not shutil.which("apt-cache"):
            return []
        exact_pattern = f"^{re.escape(query)}$"
        commands = [
            ["apt-cache", "search", exact_pattern],
            ["apt-cache", "search", "--names-only", query],
        ]
        seen: set[str] = set()
        results: list[StoreApp] = []
        for command in commands:
            try:
                completed = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=STORE_SEARCH_COMMAND_TIMEOUT,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if completed.returncode != 0:
                continue
            for app in self.parse_apt_store_search(completed.stdout, limit=max(limit * 4, 60)):
                if app.target in seen:
                    continue
                seen.add(app.target)
                results.append(app)
        if apps_only:
            results = [app for app in results if self.store_result_looks_installable(app, query)]
        return sorted(results, key=lambda app: self.store_result_rank(app, query))[:limit]

    def search_snap_store(self, query: str, limit: int = 25) -> list[StoreApp]:
        if not shutil.which("snap"):
            return []
        try:
            completed = subprocess.run(
                ["snap", "find", query],
                text=True,
                capture_output=True,
                check=False,
                timeout=STORE_SEARCH_COMMAND_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if completed.returncode != 0:
            return []
        return self.parse_snap_store_search(completed.stdout, limit=limit)

    def search_flatpak_store(self, query: str, limit: int = 25) -> list[StoreApp]:
        if not shutil.which("flatpak"):
            return []
        try:
            completed = subprocess.run(
                ["flatpak", "search", "--columns=application,name,description", query],
                text=True,
                capture_output=True,
                check=False,
                timeout=STORE_SEARCH_COMMAND_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if completed.returncode != 0:
            return []
        return self.parse_flatpak_store_search(completed.stdout, limit=limit)

    def store_result_rank(self, app: StoreApp, query: str) -> tuple[int, int, int, str]:
        query = query.strip().lower()
        name = app.name.lower()
        target = app.target.lower()
        summary = app.summary.lower()
        package_name = app.target.split(":", 1)[-1].lower()
        short_package_name = package_name.rsplit(".", 1)[-1]
        source_order = {"APT": 0, "Flatpak": 1, "Snap": 2}
        exact_match = bool(query and query in {name, package_name, short_package_name})
        if exact_match:
            source_bucket = source_order.get(app.source, 9)
        else:
            source_bucket = 3
        score = 50
        if query and name == query:
            score -= 35
        elif query and name.startswith(query):
            score -= 24
        elif query and query in name:
            score -= 14
        elif query and query in target:
            score -= 10
        elif query and query in summary:
            score -= 4
        lower_target = app.target.lower()
        if any(marker in lower_target for marker in (".plugin.", "-plugin", "plugin.")):
            score += 24
        if package_name.startswith(("lib", "gir1.", "python3-", "qml-module-", "qt", "kde-")):
            score += 18
        if package_name.endswith(("-dev", "-dbg", "-doc", "-common", "-data")):
            score += 12
        return source_bucket, score, source_order.get(app.source, 9), name

    def store_result_looks_installable(self, app: StoreApp, query: str = "") -> bool:
        query = query.strip().lower()
        package_name = app.target.split(":", 1)[-1].strip().lower()
        name = app.name.strip().lower()
        summary = app.summary.strip().lower()
        if not package_name:
            return False
        if self.user_app_override_reason(name or package_name, package_name):
            return True
        text = f"{package_name} {name} {summary}"
        component_prefixes = (
            "gir1.",
            "gir1.2-",
            "golang-",
            "linux-",
            "node-",
            "perl-",
            "php-",
            "python-",
            "python3-",
            "qml-module-",
            "qt5-",
            "qt6-",
            "qtbase5-",
            "qtbase6-",
            "ruby-",
        )
        component_suffixes = (
            "-common",
            "-data",
            "-dbg",
            "-dbgsym",
            "-dev",
            "-doc",
            "-docs",
            "-i18n",
            "-locale",
            "-l10n",
            "-plugin",
            "-plugins",
            "-runtime",
            "-translations",
        )
        component_markers = (
            ".plugin.",
            "-plugin-",
            "common files",
            "data files",
            "debug symbols",
            "development files",
            "documentation",
            "dummy package",
            "extension for ",
            "headers",
            "kernel module",
            "library",
            "module for ",
            "plugin for ",
            "runtime",
            "shared files",
            "source package",
            "transitional package",
        )
        library_like = package_name.startswith("lib") and not package_name.startswith("libre")
        if library_like or package_name.startswith(component_prefixes) or package_name.endswith(component_suffixes):
            return False
        if any(marker in text for marker in component_markers):
            return False
        short_package_name = package_name.rsplit(".", 1)[-1]
        if query and query in {name, package_name, short_package_name}:
            return True
        if app.kind in {"snap", "flatpak"}:
            return True
        app_markers = (
            "application",
            "browser",
            "chat",
            "client",
            "creator",
            "desktop",
            "editor",
            "emulator",
            "game",
            "graphics",
            "ide",
            "image",
            "launcher",
            "mail",
            "manager",
            "media",
            "music",
            "office",
            "paint",
            "photo",
            "player",
            "recorder",
            "stream",
            "suite",
            "terminal",
            "utility",
            "video",
            "viewer",
        )
        return any(marker in text for marker in app_markers)

    def search_store(self, query: str, limit: int = 40, *, apps_only: bool = True) -> list[StoreApp]:
        query = query.strip()
        if not query:
            return []
        cache_key = (query.casefold(), limit, int(apps_only))
        now = time.monotonic()
        with self._store_search_cache_lock:
            cached = self._store_search_cache.get(cache_key)
            if cached and now - cached[0] < STORE_SEARCH_CACHE_TTL_SECONDS:
                return list(cached[1])
        combined: list[StoreApp] = []
        searchers = (
            self.search_flatpak_store,
            self.search_snap_store,
            lambda search_query, search_limit: self.search_apt_store(search_query, search_limit, apps_only=apps_only),
        )
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(searchers))
        try:
            futures = [executor.submit(searcher, query, limit) for searcher in searchers]
            done, pending = concurrent.futures.wait(futures, timeout=STORE_SEARCH_COMMAND_TIMEOUT + 1)
            for future in done:
                try:
                    combined.extend(future.result())
                except Exception:
                    continue
            for future in pending:
                future.cancel()
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        unique: dict[str, StoreApp] = {}
        for app in combined:
            if not apps_only or self.store_result_looks_installable(app, query):
                unique.setdefault(app.target, app)
        results = sorted(unique.values(), key=lambda app: self.store_result_rank(app, query))[:limit]
        with self._store_search_cache_lock:
            self._store_search_cache[cache_key] = (time.monotonic(), list(results))
        return results

    def install(self, target: str) -> InstallResult:
        info = detect_target(target)
        path = Path(info.target).expanduser()

        if info.kind == "apt":
            return self.install_apt_package(info.detail)
        if info.kind == "snap":
            return self.install_snap_name(info.detail)
        if info.kind == "flatpak":
            return self.install_flatpak_id(info.detail)

        if not path.exists():
            raise InstallerError(f"Target does not exist: {info.target}")

        if info.kind == "directory":
            return self.install_directory(path)
        if info.kind == "deb":
            return self.install_deb(path)
        if info.kind == "snap-file":
            return self.install_snap_file(path)
        if info.kind == "flatpakrepo":
            return self.install_flatpak_repo(path)
        if info.kind == "flatpak-file":
            return self.install_flatpak_file(path)
        if info.kind == "desktop":
            return self.import_desktop(path)
        if info.kind == "archive":
            return self.install_archive(path)
        if info.kind in {"appimage", "generic-binary", "installer-or-binary"}:
            if self.trust_installers and path.name.lower().endswith((".run", ".bin", ".sh")):
                return self.run_trusted_installer(path)
            return self.install_portable(path)

        raise InstallerError(
            "Unsupported file type. Supported targets include .deb, .snap, "
            ".flatpak, .flatpakref, .AppImage, .x86_64, .run, .bin, .sh, "
            ".tar.gz/.tar.xz archives, .zip archives, directories, and "
            "apt:/snap:/flatpak: package specs."
        )

    def install_apt_package(self, package: str) -> InstallResult:
        package = package.strip()
        if not package:
            raise InstallerError("apt: target needs a package name, for example apt:vlc")
        self.require_command("apt")
        self.raise_if_deb_installed(package)
        before = self.desktop_snapshot()
        completed = self.runner.run(["apt", "install", "-y", package], sudo=True, capture=True, check=False)
        self.raise_for_install_command_result(completed, package)
        launchers = self.mirror_new_or_package_desktops(before, package)
        if not launchers:
            launchers = self.write_package_fallback_launchers(package)
        result = InstallResult(
            target=f"apt:{package}",
            kind="apt",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would install' if self.dry_run else 'Installed'} apt package {package}",
            launchers=launchers,
            metadata={"manager": "apt", "package": package},
        )
        return self.finalize_install(result)

    def install_deb(self, path: Path) -> InstallResult:
        self.require_command("apt")
        package_name = self.read_deb_field(path, "Package")
        if package_name:
            self.raise_if_deb_installed(package_name)
        before = self.desktop_snapshot()
        completed = self.runner.run(["apt", "install", "-y", str(path.resolve())], sudo=True, capture=True, check=False)
        self.raise_for_install_command_result(completed, package_name or path.name)
        launchers = self.mirror_new_or_package_desktops(before, package_name)
        if not launchers and package_name:
            launchers = self.write_package_fallback_launchers(package_name)
        result = InstallResult(
            target=str(path),
            kind="deb",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would install' if self.dry_run else 'Installed'} Debian package {path.name}",
            launchers=launchers,
            metadata={"manager": "apt", "package": package_name or ""},
        )
        return self.finalize_install(result)

    def install_snap_name(self, snap_name: str) -> InstallResult:
        snap_name = snap_name.strip()
        if not snap_name:
            raise InstallerError("snap: target needs a snap name, for example snap:spotify")
        self.require_command("snap")
        self.raise_if_snap_installed(snap_name)
        before = self.desktop_snapshot()
        completed = self.runner.run(["snap", "install", snap_name], sudo=True, capture=True, check=False)
        self.raise_for_install_command_result(completed, snap_name)
        launchers = self.mirror_new_or_snap_desktops(before, snap_name)
        if not launchers:
            launchers = [
                self.write_launcher(
                    name=snap_name,
                    exec_line=f"snap run {shlex.quote(snap_name)}",
                    launcher_id=f"{APP_ID}-snap-{slugify(snap_name)}",
                    comment=f"Snap app installed by {APP_NAME}",
                )
            ]
        result = InstallResult(
            target=f"snap:{snap_name}",
            kind="snap",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would install' if self.dry_run else 'Installed'} snap {snap_name}",
            launchers=launchers,
            metadata={"manager": "snap", "package": snap_name},
        )
        return self.finalize_install(result)

    def install_snap_file(self, path: Path) -> InstallResult:
        self.require_command("snap")
        snap_hint = slugify(path.stem)
        before = self.desktop_snapshot()
        completed = self.runner.run(["snap", "install", "--dangerous", str(path.resolve())], sudo=True, capture=True, check=False)
        self.raise_for_install_command_result(completed, snap_hint)
        launchers = self.mirror_new_or_snap_desktops(before, snap_hint)
        if not launchers:
            launchers = [
                self.write_launcher(
                    name=snap_hint,
                    exec_line=f"snap run {shlex.quote(snap_hint)}",
                    launcher_id=f"{APP_ID}-snap-{snap_hint}",
                    comment=f"Local snap installed by {APP_NAME}",
                )
            ]
        result = InstallResult(
            target=str(path),
            kind="snap",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would install' if self.dry_run else 'Installed'} local snap {path.name}",
            launchers=launchers,
            metadata={"manager": "snap", "package": snap_hint},
        )
        return self.finalize_install(result)

    def install_flatpak_id(self, app_id: str) -> InstallResult:
        app_id = app_id.strip()
        if not app_id:
            raise InstallerError("flatpak: target needs an app ID, for example flatpak:org.videolan.VLC")
        self.require_command("flatpak")
        self.raise_if_flatpak_installed(app_id, self.flatpak_scope)
        cmd = ["flatpak", "install", "-y"]
        if self.flatpak_scope == "user":
            cmd.append("--user")
        cmd.extend(["flathub", app_id])
        before = self.desktop_snapshot()
        completed = self.runner.run(cmd, capture=True, check=False)
        self.raise_for_install_command_result(completed, app_id)
        launchers = self.mirror_new_or_flatpak_desktops(before, app_id)
        if not launchers:
            launchers = [self.write_flatpak_launcher(app_id)]
        result = InstallResult(
            target=f"flatpak:{app_id}",
            kind="flatpak",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would install' if self.dry_run else 'Installed'} Flatpak {app_id}",
            launchers=launchers,
            metadata={"manager": "flatpak", "app_id": app_id, "scope": self.flatpak_scope},
        )
        return self.finalize_install(result)

    def install_flatpak_file(self, path: Path) -> InstallResult:
        self.require_command("flatpak")
        cmd = ["flatpak", "install", "-y"]
        if self.flatpak_scope == "user":
            cmd.append("--user")
        cmd.append(str(path.resolve()))
        app_id = parse_flatpakref(path)
        before = self.desktop_snapshot()
        completed = self.runner.run(cmd, capture=True, check=False)
        self.raise_for_install_command_result(completed, app_id or path.name)
        launchers = self.mirror_new_or_flatpak_desktops(before, app_id)
        if not launchers and app_id:
            launchers = [self.write_flatpak_launcher(app_id)]
        result = InstallResult(
            target=str(path),
            kind="flatpak",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would install' if self.dry_run else 'Installed'} Flatpak file {path.name}",
            launchers=launchers,
            metadata={"manager": "flatpak", "app_id": app_id or "", "scope": self.flatpak_scope},
        )
        return self.finalize_install(result)

    def install_flatpak_repo(self, path: Path) -> InstallResult:
        self.require_command("flatpak")
        remote_name = slugify(path.stem, "remote")
        cmd = ["flatpak", "remote-add", "--if-not-exists"]
        if self.flatpak_scope == "user":
            cmd.append("--user")
        cmd.extend([remote_name, str(path.resolve())])
        completed = self.runner.run(cmd, capture=True, check=False)
        self.raise_for_install_command_result(completed, remote_name)
        result = InstallResult(
            target=str(path),
            kind="flatpakrepo",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would add' if self.dry_run else 'Added'} Flatpak remote {remote_name}",
            launchers=[],
            metadata={"manager": "flatpak", "remote": remote_name},
        )
        return self.finalize_install(result)

    def install_portable(self, path: Path) -> InstallResult:
        name = friendly_name_from_file(path)
        digest = file_hash(path) if not self.dry_run else path_id(path)
        app_dir = self.paths.apps_dir / f"{slugify(name)}-{digest}"
        target = app_dir / path.name
        launcher_id = f"{APP_ID}-{slugify(name)}-{digest}"
        self.raise_if_managed_target_exists(name, target, launcher_id=launcher_id)
        if self.dry_run:
            print(f"Would copy {path} to {target}")
            launcher = self.preview_launcher(name, target)
            icon = self.find_icon_near(path) or GENERIC_APP_ICON
        else:
            self.paths.ensure()
            app_dir.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(path, target)
            make_executable(target)
            icon = self.find_icon_near(path) or GENERIC_APP_ICON
            launcher = self.write_launcher(
                name=name,
                exec_line=desktop_quote(target),
                icon=icon,
                launcher_id=launcher_id,
                comment=f"Portable app managed by {APP_NAME}",
            )
        result = InstallResult(
            target=str(path),
            kind="portable",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would register' if self.dry_run else 'Registered'} portable app {name}",
            launchers=[launcher],
            managed_path=target,
            metadata={"manager": "portable", "name": name, "icon": icon},
        )
        return self.finalize_install(result)

    def install_directory(self, path: Path) -> InstallResult:
        exe = self.find_best_executable(path, slugify(path.name))
        if not exe:
            raise InstallerError(f"No launchable executable found inside {path}")
        name = friendly_name_from_file(exe)
        icon = self.find_best_icon(path, slugify(name)) or GENERIC_APP_ICON
        launcher_id = f"{APP_ID}-dir-{slugify(name)}-{path_id(path)}"
        self.raise_if_launcher_exists(name, launcher_id)
        launcher = self.write_launcher(
            name=name,
            exec_line=desktop_quote(exe),
            icon=icon,
            launcher_id=launcher_id,
            comment=f"Directory app registered by {APP_NAME}",
        )
        result = InstallResult(
            target=str(path),
            kind="directory",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would register' if self.dry_run else 'Registered'} directory app {name}",
            launchers=[launcher],
            managed_path=path,
            metadata={"manager": "directory", "name": name, "icon": icon},
        )
        return self.finalize_install(result)

    def install_archive(self, path: Path) -> InstallResult:
        name = friendly_name_from_file(path)
        digest = file_hash(path) if not self.dry_run else path_id(path)
        app_dir = self.paths.apps_dir / f"{slugify(name)}-{digest}"
        self.raise_if_managed_target_exists(name, app_dir)
        if not self.dry_run and app_dir.exists() and any(app_dir.iterdir()):
            app_dir = self.available_child_path(app_dir)
        if self.dry_run:
            print(f"Would extract {path} to {app_dir}")
            launcher = self.preview_launcher(name, app_dir)
            result = InstallResult(
                target=str(path),
                kind="archive",
                status="planned",
                message=f"Would register archive app {name}",
                launchers=[launcher],
                managed_path=app_dir,
                metadata={"manager": "archive", "name": name, "icon": GENERIC_APP_ICON},
            )
            return self.finalize_install(result)

        self.paths.ensure()
        app_dir.mkdir(parents=True, exist_ok=True)
        self.extract_archive(path, app_dir)

        desktop_files = sorted(app_dir.rglob("*.desktop"))
        desktop_values = parse_desktop_file(desktop_files[0]) if desktop_files else {}
        detected_name = desktop_values.get("Name") or name
        icon = self.resolve_icon(desktop_values.get("Icon"), app_dir) or self.find_best_icon(app_dir, slugify(detected_name)) or GENERIC_APP_ICON
        exe = self.find_best_executable(app_dir, slugify(detected_name))
        if not exe:
            raise InstallerError(
                f"Extracted {path.name}, but no launchable executable was found in {app_dir}"
            )
        make_executable(exe)
        launcher_id = f"{APP_ID}-{slugify(detected_name)}-{digest}"
        self.raise_if_launcher_exists(detected_name, launcher_id)
        launcher = self.write_launcher(
            name=detected_name,
            exec_line=desktop_quote(exe),
            icon=icon,
            launcher_id=launcher_id,
            comment=f"Archive app managed by {APP_NAME}",
        )
        result = InstallResult(
            target=str(path),
            kind="archive",
            status="planned" if self.dry_run else "installed",
            message=f"Extracted and registered archive app {detected_name}",
            launchers=[launcher],
            managed_path=app_dir,
            metadata={"manager": "archive", "name": detected_name, "icon": icon},
        )
        return self.finalize_install(result)

    def import_desktop(self, path: Path) -> InstallResult:
        data = parse_desktop_file(path)
        name = data.get("Name") or friendly_name_from_file(path)
        launcher_id = f"{APP_ID}-imported-{slugify(name)}-{path_id(path)}"
        self.raise_if_launcher_exists(name, launcher_id)
        launcher = self.copy_desktop_launcher(path, launcher_id, write_menu=True)
        result = InstallResult(
            target=str(path),
            kind="desktop",
            status="planned" if self.dry_run else "installed",
            message=f"{'Would import' if self.dry_run else 'Imported'} launcher {name}",
            launchers=[launcher],
            metadata={"manager": "desktop", "name": name, "icon": data.get("Icon", "")},
        )
        return self.finalize_install(result)

    def run_trusted_installer(self, path: Path) -> InstallResult:
        print("Trusted installer mode is enabled; executing the file you provided.")
        command = [str(path.resolve())]
        if self.dry_run:
            print(f"Would execute trusted installer {path}")
        else:
            if not self.trusted_installers_confirmed:
                self.confirm_trusted_installer_cli(path)
            self.write_trusted_installer_audit(path, command, "started")
            make_executable(path)
        try:
            self.runner.run(command)
        except Exception as exc:
            if not self.dry_run:
                self.write_trusted_installer_audit(path, command, "failed", error=str(exc))
            raise
        if not self.dry_run:
            self.write_trusted_installer_audit(path, command, "completed")
        message = f"Would execute installer {path.name}" if self.dry_run else f"Executed installer {path.name}"
        result = InstallResult(
            target=str(path),
            kind="trusted-installer",
            status="planned" if self.dry_run else "installed",
            message=message,
            launchers=[],
            metadata={"manager": "trusted-installer", "name": path.name},
        )
        return self.finalize_install(result)

    def confirm_trusted_installer_cli(self, path: Path) -> None:
        if not sys.stdin.isatty():
            raise InstallerError(
                "Trusted installer scripts need confirmation. Run this command in a terminal, "
                "or add --yes only if you already trust the installer."
            )
        print()
        print("Trusted installer scripts can change files outside App Manager.")
        print("Only continue if you trust where this file came from.")
        print(f"File: {trusted_installer_summary(str(path))}")
        answer = input("Type RUN to execute this installer: ").strip()
        if answer != "RUN":
            raise InstallerError("Trusted installer cancelled.")

    def trusted_installer_audit_path(self) -> Path:
        state_home = os.environ.get("XDG_STATE_HOME")
        base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
        return base / APP_ID / "trusted-installers.log"

    def write_trusted_installer_audit(
        self,
        path: Path,
        command: list[str],
        status: str,
        *,
        error: str | None = None,
    ) -> None:
        try:
            digest = file_hash(path, length=64)
        except OSError:
            digest = ""
        record: dict[str, object] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "user": os.environ.get("USER") or os.environ.get("LOGNAME") or "",
            "path": str(path.resolve()),
            "sha256": digest,
            "command": command,
            "status": status,
            "sandbox": "none",
        }
        if error:
            record["error"] = error
        try:
            append_private_jsonl(self.trusted_installer_audit_path(), record)
        except OSError as exc:
            if self.verbose:
                print(f"Warning: could not write trusted-installer audit log: {exc}", file=sys.stderr)

    def finalize_install(self, result: InstallResult) -> InstallResult:
        self.verify_install_result(result)
        self.write_receipt(result)
        self.refresh_desktop_caches(result)
        return result

    def verify_install_result(self, result: InstallResult) -> None:
        if self.dry_run:
            return
        metadata = result.metadata
        if result.kind in {"apt", "deb"}:
            package = metadata.get("package", "").strip()
            if package and shutil.which("dpkg-query") and not self.deb_package_installed(package):
                raise InstallerError(
                    f"Install did not finish: apt package {package} is not installed."
                )
        elif result.kind == "snap":
            package = metadata.get("package", "").strip()
            if package and shutil.which("snap") and not self.snap_installed(package):
                raise InstallerError(
                    f"Install did not finish: snap {package} is not installed."
                )
        elif result.kind == "flatpak":
            app_id = metadata.get("app_id", "").strip()
            scope = metadata.get("scope", self.flatpak_scope).strip() or self.flatpak_scope
            if app_id and shutil.which("flatpak") and not self.flatpak_app_installed(app_id, scope):
                raise InstallerError(
                    f"Install did not finish: Flatpak {app_id} is not installed."
                )

        if result.managed_path and not Path(result.managed_path).expanduser().exists():
            raise InstallerError(
                f"Install did not finish: managed app file was not created at {result.managed_path}."
            )
        for launcher in result.launchers:
            if not Path(launcher).expanduser().exists():
                raise InstallerError(
                    f"Install did not finish: launcher was not created at {launcher}."
                )
            menu_launcher = self.menu_counterpart_for_launcher(Path(launcher).expanduser())
            if menu_launcher and not menu_launcher.exists():
                raise InstallerError(
                    f"Install did not finish: start menu entry was not created at {menu_launcher}."
                )

    def menu_counterpart_for_launcher(self, launcher: Path) -> Path | None:
        try:
            if launcher.parent.resolve() == self.paths.launchers_dir.resolve():
                return self.paths.menu_dir / launcher.name
        except OSError:
            if launcher.parent == self.paths.launchers_dir:
                return self.paths.menu_dir / launcher.name
        return None

    def deb_package_installed(self, package: str) -> bool:
        if not package or not shutil.which("dpkg-query"):
            return False
        try:
            completed = subprocess.run(
                ["dpkg-query", "-W", "-f=${Status}", package],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False
        return completed.returncode == 0 and "install ok installed" in completed.stdout

    def snap_installed(self, snap_name: str) -> bool:
        if not snap_name or not shutil.which("snap"):
            return False
        try:
            completed = subprocess.run(
                ["snap", "list", snap_name],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False
        return completed.returncode == 0

    def flatpak_app_installed(self, app_id: str, scope: str) -> bool:
        if not app_id or not shutil.which("flatpak"):
            return False
        cmd = ["flatpak", "info"]
        cmd.extend(self.flatpak_scope_args(scope))
        cmd.append(app_id)
        try:
            completed = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False
        return completed.returncode == 0

    def remove_native_app(self, app: ManagedApp) -> None:
        if not app.remove_target:
            raise InstallerError(f"Removal is not supported for {app.name}.")
        if app.kind in {"apt", "deb"}:
            self.require_command("apt")
            apt = shlex.quote(shutil.which("apt") or "apt")
            target = shlex.quote(app.remove_target)
            script = textwrap.dedent(
                f"""\
                set +e
                {apt} remove -y {target}
                __app_manager_remove_rc=$?
                if [ "$__app_manager_remove_rc" -eq 0 ]; then
                    {apt} autoremove -y
                    __app_manager_autoremove_rc=$?
                    if [ "$__app_manager_autoremove_rc" -ne 0 ]; then
                        __app_manager_remove_rc="$__app_manager_autoremove_rc"
                    fi
                fi
                exit "$__app_manager_remove_rc"
                """
            )
            completed = self.runner.run_admin_shell(script, capture=True, check=False)
            self.raise_for_remove_command_result(completed, app.remove_target)
            if not self.dry_run and self.deb_package_installed(app.remove_target):
                raise InstallerError(f"{app.name} still appears to be installed after APT removal.")
            return
        if app.kind == "snap":
            self.require_command("snap")
            completed = self.runner.run(
                ["snap", "remove", app.remove_target],
                sudo=True,
                capture=True,
                check=False,
            )
            self.raise_for_remove_command_result(completed, app.remove_target)
            if not self.dry_run and self.snap_installed(app.remove_target):
                raise InstallerError(f"{app.name} still appears to be installed after Snap removal.")
            return
        if app.kind == "flatpak":
            self.require_command("flatpak")
            cmd = ["flatpak", "uninstall", "-y"]
            cmd.extend(self.flatpak_scope_args(app.scope))
            cmd.append(app.remove_target)
            completed = self.runner.run(cmd, capture=True, check=False)
            self.raise_for_remove_command_result(completed, app.remove_target)
            if not self.dry_run and self.flatpak_app_installed(app.remove_target, app.scope):
                raise InstallerError(f"{app.name} still appears to be installed after Flatpak removal.")
            return
        raise InstallerError(f"Removal is not supported for {app.name}.")

    def refresh_desktop_caches(self, result: InstallResult) -> None:
        if self.dry_run or (not result.launchers and result.kind not in {"apt", "deb", "snap", "flatpak"}):
            return
        self.refresh_desktop_caches_for_user_menu()

    def refresh_desktop_caches_for_user_menu(self) -> None:
        if self.dry_run:
            return
        if self.paths.menu_dir != DEFAULT_MENU_DIR:
            return
        commands: list[list[str]] = []
        if shutil.which("update-desktop-database"):
            commands.append(["update-desktop-database", str(self.paths.menu_dir)])
        if shutil.which("gtk-update-icon-cache") and self.paths.icons_dir == Path.home() / ".local" / "share" / "icons" / "hicolor":
            commands.append(["gtk-update-icon-cache", "-q", "-t", "-f", str(self.paths.icons_dir)])
        for command in ("kbuildsycoca6", "kbuildsycoca5"):
            command_path = shutil.which(command)
            if command_path:
                commands.append([command_path])
                break
        for command in commands:
            try:
                subprocess.run(command, text=True, capture_output=True, check=False, timeout=COMMAND_SCAN_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                continue

    def require_command(self, command: str) -> None:
        if shutil.which(command):
            return
        if self.dry_run:
            print(f"Would require command: {command}")
            return
        hints = {
            "flatpak": "sudo apt install flatpak",
            "snap": "sudo apt install snapd",
            "apt": "apt is required on Ubuntu-based systems.",
            "dpkg-deb": "sudo apt install dpkg-dev",
        }
        raise InstallerError(f"Required command not found: {command}. {hints.get(command, '')}".strip())

    def raise_if_managed_target_exists(self, name: str, target: Path, *, launcher_id: str | None = None) -> None:
        if self.dry_run:
            return
        if target.is_dir() and not any(target.iterdir()):
            return
        if (target.exists() or target.is_symlink()) and self.managed_target_registered(target, launcher_id):
            raise AppAlreadyInstalled(f"{name} is already installed.")

    def raise_if_launcher_exists(self, name: str, launcher_id: str) -> None:
        if self.dry_run:
            return
        launcher = self.paths.launchers_dir / f"{slugify(launcher_id)}.desktop"
        menu_launcher = self.paths.menu_dir / launcher.name
        if launcher.exists() or menu_launcher.exists():
            raise AppAlreadyInstalled(f"{name} is already installed.")

    def managed_target_registered(self, target: Path, launcher_id: str | None = None) -> bool:
        target_text = str(target.expanduser().resolve())
        launcher_name = f"{slugify(launcher_id)}.desktop" if launcher_id else ""
        if launcher_name:
            for launcher in (self.paths.launchers_dir / launcher_name, self.paths.menu_dir / launcher_name):
                if launcher.exists() or launcher.is_symlink():
                    return True
        for receipt in self.read_receipts():
            managed_path = receipt.get("managed_path")
            if isinstance(managed_path, str):
                managed = Path(managed_path).expanduser().resolve()
                if target_text == str(managed) or target_text.startswith(str(managed) + os.sep):
                    return True
                if str(managed).startswith(target_text + os.sep):
                    return True
            launchers = receipt.get("launchers")
            if launcher_name and isinstance(launchers, list):
                if any(Path(str(launcher)).name == launcher_name for launcher in launchers):
                    return True
        return False

    def raise_for_install_command_result(self, completed: subprocess.CompletedProcess[str], app_name: str) -> None:
        output = self.completed_output(completed)
        if self.output_says_already_installed(output, app_name):
            raise AppAlreadyInstalled(f"{app_name} is already installed.")
        if completed.returncode != 0:
            detail = output.strip() or f"exit code {completed.returncode}"
            raise InstallerError(f"Command failed: {detail}")

    def raise_for_remove_command_result(self, completed: subprocess.CompletedProcess[str], app_name: str) -> None:
        output = self.completed_output(completed)
        if completed.returncode == 0 or self.output_says_not_installed(output, app_name):
            return
        detail = output.strip() or f"exit code {completed.returncode}"
        raise InstallerError(f"Command failed: {detail}")

    def completed_output(self, completed: subprocess.CompletedProcess[str]) -> str:
        return "\n".join(part for part in (completed.stdout or "", completed.stderr or "") if part).strip()

    def output_says_already_installed(self, output: str, app_name: str) -> bool:
        if not output or not app_name:
            return False
        lowered = output.lower()
        app = app_name.lower()
        phrases = (
            "already installed",
            "already the newest version",
            "is already newest",
        )
        for line in lowered.splitlines():
            if app in line and any(phrase in line for phrase in phrases):
                return True
        return "nothing to do" in lowered and app in lowered and "installing " + app not in lowered

    def output_says_not_installed(self, output: str, app_name: str) -> bool:
        if not output:
            return False
        lowered = output.lower()
        app = app_name.lower()
        phrases = (
            "is not installed",
            "not installed",
            "not currently installed",
            "isn't installed",
            "unable to locate package",
            "no such package",
            "not found",
            "not installed.",
        )
        if app and any(app in line and any(phrase in line for phrase in phrases) for line in lowered.splitlines()):
            return True
        return "not installed" in lowered or "unable to locate package" in lowered

    def raise_if_deb_installed(self, package: str) -> None:
        if self.dry_run or not package or not shutil.which("dpkg-query"):
            return
        completed = self.runner.run(
            ["dpkg-query", "-W", "-f=${Status}", package],
            capture=True,
            check=False,
        )
        if completed.returncode == 0 and "install ok installed" in completed.stdout:
            raise AppAlreadyInstalled(f"{package} is already installed.")

    def raise_if_snap_installed(self, snap_name: str) -> None:
        if self.dry_run or not snap_name:
            return
        completed = self.runner.run(["snap", "list", snap_name], capture=True, check=False)
        if completed.returncode == 0:
            raise AppAlreadyInstalled(f"{snap_name} is already installed.")

    def raise_if_flatpak_installed(self, app_id: str, scope: str) -> None:
        if self.dry_run or not app_id:
            return
        cmd = ["flatpak", "info"]
        cmd.extend(self.flatpak_scope_args(scope))
        cmd.append(app_id)
        completed = self.runner.run(cmd, capture=True, check=False)
        if completed.returncode == 0:
            raise AppAlreadyInstalled(f"{app_id} is already installed.")

    def read_deb_field(self, path: Path, field: str) -> str | None:
        if not shutil.which("dpkg-deb") or self.dry_run:
            return None
        completed = self.runner.run(
            ["dpkg-deb", "-f", str(path.resolve()), field],
            capture=True,
            check=False,
        )
        if completed.returncode == 0:
            value = completed.stdout.strip()
            return value or None
        return None

    def desktop_snapshot(self) -> set[Path]:
        roots = self.desktop_roots()
        found: set[Path] = set()
        for root in roots:
            found.update(self.desktop_files_under(root))
        return found

    def desktop_files_under(self, root: Path) -> set[Path]:
        found: set[Path] = set()
        if not root.exists():
            return found
        max_depth = 5 if root == Path("/opt") else 8
        try:
            root_resolved = root.resolve()
        except OSError:
            root_resolved = root
        for current, dirnames, filenames in os.walk(root):
            current_path = Path(current)
            try:
                depth = len(current_path.resolve().relative_to(root_resolved).parts)
            except (OSError, ValueError):
                depth = 0
            if depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = [
                    dirname
                    for dirname in dirnames
                    if not dirname.startswith(".")
                    and dirname not in {"__pycache__", "node_modules", "cache", "Cache", "tmp", "temp"}
                ]
            for filename in filenames:
                if filename.endswith(".desktop"):
                    candidate = current_path / filename
                    if candidate.is_file():
                        found.add(candidate)
        return found

    def desktop_roots(self) -> list[Path]:
        xdg_data_home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "applications"
        xdg_data_dirs = [
            Path(value) / "applications"
            for value in os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")
            if value
        ]
        roots = [
            xdg_data_home,
            *xdg_data_dirs,
            Path("/usr/share/applications"),
            Path("/usr/share/applications/kde4"),
            Path("/usr/local/share/applications"),
            Path("/opt"),
            self.paths.menu_dir,
            DEFAULT_MENU_DIR,
            Path("/var/lib/snapd/desktop/applications"),
            *self.flatpak_desktop_roots(),
        ]
        unique: list[Path] = []
        seen: set[Path] = set()
        for root in roots:
            if root not in seen:
                unique.append(root)
                seen.add(root)
        return unique

    def flatpak_installations(self) -> list[FlatpakInstallation]:
        xdg_data_home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
        installations = [
            FlatpakInstallation("user", xdg_data_home / "flatpak", "Flatpak (user)", ("--user",)),
            FlatpakInstallation("system", Path("/var/lib/flatpak"), "Flatpak (system)", ("--system",)),
        ]
        installations.extend(self.configured_flatpak_installations())
        unique: list[FlatpakInstallation] = []
        seen: set[tuple[str, Path]] = set()
        for installation in installations:
            try:
                root = installation.root.expanduser()
            except RuntimeError:
                root = installation.root
            key = (installation.scope, root)
            if key in seen:
                continue
            unique.append(dataclasses.replace(installation, root=root))
            seen.add(key)
        return unique

    def configured_flatpak_installations(self) -> list[FlatpakInstallation]:
        configs: list[FlatpakInstallation] = []
        config_dirs = [
            Path("/etc/flatpak/installations.d"),
            Path("/usr/local/etc/flatpak/installations.d"),
            Path.home() / ".local" / "share" / "flatpak" / "installations.d",
        ]
        for config_dir in config_dirs:
            if not config_dir.exists():
                continue
            for config_path in sorted(config_dir.glob("*.conf")):
                parser = configparser.ConfigParser(interpolation=None)
                try:
                    parser.read(config_path, encoding="utf-8")
                except (configparser.Error, OSError):
                    continue
                for section in parser.sections():
                    if not section.lower().startswith("installation"):
                        continue
                    path_text = parser.get(section, "Path", fallback="").strip()
                    if not path_text:
                        continue
                    name = self.flatpak_installation_name_from_section(section) or Path(path_text).name
                    if name in {"user", "system"}:
                        continue
                    configs.append(
                        FlatpakInstallation(
                            f"installation:{name}",
                            Path(path_text).expanduser(),
                            f"Flatpak ({name})",
                            (f"--installation={name}",),
                        )
                    )
        return configs

    def flatpak_installation_name_from_section(self, section: str) -> str:
        match = re.search(r'"([^"]+)"', section)
        if match:
            return match.group(1)
        parts = section.split(None, 1)
        return parts[1].strip() if len(parts) > 1 else ""

    def flatpak_scope_args(self, scope: str) -> list[str]:
        if scope == "user":
            return ["--user"]
        if scope.startswith("installation:"):
            name = scope.split(":", 1)[1]
            return [f"--installation={name}"] if name else ["--system"]
        return ["--system"]

    def flatpak_scope_label(self, scope: str) -> str:
        if scope == "user":
            return "Flatpak (user)"
        if scope.startswith("installation:"):
            name = scope.split(":", 1)[1]
            return f"Flatpak ({name})" if name else "Flatpak"
        return "Flatpak (system)"

    def flatpak_desktop_roots(self) -> list[Path]:
        roots: list[Path] = []
        for installation in self.flatpak_installations():
            roots.extend(self.flatpak_desktop_roots_for_installation(installation.root))
        unique: list[Path] = []
        seen: set[Path] = set()
        for root in roots:
            if root in seen:
                continue
            unique.append(root)
            seen.add(root)
        return unique

    def flatpak_desktop_roots_for_installation(self, root: Path) -> list[Path]:
        roots = [root / "exports" / "share" / "applications"]
        app_root = root / "app"
        if app_root.exists():
            patterns = (
                "*/*/*/active/export/share/applications",
                "*/*/*/active/files/share/applications",
                "*/current/active/export/share/applications",
                "*/current/active/files/share/applications",
            )
            for pattern in patterns:
                roots.extend(path for path in app_root.glob(pattern) if path.is_dir())
        return roots

    def mirror_new_or_package_desktops(self, before: set[Path], package_name: str | None) -> list[Path]:
        launchers = self.mirror_new_desktops(before)
        if launchers or not package_name or self.dry_run:
            return launchers
        completed = self.runner.run(["dpkg", "-L", package_name], capture=True, check=False)
        if completed.returncode != 0:
            return launchers
        for line in completed.stdout.splitlines():
            if line.endswith(".desktop"):
                desktop = Path(line)
                if desktop.exists():
                    launchers.append(
                        self.copy_desktop_launcher(
                            desktop,
                            f"{APP_ID}-deb-{slugify(package_name)}-{slugify(desktop.stem)}",
                        )
                    )
        return launchers

    def write_package_fallback_launchers(self, package_name: str) -> list[Path]:
        if self.dry_run or not package_name:
            return []
        executable = self.package_executable(package_name)
        if not executable:
            return []
        name = friendly_name_from_file(Path(package_name))
        launcher = self.write_launcher(
            name=name,
            exec_line=shlex.quote(executable),
            icon=package_name,
            launcher_id=f"{APP_ID}-package-{slugify(package_name)}-{path_id(Path(executable))}",
            comment=f"Package app installed by {APP_NAME}",
        )
        return [launcher]

    def package_executable(self, package_name: str) -> str | None:
        candidates = [
            package_name,
            package_name.removesuffix("-stable"),
            package_name.removesuffix("-desktop"),
            package_name.removesuffix("-app"),
        ]
        if package_name.startswith("google-chrome"):
            candidates.append("google-chrome")
        for candidate in dict.fromkeys(candidates):
            if not candidate:
                continue
            command_path = shutil.which(candidate)
            if command_path:
                return command_path
        if not shutil.which("dpkg"):
            return None
        completed = self.runner.run(["dpkg", "-L", package_name], capture=True, check=False)
        if completed.returncode != 0:
            return None
        executables: list[str] = []
        for line in completed.stdout.splitlines():
            path = Path(line)
            if not str(path).startswith(("/usr/bin/", "/usr/local/bin/")):
                continue
            if path.name.startswith(".") or path.name.endswith(("-config", "-config-tool")):
                continue
            if path.exists() and os.access(path, os.X_OK):
                executables.append(str(path))
        if not executables:
            return None
        package_slug = slugify(package_name)
        executables.sort(key=lambda value: (package_slug not in Path(value).name, len(Path(value).name)))
        return executables[0]

    def mirror_new_or_snap_desktops(self, before: set[Path], snap_name: str | None) -> list[Path]:
        launchers = self.mirror_new_desktops(before)
        if launchers or not snap_name or self.dry_run:
            return launchers
        snap_root = Path("/var/lib/snapd/desktop/applications")
        for desktop in sorted(snap_root.glob(f"*{slugify(snap_name)}*.desktop")):
            launchers.append(self.copy_desktop_launcher(desktop, f"{APP_ID}-snap-{slugify(desktop.stem)}"))
        return launchers

    def mirror_new_or_flatpak_desktops(self, before: set[Path], app_id: str | None) -> list[Path]:
        launchers = self.mirror_new_desktops(before)
        if launchers or not app_id or self.dry_run:
            return launchers
        for root in self.flatpak_desktop_roots():
            desktop = root / f"{app_id}.desktop"
            if desktop.exists():
                launchers.append(self.copy_desktop_launcher(desktop, f"{APP_ID}-flatpak-{slugify(app_id)}"))
        return launchers

    def mirror_new_desktops(self, before: set[Path]) -> list[Path]:
        if self.dry_run:
            return []
        after = self.desktop_snapshot()
        new_desktops = sorted(after - before)
        launchers: list[Path] = []
        for desktop in new_desktops:
            launchers.append(self.copy_desktop_launcher(desktop, f"{APP_ID}-mirrored-{slugify(desktop.stem)}"))
        return launchers

    def copy_desktop_launcher(self, source: Path, launcher_id: str, *, write_menu: bool = True) -> Path:
        launcher_name = f"{slugify(launcher_id)}.desktop"
        if self.dry_run:
            print(f"Would mirror launcher {source} into {self.paths.launchers_dir / launcher_name}")
            if write_menu:
                print(f"Would create start menu entry {self.paths.menu_dir / launcher_name}")
            return self.paths.launchers_dir / launcher_name

        self.paths.ensure()
        target = self.paths.launchers_dir / launcher_name
        menu_target = self.paths.menu_dir / launcher_name
        content = self.prepare_desktop_content(
            source.read_text(encoding="utf-8", errors="replace"),
            launcher_id,
        )
        if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != content:
            atomic_write_text(target, content)
        make_executable(target)
        if write_menu:
            if not menu_target.exists() or menu_target.read_text(encoding="utf-8", errors="replace") != content:
                atomic_write_text(menu_target, content)
            make_executable(menu_target)
        return target

    def prepare_desktop_content(self, content: str, launcher_id: str) -> str:
        lines = content.rstrip().splitlines()
        icon_index: int | None = None
        has_app_manager_marker = False
        sanitized: list[str] = []
        hidden_keys = {"Hidden", "NoDisplay", "OnlyShowIn", "NotShowIn", "TryExec"}
        for index, line in enumerate(lines):
            key = line.split("=", 1)[0].strip() if "=" in line else ""
            if key in hidden_keys:
                continue
            sanitized.append(line)
            sanitized_index = len(sanitized) - 1
            if line.startswith("Icon="):
                icon_index = sanitized_index
            elif line.startswith("X-AppManager="):
                has_app_manager_marker = True
        lines = sanitized
        if icon_index is None:
            lines.append(f"Icon={self.write_generated_icon(launcher_id, launcher_id)}")
        else:
            icon_value = lines[icon_index].split("=", 1)[1].strip()
            lines[icon_index] = f"Icon={self.prepare_launcher_icon(icon_value, launcher_id)}"
        if not any(line.startswith("Categories=") for line in lines):
            lines.append("Categories=Utility;")
        if not has_app_manager_marker:
            lines.append("X-AppManager=true")
        return "\n".join(lines) + "\n"

    def prepare_launcher_icon(self, icon: str | None, launcher_id: str) -> str:
        icon_value = (icon or GENERIC_APP_ICON).strip() or GENERIC_APP_ICON
        icon_path = resolve_icon_path(icon_value)
        if not icon_path or icon_value == GENERIC_APP_ICON:
            return self.write_generated_icon(icon_value if icon_value != GENERIC_APP_ICON else launcher_id, launcher_id)
        suffix = icon_path.suffix.lower()
        if suffix not in ICON_SUFFIXES:
            return icon_value
        icon_name = slugify(launcher_id)
        icon_subdir = "scalable/apps" if suffix == ".svg" else "256x256/apps"
        target_dir = self.paths.icons_dir / icon_subdir
        target = target_dir / f"{icon_name}{suffix}"
        if self.dry_run:
            print(f"Would install icon {icon_path} to {target}")
            return icon_name
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(icon_path, target)
            return icon_name
        except OSError:
            managed_target = self.managed_icon_path(icon_name, suffix)
            managed_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(icon_path, managed_target)
            return str(managed_target)

    def write_generated_icon(self, label: str, launcher_id: str) -> str:
        icon_name = slugify(launcher_id)
        target_dir = self.paths.icons_dir / "scalable" / "apps"
        target = target_dir / f"{icon_name}.svg"
        if self.dry_run:
            print(f"Would generate icon {target}")
            return icon_name
        initials = self.icon_initials(label)
        svg = textwrap.dedent(
            f"""\
            <svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">
              <rect width="128" height="128" rx="28" fill="#f97316"/>
              <rect x="14" y="14" width="100" height="100" rx="22" fill="#fb923c"/>
              <text x="64" y="78" text-anchor="middle" font-family="Noto Sans, DejaVu Sans, sans-serif" font-size="44" font-weight="700" fill="#ffffff">{initials}</text>
            </svg>
            """
        )
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, svg)
            return icon_name
        except OSError:
            managed_target = self.managed_icon_path(icon_name, ".svg")
            managed_target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(managed_target, svg)
            return str(managed_target)

    def managed_icon_path(self, icon_name: str, suffix: str) -> Path:
        return self.paths.metadata_dir / "icons" / f"{icon_name}{suffix}"

    def icon_initials(self, label: str) -> str:
        words = re.findall(r"[A-Za-z0-9]+", label)
        if not words:
            return "A"
        if len(words) == 1:
            return words[0][:2].upper()
        return "".join(word[0] for word in words[:2]).upper()

    def write_flatpak_launcher(self, app_id: str) -> Path:
        return self.write_launcher(
            name=app_id.split(".")[-1],
            exec_line=f"flatpak run {shlex.quote(app_id)}",
            icon=GENERIC_APP_ICON,
            launcher_id=f"{APP_ID}-flatpak-{slugify(app_id)}",
            comment=f"Flatpak app installed by {APP_NAME}",
        )

    def write_launcher(
        self,
        *,
        name: str,
        exec_line: str,
        launcher_id: str,
        icon: str | None = None,
        terminal: bool = False,
        comment: str | None = None,
    ) -> Path:
        launcher_name = f"{slugify(launcher_id)}.desktop"
        if self.dry_run:
            print(f"Would write launcher {launcher_name}: {exec_line}")
            return self.paths.launchers_dir / launcher_name

        self.paths.ensure()
        icon_name = self.prepare_launcher_icon(icon or name, launcher_id)
        lines = [
            "[Desktop Entry]",
            "Type=Application",
            f"Name={desktop_entry_value(name)}",
            f"Exec={desktop_entry_value(exec_line)}",
            f"Terminal={'true' if terminal else 'false'}",
            "Categories=Utility;",
            f"X-AppManager=true",
        ]
        if comment:
            lines.insert(4, f"Comment={desktop_entry_value(comment)}")
        lines.insert(4, f"Icon={desktop_entry_value(icon_name)}")
        content = "\n".join(lines) + "\n"
        launcher_path = self.paths.launchers_dir / launcher_name
        menu_path = self.paths.menu_dir / launcher_name
        atomic_write_text(launcher_path, content)
        atomic_write_text(menu_path, content)
        make_executable(launcher_path)
        make_executable(menu_path)
        return launcher_path

    def preview_launcher(self, name: str, target: Path) -> Path:
        launcher = self.paths.launchers_dir / f"{APP_ID}-{slugify(name)}-{path_id(target)}.desktop"
        print(f"Would create launcher {launcher}")
        return launcher

    def write_receipt(self, result: InstallResult) -> None:
        if self.dry_run:
            return
        self.paths.ensure()
        receipt_id = f"{int(time.time())}-{slugify(result.kind)}-{path_id(Path(result.target))}"
        receipt = {
            "target": result.target,
            "kind": result.kind,
            "status": result.status,
            "message": result.message,
            "launchers": [str(path) for path in result.launchers],
            "managed_path": str(result.managed_path) if result.managed_path else None,
            "metadata": result.metadata,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        receipt_path = self.paths.receipts_dir / f"{receipt_id}.json"
        atomic_write_text(receipt_path, json.dumps(receipt, indent=2, sort_keys=True) + "\n")

    def read_receipts(self) -> list[dict[str, object]]:
        receipts: list[dict[str, object]] = []
        receipt_dirs = [self.paths.receipts_dir]
        old_receipts = self.paths.root / "receipts"
        if old_receipts != self.paths.receipts_dir:
            receipt_dirs.append(old_receipts)
        for legacy_root in LEGACY_ROOTS:
            legacy_receipts = legacy_root / "receipts"
            if legacy_receipts != self.paths.receipts_dir:
                receipt_dirs.append(legacy_receipts)
        for receipt_dir in receipt_dirs:
            if not receipt_dir.exists():
                continue
            for receipt_path in sorted(receipt_dir.glob("*.json")):
                try:
                    data = json.loads(receipt_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                data["_receipt_path"] = str(receipt_path)
                data["_receipt_id"] = receipt_path.stem
                receipts.append(data)
        return receipts

    def app_scan_cache_path(self) -> Path:
        return self.paths.metadata_dir / "app-scan-cache.json"

    def write_app_scan_cache(self, apps: list[ManagedApp]) -> None:
        if self.dry_run:
            return
        try:
            self.paths.metadata_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": APP_SCAN_CACHE_VERSION,
                "created_at": time.time(),
                "apps": [self.managed_app_to_cache(app) for app in apps],
            }
            atomic_write_text(self.app_scan_cache_path(), json.dumps(payload, indent=2, sort_keys=True) + "\n")
        except OSError:
            return

    def read_app_scan_cache(self, *, max_age_seconds: int = APP_SCAN_CACHE_MAX_AGE_SECONDS) -> list[ManagedApp]:
        cache_path = self.app_scan_cache_path()
        try:
            if max_age_seconds > 0 and time.time() - cache_path.stat().st_mtime > max_age_seconds:
                return []
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(payload, dict) or payload.get("version") != APP_SCAN_CACHE_VERSION:
            return []
        cached_apps = payload.get("apps")
        if not isinstance(cached_apps, list):
            return []
        apps: list[ManagedApp] = []
        for item in cached_apps:
            app = self.managed_app_from_cache(item)
            if app:
                apps.append(app)
        return apps

    def managed_app_to_cache(self, app: ManagedApp) -> dict[str, object]:
        return {
            "app_id": app.app_id,
            "name": app.name,
            "kind": app.kind,
            "source": app.source,
            "removable": app.removable,
            "remove_target": app.remove_target,
            "desktop_path": str(app.desktop_path) if app.desktop_path else None,
            "receipt_path": str(app.receipt_path) if app.receipt_path else None,
            "scope": app.scope,
            "protected": app.protected,
            "protected_reason": app.protected_reason,
            "icon": app.icon,
            "helper": app.helper,
            "related_names": list(app.related_names),
            "related_desktop_paths": [str(path) for path in app.related_desktop_paths],
            "update_available": app.update_available,
        }

    def managed_app_from_cache(self, item: object) -> ManagedApp | None:
        if not isinstance(item, dict):
            return None
        try:
            app_id = str(item.get("app_id") or "")
            name = str(item.get("name") or "")
            kind = str(item.get("kind") or "")
            source = str(item.get("source") or "")
            remove_target = str(item.get("remove_target") or "")
        except (TypeError, ValueError):
            return None
        if not app_id or not name or not kind:
            return None
        desktop_path = item.get("desktop_path")
        receipt_path = item.get("receipt_path")
        related_names = item.get("related_names")
        related_desktop_paths = item.get("related_desktop_paths")
        return ManagedApp(
            app_id=app_id,
            name=name,
            kind=kind,
            source=source,
            removable=bool(item.get("removable", True)),
            remove_target=remove_target,
            desktop_path=Path(str(desktop_path)).expanduser() if desktop_path else None,
            receipt_path=Path(str(receipt_path)).expanduser() if receipt_path else None,
            scope=str(item.get("scope") or "system"),
            protected=bool(item.get("protected", False)),
            protected_reason=str(item.get("protected_reason") or ""),
            icon=str(item.get("icon") or ""),
            helper=bool(item.get("helper", False)),
            related_names=tuple(str(name) for name in related_names) if isinstance(related_names, list) else (),
            related_desktop_paths=tuple(Path(str(path)).expanduser() for path in related_desktop_paths)
            if isinstance(related_desktop_paths, list)
            else (),
            update_available=bool(item.get("update_available", False)),
        )

    def remove_receipt(self, receipt_path: Path) -> str:
        if not receipt_path.exists():
            raise InstallerError(f"Install record does not exist: {receipt_path}")
        try:
            data = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InstallerError(f"Could not read install record: {receipt_path}") from exc

        kind = str(data.get("kind") or "")
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        name = str(metadata.get("name") or metadata.get("package") or metadata.get("app_id") or data.get("target") or receipt_path.stem)

        remove_target = str(metadata.get("package") or metadata.get("app_id") or "").strip()
        if kind in {"apt", "deb"} and not remove_target:
            target_path = Path(str(data.get("target") or "")).expanduser()
            if target_path.suffix.lower() == ".deb" and target_path.exists():
                remove_target = self.read_deb_field(target_path, "Package") or ""
        if kind in {"apt", "deb", "snap", "flatpak"} and remove_target:
            native_app = ManagedApp(
                app_id=f"{kind}:{remove_target}",
                name=name,
                kind=kind,
                source="App Manager",
                removable=True,
                remove_target=remove_target,
                receipt_path=receipt_path,
                scope=str(metadata.get("scope") or "user"),
                icon=str(metadata.get("icon") or ""),
            )
            self.remove_native_app(native_app)
            self.remove_frontend_launchers_for_app(native_app)

        for launcher in data.get("launchers") or []:
            launcher_path = Path(str(launcher)).expanduser()
            self.remove_launcher_counterparts(launcher_path)

        managed_path_value = data.get("managed_path")
        if managed_path_value:
            managed_path = Path(str(managed_path_value)).expanduser()
            apps_root = self.paths.apps_dir.resolve()
            managed_resolved = managed_path.resolve()
            if managed_resolved != apps_root and str(managed_resolved).startswith(str(apps_root) + os.sep):
                direct_child = managed_path
                while direct_child.parent.resolve() != apps_root and direct_child.parent != direct_child:
                    direct_child = direct_child.parent
                self.remove_path_if_safe(direct_child)
            else:
                self.remove_path_if_safe(managed_path)

        if not self.dry_run:
            receipt_path.unlink(missing_ok=True)
            self.refresh_desktop_caches_for_user_menu()
        return f"{'Would remove' if self.dry_run else 'Removed'} {name}"

    def remove_path_if_safe(self, path: Path, *, file_only: bool = False) -> None:
        if not path.exists() and not path.is_symlink():
            return
        resolved = path.resolve()
        safe_roots = [self.paths.root.resolve(), self.paths.menu_dir.resolve(), self.paths.icons_dir.resolve()]
        safe_roots.extend(root.resolve() for root in LEGACY_ROOTS if root.exists())
        if not any(resolved == root or str(resolved).startswith(str(root) + os.sep) for root in safe_roots):
            return
        if self.dry_run:
            print(f"Would remove {path}")
            return
        if path.is_dir() and not path.is_symlink() and not file_only:
            shutil.rmtree(path)
        elif path.is_file() or path.is_symlink():
            path.unlink(missing_ok=True)

    def remove_launcher_counterparts(self, launcher_path: Path) -> None:
        self.remove_path_if_safe(launcher_path, file_only=True)
        self.remove_path_if_safe(self.paths.menu_dir / launcher_path.name, file_only=True)
        self.remove_generated_icon_for_launcher(launcher_path.stem)

    def remove_generated_icon_for_launcher(self, launcher_stem: str) -> None:
        if not launcher_stem:
            return
        for subdir in ("scalable/apps", "256x256/apps"):
            icon_dir = self.paths.icons_dir / subdir
            if not icon_dir.exists():
                continue
            for icon in icon_dir.glob(f"{launcher_stem}.*"):
                self.remove_path_if_safe(icon, file_only=True)

    def remove_frontend_launchers_for_app(self, app: ManagedApp) -> None:
        exact_ids, prefixes = self.frontend_launcher_patterns_for_app(app)
        if not exact_ids and not prefixes:
            return
        for directory in (self.paths.launchers_dir, self.paths.menu_dir):
            for launcher_id in sorted(exact_ids):
                self.remove_launcher_counterparts(directory / f"{slugify(launcher_id)}.desktop")
            for prefix in sorted(prefixes):
                for launcher in directory.glob(f"{slugify(prefix)}*.desktop"):
                    if self.launcher_is_app_manager_owned(launcher):
                        self.remove_launcher_counterparts(launcher)

    def frontend_launcher_patterns_for_app(self, app: ManagedApp) -> tuple[set[str], set[str]]:
        exact_ids: set[str] = set()
        prefixes: set[str] = set()
        target = app.remove_target or app.name
        target_slug = slugify(target)
        if target_slug:
            exact_ids.add(f"{APP_ID}-existing-{app.kind}-{target_slug}")
        if app.kind in {"apt", "deb"} and target_slug:
            prefixes.add(f"{APP_ID}-deb-{target_slug}-")
            prefixes.add(f"{APP_ID}-package-{target_slug}-")
        elif app.kind == "snap" and target_slug:
            exact_ids.add(f"{APP_ID}-snap-{target_slug}")
            prefixes.add(f"{APP_ID}-snap-{target_slug}-")
        elif app.kind == "flatpak" and target_slug:
            exact_ids.add(f"{APP_ID}-flatpak-{target_slug}")
        if app.desktop_path:
            desktop_stem = slugify(app.desktop_path.stem)
            exact_ids.add(f"{APP_ID}-mirrored-{desktop_stem}")
            if app.kind in {"apt", "deb"} and target_slug:
                exact_ids.add(f"{APP_ID}-deb-{target_slug}-{desktop_stem}")
            elif app.kind == "snap":
                exact_ids.add(f"{APP_ID}-snap-{desktop_stem}")
            elif app.kind == "flatpak":
                exact_ids.add(f"{APP_ID}-flatpak-{desktop_stem}")
        for related_desktop in app.related_desktop_paths:
            related_stem = slugify(related_desktop.stem)
            exact_ids.add(f"{APP_ID}-mirrored-{related_stem}")
            if app.kind in {"apt", "deb"} and target_slug:
                exact_ids.add(f"{APP_ID}-deb-{target_slug}-{related_stem}")
            elif app.kind == "snap":
                exact_ids.add(f"{APP_ID}-snap-{related_stem}")
            elif app.kind == "flatpak":
                exact_ids.add(f"{APP_ID}-flatpak-{related_stem}")
        return exact_ids, prefixes

    def launcher_is_app_manager_owned(self, launcher: Path) -> bool:
        if not launcher.exists() and not launcher.is_symlink():
            return False
        if launcher.name.startswith(f"{APP_ID}-"):
            return True
        try:
            content = launcher.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return "X-AppManager=true" in content or "X-UniversalUbuntuInstaller=true" in content

    def scan_installed_apps(self, *, sync_launchers: bool = False) -> list[ManagedApp]:
        if sync_launchers:
            self.cleanup_old_menu_mirrors()
        apps: dict[str, ManagedApp] = {}

        def add(app: ManagedApp) -> None:
            if self.user_app_override_reason(app.name, app.remove_target):
                app = dataclasses.replace(app, protected=False, protected_reason="")
            elif not app.protected:
                keep_reason = self.app_keep_reason(app)
                if keep_reason:
                    app = dataclasses.replace(app, protected=True, protected_reason=keep_reason)
            key = self.app_bundle_key(app)
            if key in apps:
                apps[key] = self.merge_related_apps(apps[key], app)
            else:
                apps[key] = app

        for receipt in self.read_receipts():
            receipt_path = Path(str(receipt.get("_receipt_path")))
            metadata = receipt.get("metadata") if isinstance(receipt.get("metadata"), dict) else {}
            kind = str(receipt.get("kind") or "app")
            name = str(
                metadata.get("name")
                or metadata.get("package")
                or metadata.get("app_id")
                or receipt.get("message")
                or receipt_path.stem
            )
            remove_target = str(metadata.get("package") or metadata.get("app_id") or receipt_path)
            key_target = remove_target if kind in {"apt", "deb", "snap", "flatpak"} and remove_target else receipt_path.stem
            add(
                ManagedApp(
                    app_id=f"{kind}:{key_target}",
                    name=name,
                    kind=kind,
                    source="App Manager",
                    removable=True,
                    remove_target=remove_target,
                    receipt_path=receipt_path,
                    scope=str(metadata.get("scope") or "system"),
                    protected=bool(
                        kind in {"apt", "deb"}
                        and remove_target
                        and self.protected_package_reason(remove_target)
                    ),
                    protected_reason=self.protected_package_reason(remove_target)
                    if kind in {"apt", "deb"} and remove_target
                    else "",
                    icon=str(metadata.get("icon") or ""),
                )
            )

        manual_packages = self.manual_apt_packages()
        desktops = sorted(self.desktop_snapshot())
        package_owners = (
            {}
            if "package_owner_for_desktop" in self.__dict__
            else self.package_owner_map_for_desktops(desktops)
        )
        for desktop in desktops:
            owner = package_owners.get(desktop, UNKNOWN_PACKAGE_OWNER)
            app = self.app_from_desktop(desktop, package_owner=owner, manual_packages=manual_packages)
            if not app:
                continue
            add(app)

        self.add_apt_list_apps(add, manual_packages=manual_packages)
        self.add_flatpak_list_apps(add)
        self.add_snap_list_apps(add)

        scanned = list(apps.values())
        if sync_launchers:
            self.sync_frontend_launchers(scanned)
        return scanned

    def app_bundle_key(self, app: ManagedApp) -> str:
        if app.kind in {"apt", "deb", "snap", "flatpak"} and app.remove_target:
            scope = f":{app.scope}" if app.kind == "flatpak" else ""
            return f"{app.kind}:{app.remove_target}{scope}"
        return app.app_id

    def merge_related_apps(self, existing: ManagedApp, incoming: ManagedApp) -> ManagedApp:
        primary, secondary = (
            (incoming, existing)
            if self.primary_app_score(incoming) < self.primary_app_score(existing)
            else (existing, incoming)
        )
        related_names = self.unique_related_names(primary.name, [
            *primary.related_names,
            secondary.name,
            *secondary.related_names,
        ])
        related_desktop_paths = self.unique_related_desktop_paths(primary.desktop_path, [
            *primary.related_desktop_paths,
            secondary.desktop_path,
            *secondary.related_desktop_paths,
        ])
        protected = existing.protected or incoming.protected
        protected_reason = primary.protected_reason or existing.protected_reason or incoming.protected_reason
        return dataclasses.replace(
            primary,
            removable=existing.removable or incoming.removable,
            protected=protected,
            protected_reason=protected_reason if protected else "",
            related_names=related_names,
            related_desktop_paths=related_desktop_paths,
        )

    def primary_app_score(self, app: ManagedApp) -> tuple[int, int, int, str]:
        name = app.name.lower()
        helper_markers = (
            "profile manager",
            "safe mode",
            "settings",
            "preferences",
            "url handler",
            "mime handler",
            "helper",
        )
        return (
            1 if app.helper else 0,
            1 if any(marker in name for marker in helper_markers) else 0,
            len(name),
            name,
        )

    def unique_related_names(self, primary_name: str, names: list[str]) -> tuple[str, ...]:
        related: list[str] = []
        seen = {primary_name.strip().lower()}
        for name in names:
            clean = name.strip()
            key = clean.lower()
            if not clean or key in seen:
                continue
            related.append(clean)
            seen.add(key)
        return tuple(sorted(related, key=str.lower))

    def unique_related_desktop_paths(self, primary_path: Path | None, paths: list[Path | None]) -> tuple[Path, ...]:
        related: list[Path] = []
        seen = {primary_path} if primary_path else set()
        for path in paths:
            if not path or path in seen:
                continue
            related.append(path)
            seen.add(path)
        return tuple(related)

    def cleanup_old_menu_mirrors(self) -> int:
        if self.dry_run:
            return 0
        patterns = (
            "app-manager-existing-*.desktop",
            "app-manager-mirrored-*.desktop",
            "app-manager-deb-*.desktop",
            "app-manager-snap-*.desktop",
            "universal-ubuntu-installer*.desktop",
        )
        removed = 0
        for pattern in patterns:
            for desktop in self.paths.menu_dir.glob(pattern):
                if not desktop.is_file() and not desktop.is_symlink():
                    continue
                try:
                    content = desktop.read_text(encoding="utf-8", errors="replace") if desktop.is_file() else ""
                except OSError:
                    content = ""
                if desktop.name.startswith("universal-ubuntu-installer") or "X-UniversalUbuntuInstaller=true" in content:
                    desktop.unlink(missing_ok=True)
                    removed += 1
                    continue
                if "X-AppManager=true" in content and not (self.paths.launchers_dir / desktop.name).exists():
                    desktop.unlink(missing_ok=True)
                    removed += 1
        return removed

    def add_flatpak_list_apps(self, add: Callable[[ManagedApp], None]) -> None:
        if not shutil.which("flatpak"):
            self.add_flatpak_filesystem_apps(add, set())
            return
        seen: set[str] = set()
        for installation in self.flatpak_installations():
            completed = self.run_flatpak_list(["flatpak", "list", "--app", *installation.command_args, "--columns=application,name"])
            if completed is None:
                continue
            self.add_flatpak_rows(
                add,
                completed.stdout,
                fallback_scope=installation.scope,
                source_label=installation.label,
                seen=seen,
            )
        completed = self.run_flatpak_list(["flatpak", "list", "--app", "--columns=application,name,installation"])
        if completed is not None:
            self.add_flatpak_rows(add, completed.stdout, fallback_scope="system", source_label=None, seen=seen)
        if not seen:
            completed = self.run_flatpak_list(["flatpak", "list", "--app"])
            if completed is not None:
                self.add_flatpak_rows(add, completed.stdout, fallback_scope="system", source_label=None, seen=seen)
        self.add_flatpak_filesystem_apps(add, seen)

    def run_flatpak_list(self, command: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            completed = subprocess.run(
                command,
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if completed.returncode != 0:
            return None
        return completed

    def add_flatpak_rows(
        self,
        add: Callable[[ManagedApp], None],
        output: str,
        *,
        fallback_scope: str,
        source_label: str | None,
        seen: set[str],
    ) -> None:
        for app_id, name, scope in self.parse_flatpak_list_output(output, fallback_scope=fallback_scope):
            self.add_flatpak_app(
                add,
                app_id,
                name,
                scope,
                icon=app_id,
                source_label=source_label or self.flatpak_scope_label(scope),
                seen=seen,
            )

    def add_flatpak_filesystem_apps(self, add: Callable[[ManagedApp], None], seen: set[str]) -> None:
        for installation in self.flatpak_installations():
            for desktop in self.flatpak_desktop_files_for_installation(installation):
                data = parse_desktop_file(desktop)
                if data.get("Hidden", "").lower() == "true":
                    continue
                app_id = self.flatpak_id_from_desktop(desktop, data.get("Exec", ""))
                if not app_id:
                    continue
                self.add_flatpak_app(
                    add,
                    app_id,
                    data.get("Name") or friendly_name_from_file(desktop),
                    installation.scope,
                    icon=data.get("Icon", "") or app_id,
                    source_label=installation.label,
                    desktop_path=desktop,
                    helper=data.get("NoDisplay", "").lower() == "true",
                    seen=seen,
                )
            for app_id in self.flatpak_app_ids_from_installation(installation.root):
                self.add_flatpak_app(
                    add,
                    app_id,
                    friendly_name_from_file(Path(app_id)),
                    installation.scope,
                    icon=app_id,
                    source_label=installation.label,
                    seen=seen,
                )

    def add_flatpak_app(
        self,
        add: Callable[[ManagedApp], None],
        app_id: str,
        name: str,
        scope: str,
        *,
        icon: str = "",
        source_label: str | None = None,
        desktop_path: Path | None = None,
        helper: bool = False,
        seen: set[str] | None = None,
    ) -> None:
        if not self.is_flatpak_app_id(app_id):
            return
        seen_key = f"{scope}:{app_id}"
        if seen is not None:
            if seen_key in seen:
                return
            seen.add(seen_key)
        add(
            ManagedApp(
                app_id=f"flatpak:{app_id}",
                name=name or app_id,
                kind="flatpak",
                source=source_label or self.flatpak_scope_label(scope),
                removable=True,
                remove_target=app_id,
                desktop_path=desktop_path,
                scope=scope,
                icon=icon or app_id,
                helper=helper,
            )
        )

    def flatpak_desktop_files_for_installation(self, installation: FlatpakInstallation) -> list[Path]:
        files: list[Path] = []
        for root in self.flatpak_desktop_roots_for_installation(installation.root):
            if root.exists():
                files.extend(sorted(root.glob("*.desktop")))
        return [path for path in files if path.is_file()]

    def flatpak_app_ids_from_installation(self, root: Path) -> list[str]:
        app_root = root / "app"
        if not app_root.exists():
            return []
        try:
            children = sorted(app_root.iterdir())
        except OSError:
            return []
        return [child.name for child in children if child.is_dir() and self.is_flatpak_app_id(child.name)]

    def parse_flatpak_list_output(self, output: str, *, fallback_scope: str) -> list[tuple[str, str, str]]:
        rows: list[tuple[str, str, str]] = []
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            tab_parts = [part.strip() for part in line.split("\t")]
            parts = tab_parts if len(tab_parts) > 1 else [part.strip() for part in re.split(r"\s{2,}", line) if part.strip()]
            if not parts:
                continue
            app_id, app_index = self.flatpak_app_id_from_columns(parts)
            if not app_id:
                tokens = line.split()
                app_id, token_index = self.flatpak_app_id_from_columns(tokens)
                if not app_id:
                    continue
                name = parts[0] if parts and not self.is_flatpak_app_id(parts[0]) else app_id
                scope = self.flatpak_scope_from_list_parts(tokens, fallback_scope)
                rows.append((app_id, name.strip() or app_id, scope))
                continue
            name = app_id
            if app_index == 0 and len(parts) > 1:
                name = parts[1]
            elif app_index > 0 and parts[0]:
                name = parts[0]
            scope = self.flatpak_scope_from_list_parts(parts, fallback_scope)
            rows.append((app_id, name.strip() or app_id, scope))
        return rows

    def flatpak_app_id_from_columns(self, parts: list[str]) -> tuple[str, int]:
        for index, part in enumerate(parts):
            candidate = part.strip()
            if self.is_flatpak_app_id(candidate):
                return candidate, index
        return "", -1

    def flatpak_scope_from_list_parts(self, parts: list[str], fallback_scope: str) -> str:
        for part in reversed(parts):
            value = part.strip().lower()
            if value == "user":
                return "user"
            if value == "system":
                return "system"
        if fallback_scope in {"user", "system"} or fallback_scope.startswith("installation:"):
            return fallback_scope
        return "system"

    def add_apt_list_apps(self, add: Callable[[ManagedApp], None], *, manual_packages: set[str] | None = None) -> None:
        if not shutil.which("dpkg-query"):
            return
        try:
            completed = subprocess.run(
                ["dpkg-query", "-W", "-f=${binary:Package}\t${binary:Summary}\t${Section}\t${Priority}\t${Essential}\n"],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return
        if completed.returncode != 0:
            return
        for line in completed.stdout.splitlines():
            parts = line.split("\t")
            if not parts or not parts[0].strip():
                continue
            package = self.normalize_package_name(parts[0])
            summary = parts[1].strip() if len(parts) > 1 else ""
            section = parts[2].strip() if len(parts) > 2 else ""
            priority = parts[3].strip() if len(parts) > 3 else ""
            essential = parts[4].strip() if len(parts) > 4 else ""
            if package in {APP_ID, "universal-ubuntu-installer"}:
                continue
            protected_reason = self.protected_package_reason_from_metadata(package, essential, priority, section)
            show_as_app = self.apt_package_looks_like_user_app(
                package,
                summary,
                section,
                priority,
                manual_packages,
                protected_reason=protected_reason,
            )
            show_as_protected_support = self.protected_package_should_be_listed(
                package,
                section,
                priority,
                manual_packages,
                protected_reason,
            )
            if not show_as_app and not show_as_protected_support:
                continue
            add(
                ManagedApp(
                    app_id=f"apt:{package}",
                    name=self.friendly_package_name(package, summary),
                    kind="apt",
                    source="APT",
                    removable=True,
                    remove_target=package,
                    protected=bool(protected_reason),
                    protected_reason=protected_reason,
                    icon=package,
                )
            )

    def manual_apt_packages(self) -> set[str] | None:
        if not shutil.which("apt-mark"):
            return None
        try:
            completed = subprocess.run(
                ["apt-mark", "showmanual"],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return None
        if completed.returncode != 0:
            return None
        return {
            self.normalize_package_name(line.strip())
            for line in completed.stdout.splitlines()
            if line.strip()
        }

    def normalize_package_name(self, package: str) -> str:
        return re.sub(r":(?:amd64|arm64|armhf|i386|all)$", "", package.strip())

    def friendly_package_name(self, package: str, summary: str) -> str:
        if self.user_app_override_reason(package, package):
            return friendly_name_from_file(Path(package))
        if summary:
            first_words = summary.split(" - ", 1)[0].strip()
            if first_words and len(first_words) <= 48 and not first_words.lower().startswith(("dummy ", "transitional ")):
                return first_words[0].upper() + first_words[1:]
        return friendly_name_from_file(Path(package))

    def apt_package_looks_like_user_app(
        self,
        package: str,
        summary: str,
        section: str,
        priority: str,
        manual_packages: set[str] | None,
        protected_reason: str | None = None,
    ) -> bool:
        if not package:
            return False
        if self.user_app_override_reason(package, package):
            return True
        manual_known = manual_packages is not None
        is_manual = bool(manual_known and package in manual_packages)
        if protected_reason is None:
            protected_reason = self.protected_package_reason(package)
        if protected_reason:
            return False
        lowered = f"{package} {summary}".lower()
        section = section.lower()
        priority = priority.lower()
        if priority in {"required", "important"}:
            return False
        excluded_prefixes = (
            "gir1.2-",
            "lib",
            "linux-headers-",
            "python3-",
            "qml-module-",
            "qt5-",
            "qt6-",
        )
        excluded_suffixes = (
            "-common",
            "-data",
            "-dbg",
            "-dbgsym",
            "-dev",
            "-doc",
            "-i18n",
            "-locale",
            "-l10n",
            "-translations",
        )
        if package.startswith(excluded_prefixes) or package.endswith(excluded_suffixes):
            return False
        if section.startswith(("debug", "devel", "doc", "fonts", "libs", "localization", "oldlibs")):
            return False
        user_sections = (
            "admin",
            "editors",
            "games",
            "gnome",
            "graphics",
            "kde",
            "mail",
            "net",
            "science",
            "shells",
            "sound",
            "text",
            "utils",
            "video",
            "web",
            "x11",
        )
        if is_manual:
            return True
        if section.startswith(user_sections) and manual_packages is None:
            return True
        app_markers = (
            "browser",
            "client",
            "editor",
            "game",
            "ide",
            "launcher",
            "manager",
            "player",
            "terminal",
            "viewer",
        )
        if manual_packages is None and any(marker in lowered for marker in app_markers):
            return True
        if manual_known and not is_manual:
            return False
        if not is_manual:
            strong_name_markers = (
                "-browser",
                "-desktop",
                "-launcher",
                "-player",
                "-viewer",
            )
            return any(marker in package for marker in strong_name_markers)
        return False

    def protected_package_should_be_listed(
        self,
        package: str,
        section: str,
        priority: str,
        manual_packages: set[str] | None,
        protected_reason: str,
    ) -> bool:
        if not package or not protected_reason:
            return False
        if priority.lower() in {"required", "important"}:
            return False
        if section.lower().startswith(("kernel", "libs")):
            return False
        normalized = self.normalize_package_name(package)
        exact = {
            "desktop-file-utils",
            "hicolor-icon-theme",
            "shared-mime-info",
            "xdg-dbus-proxy",
            "xdg-desktop-portal",
            "xdg-desktop-portal-gtk",
            "xdg-desktop-portal-kde",
            "xdg-desktop-portal-lxqt",
            "xdg-desktop-portal-wlr",
            "xdg-user-dirs",
            "xdg-user-dirs-gtk",
            "xdg-utils",
        }
        prefixes = (
            "software-properties",
            "ubuntu-release-upgrader",
            "update-manager",
            "update-notifier",
            "xdg-desktop-portal-",
        )
        if normalized in exact or any(normalized.startswith(prefix) for prefix in prefixes):
            return True
        return manual_packages is not None and normalized in manual_packages and "desktop" in protected_reason.lower()

    def add_snap_list_apps(self, add: Callable[[ManagedApp], None]) -> None:
        if not shutil.which("snap"):
            return
        try:
            completed = subprocess.run(
                ["snap", "list"],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return
        if completed.returncode != 0:
            return
        for line in completed.stdout.splitlines()[1:]:
            parts = line.split()
            if not parts:
                continue
            snap_name = parts[0]
            add(
                ManagedApp(
                    app_id=f"snap:{snap_name}",
                    name=snap_name,
                    kind="snap",
                    source="Snap",
                    removable=True,
                    remove_target=snap_name,
                    icon=snap_name,
                )
            )

    def app_from_desktop(
        self,
        desktop: Path,
        *,
        package_owner: str | None | object = UNKNOWN_PACKAGE_OWNER,
        manual_packages: set[str] | None = None,
    ) -> ManagedApp | None:
        data = parse_desktop_file(desktop)
        no_display = data.get("NoDisplay", "").lower() == "true"
        if data.get("Hidden", "").lower() == "true":
            return None
        if self.launcher_hidden_by_user_override(desktop):
            return None
        if data.get("X-AppManager", "").lower() == "true" or data.get("X-UniversalUbuntuInstaller", "").lower() == "true":
            return None
        name = data.get("Name") or friendly_name_from_file(desktop)
        if name == APP_NAME or APP_ID in desktop.stem:
            return None
        icon = data.get("Icon", "")
        exec_line = data.get("Exec", "")
        flatpak_id = self.flatpak_id_from_desktop(desktop, exec_line)
        if flatpak_id:
            scope = self.flatpak_scope_from_desktop(desktop)
            return ManagedApp(
                app_id=f"flatpak:{flatpak_id}",
                name=name,
                kind="flatpak",
                source="Flatpak",
                removable=True,
                remove_target=flatpak_id,
                desktop_path=desktop,
                scope=scope,
                icon=icon,
                helper=no_display,
            )

        snap_name = self.snap_name_from_desktop(desktop, exec_line)
        if snap_name:
            return ManagedApp(
                app_id=f"snap:{snap_name}",
                name=name,
                kind="snap",
                source="Snap",
                removable=True,
                remove_target=snap_name,
                desktop_path=desktop,
                icon=icon,
                helper=no_display,
            )

        if package_owner is UNKNOWN_PACKAGE_OWNER:
            package = self.package_owner_for_desktop(desktop)
        else:
            package = package_owner if isinstance(package_owner, str) else None
        if package:
            protected_reason = self.protected_package_reason(package) or self.apt_dependency_reason(package, manual_packages, name)
            return ManagedApp(
                app_id=f"apt:{package}",
                name=name,
                kind="apt",
                source="APT",
                removable=True,
                remove_target=package,
                desktop_path=desktop,
                protected=bool(protected_reason),
                protected_reason=protected_reason,
                icon=icon,
                helper=no_display,
            )

        if no_display:
            return None

        return ManagedApp(
            app_id=f"launcher:{path_id(desktop)}",
            name=name,
            kind="launcher",
            source="Launcher",
            removable=True,
            remove_target=str(desktop),
            desktop_path=desktop,
            protected=False,
            protected_reason="Shortcut only; removing it hides the launcher but may not uninstall the app.",
            icon=icon,
        )

    def apt_dependency_reason(self, package: str, manual_packages: set[str] | None, name: str = "") -> str:
        if manual_packages is None or not package:
            return ""
        if self.user_app_override_reason(name or package, package):
            return ""
        if package in manual_packages:
            return ""
        return "Dependency installed for another app; App Manager will autoremove it when unused."

    def launcher_hidden_by_user_override(self, desktop: Path) -> bool:
        override = self.paths.menu_dir / desktop.name
        try:
            if override.resolve() == desktop.resolve():
                return False
        except OSError:
            if override == desktop:
                return False
        if not override.exists():
            return False
        data = parse_desktop_file(override)
        return data.get("Hidden", "").lower() == "true"

    def flatpak_id_from_desktop(self, desktop: Path, exec_line: str) -> str | None:
        app_id = self.flatpak_id_from_exec(exec_line)
        if app_id:
            return app_id
        match = re.search(r"(?:^|\s)(?:\S*/)?flatpak\s+run\s+.*?\b([A-Za-z][A-Za-z0-9_.-]*\.[A-Za-z0-9_.-]+)\b", exec_line)
        if match and self.is_flatpak_app_id(match.group(1)):
            return match.group(1)
        desktop_text = str(desktop)
        if (
            "/flatpak/exports/share/applications/" in desktop_text
            or ("/flatpak/app/" in desktop_text and "/export/share/applications/" in desktop_text)
            or ("/flatpak/app/" in desktop_text and "/files/share/applications/" in desktop_text)
        ):
            stem = desktop.stem
            return stem if self.is_flatpak_app_id(stem) else None
        return None

    def flatpak_id_from_exec(self, exec_line: str) -> str | None:
        if not exec_line.strip():
            return None
        try:
            parts = shlex.split(exec_line)
        except ValueError:
            return None
        index = 0
        while index < len(parts):
            token = parts[index]
            if Path(token).name == "env":
                index += 1
                while index < len(parts) and self.is_env_assignment(parts[index]):
                    index += 1
                continue
            if Path(token).name != "flatpak":
                index += 1
                continue
            run_index = index + 1
            while run_index < len(parts) and parts[run_index] != "run":
                run_index += 1
            if run_index >= len(parts):
                return None
            app_index = run_index + 1
            while app_index < len(parts):
                item = parts[app_index]
                if item.startswith("%") or item in {"@@", "@@u", "--"}:
                    app_index += 1
                    continue
                if item.startswith("--"):
                    option = item.split("=", 1)[0]
                    app_index += 1
                    if "=" not in item and option in FLATPAK_RUN_VALUE_OPTIONS and app_index < len(parts):
                        app_index += 1
                    continue
                if self.is_flatpak_app_id(item):
                    return item
                app_index += 1
            return None
        return None

    def flatpak_scope_from_desktop(self, desktop: Path) -> str:
        try:
            desktop_resolved = desktop.resolve()
        except OSError:
            desktop_resolved = desktop
        for installation in self.flatpak_installations():
            root = installation.root
            try:
                root_resolved = root.resolve()
            except OSError:
                root_resolved = root
            if desktop_resolved == root_resolved or str(desktop_resolved).startswith(str(root_resolved) + os.sep):
                return installation.scope
        desktop_text = str(desktop)
        if "/.local/share/flatpak/" in desktop_text:
            return "user"
        return "system"

    def is_env_assignment(self, token: str) -> bool:
        if token.startswith(("/", "-", "%")) or "=" not in token:
            return False
        name = token.split("=", 1)[0]
        return bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name))

    def is_flatpak_app_id(self, value: str) -> bool:
        value = value.strip()
        if not value or "/" in value or value.endswith(".desktop") or "." not in value:
            return False
        if not any(character.isalpha() for character in value):
            return False
        return bool(re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(?:\.[A-Za-z0-9_][A-Za-z0-9_.-]*)+$", value))

    def snap_name_from_desktop(self, desktop: Path, exec_line: str) -> str | None:
        desktop_text = str(desktop)
        if "/snapd/desktop/applications/" in desktop_text:
            return desktop.stem.split("_", 1)[0]
        match = re.search(r"(?:^|\s)snap\s+run\s+([A-Za-z0-9_.+-]+)", exec_line)
        if match:
            return match.group(1)
        match = re.search(r"/snap/bin/([A-Za-z0-9_.+-]+)", exec_line)
        if match:
            return match.group(1).split(".", 1)[0]
        return None

    def package_owner_for_desktop(self, desktop: Path) -> str | None:
        if not shutil.which("dpkg"):
            return None
        package = self.package_owner_for_path(desktop)
        if package:
            return package
        executable = self.executable_from_desktop_file(desktop)
        if executable:
            return self.package_owner_for_path(executable)
        return None

    def package_owner_map_for_desktops(self, desktops: list[Path]) -> dict[Path, str | None]:
        owners = self.package_owner_map_for_paths(desktops)
        missing = [desktop for desktop in desktops if not owners.get(desktop)]
        executable_by_desktop: dict[Path, Path] = {}
        for desktop in missing:
            executable = self.executable_from_desktop_file(desktop)
            if executable:
                executable_by_desktop[desktop] = executable
        executable_owners = self.package_owner_map_for_paths(list(executable_by_desktop.values()))
        for desktop in missing:
            executable = executable_by_desktop.get(desktop)
            owners[desktop] = executable_owners.get(executable) if executable else None
        return owners

    def package_owner_map_for_paths(self, paths: list[Path]) -> dict[Path, str | None]:
        unique_paths: list[Path] = []
        seen: set[str] = set()
        for path in paths:
            key = str(path)
            if key in seen:
                continue
            unique_paths.append(path)
            seen.add(key)
        missing = [path for path in unique_paths if str(path) not in self._package_owner_cache]
        for path in missing:
            self._package_owner_cache[str(path)] = None
        if missing and shutil.which("dpkg"):
            for start in range(0, len(missing), PACKAGE_OWNER_CHUNK_SIZE):
                chunk = missing[start:start + PACKAGE_OWNER_CHUNK_SIZE]
                query_paths = {str(path): path for path in chunk}
                try:
                    completed = subprocess.run(
                        ["dpkg", "-S", *query_paths],
                        text=True,
                        capture_output=True,
                        check=False,
                        timeout=COMMAND_SCAN_TIMEOUT,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    continue
                self.update_package_owner_cache_from_dpkg_search(completed.stdout, query_paths)
        return {path: self._package_owner_cache.get(str(path)) for path in unique_paths}

    def update_package_owner_cache_from_dpkg_search(self, output: str, query_paths: dict[str, Path]) -> None:
        for line in output.splitlines():
            if ": " not in line:
                continue
            owner_text, matched_path = line.split(": ", 1)
            matched_path = matched_path.strip()
            if matched_path not in query_paths:
                continue
            package = owner_text.split(",", 1)[0].strip()
            package = self.normalize_package_name(package)
            self._package_owner_cache[matched_path] = package or None

    def package_owner_for_path(self, path: Path) -> str | None:
        key = str(path)
        if key in self._package_owner_cache:
            return self._package_owner_cache[key]
        try:
            completed = subprocess.run(
                ["dpkg", "-S", str(path)],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return None
        if completed.returncode != 0 or ":" not in completed.stdout:
            self._package_owner_cache[key] = None
            return None
        package = completed.stdout.split(":", 1)[0].split(",", 1)[0].strip()
        package = self.normalize_package_name(package)
        self._package_owner_cache[key] = package or None
        return self._package_owner_cache[key]

    def executable_from_desktop_file(self, desktop: Path) -> Path | None:
        data = parse_desktop_file(desktop)
        exec_line = data.get("Exec", "").strip()
        if not exec_line:
            return None
        try:
            parts = shlex.split(exec_line)
        except ValueError:
            return None
        if parts and Path(parts[0]).name == "env":
            parts = parts[1:]
            while parts and "=" in parts[0] and not parts[0].startswith("/"):
                parts = parts[1:]
        for part in parts:
            if part.startswith("%"):
                continue
            candidate = Path(part)
            if candidate.is_absolute() and candidate.exists():
                return candidate
            command_path = shutil.which(part)
            if command_path:
                return Path(command_path)
            return None
        return None

    def protected_package_reason(self, package: str) -> str:
        package = package.strip()
        if not package:
            return ""
        if package in self._protected_reason_cache:
            return self._protected_reason_cache[package]
        if not shutil.which("dpkg-query"):
            return self.protected_package_reason_from_metadata(package)
        try:
            completed = subprocess.run(
                ["dpkg-query", "-W", "-f=${Essential}\t${Priority}\t${Section}", package],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return self.protected_package_reason_from_metadata(package)
        if completed.returncode == 0:
            fields = completed.stdout.strip().split("\t")
            essential = fields[0].lower() if len(fields) > 0 else ""
            priority = fields[1].lower() if len(fields) > 1 else ""
            section = fields[2].lower() if len(fields) > 2 else ""
            return self.protected_package_reason_from_metadata(package, essential, priority, section)
        return self.protected_package_reason_from_metadata(package)

    def protected_package_reason_from_metadata(
        self,
        package: str,
        essential: str = "",
        priority: str = "",
        section: str = "",
    ) -> str:
        package = package.strip()
        if not package:
            return ""
        if package in self._protected_reason_cache:
            return self._protected_reason_cache[package]
        protected_exact = {
            "apport",
            "apport-gtk",
            "apport-kde",
            "apt",
            "base-files",
            "bash",
            "coreutils",
            "dbus",
            "desktop-file-utils",
            "dpkg",
            "hicolor-icon-theme",
            "login",
            "mount",
            "network-manager",
            "passwd",
            "plasma-desktop",
            "plasma-workspace",
            "policykit-1",
            "shared-mime-info",
            "sudo",
            "systemd",
            "ubuntu-drivers-common",
            "whoopsie",
            "xdg-dbus-proxy",
            "xdg-desktop-portal",
            "xdg-desktop-portal-gtk",
            "xdg-desktop-portal-kde",
            "xdg-desktop-portal-lxqt",
            "xdg-desktop-portal-wlr",
            "xdg-user-dirs",
            "xdg-user-dirs-gtk",
            "xdg-utils",
            "xorg",
        }
        protected_patterns = (
            "ubuntu-desktop",
            "kubuntu-desktop",
            "xubuntu-desktop",
            "lubuntu-desktop",
            "ubuntu-mate-desktop",
            "ubuntu-budgie-desktop",
            "ubuntu-unity-desktop",
            "ubuntucinnamon-desktop",
            "edubuntu-desktop",
            "kde-plasma-desktop",
            "sddm",
            "gdm3",
            "lightdm",
            "linux-image",
            "linux-generic",
            "nvidia-driver",
            "update-notifier",
            "xdg-desktop-portal-",
        )
        protected_reasons = {
            "apport": "Ubuntu crash and error reporting component.",
            "apport-gtk": "Ubuntu crash and error reporting tool.",
            "apport-kde": "Ubuntu crash and error reporting tool.",
            "desktop-file-utils": "Desktop launcher support package.",
            "hicolor-icon-theme": "Desktop icon theme support package.",
            "plasma-desktop": "KDE Plasma desktop component.",
            "plasma-workspace": "KDE Plasma workspace component.",
            "kde-plasma-desktop": "KDE Plasma desktop metapackage.",
            "shared-mime-info": "File type and app integration support package.",
            "whoopsie": "Ubuntu crash reporting service.",
            "xdg-dbus-proxy": "Desktop app sandbox integration support package.",
            "xdg-desktop-portal": "Desktop app portal integration support package.",
            "xdg-desktop-portal-gtk": "Desktop app portal integration support package.",
            "xdg-desktop-portal-kde": "KDE desktop app portal integration support package.",
            "xdg-desktop-portal-lxqt": "Desktop app portal integration support package.",
            "xdg-desktop-portal-wlr": "Desktop app portal integration support package.",
            "xdg-user-dirs": "Desktop user-folder integration support package.",
            "xdg-user-dirs-gtk": "Desktop user-folder integration support package.",
            "xdg-utils": "Desktop integration support package.",
        }
        if package in protected_reasons:
            return self.cache_protected_reason(package, protected_reasons[package])
        if package in protected_exact or any(package.startswith(pattern) for pattern in protected_patterns):
            return self.cache_protected_reason(package, "Core desktop, driver, or system package.")
        essential = essential.lower()
        priority = priority.lower()
        section = section.lower()
        if essential == "yes":
            return self.cache_protected_reason(package, "Essential package.")
        if priority in {"required", "important"}:
            return self.cache_protected_reason(package, f"{priority.capitalize()} system package.")
        if section.startswith(("kernel", "admin")) and package not in {"synaptic", "gparted"} and not self.user_app_override_reason(package, package):
            return self.cache_protected_reason(package, "System administration or kernel package.")
        return self.cache_protected_reason(package, "")

    def cache_protected_reason(self, package: str, reason: str) -> str:
        self._protected_reason_cache[package] = reason
        return reason

    def app_keep_reason(self, app: ManagedApp) -> str:
        if self.user_app_override_reason(app.name, app.remove_target):
            return ""
        if app.protected_reason:
            return app.protected_reason
        if app.kind in {"apt", "deb"} and app.remove_target:
            protected_reason = self.protected_package_reason(app.remove_target)
            if protected_reason:
                return protected_reason
        if app.kind in {"apt", "deb", "snap", "flatpak"}:
            return self.recommended_keep_reason(app.name, app.remove_target)
        return ""

    def recommended_keep_reason(self, name: str, identifier: str) -> str:
        if self.user_app_override_reason(name, identifier):
            return ""
        text = f"{name} {identifier}".lower()
        normalized = re.sub(r"[^a-z0-9.+-]+", "-", identifier.lower()).strip("-")
        exact_ids = {
            "ark",
            "alsa-base",
            "at-spi2-core",
            "avahi-daemon",
            "baloo6",
            "bare",
            "breeze",
            "core18",
            "core20",
            "core22",
            "core24",
            "cups",
            "cups-bsd",
            "cups-client",
            "dolphin",
            "drkonqi",
            "grub-theme-breeze",
            "im-config",
            "kde-style-breeze-data",
            "keditbookmarks",
            "kimageformat6-plugins",
            "kwin-addons",
            "kwin-data",
            "kwin-style-breeze",
            "milou",
            "modemmanager",
            "muon",
            "org.kde.dolphin",
            "org.kde.plasma-systemmonitor",
            "org.kde.spectacle",
            "partitionmanager",
            "plasma-discover",
            "plasma-calendar-addons",
            "plasma-dataengines-addons",
            "plasma-runners-addons",
            "plasma-wallpapers-addons",
            "plymouth-theme-breeze",
            "qml6-module-org-kde-breeze",
            "signon-ui-service",
            "software-properties-gtk",
            "software-properties-lxqt",
            "software-properties-qt",
            "spectacle",
            "systemsettings",
            "systemsettings5",
            "ubuntu-release-upgrader-gtk",
            "ubuntu-release-upgrader-qt",
            "usb-creator-gtk",
            "usb-creator-kde",
            "update-manager",
            "wpasupplicant",
        }
        prefix_ids = (
            "kde-style-",
            "kio-",
            "kwin-",
            "language-selector",
            "nvidia-settings",
            "plasma-",
            "org.gnome.software",
            "org.kde.discover",
            "org.kubuntu.driver-manager",
            "software-properties",
            "ubuntu-release-upgrader",
        )
        name_markers = (
            "additional drivers",
            "bug report",
            "breeze",
            "common unix printing system",
            "crash report",
            "discover",
            "driver manager",
            "error reporting",
            "error tracker",
            "file manager",
            "kde plasma",
            "kwin",
            "modem",
            "partition manager",
            "plasma",
            "problem reporting",
            "printing system",
            "software center",
            "software sources",
            "software updater",
            "snap base",
            "system monitor",
            "system settings",
            "ubuntu error tracker",
            "update manager",
        )
        if normalized in exact_ids or any(normalized.startswith(prefix) for prefix in prefix_ids):
            return "Desktop or system support app most users should not remove."
        if any(marker in text for marker in name_markers):
            return "Desktop or system support app most users should not remove."
        return ""

    def user_app_override_reason(self, name: str, identifier: str) -> bool:
        normalized_id = re.sub(r"[^a-z0-9.+-]+", "-", identifier.lower()).strip("-")
        normalized_name = re.sub(r"[^a-z0-9.+-]+", "-", name.lower()).strip("-")
        exact_ids = {
            "aqemu",
            "brave-browser",
            "chromium",
            "chromium-browser",
            "com.brave.Browser".lower(),
            "com.google.Chrome".lower(),
            "com.usebottles.bottles",
            "com.valvesoftware.steam",
            "com.valvesoftware.Steam".lower(),
            "firefox",
            "gnome-boxes",
            "google-chrome",
            "google-chrome-beta",
            "google-chrome-stable",
            "google-chrome-unstable",
            "io.github.quickgui",
            "org.chromium.Chromium".lower(),
            "org.gnome.Boxes".lower(),
            "org.mozilla.firefox",
            "org.virtualbox.VirtualBox".lower(),
            "quickemu",
            "quickgui",
            "qemu-kvm",
            "qemu-system-gui",
            "qemu-system-x86",
            "remote-viewer",
            "steam",
            "steam-installer",
            "steam-launcher",
            "steam:i386",
            "net.lutris.Lutris".lower(),
            "lutris",
            "heroic",
            "heroic-games-launcher",
            "virt-manager",
            "virt-viewer",
            "virtualbox",
            "virtualbox-qt",
            "vmware-player",
            "vmware-workstation",
        }
        prefixes = (
            "com.brave.browser",
            "com.google.chrome",
            "com.valvesoftware.steam",
            "com.heroicgameslauncher.",
            "com.vmware.",
            "net.lutris.",
            "org.chromium.chromium",
            "org.gnome.boxes",
            "org.virtualbox.virtualbox",
        )
        names = {
            "aqemu",
            "brave-browser",
            "chromium",
            "chromium-browser",
            "firefox",
            "gnome-boxes",
            "google-chrome",
            "google-chrome-stable",
            "quickemu",
            "quickgui",
            "qemu-system-gui",
            "remote-viewer",
            "steam",
            "steam-installer",
            "steam-launcher",
            "lutris",
            "heroic-games-launcher",
            "virt-manager",
            "virt-viewer",
            "virtual-machine-manager",
            "virtualbox",
            "virtualbox-qt",
            "vmware-player",
            "vmware-workstation",
        }
        versioned_virtualbox = bool(
            re.fullmatch(r"virtualbox(?:-[0-9.]+)?", normalized_id)
            or re.fullmatch(r"virtualbox(?:-[0-9.]+)?", normalized_name)
        )
        return (
            normalized_id in exact_ids
            or normalized_name in names
            or versioned_virtualbox
            or any(normalized_id.startswith(prefix) for prefix in prefixes)
        )

    def sync_frontend_launchers(self, apps: list[ManagedApp] | None = None) -> list[Path]:
        if apps is None:
            apps = self.scan_installed_apps(sync_launchers=False)
        synced: list[Path] = []
        for app in apps:
            if not app.desktop_path or not app.desktop_path.exists():
                continue
            launcher = self.mirror_to_apps_folder(app.desktop_path, f"{APP_ID}-existing-{app.kind}-{slugify(app.remove_target or app.name)}")
            synced.append(launcher)
        return synced

    def mirror_to_apps_folder(self, source: Path, launcher_id: str) -> Path:
        launcher_name = f"{slugify(launcher_id)}.desktop"
        target = self.paths.launchers_dir / launcher_name
        if self.dry_run:
            print(f"Would mirror {source} to {target}")
            return target
        self.paths.ensure()
        content = self.prepare_desktop_content(
            source.read_text(encoding="utf-8", errors="replace"),
            launcher_id,
        )
        if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != content:
            atomic_write_text(target, content)
        make_executable(target)
        return target

    def remove_managed_app(self, app: ManagedApp) -> str:
        if app.receipt_path:
            return self.remove_receipt(app.receipt_path)
        if not app.removable:
            raise InstallerError(f"{app.name} was found as a launcher, but App Manager does not know how to uninstall it.")
        if app.kind == "launcher":
            return self.remove_launcher_only_app(app)
        self.remove_native_app(app)
        self.remove_frontend_launchers_for_app(app)
        self.hide_or_remove_leftover_native_launchers(app)
        self.refresh_desktop_caches_for_user_menu()
        return f"{'Would remove' if self.dry_run else 'Removed'} {app.name}"

    def remove_launcher_only_app(self, app: ManagedApp) -> str:
        if not app.desktop_path:
            raise InstallerError(f"{app.name} has no launcher path to remove.")
        desktop = app.desktop_path.expanduser()
        if self.path_is_removable_launcher(desktop):
            self.remove_path_if_safe(desktop, file_only=True)
            self.remove_frontend_launchers_for_app(app)
            self.refresh_desktop_caches_for_user_menu()
            return f"{'Would remove' if self.dry_run else 'Removed'} launcher for {app.name}"
        self.hide_system_launcher(app, desktop)
        self.remove_frontend_launchers_for_app(app)
        self.refresh_desktop_caches_for_user_menu()
        return f"{'Would hide' if self.dry_run else 'Hid'} launcher for {app.name}"

    def hide_or_remove_leftover_native_launchers(self, app: ManagedApp) -> None:
        desktop_paths = [app.desktop_path, *app.related_desktop_paths]
        seen: set[Path] = set()
        for desktop in desktop_paths:
            if not desktop:
                continue
            desktop = desktop.expanduser()
            if desktop in seen or (not desktop.exists() and not desktop.is_symlink()):
                continue
            seen.add(desktop)
            if self.path_is_removable_launcher(desktop):
                self.remove_path_if_safe(desktop, file_only=True)
            else:
                self.hide_system_launcher(app, desktop)

    def path_is_removable_launcher(self, path: Path) -> bool:
        if not path.exists() and not path.is_symlink():
            return False
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        safe_roots = [self.paths.root.resolve(), self.paths.menu_dir.resolve()]
        safe_roots.extend(root.resolve() for root in LEGACY_ROOTS if root.exists())
        return any(resolved == root or str(resolved).startswith(str(root) + os.sep) for root in safe_roots)

    def hide_system_launcher(self, app: ManagedApp, desktop: Path) -> None:
        hidden = self.paths.menu_dir / desktop.name
        if self.dry_run:
            print(f"Would hide launcher {desktop} with user override {hidden}")
            return
        self.paths.menu_dir.mkdir(parents=True, exist_ok=True)
        name = desktop_entry_value(app.name) or friendly_name_from_file(desktop)
        atomic_write_text(
            hidden,
            "\n".join(
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    f"Name={desktop_entry_value(name)}",
                    "Hidden=true",
                    "X-AppManagerHiddenLauncher=true",
                ]
            )
            + "\n",
        )

    def can_update_app(self, app: ManagedApp) -> bool:
        return bool(app.remove_target) and app.kind in {"apt", "deb", "snap", "flatpak"}

    def app_update_key(self, app: ManagedApp) -> str:
        if app.kind == "flatpak":
            return f"flatpak:{app.remove_target}:{app.scope}"
        return f"{app.kind}:{app.remove_target}"

    def mark_apps_with_updates(self, apps: list[ManagedApp]) -> list[ManagedApp]:
        update_keys = self.available_update_keys(apps)
        return [
            dataclasses.replace(app, update_available=self.can_update_app(app) and self.app_update_key(app) in update_keys)
            for app in apps
        ]

    def available_update_keys(self, apps: list[ManagedApp]) -> set[str]:
        update_keys: set[str] = set()
        kinds = {app.kind for app in apps}
        if {"apt", "deb"} & kinds:
            for package in self.apt_upgradable_packages():
                update_keys.add(f"apt:{package}")
                update_keys.add(f"deb:{package}")
        if "snap" in kinds:
            update_keys.update(f"snap:{name}" for name in self.snap_refreshable_apps())
        flatpak_scopes = {app.scope for app in apps if app.kind == "flatpak"}
        for scope in flatpak_scopes:
            update_keys.update(f"flatpak:{app_id}:{scope}" for app_id in self.flatpak_updateable_apps(scope))
        return update_keys

    def apt_upgradable_packages(self) -> set[str]:
        if not shutil.which("apt"):
            return set()
        try:
            completed = subprocess.run(
                ["apt", "list", "--upgradable"],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return set()
        if completed.returncode != 0:
            return set()
        packages: set[str] = set()
        for line in completed.stdout.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("listing"):
                continue
            package = line.split("/", 1)[0].strip()
            if package:
                packages.add(self.normalize_package_name(package))
        return packages

    def snap_refreshable_apps(self) -> set[str]:
        if not shutil.which("snap"):
            return set()
        try:
            completed = subprocess.run(
                ["snap", "refresh", "--list"],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return set()
        output = self.completed_output(completed)
        if completed.returncode != 0 and "no updates available" not in output.lower():
            return set()
        names: set[str] = set()
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped or stripped.lower().startswith(("name ", "all snaps up to date", "no updates")):
                continue
            name = stripped.split()[0]
            if name and re.match(r"^[A-Za-z0-9_.+-]+$", name):
                names.add(name)
        return names

    def flatpak_updateable_apps(self, scope: str) -> set[str]:
        if not shutil.which("flatpak"):
            return set()
        commands = [
            ["flatpak", "remote-ls", "--updates", "--app", *self.flatpak_scope_args(scope), "--columns=application"],
            ["flatpak", "update", "--dry-run", "--noninteractive", *self.flatpak_scope_args(scope)],
        ]
        for command in commands:
            try:
                completed = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=COMMAND_SCAN_TIMEOUT,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            output = self.completed_output(completed)
            if completed.returncode != 0 and not output:
                continue
            apps = self.parse_flatpak_update_output(output)
            if apps or completed.returncode == 0:
                return apps
        return set()

    def parse_flatpak_update_output(self, output: str) -> set[str]:
        apps: set[str] = set()
        for line in output.splitlines():
            for token in re.split(r"\s+", line.strip()):
                token = token.strip("*,")
                if self.is_flatpak_app_id(token):
                    apps.add(token)
        return apps

    def update_managed_app(self, app: ManagedApp) -> str:
        if not self.can_update_app(app):
            raise InstallerError(f"{app.name} does not support automatic updates through App Manager yet.")
        if app.kind in {"apt", "deb"}:
            self.require_command("apt")
            self.refresh_apt_cache_once()
            self.runner.run(["apt", "install", "--only-upgrade", "-y", app.remove_target], sudo=True)
        elif app.kind == "snap":
            self.require_command("snap")
            self.runner.run(["snap", "refresh", app.remove_target], sudo=True)
        elif app.kind == "flatpak":
            self.require_command("flatpak")
            cmd = ["flatpak", "update", "-y"]
            cmd.extend(self.flatpak_scope_args(app.scope))
            cmd.append(app.remove_target)
            self.runner.run(cmd)
        else:
            raise InstallerError(f"{app.name} does not support automatic updates through App Manager yet.")
        return f"{'Would update' if self.dry_run else 'Updated'} {app.name}"

    def refresh_apt_cache_once(self) -> None:
        if self._apt_cache_refreshed:
            return
        self.runner.run(["apt", "update"], sudo=True)
        self._apt_cache_refreshed = True

    def update_apps_batch(self, apps: list[ManagedApp]) -> tuple[int, int]:
        updateable = [app for app in apps if self.can_update_app(app)]
        if not updateable:
            return 0, 0

        apt_apps = self.unique_update_apps(updateable, {"apt", "deb"})
        snap_apps = self.unique_update_apps(updateable, {"snap"})
        flatpak_apps = self.unique_update_apps(updateable, {"flatpak"})
        user_flatpak_apps = [app for app in flatpak_apps if app.scope == "user"]
        admin_flatpak_groups: dict[str, list[ManagedApp]] = {}
        for app in flatpak_apps:
            if app.scope == "user":
                continue
            admin_flatpak_groups.setdefault(app.scope or "system", []).append(app)

        failures = 0

        admin_results = self.run_admin_package_updates(apt_apps, snap_apps, admin_flatpak_groups)
        if apt_apps:
            apt_success, apt_output = admin_results.get("apt", (False, "APT update did not run."))
            if apt_output:
                print(apt_output)
            if apt_success:
                self._apt_cache_refreshed = True
                for app in apt_apps:
                    print(f"{'Would update' if self.dry_run else 'Updated'} {app.name}")
            else:
                failures += len(apt_apps)
                print(f"ERROR: APT update failed: {apt_output or 'unknown error'}")

        if snap_apps:
            snap_success, snap_output = admin_results.get("snap", (False, "Snap update did not run."))
            if snap_output:
                print(snap_output)
            if snap_success:
                for app in snap_apps:
                    print(f"{'Would update' if self.dry_run else 'Updated'} {app.name}")
            else:
                failures += len(snap_apps)
                print(f"ERROR: Snap update failed: {snap_output or 'unknown error'}")

        for scope, scoped_apps in admin_flatpak_groups.items():
            result_key = f"flatpak:{scope}"
            flatpak_success, flatpak_output = admin_results.get(result_key, (False, f"{self.flatpak_scope_label(scope)} update did not run."))
            if flatpak_output:
                print(flatpak_output)
            if flatpak_success:
                for app in scoped_apps:
                    print(f"{'Would update' if self.dry_run else 'Updated'} {app.name}")
            else:
                failures += len(scoped_apps)
                print(f"ERROR: {self.flatpak_scope_label(scope)} update failed: {flatpak_output or 'unknown error'}")

        flatpak_groups: dict[str, list[ManagedApp]] = {"user": user_flatpak_apps}
        for scope, scoped_apps in flatpak_groups.items():
            if not scoped_apps:
                continue
            self.require_command("flatpak")
            cmd = ["flatpak", "update", "-y"]
            cmd.extend(self.flatpak_scope_args(scope))
            cmd.extend(app.remove_target for app in scoped_apps)
            try:
                completed = self.runner.run(cmd, capture=True, check=False)
                self.print_completed_output(completed)
                if not self.update_command_succeeded(completed, [app.remove_target for app in scoped_apps]):
                    failures += len(scoped_apps)
                    print(f"ERROR: Flatpak update failed: {self.completed_output(completed) or f'exit code {completed.returncode}'}")
                    continue
                for app in scoped_apps:
                    print(f"{'Would update' if self.dry_run else 'Updated'} {app.name}")
            except InstallerError as exc:
                failures += len(scoped_apps)
                print(f"ERROR: {exc}")

        return len(updateable), failures

    def run_admin_package_updates(
        self,
        apt_apps: list[ManagedApp],
        snap_apps: list[ManagedApp],
        admin_flatpak_groups: dict[str, list[ManagedApp]] | None = None,
    ) -> dict[str, tuple[bool, str]]:
        admin_flatpak_groups = admin_flatpak_groups or {}
        groups: list[tuple[str, list[list[str]], list[str]]] = []
        if apt_apps:
            self.require_command("apt")
            apt_packages = [app.remove_target for app in apt_apps]
            apt_commands: list[list[str]] = []
            if not self._apt_cache_refreshed:
                apt_commands.append(["apt", "update"])
            apt_commands.append(["apt", "install", "--only-upgrade", "-y", *apt_packages])
            groups.append(("apt", apt_commands, apt_packages))
        if snap_apps:
            self.require_command("snap")
            snap_names = [app.remove_target for app in snap_apps]
            groups.append(("snap", [["snap", "refresh", *snap_names]], snap_names))
        for scope, scoped_apps in admin_flatpak_groups.items():
            if not scoped_apps:
                continue
            self.require_command("flatpak")
            flatpak_ids = [app.remove_target for app in scoped_apps]
            groups.append((f"flatpak:{scope}", [["flatpak", "update", "-y", *self.flatpak_scope_args(scope), *flatpak_ids]], flatpak_ids))
        if not groups:
            return {}

        script_lines = ["set +e"]
        for group, commands, _names in groups:
            script_lines.append(f"printf '\\n__APP_MANAGER_UPDATE_START__ {group}\\n'")
            script_lines.append("__app_manager_group_rc=0")
            for command in commands:
                script_lines.append(f"{shlex.join(command)} 2>&1")
                script_lines.append("__app_manager_cmd_rc=$?")
                script_lines.append('if [ "$__app_manager_cmd_rc" -ne 0 ]; then __app_manager_group_rc="$__app_manager_cmd_rc"; fi')
            script_lines.append(f"printf '\\n__APP_MANAGER_UPDATE_RC__ {group} %s\\n' \"$__app_manager_group_rc\"")
        script_lines.append("exit 0")
        completed = self.runner.run_admin_shell("\n".join(script_lines), capture=True, check=False)
        output = self.completed_output(completed)
        parsed = self.parse_admin_update_output(output)
        results: dict[str, tuple[bool, str]] = {}
        for group, _commands, names in groups:
            group_rc, group_output = parsed.get(group, (completed.returncode, output))
            success = self.update_output_succeeded(group_rc, group_output, names)
            results[group] = (success, group_output.strip())
        return results

    def parse_admin_update_output(self, output: str) -> dict[str, tuple[int, str]]:
        parsed: dict[str, tuple[int, str]] = {}
        buffers: dict[str, list[str]] = {}
        return_codes: dict[str, int] = {}
        current = ""
        for line in output.splitlines():
            start_match = re.fullmatch(r"__APP_MANAGER_UPDATE_START__ ([A-Za-z0-9_:-]+)", line.strip())
            if start_match:
                current = start_match.group(1)
                buffers.setdefault(current, [])
                continue
            rc_match = re.fullmatch(r"__APP_MANAGER_UPDATE_RC__ ([A-Za-z0-9_:-]+) ([0-9]+)", line.strip())
            if rc_match:
                return_codes[rc_match.group(1)] = int(rc_match.group(2))
                current = ""
                continue
            if current:
                buffers.setdefault(current, []).append(line)
        for group, lines in buffers.items():
            parsed[group] = (return_codes.get(group, 1), "\n".join(lines).strip())
        return parsed

    def print_completed_output(self, completed: subprocess.CompletedProcess[str]) -> None:
        output = self.completed_output(completed)
        if output:
            print(output)

    def update_command_succeeded(self, completed: subprocess.CompletedProcess[str], app_names: list[str]) -> bool:
        return self.update_output_succeeded(completed.returncode, self.completed_output(completed), app_names)

    def update_output_succeeded(self, returncode: int, output: str, app_names: list[str]) -> bool:
        if returncode == 0:
            return True
        output = output.lower()
        benign_markers = (
            "already the newest version",
            "has no updates available",
            "no updates available",
            "nothing to do",
            "nothing to update",
            "is already installed",
        )
        if any(marker in output for marker in benign_markers):
            return True
        return False

    def unique_update_apps(self, apps: list[ManagedApp], kinds: set[str]) -> list[ManagedApp]:
        unique: dict[tuple[str, str, str], ManagedApp] = {}
        for app in apps:
            if app.kind not in kinds or not app.remove_target:
                continue
            key = (app.kind, app.remove_target, app.scope if app.kind == "flatpak" else "")
            unique.setdefault(key, app)
        return list(unique.values())

    def update_all_supported_apps(self, apps: list[ManagedApp] | None = None) -> tuple[int, int]:
        if apps is None:
            apps = self.scan_installed_apps(sync_launchers=False)
        targets = [app for app in apps if app.update_available]
        if not targets:
            checked_apps = self.mark_apps_with_updates(apps)
            targets = [app for app in checked_apps if app.update_available]
        return self.update_apps_batch(targets)

    def scan_drivers(self) -> str:
        if not shutil.which("ubuntu-drivers"):
            return "Driver scanner is not installed. Install ubuntu-drivers-common."
        if self.runner.verbose or self.runner.dry_run:
            print("$ ubuntu-drivers devices")
        try:
            completed = subprocess.run(
                ["ubuntu-drivers", "devices"],
                text=True,
                capture_output=True,
                check=False,
                timeout=COMMAND_SCAN_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            raise InstallerError("Driver scan timed out.") from exc
        output = (completed.stdout or "").strip()
        if completed.returncode != 0:
            detail = (completed.stderr or output or f"exit code {completed.returncode}").strip()
            raise InstallerError(f"Driver scan failed: {detail}")
        return output or "No proprietary or optional drivers were reported."

    def driver_update_needed(self, scan_output: str) -> bool:
        for line in scan_output.splitlines():
            lowered = line.lower()
            if "recommended" in lowered and ("driver" in lowered or "nvidia" in lowered or "broadcom" in lowered):
                return True
        return False

    def install_recommended_drivers(self) -> str:
        if not shutil.which("ubuntu-drivers"):
            raise InstallerError("Driver installer is not installed. Install ubuntu-drivers-common.")
        self.runner.run(["ubuntu-drivers", "install"], sudo=True)
        return "Recommended drivers installed." if not self.dry_run else "Would install recommended drivers."

    def open_native_driver_manager(self) -> str:
        for command in ("software-properties-qt", "software-properties-gtk"):
            command_path = shutil.which(command)
            if command_path:
                if self.dry_run:
                    return f"Would open {command}."
                subprocess.Popen([command_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return f"Opened {command}."
        raise InstallerError("Native driver manager was not found. Install software-properties-qt or software-properties-gtk.")

    def extract_archive(self, source: Path, destination: Path) -> None:
        lowered = source.name.lower()
        try:
            if lowered.endswith(".zip"):
                self.extract_zip(source, destination)
            else:
                self.extract_tar(source, destination)
        except (tarfile.TarError, zipfile.BadZipFile, OSError) as exc:
            raise InstallerError(f"Could not extract {source.name}: {exc}") from exc

    def extract_tar(self, source: Path, destination: Path) -> None:
        destination_resolved = destination.resolve()
        with tarfile.open(source, mode="r:*") as archive:
            members = archive.getmembers()
            for member in members:
                target = (destination / member.name).resolve()
                if not str(target).startswith(str(destination_resolved) + os.sep) and target != destination_resolved:
                    raise InstallerError(f"Archive contains unsafe path: {member.name}")
                if member.issym() or member.islnk():
                    link_target = Path(member.linkname)
                    if link_target.is_absolute():
                        raise InstallerError(f"Archive contains unsafe link: {member.name}")
                    resolved_link = (target.parent / link_target).resolve()
                    if not str(resolved_link).startswith(str(destination_resolved) + os.sep) and resolved_link != destination_resolved:
                        raise InstallerError(f"Archive contains unsafe link: {member.name}")
            archive.extractall(destination)

    def extract_zip(self, source: Path, destination: Path) -> None:
        destination_resolved = destination.resolve()
        with zipfile.ZipFile(source) as archive:
            for member in archive.infolist():
                target = (destination / member.filename).resolve()
                if not str(target).startswith(str(destination_resolved) + os.sep) and target != destination_resolved:
                    raise InstallerError(f"Archive contains unsafe path: {member.filename}")
            archive.extractall(destination)
            for member in archive.infolist():
                target = destination / member.filename
                mode = member.external_attr >> 16
                if target.is_file() and mode & stat.S_IXUSR:
                    make_executable(target)

    def find_best_executable(self, root: Path, slug_hint: str, max_depth: int | None = 5) -> Path | None:
        candidates: list[tuple[int, Path]] = []
        ignored_names = {
            "install",
            "install.sh",
            "uninstall",
            "uninstall.sh",
            "setup",
            "setup.sh",
            "update",
            "update.sh",
        }
        ignored_suffixes = (
            ".so",
            ".a",
            ".dll",
            ".dylib",
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".svg",
            ".txt",
            ".md",
            ".json",
            ".desktop",
            ".conf",
            ".ini",
            ".xml",
        )

        if max_depth is None:
            file_paths: Iterable[Path] = root.rglob("*")
        else:
            file_paths = self.walk_files_to_depth(root, max_depth)

        for path in file_paths:
            if not path.is_file():
                continue
            lowered = path.name.lower()
            if lowered in ignored_names or lowered.endswith(ignored_suffixes):
                continue
            executable = os.access(path, os.X_OK) or lowered.endswith(EXECUTABLE_HINT_SUFFIXES) or looks_like_generic_binary(path)
            if not executable:
                continue
            try:
                rel = path.relative_to(root)
            except ValueError:
                rel = path
            if max_depth is not None and len(rel.parts) > max_depth + 1:
                continue
            score = 0
            parts = [part.lower() for part in rel.parts]
            if "bin" in parts:
                score += 40
            if lowered == slug_hint:
                score += 30
            if slug_hint and slug_hint in lowered:
                score += 20
            if lowered.endswith((".appimage", ".x86_64")):
                score += 25
            if looks_like_generic_binary(path):
                score += 18
            if lowered.endswith((".sh", ".run", ".bin")):
                score += 10
            if any(word in lowered for word in ("install", "setup", "uninstall", "update")):
                score -= 50
            score -= len(rel.parts)
            candidates.append((score, path))

        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], -len(str(item[1]))), reverse=True)
        return candidates[0][1]

    @staticmethod
    def walk_files_to_depth(root: Path, max_depth: int) -> Iterator[Path]:
        for current, dirnames, filenames in os.walk(root):
            current_path = Path(current)
            try:
                depth = len(current_path.relative_to(root).parts)
            except ValueError:
                dirnames[:] = []
                continue
            if depth >= max_depth:
                dirnames[:] = []
            for filename in filenames:
                yield current_path / filename

    def find_icon_near(self, path: Path) -> str | None:
        parent = path.parent
        slug_hint = slugify(path.stem)
        for suffix in (".png", ".svg", ".xpm"):
            for candidate in (
                parent / f"{path.stem}{suffix}",
                parent / f"{slug_hint}{suffix}",
                parent / f"{slug_hint}-icon{suffix}",
                parent / f"icon{suffix}",
            ):
                if candidate.exists():
                    return str(candidate)
        return self.find_best_icon(parent, slug_hint, max_depth=1)

    def find_best_icon(self, root: Path, slug_hint: str, max_depth: int | None = None) -> str | None:
        if not root.exists():
            return None
        candidates: list[tuple[int, Path]] = []
        icon_suffixes = (".png", ".svg", ".xpm")
        size_scores = ("512", "256", "128", "96", "64", "48", "32")
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in icon_suffixes:
                continue
            try:
                rel = path.relative_to(root)
            except ValueError:
                rel = path
            if max_depth is not None and len(rel.parts) > max_depth + 1:
                continue
            lowered = str(rel).lower()
            score = 0
            if slug_hint and slug_hint in path.stem.lower():
                score += 40
            if "icon" in lowered:
                score += 30
            if "apps" in lowered or "hicolor" in lowered:
                score += 20
            for offset, size in enumerate(size_scores):
                if size in lowered:
                    score += 18 - offset
                    break
            if path.suffix.lower() == ".svg":
                score += 4
            candidates.append((score, path))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], -len(str(item[1]))), reverse=True)
        return str(candidates[0][1])

    def resolve_icon(self, icon_value: str | None, app_dir: Path) -> str | None:
        if not icon_value:
            return None
        icon_path = Path(icon_value)
        if icon_path.is_absolute() and icon_path.exists():
            return str(icon_path)
        matches = list(app_dir.rglob(icon_value))
        if matches:
            return str(matches[0])
        for suffix in (".png", ".svg", ".xpm"):
            matches = list(app_dir.rglob(icon_value + suffix))
            if matches:
                return str(matches[0])
        return icon_value


def run_doctor(paths: InstallPaths) -> int:
    print(f"{APP_NAME} doctor")
    print(f"Managed apps:   {paths.apps_dir}")
    print(f"Apps folder:    {paths.launchers_dir}")
    print(f"App menu dir:   {paths.menu_dir}")
    print()

    os_release = Path("/etc/os-release")
    if os_release.exists():
        data = os_release.read_text(encoding="utf-8", errors="replace")
        pretty = next((line.split("=", 1)[1].strip('"') for line in data.splitlines() if line.startswith("PRETTY_NAME=")), "Linux")
        id_like = next((line.split("=", 1)[1].strip('"') for line in data.splitlines() if line.startswith("ID_LIKE=")), "")
        distro_id = next((line.split("=", 1)[1].strip('"') for line in data.splitlines() if line.startswith("ID=")), "")
        print(f"Distro:         {pretty}")
        if "ubuntu" not in f"{distro_id} {id_like}".lower() and "debian" not in id_like.lower():
            print("Warning: this does not look like an Ubuntu-based distro.")
    else:
        print("Distro:         unknown")

    print()
    for command, purpose in (
        ("apt", ".deb and apt: package installs"),
        ("dpkg-deb", ".deb package metadata"),
        ("pkexec", "desktop admin prompts"),
        ("ubuntu-drivers", "driver detection and installs"),
        ("flatpak", "Flatpak apps"),
        ("snap", "Snap apps"),
    ):
        status = shutil.which(command) or "missing"
        print(f"{command:<10} {status} ({purpose})")
    try:
        import tkinter  # noqa: F401

        tkinter_status = "available"
    except Exception:
        tkinter_status = "missing"
    print(f"{'tkinter':<10} {tkinter_status} (desktop GUI)")
    try:
        import PyQt6  # noqa: F401

        qt_status = "available"
    except Exception:
        try:
            import PySide6  # noqa: F401

            qt_status = "available"
        except Exception:
            qt_status = "missing"
    print(f"{'qt':<10} {qt_status} (modern desktop GUI)")
    return 0


def list_installs(paths: InstallPaths) -> int:
    print(f"Managed root: {paths.root}")
    receipts = UniversalInstaller(paths).read_receipts()
    if not receipts:
        print("No receipts yet.")
        return 0
    for receipt in receipts:
        print(f"{receipt.get('_receipt_id', 'unknown')}  {receipt.get('created_at', 'unknown')}  {receipt.get('kind')}  {receipt.get('message')}")
    return 0


class QueueWriter:
    def __init__(self, output_queue: "queue.Queue[tuple[str, object]]", tag: str = "log") -> None:
        self.output_queue = output_queue
        self.tag = tag

    def write(self, text: str) -> int:
        if text:
            self.output_queue.put((self.tag, text))
        return len(text)

    def flush(self) -> None:
        return None


APP_ICON_PNG_BASE64 = """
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
""".replace("\n", "")

APP_WINDOW_ICON_PNG_BASE64 = """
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
""".replace("\n", "")

APP_ICON_PNG_BASE64_BY_SIZE = {
    16: "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAACSklEQVR4nI2STUiUURSGn3u/b6ZxLMZvZmFmaVliEEaLJGpRUJt+SFo0IC7CNmEYRIEItZgkyKhNULQS+sEKrE30uwqEFi1aFJRJiSUiJY6jNiOjM373tLijk1LRC4d7L9z3Pe/5gQIkgRZQ/AdE0Av3ZQSFyO4QLX1/Zl6oRtWMzCKmyJAEWnVi5PmGBr6mbjCaXoMRkGXiCkEpobI0SVXsjGr81icJtGstieZapJtcdiubYlASAPRSf2Jgbh7GJtfxZeK2yP7N8DKnVSeGj1tcfqSjlJf5REt9XNcgGYM/bcOkDY5jiIR9KqKG8UyEh59DSiEuAFf7NeVKWOE65OYN+VnN2kZYvQeUhrHXMPIEjCsEHevr2ZACsALrgSyagSSoADTdgbqjRfu1LTD0Au41QT4LBkWFLXBxHGgHJvOwvc2SxwfgbhxuHYHv76DmAOzsgKk86N9o9qgG34ewhobjYObhfjO8eQRvH0NP3GZuOAZlQfuXCMUSCqMgEIBwzAqMD8CqgE2RHLQCIQ/mSsDPCdElDobB0ZqZHIx9ADcEu05BNg+ZPOxohbAHI5+g/yegNbPTtomF9c2BSqMwvOry2bhXcfAK1B2ybmr32TwPLvkoUQR1hhQz1nnCliHttMpFLXIWkZ64SGpQFjE5LHK9ReQwIue1yDk6AKQXO9PFdW7nNEHdRtrEWFmiqNymUBpG3wsTGSGmp/BNt7pM1wKn2MPC4kocR27We3IST6rwJIInzXjytN6TEwT4F6QXp/hSgFMI9Zc/8AvriftKWCp24wAAAABJRU5ErkJggg==",
    22: "iVBORw0KGgoAAAANSUhEUgAAABYAAAAWCAYAAADEtGw7AAADdklEQVR4nJXVTYiVVRzH8c955t47r47jYDOKOJWi0kUkSsKoCDFQiHYlLdrUpmX0ZgnhOEuRaNHCwE2CbTIKIowwwnIh04uioJEvOOIwWmLNi9e5c+fe57R4ZuY6V2eis3kezv/8v+f3/M7//J+gYUSCfqFxftGxVwxBXDAe+yX/C7hI7pyyGIUQxBj7EyePrPH9pSYjFXKCSgOlgKpoeYHn16a27LwSwkB1ljEHjv2SMCCNR9dvcmvskKHRjcq1RFMIFvlCNVFzknpo6QW9Xa+F7RcHZ1khMrPHjoJPT51y/e+i1vZoRUeQ/IfVMfJXKRqbCFZ2X/NCsajnxxIk+mfkH7+42tXRora21MPLSEKUnWUUmqKQqz/NxEKI+rroWlIzMrrab0PrQhAdkeTmdv9muKalVrFiSUG5GolBkqM2RbV0t0xy7TS1kFYpT0c9HU1u3k4dG6mCc2IdPDHVrC2XFwK5hJAwOUrbKla9Qvem7EhGzzH8LaUhWpcR06AWo1xIVKabwXmhDu5Aucrvf9LZyuQkj77I1o9o7Z3v7cZ3OfEePx+itY3xScrTtNWXzK/bgDs1Lo/T9RTbP6tDKxNMjWfvzd1sO0jvDi6NUapqvFINF2Im2l5g5yc0BWKNY3vZV2TfIxzdRW06O7+XDtDVkfneQG5QnFBJeXAzyzdkCYMH+XKA8WEmRvh6Pyc+zECdq1j7NOWY5S4MDtSwfH1WowJnP6clRz5PLkd7jrNfZOtjpGdDJjZZTPGsG5VStgl09DJdJWkiyVGp0vFAXciNEldRQf5+4CARU3IY/iXzMaZs3U3XMkbLjJVpb2fbniwGZ05yG9Mp+TqvXm7NxlTTikJTwfUhTh9m86us3MSbg/x6mLTGYy/TszH7ssGvuHAuWpIgjWrGQFGc34R2+UlLeEYpVDR3FLz+HX1b7nELXD3L7ue4eWvaanm96RmXPa4ohgHpnPSZZvSW6VjWHgumxjmwLTq+Pxq9FqW1KE2j8ZHo6MfR289Gozfpi3m9aU3wRjii5nxWd/V+PKv6HU8q2C+GJ6QxbwpLO+hek5XUP1e4MZaZWAhVLfG0qvfDPj/MMuaB74ZD/MA6aW6pfBtj49yaWdSJvk7cYao6Efb4ozH3viP2S+I9FzTICihp1DKX0zi3YCeP/ZJZvxYcRdGAeL/fzL/f7GTUrZWe4wAAAABJRU5ErkJggg==",
    24: "iVBORw0KGgoAAAANSUhEUgAAABgAAAAYCAYAAADgdz34AAADp0lEQVR4nJWWUWhcRRSGvzP3ZjeJu01T0sYWaRMiiIVi6IMIReyDgliKKZpasRIRqlBf+pAovhiqIkpfBJ/UQlnQSLYPKkZR6EMVnwQpFiy0KGmptNLGdJPdmNy9d+b4MHeT3WyyjQcOM8w5859z/jNz5wrriIKsZ1tLBHRDjlokUP1/4LWEtEjQ2qkOWFUlTUtaKZL6pltXJ7cCOI6Rkzj9atcRSv8eZ7rUw2Is3J0qpT1U+rpKbMl9KkPXztSwlgNokUAOY3Wqf5iZuSJX52FrDrqyIHfHZ74Kf5ehPw9dm4/JoenTNcwQgN9RROBmeYwbJUf/toR8NsS6VWCyAlovve2Qb7dcuRWwQ0ZVi2eQw05BjILISZw6J1y708HWvCGfDYkSg1OvagxODDbx6iRdS+1RYujMBOzYZLg+l4VzRkBRMAKqICKiLFlLdyc45ysi1eodSCoQZL0mCxDNpukbT6N10N0BibXs/0RrBYfqzaqKMEYH5Qi6QyE0YGOwFgZGYNcQ5Af8rso0XP8G/pwASSDMeNrKEai0s1fb+JEEIGygdxRlehZuVEACyHbC81/AzicaOc/thHsfg/sOwcQwVG75Q7sYgUPZtNIk07DRpIEqMfyzCAcLHtxZb1+Y8WAAamH7PhiahLnYnySRpkPdGADAhBApPPwM7D4ALgYbwdlj8MEDXieOQlTxtoFHYd9Lfo9pvsjNAWrVDR4FdWDa4NsxOHcalmahWoKfPocvj3ubOhh8AQL8vHUA8XRkBXruBzEQleFiEboCCAK/1hXApa9T7g1s6Yd8BsT5c1knIeuJ1vokHmS5bdK4DmAVbqtPN9eygpTHSOH2ZR8km4O9L8K8hcT6CksWBo/APT2elr/+gCsxzJi6xNauwC7Pfi3AnmfBVuHJ93wFFyY94CNDcPAUJFV/B84XfGGhAZzjZh0OgA7777i+waS+hdPXTawnUL1YVFVVtbEfo7Lq0ny6lvjxwveqTxnVAybWl3H6Jj/UYzZSFPMRDkHUEJiEz0YcvxUdJnSAI5NzZPN+bgLHL1OOd55zWE3IKPQiCB8CMNzYsZX3YJRROjiFCFQVYuChpz3nvQ/6nGYuw89F+O6sJ3mzwDYF5W15n/Gm92CNII8T8hrIHpQMC+r92lPHatqtDoGQKm16CeVjeZepevCmAPVBAPQV2thOwP4Rbzxf8GPfCPQBVwtQxcqrxKv3thQdJqg1aSOi45j1/Fu+hxv9dWn1y/IfYzC7ixHzTLgAAAAASUVORK5CYII=",
    32: "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAFNklEQVR4nO2Xa4hVVRTHf2vvc8+8bJyHUpaPRiTDRE0LAokyqCiDlDBHK3oQVB+CIgK/XSeCUCoxInpASB8iexcVWIHJZEYJQWloBjNa6ujo5B1n5r7O2bsP61zvzJ17bca+9KEFC2bO3Xv9/2ut/15nH/jfqpgH8WkCn8Z4kH/laYzfSeBBLoyNGC5sryR7xyZWZdXYBQLeg/DJnEfJFe/kcKaNU8NQnCSLAM+0Rpg9NcOU8HP2Hn5Zuoi8R0Tw4wh4ENIIYFg05x2i7F3sPw1WoLUewmBS+BRiOJOFooMF7VDXsIOMrKL3cIEuvKAkygR2EsgKIv/p5Y+QHXmV704WmN1smdUsWONrI9UwASIvHBv09GQirptWR/2UDbK6d1MJSwtVsm9wAAzmO/mt3zHnIktHq6UQaxYXYgLMaQED7DvluCK4G5FN3Ojj0pKySroSjfyZqcMaw6wWLWMpUKUbA8YmbqqvAcjHMKNZqAsMR8+E3jkRSXQ2hkAabUvfSIa2BjClLlVmZTV6lIViRj3Kjv2t0oyoIPtzZ0XEl8QOo1vQlcAJ06hLKYGS+SRj7yA/AKkmaJ4HjZcqYPY4nO2BQgbCZiXiXJmLiCQibiudghKJ8dI2QP8whCE0huVyF3PgDVz5GMxdBy0LwIS6xxUhcxB6t8OhbRBnIWxUEh4YysPJ4dH1PmfjCVhgqAC/noDGFKQC1cLUS6DzbZixPKmKh7io5TEpaF2oPnM1bO+E/h6oS0EUazybxK7oUBVOo54OFeFUFvIN0PmFgruiugjYFNhQ/3aRPp++FNbtAN8G/VmNUUrsPFDVLbDggM5XYMZVEBdAAs24/wB8/wbseQ369oEJ1OMitHfAPW8mwAlEjUlSe7yJgVwMHUtg8XpwsR45EfgqDV8+B/kku5SBm56Elc/rGhfB/JUw/3o40A31FoirwtSugBiIgEVr9X9XVHX/+CZ89AyYCJoC9RTw2QvQvUX3uUhTXrIuwa39GqlNwDutz8xlycpAn3VvgXpTztRFWpVGC7u3aptsqKCXLYUQrd7kCXgVTmNbmUBuEAaPgnXgRwV1DmwMZ0/A0Mnya7ihFeoErB87VyZEQEQFmB8qV6SuSYO6ivMkojOifqr+7hPFDQ3DYQ9/CAxUv5KcXwNFoO+X5MwXVP3L7oeRuKx6E4ANYMjB1eshbIKooHt698Nx4C8Lw0yQgE+WlVqw7wPNsKSBFRtg+RoYLMBwpJ4pwLW3w63P6hpjdM+e91VH1iuSH0+hfAzTCF14hNMIHh+r2A7sgp5d0HGDnnEbwr3vwpKP4dDX2v95K2DxGo0TF3VA9fwEuz+HRgNF50nhMQyUblzjX0bK0eHZheUWHP7c6Nz+MDzxA9S3Jq0IYOEq9VGlI44UvDACLz4AUaQzQrynBQG6k2QtXXohGd2C0q1jGzmGCDA4FxMK9P0Or98GZ44ko9cokSinHheUqU1B5gRsvAMO/qzZ551jGkJAkRyvV2BVXErXYOU9Yv8099HAW+SBmIjACiOx0HYx3JyGxWuhqW1sM3MZ+PZD2LYRjh2BKdbjYk87AXOBER6XzbxcwqhKoILEQ6TYQopmIpLJ6CAPtE+HWddA+1wNMdALx/bCgT49OQ0WTAwtQEiWAhtkMy9VglclMIbEU3QQ8iCeG/BMx4tgjFCIoTCqkAadePVW+x07sJxG6OYs22QrB30aI11M/HLp11R/gXoQ7311H/VFNJFYNStwbmMak+TnJsUe8B5hI/af9k74a2ey33Y1rrT/PfsbS4ctVRnceS4AAAAASUVORK5CYII=",
    48: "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",
    64: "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",
    128: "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",
    256: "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",
}

def make_window_icon(tk_module: object) -> object:
    try:
        return tk_module.PhotoImage(data=APP_ICON_PNG_BASE64, format="png")
    except Exception:
        image = tk_module.PhotoImage(width=64, height=64)
        image.put("#ff7900", to=(10, 23, 54, 60))
        image.put("#ffa51f", to=(20, 9, 44, 15))
        image.put("#ffa51f", to=(17, 14, 23, 27))
        image.put("#ffa51f", to=(41, 14, 47, 27))
        image.put("#ffffff", to=(21, 36, 43, 50))
        image.put("#ff7900", to=(27, 39, 37, 48))
        image.put("#ffffff", to=(36, 27, 40, 35))
        image.put("#ffffff", to=(43, 31, 49, 35))
        image.put("#ffffff", to=(31, 27, 34, 35))
    return image


def app_icon_file_candidates() -> tuple[Path, ...]:
    script_dir = Path(__file__).resolve().parent
    return (
        Path("/usr/share/icons/hicolor/scalable/apps/app-manager-bag-crisp.svg"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "app-manager-bag-crisp.svg",
        Path("/usr/share/icons/hicolor/256x256/apps/app-manager-bag-crisp.png"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "app-manager-bag-crisp.png",
        Path("/usr/share/icons/hicolor/128x128/apps/app-manager-bag-crisp.png"),
        Path("/usr/share/icons/hicolor/64x64/apps/app-manager-bag-crisp.png"),
        Path("/usr/share/pixmaps/app-manager-bag-crisp.png"),
        Path("/usr/share/icons/hicolor/scalable/apps/app-manager-bag.svg"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "app-manager-bag.svg",
        Path("/usr/share/icons/hicolor/256x256/apps/app-manager-bag.png"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "app-manager-bag.png",
        Path("/usr/share/icons/hicolor/128x128/apps/app-manager-bag.png"),
        Path("/usr/share/icons/hicolor/64x64/apps/app-manager-bag.png"),
        Path("/usr/share/pixmaps/app-manager-bag.png"),
        Path("/usr/share/icons/hicolor/scalable/apps/app-manager-orange.svg"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "app-manager-orange.svg",
        Path("/usr/share/icons/hicolor/256x256/apps/app-manager-orange.png"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "app-manager-orange.png",
        Path("/usr/share/icons/hicolor/128x128/apps/app-manager-orange.png"),
        Path("/usr/share/icons/hicolor/64x64/apps/app-manager-orange.png"),
        Path("/usr/share/icons/hicolor/scalable/apps/app-manager.svg"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "app-manager.svg",
        Path("/usr/share/icons/hicolor/256x256/apps/app-manager.png"),
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "app-manager.png",
        Path("/usr/share/icons/hicolor/128x128/apps/app-manager.png"),
        Path("/usr/share/icons/hicolor/64x64/apps/app-manager.png"),
        script_dir / "packaging" / "universal-ubuntu-installer.svg",
    )


def window_icon_png_file_candidates() -> tuple[Path, ...]:
    script_dir = Path(__file__).resolve().parent
    return (
        Path("/usr/share/pixmaps/app-manager-window.png"),
        Path("/usr/share/icons/hicolor/256x256/apps/app-manager-window.png"),
        Path.home() / ".local" / "share" / "pixmaps" / "app-manager-window.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "app-manager-window.png",
        script_dir / "packaging" / "app-manager-window.png",
    )


def current_app_icon_file() -> Path | None:
    for candidate in app_icon_file_candidates():
        if candidate.exists():
            return candidate
    return None


def notification_icon_name() -> str:
    icon_path = current_app_icon_file()
    return str(icon_path) if icon_path else APP_ID


def os_prefers_dark_theme() -> bool:
    color_scheme = os.environ.get("COLOR_SCHEME", "").lower()
    if "dark" in color_scheme:
        return True
    if "light" in color_scheme:
        return False

    kdeglobals = Path.home() / ".config" / "kdeglobals"
    if kdeglobals.exists():
        try:
            text = kdeglobals.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            text = ""
        for line in text.splitlines():
            if line.startswith(("colorscheme=", "lookandfeelpackage=")):
                if "dark" in line or "breeze-dark" in line:
                    return True
                if "light" in line or "breeze" in line:
                    return False

    gsettings = shutil.which("gsettings")
    if gsettings:
        try:
            completed = subprocess.run(
                [gsettings, "get", "org.gnome.desktop.interface", "color-scheme"],
                text=True,
                capture_output=True,
                check=False,
                timeout=1,
            )
        except (OSError, subprocess.TimeoutExpired):
            completed = None
        if completed and completed.returncode == 0:
            value = completed.stdout.strip().strip("'\"").lower()
            if "dark" in value:
                return True
            if "light" in value:
                return False
    return False


def gui_palette(dark: bool) -> dict[str, str]:
    if dark:
        return {
            "bg": "#08090b",
            "panel": "#141519",
            "panel_alt": "#101114",
            "field": "#18191d",
            "ink": "#fafafa",
            "muted": "#b8bbc4",
            "line": "#2a2d34",
            "accent": "#ff7900",
            "accent_dark": "#ff5a00",
            "accent_soft": "#202228",
            "accent_line": "#ff7900",
            "header_bg": "#0c0d10",
            "header_subtle": "#d5d8df",
            "status_bg": "#15171b",
            "list_bg": "#0f0f10",
            "list_alt": "#15171b",
            "list_select": "#30343d",
            "list_heading": "#181a1f",
            "detail_bg": "#15171b",
            "chip_bg": "#202228",
            "chip_fg": "#ffb000",
            "scroll_trough": "#0f1013",
            "scroll_thumb": "#343842",
            "scroll_thumb_active": "#ff8a00",
            "disabled_bg": "#1f1f21",
            "disabled_fg": "#77777d",
            "success": "#16a34a",
            "success_active": "#15803d",
            "danger": "#dc2626",
            "danger_active": "#b91c1c",
            "info": "#ff8a00",
            "info_active": "#ff5a00",
            "secondary": "#282b32",
            "secondary_active": "#343842",
            "warning": "#ffb000",
            "warning_active": "#ff7900",
            "button_fg": "#ffffff",
            "log_bg": "#070707",
            "log_fg": "#f1f1f1",
            "log_heading": "#ffb000",
            "log_success": "#86efac",
            "log_error": "#fca5a5",
            "swatch_bg": "#090909",
        }
    return {
        "bg": "#f7f7f8",
        "panel": "#ffffff",
        "panel_alt": "#fff7ed",
        "field": "#fffaf5",
        "ink": "#171717",
        "muted": "#6f6860",
        "line": "#eadfd4",
        "accent": "#ff7900",
        "accent_dark": "#e85d04",
        "accent_soft": "#fff0df",
        "accent_line": "#ffb66b",
        "header_bg": "#ffffff",
        "header_subtle": "#6f6860",
        "status_bg": "#fff7ed",
        "list_bg": "#ffffff",
        "list_alt": "#fffaf5",
        "list_select": "#ffe2c6",
        "list_heading": "#fff4e7",
        "detail_bg": "#fff7ed",
        "chip_bg": "#ffedd5",
        "chip_fg": "#c2410c",
        "scroll_trough": "#fff7ed",
        "scroll_thumb": "#ffd2a4",
        "scroll_thumb_active": "#ff7900",
        "disabled_bg": "#e5e7eb",
        "disabled_fg": "#9ca3af",
        "success": "#16a34a",
        "success_active": "#15803d",
        "danger": "#dc2626",
        "danger_active": "#b91c1c",
        "info": "#ff8a00",
        "info_active": "#e85d04",
        "secondary": "#3f3f46",
        "secondary_active": "#27272a",
        "warning": "#f97316",
        "warning_active": "#e85d04",
        "button_fg": "#ffffff",
        "log_bg": "#111111",
        "log_fg": "#f4f4f5",
        "log_heading": "#ffb000",
        "log_success": "#9fe6b8",
        "log_error": "#ffb49b",
        "swatch_bg": "#ffffff",
    }


def run_tk_gui(args: argparse.Namespace) -> int:
    try:
        import tkinter as tk
        from tkinter import font as tkfont
        from tkinter import messagebox, ttk
    except Exception as exc:  # pragma: no cover - depends on desktop packages.
        raise InstallerError(
            "The GUI needs tkinter. Install it with: sudo apt install python3-tk"
        ) from exc

    root = tk.Tk(baseName=APP_ID, className="AppManager")
    paths = InstallPaths(root=Path(args.root).expanduser(), menu_dir=Path(args.menu_dir).expanduser())
    paths.ensure()
    output_queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
    install_targets: list[str] = []
    managed_rows: list[ManagedApp] = []
    protected_rows: list[ManagedApp] = []
    all_installed_rows: list[ManagedApp] = []
    all_managed_rows: list[ManagedApp] = []
    all_protected_rows: list[ManagedApp] = []
    managed_item_apps: dict[str, ManagedApp] = {}
    protected_item_apps: dict[str, ManagedApp] = {}
    app_search_text_cache: dict[int, str] = {}
    driver_full_text = {"text": "Scan to see optional or proprietary drivers reported by Ubuntu."}
    scan_state = {"running": False}
    update_state = {"running": False, "last_notified_count": 0}
    driver_state = {"running": False, "notified": False}
    root.exit_code = 0  # type: ignore[attr-defined]
    fullscreen_state = {"active": False}

    root.title(APP_NAME)
    root.geometry("1280x860")
    root.minsize(1060, 720)
    root.resizable(True, True)
    window_icon = None
    try:
        window_icon = make_window_icon(tk)
        root.iconphoto(True, window_icon)
        root._app_manager_icon = window_icon  # type: ignore[attr-defined]
    except tk.TclError:
        pass
    try:
        root.tk.call("tk", "scaling", 1.15)
    except tk.TclError:
        pass

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    available_fonts = set(tkfont.families(root))
    ui_font = next(
        (family for family in ("Inter", "Noto Sans", "Ubuntu", "Cantarell", "Segoe UI", "DejaVu Sans") if family in available_fonts),
        "TkDefaultFont",
    )
    for font_name, size, weight in (
        ("TkDefaultFont", 10, "normal"),
        ("TkTextFont", 10, "normal"),
        ("TkMenuFont", 10, "normal"),
        ("TkHeadingFont", 10, "bold"),
    ):
        with contextlib.suppress(tk.TclError):
            tkfont.nametofont(font_name).configure(family=ui_font, size=size, weight=weight)

    dark_theme = os_prefers_dark_theme()
    colors = gui_palette(dark_theme)
    bg = colors["bg"]
    panel = colors["panel"]
    panel_alt = colors["panel_alt"]
    field = colors["field"]
    ink = colors["ink"]
    muted = colors["muted"]
    line = colors["line"]
    accent = colors["accent"]
    accent_dark = colors["accent_dark"]
    accent_soft = colors["accent_soft"]
    accent_line = colors["accent_line"]
    header_bg = colors["header_bg"]
    header_subtle = colors["header_subtle"]
    status_bg = colors["status_bg"]
    list_bg = colors["list_bg"]
    list_select = colors["list_select"]
    list_heading = colors["list_heading"]
    detail_bg = colors["detail_bg"]
    chip_bg = colors["chip_bg"]
    chip_fg = colors["chip_fg"]
    scroll_thumb = colors["scroll_thumb"]
    scroll_thumb_active = colors["scroll_thumb_active"]
    root.configure(bg=bg)
    style.configure(".", font=(ui_font, 10), background=bg, foreground=ink)
    style.configure("TFrame", background=bg)
    style.configure("Panel.TFrame", background=panel)
    style.configure("Toolbar.TFrame", background=header_bg)
    style.configure("Surface.TFrame", background=panel_alt)
    style.configure("TLabel", background=bg, foreground=ink)
    style.configure("Panel.TLabel", background=panel, foreground=ink)
    style.configure("Toolbar.TLabel", background=header_bg, foreground=ink)
    style.configure("Muted.TLabel", background=panel, foreground=muted)
    style.configure(
        "TButton",
        padding=(12, 7),
        relief="flat",
        borderwidth=0,
        focusthickness=2,
        focuscolor=accent_line,
        background=colors["secondary"],
        foreground=colors["button_fg"],
        font=(ui_font, 10, "bold"),
    )
    style.map(
        "TButton",
        background=[
            ("disabled", colors["disabled_bg"]),
            ("pressed", colors["secondary_active"]),
            ("active", colors["secondary_active"]),
            ("!disabled", colors["secondary"]),
        ],
        foreground=[("disabled", colors["disabled_fg"]), ("!disabled", colors["button_fg"])],
    )
    style.configure("TCheckbutton", padding=(6, 4), background=panel, foreground=ink, font=(ui_font, 10))
    style.map(
        "TCheckbutton",
        background=[("active", panel_alt), ("!active", panel)],
        foreground=[("disabled", colors["disabled_fg"]), ("!disabled", ink)],
    )
    style.configure("TRadiobutton", padding=(4, 3), background=panel, foreground=ink, font=(ui_font, 10))
    style.map(
        "TRadiobutton",
        background=[("active", panel_alt), ("!active", panel)],
        foreground=[("disabled", colors["disabled_fg"]), ("!disabled", ink)],
    )
    style.configure("TEntry", fieldbackground=field, foreground=ink, insertcolor=ink, bordercolor=line)
    style.configure("Search.TEntry", padding=(11, 9), fieldbackground=field, foreground=ink, insertcolor=ink, bordercolor=line)
    style.configure("Header.TCheckbutton", padding=(10, 7), background=header_bg, foreground=ink, font=(ui_font, 10, "bold"))
    style.map(
        "Header.TCheckbutton",
        background=[("active", panel_alt), ("!active", header_bg)],
        foreground=[("disabled", header_subtle), ("!disabled", ink)],
    )
    style.configure("Title.TLabel", font=(ui_font, 18, "bold"), background=header_bg, foreground=ink)
    style.configure("Subtitle.TLabel", background=header_bg, foreground=header_subtle)
    style.configure("Section.TLabel", font=(ui_font, 13, "bold"), background=panel, foreground=ink)
    style.configure("PageTitle.TLabel", font=(ui_font, 18, "bold"), background=panel, foreground=ink)
    style.configure("PageSubtitle.TLabel", font=(ui_font, 10), background=panel, foreground=muted)

    def configure_button_style(style_name: str, base: str, active: str, foreground: str | None = None) -> None:
        fg = foreground or colors["button_fg"]
        style.configure(
            style_name,
            font=(ui_font, 10, "bold"),
            padding=(14, 8),
            relief="flat",
            borderwidth=0,
            background=base,
            foreground=fg,
        )
        style.map(
            style_name,
            background=[("disabled", colors["disabled_bg"]), ("pressed", active), ("active", active), ("!disabled", base)],
            foreground=[("disabled", colors["disabled_fg"]), ("!disabled", fg)],
        )

    configure_button_style("Primary.TButton", colors["success"], colors["success_active"])
    configure_button_style("Danger.TButton", colors["danger"], colors["danger_active"])
    configure_button_style("Update.TButton", colors["info"], colors["info_active"])
    configure_button_style("Secondary.TButton", colors["secondary"], colors["secondary_active"])
    configure_button_style("Warning.TButton", colors["warning"], colors["warning_active"])
    configure_button_style("Accent.TButton", accent, accent_dark)
    style.configure("Progress.TLabel", background=panel, foreground=ink)
    style.configure("ProgressPercent.TLabel", background=panel, foreground=accent, font=(ui_font, 10, "bold"))
    style.configure(
        "Horizontal.TProgressbar",
        troughcolor=accent_soft,
        background=accent,
        bordercolor=accent_line,
        lightcolor=accent_dark,
        darkcolor=accent_dark,
        thickness=18,
    )
    style.configure(
        "Progress.Horizontal.TProgressbar",
        troughcolor=accent_soft,
        background=accent,
        bordercolor=accent_line,
        lightcolor=accent_dark,
        darkcolor=accent_dark,
        thickness=18,
    )
    style.configure(
        "App.Treeview",
        rowheight=GUI_LIST_ROW_HEIGHT,
        background=list_bg,
        fieldbackground=list_bg,
        foreground=ink,
        bordercolor=line,
        borderwidth=0,
        font=(ui_font, 11),
    )
    style.configure("App.Treeview.Heading", font=(ui_font, 10, "bold"), background=list_heading, foreground=muted)
    style.map(
        "App.Treeview",
        background=[("selected", list_select)],
        foreground=[("selected", ink)],
    )
    with contextlib.suppress(tk.TclError):
        style.layout(
            "Vertical.TScrollbar",
            [
                (
                    "Vertical.Scrollbar.trough",
                    {
                        "sticky": "ns",
                        "children": [
                            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"}),
                        ],
                    },
                )
            ],
        )
    style.configure(
        "Vertical.TScrollbar",
        gripcount=0,
        width=9,
        relief="flat",
        borderwidth=0,
        background=scroll_thumb,
        troughcolor=list_bg,
        bordercolor=list_bg,
        lightcolor=scroll_thumb,
        darkcolor=scroll_thumb,
        arrowcolor=scroll_thumb,
    )
    style.map(
        "Vertical.TScrollbar",
        background=[("active", scroll_thumb_active), ("pressed", scroll_thumb_active), ("!active", scroll_thumb)],
        arrowcolor=[("active", scroll_thumb_active), ("!active", scroll_thumb)],
    )

    image_cache: dict[str, tk.PhotoImage] = {}
    status_var = tk.StringVar(value="Ready")
    progress_percent_var = tk.StringVar(value="")
    detail_placeholder_icon = window_icon.subsample(2, 2) if window_icon is not None else None
    root._app_manager_detail_placeholder_icon = detail_placeholder_icon  # type: ignore[attr-defined]
    rounded_image_cache: dict[tuple[object, ...], tk.PhotoImage] = {}

    def hex_to_rgb(color: str) -> tuple[int, int, int]:
        value = color.strip()
        if not value.startswith("#"):
            value = root.winfo_rgb(value)
            return tuple(component // 256 for component in value)  # type: ignore[return-value]
        raw = value[1:]
        if len(raw) == 3:
            raw = "".join(part * 2 for part in raw)
        return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)

    def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
        return "#{:02x}{:02x}{:02x}".format(*(max(0, min(255, value)) for value in rgb))

    def mix_hex(first: str, second: str, amount: float) -> str:
        first_rgb = hex_to_rgb(first)
        second_rgb = hex_to_rgb(second)
        return rgb_to_hex(
            tuple(
                round(first_rgb[index] * (1.0 - amount) + second_rgb[index] * amount)
                for index in range(3)
            )
        )

    def rounded_rect_contains(x_pos: float, y_pos: float, width: int, height: int, radius: int) -> bool:
        if x_pos < 0 or y_pos < 0 or x_pos > width or y_pos > height:
            return False
        if radius <= 0:
            return True
        if radius <= x_pos <= width - radius or radius <= y_pos <= height - radius:
            return True
        center_x = radius if x_pos < radius else width - radius
        center_y = radius if y_pos < radius else height - radius
        return (x_pos - center_x) ** 2 + (y_pos - center_y) ** 2 <= radius**2

    def rounded_rect_image(
        width: int,
        height: int,
        radius: int,
        fill: str,
        border: str,
        background: str,
        *,
        border_width: int = 1,
    ) -> tk.PhotoImage:
        width = max(1, width)
        height = max(1, height)
        radius = max(0, min(radius, width // 2, height // 2))
        key = ("rounded", width, height, radius, fill, border, background, border_width)
        cached = rounded_image_cache.get(key)
        if cached is not None:
            return cached
        image = tk.PhotoImage(width=width, height=height)
        fill_rgb = hex_to_rgb(fill)
        border_rgb = hex_to_rgb(border)
        background_rgb = hex_to_rgb(background)
        offsets = (0.125, 0.375, 0.625, 0.875)
        sample_count = len(offsets) * len(offsets)
        inner_width = max(0, width - border_width * 2)
        inner_height = max(0, height - border_width * 2)
        inner_radius = max(0, radius - border_width)
        for y_pos in range(height):
            row: list[str] = []
            for x_pos in range(width):
                red = green = blue = 0
                for y_offset in offsets:
                    for x_offset in offsets:
                        sample_x = x_pos + x_offset
                        sample_y = y_pos + y_offset
                        if rounded_rect_contains(sample_x, sample_y, width, height, radius):
                            inside_inner = (
                                border_width <= sample_x <= width - border_width
                                and border_width <= sample_y <= height - border_width
                                and rounded_rect_contains(
                                    sample_x - border_width,
                                    sample_y - border_width,
                                    inner_width,
                                    inner_height,
                                    inner_radius,
                                )
                            )
                            color_rgb = fill_rgb if inside_inner else border_rgb
                        else:
                            color_rgb = background_rgb
                        red += color_rgb[0]
                        green += color_rgb[1]
                        blue += color_rgb[2]
                row.append(
                    rgb_to_hex(
                        (
                            round(red / sample_count),
                            round(green / sample_count),
                            round(blue / sample_count),
                        )
                    )
                )
            image.put("{" + " ".join(row) + "}", to=(0, y_pos))
        rounded_image_cache[key] = image
        return image

    button_palette = {
        "Accent": (accent, mix_hex(accent, "#ffffff", 0.08), accent_dark),
        "Primary": (colors["success"], mix_hex(colors["success"], "#ffffff", 0.08), colors["success_active"]),
        "Danger": (colors["danger"], mix_hex(colors["danger"], "#ffffff", 0.08), colors["danger_active"]),
        "Update": (colors["info"], mix_hex(colors["info"], "#ffffff", 0.08), colors["info_active"]),
        "Secondary": (colors["secondary"], mix_hex(colors["secondary"], "#ffffff", 0.08), colors["secondary_active"]),
        "Warning": (colors["warning"], mix_hex(colors["warning"], "#ffffff", 0.08), colors["warning_active"]),
    }

    class RoundedButton(tk.Canvas):
        def __init__(
            self,
            parent: tk.Widget,
            *,
            text: str,
            command: Callable[[], None],
            variant: str = "Secondary",
            background: str = panel,
        ) -> None:
            self.button_font = tkfont.Font(family=ui_font, size=10, weight="bold")
            self.button_text = text
            self.command = command
            self.variant = variant
            self.background_color = background
            self.button_state = "normal"
            self.hovered = False
            self.pressed = False
            self.radius = 15
            self.pad_x = 18
            self.pad_y = 8
            width = max(92, self.button_font.measure(text) + self.pad_x * 2)
            height = max(36, self.button_font.metrics("linespace") + self.pad_y * 2)
            super().__init__(
                parent,
                width=width,
                height=height,
                bg=background,
                highlightthickness=0,
                bd=0,
                relief="flat",
                cursor="hand2",
                takefocus=1,
            )
            self._width = width
            self._height = height
            self._image: tk.PhotoImage | None = None
            self.bind("<Enter>", self._enter)
            self.bind("<Leave>", self._leave)
            self.bind("<ButtonPress-1>", self._press)
            self.bind("<ButtonRelease-1>", self._release)
            self.bind("<KeyPress-space>", self._key_press)
            self.bind("<KeyRelease-space>", self._key_release)
            self.bind("<Return>", self._return_key)
            self.bind("<FocusIn>", lambda _event: self._draw())
            self.bind("<FocusOut>", lambda _event: self._draw())
            self._draw()

        def configure(self, cnf: object | None = None, **kwargs: object) -> object | None:  # type: ignore[override]
            if isinstance(cnf, str):
                return super().configure(cnf)
            if cnf:
                kwargs.update(dict(cnf))  # type: ignore[arg-type]
            redraw = False
            if "state" in kwargs:
                self.button_state = str(kwargs.pop("state"))
                self.pressed = False
                redraw = True
                super().configure(cursor="" if self.button_state == "disabled" else "hand2")
            if "text" in kwargs:
                self.button_text = str(kwargs.pop("text"))
                self._resize_to_text()
                redraw = True
            if "command" in kwargs:
                self.command = kwargs.pop("command")  # type: ignore[assignment]
            if kwargs:
                super().configure(**kwargs)
            if redraw:
                self._draw()
            return None

        config = configure

        def _resize_to_text(self) -> None:
            self._width = max(92, self.button_font.measure(self.button_text) + self.pad_x * 2)
            self._height = max(36, self.button_font.metrics("linespace") + self.pad_y * 2)
            super().configure(width=self._width, height=self._height)

        def _state_colors(self) -> tuple[str, str, str]:
            if self.button_state == "disabled":
                return colors["disabled_bg"], mix_hex(colors["disabled_bg"], line, 0.55), colors["disabled_fg"]
            base, hover, pressed_color = button_palette.get(self.variant, button_palette["Secondary"])
            fill = pressed_color if self.pressed else hover if self.hovered else base
            border = mix_hex(fill, "#000000", 0.14 if not dark_theme else 0.04)
            return fill, border, colors["button_fg"]

        def _draw(self) -> None:
            fill, border, foreground = self._state_colors()
            image = rounded_rect_image(
                self._width,
                self._height,
                self.radius,
                fill,
                border,
                self.background_color,
                border_width=1,
            )
            self.delete("all")
            self._image = image
            self.create_image(0, 0, image=image, anchor="nw")
            self.create_text(
                self._width // 2,
                self._height // 2,
                text=self.button_text,
                fill=foreground,
                font=self.button_font,
            )

        def _enter(self, _event: tk.Event) -> None:
            if self.button_state != "disabled":
                self.hovered = True
                self._draw()

        def _leave(self, _event: tk.Event) -> None:
            self.hovered = False
            self.pressed = False
            self._draw()

        def _press(self, _event: tk.Event) -> None:
            if self.button_state != "disabled":
                self.focus_set()
                self.pressed = True
                self._draw()

        def _release(self, event: tk.Event) -> None:
            if self.button_state == "disabled":
                return
            was_pressed = self.pressed
            self.pressed = False
            self._draw()
            if was_pressed and 0 <= event.x <= self._width and 0 <= event.y <= self._height:
                self.command()

        def _key_press(self, _event: tk.Event) -> str:
            if self.button_state != "disabled":
                self.pressed = True
                self._draw()
            return "break"

        def _key_release(self, _event: tk.Event) -> str:
            if self.button_state != "disabled":
                self.pressed = False
                self._draw()
                self.command()
            return "break"

        def _return_key(self, _event: tk.Event) -> str:
            if self.button_state != "disabled":
                self.command()
            return "break"

    class SlimScrollbar(tk.Canvas):
        def __init__(self, parent: tk.Widget, *, command: Callable[..., object], background: str) -> None:
            super().__init__(parent, width=12, bg=background, highlightthickness=0, bd=0, relief="flat", cursor="hand2")
            self.command = command
            self.background_color = background
            self.first = 0.0
            self.last = 1.0
            self.hovered = False
            self.dragging = False
            self.drag_offset = 0
            self._image: tk.PhotoImage | None = None
            self.bind("<Configure>", lambda _event: self._draw())
            self.bind("<Enter>", self._enter)
            self.bind("<Leave>", self._leave)
            self.bind("<ButtonPress-1>", self._press)
            self.bind("<B1-Motion>", self._drag)
            self.bind("<ButtonRelease-1>", self._release)
            self.bind("<MouseWheel>", self._wheel)
            self.bind("<Button-4>", self._wheel)
            self.bind("<Button-5>", self._wheel)

        def set(self, first: str | float, last: str | float) -> None:
            self.first = max(0.0, min(float(first), 1.0))
            self.last = max(self.first, min(float(last), 1.0))
            self._draw()

        def _thumb_geometry(self) -> tuple[int, int, int, int]:
            height = max(1, self.winfo_height())
            width = max(1, self.winfo_width())
            margin = 3
            track_height = max(1, height - margin * 2)
            page = max(0.02, min(1.0, self.last - self.first))
            thumb_height = min(track_height, max(34, round(track_height * page)))
            travel = max(1, track_height - thumb_height)
            max_first = max(0.0001, 1.0 - page)
            top = margin + round(travel * min(self.first / max_first, 1.0))
            thumb_width = max(1, min(7, width - 2 if width > 2 else width))
            left = max(0, (width - thumb_width) // 2)
            return left, top, thumb_width, thumb_height

        def _draw(self) -> None:
            width = max(1, self.winfo_width())
            height = max(1, self.winfo_height())
            image = tk.PhotoImage(width=width, height=height)
            image.put(self.background_color, to=(0, 0, width, height))
            left, top, thumb_width, thumb_height = self._thumb_geometry()
            thumb_fill = scroll_thumb_active if self.hovered or self.dragging else scroll_thumb
            thumb_image = rounded_rect_image(
                thumb_width,
                thumb_height,
                max(3, thumb_width // 2),
                thumb_fill,
                thumb_fill,
                self.background_color,
                border_width=1,
            )
            self.delete("all")
            self._image = image
            self._thumb_image = thumb_image  # type: ignore[attr-defined]
            self.create_image(0, 0, image=image, anchor="nw")
            self.create_image(left, top, image=thumb_image, anchor="nw")

        def _enter(self, _event: tk.Event) -> None:
            self.hovered = True
            self._draw()

        def _leave(self, _event: tk.Event) -> None:
            self.hovered = False
            if not self.dragging:
                self._draw()

        def _press(self, event: tk.Event) -> str:
            left, top, thumb_width, thumb_height = self._thumb_geometry()
            if top <= event.y <= top + thumb_height and left <= event.x <= left + thumb_width:
                self.dragging = True
                self.drag_offset = event.y - top
            elif event.y < top:
                self.command("scroll", -1, "pages")
            else:
                self.command("scroll", 1, "pages")
            self._draw()
            return "break"

        def _drag(self, event: tk.Event) -> str:
            if not self.dragging:
                return "break"
            height = max(1, self.winfo_height())
            margin = 3
            track_height = max(1, height - margin * 2)
            page = max(0.02, min(1.0, self.last - self.first))
            thumb_height = min(track_height, max(34, round(track_height * page)))
            travel = max(1, track_height - thumb_height)
            new_top = max(margin, min(margin + travel, event.y - self.drag_offset))
            fraction = ((new_top - margin) / travel) * max(0.0, 1.0 - page)
            self.command("moveto", f"{fraction:.6f}")
            return "break"

        def _release(self, _event: tk.Event) -> str:
            self.dragging = False
            self._draw()
            return "break"

        def _wheel(self, event: tk.Event) -> str:
            if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0:
                self.command("scroll", -3, "units")
            else:
                self.command("scroll", 3, "units")
            return "break"

    def rounded_button(parent: tk.Widget, text: str, command: Callable[[], None], variant: str) -> RoundedButton:
        return RoundedButton(parent, text=text, command=command, variant=variant, background=panel)

    def slim_scrollbar(parent: tk.Widget, command: Callable[..., object], background: str) -> SlimScrollbar:
        return SlimScrollbar(parent, command=command, background=background)

    def make_swatch(name: str, color: str) -> tk.PhotoImage:
        if name in image_cache:
            return image_cache[name]
        size = GUI_ICON_SIZE
        inset = max(4, size // 8)
        image = tk.PhotoImage(width=size, height=size)
        image.put(colors["swatch_bg"], to=(0, 0, size, size))
        image.put(color, to=(inset, inset, size - inset, size - inset))
        image.put("#ffffff", to=(inset + 8, inset + 10, size - inset - 8, size - inset - 6))
        image.put(color, to=(inset + 12, inset + 13, size - inset - 12, size - inset - 9))
        image_cache[name] = image
        return image

    def generated_app_icon(name: str, kind: str, base_color: str) -> tk.PhotoImage:
        cache_key = f"generated:{kind}:{name}:{base_color}"
        if cache_key in image_cache:
            return image_cache[cache_key]
        size = GUI_ICON_SIZE
        image = tk.PhotoImage(width=size, height=size)
        image.put(colors["swatch_bg"], to=(0, 0, size, size))
        image.put(base_color, to=(4, 4, size - 4, size - 4))
        image.put("#ffffff", to=(12, 14, size - 12, size - 11))
        image.put("#fff7ed", to=(12, 25, size - 12, size - 8))
        digest = hashlib.sha256(f"{kind}:{name}".encode("utf-8")).digest()
        palette = ("#f97316", "#0f766e", "#2563eb", "#7c3aed", "#16a34a", "#dc2626")
        accent_one = palette[digest[0] % len(palette)]
        accent_two = palette[digest[1] % len(palette)]
        image.put(accent_one, to=(16, 18, 24, 22))
        image.put(accent_two, to=(26, 18, size - 16, 22))
        image.put(base_color, to=(16, 29, size - 16, 33))
        image_cache[cache_key] = image
        return image

    def app_kind_color(kind: str) -> str:
        colors = {
            "apt": "#ea580c",
            "deb": "#ea580c",
            "snap": "#7c3aed",
            "flatpak": "#0f766e",
            "portable": "#f59e0b",
            "archive": "#f59e0b",
            "directory": "#f59e0b",
            "launcher": "#6b7280",
        }
        return colors.get(kind, accent)

    def fallback_icon(app: ManagedApp) -> tk.PhotoImage:
        return generated_app_icon(app.name or app.kind, app.kind, app_kind_color(app.kind))

    def scaled_photo_image(icon_path: Path) -> tk.PhotoImage | None:
        try:
            image = tk.PhotoImage(file=str(icon_path))
            max_dim = max(image.width(), image.height())
            if 0 < max_dim <= GUI_ICON_SIZE // 2:
                factor = max(1, min(3, GUI_ICON_SIZE // max_dim))
                if factor > 1:
                    image = image.zoom(factor, factor)
                    max_dim = max(image.width(), image.height())
            if max_dim > GUI_ICON_SIZE + 8:
                factor = max(1, (max_dim + GUI_ICON_SIZE - 1) // GUI_ICON_SIZE)
                image = image.subsample(factor, factor)
            return image
        except tk.TclError:
            return None

    def rasterized_gui_icon_path(icon_path: Path, *, create: bool = True) -> Path | None:
        suffix = icon_path.suffix.lower()
        if suffix not in {".svg", ".xpm"}:
            return None
        try:
            icon_stat = icon_path.stat()
            resolved_icon = icon_path.resolve()
        except OSError:
            return None
        cache_dir = paths.metadata_dir / "gui-icons"
        digest = hashlib.sha256(f"{resolved_icon}:{icon_stat.st_mtime_ns}:{icon_stat.st_size}".encode("utf-8")).hexdigest()[:16]
        target = cache_dir / f"{slugify(icon_path.stem, 'icon')}-{GUI_ICON_SIZE}-{digest}.png"
        if target.exists() and target.stat().st_size > 0:
            return target
        if not create:
            return None

        commands: list[list[str]] = []
        rsvg_convert = shutil.which("rsvg-convert")
        if suffix == ".svg" and rsvg_convert:
            commands.append([rsvg_convert, "-w", str(GUI_ICON_SIZE), "-h", str(GUI_ICON_SIZE), "-f", "png", "-o", str(target), str(icon_path)])
        magick = shutil.which("magick")
        if magick:
            commands.append([magick, str(icon_path), "-resize", f"{GUI_ICON_SIZE}x{GUI_ICON_SIZE}", str(target)])
        legacy_convert = shutil.which("convert")
        if legacy_convert:
            commands.append([legacy_convert, str(icon_path), "-resize", f"{GUI_ICON_SIZE}x{GUI_ICON_SIZE}", str(target)])

        if not commands:
            return None
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        for command in commands:
            try:
                completed = subprocess.run(command, text=True, capture_output=True, check=False, timeout=4)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if completed.returncode == 0 and target.exists() and target.stat().st_size > 0:
                return target
            target.unlink(missing_ok=True)
        return None

    def load_gui_icon(icon_path: Path, *, allow_rasterize: bool = True) -> tk.PhotoImage | None:
        if icon_path.suffix.lower() in GUI_ICON_SUFFIXES:
            return scaled_photo_image(icon_path)
        rasterized = rasterized_gui_icon_path(icon_path, create=allow_rasterize)
        if rasterized:
            return scaled_photo_image(rasterized)
        return None

    def gui_icon(app: ManagedApp) -> tk.PhotoImage:
        icon_value = app.icon.strip()
        cache_key = f"icon:{icon_value}" if icon_value else f"fallback:{app.kind}"
        if cache_key in image_cache:
            return image_cache[cache_key]
        icon_path = (
            resolve_icon_path(
                icon_value,
                extra_roots=(paths.icons_dir,),
                preferred_suffixes=GUI_ICON_PREFERRED_SUFFIXES,
                deep_search=False,
            )
            if icon_value
            else None
        )
        if icon_path:
            image = load_gui_icon(icon_path, allow_rasterize=False)
            if image:
                image_cache[cache_key] = image
                return image
        image = fallback_icon(app)
        image_cache[cache_key] = image
        return image

    def append_log(text: str, tag: str = "log") -> None:
        log_text.configure(state="normal")
        log_text.insert("end", text, tag)
        log_text.see("end")
        log_text.configure(state="disabled")

    def set_status(text: str) -> None:
        status_var.set(text)

    progress_state: dict[str, float | str] = {"mode": "idle", "current": 0.0, "total": 1.0, "phase": 0.0}
    progress_animation: list[str | None] = [None]
    progress_canvases: list[tk.Canvas] = []

    def draw_loading_bar() -> None:
        for canvas in progress_canvases:
            try:
                width = max(canvas.winfo_width(), 240)
                height = max(canvas.winfo_height(), 20)
            except tk.TclError:
                continue
            canvas.delete("all")
            canvas.create_rectangle(0, 0, width, height, fill=accent_soft, outline=accent_line)
            draw_loading_fill(canvas, width, height)

    def draw_loading_fill(canvas: tk.Canvas, width: int, height: int) -> None:
        mode = str(progress_state["mode"])
        if mode == "indeterminate":
            segment = max(80, width // 3)
            phase = int(float(progress_state["phase"])) % (width + segment)
            x0 = phase - segment
            x1 = phase
            canvas.create_rectangle(max(0, x0), 0, min(width, x1), height, fill=accent, outline="")
            tail = x0 + segment // 2
            if 0 <= tail <= width:
                canvas.create_rectangle(max(0, tail), 0, min(width, x1), height, fill=accent_dark, outline="")
        elif mode == "determinate":
            total = max(float(progress_state["total"]), 1.0)
            current = max(0.0, min(float(progress_state["current"]), total))
            fill_width = int(width * (current / total))
            if fill_width > 0:
                canvas.create_rectangle(0, 0, fill_width, height, fill=accent, outline="")

    def stop_loading_animation() -> None:
        if progress_animation[0] is not None:
            with contextlib.suppress(tk.TclError):
                root.after_cancel(progress_animation[0])
        progress_animation[0] = None

    def animate_loading_bar() -> None:
        progress_state["phase"] = float(progress_state["phase"]) + 16.0
        draw_loading_bar()
        if progress_state["mode"] == "indeterminate":
            progress_animation[0] = root.after(55, animate_loading_bar)

    def start_loading_animation() -> None:
        stop_loading_animation()
        draw_loading_bar()
        progress_animation[0] = root.after(55, animate_loading_bar)

    busy_state = {"busy": False}
    update_controls_ready = {"ready": False}

    def selected_update_count() -> int:
        return len([item for item in remove_tree.selection() if item in managed_item_apps and managed_item_apps[item].update_available])

    def total_update_count() -> int:
        return sum(1 for app in all_installed_rows if app.update_available)

    def refresh_update_button_states() -> None:
        if not update_controls_ready["ready"]:
            return
        if busy_state["busy"] or update_state["running"]:
            update_selected_btn.configure(state="disabled")
            update_all_btn.configure(state="disabled")
            return
        update_selected_btn.configure(state="normal" if selected_update_count() else "disabled")
        update_all_btn.configure(state="normal" if total_update_count() else "disabled")

    def set_busy(busy: bool) -> None:
        busy_state["busy"] = busy
        state = "disabled" if busy else "normal"
        for button in action_buttons:
            button.configure(state=state)
        if not busy:
            refresh_update_button_states()
        if busy:
            progress_percent_var.set("Working")
            progress_state.update({"mode": "indeterminate", "current": 0.0, "total": 1.0, "phase": 0.0})
            start_loading_animation()
        else:
            stop_loading_animation()
            draw_loading_bar()

    def set_progress(current: float, total: int, label: str = "") -> None:
        stop_loading_animation()
        maximum = max(total, 1)
        value = max(0, min(current, maximum))
        progress_state.update({"mode": "determinate", "current": float(value), "total": float(maximum)})
        draw_loading_bar()
        progress_percent_var.set(f"{round((value / maximum) * 100)}%")
        if label:
            set_status(label)

    def set_activity(label: str) -> None:
        progress_percent_var.set("Working")
        progress_state.update({"mode": "indeterminate", "current": 0.0, "total": 1.0})
        set_status(label)
        start_loading_animation()

    def open_apps_folder() -> None:
        paths.launchers_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["xdg-open", str(paths.launchers_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def refresh_install_list() -> None:
        install_list.delete(0, "end")
        for target in install_targets:
            info = detect_target(target)
            install_list.insert("end", f"{info.label}: {info.detail}")
        install_count_var.set(f"{len(install_targets)} opened")

    def package_target() -> str | None:
        name = package_var.get().strip()
        return autodetect_text_target(name)

    def selected_install_targets() -> list[str]:
        targets = list(install_targets)
        package = package_target()
        if package:
            targets.append(package)
        return targets

    def trusted_installer_targets(targets: list[str]) -> list[str]:
        trusted_targets: list[str] = []
        if not trust_var.get() or dry_run_var.get():
            return trusted_targets
        for target in targets:
            info = detect_target(target)
            path = Path(info.target).expanduser()
            if info.kind == "installer-or-binary" and path.name.lower().endswith((".run", ".bin", ".sh")):
                trusted_targets.append(str(path))
        return trusted_targets

    def confirm_trusted_installers(targets: list[str]) -> bool:
        trusted_targets = trusted_installer_targets(targets)
        if not trusted_targets:
            return True
        names = "\n".join(trusted_installer_summary(target) for target in trusted_targets[:8])
        if len(trusted_targets) > 8:
            names += f"\n...and {len(trusted_targets) - 8} more"
        return messagebox.askyesno(
            APP_NAME,
            "Installer scripts can change files on your system outside App Manager. "
            "Only continue if you trust where the file came from.\n\n"
            f"{names}\n\nRun these installer scripts?",
        )

    def refresh_remove_list() -> None:
        if scan_state["running"]:
            set_status("Still scanning apps")
            return
        scan_state["running"] = True
        managed_rows.clear()
        protected_rows.clear()
        all_managed_rows.clear()
        all_protected_rows.clear()
        app_search_text_cache.clear()
        if remove_tree.get_children():
            remove_tree.delete(*remove_tree.get_children())
        if protected_tree.get_children():
            protected_tree.delete(*protected_tree.get_children())
        remove_count_var.set("Scanning...")
        protected_count_var.set("Scanning...")
        refresh_update_button_states()
        cached_apps = UniversalInstaller(paths, dry_run=False).read_app_scan_cache()
        if cached_apps:
            apply_scanned_apps(cached_apps, cached=True)
            set_activity("Refreshing apps in the background")
        else:
            set_activity("Scanning installed apps")

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False)
                apps = installer.scan_installed_apps(sync_launchers=True)
                installer.write_app_scan_cache(apps)
                output_queue.put(("apps_scanned", apps))
            except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                output_queue.put(("apps_scan_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_scanned_apps(apps: list[ManagedApp], *, cached: bool = False) -> None:
        if not cached:
            scan_state["running"] = False
        app_search_text_cache.clear()
        all_installed_rows.clear()
        all_managed_rows.clear()
        all_protected_rows.clear()
        for app in apps:
            all_installed_rows.append(app)
            if app.protected:
                all_protected_rows.append(app)
            else:
                all_managed_rows.append(app)
        filter_app_lists()
        if cached:
            set_status("Showing cached apps while refreshing")
            return
        set_progress(1, 1, "Ready")
        start_update_check(apps)

    def fail_app_scan(message: str) -> None:
        scan_state["running"] = False
        if not all_managed_rows and not all_protected_rows:
            remove_count_var.set("Scan failed")
            protected_count_var.set("Scan failed")
        else:
            filter_app_lists()
        set_progress(1, 1, "Ready")
        append_log(f"\nApp scan failed: {message}\n", "error")

    def start_update_check(apps: list[ManagedApp]) -> None:
        updateable = [app for app in apps if app.kind in {"apt", "deb", "snap", "flatpak"} and app.remove_target]
        if update_state["running"] or not updateable:
            return
        update_state["running"] = True
        set_status("Checking for app updates")
        refresh_update_button_states()

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False)
                checked_apps = installer.mark_apps_with_updates(apps)
                installer.write_app_scan_cache(checked_apps)
                output_queue.put(("apps_updates_checked", checked_apps))
            except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                output_queue.put(("apps_update_check_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_update_checked_apps(apps: list[ManagedApp]) -> None:
        update_state["running"] = False
        app_search_text_cache.clear()
        all_installed_rows.clear()
        all_managed_rows.clear()
        all_protected_rows.clear()
        for app in apps:
            all_installed_rows.append(app)
            if app.protected:
                all_protected_rows.append(app)
            else:
                all_managed_rows.append(app)
        filter_app_lists()
        update_count = sum(1 for app in apps if app.update_available)
        if update_count:
            set_status(f"{update_count} app update(s) available")
            notify_updates_available(update_count)
        elif not scan_state["running"]:
            set_status("Ready")

    def fail_update_check(message: str) -> None:
        update_state["running"] = False
        refresh_update_button_states()
        if not scan_state["running"]:
            set_status("Ready")
        append_log(f"\nUpdate check failed: {message}\n", "error")

    def notify_desktop(summary: str, body: str) -> None:
        if not notify_updates_var.get():
            return
        notify_send = shutil.which("notify-send")
        if not notify_send:
            return
        try:
            subprocess.Popen(
                [
                    notify_send,
                    "-a",
                    APP_NAME,
                    "-i",
                    notification_icon_name(),
                    "-h",
                    f"string:desktop-entry:{APP_ID}",
                    summary or APP_NAME,
                    body,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return

    def notify_updates_available(count: int) -> None:
        if count == update_state["last_notified_count"]:
            return
        update_state["last_notified_count"] = count
        noun = "app has" if count == 1 else "apps have"
        notify_desktop(APP_NAME, f"{count} {noun} updates available.")

    def notify_driver_update_available() -> None:
        if driver_state["notified"]:
            return
        driver_state["notified"] = True
        notify_desktop(APP_NAME, "A recommended driver update is available.")

    def app_search_text(app: ManagedApp) -> str:
        cache_key = id(app)
        cached = app_search_text_cache.get(cache_key)
        if cached is not None:
            return cached
        haystack = " ".join(
            [
                app.name,
                " ".join(app.related_names),
                app.kind,
                app.source,
                app.remove_target,
                app.protected_reason,
                str(app.desktop_path or ""),
            ]
        ).lower()
        app_search_text_cache[cache_key] = haystack
        return haystack

    def app_matches(app: ManagedApp, query: str) -> bool:
        if not query:
            return True
        return query.lower() in app_search_text(app)

    def app_tree_tags(app: ManagedApp, visible_index: int) -> tuple[str, ...]:
        tags: list[str] = []
        if visible_index % 2:
            tags.append("alt")
        if app.update_available:
            tags.append("update")
        elif app.protected:
            tags.append("launcher")
        elif app.kind == "launcher":
            tags.append("launcher")
        return tuple(tags)

    def filter_app_lists(*_args: object) -> None:
        remove_query = remove_search_var.get().strip()
        protected_query = protected_search_var.get().strip()
        managed_rows.clear()
        protected_rows.clear()
        managed_item_apps.clear()
        protected_item_apps.clear()
        if remove_tree.get_children():
            remove_tree.delete(*remove_tree.get_children())
        if protected_tree.get_children():
            protected_tree.delete(*protected_tree.get_children())
        combined_apps = list(all_installed_rows)
        for app in combined_apps:
            if app_matches(app, remove_query):
                managed_rows.append(app)
                action = managed_app_status(app)
                related = app_related_text(app)
                if related:
                    action = f"{action} | {related}"
                item_id = f"managed-{len(managed_rows)}"
                managed_item_apps[item_id] = app
                remove_tree.insert(
                    "",
                    "end",
                    iid=item_id,
                    text=app_display_name(app),
                    image=gui_icon(app),
                    values=(app_source_label(app), action),
                    tags=app_tree_tags(app, len(managed_rows) - 1),
                )
        for app in all_protected_rows:
            if app_matches(app, protected_query):
                protected_rows.append(app)
                reason = app.protected_reason or "Most users should not remove this app."
                if app.update_available:
                    reason = f"Update available; {reason}"
                related = app_related_text(app)
                if related:
                    reason = f"{reason} | {related}"
                item_id = f"protected-{len(protected_rows)}"
                protected_item_apps[item_id] = app
                protected_tree.insert(
                    "",
                    "end",
                    iid=item_id,
                    text=app_display_name(app),
                    image=gui_icon(app),
                    values=(app_source_label(app), reason),
                    tags=app_tree_tags(app, len(protected_rows) - 1),
                )
        remove_count_var.set(f"{len(managed_rows)} of {len(combined_apps)} shown")
        protected_count_var.set(f"{len(protected_rows)} of {len(all_protected_rows)} shown")
        refresh_update_button_states()
        refresh_managed_selection_details()
        refresh_protected_selection_details()

    app_filter_after = {"id": None}

    def run_scheduled_app_filter() -> None:
        app_filter_after["id"] = None
        filter_app_lists()

    def schedule_app_filter(*_args: object) -> None:
        if app_filter_after["id"] is not None:
            with contextlib.suppress(tk.TclError):
                root.after_cancel(app_filter_after["id"])
        app_filter_after["id"] = root.after(180, run_scheduled_app_filter)

    def run_install_targets(targets: list[str], heading: str = "Install run") -> None:
        set_busy(True)
        set_activity(f"Installing 0 of {len(targets)}")
        append_log(f"\n{heading}\n", "heading")

        def worker() -> None:
            failures = 0
            already_installed = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_var.get(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_var.get(),
                trust_installers=trust_var.get(),
                trusted_installers_confirmed=True,
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(targets)
                for index, target in enumerate(targets, start=1):
                    output_queue.put(("activity", f"Installing {index} of {total}"))
                    print(f"\nTarget: {target}")
                    try:
                        result = installer.install(target)
                        print(f"OK: {result.message}")
                        if result.managed_path:
                            print(f"Managed path: {result.managed_path}")
                        for launcher in result.launchers:
                            print(f"App folder launcher: {launcher}")
                    except AppAlreadyInstalled as exc:
                        already_installed += 1
                        print(f"ALREADY INSTALLED: {exc}")
                    except InstallerError as exc:
                        failures += 1
                        print(f"ERROR: {exc}")
                    except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                        failures += 1
                        print(f"ERROR: Unexpected failure: {exc}")
                    output_queue.put(("progress", (index, total, f"Processed {index} of {total}")))
            output_queue.put(("install_done", {"failures": failures, "already_installed": already_installed}))

        threading.Thread(target=worker, daemon=True).start()

    def run_install() -> None:
        targets = selected_install_targets()
        if not targets:
            messagebox.showwarning(APP_NAME, "Open an app file with App Manager or enter an app name.")
            return
        if not confirm_trusted_installers(targets):
            return
        run_install_targets(targets)

    def run_remove() -> None:
        selection = remove_tree.selection()
        apps = [managed_item_apps[item] for item in selection if item in managed_item_apps]
        if not apps:
            messagebox.showwarning(APP_NAME, "Choose an app to remove.")
            return
        protected_selection = [app for app in apps if app.protected]
        if protected_selection:
            names = "\n".join(app.name for app in protected_selection[:8])
            if len(protected_selection) > 8:
                names += f"\n...and {len(protected_selection) - 8} more"
            if not messagebox.askyesno(
                APP_NAME,
                "These apps may be part of the desktop, drivers, operating system, dependencies, or tools most users should keep installed.\n\n"
                f"{names}\n\nRemove anyway?",
            ):
                return
        launcher_only = [app for app in apps if app.kind == "launcher"]
        if launcher_only:
            names = "\n".join(app.name for app in launcher_only[:8])
            if len(launcher_only) > 8:
                names += f"\n...and {len(launcher_only) - 8} more"
            if not messagebox.askyesno(
                APP_NAME,
                "These entries are shortcuts only. App Manager can remove or hide the launcher, "
                "but it may not uninstall the actual app.\n\n"
                f"{names}\n\nContinue?",
            ):
                return
        set_busy(True)
        set_activity(f"Removing 0 of {len(apps)}")
        append_log("\nRemove run\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_var.get(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_var.get(),
                trust_installers=trust_var.get(),
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(apps)
                for index, app in enumerate(apps, start=1):
                    output_queue.put(("activity", f"Removing {index} of {total}"))
                    try:
                        print(installer.remove_managed_app(app))
                    except InstallerError as exc:
                        failures += 1
                        print(f"ERROR: {exc}")
                    except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                        failures += 1
                        print(f"ERROR: Unexpected failure: {exc}")
                    output_queue.put(("progress", (index, total, f"Processed {index} of {total}")))
            output_queue.put(("remove_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def selected_update_apps() -> list[ManagedApp]:
        selected = [managed_item_apps[item] for item in remove_tree.selection() if item in managed_item_apps]
        return [
            app
            for app in selected
            if app.update_available and app.kind in {"apt", "deb", "snap", "flatpak"} and app.remove_target
        ]

    def all_update_apps() -> list[ManagedApp]:
        return [
            app
            for app in all_installed_rows
            if app.update_available and app.kind in {"apt", "deb", "snap", "flatpak"} and app.remove_target
        ]

    def run_update_apps(apps: list[ManagedApp], label: str) -> None:
        if not apps:
            messagebox.showwarning(APP_NAME, "No updateable package-managed apps are selected.")
            return
        set_busy(True)
        set_activity(f"Updating 0 of {len(apps)}")
        append_log(f"\n{label}\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_var.get(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_var.get(),
                trust_installers=trust_var.get(),
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(apps)
                output_queue.put(("activity", f"Updating {total} app(s)"))
                try:
                    updated, failures = installer.update_apps_batch(apps)
                    skipped = total - updated
                    if skipped:
                        print(f"Skipped {skipped} app(s) that do not support automatic updates.")
                except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                    failures = total
                    print(f"ERROR: Unexpected failure: {exc}")
                output_queue.put(("progress", (total, total, f"Updated {total - failures} of {total}")))
            output_queue.put(("update_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def run_update_selected() -> None:
        if update_state["running"]:
            messagebox.showinfo(APP_NAME, "Still checking for updates. Try again in a moment.")
            return
        apps = selected_update_apps()
        if not apps:
            messagebox.showinfo(APP_NAME, "No selected apps are marked as needing updates.")
            return
        run_update_apps(apps, "Update selected apps")

    def run_update_all() -> None:
        if update_state["running"]:
            messagebox.showinfo(APP_NAME, "Still checking for updates. Try again in a moment.")
            return
        apps = all_update_apps()
        if not apps:
            messagebox.showinfo(APP_NAME, "No apps are marked as needing updates.")
            return
        run_update_apps(apps, "Update all available updates")

    def run_remove_protected() -> None:
        selection = protected_tree.selection()
        apps = [protected_item_apps[item] for item in selection if item in protected_item_apps]
        if not apps:
            messagebox.showwarning(APP_NAME, "Choose a protected app first.")
            return
        names = "\n".join(app.name for app in apps[:8])
        if len(apps) > 8:
            names += f"\n...and {len(apps) - 8} more"
        if not messagebox.askyesno(
            APP_NAME,
            "These apps may be part of the desktop, drivers, operating system, dependencies, or tools most users should not remove.\n\n"
            f"{names}\n\nRemove anyway?",
        ):
            return
        set_busy(True)
        set_activity(f"Removing 0 of {len(apps)}")
        append_log("\nProtected remove run\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_var.get(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_var.get(),
                trust_installers=trust_var.get(),
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(apps)
                for index, app in enumerate(apps, start=1):
                    output_queue.put(("activity", f"Removing {index} of {total}"))
                    try:
                        print(installer.remove_managed_app(app))
                    except InstallerError as exc:
                        failures += 1
                        print(f"ERROR: {exc}")
                    except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                        failures += 1
                        print(f"ERROR: Unexpected failure: {exc}")
                    output_queue.put(("progress", (index, total, f"Processed {index} of {total}")))
            output_queue.put(("remove_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def set_driver_text(text: str) -> None:
        driver_full_text["text"] = text
        filter_driver_text()

    def apply_driver_scan(text: str, *, notify: bool = True) -> None:
        set_driver_text(text)
        if UniversalInstaller(paths).driver_update_needed(text):
            set_status("Recommended driver update available")
            if notify:
                notify_driver_update_available()

    def filter_driver_text(*_args: object) -> None:
        text = driver_full_text["text"]
        query = drivers_search_var.get().strip().lower()
        if query:
            lines = [line for line in text.splitlines() if query in line.lower()]
            text = "\n".join(lines) if lines else "No driver lines match your search."
        drivers_text.configure(state="normal")
        drivers_text.delete("1.0", "end")
        drivers_text.insert("1.0", text)
        drivers_text.configure(state="disabled")

    driver_filter_after = {"id": None}

    def run_scheduled_driver_filter() -> None:
        driver_filter_after["id"] = None
        filter_driver_text()

    def schedule_driver_filter(*_args: object) -> None:
        if driver_filter_after["id"] is not None:
            with contextlib.suppress(tk.TclError):
                root.after_cancel(driver_filter_after["id"])
        driver_filter_after["id"] = root.after(120, run_scheduled_driver_filter)

    def run_driver_action(action: str) -> None:
        set_busy(True)
        set_activity("Checking drivers" if action == "scan" else "Working with drivers")
        append_log(f"\nDriver action: {action}\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(paths, dry_run=dry_run_var.get(), gui_auth=True)
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                try:
                    if action == "scan":
                        output_queue.put(("drivers", installer.scan_drivers()))
                    elif action == "install":
                        print(installer.install_recommended_drivers())
                        output_queue.put(("drivers", installer.scan_drivers()))
                    elif action == "native":
                        print(installer.open_native_driver_manager())
                except InstallerError as exc:
                    failures += 1
                    print(f"ERROR: {exc}")
                except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                    failures += 1
                    print(f"ERROR: Unexpected failure: {exc}")
            output_queue.put(("drivers_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def start_driver_update_check() -> None:
        if driver_state["running"]:
            return
        driver_state["running"] = True

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False)
                output_queue.put(("drivers_checked", installer.scan_drivers()))
            except Exception as exc:  # pragma: no cover - defensive GUI boundary.
                output_queue.put(("drivers_check_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_advanced() -> None:
        if advanced_var.get():
            main.columnconfigure(1, weight=2)
            advanced_panel.grid()
            advanced_btn.configure(text="Hide Advanced")
        else:
            advanced_panel.grid_remove()
            main.columnconfigure(1, weight=0)
            advanced_btn.configure(text="Advanced")
        root.update_idletasks()
        draw_loading_bar()

    def set_fullscreen(enabled: bool) -> None:
        fullscreen_state["active"] = enabled
        try:
            root.attributes("-fullscreen", enabled)
        except tk.TclError:
            if enabled:
                with contextlib.suppress(tk.TclError):
                    root.state("zoomed")
            else:
                with contextlib.suppress(tk.TclError):
                    root.state("normal")
        root.update_idletasks()
        draw_loading_bar()

    def toggle_fullscreen(_event: object | None = None) -> str:
        set_fullscreen(not fullscreen_state["active"])
        return "break"

    def exit_fullscreen(_event: object | None = None) -> str:
        if fullscreen_state["active"]:
            set_fullscreen(False)
            return "break"
        return ""

    def finish_work(event: str, payload: object) -> None:
        if isinstance(payload, dict):
            failures = int(payload.get("failures", 0))
            already_installed = int(payload.get("already_installed", 0))
        else:
            failures = int(payload)
            already_installed = 0
        set_progress(1, 1, "Finished")
        set_busy(False)
        refresh_remove_list()
        if event == "install_done" and not failures and not already_installed and not dry_run_var.get():
            install_targets.clear()
            refresh_install_list()
            package_var.set("")
        completion_message = install_completion_message(failures, already_installed)
        if failures:
            root.exit_code = 1  # type: ignore[attr-defined]
            append_log(f"\n{completion_message}\n", "error")
            messagebox.showwarning(APP_NAME, completion_message)
        elif already_installed:
            append_log(f"\n{completion_message}\n", "error")
            messagebox.showinfo(APP_NAME, completion_message)
        else:
            append_log(f"\n{completion_message}\n", "success")
            if event != "drivers_done":
                messagebox.showinfo(APP_NAME, completion_message)
        if not scan_state["running"]:
            set_status("Ready")

    def poll_queue() -> None:
        try:
            while True:
                event, payload = output_queue.get_nowait()
                if event == "status":
                    set_status(str(payload))
                elif event == "activity":
                    set_activity(str(payload))
                elif event == "progress":
                    current, total, label = payload  # type: ignore[misc]
                    set_progress(float(current), int(total), str(label))
                elif event == "drivers":
                    apply_driver_scan(str(payload))
                elif event == "drivers_checked":
                    driver_state["running"] = False
                    apply_driver_scan(str(payload))
                elif event == "drivers_check_failed":
                    driver_state["running"] = False
                    append_log(f"\nDriver update check failed: {payload}\n", "error")
                elif event == "apps_scanned":
                    apply_scanned_apps(payload)  # type: ignore[arg-type]
                elif event == "apps_scan_failed":
                    fail_app_scan(str(payload))
                elif event == "apps_updates_checked":
                    apply_update_checked_apps(payload)  # type: ignore[arg-type]
                elif event == "apps_update_check_failed":
                    fail_update_check(str(payload))
                elif event == "store_results":
                    query, results = payload  # type: ignore[misc]
                    set_busy(False)
                    populate_store_results(results, str(query))  # type: ignore[arg-type]
                elif event == "store_search_failed":
                    fail_store_search(str(payload))
                elif event in {"install_done", "remove_done", "update_done", "drivers_done"}:
                    finish_work(event, payload)
                else:
                    append_log(str(payload), event)
        except queue.Empty:
            pass
        root.after(100, poll_queue)

    def make_page_header(parent: tk.Widget, title: str, subtitle: str, count_var: tk.StringVar | None = None) -> tk.Frame:
        header = tk.Frame(parent, bg=panel)
        header.columnconfigure(0, weight=1)
        title_box = tk.Frame(header, bg=panel)
        title_box.grid(row=0, column=0, sticky="ew")
        ttk.Label(title_box, text=title, style="PageTitle.TLabel").pack(anchor="w")
        ttk.Label(title_box, text=subtitle, style="PageSubtitle.TLabel").pack(anchor="w", pady=(2, 0))
        if count_var is not None:
            tk.Label(
                header,
                textvariable=count_var,
                bg=chip_bg,
                fg=chip_fg,
                font=(ui_font, 10, "bold"),
                padx=12,
                pady=5,
            ).grid(row=0, column=1, sticky="ne", padx=(16, 0), pady=(2, 0))
        return header

    def make_search_row(parent: tk.Widget, variable: tk.StringVar) -> ttk.Entry:
        shell = tk.Frame(parent, bg=panel_alt, highlightbackground=line, highlightthickness=1, padx=12, pady=8)
        shell.columnconfigure(1, weight=1)
        tk.Label(shell, text="Search", bg=panel_alt, fg=muted, font=(ui_font, 10, "bold")).grid(row=0, column=0, sticky="w", padx=(0, 10))
        entry = ttk.Entry(shell, textvariable=variable, style="Search.TEntry")
        entry.grid(row=0, column=1, sticky="ew")
        return entry

    def app_detail_meta(app: ManagedApp) -> str:
        parts = [app_source_label(app), managed_app_status(app)]
        if app.remove_target:
            parts.append(app.remove_target)
        related = app_related_text(app)
        if related:
            parts.append(related)
        detail = "  |  ".join(part for part in parts if part)
        if app.protected:
            reason = app.protected_reason or "Most users should keep this installed."
            detail = f"{detail}\n{reason}" if detail else reason
        return detail

    def protected_detail_meta(app: ManagedApp) -> str:
        reason = app.protected_reason or "Most users should keep this installed."
        parts = [app_source_label(app)]
        if app.remove_target:
            parts.append(app.remove_target)
        return f"{'  |  '.join(parts)}\n{reason}"

    def set_detail_icon(label: tk.Label, image: tk.PhotoImage | None) -> None:
        if image is None:
            label.configure(image="", text="")
            label._app_manager_detail_icon = None  # type: ignore[attr-defined]
            return
        label.configure(image=image, text="")
        label._app_manager_detail_icon = image  # type: ignore[attr-defined]

    def detail_strip(parent: tk.Widget, title_var: tk.StringVar, meta_var: tk.StringVar) -> tuple[tk.Frame, tk.Label]:
        strip = tk.Frame(parent, bg=detail_bg, highlightbackground=line, highlightthickness=1, padx=12, pady=10)
        strip.columnconfigure(1, weight=1)
        icon_label = tk.Label(strip, bg=detail_bg, bd=0)
        icon_label.grid(row=0, column=0, sticky="nw", padx=(0, 12))
        text_box = tk.Frame(strip, bg=detail_bg)
        text_box.grid(row=0, column=1, sticky="ew")
        tk.Label(text_box, textvariable=title_var, bg=detail_bg, fg=ink, anchor="w", font=(ui_font, 12, "bold")).pack(fill="x", anchor="w")
        tk.Label(text_box, textvariable=meta_var, bg=detail_bg, fg=muted, anchor="w", justify="left", font=(ui_font, 9), wraplength=720).pack(fill="x", anchor="w", pady=(3, 0))
        return strip, icon_label

    container = ttk.Frame(root, padding=0)
    container.pack(fill="both", expand=True)

    header = tk.Frame(container, bg=header_bg, padx=22, pady=14, highlightbackground=line, highlightthickness=1)
    header.pack(fill="x")
    header.columnconfigure(1, weight=1)
    if window_icon is not None:
        header_icon = window_icon.subsample(2, 2)
        root._app_manager_header_icon = header_icon  # type: ignore[attr-defined]
        tk.Label(header, image=header_icon, bg=header_bg, bd=0).grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 12))
    title_area = tk.Frame(header, bg=header_bg)
    title_area.grid(row=0, column=1, sticky="ew")
    ttk.Label(title_area, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
    ttk.Label(title_area, text="Browse, install, update, and remove apps.", style="Subtitle.TLabel").pack(anchor="w")
    advanced_var = tk.BooleanVar(value=False)
    advanced_btn = ttk.Checkbutton(header, text="Advanced", variable=advanced_var, command=toggle_advanced, style="Header.TCheckbutton")
    advanced_btn.grid(row=0, column=3, rowspan=2, sticky="ne", padx=(16, 0))

    loading_strip = tk.Frame(header, bg=status_bg, padx=12, pady=8, highlightbackground=accent_line, highlightthickness=1)
    loading_strip.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(10, 0))
    loading_strip.columnconfigure(1, weight=1)
    tk.Label(
        loading_strip,
        text="Status",
        bg=status_bg,
        fg=accent_dark,
        font=(ui_font, 10, "bold"),
    ).grid(row=0, column=0, sticky="w", padx=(0, 12))
    tk.Label(
        loading_strip,
        textvariable=status_var,
        bg=status_bg,
        fg=ink,
        font=(ui_font, 10, "bold"),
    ).grid(row=0, column=1, sticky="w")
    tk.Label(
        loading_strip,
        textvariable=progress_percent_var,
        bg=status_bg,
        fg=accent_dark,
        font=(ui_font, 10, "bold"),
    ).grid(row=0, column=2, sticky="e", padx=(12, 0))
    top_progress_canvas = tk.Canvas(loading_strip, height=14, bg=status_bg, highlightthickness=0, bd=0)
    top_progress_canvas.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(7, 0))
    progress_canvases.append(top_progress_canvas)
    top_progress_canvas.bind("<Configure>", lambda _event: draw_loading_bar())

    main = ttk.Frame(container, padding=12)
    main.pack(fill="both", expand=True)
    main.columnconfigure(0, weight=1)
    main.columnconfigure(1, weight=0)
    main.rowconfigure(0, weight=1)

    workspace = ttk.Frame(main, style="Surface.TFrame")
    workspace.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
    workspace.columnconfigure(1, weight=1)
    workspace.rowconfigure(0, weight=1)

    nav = tk.Frame(workspace, bg=panel_alt, width=170, padx=12, pady=14, highlightbackground=line, highlightthickness=1)
    nav.grid(row=0, column=0, sticky="nsw", padx=(0, 12))
    nav.grid_propagate(False)
    tk.Label(nav, text="Sections", bg=panel_alt, fg=muted, anchor="w", font=(ui_font, 9, "bold")).pack(fill="x", padx=8, pady=(0, 8))

    content_shell = tk.Frame(workspace, bg=panel, highlightbackground=line, highlightthickness=1)
    content_shell.grid(row=0, column=1, sticky="nsew")
    content_shell.columnconfigure(0, weight=1)
    content_shell.rowconfigure(0, weight=1)
    content_area = ttk.Frame(content_shell, style="Panel.TFrame")
    content_area.grid(row=0, column=0, sticky="nsew")
    content_area.columnconfigure(0, weight=1)
    content_area.rowconfigure(0, weight=1)

    page_frames: dict[str, ttk.Frame] = {}
    nav_buttons: dict[str, tuple[tk.Frame, tk.Frame, tk.Label, tk.Label]] = {}
    selected_page = {"key": ""}

    def make_page(key: str) -> ttk.Frame:
        page = ttk.Frame(content_area, style="Panel.TFrame", padding=14)
        page.grid(row=0, column=0, sticky="nsew")
        page.grid_remove()
        page_frames[key] = page
        return page

    def paint_nav_item(key: str, *, hover: bool = False) -> None:
        if key not in nav_buttons:
            return
        container_widget, rail_widget, title_widget, caption_widget = nav_buttons[key]
        selected = selected_page["key"] == key
        item_bg = panel if selected else (accent_soft if hover else panel_alt)
        title_fg = accent if selected else ink
        caption_fg = accent_dark if selected else muted
        rail_fg = accent if selected else item_bg
        for widget in (container_widget, title_widget, caption_widget):
            widget.configure(bg=item_bg)
        rail_widget.configure(bg=rail_fg)
        title_widget.configure(fg=title_fg)
        caption_widget.configure(fg=caption_fg)

    def show_page(key: str) -> None:
        if key not in page_frames:
            return
        selected_page["key"] = key
        for page_key, page in page_frames.items():
            if page_key == key:
                page.grid()
            else:
                page.grid_remove()
            paint_nav_item(page_key)
        root.update_idletasks()
        draw_loading_bar()

    def add_nav_item(key: str, title: str, caption: str) -> None:
        item = tk.Frame(nav, bg=panel_alt, cursor="hand2", padx=0, pady=0)
        item.pack(fill="x", pady=4)
        item.columnconfigure(1, weight=1)
        rail = tk.Frame(item, bg=panel_alt, width=3)
        rail.grid(row=0, column=0, rowspan=2, sticky="nsw")
        title_label = tk.Label(item, text=title, bg=panel_alt, fg=ink, anchor="w", font=(ui_font, 11, "bold"), padx=12, pady=6)
        title_label.grid(row=0, column=1, sticky="ew")
        caption_label = tk.Label(item, text=caption, bg=panel_alt, fg=muted, anchor="w", font=(ui_font, 9), padx=12, pady=0)
        caption_label.grid(row=1, column=1, sticky="ew", pady=(0, 8))
        nav_buttons[key] = (item, rail, title_label, caption_label)
        for widget in (item, rail, title_label, caption_label):
            widget.bind("<Button-1>", lambda _event, page_key=key: show_page(page_key))
            widget.bind("<Enter>", lambda _event, page_key=key: paint_nav_item(page_key, hover=True))
            widget.bind("<Leave>", lambda _event, page_key=key: paint_nav_item(page_key))

    add_nav_item("install", "Install", "Add apps")
    add_nav_item("apps", "Installed Apps", "Manage")
    add_nav_item("drivers", "Drivers", "Hardware")

    install_tab = make_page("install")
    install_tab.columnconfigure(0, weight=1)
    install_tab.rowconfigure(2, weight=1)

    install_count_var = tk.StringVar(value="0 opened")
    make_page_header(
        install_tab,
        "Install",
        "Open app files from the file manager or install by package name.",
        install_count_var,
    ).grid(row=0, column=0, sticky="ew", pady=(0, 14))
    install_file_row = ttk.Frame(install_tab, style="Panel.TFrame")
    install_file_row.grid(row=1, column=0, sticky="ew", pady=(0, 10))
    install_file_row.columnconfigure(0, weight=1)
    ttk.Label(install_file_row, text="Use your file manager's Open With action for local app files.", style="Muted.TLabel").grid(row=0, column=0, sticky="w")

    install_list_frame = ttk.Frame(install_tab, style="Panel.TFrame")
    install_list_frame.grid(row=2, column=0, sticky="nsew")
    install_list_frame.rowconfigure(0, weight=1)
    install_list_frame.columnconfigure(0, weight=1)
    install_list = tk.Listbox(
        install_list_frame,
        activestyle="none",
        bg=list_bg,
        fg=ink,
        font=(ui_font, 11),
        highlightthickness=1,
        highlightbackground=line,
        relief="flat",
        selectbackground=list_select,
        selectforeground=ink,
    )
    install_scroll = slim_scrollbar(install_list_frame, install_list.yview, list_bg)
    install_list.configure(yscrollcommand=install_scroll.set)
    install_list.grid(row=0, column=0, sticky="nsew")
    install_scroll.grid(row=0, column=1, sticky="ns")

    package_frame = ttk.Frame(install_tab, style="Panel.TFrame")
    package_frame.grid(row=3, column=0, sticky="ew", pady=(14, 0))
    package_frame.columnconfigure(1, weight=1)
    ttk.Label(package_frame, text="App name", style="Panel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8))
    package_var = tk.StringVar()
    package_entry = ttk.Entry(package_frame, textvariable=package_var)
    package_entry.grid(row=0, column=1, sticky="ew")
    package_entry.bind("<Return>", lambda _event: run_install())

    install_btn = rounded_button(install_tab, "Install", run_install, "Accent")
    install_btn.grid(row=4, column=0, sticky="e", pady=(14, 0))

    remove_tab = make_page("apps")
    remove_tab.columnconfigure(0, weight=1)
    remove_tab.rowconfigure(2, weight=1)

    remove_count_var = tk.StringVar(value="0 installed")
    make_page_header(
        remove_tab,
        "Installed Apps",
        "Installed apps, updates, and clearly marked protected system items.",
        remove_count_var,
    ).grid(row=0, column=0, sticky="ew", pady=(0, 14))

    remove_search_var = tk.StringVar()
    remove_search = make_search_row(remove_tab, remove_search_var)
    remove_search.master.grid(row=1, column=0, sticky="ew", pady=(0, 10))
    remove_search.insert(0, "")
    remove_search_var.trace_add("write", schedule_app_filter)

    remove_list_frame = ttk.Frame(remove_tab, style="Panel.TFrame")
    remove_list_frame.grid(row=2, column=0, sticky="nsew")
    remove_list_frame.rowconfigure(0, weight=1)
    remove_list_frame.columnconfigure(0, weight=1)
    remove_tree = ttk.Treeview(
        remove_list_frame,
        columns=("source", "action"),
        show="tree headings",
        selectmode="extended",
        style="App.Treeview",
    )
    remove_tree.heading("#0", text="App")
    remove_tree.heading("source", text="Type")
    remove_tree.heading("action", text="Status")
    remove_tree.column("#0", width=430, minwidth=260, stretch=True)
    remove_tree.column("source", width=120, minwidth=90, stretch=False)
    remove_tree.column("action", width=180, minwidth=130, stretch=False)
    remove_tree.tag_configure("alt", background=colors["list_alt"])
    remove_tree.tag_configure("update", background=accent_soft, foreground=ink)
    remove_tree.tag_configure("launcher", foreground=muted)
    remove_scroll = slim_scrollbar(remove_list_frame, remove_tree.yview, list_bg)
    remove_tree.configure(yscrollcommand=remove_scroll.set)
    remove_tree.grid(row=0, column=0, sticky="nsew")
    remove_scroll.grid(row=0, column=1, sticky="ns")
    remove_tree.bind("<<TreeviewSelect>>", lambda _event: refresh_managed_selection_details())

    managed_detail_title_var = tk.StringVar(value="No app selected")
    managed_detail_meta_var = tk.StringVar(value="Choose an app to see its source, update state, and uninstall target.")
    managed_detail, managed_detail_icon = detail_strip(remove_tab, managed_detail_title_var, managed_detail_meta_var)
    managed_detail.grid(row=3, column=0, sticky="ew", pady=(10, 0))

    remove_actions = ttk.Frame(remove_tab, style="Panel.TFrame")
    remove_actions.grid(row=4, column=0, sticky="ew", pady=(12, 0))
    remove_selected_btn = rounded_button(remove_actions, "Remove", run_remove, "Danger")
    update_selected_btn = rounded_button(remove_actions, "Update Selected", run_update_selected, "Update")
    update_all_btn = rounded_button(remove_actions, "Update All", run_update_all, "Update")
    refresh_btn = rounded_button(remove_actions, "Refresh", refresh_remove_list, "Secondary")
    apps_folder_btn = rounded_button(remove_actions, "Open Folder", open_apps_folder, "Secondary")
    remove_selected_btn.pack(side="right")
    update_selected_btn.pack(side="right", padx=(0, 8))
    update_all_btn.pack(side="right", padx=(0, 8))
    refresh_btn.pack(side="right", padx=(0, 8))
    apps_folder_btn.pack(side="left")

    protected_tab = make_page("protected")
    protected_tab.columnconfigure(0, weight=1)
    protected_tab.rowconfigure(2, weight=1)

    protected_count_var = tk.StringVar(value="0 protected")
    make_page_header(
        protected_tab,
        "Protected Items",
        "System pieces, dependencies, drivers, and support tools to keep installed.",
        protected_count_var,
    ).grid(row=0, column=0, sticky="ew", pady=(0, 14))

    protected_search_var = tk.StringVar()
    protected_search = make_search_row(protected_tab, protected_search_var)
    protected_search.master.grid(row=1, column=0, sticky="ew", pady=(0, 10))
    protected_search_var.trace_add("write", schedule_app_filter)

    protected_list_frame = ttk.Frame(protected_tab, style="Panel.TFrame")
    protected_list_frame.grid(row=2, column=0, sticky="nsew")
    protected_list_frame.rowconfigure(0, weight=1)
    protected_list_frame.columnconfigure(0, weight=1)
    protected_tree = ttk.Treeview(
        protected_list_frame,
        columns=("source", "reason"),
        show="tree headings",
        selectmode="extended",
        style="App.Treeview",
    )
    protected_tree.heading("#0", text="App")
    protected_tree.heading("source", text="Type")
    protected_tree.heading("reason", text="Why protected")
    protected_tree.column("#0", width=390, minwidth=260, stretch=True)
    protected_tree.column("source", width=120, minwidth=90, stretch=False)
    protected_tree.column("reason", width=360, minwidth=220, stretch=True)
    protected_tree.tag_configure("alt", background=colors["list_alt"])
    protected_tree.tag_configure("update", background=accent_soft, foreground=ink)
    protected_tree.tag_configure("launcher", foreground=muted)
    protected_scroll = slim_scrollbar(protected_list_frame, protected_tree.yview, list_bg)
    protected_tree.configure(yscrollcommand=protected_scroll.set)
    protected_tree.grid(row=0, column=0, sticky="nsew")
    protected_scroll.grid(row=0, column=1, sticky="ns")
    protected_tree.bind("<<TreeviewSelect>>", lambda _event: refresh_protected_selection_details())

    protected_detail_title_var = tk.StringVar(value="No protected item selected")
    protected_detail_meta_var = tk.StringVar(value="Choose an app to see why App Manager keeps it separate.")
    protected_detail, protected_detail_icon = detail_strip(protected_tab, protected_detail_title_var, protected_detail_meta_var)
    protected_detail.grid(row=3, column=0, sticky="ew", pady=(10, 0))

    protected_actions = ttk.Frame(protected_tab, style="Panel.TFrame")
    protected_actions.grid(row=4, column=0, sticky="ew", pady=(12, 0))
    protected_remove_btn = rounded_button(protected_actions, "Remove Anyway", run_remove_protected, "Danger")
    protected_refresh_btn = rounded_button(protected_actions, "Refresh", refresh_remove_list, "Secondary")
    protected_remove_btn.pack(side="right")
    protected_refresh_btn.pack(side="right", padx=(0, 8))
    ttk.Label(
        protected_actions,
        text="These are system tools, drivers, desktop pieces, dependencies, and app support packages.",
        style="Muted.TLabel",
    ).pack(side="left")

    def refresh_managed_selection_details() -> None:
        refresh_update_button_states()
        selection = [managed_item_apps[item] for item in remove_tree.selection() if item in managed_item_apps]
        if not selection:
            managed_detail_title_var.set("No app selected")
            managed_detail_meta_var.set("Choose an app to see its source, update state, and uninstall target.")
            set_detail_icon(managed_detail_icon, detail_placeholder_icon)
            return
        if len(selection) > 1:
            update_count = sum(1 for app in selection if app.update_available)
            removable_count = sum(1 for app in selection if app.removable)
            managed_detail_title_var.set(f"{len(selection)} apps selected")
            managed_detail_meta_var.set(f"{removable_count} removable  |  {update_count} with updates")
            set_detail_icon(managed_detail_icon, detail_placeholder_icon)
            return
        app = selection[0]
        managed_detail_title_var.set(app_display_name(app))
        managed_detail_meta_var.set(app_detail_meta(app))
        set_detail_icon(managed_detail_icon, gui_icon(app))

    def refresh_protected_selection_details() -> None:
        selection = [protected_item_apps[item] for item in protected_tree.selection() if item in protected_item_apps]
        if not selection:
            protected_detail_title_var.set("No protected app selected")
            protected_detail_meta_var.set("Choose an app to see why App Manager keeps it separate.")
            set_detail_icon(protected_detail_icon, detail_placeholder_icon)
            return
        if len(selection) > 1:
            update_count = sum(1 for app in selection if app.update_available)
            protected_detail_title_var.set(f"{len(selection)} protected apps selected")
            protected_detail_meta_var.set(f"{update_count} with updates  |  remove only when you know these are safe to change")
            set_detail_icon(protected_detail_icon, detail_placeholder_icon)
            return
        app = selection[0]
        protected_detail_title_var.set(app_display_name(app))
        protected_detail_meta_var.set(protected_detail_meta(app))
        set_detail_icon(protected_detail_icon, gui_icon(app))

    refresh_managed_selection_details()
    refresh_protected_selection_details()

    drivers_tab = make_page("drivers")
    drivers_tab.columnconfigure(0, weight=1)
    drivers_tab.rowconfigure(2, weight=1)

    make_page_header(
        drivers_tab,
        "Drivers",
        "Optional and proprietary hardware drivers reported by Ubuntu.",
    ).grid(row=0, column=0, sticky="ew", pady=(0, 14))
    drivers_search_var = tk.StringVar()
    drivers_search = make_search_row(drivers_tab, drivers_search_var)
    drivers_search.master.grid(row=1, column=0, sticky="ew", pady=(0, 10))
    drivers_search_var.trace_add("write", schedule_driver_filter)
    drivers_text = tk.Text(
        drivers_tab,
        bg=field,
        fg=ink,
        insertbackground=ink,
        font=(ui_font, 10),
        highlightthickness=1,
        highlightbackground=line,
        relief="flat",
        padx=10,
        pady=8,
        wrap="word",
    )
    drivers_scroll = slim_scrollbar(drivers_tab, drivers_text.yview, field)
    drivers_text.configure(yscrollcommand=drivers_scroll.set, state="disabled")
    drivers_text.grid(row=2, column=0, sticky="nsew")
    drivers_scroll.grid(row=2, column=1, sticky="ns")

    drivers_actions = ttk.Frame(drivers_tab, style="Panel.TFrame")
    drivers_actions.grid(row=3, column=0, sticky="ew", pady=(14, 0))
    scan_drivers_btn = rounded_button(drivers_actions, "Scan Drivers", lambda: run_driver_action("scan"), "Secondary")
    install_drivers_btn = rounded_button(drivers_actions, "Install Recommended", lambda: run_driver_action("install"), "Primary")
    native_drivers_btn = rounded_button(drivers_actions, "Open Native Driver Tool", lambda: run_driver_action("native"), "Secondary")
    scan_drivers_btn.pack(side="left")
    install_drivers_btn.pack(side="left", padx=(8, 0))
    native_drivers_btn.pack(side="right")
    set_driver_text("Scan to see optional or proprietary drivers reported by Ubuntu.")

    advanced_panel = ttk.Frame(main, style="Panel.TFrame", padding=14)
    advanced_panel.grid(row=0, column=1, sticky="nsew")
    advanced_panel.rowconfigure(9, weight=1)
    advanced_panel.columnconfigure(0, weight=1)
    ttk.Label(advanced_panel, text="Advanced", style="Section.TLabel").grid(row=0, column=0, sticky="w")
    dry_run_var = tk.BooleanVar(value=args.dry_run)
    trust_var = tk.BooleanVar(value=args.trust_installers)
    notify_updates_var = tk.BooleanVar(value=True)
    flatpak_scope_var = tk.StringVar(value=args.flatpak_scope)
    ttk.Checkbutton(advanced_panel, text="Dry run", variable=dry_run_var).grid(row=1, column=0, sticky="w", pady=(10, 0))
    ttk.Checkbutton(advanced_panel, text="Trust installer scripts", variable=trust_var).grid(row=2, column=0, sticky="w", pady=(8, 0))
    ttk.Checkbutton(advanced_panel, text="Update notifications", variable=notify_updates_var).grid(row=3, column=0, sticky="w", pady=(8, 0))
    ttk.Label(advanced_panel, text="Flatpak scope", style="Panel.TLabel").grid(row=4, column=0, sticky="w", pady=(14, 4))
    scope_row = ttk.Frame(advanced_panel, style="Panel.TFrame")
    scope_row.grid(row=5, column=0, sticky="ew")
    ttk.Radiobutton(scope_row, text="User", value="user", variable=flatpak_scope_var).pack(side="left")
    ttk.Radiobutton(scope_row, text="System", value="system", variable=flatpak_scope_var).pack(side="left", padx=(14, 0))
    ttk.Label(advanced_panel, text="Apps folder", style="Panel.TLabel").grid(row=6, column=0, sticky="w", pady=(18, 4))
    ttk.Label(advanced_panel, text=str(paths.launchers_dir), style="Muted.TLabel", wraplength=300).grid(row=7, column=0, sticky="ew")
    ttk.Label(advanced_panel, text="Log", style="Section.TLabel").grid(row=8, column=0, sticky="w", pady=(16, 8))
    log_text = tk.Text(
        advanced_panel,
        height=10,
        bg=colors["log_bg"],
        fg=colors["log_fg"],
        insertbackground=colors["log_fg"],
        font=(ui_font, 10),
        relief="flat",
        padx=10,
        pady=8,
        wrap="word",
    )
    log_scroll = slim_scrollbar(advanced_panel, log_text.yview, colors["log_bg"])
    log_text.configure(yscrollcommand=log_scroll.set, state="disabled")
    log_text.tag_configure("heading", foreground=colors["log_heading"])
    log_text.tag_configure("success", foreground=colors["log_success"])
    log_text.tag_configure("error", foreground=colors["log_error"])
    log_text.grid(row=9, column=0, sticky="nsew")
    log_scroll.grid(row=9, column=1, sticky="ns")

    draw_loading_bar()

    action_buttons = [
        install_btn,
        remove_selected_btn,
        update_selected_btn,
        update_all_btn,
        refresh_btn,
        apps_folder_btn,
        protected_remove_btn,
        protected_refresh_btn,
        scan_drivers_btn,
        install_drivers_btn,
        native_drivers_btn,
    ]
    update_controls_ready["ready"] = True
    refresh_update_button_states()

    for target in getattr(args, "targets", []) or []:
        normalized = normalize_target(target)
        if normalized and normalized not in install_targets:
            install_targets.append(normalized)
    refresh_install_list()
    show_page("install" if install_targets else "apps")
    append_log(f"{APP_NAME} ready.\n")
    if install_targets:
        set_status("Ready to install")
        root.after(250, install_btn.focus_set)
    toggle_advanced()
    root.bind("<F11>", toggle_fullscreen)
    root.bind("<Escape>", exit_fullscreen)
    root.bind("<Configure>", lambda event: draw_loading_bar() if event.widget is root else None)
    root.after(2500, refresh_remove_list)
    root.after(1500, start_driver_update_check)
    poll_queue()
    root.mainloop()
    return int(getattr(root, "exit_code", 0))


def run_qt_gui(args: argparse.Namespace) -> int:
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
    except ImportError:
        try:
            from PySide6 import QtCore, QtGui, QtWidgets  # type: ignore[no-redef]
        except ImportError as exc:
            raise InstallerError(
                "The modern GUI needs Qt for Python. Install it with: sudo apt install python3-pyqt6"
            ) from exc

    paths = InstallPaths(root=Path(args.root).expanduser(), menu_dir=Path(args.menu_dir).expanduser())
    paths.ensure()
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([APP_ID])
    app.setApplicationName(APP_ID)
    with contextlib.suppress(Exception):
        app.setApplicationDisplayName(APP_NAME)
    with contextlib.suppress(Exception):
        app.setDesktopFileName(APP_ID)

    dark_theme = os_prefers_dark_theme()
    colors = gui_palette(dark_theme)
    output_queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
    install_targets: list[str] = []
    all_installed_rows: list[ManagedApp] = []
    all_managed_rows: list[ManagedApp] = []
    all_protected_rows: list[ManagedApp] = []
    store_results_cache: dict[str, list[StoreApp]] = {}
    current_store_results: list[StoreApp] = []
    current_store_query = {"query": ""}
    store_icon_cache: dict[str, object] = {}
    app_icon_cache: dict[str, object] = {}
    app_search_text_cache: dict[int, str] = {}
    store_row_buttons: list[object] = []
    app_row_buttons: list[object] = []
    app_update_row_buttons: list[object] = []
    tree_populate_tokens: dict[int, int] = {}
    initial_app_scan = {"started": False}
    scan_state = {"running": False}
    update_state = {"running": False, "last_notified_count": 0}
    driver_state = {"running": False, "notified": False}
    busy_state = {"busy": False}
    controls_ready = {"ready": False}

    Qt = QtCore.Qt

    def qt_icon_has_pixmap(icon: object, size: int = 48) -> bool:
        return not icon.isNull() and not icon.pixmap(QtCore.QSize(size, size)).isNull()

    def load_embedded_qt_app_icon() -> object:
        icon = QtGui.QIcon()
        for size, icon_data in sorted(APP_ICON_PNG_BASE64_BY_SIZE.items()):
            pixmap = QtGui.QPixmap()
            with contextlib.suppress(Exception):
                pixmap.loadFromData(base64.b64decode(icon_data), "PNG")
            if not pixmap.isNull():
                icon.addPixmap(pixmap, QtGui.QIcon.Mode.Normal, QtGui.QIcon.State.Off)
        return icon

    def load_qt_window_png_icon() -> object:
        icon = QtGui.QIcon()
        for icon_path in window_icon_png_file_candidates():
            if not icon_path.exists() or icon_path.suffix.lower() != ".png":
                continue
            pixmap = QtGui.QPixmap(str(icon_path))
            if not pixmap.isNull():
                icon.addPixmap(pixmap, QtGui.QIcon.Mode.Normal, QtGui.QIcon.State.Off)
                return icon
        pixmap = QtGui.QPixmap()
        with contextlib.suppress(Exception):
            pixmap.loadFromData(base64.b64decode(APP_WINDOW_ICON_PNG_BASE64), "PNG")
        if not pixmap.isNull():
            icon.addPixmap(pixmap, QtGui.QIcon.Mode.Normal, QtGui.QIcon.State.Off)
        return icon

    def load_qt_app_icon() -> object:
        embedded_icon = load_embedded_qt_app_icon()
        if qt_icon_has_pixmap(embedded_icon, 16):
            return embedded_icon
        for icon_path in app_icon_file_candidates():
            if not icon_path.exists():
                continue
            icon = QtGui.QIcon(str(icon_path))
            if qt_icon_has_pixmap(icon):
                return icon
        theme_icon = QtGui.QIcon.fromTheme("app-manager-bag-crisp")
        if qt_icon_has_pixmap(theme_icon):
            return theme_icon
        theme_icon = QtGui.QIcon.fromTheme(APP_ID)
        if qt_icon_has_pixmap(theme_icon):
            return theme_icon
        icon_pixmap = QtGui.QPixmap()
        with contextlib.suppress(Exception):
            icon_pixmap.loadFromData(base64.b64decode(APP_ICON_PNG_BASE64))
        if not icon_pixmap.isNull():
            return QtGui.QIcon(icon_pixmap)
        return QtGui.QIcon.fromTheme("system-software-install")

    app_icon = load_qt_window_png_icon()
    if not qt_icon_has_pixmap(app_icon, 16):
        app_icon = load_qt_app_icon()
    icon_pixmap = app_icon.pixmap(QtCore.QSize(128, 128))
    app.setWindowIcon(app_icon)

    window = QtWidgets.QMainWindow()
    window.setObjectName("AppManagerWindow")
    window.setWindowTitle(APP_NAME)
    window.setWindowIcon(app_icon)
    window.resize(1280, 860)
    window.setMinimumSize(1060, 720)

    bg = colors["bg"]
    panel = colors["panel"]
    panel_alt = colors["panel_alt"]
    field = colors["field"]
    ink = colors["ink"]
    muted = colors["muted"]
    line = colors["line"]
    accent = colors["accent"]
    accent_dark = colors["accent_dark"]
    accent_soft = colors["accent_soft"]
    accent_line = colors["accent_line"]
    header_bg = colors["header_bg"]
    header_subtle = colors["header_subtle"]
    status_bg = colors["status_bg"]
    list_bg = colors["list_bg"]
    list_alt = colors["list_alt"]
    list_select = colors["list_select"]
    list_heading = colors["list_heading"]
    chip_bg = colors["chip_bg"]
    chip_fg = colors["chip_fg"]
    danger = colors["danger"]
    danger_active = colors["danger_active"]
    success = colors["success"]
    success_active = colors["success_active"]
    info = colors["info"]
    info_active = colors["info_active"]
    secondary = colors["secondary"]
    secondary_active = colors["secondary_active"]
    disabled_bg = colors["disabled_bg"]
    disabled_fg = colors["disabled_fg"]
    button_fg = colors["button_fg"]
    scroll_trough = colors["scroll_trough"]
    scroll_thumb = colors["scroll_thumb"]
    scroll_thumb_active = colors["scroll_thumb_active"]

    def hover_color(color: str) -> str:
        first = tuple(int(color[index : index + 2], 16) for index in (1, 3, 5))
        second = (255, 255, 255) if dark_theme else (0, 0, 0)
        amount = 0.10 if dark_theme else 0.08
        return "#{:02x}{:02x}{:02x}".format(
            *(
                max(0, min(255, round(first[index] * (1.0 - amount) + second[index] * amount)))
                for index in range(3)
            )
        )

    def variant_css(name: str, base: str, active: str) -> str:
        return f"""
        QPushButton[variant="{name}"] {{
            background: {base};
            color: {button_fg};
            border: 1px solid {active};
            border-radius: 16px;
            padding: 8px 18px;
            font-weight: 700;
            min-height: 20px;
        }}
        QPushButton[variant="{name}"]:hover {{
            background: {hover_color(base)};
        }}
        QPushButton[variant="{name}"]:pressed {{
            background: {active};
        }}
        QPushButton[variant="{name}"]:disabled {{
            background: {disabled_bg};
            border-color: {disabled_bg};
            color: {disabled_fg};
        }}
        """

    window.setStyleSheet(
        f"""
        QWidget {{
            background: {bg};
            color: {ink};
            font-family: "Noto Sans", "Ubuntu", "Inter", "DejaVu Sans";
            font-size: 10.5pt;
        }}
        QFrame#Header {{
            background: {header_bg};
            border: 1px solid {accent_line};
            border-radius: 14px;
        }}
        QFrame#Content, QFrame#AdvancedPanelContent, QScrollArea#AdvancedPanel {{
            background: {panel};
            border: 1px solid {line};
            border-radius: 12px;
        }}
        QScrollArea#AdvancedPanel {{
            padding: 0;
        }}
        QScrollArea#AdvancedPanel QWidget#qt_scrollarea_viewport {{
            background: {panel};
            border: none;
        }}
        QFrame#Sidebar {{
            background: {panel_alt};
            border: 1px solid {line};
            border-radius: 14px;
        }}
        QLabel#Title {{
            font-size: 20pt;
            font-weight: 800;
            color: {ink};
            background: transparent;
        }}
        QLabel#Subtitle, QLabel#Muted, QLabel#CountChip {{
            color: {muted};
            background: transparent;
        }}
        QLabel#Subtitle {{
            color: {header_subtle};
        }}
        QLabel#PageTitle {{
            font-size: 20pt;
            font-weight: 800;
            background: transparent;
        }}
        QLabel#PageSubtitle {{
            color: {muted};
            background: transparent;
        }}
        QLabel#CountChip {{
            background: {chip_bg};
            color: {chip_fg};
            border-radius: 13px;
            padding: 5px 12px;
            font-weight: 700;
        }}
        QFrame#SearchBox, QFrame#DetailStrip {{
            background: {status_bg};
            border: 1px solid {line};
            border-radius: 12px;
        }}
        QFrame#StatusStrip {{
            background: transparent;
            border: none;
        }}
        QLabel#StatusText {{
            color: {ink};
            background: transparent;
            font-weight: 700;
        }}
        QPushButton[nav="true"] {{
            background: transparent;
            color: {ink};
            border: none;
            border-radius: 12px;
            padding: 11px 13px;
            text-align: left;
            font-weight: 700;
        }}
        QPushButton[nav="true"]:hover {{
            background: {accent_soft};
            color: {accent_dark};
        }}
        QPushButton[nav="true"]:checked {{
            background: {accent};
            color: {button_fg};
        }}
        QPushButton[filter="true"] {{
            background: {field};
            color: {muted};
            border: 1px solid {line};
            border-radius: 15px;
            padding: 6px 13px;
            font-weight: 700;
            min-height: 20px;
        }}
        QPushButton[filter="true"]:hover {{
            background: {accent_soft};
            color: {ink};
        }}
        QPushButton[filter="true"]:checked {{
            background: {accent};
            border-color: {accent_dark};
            color: {button_fg};
        }}
        {variant_css("accent", accent, accent_dark)}
        {variant_css("primary", success, success_active)}
        {variant_css("danger", danger, danger_active)}
        {variant_css("update", info, info_active)}
        {variant_css("secondary", secondary, secondary_active)}
        QLineEdit, QComboBox {{
            background: {field};
            border: 1px solid {line};
            border-radius: 12px;
            padding: 9px 11px;
            selection-background-color: {list_select};
        }}
        QTextEdit, QListWidget, QTreeWidget {{
            background: {list_bg};
            alternate-background-color: {list_alt};
            border: 1px solid {line};
            border-radius: 12px;
            padding: 4px;
            selection-background-color: {list_select};
            selection-color: {ink};
        }}
        QTreeWidget::item, QListWidget::item {{
            min-height: 48px;
            padding: 8px 6px;
            border-radius: 8px;
        }}
        QTreeWidget::item:hover, QListWidget::item:hover {{
            background: {accent_soft};
        }}
        QHeaderView::section {{
            background: {list_heading};
            color: {muted};
            border: none;
            border-bottom: 1px solid {line};
            padding: 8px 10px;
            font-weight: 700;
        }}
        QProgressBar {{
            background: {accent_soft};
            border: 1px solid {line};
            border-radius: 8px;
            min-height: 14px;
            max-height: 14px;
            text-align: center;
            color: transparent;
        }}
        QProgressBar::chunk {{
            background: {accent};
            border-radius: 7px;
        }}
        QProgressBar#HeaderProgress {{
            background: {line};
            border: none;
            border-radius: 3px;
            min-height: 5px;
            max-height: 5px;
        }}
        QProgressBar#HeaderProgress::chunk {{
            background: {accent};
            border-radius: 3px;
        }}
        QCheckBox {{
            spacing: 8px;
            background: transparent;
        }}
        QScrollBar:vertical {{
            background: {scroll_trough};
            width: 10px;
            margin: 2px 1px 2px 1px;
            border-radius: 5px;
        }}
        QScrollBar::handle:vertical {{
            background: {scroll_thumb};
            border-radius: 5px;
            min-height: 36px;
        }}
        QScrollBar::handle:vertical:hover {{
            background: {scroll_thumb_active};
        }}
        QScrollBar:horizontal {{
            background: {scroll_trough};
            height: 10px;
            margin: 1px 2px 1px 2px;
            border-radius: 5px;
        }}
        QScrollBar::handle:horizontal {{
            background: {scroll_thumb};
            border-radius: 5px;
            min-width: 36px;
        }}
        QScrollBar::handle:horizontal:hover {{
            background: {scroll_thumb_active};
        }}
        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical,
        QScrollBar::add-page:vertical,
        QScrollBar::sub-page:vertical,
        QScrollBar::add-line:horizontal,
        QScrollBar::sub-line:horizontal,
        QScrollBar::add-page:horizontal,
        QScrollBar::sub-page:horizontal {{
            background: transparent;
            border: none;
            height: 0px;
            width: 0px;
        }}
        """
    )

    def make_button(text: str, variant: str, callback: Callable[[], None]) -> object:
        button = QtWidgets.QPushButton(text)
        button.setProperty("variant", variant)
        button.setCursor(QtGui.QCursor(Qt.CursorShape.PointingHandCursor))
        button.setMinimumHeight(34)
        button.setMinimumWidth(max(88, button.fontMetrics().horizontalAdvance(text) + 30))
        button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)
        button.clicked.connect(callback)
        return button

    def make_row_actions(buttons: list[object]) -> object:
        container = QtWidgets.QWidget()
        container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        layout = QtWidgets.QHBoxLayout(container)
        layout.setContentsMargins(4, 6, 4, 6)
        layout.setSpacing(8)
        for button in buttons:
            layout.addWidget(button)
        minimum_width = sum(button.minimumWidth() for button in buttons) + max(0, len(buttons) - 1) * 8 + 8
        container.setMinimumWidth(minimum_width)
        container.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)
        return container

    def set_action_column_width(tree: object, width: int) -> None:
        tree.header().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Fixed)
        tree.setColumnWidth(3, width)
        tree.header().resizeSection(3, width)

    def pixmap_for_icon(icon: object, size: int = 40) -> object:
        pixmap = icon.pixmap(QtCore.QSize(size, size))
        return pixmap if not pixmap.isNull() else app_icon.pixmap(QtCore.QSize(size, size))

    def icon_has_pixmap(icon: object, size: int = 36) -> bool:
        return qt_icon_has_pixmap(icon, size)

    def generated_store_icon(store_app: StoreApp) -> object:
        cache_key = f"{store_app.kind}:{store_app.name}:{store_app.target}"
        cached = store_icon_cache.get(cache_key)
        if cached is not None:
            return cached
        source_colors = {
            "apt": ("#ff7900", "#ffffff"),
            "snap": ("#16a34a", "#ffffff"),
            "flatpak": ("#2563eb", "#ffffff"),
        }
        base_color, text_color = source_colors.get(store_app.kind, (accent, "#ffffff"))
        pixmap = QtGui.QPixmap(48, 48)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pixmap)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QBrush(QtGui.QColor(base_color)))
        painter.drawRoundedRect(4, 4, 40, 40, 12, 12)
        letter = (store_app.name or store_app.kind or "A").strip()[:1].upper()
        font = QtGui.QFont("Noto Sans", 19, QtGui.QFont.Weight.Bold)
        painter.setFont(font)
        painter.setPen(QtGui.QColor(text_color))
        painter.drawText(QtCore.QRect(0, 0, 48, 48), Qt.AlignmentFlag.AlignCenter, letter)
        painter.end()
        icon = QtGui.QIcon(pixmap)
        store_icon_cache[cache_key] = icon
        return icon

    def make_nav_button(text: str) -> object:
        button = QtWidgets.QPushButton(text)
        button.setCheckable(True)
        button.setProperty("nav", "true")
        button.setCursor(QtGui.QCursor(Qt.CursorShape.PointingHandCursor))
        return button

    def icon_for_app(managed: ManagedApp) -> object:
        cache_key = "|".join(
            [
                managed.kind,
                managed.icon,
                managed.name,
                managed.remove_target,
                str(managed.desktop_path or ""),
            ]
        )
        cached = app_icon_cache.get(cache_key)
        if cached is not None:
            return cached
        icon = None
        if managed.icon:
            icon_path = Path(managed.icon).expanduser()
            if icon_path.exists():
                icon = QtGui.QIcon(str(icon_path))
                if icon_has_pixmap(icon):
                    app_icon_cache[cache_key] = icon
                    return icon
            theme_icon = QtGui.QIcon.fromTheme(managed.icon)
            if icon_has_pixmap(theme_icon):
                app_icon_cache[cache_key] = theme_icon
                return theme_icon
        theme_names = {
            "apt": "application-x-deb",
            "deb": "application-x-deb",
            "flatpak": "package-x-generic",
            "snap": "package-x-generic",
            "portable": "application-x-executable",
            "archive": "package-x-generic",
            "launcher": "application-x-desktop",
        }
        theme_icon = QtGui.QIcon.fromTheme(theme_names.get(managed.kind, "application-x-executable"))
        icon = theme_icon if icon_has_pixmap(theme_icon) else app_icon
        app_icon_cache[cache_key] = icon
        return icon

    def icon_for_store(store_app: StoreApp) -> object:
        for candidate in store_icon_theme_candidates(store_app):
            icon = QtGui.QIcon.fromTheme(candidate)
            if icon_has_pixmap(icon):
                return icon
        theme_names = {
            "apt": "application-x-deb",
            "snap": "package-x-generic",
            "flatpak": "package-x-generic",
        }
        icon = QtGui.QIcon.fromTheme(theme_names.get(store_app.kind, "system-software-install"))
        return icon if icon_has_pixmap(icon) else generated_store_icon(store_app)

    def notify_desktop(summary: str, body: str) -> None:
        if not notify_checkbox.isChecked():
            return
        notify_send = shutil.which("notify-send")
        if not notify_send:
            return
        with contextlib.suppress(OSError):
            subprocess.Popen(
                [
                    notify_send,
                    "-a",
                    APP_NAME,
                    "-i",
                    notification_icon_name(),
                    "-h",
                    f"string:desktop-entry:{APP_ID}",
                    summary or APP_NAME,
                    body,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    central = QtWidgets.QWidget()
    window.setCentralWidget(central)
    root_layout = QtWidgets.QVBoxLayout(central)
    root_layout.setContentsMargins(16, 16, 16, 16)
    root_layout.setSpacing(12)

    header = QtWidgets.QFrame()
    header.setObjectName("Header")
    header_layout = QtWidgets.QGridLayout(header)
    header_layout.setContentsMargins(18, 14, 18, 10)
    header_layout.setHorizontalSpacing(14)
    header_layout.setVerticalSpacing(8)
    icon_label = QtWidgets.QLabel()
    icon_label.setPixmap(icon_pixmap.scaled(44, 44, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
    icon_label.setFixedSize(48, 48)
    header_layout.addWidget(icon_label, 0, 0, 2, 1)
    title_label = QtWidgets.QLabel(APP_NAME)
    title_label.setObjectName("Title")
    subtitle_label = QtWidgets.QLabel("Simple, powerful, unified app installs.")
    subtitle_label.setObjectName("Subtitle")
    header_layout.addWidget(title_label, 0, 1)
    header_layout.addWidget(subtitle_label, 1, 1)
    status_strip = QtWidgets.QFrame()
    status_strip.setObjectName("StatusStrip")
    status_layout = QtWidgets.QVBoxLayout(status_strip)
    status_layout.setContentsMargins(0, 0, 0, 0)
    status_layout.setSpacing(0)
    status_row = QtWidgets.QHBoxLayout()
    status_row.setContentsMargins(0, 0, 0, 0)
    status_row.setSpacing(10)
    status_label = QtWidgets.QLabel("Ready")
    status_label.setObjectName("StatusText")
    status_label.setMinimumWidth(260)
    progress_bar = QtWidgets.QProgressBar()
    progress_bar.setObjectName("HeaderProgress")
    progress_bar.setRange(0, 1)
    progress_bar.setValue(0)
    progress_bar.setTextVisible(False)
    progress_bar.setVisible(False)
    progress_bar.setFixedHeight(5)
    progress_percent = QtWidgets.QLabel("")
    progress_percent.setObjectName("CountChip")
    progress_percent.setVisible(False)
    status_row.addWidget(status_label, 1)
    status_row.addWidget(progress_percent)
    status_layout.addLayout(status_row)
    header_layout.addWidget(status_strip, 0, 2, 2, 1)
    advanced_toggle = make_button("Advanced", "secondary", lambda: toggle_advanced())
    header_layout.addWidget(advanced_toggle, 0, 3, 2, 1)
    header_layout.addWidget(progress_bar, 2, 0, 1, 4)
    header_layout.setColumnStretch(1, 2)
    header_layout.setColumnStretch(2, 3)
    root_layout.addWidget(header)

    body = QtWidgets.QHBoxLayout()
    body.setSpacing(12)
    root_layout.addLayout(body, 1)

    sidebar = QtWidgets.QFrame()
    sidebar.setObjectName("Sidebar")
    sidebar.setFixedWidth(190)
    sidebar_layout = QtWidgets.QVBoxLayout(sidebar)
    sidebar_layout.setContentsMargins(12, 14, 12, 14)
    sidebar_layout.setSpacing(8)
    section_label = QtWidgets.QLabel("Sections")
    section_label.setObjectName("Muted")
    sidebar_layout.addWidget(section_label)
    nav_group = QtWidgets.QButtonGroup(window)
    nav_group.setExclusive(True)
    stack = QtWidgets.QStackedWidget()
    pages: dict[str, QtWidgets.QWidget] = {}
    nav_buttons: dict[str, object] = {}

    def add_page(key: str, title: str, *, show_nav: bool = True) -> QtWidgets.QWidget:
        button = None
        if show_nav:
            button = make_nav_button(title)
            sidebar_layout.addWidget(button)
            nav_group.addButton(button)
            nav_buttons[key] = button
        page = QtWidgets.QWidget()
        page_layout = QtWidgets.QVBoxLayout(page)
        page_layout.setContentsMargins(18, 18, 18, 18)
        page_layout.setSpacing(12)
        page._app_manager_layout = page_layout  # type: ignore[attr-defined]
        pages[key] = page
        stack.addWidget(page)
        if button is not None:
            button.clicked.connect(lambda _checked=False, page_key=key: show_page(page_key))
        return page

    store_page = add_page("store", "Store")
    apps_page = add_page("apps", "Installed Apps")
    install_page = add_page("install", "Install")
    protected_page = add_page("protected", "Protected Items", show_nav=False)
    drivers_page = add_page("drivers", "Drivers")
    sidebar_layout.addStretch(1)

    content = QtWidgets.QFrame()
    content.setObjectName("Content")
    content_layout = QtWidgets.QVBoxLayout(content)
    content_layout.setContentsMargins(0, 0, 0, 0)
    content_layout.addWidget(stack)
    body.addWidget(sidebar)
    body.addWidget(content, 1)

    advanced_panel = QtWidgets.QScrollArea()
    advanced_panel.setObjectName("AdvancedPanel")
    advanced_panel.setWidgetResizable(True)
    advanced_panel.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    advanced_panel.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    advanced_panel.setFixedWidth(340)
    advanced_panel.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Expanding)
    advanced_content = QtWidgets.QFrame()
    advanced_content.setObjectName("AdvancedPanelContent")
    advanced_content.setMinimumWidth(300)
    advanced_layout = QtWidgets.QVBoxLayout(advanced_content)
    advanced_layout.setContentsMargins(16, 16, 16, 16)
    advanced_layout.setSpacing(10)
    advanced_title = QtWidgets.QLabel("Advanced")
    advanced_title.setObjectName("PageTitle")
    advanced_layout.addWidget(advanced_title)
    dry_run_checkbox = QtWidgets.QCheckBox("Dry run")
    dry_run_checkbox.setChecked(bool(args.dry_run))
    trust_checkbox = QtWidgets.QCheckBox("Trust installer scripts")
    trust_checkbox.setChecked(bool(args.trust_installers))
    notify_checkbox = QtWidgets.QCheckBox("Update notifications")
    notify_checkbox.setChecked(True)
    flatpak_scope_combo = QtWidgets.QComboBox()
    flatpak_scope_combo.addItems(["user", "system"])
    flatpak_scope_combo.setCurrentText(args.flatpak_scope)
    app_folder_label = QtWidgets.QLabel(str(paths.launchers_dir))
    app_folder_label.setObjectName("Muted")
    app_folder_label.setWordWrap(True)
    log_text = QtWidgets.QTextEdit()
    log_text.setReadOnly(True)
    log_text.setMinimumHeight(220)
    advanced_layout.addWidget(dry_run_checkbox)
    advanced_layout.addWidget(trust_checkbox)
    advanced_layout.addWidget(notify_checkbox)
    advanced_layout.addWidget(QtWidgets.QLabel("Flatpak scope"))
    advanced_layout.addWidget(flatpak_scope_combo)
    advanced_layout.addWidget(QtWidgets.QLabel("Apps folder"))
    advanced_layout.addWidget(app_folder_label)
    advanced_layout.addWidget(QtWidgets.QLabel("Log"))
    advanced_layout.addWidget(log_text, 1)
    advanced_panel.setWidget(advanced_content)
    advanced_panel.hide()
    body.addWidget(advanced_panel)

    def page_layout(page: QtWidgets.QWidget) -> object:
        return page._app_manager_layout  # type: ignore[attr-defined]

    def make_page_header(page: QtWidgets.QWidget, title: str, subtitle: str, count_label: object | None = None) -> None:
        row = QtWidgets.QHBoxLayout()
        labels = QtWidgets.QVBoxLayout()
        title_widget = QtWidgets.QLabel(title)
        title_widget.setObjectName("PageTitle")
        subtitle_widget = QtWidgets.QLabel(subtitle)
        subtitle_widget.setObjectName("PageSubtitle")
        subtitle_widget.setWordWrap(True)
        labels.addWidget(title_widget)
        labels.addWidget(subtitle_widget)
        row.addLayout(labels, 1)
        if count_label is not None:
            row.addWidget(count_label)
        page_layout(page).addLayout(row)

    def make_count_label(text: str) -> object:
        label = QtWidgets.QLabel(text)
        label.setObjectName("CountChip")
        return label

    def make_search_box(placeholder: str) -> object:
        box = QtWidgets.QFrame()
        box.setObjectName("SearchBox")
        layout = QtWidgets.QHBoxLayout(box)
        layout.setContentsMargins(12, 8, 12, 8)
        label = QtWidgets.QLabel("Search")
        label.setObjectName("Muted")
        entry = QtWidgets.QLineEdit()
        entry.setPlaceholderText(placeholder)
        layout.addWidget(label)
        layout.addWidget(entry, 1)
        box._app_manager_entry = entry  # type: ignore[attr-defined]
        return box

    def configure_tree_scrolling(tree: object) -> None:
        tree.setUniformRowHeights(True)
        tree.setAnimated(False)
        tree.setWordWrap(False)
        tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        tree.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        tree.verticalScrollBar().setSingleStep(18)
        tree.setAutoScroll(False)

    store_count_label = make_count_label("0 results")
    make_page_header(store_page, "Store", "Browse popular apps or search Ubuntu app sources.", store_count_label)
    store_search_box = make_search_box("Search more apps, for example VLC or Spotify")
    store_search = store_search_box._app_manager_entry  # type: ignore[attr-defined]
    store_search_btn = make_button("Search", "accent", lambda: run_store_search())
    store_search_box.layout().addWidget(store_search_btn)
    page_layout(store_page).addWidget(store_search_box)
    store_filter_box = QtWidgets.QFrame()
    store_filter_box.setObjectName("SearchBox")
    store_filter_layout = QtWidgets.QHBoxLayout(store_filter_box)
    store_filter_layout.setContentsMargins(12, 8, 12, 8)
    store_filter_layout.setSpacing(12)
    store_filter_label = QtWidgets.QLabel("Filters")
    store_filter_label.setObjectName("Muted")
    store_apps_only_checkbox = QtWidgets.QCheckBox("Apps only")
    store_apps_only_checkbox.setChecked(True)
    store_filter_status = QtWidgets.QLabel("Dependencies auto-install")
    store_filter_status.setObjectName("Muted")
    store_filter_layout.addWidget(store_filter_label)
    store_filter_layout.addWidget(store_apps_only_checkbox)
    store_filter_layout.addStretch(1)
    store_filter_layout.addWidget(store_filter_status)
    page_layout(store_page).addWidget(store_filter_box)
    store_tree = QtWidgets.QTreeWidget()
    store_tree.setColumnCount(4)
    store_tree.setHeaderLabels(["App", "Source", "Summary", "Action"])
    store_tree.setRootIsDecorated(False)
    store_tree.setAlternatingRowColors(True)
    store_tree.setIconSize(QtCore.QSize(36, 36))
    configure_tree_scrolling(store_tree)
    store_tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
    store_tree.header().setStretchLastSection(False)
    store_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
    store_tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    store_tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
    set_action_column_width(store_tree, 124)
    page_layout(store_page).addWidget(store_tree, 1)
    store_detail_strip = QtWidgets.QFrame()
    store_detail_strip.setObjectName("DetailStrip")
    store_detail_layout = QtWidgets.QHBoxLayout(store_detail_strip)
    store_detail_layout.setContentsMargins(12, 10, 12, 10)
    store_detail_layout.setSpacing(10)
    store_detail_icon = QtWidgets.QLabel()
    store_detail_icon.setFixedSize(44, 44)
    store_detail_icon.setPixmap(pixmap_for_icon(app_icon, 40))
    store_detail = QtWidgets.QLabel("Popular apps install through App Manager's normal verified install flow.")
    store_detail.setObjectName("PageSubtitle")
    store_detail.setWordWrap(True)
    store_detail_layout.addWidget(store_detail_icon)
    store_detail_layout.addWidget(store_detail, 1)
    page_layout(store_page).addWidget(store_detail_strip)

    apps_count_label = make_count_label("0 installed")
    make_page_header(apps_page, "Installed Apps", "Installed apps, updates, and clearly marked protected system items.", apps_count_label)
    apps_search_box = make_search_box("Search installed apps")
    apps_search = apps_search_box._app_manager_entry  # type: ignore[attr-defined]
    page_layout(apps_page).addWidget(apps_search_box)
    apps_tree = QtWidgets.QTreeWidget()
    apps_tree.setColumnCount(3)
    apps_tree.setHeaderLabels(["App", "Type", "Status"])
    apps_tree.setRootIsDecorated(False)
    apps_tree.setAlternatingRowColors(True)
    apps_tree.setIconSize(QtCore.QSize(36, 36))
    configure_tree_scrolling(apps_tree)
    apps_tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
    apps_tree.header().setStretchLastSection(False)
    apps_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
    apps_tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    apps_tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    page_layout(apps_page).addWidget(apps_tree, 1)
    apps_detail = QtWidgets.QLabel("Choose an app to see its source, update state, and uninstall target.")
    apps_detail.setObjectName("PageSubtitle")
    apps_detail.setWordWrap(True)
    page_layout(apps_page).addWidget(apps_detail)
    apps_actions = QtWidgets.QHBoxLayout()
    open_folder_btn = make_button("Open Folder", "secondary", lambda: open_apps_folder())
    remove_selected_btn = make_button("Remove Selected", "danger", lambda: run_remove())
    update_selected_btn = make_button("Update Selected", "update", lambda: run_update_selected())
    update_all_btn = make_button("Update All", "update", lambda: run_update_all())
    refresh_btn = make_button("Refresh", "secondary", lambda: refresh_remove_list())
    apps_actions.addWidget(open_folder_btn)
    apps_actions.addStretch(1)
    apps_actions.addWidget(refresh_btn)
    apps_actions.addWidget(remove_selected_btn)
    apps_actions.addWidget(update_selected_btn)
    apps_actions.addWidget(update_all_btn)
    page_layout(apps_page).addLayout(apps_actions)

    install_count_label = make_count_label("0 opened")
    make_page_header(install_page, "Install", "Open files with App Manager or enter apt:, snap:, or flatpak: app names.", install_count_label)
    install_note = QtWidgets.QLabel("Use your file manager's Open With action for local app files.")
    install_note.setObjectName("Muted")
    page_layout(install_page).addWidget(install_note)
    install_list = QtWidgets.QListWidget()
    install_list.setAlternatingRowColors(True)
    page_layout(install_page).addWidget(install_list, 1)
    package_row = QtWidgets.QHBoxLayout()
    package_entry = QtWidgets.QLineEdit()
    package_entry.setPlaceholderText("apt:vlc, snap:spotify, flatpak:org.videolan.VLC, or a package name")
    install_btn = make_button("Install", "accent", lambda: run_install())
    package_row.addWidget(package_entry, 1)
    package_row.addWidget(install_btn)
    page_layout(install_page).addLayout(package_row)

    protected_count_label = make_count_label("0 protected")
    make_page_header(protected_page, "Protected Items", "System pieces, dependencies, drivers, and support tools to keep installed.", protected_count_label)
    protected_search_box = make_search_box("Search protected apps")
    protected_search = protected_search_box._app_manager_entry  # type: ignore[attr-defined]
    page_layout(protected_page).addWidget(protected_search_box)
    protected_tree = QtWidgets.QTreeWidget()
    protected_tree.setColumnCount(4)
    protected_tree.setHeaderLabels(["App", "Type", "Why protected", "Action"])
    protected_tree.setRootIsDecorated(False)
    protected_tree.setAlternatingRowColors(True)
    protected_tree.setIconSize(QtCore.QSize(36, 36))
    configure_tree_scrolling(protected_tree)
    protected_tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
    protected_tree.header().setStretchLastSection(False)
    protected_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
    protected_tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    protected_tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
    set_action_column_width(protected_tree, 248)
    page_layout(protected_page).addWidget(protected_tree, 1)
    protected_detail = QtWidgets.QLabel("Choose an app to see why App Manager keeps it separate.")
    protected_detail.setObjectName("PageSubtitle")
    protected_detail.setWordWrap(True)
    page_layout(protected_page).addWidget(protected_detail)
    protected_actions = QtWidgets.QHBoxLayout()
    protected_refresh_btn = make_button("Refresh", "secondary", lambda: refresh_remove_list())
    protected_hint = QtWidgets.QLabel("Remove these only when you know they are safe to change.")
    protected_hint.setObjectName("Muted")
    protected_actions.addWidget(protected_hint, 1)
    protected_actions.addWidget(protected_refresh_btn)
    page_layout(protected_page).addLayout(protected_actions)

    make_page_header(drivers_page, "Drivers", "Optional and proprietary hardware drivers reported by Ubuntu.")
    drivers_search_box = make_search_box("Search driver output")
    drivers_search = drivers_search_box._app_manager_entry  # type: ignore[attr-defined]
    page_layout(drivers_page).addWidget(drivers_search_box)
    drivers_text = QtWidgets.QTextEdit()
    drivers_text.setReadOnly(True)
    drivers_text.setPlainText("Scan to see optional or proprietary drivers reported by Ubuntu.")
    page_layout(drivers_page).addWidget(drivers_text, 1)
    drivers_actions = QtWidgets.QHBoxLayout()
    scan_drivers_btn = make_button("Scan Drivers", "secondary", lambda: run_driver_action("scan"))
    install_drivers_btn = make_button("Install Recommended", "primary", lambda: run_driver_action("install"))
    native_drivers_btn = make_button("Open Native Driver Tool", "secondary", lambda: run_driver_action("native"))
    drivers_actions.addWidget(scan_drivers_btn)
    drivers_actions.addWidget(install_drivers_btn)
    drivers_actions.addStretch(1)
    drivers_actions.addWidget(native_drivers_btn)
    page_layout(drivers_page).addLayout(drivers_actions)

    action_buttons = [
        store_search_btn,
        install_btn,
        update_all_btn,
        update_selected_btn,
        remove_selected_btn,
        refresh_btn,
        open_folder_btn,
        protected_refresh_btn,
        scan_drivers_btn,
        install_drivers_btn,
        native_drivers_btn,
    ]

    def show_page(key: str) -> None:
        page = pages.get(key)
        if page is None:
            return
        stack.setCurrentWidget(page)
        for nav_key, button in nav_buttons.items():
            button.setChecked(nav_key == key)
        if key == "apps":
            QtCore.QTimer.singleShot(0, request_app_scan)

    def request_app_scan() -> None:
        if initial_app_scan["started"]:
            return
        initial_app_scan["started"] = True
        refresh_remove_list()

    def toggle_advanced() -> None:
        advanced_panel.setVisible(not advanced_panel.isVisible())
        advanced_toggle.setText("Hide Advanced" if advanced_panel.isVisible() else "Advanced")

    def append_log(text: str, tag: str = "log") -> None:
        if not text:
            return
        cursor = log_text.textCursor()
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
        log_text.setTextCursor(cursor)
        log_text.insertPlainText(text)
        log_text.ensureCursorVisible()
        if tag in {"error", "heading", "success"} and not advanced_panel.isVisible():
            return

    def set_status(text: str) -> None:
        status_label.setText(text)

    def set_activity(text: str) -> None:
        set_status(text)
        progress_bar.setVisible(True)
        progress_bar.setRange(0, 0)
        progress_percent.setText("Working")
        progress_percent.setVisible(True)

    def set_progress(current: float, total: int, label: str = "") -> None:
        maximum = max(total, 1)
        value = max(0, min(int(current), maximum))
        idle = bool(label in {"Ready", "Finished"} and value >= maximum)
        progress_bar.setVisible(not idle)
        progress_bar.setRange(0, maximum)
        progress_bar.setValue(0 if idle else value)
        progress_percent.setVisible(not idle)
        progress_percent.setText("" if idle else f"{round((value / maximum) * 100)}%")
        if label:
            set_status(label)

    def selected_store_app() -> StoreApp | None:
        items = store_tree.selectedItems()
        if not items:
            return None
        value = items[0].data(0, Qt.ItemDataRole.UserRole)
        return value if isinstance(value, StoreApp) else None

    def installed_store_index() -> tuple[set[tuple[str, str]], set[str]]:
        installed_rows = list(all_installed_rows)
        keys = {
            key
            for key in (managed_app_store_key(managed) for managed in installed_rows)
            if key[0] in {"apt", "snap", "flatpak"} and key[1]
        }
        tokens: set[str] = set()
        for managed in installed_rows:
            tokens.update(managed_app_identity_tokens(managed))
        return keys, tokens

    def store_app_installed(store_app: StoreApp) -> bool:
        installed_keys, installed_tokens = installed_store_index()
        return store_app_matches_installed(store_app, installed_keys, installed_tokens)

    def store_apps_only_enabled() -> bool:
        return store_apps_only_checkbox.isChecked()

    def store_result_cache_key(query: str, apps_only: bool | None = None) -> str:
        if apps_only is None:
            apps_only = store_apps_only_enabled()
        return f"{query.casefold()}|apps-only={int(apps_only)}"

    def refresh_store_filter_status() -> None:
        if store_apps_only_enabled():
            store_filter_status.setText("Dependency parts hidden")
        else:
            store_filter_status.setText("Showing package parts")

    def refresh_visible_store_results() -> None:
        if current_store_results:
            populate_store_results(list(current_store_results), current_store_query["query"])

    def refresh_store_button_states() -> None:
        if not controls_ready["ready"]:
            return
        store_search_btn.setEnabled(not busy_state["busy"])
        for button in store_row_buttons:
            button.setEnabled(not busy_state["busy"])

    def refresh_store_selection_details() -> None:
        store_app = selected_store_app()
        if store_app is None:
            store_detail_icon.setPixmap(pixmap_for_icon(app_icon, 40))
            store_detail.setText("Popular apps install through App Manager's normal verified install flow.")
        else:
            store_detail_icon.setPixmap(pixmap_for_icon(icon_for_store(store_app), 40))
            installed_note = "\nAlready installed. Manage it from Installed Apps." if store_app_installed(store_app) else ""
            store_detail.setText(f"{store_app.name}\n{store_app.source} | {store_app.target}\n{store_app.summary}{installed_note}")
        refresh_store_button_states()

    def selected_update_count() -> int:
        return sum(1 for app in selected_managed_apps() if app.update_available)

    def total_update_count() -> int:
        return sum(1 for managed in all_installed_rows if managed.update_available)

    def refresh_update_button_states() -> None:
        if not controls_ready["ready"]:
            return
        action_enabled = not busy_state["busy"]
        update_enabled = not busy_state["busy"] and not update_state["running"]
        selected_apps = selected_managed_apps()
        for button in app_row_buttons:
            button.setEnabled(action_enabled)
        for button in app_update_row_buttons:
            button.setEnabled(update_enabled)
        remove_selected_btn.setEnabled(action_enabled and any(managed.removable for managed in selected_apps))
        update_selected_btn.setEnabled(update_enabled and selected_update_count() > 0)
        if busy_state["busy"] or update_state["running"]:
            update_all_btn.setEnabled(False)
            return
        update_all_btn.setEnabled(total_update_count() > 0)

    def set_busy(busy: bool) -> None:
        busy_state["busy"] = busy
        for button in action_buttons:
            button.setEnabled(not busy)
        refresh_update_button_states()
        refresh_store_button_states()
        if busy:
            set_activity("Working")
        else:
            set_progress(1, 1, "Ready")

    def open_apps_folder() -> None:
        paths.launchers_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["xdg-open", str(paths.launchers_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def populate_store_results(results: list[StoreApp], query: str) -> None:
        is_popular = query == POPULAR_STORE_QUERY
        current_store_results[:] = list(results)
        current_store_query["query"] = query
        store_row_buttons.clear()
        installed_keys, installed_tokens = installed_store_index()
        previous_signal_state = store_tree.blockSignals(True)
        store_tree.setUpdatesEnabled(False)
        try:
            store_tree.clear()
            for store_app in results:
                row = QtWidgets.QTreeWidgetItem([store_app.name, store_app.source, store_app.summary, ""])
                row.setData(0, Qt.ItemDataRole.UserRole, store_app)
                row.setIcon(0, icon_for_store(store_app))
                row.setSizeHint(0, QtCore.QSize(0, 58))
                already_installed = store_app_matches_installed(store_app, installed_keys, installed_tokens)
                if already_installed:
                    row.setText(1, f"{store_app.source} | Installed")
                    for column in range(4):
                        row.setForeground(column, QtGui.QBrush(QtGui.QColor(muted)))
                        row.setBackground(column, QtGui.QBrush(QtGui.QColor(disabled_bg)))
                store_tree.addTopLevelItem(row)
                if already_installed:
                    installed_btn = make_button("Installed", "secondary", lambda: None)
                    installed_btn.setEnabled(False)
                    store_tree.setItemWidget(row, 3, make_row_actions([installed_btn]))
                else:
                    install_row_btn = make_button("Install", "accent", lambda _checked=False, app=store_app: run_store_install_app(app))
                    store_tree.setItemWidget(row, 3, make_row_actions([install_row_btn]))
                    store_row_buttons.append(install_row_btn)
        finally:
            store_tree.blockSignals(previous_signal_state)
            store_tree.setUpdatesEnabled(True)
        store_count_label.setText(
            f"{len(results)} popular" if is_popular else f"{len(results)} result{'s' if len(results) != 1 else ''}"
        )
        if results:
            store_tree.setCurrentItem(store_tree.topLevelItem(0))
            if is_popular:
                set_status("Showing popular apps")
            else:
                set_status(f"Found {len(results)} result{'s' if len(results) != 1 else ''} for {query}")
        else:
            store_detail.setText("No matching apps were found in APT, Snap, or Flatpak.")
            set_status("No popular apps available" if is_popular else f"No store results for {query}")
        refresh_store_selection_details()

    def run_store_search() -> None:
        query = store_search.text().strip()
        if not query:
            populate_store_results(list(POPULAR_STORE_APPS), POPULAR_STORE_QUERY)
            return
        apps_only = store_apps_only_enabled()
        cache_key = store_result_cache_key(query, apps_only)
        if cache_key in store_results_cache:
            populate_store_results(store_results_cache[cache_key], query)
            set_status(f"Showing cached Store results for {query}")
            return
        set_busy(True)
        set_activity("Searching app sources")
        store_count_label.setText("Searching...")
        append_log(f"\nStore search: {query}\n", "heading")

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False, verbose=args.verbose)
                output_queue.put(("store_results", (query, apps_only, installer.search_store(query, apps_only=apps_only))))
            except Exception as exc:
                output_queue.put(("store_search_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def refresh_store_filter() -> None:
        refresh_store_filter_status()
        query = store_search.text().strip()
        if not query:
            populate_store_results(list(POPULAR_STORE_APPS), POPULAR_STORE_QUERY)
            return
        cache_key = store_result_cache_key(query)
        if cache_key in store_results_cache:
            populate_store_results(store_results_cache[cache_key], query)
            set_status(f"Showing cached Store results for {query}")
            return
        if not busy_state["busy"]:
            run_store_search()

    def fail_store_search(message: str) -> None:
        set_busy(False)
        store_count_label.setText("Search failed")
        append_log(f"\nStore search failed: {message}\n", "error")
        set_status("Store search failed")

    def run_store_install_app(store_app: StoreApp) -> None:
        if store_app_installed(store_app):
            QtWidgets.QMessageBox.information(window, APP_NAME, f"{store_app.name} is already installed.")
            return
        run_install_targets([store_app.target], f"Store install: {store_app.name}")

    def run_store_install() -> None:
        store_app = selected_store_app()
        if store_app is None:
            QtWidgets.QMessageBox.warning(window, APP_NAME, "Choose a store result first.")
            return
        run_store_install_app(store_app)

    def refresh_install_list() -> None:
        install_list.clear()
        for target in install_targets:
            info = detect_target(target)
            item = QtWidgets.QListWidgetItem(f"{info.label}: {info.detail}")
            item.setIcon(app_icon)
            install_list.addItem(item)
        install_count_label.setText(f"{len(install_targets)} opened")

    def package_target() -> str | None:
        return autodetect_text_target(package_entry.text().strip())

    def selected_install_targets() -> list[str]:
        targets = list(install_targets)
        package = package_target()
        if package:
            targets.append(package)
        return targets

    def trusted_installer_targets(targets: list[str]) -> list[str]:
        trusted_targets: list[str] = []
        if not trust_checkbox.isChecked() or dry_run_checkbox.isChecked():
            return trusted_targets
        for target in targets:
            info = detect_target(target)
            path = Path(info.target).expanduser()
            if info.kind == "installer-or-binary" and path.name.lower().endswith((".run", ".bin", ".sh")):
                trusted_targets.append(str(path))
        return trusted_targets

    def confirm_trusted_installers(targets: list[str]) -> bool:
        trusted_targets = trusted_installer_targets(targets)
        if not trusted_targets:
            return True
        names = "\n".join(trusted_installer_summary(target) for target in trusted_targets[:8])
        if len(trusted_targets) > 8:
            names += f"\n...and {len(trusted_targets) - 8} more"
        result = QtWidgets.QMessageBox.question(
            window,
            APP_NAME,
            "This will run installer scripts with the permissions they request.\n\n"
            f"{names}\n\nOnly continue if you trust these files.",
        )
        return result == QtWidgets.QMessageBox.StandardButton.Yes

    def item_app(item: object) -> ManagedApp | None:
        value = item.data(0, Qt.ItemDataRole.UserRole)
        return value if isinstance(value, ManagedApp) else None

    def selected_managed_apps() -> list[ManagedApp]:
        return [app for app in (item_app(item) for item in apps_tree.selectedItems()) if app is not None]

    def selected_protected_apps() -> list[ManagedApp]:
        return [app for app in (item_app(item) for item in protected_tree.selectedItems()) if app is not None]

    def app_search_text(managed: ManagedApp) -> str:
        cache_key = id(managed)
        cached = app_search_text_cache.get(cache_key)
        if cached is not None:
            return cached
        haystack = " ".join(
            [
                app_display_name(managed),
                managed.name,
                app_source_label(managed),
                managed_app_status(managed),
                managed.remove_target,
                managed.protected_reason,
                " ".join(managed.related_names),
            ]
        ).lower()
        app_search_text_cache[cache_key] = haystack
        return haystack

    def app_matches_query(managed: ManagedApp, query: str) -> bool:
        if not query:
            return True
        return query in app_search_text(managed)

    def populate_tree(tree: object, rows: list[ManagedApp], protected: bool = False, *, row_actions: bool = True) -> None:
        tree_id = id(tree)
        token = tree_populate_tokens.get(tree_id, 0) + 1
        tree_populate_tokens[tree_id] = token
        previous_signal_state = tree.blockSignals(True)
        tree.setUpdatesEnabled(False)

        def add_row(managed: ManagedApp) -> None:
            is_protected = protected or managed.protected
            third = managed.protected_reason if protected else managed_app_status(managed)
            values = [app_display_name(managed), app_source_label(managed), third]
            if row_actions:
                values.append("")
            row = QtWidgets.QTreeWidgetItem(values)
            row.setData(0, Qt.ItemDataRole.UserRole, managed)
            row.setIcon(0, icon_for_app(managed))
            row.setSizeHint(0, QtCore.QSize(0, 58))
            if managed.update_available:
                for column in range(tree.columnCount()):
                    row.setBackground(column, QtGui.QBrush(QtGui.QColor(accent_soft)))
            tree.addTopLevelItem(row)
            if not row_actions:
                return
            row_buttons: list[object] = []
            if managed.update_available and managed.kind in {"apt", "deb", "snap", "flatpak"} and managed.remove_target:
                update_row_btn = make_button("Update", "update", lambda _checked=False, app=managed: run_update_apps([app], f"Update {app_display_name(app)}"))
                row_buttons.append(update_row_btn)
                app_row_buttons.append(update_row_btn)
                app_update_row_buttons.append(update_row_btn)
            if managed.removable:
                if is_protected:
                    remove_row_btn = make_button("Remove Anyway", "danger", lambda _checked=False, app=managed: run_remove_protected_apps([app]))
                else:
                    remove_row_btn = make_button("Remove", "danger", lambda _checked=False, app=managed: run_remove_apps([app]))
                row_buttons.append(remove_row_btn)
                app_row_buttons.append(remove_row_btn)
            if row_buttons:
                tree.setItemWidget(row, 3, make_row_actions(row_buttons))

        try:
            tree.clear()
            if not row_actions and len(rows) > 150:
                tree.setUpdatesEnabled(True)
                tree.blockSignals(previous_signal_state)
                batch_state = {"index": 0}
                batch_size = 40

                def add_batch() -> None:
                    if tree_populate_tokens.get(tree_id) != token:
                        return
                    start = batch_state["index"]
                    stop = min(start + batch_size, len(rows))
                    tree.setUpdatesEnabled(False)
                    try:
                        for managed in rows[start:stop]:
                            add_row(managed)
                    finally:
                        tree.setUpdatesEnabled(True)
                    batch_state["index"] = stop
                    if stop < len(rows):
                        QtCore.QTimer.singleShot(0, add_batch)

                QtCore.QTimer.singleShot(0, add_batch)
                return
            for managed in rows:
                add_row(managed)
        finally:
            tree.blockSignals(previous_signal_state)
            tree.setUpdatesEnabled(True)

    def filter_app_lists() -> None:
        managed_query = apps_search.text().strip().lower()
        protected_query = protected_search.text().strip().lower()
        all_app_rows = list(all_installed_rows)
        managed_rows = [
            managed
            for managed in all_app_rows
            if app_matches_query(managed, managed_query)
        ]
        protected_rows = [
            managed
            for managed in all_protected_rows
            if app_matches_query(managed, protected_query)
        ]
        app_row_buttons.clear()
        app_update_row_buttons.clear()
        populate_tree(apps_tree, managed_rows, row_actions=False)
        if stack.currentWidget() is protected_page:
            populate_tree(protected_tree, protected_rows, protected=True, row_actions=False)
        else:
            tree_populate_tokens[id(protected_tree)] = tree_populate_tokens.get(id(protected_tree), 0) + 1
            protected_tree.clear()
        apps_count_label.setText(f"{len(managed_rows)} of {len(all_app_rows)} shown")
        protected_count_label.setText(f"{len(protected_rows)} of {len(all_protected_rows)} shown")
        refresh_update_button_states()
        refresh_managed_selection_details()
        refresh_protected_selection_details()

    def refresh_managed_selection_details() -> None:
        selected = selected_managed_apps()
        if not selected:
            apps_detail.setText("Choose an app to see its source, update state, and uninstall target.")
            refresh_update_button_states()
            return
        if len(selected) > 1:
            update_count = sum(1 for managed in selected if managed.update_available)
            removable_count = sum(1 for managed in selected if managed.removable)
            apps_detail.setText(f"{len(selected)} apps selected | {removable_count} removable | {update_count} with updates")
            refresh_update_button_states()
            return
        managed = selected[0]
        parts = [app_source_label(managed), managed_app_status(managed)]
        if managed.remove_target:
            parts.append(managed.remove_target)
        related = app_related_text(managed)
        if related:
            parts.append(related)
        detail = f"{app_display_name(managed)}\n" + " | ".join(part for part in parts if part)
        if managed.protected:
            reason = managed.protected_reason or "Most users should keep this installed."
            detail = f"{detail}\n{reason}"
        apps_detail.setText(detail)
        refresh_update_button_states()

    def refresh_protected_selection_details() -> None:
        selected = selected_protected_apps()
        if not selected:
            protected_detail.setText("Choose an app to see why App Manager keeps it separate.")
            return
        if len(selected) > 1:
            update_count = sum(1 for managed in selected if managed.update_available)
            protected_detail.setText(f"{len(selected)} protected apps selected | {update_count} with updates")
            return
        managed = selected[0]
        reason = managed.protected_reason or "Most users should keep this installed."
        parts = [app_source_label(managed), managed.remove_target]
        protected_detail.setText(f"{app_display_name(managed)}\n{' | '.join(part for part in parts if part)}\n{reason}")

    def refresh_remove_list() -> None:
        if scan_state["running"]:
            return
        scan_state["running"] = True
        app_search_text_cache.clear()
        apps_count_label.setText("Scanning...")
        protected_count_label.setText("Scanning...")
        refresh_update_button_states()
        cached_apps = UniversalInstaller(paths, dry_run=False).read_app_scan_cache()
        if cached_apps:
            apply_scanned_apps(cached_apps, cached=True)
            set_activity("Refreshing apps in the background")
        else:
            set_activity("Scanning installed apps")

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False)
                apps_found = installer.scan_installed_apps(sync_launchers=True)
                installer.write_app_scan_cache(apps_found)
                output_queue.put(("apps_scanned", apps_found))
            except Exception as exc:
                output_queue.put(("apps_scan_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_scanned_apps(apps_found: list[ManagedApp], *, cached: bool = False) -> None:
        if not cached:
            scan_state["running"] = False
        app_search_text_cache.clear()
        all_installed_rows.clear()
        all_managed_rows.clear()
        all_protected_rows.clear()
        for managed in apps_found:
            all_installed_rows.append(managed)
            if managed.protected:
                all_protected_rows.append(managed)
            else:
                all_managed_rows.append(managed)
        filter_app_lists()
        refresh_visible_store_results()
        if cached:
            set_status("Showing cached apps while refreshing")
            return
        set_progress(1, 1, "Ready")
        start_update_check(apps_found)

    def fail_app_scan(message: str) -> None:
        scan_state["running"] = False
        filter_app_lists()
        set_progress(1, 1, "Ready")
        append_log(f"\nApp scan failed: {message}\n", "error")

    def start_update_check(apps_found: list[ManagedApp]) -> None:
        updateable = [managed for managed in apps_found if managed.kind in {"apt", "deb", "snap", "flatpak"} and managed.remove_target]
        if update_state["running"] or not updateable:
            return
        update_state["running"] = True
        set_status("Checking for app updates")
        refresh_update_button_states()

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False)
                checked_apps = installer.mark_apps_with_updates(apps_found)
                installer.write_app_scan_cache(checked_apps)
                output_queue.put(("apps_updates_checked", checked_apps))
            except Exception as exc:
                output_queue.put(("apps_update_check_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_update_checked_apps(apps_found: list[ManagedApp]) -> None:
        update_state["running"] = False
        app_search_text_cache.clear()
        all_installed_rows.clear()
        all_managed_rows.clear()
        all_protected_rows.clear()
        for managed in apps_found:
            all_installed_rows.append(managed)
            if managed.protected:
                all_protected_rows.append(managed)
            else:
                all_managed_rows.append(managed)
        filter_app_lists()
        refresh_visible_store_results()
        update_count = sum(1 for managed in apps_found if managed.update_available)
        if update_count:
            set_status(f"{update_count} app update(s) available")
            if update_state["last_notified_count"] != update_count:
                update_state["last_notified_count"] = update_count
                noun = "app has" if update_count == 1 else "apps have"
                notify_desktop(APP_NAME, f"{update_count} {noun} updates available.")
        elif not scan_state["running"]:
            set_status("Ready")

    def fail_update_check(message: str) -> None:
        update_state["running"] = False
        refresh_update_button_states()
        if not scan_state["running"]:
            set_status("Ready")
        append_log(f"\nUpdate check failed: {message}\n", "error")

    def run_install_targets(targets: list[str], heading: str = "Install run") -> None:
        set_busy(True)
        set_activity(f"Installing 0 of {len(targets)}")
        append_log(f"\n{heading}\n", "heading")

        def worker() -> None:
            failures = 0
            already_installed = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_checkbox.isChecked(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_combo.currentText(),
                trust_installers=trust_checkbox.isChecked(),
                trusted_installers_confirmed=True,
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(targets)
                for index, target in enumerate(targets, start=1):
                    output_queue.put(("activity", f"Installing {index} of {total}"))
                    print(f"\nTarget: {target}")
                    try:
                        result = installer.install(target)
                        print(f"OK: {result.message}")
                        if result.managed_path:
                            print(f"Managed path: {result.managed_path}")
                        for launcher in result.launchers:
                            print(f"App folder launcher: {launcher}")
                    except AppAlreadyInstalled as exc:
                        already_installed += 1
                        print(f"ALREADY INSTALLED: {exc}")
                    except InstallerError as exc:
                        failures += 1
                        print(f"ERROR: {exc}")
                    except Exception as exc:
                        failures += 1
                        print(f"ERROR: Unexpected failure: {exc}")
                    output_queue.put(("progress", (index, total, f"Processed {index} of {total}")))
            output_queue.put(("install_done", {"failures": failures, "already_installed": already_installed}))

        threading.Thread(target=worker, daemon=True).start()

    def run_install() -> None:
        targets = selected_install_targets()
        if not targets:
            QtWidgets.QMessageBox.warning(window, APP_NAME, "Open an app file with App Manager or enter an app name.")
            return
        if not confirm_trusted_installers(targets):
            return
        run_install_targets(targets)

    def run_remove_apps(apps_to_remove: list[ManagedApp]) -> None:
        if not apps_to_remove:
            QtWidgets.QMessageBox.warning(window, APP_NAME, "Choose an app to remove.")
            return
        launcher_only = [managed for managed in apps_to_remove if managed.kind == "launcher"]
        if launcher_only:
            names = "\n".join(managed.name for managed in launcher_only[:8])
            if len(launcher_only) > 8:
                names += f"\n...and {len(launcher_only) - 8} more"
            result = QtWidgets.QMessageBox.question(
                window,
                APP_NAME,
                "These entries are shortcuts only. App Manager can remove or hide the launcher, "
                "but it may not uninstall the actual app.\n\n"
                f"{names}\n\nContinue?",
            )
            if result != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        set_busy(True)
        set_activity(f"Removing 0 of {len(apps_to_remove)}")
        append_log("\nRemove run\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_checkbox.isChecked(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_combo.currentText(),
                trust_installers=trust_checkbox.isChecked(),
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(apps_to_remove)
                for index, managed in enumerate(apps_to_remove, start=1):
                    output_queue.put(("activity", f"Removing {index} of {total}"))
                    try:
                        print(installer.remove_managed_app(managed))
                    except InstallerError as exc:
                        failures += 1
                        print(f"ERROR: {exc}")
                    except Exception as exc:
                        failures += 1
                        print(f"ERROR: Unexpected failure: {exc}")
                    output_queue.put(("progress", (index, total, f"Processed {index} of {total}")))
            output_queue.put(("remove_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def run_remove() -> None:
        run_remove_apps(selected_managed_apps())

    def selected_update_apps() -> list[ManagedApp]:
        return [
            managed
            for managed in selected_managed_apps()
            if managed.update_available and managed.kind in {"apt", "deb", "snap", "flatpak"} and managed.remove_target
        ]

    def all_update_apps() -> list[ManagedApp]:
        return [
            managed
            for managed in all_installed_rows
            if managed.update_available and managed.kind in {"apt", "deb", "snap", "flatpak"} and managed.remove_target
        ]

    def run_update_apps(apps_to_update: list[ManagedApp], label: str) -> None:
        if not apps_to_update:
            QtWidgets.QMessageBox.warning(window, APP_NAME, "No updateable package-managed apps are selected.")
            return
        set_busy(True)
        set_activity(f"Updating 0 of {len(apps_to_update)}")
        append_log(f"\n{label}\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_checkbox.isChecked(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_combo.currentText(),
                trust_installers=trust_checkbox.isChecked(),
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(apps_to_update)
                output_queue.put(("activity", f"Updating {total} app(s)"))
                try:
                    updated, failures = installer.update_apps_batch(apps_to_update)
                    skipped = total - updated
                    if skipped:
                        print(f"Skipped {skipped} app(s) that do not support automatic updates.")
                except Exception as exc:
                    failures = total
                    print(f"ERROR: Unexpected failure: {exc}")
                output_queue.put(("progress", (total, total, f"Updated {total - failures} of {total}")))
            output_queue.put(("update_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def run_update_selected() -> None:
        if update_state["running"]:
            QtWidgets.QMessageBox.information(window, APP_NAME, "Still checking for updates. Try again in a moment.")
            return
        apps_to_update = selected_update_apps()
        if not apps_to_update:
            QtWidgets.QMessageBox.information(window, APP_NAME, "No selected apps are marked as needing updates.")
            return
        run_update_apps(apps_to_update, "Update selected apps")

    def run_update_all() -> None:
        if update_state["running"]:
            QtWidgets.QMessageBox.information(window, APP_NAME, "Still checking for updates. Try again in a moment.")
            return
        apps_to_update = all_update_apps()
        if not apps_to_update:
            QtWidgets.QMessageBox.information(window, APP_NAME, "No apps are marked as needing updates.")
            return
        run_update_apps(apps_to_update, "Update all available updates")

    def run_remove_protected_apps(apps_to_remove: list[ManagedApp]) -> None:
        if not apps_to_remove:
            QtWidgets.QMessageBox.warning(window, APP_NAME, "Choose a protected app first.")
            return
        names = "\n".join(managed.name for managed in apps_to_remove[:8])
        if len(apps_to_remove) > 8:
            names += f"\n...and {len(apps_to_remove) - 8} more"
        result = QtWidgets.QMessageBox.question(
            window,
            APP_NAME,
            "These apps may be part of the desktop, drivers, operating system, dependencies, or tools most users should not remove.\n\n"
            f"{names}\n\nRemove anyway?",
        )
        if result != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        set_busy(True)
        set_activity(f"Removing 0 of {len(apps_to_remove)}")
        append_log("\nProtected remove run\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(
                paths,
                dry_run=dry_run_checkbox.isChecked(),
                verbose=args.verbose,
                flatpak_scope=flatpak_scope_combo.currentText(),
                trust_installers=trust_checkbox.isChecked(),
                gui_auth=True,
            )
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                total = len(apps_to_remove)
                for index, managed in enumerate(apps_to_remove, start=1):
                    output_queue.put(("activity", f"Removing {index} of {total}"))
                    try:
                        print(installer.remove_managed_app(managed))
                    except InstallerError as exc:
                        failures += 1
                        print(f"ERROR: {exc}")
                    except Exception as exc:
                        failures += 1
                        print(f"ERROR: Unexpected failure: {exc}")
                    output_queue.put(("progress", (index, total, f"Processed {index} of {total}")))
            output_queue.put(("remove_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def run_remove_protected() -> None:
        run_remove_protected_apps(selected_protected_apps())

    def set_driver_text(text: str) -> None:
        query = drivers_search.text().strip().lower()
        if query:
            lines = [line for line in text.splitlines() if query in line.lower()]
            text = "\n".join(lines) if lines else "No driver lines match your search."
        drivers_text.setPlainText(text)
        drivers_text._app_manager_full_text = text  # type: ignore[attr-defined]

    def apply_driver_scan(text: str, *, notify: bool = True) -> None:
        drivers_text._app_manager_source_text = text  # type: ignore[attr-defined]
        set_driver_text(text)
        if UniversalInstaller(paths).driver_update_needed(text):
            set_status("Recommended driver update available")
            if notify and not driver_state["notified"]:
                driver_state["notified"] = True
                notify_desktop(APP_NAME, "A recommended driver update is available.")

    def filter_driver_text() -> None:
        set_driver_text(str(getattr(drivers_text, "_app_manager_source_text", drivers_text.toPlainText())))

    def run_driver_action(action: str) -> None:
        set_busy(True)
        set_activity("Checking drivers" if action == "scan" else "Working with drivers")
        append_log(f"\nDriver action: {action}\n", "heading")

        def worker() -> None:
            failures = 0
            writer = QueueWriter(output_queue)
            installer = UniversalInstaller(paths, dry_run=dry_run_checkbox.isChecked(), gui_auth=True)
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                try:
                    if action == "scan":
                        output_queue.put(("drivers", installer.scan_drivers()))
                    elif action == "install":
                        print(installer.install_recommended_drivers())
                        output_queue.put(("drivers", installer.scan_drivers()))
                    elif action == "native":
                        print(installer.open_native_driver_manager())
                except InstallerError as exc:
                    failures += 1
                    print(f"ERROR: {exc}")
                except Exception as exc:
                    failures += 1
                    print(f"ERROR: Unexpected failure: {exc}")
            output_queue.put(("drivers_done", failures))

        threading.Thread(target=worker, daemon=True).start()

    def start_driver_update_check() -> None:
        if driver_state["running"]:
            return
        driver_state["running"] = True

        def worker() -> None:
            try:
                installer = UniversalInstaller(paths, dry_run=False)
                output_queue.put(("drivers_checked", installer.scan_drivers()))
            except Exception as exc:
                output_queue.put(("drivers_check_failed", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def finish_work(event: str, payload: object) -> None:
        if isinstance(payload, dict):
            failures = int(payload.get("failures", 0))
            already_installed = int(payload.get("already_installed", 0))
        else:
            failures = int(payload)
            already_installed = 0
        set_progress(1, 1, "Finished")
        set_busy(False)
        refresh_remove_list()
        if event == "install_done" and not failures and not already_installed and not dry_run_checkbox.isChecked():
            install_targets.clear()
            refresh_install_list()
            package_entry.clear()
        completion_message = install_completion_message(failures, already_installed)
        if failures:
            window.exit_code = 1  # type: ignore[attr-defined]
            append_log(f"\n{completion_message}\n", "error")
            QtWidgets.QMessageBox.warning(window, APP_NAME, completion_message)
        elif already_installed:
            append_log(f"\n{completion_message}\n", "error")
            QtWidgets.QMessageBox.information(window, APP_NAME, completion_message)
        else:
            append_log(f"\n{completion_message}\n", "success")
            if event != "drivers_done":
                QtWidgets.QMessageBox.information(window, APP_NAME, completion_message)
        if not scan_state["running"]:
            set_status("Ready")

    def poll_queue() -> None:
        try:
            while True:
                event, payload = output_queue.get_nowait()
                if event == "status":
                    set_status(str(payload))
                elif event == "activity":
                    set_activity(str(payload))
                elif event == "progress":
                    current, total, label = payload  # type: ignore[misc]
                    set_progress(float(current), int(total), str(label))
                elif event == "drivers":
                    apply_driver_scan(str(payload))
                elif event == "drivers_checked":
                    driver_state["running"] = False
                    apply_driver_scan(str(payload))
                elif event == "drivers_check_failed":
                    driver_state["running"] = False
                    append_log(f"\nDriver update check failed: {payload}\n", "error")
                elif event == "apps_scanned":
                    apply_scanned_apps(payload)  # type: ignore[arg-type]
                elif event == "apps_scan_failed":
                    fail_app_scan(str(payload))
                elif event == "apps_updates_checked":
                    apply_update_checked_apps(payload)  # type: ignore[arg-type]
                elif event == "apps_update_check_failed":
                    fail_update_check(str(payload))
                elif event == "store_results":
                    query, apps_only, results = payload  # type: ignore[misc]
                    store_results_cache[store_result_cache_key(str(query), bool(apps_only))] = list(results)  # type: ignore[arg-type]
                    set_busy(False)
                    if str(query).strip() == store_search.text().strip() and bool(apps_only) == store_apps_only_enabled():
                        populate_store_results(results, str(query))  # type: ignore[arg-type]
                    else:
                        refresh_store_filter()
                elif event == "store_search_failed":
                    fail_store_search(str(payload))
                elif event in {"install_done", "remove_done", "update_done", "drivers_done"}:
                    finish_work(event, payload)
                else:
                    append_log(str(payload), event)
        except queue.Empty:
            pass

    app_filter_timer = QtCore.QTimer(window)
    app_filter_timer.setSingleShot(True)
    app_filter_timer.setInterval(240)
    app_filter_timer.timeout.connect(filter_app_lists)
    driver_filter_timer = QtCore.QTimer(window)
    driver_filter_timer.setSingleShot(True)
    driver_filter_timer.setInterval(120)
    driver_filter_timer.timeout.connect(filter_driver_text)

    def schedule_app_filter() -> None:
        app_filter_timer.start()

    def schedule_driver_filter() -> None:
        driver_filter_timer.start()

    apps_search.textChanged.connect(lambda _text: schedule_app_filter())
    protected_search.textChanged.connect(lambda _text: schedule_app_filter())
    apps_tree.itemSelectionChanged.connect(refresh_managed_selection_details)
    protected_tree.itemSelectionChanged.connect(refresh_protected_selection_details)
    store_tree.itemSelectionChanged.connect(refresh_store_selection_details)
    store_tree.itemDoubleClicked.connect(lambda _item, _column: run_store_install())
    store_search.returnPressed.connect(run_store_search)
    store_apps_only_checkbox.stateChanged.connect(lambda _state: refresh_store_filter())
    package_entry.returnPressed.connect(run_install)
    drivers_search.textChanged.connect(lambda _text: schedule_driver_filter())

    controls_ready["ready"] = True
    refresh_update_button_states()
    refresh_store_button_states()
    refresh_store_filter_status()
    populate_store_results(list(POPULAR_STORE_APPS), POPULAR_STORE_QUERY)
    for target in getattr(args, "targets", []) or []:
        normalized = normalize_target(target)
        if normalized and normalized not in install_targets:
            install_targets.append(normalized)
    refresh_install_list()
    show_page("install" if install_targets else "store")
    append_log(f"{APP_NAME} ready.\n")
    if install_targets:
        set_status("Ready to install")
        QtCore.QTimer.singleShot(250, install_btn.setFocus)

    timer = QtCore.QTimer(window)
    timer.timeout.connect(poll_queue)
    timer.start(100)
    QtCore.QTimer.singleShot(2500, request_app_scan)
    QtCore.QTimer.singleShot(1500, start_driver_update_check)
    window.exit_code = 0  # type: ignore[attr-defined]
    window.show()

    def refresh_kwin_window_icon() -> None:
        app.setWindowIcon(app_icon)
        window.setWindowIcon(app_icon)
        with contextlib.suppress(Exception):
            handle = window.windowHandle()
            if handle is not None:
                handle.setIcon(app_icon)

    refresh_kwin_window_icon()
    QtCore.QTimer.singleShot(0, refresh_kwin_window_icon)
    QtCore.QTimer.singleShot(250, refresh_kwin_window_icon)
    return_code = app.exec()
    return int(getattr(window, "exit_code", return_code))


def run_gui(args: argparse.Namespace) -> int:
    if getattr(args, "tk", False):
        return run_tk_gui(args)
    try:
        return run_qt_gui(args)
    except InstallerError as exc:
        if "Qt for Python" not in str(exc):
            raise
        print(f"Warning: {exc}", file=sys.stderr)
        print("Falling back to the basic Tk interface.", file=sys.stderr)
        return run_tk_gui(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app-manager",
        description="Install and remove Ubuntu/Kubuntu app formats from one manager.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """\
            Examples:
              app-manager install ~/Downloads/App.AppImage
              app-manager install ~/Downloads/app.deb
              app-manager install ~/Downloads/app.tar.gz
              app-manager install flatpak:org.videolan.VLC
              app-manager install snap:spotify
              app-manager doctor
              app-manager update all
              app-manager update apt:vlc snap:spotify flatpak:org.videolan.VLC
            """
        ),
    )
    parser.add_argument(
        "--root",
        default=str(DEFAULT_ROOT),
        help=f"managed root folder (default: {DEFAULT_ROOT})",
    )
    parser.add_argument(
        "--menu-dir",
        default=str(DEFAULT_MENU_DIR),
        help=f"desktop app menu folder (default: {DEFAULT_MENU_DIR})",
    )
    parser.add_argument("--dry-run", action="store_true", help="show what would happen without changing files")
    parser.add_argument("--verbose", action="store_true", help="print extra details")
    parser.add_argument("--version", action="version", version=f"%(prog)s {app_version()}")
    parser.add_argument(
        "--flatpak-scope",
        choices=("user", "system"),
        default="user",
        help="install Flatpaks for the current user or system-wide",
    )
    parser.add_argument(
        "--trust-installers",
        action="store_true",
        help="execute .run/.bin/.sh installer files instead of registering them as portable apps",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="skip trusted-installer confirmation prompts after --trust-installers is set",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    install_parser = subparsers.add_parser("install", help="install or register one or more app targets")
    install_parser.add_argument("targets", nargs="+", help="files, directories, or apt:/snap:/flatpak: specs")
    subparsers.add_parser("doctor", help="check distro and helper commands")
    subparsers.add_parser("list", help="list recorded installs")
    remove_parser = subparsers.add_parser("remove", help="remove apps installed through App Manager")
    remove_parser.add_argument("receipts", nargs="+", help="receipt IDs or receipt JSON paths from app-manager list")
    sync_parser = subparsers.add_parser("sync", help="scan installed apps and mirror launchers into the AppManager folder")
    sync_parser.set_defaults(sync=True)
    update_parser = subparsers.add_parser("update", help="update package-managed apps")
    update_parser.add_argument(
        "targets",
        nargs="*",
        help="all, or app targets such as apt:vlc, snap:spotify, flatpak:org.videolan.VLC",
    )
    drivers_parser = subparsers.add_parser("drivers", help="scan or install Ubuntu drivers")
    drivers_parser.add_argument("action", choices=("scan", "install", "native"), nargs="?", default="scan")
    gui_parser = subparsers.add_parser("gui", help="open the desktop installer GUI")
    gui_parser.add_argument("--tk", action="store_true", help="use the older Tk fallback interface")
    gui_parser.add_argument("targets", nargs="*", help="files passed by a file manager")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = InstallPaths(root=Path(args.root).expanduser(), menu_dir=Path(args.menu_dir).expanduser())

    try:
        if args.command == "doctor":
            return run_doctor(paths)
        if args.command == "list":
            return list_installs(paths)
        if args.command == "gui":
            return run_gui(args)
        if args.command == "sync":
            installer = UniversalInstaller(paths, dry_run=args.dry_run, verbose=args.verbose)
            apps = installer.scan_installed_apps(sync_launchers=True)
            print(f"Found {len(apps)} apps.")
            print(f"Synced launchers into: {paths.launchers_dir}")
            return 0
        if args.command == "update":
            installer = UniversalInstaller(paths, dry_run=args.dry_run, verbose=args.verbose, flatpak_scope=args.flatpak_scope, gui_auth=True)
            targets = args.targets or ["all"]
            if targets == ["all"]:
                apps = installer.scan_installed_apps(sync_launchers=False)
                updated, failures = installer.update_all_supported_apps(apps)
                print(f"{'Would update' if args.dry_run else 'Updated'} {updated} package-managed app(s).")
                return 1 if failures else 0
            failures = 0
            apps_to_update: list[ManagedApp] = []
            for target in targets:
                if target == "all":
                    apps_to_update.extend(installer.scan_installed_apps(sync_launchers=False))
                    continue
                info = detect_target(target)
                if info.kind not in {"apt", "snap", "flatpak"}:
                    failures += 1
                    print(f"ERROR: {target}: use apt:, snap:, flatpak:, or all for updates.", file=sys.stderr)
                    continue
                apps_to_update.append(
                    ManagedApp(
                        app_id=f"{info.kind}:{info.detail}",
                        name=info.detail,
                        kind=info.kind,
                        source=info.label,
                        removable=True,
                        remove_target=info.detail,
                        scope=args.flatpak_scope if info.kind == "flatpak" else "system",
                    )
                )
            if apps_to_update:
                updated, count_failures = installer.update_apps_batch(apps_to_update)
                print(f"{'Would update' if args.dry_run else 'Updated'} {updated} package-managed app(s).")
                failures += count_failures
            return 1 if failures else 0
        if args.command == "drivers":
            installer = UniversalInstaller(paths, dry_run=args.dry_run, verbose=args.verbose, gui_auth=True)
            if args.action == "scan":
                print(installer.scan_drivers())
            elif args.action == "install":
                print(installer.install_recommended_drivers())
            elif args.action == "native":
                print(installer.open_native_driver_manager())
            return 0
        if args.command == "remove":
            installer = UniversalInstaller(
                paths,
                dry_run=args.dry_run,
                verbose=args.verbose,
                flatpak_scope=args.flatpak_scope,
                trust_installers=args.trust_installers,
            )
            failures = 0
            for receipt in args.receipts:
                receipt_path = Path(receipt).expanduser()
                if not receipt_path.exists():
                    receipt_path = paths.receipts_dir / f"{receipt}.json"
                try:
                    print(installer.remove_receipt(receipt_path))
                except InstallerError as exc:
                    failures += 1
                    print(f"ERROR: {receipt}: {exc}", file=sys.stderr)
            return 1 if failures else 0
        if args.command == "install":
            installer = UniversalInstaller(
                paths,
                dry_run=args.dry_run,
                verbose=args.verbose,
                flatpak_scope=args.flatpak_scope,
                trust_installers=args.trust_installers,
                trusted_installers_confirmed=args.yes,
            )
            failures = 0
            for target in args.targets:
                try:
                    result = installer.install(target)
                    print(f"OK: {result.message}")
                    if result.launchers:
                        print("Launchers:")
                        for launcher in result.launchers:
                            print(f"  {launcher}")
                    if result.managed_path:
                        print(f"Managed path: {result.managed_path}")
                except InstallerError as exc:
                    failures += 1
                    print(f"ERROR: {target}: {exc}", file=sys.stderr)
            return 1 if failures else 0
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except InstallerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
