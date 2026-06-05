import base64
import dataclasses
import json
import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import universal_ubuntu_installer as uui


class UniversalInstallerTests(unittest.TestCase):
    def make_installer(self, root: Path) -> uui.UniversalInstaller:
        paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu", icon_theme_dir=root / "icons")
        return uui.UniversalInstaller(paths)

    def test_embedded_window_icon_is_png(self) -> None:
        icon_bytes = base64.b64decode(uui.APP_ICON_PNG_BASE64, validate=True)

        self.assertTrue(icon_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_paths_keep_visible_app_folder_flat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")

            paths.ensure()

            self.assertEqual(paths.apps_dir, root / "managed")
            self.assertEqual(paths.launchers_dir, root / "managed")
            self.assertTrue((root / "managed" / ".app-manager" / "receipts").exists())
            self.assertFalse((root / "managed" / "apps").exists())
            self.assertFalse((root / "managed" / "All Apps").exists())
            self.assertFalse((root / "managed" / "receipts").exists())
            self.assertFalse((root / "managed" / "sources").exists())

    def test_app_version_reads_project_version_file(self) -> None:
        expected = Path("VERSION").read_text(encoding="utf-8").strip()

        self.assertEqual(uui.app_version(), expected)

    def test_install_completion_message_separates_already_installed(self) -> None:
        self.assertEqual(
            uui.install_completion_message(2, 1),
            "Finished with 2 failure(s). 1 app(s) already installed.",
        )
        self.assertEqual(uui.install_completion_message(0, 3), "3 app(s) already installed.")
        self.assertEqual(uui.install_completion_message(0, 0), "Finished successfully.")

    def test_scan_installed_apps_keeps_discovered_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))

            def add_apt(add, *, manual_packages=None):
                add(uui.ManagedApp("apt:zeta", "Zeta", "apt", "APT", True, "zeta"))
                add(uui.ManagedApp("apt:xdg-utils", "XDG Utils", "apt", "APT", True, "xdg-utils", protected=True))

            def add_flatpak(add):
                add(uui.ManagedApp("flatpak:org.kde.krita", "Krita", "flatpak", "Flatpak", True, "org.kde.krita"))

            with (
                mock.patch.object(installer, "read_receipts", return_value=[]),
                mock.patch.object(installer, "manual_apt_packages", return_value=set()),
                mock.patch.object(installer, "desktop_snapshot", return_value=[]),
                mock.patch.object(installer, "add_apt_list_apps", side_effect=add_apt),
                mock.patch.object(installer, "add_flatpak_list_apps", side_effect=add_flatpak),
                mock.patch.object(installer, "add_snap_list_apps", return_value=None),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual([app.name for app in apps], ["Zeta", "XDG Utils", "Krita"])

    def test_ensure_migrates_old_visible_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            managed = root / "managed"
            old_app_dir = managed / "apps" / "CoolApp-123"
            old_launcher_dir = managed / "All Apps"
            old_receipts_dir = managed / "receipts"
            old_app_dir.mkdir(parents=True)
            old_launcher_dir.mkdir(parents=True)
            old_receipts_dir.mkdir(parents=True)
            old_exe = old_app_dir / "CoolApp.AppImage"
            old_exe.write_text("#!/bin/sh\n", encoding="utf-8")
            old_launcher = old_launcher_dir / "cool.desktop"
            old_launcher.write_text(
                f"[Desktop Entry]\nName=Cool\nExec={old_exe}\n",
                encoding="utf-8",
            )
            (old_receipts_dir / "cool.json").write_text(
                '{"managed_path": "' + str(old_exe) + '", "launchers": ["' + str(old_launcher) + '"]}\n',
                encoding="utf-8",
            )
            paths = uui.InstallPaths(root=managed, menu_dir=root / "menu")

            paths.ensure()

            new_exe = managed / "CoolApp-123" / "CoolApp.AppImage"
            new_launcher = managed / "cool.desktop"
            receipt = managed / ".app-manager" / "receipts" / "cool.json"
            self.assertTrue(new_exe.exists())
            self.assertTrue(new_launcher.exists())
            self.assertTrue(receipt.exists())
            self.assertFalse((managed / "apps").exists())
            self.assertFalse((managed / "All Apps").exists())
            self.assertFalse((managed / "receipts").exists())
            self.assertIn(str(new_exe), new_launcher.read_text(encoding="utf-8"))
            receipt_data = receipt.read_text(encoding="utf-8")
            self.assertIn(str(new_exe), receipt_data)
            self.assertIn(str(new_launcher), receipt_data)

    def test_migration_rewrite_does_not_mangle_similar_path_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            old_app = root / "managed" / "apps" / "VLC"
            new_app = root / "managed" / "VLC"
            old_fork = root / "managed" / "apps" / "VLC-fork"
            content = (
                f"Exec={old_app}/vlc --started-from-file\n"
                f"Comment={old_fork}/vlc-fork should stay alone\n"
                f"Icon=file://{old_app}\n"
            )

            rewritten = paths.rewrite_migrated_text(content, {old_app: new_app})

            self.assertIn(f"Exec={new_app}/vlc --started-from-file", rewritten)
            self.assertIn(f"Comment={old_fork}/vlc-fork should stay alone", rewritten)
            self.assertIn(f"Icon=file://{new_app}", rewritten)
            self.assertNotIn(str(root / "managed" / "VLC-fork"), rewritten)

    def test_portable_app_is_copied_and_launcher_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "CoolTool.AppImage"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(source.stat().st_mode | stat.S_IXUSR)

            result = self.make_installer(root).install(str(source))

            self.assertEqual(result.kind, "portable")
            self.assertTrue(result.managed_path)
            self.assertTrue(result.managed_path.exists())
            self.assertTrue(os.access(result.managed_path, os.X_OK))
            self.assertEqual(len(result.launchers), 1)
            self.assertTrue(result.launchers[0].exists())
            self.assertIn("Exec=", result.launchers[0].read_text(encoding="utf-8"))

    def test_portable_without_icon_gets_generated_menu_icon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "CoolTool.AppImage"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(source.stat().st_mode | stat.S_IXUSR)

            installer = self.make_installer(root)
            result = installer.install(str(source))
            launcher_text = result.launchers[0].read_text(encoding="utf-8")

            self.assertIn("Icon=app-manager-cooltool-", launcher_text)
            self.assertTrue(any(installer.paths.icons_dir.glob("scalable/apps/app-manager-cooltool-*.svg")))

    def test_copied_desktop_launcher_writes_start_menu_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.desktop"
            source.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Sample\n"
                "Exec=sample\n"
                "NoDisplay=true\n"
                "OnlyShowIn=GNOME;\n"
                "TryExec=missing-sample\n",
                encoding="utf-8",
            )
            installer = self.make_installer(root)

            launcher = installer.copy_desktop_launcher(source, "app-manager-sample")
            menu_launcher = installer.paths.menu_dir / launcher.name

            self.assertTrue(launcher.exists())
            self.assertTrue(menu_launcher.exists())
            menu_text = menu_launcher.read_text(encoding="utf-8")
            self.assertNotIn("NoDisplay=", menu_text)
            self.assertNotIn("OnlyShowIn=", menu_text)
            self.assertNotIn("TryExec=", menu_text)
            self.assertIn("X-AppManager=true", menu_text)
            self.assertIn("Icon=app-manager-sample", menu_text)

    def test_install_verification_requires_start_menu_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = self.make_installer(root)
            installer.paths.ensure()
            launcher = installer.paths.launchers_dir / "missing-menu.desktop"
            launcher.write_text("[Desktop Entry]\nName=Missing Menu\nExec=true\n", encoding="utf-8")
            result = uui.InstallResult(
                target=str(launcher),
                kind="portable",
                status="installed",
                message="installed",
                launchers=[launcher],
            )

            with self.assertRaisesRegex(uui.InstallerError, "start menu entry was not created"):
                installer.verify_install_result(result)

    def test_finalize_does_not_write_receipt_when_verification_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = self.make_installer(root)
            installer.paths.ensure()
            result = uui.InstallResult(
                target=str(root / "missing.AppImage"),
                kind="portable",
                status="installed",
                message="installed",
                launchers=[],
                managed_path=root / "missing.AppImage",
            )

            with self.assertRaisesRegex(uui.InstallerError, "managed app file was not created"):
                installer.finalize_install(result)

            self.assertEqual(list(installer.paths.receipts_dir.glob("*.json")), [])

    def test_portable_duplicate_gets_already_installed_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "CoolTool.AppImage"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(source.stat().st_mode | stat.S_IXUSR)
            installer = self.make_installer(root)

            installer.install(str(source))

            with self.assertRaisesRegex(uui.AppAlreadyInstalled, "already installed"):
                installer.install(str(source))

    def test_unregistered_existing_portable_file_can_be_registered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "CoolTool.AppImage"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(source.stat().st_mode | stat.S_IXUSR)
            digest = uui.file_hash(source)
            existing_target = root / "managed" / f"cooltool-{digest}" / source.name
            existing_target.parent.mkdir(parents=True)
            existing_target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            installer = self.make_installer(root)

            result = installer.install(str(source))

            self.assertEqual(result.managed_path, existing_target)
            self.assertTrue(result.launchers[0].exists())

    def test_portable_icon_is_installed_into_user_icon_theme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "CoolTool.AppImage"
            icon = root / "CoolTool.svg"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            icon.write_text("<svg xmlns=\"http://www.w3.org/2000/svg\"/>", encoding="utf-8")
            source.chmod(source.stat().st_mode | stat.S_IXUSR)

            installer = self.make_installer(root)
            result = installer.install(str(source))
            launcher_text = result.launchers[0].read_text(encoding="utf-8")

            self.assertIn("Icon=app-manager-cooltool-", launcher_text)
            self.assertTrue(any(installer.paths.icons_dir.glob("scalable/apps/app-manager-cooltool-*.svg")))

    def test_gui_icon_resolution_prefers_bitmap_theme_icon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svg_icon = root / "hicolor" / "scalable" / "apps" / "sample.svg"
            png_icon = root / "hicolor" / "256x256" / "apps" / "sample.png"
            svg_icon.parent.mkdir(parents=True)
            png_icon.parent.mkdir(parents=True)
            svg_icon.write_text("<svg xmlns=\"http://www.w3.org/2000/svg\"/>", encoding="utf-8")
            png_icon.write_bytes(b"\x89PNG\r\n\x1a\n")

            resolved = uui.resolve_icon_path(
                "sample",
                extra_roots=(root,),
                preferred_suffixes=uui.GUI_ICON_PREFERRED_SUFFIXES,
            )

            self.assertEqual(resolved, png_icon)

    def test_icon_search_roots_include_xdg_flatpak_and_snap_locations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "XDG_DATA_HOME": str(root / "xdg-home"),
                "XDG_DATA_DIRS": f"{root / 'xdg-one'}:{root / 'xdg-two'}",
            }

            with mock.patch.dict(os.environ, env, clear=False):
                roots = uui.icon_search_roots((root / "extra-icons",))

            self.assertIn(root / "extra-icons", roots)
            self.assertIn(root / "xdg-home" / "icons", roots)
            self.assertIn(root / "xdg-home" / "flatpak" / "exports" / "share" / "icons", roots)
            self.assertIn(root / "xdg-one" / "icons", roots)
            self.assertIn(root / "xdg-one" / "pixmaps", roots)
            self.assertIn(Path("/var/lib/snapd/desktop/icons"), roots)

    def test_app_scan_cache_round_trips_managed_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            app = uui.ManagedApp(
                app_id="apt:sample",
                name="Sample",
                kind="apt",
                source="APT",
                removable=True,
                remove_target="sample",
                desktop_path=Path("/usr/share/applications/sample.desktop"),
                protected=True,
                protected_reason="Dependency installed for another app; App Manager will autoremove it when unused.",
                icon="sample",
                related_names=("Sample Helper",),
                related_desktop_paths=(Path("/usr/share/applications/sample-helper.desktop"),),
            )

            installer.write_app_scan_cache([app])
            cached = installer.read_app_scan_cache()

            self.assertEqual(len(cached), 1)
            self.assertEqual(cached[0].app_id, app.app_id)
            self.assertEqual(cached[0].desktop_path, app.desktop_path)
            self.assertEqual(cached[0].related_names, app.related_names)
            self.assertEqual(cached[0].related_desktop_paths, app.related_desktop_paths)
            self.assertEqual(cached[0].protected_reason, app.protected_reason)
            self.assertFalse(cached[0].update_available)

    def test_scan_installed_apps_tolerates_bad_receipt_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = self.make_installer(root)
            receipt = root / "managed" / ".app-manager" / "receipts" / "bad.json"
            receipt.parent.mkdir(parents=True)
            receipt.write_text(
                '{"kind": "app", "metadata": "bad", "message": "Fallback App"}\n',
                encoding="utf-8",
            )

            with (
                mock.patch.object(installer, "manual_apt_packages", return_value=set()),
                mock.patch.object(installer, "desktop_snapshot", return_value=[]),
                mock.patch.object(installer, "add_apt_list_apps", return_value=None),
                mock.patch.object(installer, "add_flatpak_list_apps", return_value=None),
                mock.patch.object(installer, "add_snap_list_apps", return_value=None),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual([app.name for app in apps], ["Fallback App"])

    def test_archive_extracts_and_creates_launcher_for_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "SampleApp.tar.gz"
            app_dir = root / "sample"
            app_dir.mkdir()
            executable = app_dir / "sampleapp"
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(app_dir, arcname="SampleApp")

            result = self.make_installer(root).install(str(archive))

            self.assertEqual(result.kind, "archive")
            self.assertTrue(result.managed_path)
            self.assertTrue((result.managed_path / "SampleApp" / "sampleapp").exists())
            self.assertEqual(len(result.launchers), 1)

    def test_find_best_executable_prunes_deep_archive_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deep_dir = root / "one" / "two" / "three" / "four" / "five" / "six"
            deep_dir.mkdir(parents=True)
            executable = deep_dir / "deepapp"
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
            installer = self.make_installer(root)

            self.assertIsNone(installer.find_best_executable(root, "deepapp"))
            self.assertEqual(installer.find_best_executable(root, "deepapp", max_depth=None), executable)

    def test_archive_path_traversal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "bad.tar"
            payload = root / "payload"
            payload.write_text("bad", encoding="utf-8")
            with tarfile.open(archive, "w") as tar:
                tar.add(payload, arcname="../escape")

            with self.assertRaises(uui.InstallerError):
                self.make_installer(root).install(str(archive))

    def test_archive_absolute_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "bad-link.tar"
            info = tarfile.TarInfo("bad-link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            with tarfile.open(archive, "w") as tar:
                tar.addfile(info)

            with self.assertRaises(uui.InstallerError):
                self.make_installer(root).install(str(archive))

    def test_dry_run_does_not_write_managed_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "Dry.AppImage"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(source.stat().st_mode | stat.S_IXUSR)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, dry_run=True)

            result = installer.install(str(source))

            self.assertEqual(result.kind, "portable")
            self.assertFalse(paths.root.exists())

    def test_trusted_installer_dry_run_does_not_chmod_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "vendor.sh"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(stat.S_IRUSR | stat.S_IWUSR)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, dry_run=True, trust_installers=True)

            result = installer.install(str(source))

            self.assertEqual(result.kind, "trusted-installer")
            self.assertFalse(os.access(source, os.X_OK))

    def test_trusted_installer_requires_cli_confirmation_without_tty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "vendor.sh"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(stat.S_IRUSR | stat.S_IWUSR)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, trust_installers=True)

            with (
                mock.patch("universal_ubuntu_installer.sys.stdin.isatty", return_value=False),
                mock.patch.object(installer.runner, "run") as run_command,
            ):
                with self.assertRaisesRegex(uui.InstallerError, "need confirmation"):
                    installer.install(str(source))

            run_command.assert_not_called()
            self.assertFalse(os.access(source, os.X_OK))

    def test_trusted_installer_cli_confirmation_runs_only_after_run_word(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "vendor.sh"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(stat.S_IRUSR | stat.S_IWUSR)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, trust_installers=True)
            completed = subprocess.CompletedProcess([str(source)], 0, stdout="", stderr="")

            with (
                mock.patch("universal_ubuntu_installer.sys.stdin.isatty", return_value=True),
                mock.patch("builtins.input", return_value="RUN"),
                mock.patch.object(installer.runner, "run", return_value=completed) as run_command,
            ):
                result = installer.install(str(source))

            self.assertEqual(result.kind, "trusted-installer")
            run_command.assert_called_once()
            self.assertTrue(os.access(source, os.X_OK))

    def test_trusted_installer_yes_flag_skips_cli_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "vendor.sh"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(stat.S_IRUSR | stat.S_IWUSR)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, trust_installers=True, trusted_installers_confirmed=True)
            completed = subprocess.CompletedProcess([str(source)], 0, stdout="", stderr="")

            with (
                mock.patch("builtins.input", side_effect=AssertionError("prompt should be skipped")),
                mock.patch.object(installer.runner, "run", return_value=completed) as run_command,
            ):
                result = installer.install(str(source))

            self.assertEqual(result.kind, "trusted-installer")
            run_command.assert_called_once()

    def test_trusted_installer_writes_private_audit_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "vendor.sh"
            source.write_text("#!/bin/sh\n", encoding="utf-8")
            source.chmod(stat.S_IRUSR | stat.S_IWUSR)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, trust_installers=True, trusted_installers_confirmed=True)
            completed = subprocess.CompletedProcess([str(source)], 0, stdout="", stderr="")

            with (
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state"), "USER": "tester"}),
                mock.patch.object(installer.runner, "run", return_value=completed),
            ):
                result = installer.install(str(source))

            self.assertEqual(result.kind, "trusted-installer")
            log_path = root / "state" / "app-manager" / "trusted-installers.log"
            records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([record["status"] for record in records], ["started", "completed"])
            self.assertEqual(records[0]["user"], "tester")
            self.assertEqual(records[0]["path"], str(source.resolve()))
            self.assertEqual(len(records[0]["sha256"]), 64)
            self.assertNotIn("environment", records[0])
            self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)

    def test_private_jsonl_rotation_keeps_bounded_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "state" / "app-manager" / "trusted-installers.log"
            log_path.parent.mkdir(parents=True)
            log_path.write_text("old current\n", encoding="utf-8")
            log_path.with_name("trusted-installers.log.1").write_text("old one\n", encoding="utf-8")
            log_path.with_name("trusted-installers.log.2").write_text("old two\n", encoding="utf-8")

            uui.rotate_private_log(log_path, incoming_size=20, max_bytes=8, backups=2)

            self.assertFalse(log_path.exists())
            self.assertEqual(log_path.with_name("trusted-installers.log.1").read_text(encoding="utf-8"), "old current\n")
            self.assertEqual(log_path.with_name("trusted-installers.log.2").read_text(encoding="utf-8"), "old one\n")

            uui.append_private_jsonl(log_path, {"status": "new"})
            self.assertTrue(log_path.exists())
            self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)

    def test_gui_auth_uses_pkexec_for_admin_commands(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            if command == "apt":
                return "/usr/bin/apt"
            return None

        with mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which):
            runner = uui.CommandRunner(dry_run=True, gui_auth=True)
            runner.run(["apt", "install", "-y", "vlc"], sudo=True)

        self.assertEqual(runner.commands[0][0], "pkexec")
        self.assertEqual(runner.commands[0][1], "/usr/bin/apt")

    def test_command_runner_only_prints_real_commands_when_verbose(self) -> None:
        with mock.patch("builtins.print") as mocked_print:
            quiet_runner = uui.CommandRunner()
            quiet_runner.run(["true"])

        mocked_print.assert_not_called()

        with mock.patch("builtins.print") as mocked_print:
            verbose_runner = uui.CommandRunner(verbose=True)
            verbose_runner.run(["true"])

        mocked_print.assert_called_once()

    def test_command_failure_reports_stdout_and_stderr(self) -> None:
        completed = subprocess.CompletedProcess(["tool"], 9, stdout="out detail\n", stderr="err detail\n")

        detail = uui.CommandRunner.failure_detail(completed)

        self.assertIn("stderr: err detail", detail)
        self.assertIn("stdout: out detail", detail)

    def test_generated_desktop_launcher_values_are_single_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = self.make_installer(root)

            launcher = installer.write_launcher(
                name="Odd App\nX-BadName=true",
                exec_line="/bin/true\nX-BadExec=true",
                launcher_id="odd-app",
                comment="Normal comment\nX-BadComment=true",
            )

            text = launcher.read_text(encoding="utf-8")
            self.assertIn("Name=Odd App X-BadName=true", text)
            self.assertIn("Exec=/bin/true X-BadExec=true", text)
            self.assertIn("Comment=Normal comment X-BadComment=true", text)
            self.assertNotIn("\nX-BadName=", text)
            self.assertNotIn("\nX-BadExec=", text)
            self.assertNotIn("\nX-BadComment=", text)
            self.assertTrue(os.access(launcher, os.X_OK))

    def test_file_manager_uri_is_normalized(self) -> None:
        self.assertEqual(
            uui.normalize_target("file:///home/bixby/Downloads/My%20App.AppImage"),
            "/home/bixby/Downloads/My App.AppImage",
        )

    def test_store_search_parsers_build_install_targets(self) -> None:
        apt_results = uui.UniversalInstaller.parse_apt_store_search("vlc - multimedia player\nlibvlc - VLC library\n", limit=1)
        snap_results = uui.UniversalInstaller.parse_snap_store_search(
            "Name    Version  Publisher  Notes  Summary\nspotify 1.2      spotify**  -      Music player\n",
            limit=5,
        )
        flatpak_results = uui.UniversalInstaller.parse_flatpak_store_search(
            "org.videolan.VLC\tVLC\tMultimedia player\n",
            limit=5,
        )

        self.assertEqual(apt_results[0].target, "apt:vlc")
        self.assertEqual(snap_results[0].target, "snap:spotify")
        self.assertEqual(flatpak_results[0].target, "flatpak:org.videolan.VLC")
        self.assertEqual(flatpak_results[0].name, "VLC")

    def test_popular_store_apps_have_supported_install_targets(self) -> None:
        self.assertGreaterEqual(len(uui.POPULAR_STORE_APPS), 10)
        self.assertEqual(len({app.target for app in uui.POPULAR_STORE_APPS}), len(uui.POPULAR_STORE_APPS))
        for app in uui.POPULAR_STORE_APPS:
            self.assertIn(app.source, {"APT", "Snap", "Flatpak"})
            self.assertIn(app.kind, {"apt", "snap", "flatpak"})
            self.assertTrue(app.target.startswith(f"{app.kind}:"))

    def test_store_search_combines_sources_and_prefers_apps(self) -> None:
        uui.UniversalInstaller._store_search_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch.object(installer, "search_apt_store", return_value=[uui.StoreApp("vlc", "APT result", "APT", "apt:vlc", "apt")]),
                mock.patch.object(installer, "search_snap_store", return_value=[uui.StoreApp("vlc", "Snap result", "Snap", "snap:vlc", "snap")]),
                mock.patch.object(
                    installer,
                    "search_flatpak_store",
                    return_value=[
                        uui.StoreApp("VLC plugin", "Plugin result", "Flatpak", "flatpak:org.videolan.VLC.Plugin.bdj", "flatpak"),
                        uui.StoreApp("VLC", "Flatpak result", "Flatpak", "flatpak:org.videolan.VLC", "flatpak"),
                    ],
                ),
            ):
                results = installer.search_store("vlc")

        self.assertEqual(
            [result.target for result in results[:3]],
            ["apt:vlc", "flatpak:org.videolan.VLC", "snap:vlc"],
        )
        self.assertIn("apt:vlc", [result.target for result in results])
        self.assertNotIn("flatpak:org.videolan.VLC.Plugin.bdj", [result.target for result in results])

    def test_store_search_filters_dependency_parts(self) -> None:
        uui.UniversalInstaller._store_search_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch.object(
                    installer,
                    "search_apt_store",
                    return_value=[
                        uui.StoreApp("vlc", "Multimedia player", "APT", "apt:vlc", "apt"),
                        uui.StoreApp("libvlc", "VLC library", "APT", "apt:libvlc", "apt"),
                        uui.StoreApp("python3-vlc", "Python bindings for VLC", "APT", "apt:python3-vlc", "apt"),
                        uui.StoreApp("vlc-plugin-extra", "Plugin for VLC", "APT", "apt:vlc-plugin-extra", "apt"),
                    ],
                ),
                mock.patch.object(installer, "search_snap_store", return_value=[]),
                mock.patch.object(installer, "search_flatpak_store", return_value=[]),
            ):
                results = installer.search_store("vlc")

        self.assertEqual([result.target for result in results], ["apt:vlc"])

    def test_store_search_can_show_package_parts_when_filter_is_off(self) -> None:
        uui.UniversalInstaller._store_search_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch.object(
                    installer,
                    "search_apt_store",
                    return_value=[
                        uui.StoreApp("vlc", "Multimedia player", "APT", "apt:vlc", "apt"),
                        uui.StoreApp("libvlc", "VLC library", "APT", "apt:libvlc", "apt"),
                    ],
                ),
                mock.patch.object(installer, "search_snap_store", return_value=[]),
                mock.patch.object(installer, "search_flatpak_store", return_value=[]),
            ):
                results = installer.search_store("vlc", apps_only=False)

        self.assertEqual([result.target for result in results], ["apt:vlc", "apt:libvlc"])

    def test_store_filter_keeps_libre_apps_but_hides_libraries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))

            self.assertTrue(
                installer.store_result_looks_installable(
                    uui.StoreApp("libreoffice", "Office suite", "APT", "apt:libreoffice", "apt"),
                    "libreoffice",
                )
            )
            self.assertFalse(
                installer.store_result_looks_installable(
                    uui.StoreApp("libvlc", "VLC library", "APT", "apt:libvlc", "apt"),
                    "vlc",
                )
            )

    def test_store_installed_keys_match_managed_apps(self) -> None:
        cases = [
            (
                uui.StoreApp("VLC", "APT result", "APT", "apt:vlc", "apt"),
                uui.ManagedApp("deb:vlc", "VLC", "deb", "APT", True, "vlc:amd64"),
            ),
            (
                uui.StoreApp("Spotify", "Snap result", "Snap", "snap:spotify", "snap"),
                uui.ManagedApp("snap:spotify", "Spotify", "snap", "Snap", True, "spotify"),
            ),
            (
                uui.StoreApp("VLC", "Flatpak result", "Flatpak", "flatpak:org.videolan.VLC", "flatpak"),
                uui.ManagedApp("flatpak:org.videolan.VLC", "VLC", "flatpak", "Flatpak", True, "org.videolan.VLC", scope="user"),
            ),
        ]

        for store_app, managed_app in cases:
            self.assertEqual(uui.store_app_key(store_app), uui.managed_app_store_key(managed_app))

    def test_store_installed_detection_matches_same_app_across_sources(self) -> None:
        installed_apps = [
            uui.ManagedApp("snap:firefox", "Firefox", "snap", "Snap", True, "firefox"),
            uui.ManagedApp("deb:steam", "Steam", "deb", "APT", True, "steam"),
            uui.ManagedApp("flatpak:com.spotify.Client", "Spotify", "flatpak", "Flatpak", True, "com.spotify.Client"),
        ]
        installed_keys = {uui.managed_app_store_key(app) for app in installed_apps}
        installed_tokens: set[str] = set()
        for app in installed_apps:
            installed_tokens.update(uui.managed_app_identity_tokens(app))

        self.assertTrue(
            uui.store_app_matches_installed(
                uui.StoreApp("Firefox", "Browser", "APT", "apt:firefox", "apt"),
                installed_keys,
                installed_tokens,
            )
        )
        self.assertTrue(
            uui.store_app_matches_installed(
                uui.StoreApp("Steam", "Games", "Flatpak", "flatpak:com.valvesoftware.Steam", "flatpak"),
                installed_keys,
                installed_tokens,
            )
        )
        self.assertTrue(
            uui.store_app_matches_installed(
                uui.StoreApp("Spotify", "Music", "Snap", "snap:spotify", "snap"),
                installed_keys,
                installed_tokens,
            )
        )
        self.assertFalse(
            uui.store_app_matches_installed(
                uui.StoreApp("Krita", "Paint", "APT", "apt:krita", "apt"),
                installed_keys,
                installed_tokens,
            )
        )

    def test_store_icon_candidates_include_common_theme_names(self) -> None:
        steam_candidates = uui.store_icon_theme_candidates(
            uui.StoreApp("Steam", "Games", "Flatpak", "flatpak:com.valvesoftware.Steam", "flatpak")
        )
        spotify_candidates = uui.store_icon_theme_candidates(
            uui.StoreApp("Spotify", "Music", "Snap", "snap:spotify", "snap")
        )

        self.assertIn("steam", steam_candidates)
        self.assertIn("com.valvesoftware.Steam", steam_candidates)
        self.assertIn("spotify", spotify_candidates)
        self.assertIn("com.spotify.Client", spotify_candidates)

    def test_store_search_uses_recent_cache(self) -> None:
        uui.UniversalInstaller._store_search_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            apt_result = [uui.StoreApp("vlc", "APT result", "APT", "apt:vlc", "apt")]
            with (
                mock.patch.object(installer, "search_apt_store", return_value=apt_result) as apt_search,
                mock.patch.object(installer, "search_snap_store", return_value=[]),
                mock.patch.object(installer, "search_flatpak_store", return_value=[]),
            ):
                first = installer.search_store("vlc")
                second = installer.search_store("vlc")

        self.assertEqual(first, second)
        self.assertEqual(apt_search.call_count, 1)

    def test_gui_parser_accepts_file_manager_targets(self) -> None:
        args = uui.build_parser().parse_args(["gui", "file:///tmp/app.deb", "/tmp/tool.AppImage"])

        self.assertEqual(args.command, "gui")
        self.assertEqual(args.targets, ["file:///tmp/app.deb", "/tmp/tool.AppImage"])

    def test_detects_flatpak_desktop_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "org.example.App.desktop"
            desktop.write_text(
                "[Desktop Entry]\nName=Example App\nExec=flatpak run org.example.App\n",
                encoding="utf-8",
            )
            app = self.make_installer(root).app_from_desktop(desktop)

            self.assertIsNotNone(app)
            assert app is not None
            self.assertEqual(app.kind, "flatpak")
            self.assertEqual(app.remove_target, "org.example.App")

    def test_detects_flatpak_desktop_launcher_with_env_path_and_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "org.example.App.desktop"
            desktop.write_text(
                "[Desktop Entry]\n"
                "Name=Example App\n"
                "Exec=env FOO=1 /usr/bin/flatpak run --branch stable --arch x86_64 --command example org.example.App %U\n",
                encoding="utf-8",
            )
            app = self.make_installer(root).app_from_desktop(desktop)

            self.assertIsNotNone(app)
            assert app is not None
            self.assertEqual(app.kind, "flatpak")
            self.assertEqual(app.remove_target, "org.example.App")

    def test_detects_user_flatpak_launcher_from_exports_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop_dir = root / ".local" / "share" / "flatpak" / "exports" / "share" / "applications"
            desktop_dir.mkdir(parents=True)
            desktop = desktop_dir / "org.example.App.desktop"
            desktop.write_text("[Desktop Entry]\nName=Example App\n", encoding="utf-8")
            app = self.make_installer(root).app_from_desktop(desktop)

            self.assertIsNotNone(app)
            assert app is not None
            self.assertEqual(app.kind, "flatpak")
            self.assertEqual(app.remove_target, "org.example.App")
            self.assertEqual(app.scope, "user")

    def test_flatpak_list_parser_accepts_common_output_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            rows = installer.parse_flatpak_list_output(
                "org.example.User\tUser Flatpak\tuser\n"
                "System Flatpak    org.example.System    1.0    stable    flathub    system\n",
                fallback_scope="system",
            )

            self.assertEqual(
                rows,
                [
                    ("org.example.User", "User Flatpak", "user"),
                    ("org.example.System", "System Flatpak", "system"),
                ],
            )

    def test_flatpak_filesystem_scan_reads_user_and_system_installations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_root = root / "user" / "flatpak"
            system_root = root / "system" / "flatpak"
            user_desktop_dir = user_root / "exports" / "share" / "applications"
            system_desktop_dir = system_root / "app" / "org.example.System" / "x86_64" / "stable" / "active" / "export" / "share" / "applications"
            user_desktop_dir.mkdir(parents=True)
            system_desktop_dir.mkdir(parents=True)
            (user_desktop_dir / "org.example.User.desktop").write_text(
                "[Desktop Entry]\nName=User Flatpak\nExec=flatpak run org.example.User\n",
                encoding="utf-8",
            )
            (system_desktop_dir / "org.example.System.desktop").write_text(
                "[Desktop Entry]\nName=System Flatpak\n",
                encoding="utf-8",
            )
            (system_root / "app" / "org.example.NoDesktop").mkdir(parents=True)
            installer = self.make_installer(root)
            installations = [
                uui.FlatpakInstallation("user", user_root, "Flatpak (user)", ("--user",)),
                uui.FlatpakInstallation("system", system_root, "Flatpak (system)", ("--system",)),
            ]
            apps: list[uui.ManagedApp] = []

            with mock.patch.object(installer, "flatpak_installations", return_value=installations):
                installer.add_flatpak_filesystem_apps(apps.append, set())

            found = {(app.remove_target, app.scope): app for app in apps}
            self.assertEqual(found[("org.example.User", "user")].name, "User Flatpak")
            self.assertEqual(found[("org.example.System", "system")].name, "System Flatpak")
            self.assertIn(("org.example.NoDesktop", "system"), found)

    def test_scan_syncs_existing_apt_launcher_to_all_apps_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "sample.desktop"
            desktop.write_text("[Desktop Entry]\nName=Sample\nExec=sample\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="sample"),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps(sync_launchers=True)

            self.assertEqual(len(apps), 1)
            self.assertEqual(apps[0].kind, "apt")
            launchers = sorted(installer.paths.launchers_dir.glob("*.desktop"))
            self.assertEqual(len(launchers), 1)
            launcher_text = launchers[0].read_text(encoding="utf-8")
            self.assertIn("Icon=app-manager", launcher_text)
            self.assertIn("X-AppManager=true", launcher_text)
            self.assertEqual(list(installer.paths.menu_dir.glob("app-manager-existing-*.desktop")), [])

    def test_common_desktop_apps_move_to_necessary_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "org.kde.dolphin.desktop"
            desktop.write_text("[Desktop Entry]\nName=Dolphin\nExec=dolphin\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="dolphin"),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertTrue(apps[0].protected)
            self.assertEqual(apps[0].protected_reason, "Desktop or system support app most users should not remove.")

    def test_ubuntu_error_tracker_moves_to_should_keep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "apport-kde.desktop"
            desktop.write_text("[Desktop Entry]\nName=Ubuntu Error Tracker Submission\nExec=apport-kde\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="apport-kde"),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertTrue(apps[0].protected)
            self.assertEqual(apps[0].protected_reason, "Ubuntu crash and error reporting tool.")

    def test_error_tracker_name_without_package_moves_to_should_keep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            app = uui.ManagedApp(
                "apt:vendor-error",
                "Ubuntu Error Tracker Submission",
                "apt",
                "APT",
                True,
                "vendor-error",
            )

            self.assertEqual(installer.app_keep_reason(app), "Desktop or system support app most users should not remove.")

    def test_desktop_support_packages_move_to_should_keep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            plasma = uui.ManagedApp("apt:plasma-runners-addons", "Additional runners for Plasma 6", "apt", "APT", True, "plasma-runners-addons")
            snap_base = uui.ManagedApp("snap:core24", "core24", "snap", "Snap", True, "core24")

            self.assertEqual(installer.app_keep_reason(plasma), "Desktop or system support app most users should not remove.")
            self.assertEqual(installer.app_keep_reason(snap_base), "Desktop or system support app most users should not remove.")

    def test_regular_desktop_apps_stay_removable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "game.desktop"
            desktop.write_text("[Desktop Entry]\nName=Game\nExec=game\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="game"),
                mock.patch.object(installer, "manual_apt_packages", return_value={"game"}),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertFalse(apps[0].protected)

    def test_auto_installed_apt_desktop_app_moves_to_protected_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "helper.desktop"
            desktop.write_text("[Desktop Entry]\nName=Helper Tool\nExec=helper\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="helper-tool"),
                mock.patch.object(installer, "manual_apt_packages", return_value={"manual-app"}),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertTrue(apps[0].protected)
            self.assertIn("Dependency installed for another app", apps[0].protected_reason)

    def test_auto_installed_apt_package_is_not_sorted_as_removable_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))

            self.assertFalse(
                installer.apt_package_looks_like_user_app(
                    "helper-viewer",
                    "Helper viewer",
                    "utils",
                    "optional",
                    {"manual-app"},
                )
            )
            self.assertTrue(
                installer.apt_package_looks_like_user_app(
                    "helper-viewer",
                    "Helper viewer",
                    "utils",
                    "optional",
                    {"helper-viewer"},
                )
            )

    def test_related_desktop_launchers_are_bundled_under_primary_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            firefox = root / "firefox_firefox.desktop"
            profile = root / "firefox_profilemanager.desktop"
            firefox.write_text("[Desktop Entry]\nName=Firefox\nExec=/snap/bin/firefox %U\n", encoding="utf-8")
            profile.write_text(
                "[Desktop Entry]\nName=Firefox Profile Manager\nNoDisplay=true\nExec=/snap/bin/firefox --ProfileManager\n",
                encoding="utf-8",
            )
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={profile, firefox}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value=None),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertEqual(apps[0].name, "Firefox")
            self.assertEqual(apps[0].remove_target, "firefox")
            self.assertEqual(apps[0].related_names, ("Firefox Profile Manager",))
            self.assertEqual(uui.app_display_name(apps[0]), "Firefox (+1 related item)")

    def test_unknown_launcher_can_be_hidden_from_menu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            system_apps = root / "system-apps"
            system_apps.mkdir()
            desktop = system_apps / "mystery.desktop"
            desktop.write_text("[Desktop Entry]\nName=Mystery\nExec=/opt/mystery/app\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value=None),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertTrue(apps[0].removable)
            self.assertEqual(apps[0].kind, "launcher")
            message = installer.remove_managed_app(apps[0])

            self.assertEqual(message, "Hid launcher for Mystery")
            override = installer.paths.menu_dir / "mystery.desktop"
            self.assertTrue(override.exists())
            self.assertIn("Hidden=true", override.read_text(encoding="utf-8"))
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop, override}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value=None),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                self.assertEqual(installer.scan_installed_apps(), [])

    def test_user_launcher_only_entry_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = self.make_installer(root)
            installer.paths.ensure()
            desktop = installer.paths.menu_dir / "loose.desktop"
            desktop.write_text("[Desktop Entry]\nName=Loose\nExec=loose\n", encoding="utf-8")
            app = uui.ManagedApp(
                app_id="launcher:loose",
                name="Loose",
                kind="launcher",
                source="Launcher",
                removable=True,
                remove_target=str(desktop),
                desktop_path=desktop,
            )

            message = installer.remove_managed_app(app)

            self.assertEqual(message, "Removed launcher for Loose")
            self.assertFalse(desktop.exists())

    def test_package_owner_uses_exec_path_for_nonstandard_desktop_file(self) -> None:
        def fake_which(command: str) -> str | None:
            if command == "dpkg":
                return "/usr/bin/dpkg"
            if command == "coolapp":
                return "/usr/bin/coolapp"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command == ["dpkg", "-S", str(desktop)]:
                return mock.Mock(returncode=1, stdout="", stderr="not found")
            if command == ["dpkg", "-S", "/usr/bin/coolapp"]:
                return mock.Mock(returncode=0, stdout="coolapp: /usr/bin/coolapp\n", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "coolapp.desktop"
            desktop.write_text("[Desktop Entry]\nName=Cool App\nExec=coolapp %U\n", encoding="utf-8")
            installer = self.make_installer(root)

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                owner = installer.package_owner_for_desktop(desktop)

            self.assertEqual(owner, "coolapp")

    def test_scan_batch_owner_lookup_uses_exec_path_for_nonstandard_desktop_file(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"dpkg", "dpkg-query"}:
                return f"/usr/bin/{command}"
            if command == "coolapp":
                return "/usr/bin/coolapp"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command[:2] == ["dpkg", "-S"] and str(desktop) in command:
                return mock.Mock(returncode=1, stdout="", stderr="not found")
            if command[:2] == ["dpkg", "-S"] and "/usr/bin/coolapp" in command:
                return mock.Mock(returncode=0, stdout="coolapp: /usr/bin/coolapp\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}"):
                return mock.Mock(returncode=0, stdout="no\toptional\tutils", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "coolapp.desktop"
            desktop.write_text("[Desktop Entry]\nName=Cool App\nExec=coolapp %U\n", encoding="utf-8")
            installer = self.make_installer(root)

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertEqual(apps[0].kind, "apt")
            self.assertEqual(apps[0].remove_target, "coolapp")

    def test_steam_stays_removable_even_with_overbroad_package_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "steam.desktop"
            desktop.write_text("[Desktop Entry]\nName=Steam\nExec=steam\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="steam-installer"),
                mock.patch.object(installer, "protected_package_reason", return_value="System administration or kernel package."),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertFalse(apps[0].protected)
            self.assertEqual(apps[0].remove_target, "steam-installer")

    def test_virtualization_frontend_stays_removable_even_in_admin_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "virt-manager.desktop"
            desktop.write_text("[Desktop Entry]\nName=Virtual Machine Manager\nExec=virt-manager\n", encoding="utf-8")
            installer = self.make_installer(root)
            with (
                mock.patch.object(installer, "desktop_snapshot", return_value={desktop}),
                mock.patch.object(installer, "package_owner_for_desktop", return_value="virt-manager"),
                mock.patch.object(installer, "protected_package_reason", return_value="System administration or kernel package."),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertFalse(apps[0].protected)
            self.assertEqual(apps[0].remove_target, "virt-manager")

    def test_virtualbox_user_app_override_does_not_include_backend_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))

            self.assertTrue(installer.user_app_override_reason("VirtualBox", "virtualbox-7.1"))
            self.assertFalse(installer.user_app_override_reason("VirtualBox kernel module", "virtualbox-dkms"))
            self.assertFalse(installer.user_app_override_reason("Libvirt daemon", "libvirt-daemon-system"))

    def test_desktop_snapshot_recurses_into_application_subfolders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "kde"
            nested.mkdir()
            desktop = nested / "nested.desktop"
            desktop.write_text("[Desktop Entry]\nName=Nested\nExec=nested\n", encoding="utf-8")
            installer = self.make_installer(root)

            with mock.patch.object(installer, "desktop_roots", return_value=[root]):
                snapshot = installer.desktop_snapshot()

            self.assertIn(desktop, snapshot)

    def test_apt_scan_adds_manual_user_apps_without_desktop_files(self) -> None:
        calls: list[list[str]] = []

        def fake_which(command: str) -> str | None:
            if command in {"apt-mark", "dpkg-query"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            calls.append(command)
            if command == ["apt-mark", "showmanual"]:
                return mock.Mock(returncode=0, stdout="steam\ncoolapp\nlibhidden\nzoom\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${binary:Package}"):
                return mock.Mock(
                    returncode=0,
                    stdout=(
                        "steam\tSteam client\tgames\toptional\n"
                        "coolapp\tCool app launcher\tutils\toptional\n"
                        "libhidden\tHidden library\tlibs\toptional\n"
                        "zoom\tZoom video meetings\tmisc\toptional\n"
                    ),
                    stderr="",
                )
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}"):
                return mock.Mock(returncode=0, stdout="no\toptional\tutils", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual({app.app_id for app in apps}, {"apt:coolapp", "apt:steam", "apt:zoom"})
            steam = next(app for app in apps if app.remove_target == "steam")
            self.assertFalse(steam.protected)
            self.assertFalse(any(command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}") for command in calls))

    def test_apt_scan_keeps_manual_virtualization_app_removable(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt-mark", "dpkg-query"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command == ["apt-mark", "showmanual"]:
                return mock.Mock(returncode=0, stdout="virtualbox-7.1\nvirtualbox-dkms\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${binary:Package}"):
                return mock.Mock(
                    returncode=0,
                    stdout=(
                        "virtualbox-7.1\tOracle VM VirtualBox\tadmin\toptional\tno\n"
                        "virtualbox-dkms\tKernel module source for VirtualBox\tadmin\toptional\tno\n"
                    ),
                    stderr="",
                )
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}"):
                package = command[-1]
                if package == "virtualbox-7.1":
                    return mock.Mock(returncode=0, stdout="no\toptional\tadmin", stderr="")
                if package == "virtualbox-dkms":
                    return mock.Mock(returncode=0, stdout="no\toptional\tadmin", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual({app.remove_target for app in apps}, {"virtualbox-7.1"})
            self.assertFalse(apps[0].protected)

    def test_normal_manual_browser_apps_stay_removable(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt-mark", "dpkg-query"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command == ["apt-mark", "showmanual"]:
                return mock.Mock(returncode=0, stdout="google-chrome-stable\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${binary:Package}"):
                return mock.Mock(returncode=0, stdout="google-chrome-stable\tChrome web browser\tweb\toptional\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}"):
                return mock.Mock(returncode=0, stdout="no\toptional\tweb", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertEqual(apps[0].remove_target, "google-chrome-stable")
            self.assertFalse(apps[0].protected)

    def test_xdg_utils_is_listed_as_protected_support_package(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt-mark", "dpkg-query"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command == ["apt-mark", "showmanual"]:
                return mock.Mock(returncode=0, stdout="xdg-utils\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${binary:Package}"):
                return mock.Mock(returncode=0, stdout="xdg-utils\tDesktop integration utilities\tutils\toptional\tno\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}"):
                return mock.Mock(returncode=0, stdout="no\toptional\tutils", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(len(apps), 1)
            self.assertEqual(apps[0].remove_target, "xdg-utils")
            self.assertTrue(apps[0].protected)
            self.assertEqual(apps[0].protected_reason, "Desktop integration support package.")

    def test_apt_scan_does_not_show_core_packages_as_apps(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt-mark", "dpkg-query"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command == ["apt-mark", "showmanual"]:
                return mock.Mock(returncode=0, stdout="apt\nbash\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${binary:Package}"):
                return mock.Mock(
                    returncode=0,
                    stdout="apt\tcommandline package manager\tadmin\trequired\nbash\tGNU shell\tshells\trequired\n",
                    stderr="",
                )
            if command[:2] == ["dpkg-query", "-W"] and command[2].startswith("-f=${Essential}"):
                package = command[-1]
                if package in {"apt", "bash"}:
                    return mock.Mock(returncode=0, stdout="yes\trequired\tadmin", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "add_flatpak_list_apps"),
                mock.patch.object(installer, "add_snap_list_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual(apps, [])

    def test_sync_removes_old_duplicate_native_menu_mirrors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            installer.paths.ensure()
            duplicate = installer.paths.menu_dir / "app-manager-existing-apt-sample.desktop"
            duplicate.write_text("[Desktop Entry]\nName=Sample\nX-AppManager=true\n", encoding="utf-8")

            removed = installer.cleanup_old_menu_mirrors()

            self.assertEqual(removed, 1)
            self.assertFalse(duplicate.exists())

    def test_sync_keeps_active_app_manager_start_menu_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            installer.paths.ensure()
            active = installer.paths.menu_dir / "app-manager-deb-sample.desktop"
            counterpart = installer.paths.launchers_dir / active.name
            content = "[Desktop Entry]\nName=Sample\nExec=sample\nX-AppManager=true\n"
            active.write_text(content, encoding="utf-8")
            counterpart.write_text(content, encoding="utf-8")

            removed = installer.cleanup_old_menu_mirrors()

            self.assertEqual(removed, 0)
            self.assertTrue(active.exists())

    def test_scan_adds_flatpak_and_snap_apps_without_desktop_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            flatpak_output = mock.Mock(returncode=0, stdout="org.example.App\tExample App\n", stderr="")
            snap_output = mock.Mock(returncode=0, stdout="Name Version Rev Tracking Publisher Notes\ncoolapp 1.0 1 latest/stable vendor -\n", stderr="")

            def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
                if command[:2] == ["flatpak", "list"] and "--user" in command:
                    return flatpak_output
                if command[:2] == ["flatpak", "list"] and "--system" in command:
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if command[:2] == ["flatpak", "list"]:
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if command[:2] == ["snap", "list"]:
                    return snap_output
                raise AssertionError(command)

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", return_value="/usr/bin/tool"),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "manual_apt_packages", return_value=None),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_filesystem_apps"),
            ):
                apps = installer.scan_installed_apps()

            self.assertEqual({app.app_id for app in apps}, {"flatpak:org.example.App", "snap:coolapp"})

    def test_scan_adds_flatpaks_from_unscoped_installation_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))

            def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
                if command[:2] == ["flatpak", "list"] and ("--user" in command or "--system" in command):
                    return mock.Mock(returncode=1, stdout="", stderr="unsupported option")
                if command[:2] == ["flatpak", "list"] and "--columns=application,name,installation" in command:
                    return mock.Mock(
                        returncode=0,
                        stdout="org.example.User\tUser Flatpak\tuser\nSystem Flatpak    org.example.System    stable    flathub    system\n",
                        stderr="",
                    )
                if command[:2] == ["snap", "list"]:
                    return mock.Mock(returncode=0, stdout="Name Version Rev Tracking Publisher Notes\n", stderr="")
                raise AssertionError(command)

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", return_value="/usr/bin/tool"),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "manual_apt_packages", return_value=None),
                mock.patch.object(installer, "add_apt_list_apps"),
                mock.patch.object(installer, "add_flatpak_filesystem_apps"),
            ):
                apps = installer.scan_installed_apps()

            flatpaks = {app.remove_target: app for app in apps if app.kind == "flatpak"}
            self.assertEqual(set(flatpaks), {"org.example.User", "org.example.System"})
            self.assertEqual(flatpaks["org.example.User"].scope, "user")
            self.assertEqual(flatpaks["org.example.System"].scope, "system")

    def test_remove_scanned_apt_app_uses_admin_remove(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "pkexec", "sh", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=root / "managed", menu_dir=root / "menu"),
                dry_run=True,
                gui_auth=True,
            )
            app = uui.ManagedApp(
                app_id="apt:sample",
                name="Sample",
                kind="apt",
                source="APT",
                removable=True,
                remove_target="sample",
            )
            with mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which):
                installer.remove_managed_app(app)

            self.assertEqual(installer.runner.commands[0][:3], ["pkexec", "/usr/bin/sh", "-c"])
            self.assertIn("/usr/bin/apt remove -y sample", installer.runner.commands[0][3])
            self.assertIn("/usr/bin/apt autoremove -y", installer.runner.commands[0][3])

    def test_remove_scanned_apt_app_cleans_frontend_mirrors(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sh", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["pkexec", "/usr/bin/sh", "-c"] and "apt remove -y sample" in command[3]:
                return subprocess.CompletedProcess(command, 0, stdout="Removing sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="no packages found")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu", icon_theme_dir=root / "icons")
            installer = uui.UniversalInstaller(paths, gui_auth=True)
            paths.ensure()
            stale_launchers = [
                paths.launchers_dir / "app-manager-existing-apt-sample.desktop",
                paths.menu_dir / "app-manager-existing-apt-sample.desktop",
                paths.launchers_dir / "app-manager-deb-sample-sample.desktop",
                paths.menu_dir / "app-manager-deb-sample-sample.desktop",
                paths.launchers_dir / "app-manager-package-sample-123.desktop",
                paths.menu_dir / "app-manager-package-sample-123.desktop",
                paths.launchers_dir / "app-manager-mirrored-sample.desktop",
                paths.menu_dir / "app-manager-mirrored-sample.desktop",
            ]
            for launcher in stale_launchers:
                launcher.write_text("[Desktop Entry]\nName=Sample\nExec=sample\nX-AppManager=true\n", encoding="utf-8")
            app = uui.ManagedApp(
                app_id="apt:sample",
                name="Sample",
                kind="apt",
                source="APT",
                removable=True,
                remove_target="sample",
                desktop_path=Path("/usr/share/applications/sample.desktop"),
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                message = installer.remove_managed_app(app)

            self.assertEqual(message, "Removed Sample")
            self.assertFalse(any(launcher.exists() for launcher in stale_launchers))

    def test_remove_native_app_hides_leftover_system_launcher(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sh", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["pkexec", "/usr/bin/sh", "-c"] and "apt remove -y sample" in command[3]:
                return subprocess.CompletedProcess(command, 0, stdout="Removing sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="no packages found")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu", icon_theme_dir=root / "icons")
            installer = uui.UniversalInstaller(paths, gui_auth=True)
            paths.ensure()
            system_desktop = root / "system-applications" / "sample.desktop"
            system_desktop.parent.mkdir()
            system_desktop.write_text("[Desktop Entry]\nName=Sample\nExec=sample\n", encoding="utf-8")
            app = uui.ManagedApp(
                app_id="apt:sample",
                name="Sample",
                kind="apt",
                source="APT",
                removable=True,
                remove_target="sample",
                desktop_path=system_desktop,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                installer.remove_managed_app(app)

            hidden_override = paths.menu_dir / "sample.desktop"
            self.assertTrue(system_desktop.exists())
            self.assertIn("Hidden=true", hidden_override.read_text(encoding="utf-8"))

    def test_remove_native_app_deletes_leftover_user_menu_launcher(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sh", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["pkexec", "/usr/bin/sh", "-c"] and "apt remove -y sample" in command[3]:
                return subprocess.CompletedProcess(command, 0, stdout="Removing sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="no packages found")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu", icon_theme_dir=root / "icons")
            installer = uui.UniversalInstaller(paths, gui_auth=True)
            paths.ensure()
            user_desktop = paths.menu_dir / "sample.desktop"
            user_desktop.write_text("[Desktop Entry]\nName=Sample\nExec=sample\n", encoding="utf-8")
            app = uui.ManagedApp(
                app_id="apt:sample",
                name="Sample",
                kind="apt",
                source="APT",
                removable=True,
                remove_target="sample",
                desktop_path=user_desktop,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                installer.remove_managed_app(app)

            self.assertFalse(user_desktop.exists())

    def test_remove_missing_native_app_cleans_stale_launcher(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sh", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["pkexec", "/usr/bin/sh", "-c"] and "apt remove -y sample" in command[3]:
                return subprocess.CompletedProcess(command, 100, stdout="Package 'sample' is not installed, so not removed.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="no packages found")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, gui_auth=True)
            paths.ensure()
            launcher = paths.launchers_dir / "app-manager-existing-apt-sample.desktop"
            menu_launcher = paths.menu_dir / launcher.name
            launcher.write_text("[Desktop Entry]\nName=Sample\nExec=sample\nX-AppManager=true\n", encoding="utf-8")
            menu_launcher.write_text(launcher.read_text(encoding="utf-8"), encoding="utf-8")
            app = uui.ManagedApp("apt:sample", "Sample", "apt", "APT", True, "sample")

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                installer.remove_managed_app(app)

            self.assertFalse(launcher.exists())
            self.assertFalse(menu_launcher.exists())

    def test_remove_receipt_fails_when_package_is_still_installed(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sh", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["pkexec", "/usr/bin/sh", "-c"] and "apt remove -y sample" in command[3]:
                return subprocess.CompletedProcess(command, 0, stdout="Removing sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                return subprocess.CompletedProcess(command, 0, stdout="install ok installed", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths, gui_auth=True)
            paths.ensure()
            receipt = paths.receipts_dir / "sample.json"
            receipt.write_text(
                '{"kind": "apt", "metadata": {"package": "sample"}, "launchers": []}\n',
                encoding="utf-8",
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaisesRegex(uui.InstallerError, "still appears to be installed"):
                    installer.remove_receipt(receipt)

            self.assertTrue(receipt.exists())

    def test_remove_receipt_tolerates_bad_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = uui.InstallPaths(root=root / "managed", menu_dir=root / "menu")
            installer = uui.UniversalInstaller(paths)
            paths.ensure()
            receipt = paths.receipts_dir / "bad.json"
            receipt.write_text(
                '{"kind": "app", "metadata": "bad", "target": "Fallback App", "launchers": []}\n',
                encoding="utf-8",
            )

            message = installer.remove_receipt(receipt)

            self.assertEqual(message, "Removed Fallback App")
            self.assertFalse(receipt.exists())

    def test_apt_install_reports_already_installed(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command[:3] == ["pkexec", "/usr/bin/apt", "install"]:
                return mock.Mock(returncode=0, stdout="sample is already the newest version (1.0).\n", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                gui_auth=True,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaisesRegex(uui.AppAlreadyInstalled, "sample is already installed"):
                    installer.install_apt_package("sample")

    def test_apt_install_precheck_reports_already_installed(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command[:2] == ["dpkg-query", "-W"]:
                return mock.Mock(returncode=0, stdout="install ok installed", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                gui_auth=True,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaisesRegex(uui.AppAlreadyInstalled, "sample is already installed"):
                    installer.install_apt_package("sample")

    def test_apt_install_does_not_false_positive_on_dependency_output(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        dpkg_queries = 0

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            nonlocal dpkg_queries
            if command[:3] == ["pkexec", "/usr/bin/apt", "install"]:
                return mock.Mock(returncode=0, stdout="python3 is already the newest version.\nInstalling sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                dpkg_queries += 1
                if dpkg_queries == 1:
                    return mock.Mock(returncode=1, stdout="", stderr="no packages found")
                return mock.Mock(returncode=0, stdout="install ok installed", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                gui_auth=True,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "mirror_new_or_package_desktops", return_value=[]),
            ):
                result = installer.install_apt_package("sample")

            self.assertEqual(result.kind, "apt")

    def test_apt_install_creates_fallback_launcher_when_no_desktop_found(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            if command == "sample":
                return "/usr/bin/sample"
            return None

        dpkg_queries = 0

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            nonlocal dpkg_queries
            if command[:3] == ["pkexec", "/usr/bin/apt", "install"]:
                return mock.Mock(returncode=0, stdout="Installing sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                dpkg_queries += 1
                if dpkg_queries == 1:
                    return mock.Mock(returncode=1, stdout="", stderr="no packages found")
                return mock.Mock(returncode=0, stdout="install ok installed", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu", icon_theme_dir=Path(tmp) / "icons"),
                gui_auth=True,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "mirror_new_or_package_desktops", return_value=[]),
            ):
                result = installer.install_apt_package("sample")

            self.assertEqual(len(result.launchers), 1)
            launcher_text = result.launchers[0].read_text(encoding="utf-8")
            self.assertIn("Exec=/usr/bin/sample", launcher_text)
            self.assertIn("Icon=app-manager-package-sample-", launcher_text)

    def test_apt_install_verifies_package_was_installed(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "dpkg-query", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command[:3] == ["pkexec", "/usr/bin/apt", "install"]:
                return mock.Mock(returncode=0, stdout="Installing sample.\n", stderr="")
            if command[:2] == ["dpkg-query", "-W"]:
                return mock.Mock(returncode=1, stdout="", stderr="no packages found")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                gui_auth=True,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "mirror_new_or_package_desktops", return_value=[]),
            ):
                with self.assertRaisesRegex(uui.InstallerError, "package sample is not installed"):
                    installer.install_apt_package("sample")

    def test_update_scanned_apps_uses_native_managers(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "snap", "flatpak", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                dry_run=True,
                gui_auth=True,
            )
            apps = [
                uui.ManagedApp("apt:sample", "Sample", "apt", "APT", True, "sample"),
                uui.ManagedApp("snap:coolapp", "Cool App", "snap", "Snap", True, "coolapp"),
                uui.ManagedApp("flatpak:org.example.App", "Example", "flatpak", "Flatpak", True, "org.example.App", scope="user"),
            ]
            with mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which):
                for app in apps:
                    installer.update_managed_app(app)

            self.assertEqual(installer.runner.commands[0], ["pkexec", "/usr/bin/apt", "update"])
            self.assertEqual(installer.runner.commands[1], ["pkexec", "/usr/bin/apt", "install", "--only-upgrade", "-y", "sample"])
            self.assertEqual(installer.runner.commands[2], ["pkexec", "/usr/bin/snap", "refresh", "coolapp"])
            self.assertEqual(installer.runner.commands[3], ["flatpak", "update", "-y", "--user", "org.example.App"])

    def test_batch_update_groups_admin_commands(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"apt", "snap", "flatpak", "pkexec", "sudo", "sh"}:
                return f"/usr/bin/{command}"
            return None

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                dry_run=True,
                gui_auth=True,
            )
            apps = [
                uui.ManagedApp("apt:sample", "Sample", "apt", "APT", True, "sample"),
                uui.ManagedApp("snap:coolapp", "Cool App", "snap", "Snap", True, "coolapp"),
                uui.ManagedApp("flatpak:org.example.App", "Example", "flatpak", "Flatpak", True, "org.example.App", scope="user"),
            ]

            with mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which):
                updated, failures = installer.update_apps_batch(apps)

            self.assertEqual(updated, 3)
            self.assertEqual(failures, 0)
            self.assertEqual(installer.runner.commands[0][:3], ["pkexec", "/usr/bin/sh", "-c"])
            self.assertIn("apt update", installer.runner.commands[0][3])
            self.assertIn("apt install --only-upgrade -y sample", installer.runner.commands[0][3])
            self.assertIn("snap refresh coolapp", installer.runner.commands[0][3])
            self.assertEqual(installer.runner.commands[1], ["flatpak", "update", "-y", "--user", "org.example.App"])

    def test_batch_update_groups_system_flatpaks_with_system_scope(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"flatpak", "pkexec", "sudo", "sh"}:
                return f"/usr/bin/{command}"
            return None

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                dry_run=True,
                gui_auth=True,
            )
            apps = [
                uui.ManagedApp("flatpak:org.example.System", "System Flatpak", "flatpak", "Flatpak", True, "org.example.System", scope="system"),
            ]

            with mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which):
                updated, failures = installer.update_apps_batch(apps)

            self.assertEqual(updated, 1)
            self.assertEqual(failures, 0)
            self.assertIn("flatpak update -y --system org.example.System", installer.runner.commands[0][3])

    def test_snap_update_no_updates_is_not_a_failure(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"snap", "pkexec", "sudo", "sh"}:
                return f"/usr/bin/{command}"
            return None

        class NoUpdateRunner(uui.CommandRunner):
            def run_admin_shell(self, script: str, *, capture: bool = False, check: bool = True) -> object:
                self.commands.append(["pkexec", "/usr/bin/sh", "-c", script])
                return subprocess.CompletedProcess(self.commands[-1], 1, stdout="", stderr='snap "coolapp" has no updates available')

        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                gui_auth=True,
            )
            installer.runner = NoUpdateRunner(gui_auth=True)
            apps = [uui.ManagedApp("snap:coolapp", "Cool App", "snap", "Snap", True, "coolapp")]

            with mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which):
                updated, failures = installer.update_apps_batch(apps)

            self.assertEqual(updated, 1)
            self.assertEqual(failures, 0)

    def test_update_check_marks_available_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            apps = [
                uui.ManagedApp("apt:sample", "Sample", "apt", "APT", True, "sample"),
                uui.ManagedApp("snap:coolapp", "Cool App", "snap", "Snap", True, "coolapp"),
                uui.ManagedApp("flatpak:org.example.App", "Example", "flatpak", "Flatpak", True, "org.example.App", scope="user"),
                uui.ManagedApp("apt:quiet", "Quiet", "apt", "APT", True, "quiet"),
            ]

            with (
                mock.patch.object(installer, "apt_upgradable_packages", return_value={"sample"}),
                mock.patch.object(installer, "snap_refreshable_apps", return_value={"coolapp"}),
                mock.patch.object(installer, "flatpak_updateable_apps", return_value={"org.example.App"}),
            ):
                checked = installer.mark_apps_with_updates(apps)

            update_map = {app.remove_target: app.update_available for app in checked}
            self.assertTrue(update_map["sample"])
            self.assertTrue(update_map["coolapp"])
            self.assertTrue(update_map["org.example.App"])
            self.assertFalse(update_map["quiet"])

    def test_update_parsers_detect_upgradable_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            apt_output = "Listing... Done\nsample/noble 2.0 amd64 [upgradable from: 1.0]\n"
            snap_output = "Name     Version  Rev  Size  Publisher  Notes\ncoolapp  2.0      2    10M   vendor     -\n"
            flatpak_output = "org.example.App\tExample App\tstable\n"

            def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
                if command[:3] == ["apt", "list", "--upgradable"]:
                    return mock.Mock(returncode=0, stdout=apt_output, stderr="")
                if command[:3] == ["snap", "refresh", "--list"]:
                    return mock.Mock(returncode=0, stdout=snap_output, stderr="")
                if command[:3] == ["flatpak", "remote-ls", "--updates"]:
                    return mock.Mock(returncode=0, stdout=flatpak_output, stderr="")
                raise AssertionError(command)

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", return_value="/usr/bin/tool"),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
            ):
                self.assertEqual(installer.apt_upgradable_packages(), {"sample"})
                self.assertEqual(installer.snap_refreshable_apps(), {"coolapp"})
                self.assertEqual(installer.flatpak_updateable_apps("user"), {"org.example.App"})

    def test_update_all_only_updates_marked_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            quiet = uui.ManagedApp("apt:quiet", "Quiet", "apt", "APT", True, "quiet")
            needed = uui.ManagedApp("apt:sample", "Sample", "apt", "APT", True, "sample", update_available=True)

            with mock.patch.object(installer, "update_apps_batch", return_value=(1, 0)) as update_batch:
                updated, failures = installer.update_all_supported_apps([quiet, needed])

            self.assertEqual((updated, failures), (1, 0))
            self.assertEqual(update_batch.call_args.args[0], [needed])

    def test_update_all_checks_for_updates_when_rows_are_unmarked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            quiet = uui.ManagedApp("apt:quiet", "Quiet", "apt", "APT", True, "quiet")
            needed = uui.ManagedApp("apt:sample", "Sample", "apt", "APT", True, "sample")
            marked = [quiet, dataclasses.replace(needed, update_available=True)]

            with (
                mock.patch.object(installer, "mark_apps_with_updates", return_value=marked) as mark_updates,
                mock.patch.object(installer, "update_apps_batch", return_value=(1, 0)) as update_batch,
            ):
                updated, failures = installer.update_all_supported_apps([quiet, needed])

            self.assertEqual((updated, failures), (1, 0))
            mark_updates.assert_called_once()
            self.assertEqual(update_batch.call_args.args[0], [marked[1]])

    def test_driver_update_needed_detects_recommended_driver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = self.make_installer(Path(tmp))
            output = "driver   : nvidia-driver-535 - distro non-free recommended\n"

            self.assertTrue(installer.driver_update_needed(output))
            self.assertFalse(installer.driver_update_needed("No proprietary or optional drivers were reported."))

    def test_snap_file_creates_fallback_launcher_when_no_desktop_found(self) -> None:
        def fake_which(command: str) -> str | None:
            if command in {"snap", "pkexec", "sudo"}:
                return f"/usr/bin/{command}"
            return None

        def fake_run(command: list[str], **_kwargs: object) -> mock.Mock:
            if command[:4] == ["pkexec", "/usr/bin/snap", "install", "--dangerous"]:
                return mock.Mock(returncode=0, stdout="Installing sample.\n", stderr="")
            if command[:2] == ["snap", "list"]:
                return mock.Mock(returncode=0, stdout="sample 1.0 1 latest/stable vendor -\n", stderr="")
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_file = root / "sample.snap"
            snap_file.write_bytes(b"fake snap payload")
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=root / "managed", menu_dir=root / "menu", icon_theme_dir=root / "icons"),
                gui_auth=True,
            )

            with (
                mock.patch("universal_ubuntu_installer.shutil.which", side_effect=fake_which),
                mock.patch("universal_ubuntu_installer.subprocess.run", side_effect=fake_run),
                mock.patch.object(installer, "desktop_snapshot", return_value=set()),
                mock.patch.object(installer, "mirror_new_or_snap_desktops", return_value=[]),
            ):
                result = installer.install_snap_file(snap_file)

            self.assertEqual(len(result.launchers), 1)
            launcher_text = result.launchers[0].read_text(encoding="utf-8")
            self.assertIn("Exec=snap run sample", launcher_text)
            self.assertIn("Icon=app-manager-snap-sample", launcher_text)

    def test_update_parser_accepts_all_and_targets(self) -> None:
        all_args = uui.build_parser().parse_args(["update", "all"])
        target_args = uui.build_parser().parse_args(["update", "apt:vlc", "snap:spotify"])

        self.assertEqual(all_args.command, "update")
        self.assertEqual(all_args.targets, ["all"])
        self.assertEqual(target_args.targets, ["apt:vlc", "snap:spotify"])

    def test_update_command_uses_batch_for_explicit_targets(self) -> None:
        with mock.patch("universal_ubuntu_installer.UniversalInstaller.update_apps_batch", return_value=(2, 0)) as update_batch:
            result = uui.main(["--dry-run", "update", "apt:vlc", "snap:spotify"])

        self.assertEqual(result, 0)
        apps = update_batch.call_args.args[0]
        self.assertEqual([(app.kind, app.remove_target) for app in apps], [("apt", "vlc"), ("snap", "spotify")])

    def test_update_all_includes_necessary_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = uui.UniversalInstaller(
                uui.InstallPaths(root=Path(tmp) / "managed", menu_dir=Path(tmp) / "menu"),
                dry_run=True,
            )
            protected = uui.ManagedApp(
                "apt:dolphin",
                "Dolphin",
                "apt",
                "APT",
                True,
                "dolphin",
                protected=True,
                protected_reason="Desktop or system support app most users should not remove.",
                update_available=True,
            )
            with (
                mock.patch.object(installer, "scan_installed_apps", return_value=[protected]),
                mock.patch.object(installer, "update_apps_batch", return_value=(1, 0)) as update_batch,
            ):
                updated, failures = installer.update_all_supported_apps()

            self.assertEqual((updated, failures), (1, 0))
            self.assertEqual(update_batch.call_args.args[0], [protected])

    def test_detect_target_identifies_archives_and_generic_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "portable"
            binary.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            archive = root / "App.tar.gz"

            binary_info = uui.detect_target(str(binary))
            archive_info = uui.detect_target(str(archive))

            self.assertEqual(binary_info.kind, "generic-binary")
            self.assertEqual(archive_info.kind, "archive")

    def test_appimage_magic_is_detected_without_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            appimage = root / "CoolTool"
            appimage.write_bytes(b"\x7fELF\x02\x01\x01\x00AI\x02AppImage")

            info = uui.detect_target(str(appimage))

            self.assertEqual(info.kind, "appimage")
            self.assertEqual(info.label, "AppImage")

    def test_text_entry_auto_detects_package_specs(self) -> None:
        self.assertEqual(uui.autodetect_text_target("vlc"), "apt:vlc")
        self.assertEqual(uui.autodetect_text_target("org.videolan.VLC"), "flatpak:org.videolan.VLC")
        self.assertEqual(uui.autodetect_text_target("snap:spotify"), "snap:spotify")
        self.assertEqual(uui.autodetect_text_target("~/Downloads/App.AppImage"), "~/Downloads/App.AppImage")

    def test_non_executable_generic_binary_is_registered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "BinaryApp"
            binary.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            binary.chmod(stat.S_IRUSR | stat.S_IWUSR)

            result = self.make_installer(root).install(str(binary))

            self.assertEqual(result.kind, "portable")
            self.assertTrue(result.managed_path)
            self.assertTrue(os.access(result.managed_path, os.X_OK))

    def test_archive_with_non_executable_elf_is_registered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "BinaryArchive.tar.gz"
            app_dir = root / "binary-archive"
            app_dir.mkdir()
            executable = app_dir / "binary-app"
            executable.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            executable.chmod(stat.S_IRUSR | stat.S_IWUSR)
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(app_dir, arcname="BinaryArchive")

            result = self.make_installer(root).install(str(archive))

            self.assertEqual(result.kind, "archive")
            self.assertTrue(result.launchers)
            managed_exe = result.managed_path / "BinaryArchive" / "binary-app"
            self.assertTrue(os.access(managed_exe, os.X_OK))

    def test_protected_package_reason_marks_essential_package(self) -> None:
        completed = mock.Mock(returncode=0, stdout="yes\trequired\tutils", stderr="")
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("universal_ubuntu_installer.shutil.which", return_value="/usr/bin/dpkg-query"):
                with mock.patch("universal_ubuntu_installer.subprocess.run", return_value=completed):
                    reason = self.make_installer(Path(tmp)).protected_package_reason("coreutils")

        self.assertTrue(reason)

    def test_drivers_parser_accepts_scan_and_install(self) -> None:
        scan_args = uui.build_parser().parse_args(["drivers", "scan"])
        install_args = uui.build_parser().parse_args(["drivers", "install"])

        self.assertEqual(scan_args.command, "drivers")
        self.assertEqual(scan_args.action, "scan")
        self.assertEqual(install_args.action, "install")

    def test_parser_accepts_trusted_installer_yes_flag(self) -> None:
        args = uui.build_parser().parse_args(["--trust-installers", "--yes", "install", "vendor.sh"])

        self.assertTrue(args.trust_installers)
        self.assertTrue(args.yes)

    def test_parser_version_flag_exits_cleanly(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            uui.build_parser().parse_args(["--version"])

        self.assertEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
