# App Manager 0.91.0 Release Announcement

App Manager 0.91.0 is ready for review and release testing. This update focuses on safer installer handling, cleaner desktop integration, and better release diagnostics for Orange OS.

## What Changed

- Trusted installer scripts are harder to run accidentally. CLI users must type `RUN`, and automation must explicitly use both `--trust-installers` and `--yes`.
- Trusted-installer actions now write a private audit log with SHA-256 fingerprints and automatic rotation.
- Generated launchers and receipts now use atomic writes to reduce the chance of partial files.
- Generated `.desktop` fields are sanitized to prevent injected desktop keys from odd app names or comments.
- Package metadata now uses the OrangeOS maintainer identity.
- `app-manager --version` now reports the installed version for smoke tests and user diagnostics.

## Verification

- 111 unit tests pass.
- The package builds as `app-manager_0.91.0_all.deb`.
- `app-manager --version` reports `app-manager 0.91.0`.
- `SHA256SUMS` verifies the release artifacts.

## Notes

Sandboxing trusted installers with bubblewrap or Firejail is intentionally deferred. The current release favors explicit confirmation, auditability, and clear warnings without implying that arbitrary vendor installers are safely contained.
