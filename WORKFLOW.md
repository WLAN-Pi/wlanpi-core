# WLAN Pi core development workflow

This document covers development workflow specific to wlanpi-core. For general Git workflow and contribution guidelines, see the [WLAN Pi contributing guide](https://github.com/WLAN-Pi/developers/blob/main/CONTRIBUTING.md).

## Table of Contents

* [Quick setup](#quick-setup)
* [Setup development environment](#setup-development-environment)
* [Developing](#developing)
* [Authentication and testing](#authentication-and-testing)
* [Troubleshooting](#troubleshooting)
* [Versioning and releases](#versioning-and-releases)
* [Code quality](#code-quality)
* [OpenAPI docs](#openapi-docs)
* [Device behavior](#device-behavior)
* [Building the package](#building-the-package)

## Quick setup

Run `./init` from the base folder of this repo to install system depends, create the virtual environment (venv), install Python depends, and run the `wlanpi_core` module directly on the default port.

After you've done `./init`, you can use `./run` to skip all the staging. This _should_ work. If it doesn't, please open an issue so we can get it resolved for future use. Note that you may need to run `./init` again if depends are updated in the future.

## Setup development environment

 1. Clone repo
 1. Create your feature or fix branch from the `main` branch
 1. Create virtualenv
 1. Install wheel and setuptools in virtualenv
 1. Install package into virtualenv with extras

```bash
git clone git@github.com:WLAN-Pi/wlanpi-core.git 
cd wlanpi-core
python3 -m venv venv && source venv/bin/activate
pip install -U pip pip-tools wheel setuptools 

# developers should install test depends also like so
pip install .[testing]
```

## Developing

Once you've 1) setup the virtualenv, 2) installed Python requirements, and 3) setup OS and package requirements, you can start developing by running wlanpi_core directly. 

There are two options to run directly:

### Option 1: Direct module execution

Run with auto-reload for development:

```bash
sudo venv/bin/python -m wlanpi_core --debug --reload
```

This will start the development server on http://127.0.0.1:8000 (loopback only, plain HTTP).
Production traffic goes through nginx on HTTPS port 31415; the dev server is separate.

When running directly, you can interact with these URLs:

- API frontend: http://127.0.0.1:8000
- Swagger UI documentation: http://127.0.0.1:8000/documentation

### Option 2: Running development version in place (symlink method)

Use this to test your development code using the production service configuration:

1. Verify the current working directory symlink:
   ```bash
   ls -l /opt/wlanpi-core/workingdirectory
   ```

2. Link to your development location:
   In this case, I have `wlanpi-core` cloned to `~`. Adjust accordingly.
   ```bash
   sudo ln -sfn /home/wlanpi/wlanpi-core/wlanpi_core /opt/wlanpi-core/workingdirectory
   ```

3. Restart the service:
   ```bash
   sudo systemctl restart wlanpi-core.service
   sudo systemctl status wlanpi-core.service
   ```

4. When done testing, restore the original symlink:
   ```bash
   sudo ln -sfn /opt/wlanpi-core/lib/python3.9/site-packages/wlanpi_core /opt/wlanpi-core/workingdirectory
   sudo systemctl restart wlanpi-core.service
   ```

### Option 3: Running with gunicorn (socket binding)

For testing with the exact production setup:

1. Elevate to root and activate the venv:
   ```bash
   sudo su --
   source venv/bin/activate
   ```

2. Stop the installed services:
   ```bash
   systemctl stop wlanpi-core.service && systemctl stop wlanpi-core.socket
   ```

3. Start your development copy with socket binding:
   ```bash
   gunicorn --workers 1 --reload -k uvicorn.workers.UvicornWorker --bind unix:/run/wlanpi_core.sock wlanpi_core.asgi:app
   ```

4. For direct API access (safe networks only):
   ```bash
   ufw allow 31415
   ```
   Then access at `https://wlanpi-###.local:31415/` or `https://<ip>:31415/`
   (trust the self-signed cert at `/etc/nginx/ssl/self-signed-wlanpi.cert`)

5. When done, restart original services:
   ```bash
   systemctl stop wlanpi-core.socket && systemctl stop wlanpi-core.service
   ```

## Authentication and testing

### Creating JWT tokens

The `getjwt` helper script generates JSON Web Tokens (JWTs) for bootstrapping
authentication. It signs the request with core's shared HMAC secret, which is
root-only, so run it with `sudo`:

```bash
# Basic usage
sudo getjwt my-device-123

# With custom port
sudo getjwt my-device-123 8000
```

Keep tokens in the environment or a keychain on the client machine, not in an
MCP client config file where they sit in cleartext. On the device, print an
export line and copy it into the client shell:

```bash
sudo getjwt my-device-123 --export
```

Do not pipe `sudo getjwt` over `ssh`: sudo needs a TTY, and `ssh -t` folds the
password prompt into the captured output, so `eval "$(ssh ...)"` is unreliable.

### Manual HMAC authentication test

```bash
canonical_string="POST\n/api/v1/auth/token\n\n{\"device_id\": \"testing\"}"
signature=$(printf "$canonical_string" | openssl dgst -sha256 -hmac "$(cat /home/wlanpi/.local/share/wlanpi-core/secrets/shared_secret.bin)" -binary | xxd -p -c 256)

curl -X 'POST' \
  --cacert /etc/nginx/ssl/self-signed-wlanpi.cert \
  -H "X-Request-Signature: $signature" \
  'https://127.0.0.1:31415/api/v1/auth/token' \
  -H 'accept: application/json' \
  -H 'Content-Type: application/json' \
  -d '{"device_id": "testing"}'
```

### Using lhapitest

`./install/usr/bin/lhapitest` (installed as `/usr/bin/lhapitest`) signs localhost requests with the shared secret. Run it with `sudo` so it can read the secret file; add `-v` to print the canonical string and signature.

```bash
# Default port (31415)
./install/usr/bin/lhapitest -X POST -e /auth/token -P '{"device_id": "testing"}'
./install/usr/bin/lhapitest -e /system/device/model

# Dev server (loopback HTTP, no TLS — not for production)
./install/usr/bin/lhapitest -X POST -e /auth/token -P '{"device_id": "testing"}' -p 8000 --http
./install/usr/bin/lhapitest -e /system/device/model -p 8000 --http
```

**Note:** Localhost applications use HMAC signatures. External applications **must** authenticate using JWT tokens.

## Troubleshooting

### Service logs

```bash
# View service logs
journalctl -u wlanpi-core

# Follow logs in real-time
journalctl --follow --unit wlanpi-core
journalctl -f -b -u wlanpi-core
journalctl -f -n 10 -u wlanpi-core
```

### Application logs

```bash
# Last 20 lines with follow
tail -n 20 -f /var/log/wlanpi_core/app.log
# -F keeps following debug.log after it rotates to debug.log.1
tail -n 20 -F /var/log/wlanpi_core/debug/debug.log
```

### tmpfs debugging

Check the debug log tmpfs mount:

```bash
systemctl status var-log-wlanpi_core-debug.mount
mount | grep wlanpi_core/debug
df -h /var/log/wlanpi_core/debug
ls -la /var/log/wlanpi_core/debug
```

Example output:

```
$ systemctl status var-log-wlanpi_core-debug.mount
● var-log-wlanpi_core-debug.mount - Debug log tmpfs mount for wlanpi-core
     Loaded: loaded (/lib/systemd/system/var-log-wlanpi_core-debug.mount; enabled; vendor preset: enabled)
     Active: active (mounted) since Tue 2025-01-14 09:25:03 CST; 2min 44s ago
      Where: /var/log/wlanpi_core/debug
       What: tmpfs

$ mount | grep wlanpi_core/debug
tmpfs on /var/log/wlanpi_core/debug type tmpfs (rw,relatime,size=25600k,mode=750,uid=1000)

$ df -h /var/log/wlanpi_core/debug
Filesystem      Size  Used Avail Use% Mounted on
tmpfs            25M   12K   25M   1% /var/log/wlanpi_core/debug
```

## Versioning and releases

`main` is the only long-lived branch. Every pull request targets `main`.
Squash-merge a fix or a feature so it lands as one commit.

A fix or feature pull request does not edit `debian/changelog` or
`wlanpi_core/__version__.py`. Do not run `dch`. Do not add a Debian revision
(`-N`). Only a release pull request changes those files. In the fix or feature
pull request, write one line that says what changed for the person installing
the package. Use that line as the squash-merge subject.

Dev-build stamping is planned and is not live. When it is live, CI stamps the
next patch in the build workspace and does not commit that stamp. The deb
version is
`X.Y.Z~dev<YYYYMMDD>.<run_id>.<run_attempt>+g<sha>`. CI strips a Debian
revision before adding 1 to the patch, so `2.4.12-1` yields
`2.4.13~dev<YYYYMMDD>.<run_id>.<run_attempt>+g<sha>`. CI uploads that `.deb`
to Packagecloud `wlanpi/dev` and does not tag it. In the built package,
`wlanpi_core/__version__.py` is `X.Y.Z.dev<YYYYMMDD>` per
[PEP 440](https://www.python.org/dev/peps/pep-0440/).

A release pull request sets the changelog with `dch -v <version>` and no
Debian revision, then `dch -r ""`. Set `wlanpi_core/__version__.py` to that
same `major.minor.patch`. The version check fails if they diverge. On a
changelog that still says `2.4.12-1`, `dch -i` writes `2.4.12-2`. Do not use
`dch -i`.

When that stamping is live, CI uploads the release to `wlanpi/main` and tags
`v<version>`. Do not create that tag by hand. Until then, a changelog edit
on `main` still uploads to `wlanpi/dev`. Do not edit the changelog to publish
a fix.

Before you merge a release, confirm that the OpenAPI Reference Check passes.
If it fails, run `tox -e openapi` and commit `docs/openapi.json` in that
same pull request.

Follow [Land a Fix and Cut a Release](https://github.com/WLAN-Pi/developers/blob/main/RELEASING.md).

## Code quality

Before committing, run the quality checks from the repo root:

```bash
# Lint code (ruff check wlanpi_core tests, then mypy wlanpi_core)
tox -e lint

# Check formatting without modifying files
tox -e formatcheck

# Format code with ruff format
tox -e format

# Run tests and OpenAPI freshness check (envlist in tox.ini runs py313 and openapicheck)
tox
```

Lint and format checks must pass on every commit, not only when opening a PR.

Install dependencies with either:
- `pip install .[testing]`
- Or use `./init` which handles setup

### CI workflows

- `python-lint-police.yml` runs `tox -e lint`.
- `python-format-police.yml` runs `tox -e formatcheck`.
- `test-python-package.yml` runs `tox` (`py313` tests plus `openapicheck` in `envlist`, so freshness is not an opt-in gate).
- `openapi-reference-check.yml` gates PRs into `main` on `docs/openapi.json` freshness.
- `lint.yml` runs `shellcheck`, `actionlint`, and the `comment lint` job (`comment_lint.py` from `WLAN-Pi/developers`).

### Lint, type, and docstring rules

1. mypy runs against the installed package: `[testenv:lint]` omits `skip_install` so tox installs `wlanpi-core` and runtime dependencies (`fastapi`, `sqlalchemy`, `dbus`, and others). Do not add `skip_install = true` to `[testenv:lint]`, or imports fail with `import-not-found`.
2. No bare generic annotations: `mypy.ini` sets `disallow_any_generics`, so `dict`, `set`, `list`, and `tuple` need explicit type arguments. Follow the repo convention of `dict[str, Any]` for JSON payloads, and add `Any` to the existing `typing` import rather than adding a new import line.
3. FastAPI endpoint docstrings are user-facing: FastAPI serves each endpoint function's `__doc__` as the OpenAPI `description` (route decorators do not set `description=`). A missing, vague, or stale docstring appears in the API reference. ruff enforces Google-convention docstrings (`D100-D106` presence and `D200`, `D205`, `D209`, `D401`, `D415` format) on `wlanpi_core`; `tests/**` is exempt from presence rules because test names self-describe.
4. Line length belongs to the formatter: `E501` is disabled. Let `ruff format` wrap long lines instead of hand-wrapping.
5. Blind `except Exception` is allowed at API and service boundaries: `BLE001` is ignored (matching the earlier `B902` rule) so endpoints catch `Exception`, log the error, and return a 500 or 503 response. Do not narrow boundary handlers for a linter; narrow `except Exception` when wrapping one clearly bounded operation.
6. Whitespace belongs to ruff: ruff enforces `W291` and `W293`, and `ruff format` owns layout. Do not add standalone whitespace scripts.

## OpenAPI docs

`docs/openapi.json` is generated by `scripts/export_openapi.py` and kept current by the sync workflow (`chore: update generated OpenAPI reference` PR against `main`). Never hand-edit `docs/openapi.json`; fix the source docstrings or `openapi_docs.py`. PRs into `main` are gated on freshness by the OpenAPI Reference Check workflow. If that check fails, regenerate and commit `docs/openapi.json` in the same PR. Placeholders like `<jwt>` in descriptions must sit inside backticks so Swagger UI does not swallow them as HTML tags.

Regenerate with `tox -e openapi` (writes `docs/openapi.json`) or check with `tox -e openapicheck` (fails on any diff, writes nothing) instead of running `scripts/export_openapi.py` directly in a local venv. Dependencies in `pyproject.toml` are unpinned, so an ordinary install can pull newer FastAPI or Pydantic releases whose JSON-schema output differs from `requirements.txt`. Both tox environments install from `requirements.txt` to match CI.

## Device behavior

- Intel BE200 (`iwlwifi`) firmware crashes when an interface scans while a monitor on the same radio is up (#314). Before an `iwlwifi` scan, `run_interface_scan` brings those monitors down and restores them afterward (`wlanpi_core/wpa/scan.py:519-618`). Preserve that sequence when editing scan paths.
- A scan uses `iw scan` on a monitor interface or with `detail=full`. Otherwise, a scan uses `wpa_cli` when `wpa_cli status` reports a `wpa_state`, and falls back to `iw scan` (`wlanpi_core/wpa/scan.py:440-447,581-603`).
- Scan requests return 409 on three conflicts (`wlanpi_core/wpa/scan.py:65-83,565-572`): that interface is scanning, a capture holds a monitor an `iwlwifi` scan must pause, or another `iwlwifi` scan runs in the namespace.
- In classic mode with automatic WLAN management, startup creates a `SystemManager` that runs `sync_monitor_interfaces` to match monitor interfaces to managed interfaces (`wlanpi_core/core/system.py:18-23`, `wlanpi_core/app.py:365-477`). `WLAN_MANAGEMENT=manual` and other modes skip `sync_monitor_interfaces`.
- Activating a namespaced network config deletes the configured interface, moves the phy into the namespace, and creates the interface again there. Monitors and other interfaces on that phy move with the phy (`wlanpi_core/services/network_namespace_service.py:923-986`). Look up an interface in its namespace, not only in the root namespace.
- The API allows 90 requests per minute by default (`wlanpi_core/core/rate_limit.py:32`), counted per device id for bearer callers and per client address otherwise; localhost HMAC callers and the WebUI's `wlanpi-webui` token from localhost are exempt. Polling tools need gaps between calls to avoid 429 responses.

## Building the package

From the root directory:

```bash
dpkg-buildpackage -us -uc -b
```

See [PACKAGING.md](PACKAGING.md) for detailed packaging information.

## See also

- [Contributing guide](https://github.com/WLAN-Pi/developers/blob/main/CONTRIBUTING.md) - General Git workflow and contribution guidelines
- [Land a Fix and Cut a Release](https://github.com/WLAN-Pi/developers/blob/main/RELEASING.md) - Fix, dev build, and release procedure
- [PACKAGING.md](PACKAGING.md) - Packaging standards for this repo
- [Gunicorn settings documentation](https://gunicorn.org/reference/settings/#debugging)
