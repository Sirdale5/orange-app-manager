# Changelog Entry For 0.91.0

Packaging changelog format:

```text
app-manager (0.91.0) stable; urgency=medium

  * Add app-manager --version for package smoke tests and user diagnostics.
  * Rotate trusted-installer audit logs before they grow without bound.
  * Install the VERSION file in package documentation so the packaged command
    reports the same version as the .deb metadata.

 -- OrangeOS Team <packages@orangeos.local>  Tue, 02 Jun 2026 18:05:00 -0700
```

README/release-note summary:

```text
App Manager 0.91.0 adds app-manager --version, rotates the trusted-installer
audit log at 1 MiB with 3 backups, and installs the VERSION file in package
documentation so package metadata and command-line version reporting match.
```
