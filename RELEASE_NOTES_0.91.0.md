# app-manager 0.91.0

App Manager 0.91.0 is a release-readiness pass focused on safer trusted-installer handling, stronger desktop integration writes, clearer package metadata, and easier smoke testing.

## Highlights

- Security: trusted `.run`, `.bin`, and `.sh` installers now require explicit confirmation. Terminal users must type `RUN`; automation must pass both `--trust-installers` and `--yes`.
- Audit: trusted-installer executions are recorded under `${XDG_STATE_HOME:-~/.local/state}/app-manager/trusted-installers.log` with owner-only permissions. Logs rotate at 1 MiB and keep 3 backups.
- Privacy: the audit log records path, SHA-256, command, user, timestamp, status, and sandbox status. It does not record the full environment.
- Desktop integration: generated `.desktop` files and receipts are written atomically, and generated desktop fields are sanitized to prevent injected desktop keys.
- Packaging: package metadata now uses `OrangeOS Team <packages@orangeos.local>`, and `app-manager --version` reports `0.91.0`.
- Verification: 111 unit tests pass, the built package extracts and compiles, and `SHA256SUMS` verifies.

## Upgrade Notes

- Existing App Manager installs can be upgraded by installing the new `.deb` package.
- Existing trusted-installer receipts remain compatible.
- The audit log is per-user and stored in the XDG state directory, not in `/var/log`.

## Checksums

Verify release artifacts with:

```bash
sha256sum -c SHA256SUMS
```

## Known Release-Process Follow-Ups

- Run `lintian`, `shellcheck`, and `bandit` in CI or a machine where those tools are installed.
- Produce detached GPG signatures for `SHA256SUMS` and the `.deb` before public distribution.
- Manually smoke-test the GUI on KDE, GNOME, and at least one lightweight desktop environment.
