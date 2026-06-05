# GitHub Setup And Release Steps For App Manager 0.91.0

Do not run the publish commands until the GitHub repository is created, CI is connected, and you are ready to publish.

## 1. Create The GitHub Repository

Create a new repository on GitHub, then connect this local project:

```bash
git remote add origin git@github.com:YOUR_ORG_OR_USER/YOUR_REPO.git
git branch -M main
git push -u origin main
```

If a remote already exists, check it first:

```bash
git remote -v
```

## 2. Let CI Run

After pushing, open the Actions tab and confirm `.github/workflows/app-manager-ci.yml` runs.

Expected checks:

```text
Python 3.10 unit tests
Python 3.11 unit tests
Bandit high-severity scan
ShellCheck
Lintian error check
Debian package build
Ubuntu 22.04 container smoke test
Ubuntu 24.04 container smoke test
Ubuntu 20.04 smoke test is allowed-failure
```

Fix any critical/high findings before publishing.

## 3. Build Local Release Artifacts

```bash
./build-deb.sh
sha256sum dist/* > dist/SHA256SUMS
```

Current expected package name:

```text
dist/app-manager_0.91.0_all.deb
```

## 4. Sign Artifacts

Only run this after your GPG key is set up:

```bash
gpg --armor --detach-sign dist/app-manager_0.91.0_all.deb
gpg --armor --detach-sign dist/SHA256SUMS
```

Optional source tarball:

```bash
git archive --format=tar.gz --prefix=app-manager-0.91.0/ -o dist/app-manager-0.91.0.tar.gz HEAD
gpg --armor --detach-sign dist/app-manager-0.91.0.tar.gz
sha256sum dist/* > dist/SHA256SUMS
gpg --armor --detach-sign dist/SHA256SUMS
```

## 5. Tag The Release

Only tag after CI is green and artifacts are final:

```bash
git tag -a v0.91.0 -m "Release 0.91.0: security hardening and audit logging"
git push origin v0.91.0
```

## 6. Create The GitHub Release

Using GitHub CLI:

```bash
gh release create v0.91.0 \
  --title "app-manager 0.91.0" \
  --notes-file RELEASE_ANNOUNCEMENT_0.91.0.md \
  dist/app-manager_0.91.0_all.deb \
  dist/app-manager_0.91.0_all.deb.asc \
  dist/SHA256SUMS \
  dist/SHA256SUMS.asc
```

If you also create a source tarball, attach it too:

```bash
gh release upload v0.91.0 \
  dist/app-manager-0.91.0.tar.gz \
  dist/app-manager-0.91.0.tar.gz.asc
```

## 7. Post-Release Smoke Test

On clean Ubuntu 22.04 and 24.04 VMs:

```bash
sudo apt update
sudo apt install ./app-manager_0.91.0_all.deb
app-manager --version
app-manager doctor
```

Then manually test:

```text
Open App Manager from the application launcher.
Open an AppImage with App Manager.
Run a dry-run install.
Check that the audit-log documentation is visible in README/release notes.
Confirm app icons/menu entries refresh correctly.
```

## Important

Do not publish before:

```text
CI is green.
Lintian has no critical errors.
Bandit has no high-severity findings.
The .deb and SHA256SUMS are signed.
Ubuntu 22.04 and 24.04 smoke tests pass.
```
