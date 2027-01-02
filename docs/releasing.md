# Deploying and releasing

Maintainer reference for the CI/CD pipeline. To run your own relay, see [self-hosting.md](self-hosting.md).

## Environments

| Environment | Deploys from | Gate |
|-------------|--------------|------|
| `Staging` | pushes to `main` | CI must pass |
| `Production` | `v*` tags | CI must pass; tagging is the deliberate step |

`.github/workflows/deploy.yml` runs when `ci.yml` completes successfully for a
push to `main` or a `v*` tag, so nothing deploys on code that has not passed
tests and the suite is not run a second time. After POSTing the deploy hook it
waits until the relay's `/readyz` reports the deployed commit (`DEPLOY_HOOK_SENDS_REF=true`
as a repository variable makes Render build that exact commit). Required-reviewer gates need a paid GitHub plan on private
repos, so the tag stands in for approval, cut a release with `git tag v1.2.3 &&
git push origin v1.2.3`.

Deploys are host-agnostic: each environment supplies a deploy-hook URL as a
secret and `scripts/deploy_hook.sh` POSTs it (Render, Cloudflare Pages and
Netlify all offer these). Steps skip with a notice when unconfigured.

| Scope | Name | Kind | Purpose |
|-------|------|------|---------|
| Environment secret | `RELAY_DEPLOY_HOOK_URL` | secret | Triggers the relay deploy |
| Environment secret | `DASHBOARD_DEPLOY_HOOK_URL` | secret | Triggers the dashboard deploy |
| Environment variable | `RELAY_URL` | variable | Base URL polled at `/readyz` after deploy |

## Releasing the CLI

The same `v*` tag also runs `.github/workflows/release.yml`, independently of
the deploy. It checks that the tag matches `hivelane/__init__.py`'s
`__version__` (the single source of the version), builds the sdist and wheel,
runs the tests, smoke-installs the wheel on Linux, macOS and Windows, then:

1. publishes to PyPI through trusted publishing (no API token);
2. creates the GitHub release with the artifacts and `SHA256SUMS`;
3. bumps the Homebrew tap (stable releases only).

So a release is: bump `__version__`, merge, `git tag vX.Y.Z && git push origin
vX.Y.Z`. Run the workflow by hand (`workflow_dispatch`) for a dry run that
builds and smoke-tests without publishing.

The GitHub release uses `.github/release-notes/vX.Y.Z.md` as its text when that
file exists, and otherwise lists the pull requests since the last tag.

| Where | Name | Purpose |
|-------|------|---------|
| GitHub environment | `pypi` | Trusted-publishing gate. Register the publisher on PyPI: owner `AdrianShah`, repo `Hivelane`, workflow `release.yml`, environment `pypi`. |
| Repository secret | `HOMEBREW_TAP_TOKEN` | Optional. Push access to `AdrianShah/homebrew-hivelane`; without it the tap bump is skipped. See [packaging/homebrew](../packaging/homebrew/README.md). |

The Scoop bucket follows PyPI on its own (`checkver`/`autoupdate`), and the npm
launcher always runs the latest release; see [packaging/](../packaging).

### The first release

Nothing is on PyPI until this is done once:

1. Create an account on [pypi.org](https://pypi.org/account/register/) and turn
   on two-factor authentication, which PyPI requires.
2. On PyPI, open **Your account > Publishing** and add a pending publisher for
   GitHub: project `hivelane`, owner `AdrianShah`, repository `Hivelane`,
   workflow `release.yml`, environment `pypi`. It reserves nothing: the name is
   yours once the first upload succeeds.
3. In the repository, run the **Release** workflow by hand on `main` and check
   that it is green. This publishes nothing.
4. Push the tag from an up-to-date `main`. PyPI never lets a version be
   uploaded twice, so a mistake after this needs a new version number.

   ```bash
   git switch main && git pull
   git tag v0.1.0 && git push origin v0.1.0
   ```

GitHub creates the `pypi` environment on the first run. Create it yourself first
(Settings > Environments) if you want to approve each upload by hand.

Afterwards, take the "Until the first release" note out of
[install.md](install.md), and replace the `git+https://...` install command in
the README, [alpha-testing.md](alpha-testing.md) and the CLI's own join prompt.
