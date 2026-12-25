# OS Support Matrix (v1.1.0)

UAEG ships a **single installer that adapts to the operating system it runs
on**. The operator downloads `install.sh` once and runs it — the script
detects the OS family, installs the right dependencies through the right
package manager, selects a compatible Python interpreter, registers the
service with the right init system, and gives firewall hints for the
detected firewall.

Windows (10/11) is **in preparation only** — see
[WINDOWS_SUPPORT.md](WINDOWS_SUPPORT.md).

## Supported operating systems

| Family | Distributions | Package manager | Init system | Firewall helper | Status |
|--------|---------------|-----------------|-------------|-----------------|--------|
| Debian | Debian 12/13, Ubuntu 24.04+ (22.04 only with python3.11+ installed separately; it ships 3.10), Mint, and other `ID_LIKE=debian` derivatives | apt-get | systemd | ufw | Full |
| RHEL | RHEL 9/10 (RHEL 8 ships OpenSSL 1.1.1; release verification needs >= 3.0), Rocky, AlmaLinux, CentOS Stream, Fedora, Amazon Linux, and other `ID_LIKE=rhel/fedora/centos` derivatives | dnf (yum fallback) | systemd | firewalld | Full |
| Alpine | Alpine 3.19+ and derivatives | apk | OpenRC | — (manual hint) | Full (bash auto-installed) |
| Windows | 10/11 (see [WINDOWS_SUPPORT.md](WINDOWS_SUPPORT.md)) | — | — | — | Preparation only |
| Others | Arch, openSUSE, macOS, ... | — | — | — | Unsupported (installer asks for explicit confirmation) |

Everything above the OS layer — the upgrade contract, key management,
TLS, the dashboard, paths (`/opt/uaeg`, `/etc/uaeg`, `/var/lib/uaeg`) — is
**identical across families**. An existing Debian 12/13 installation keeps
its exact behavior; nothing about the upgrade path changes.

## How detection works

`install.sh` reads `/etc/os-release` (`ID` first, then the `ID_LIKE`
ancestry) and maps it to a family. Tests can point detection at fixtures
with `UAEG_OS_RELEASE_FILE=<path>`. Unknown families are refused with the
interactive `Continue anyway? [y/N]` prompt (or `--yes` to continue).

Unsupported *platforms* get a clear refusal instead of a late confusing
failure:

- **Windows (Git Bash / MSYS / Cygwin)**: refused with a pointer to
  [WINDOWS_SUPPORT.md](WINDOWS_SUPPORT.md) and the WSL2 interim path.
- **macOS**: refused.

## Dependency installation per family

The installer refreshes indexes and installs base packages through two
wrapper functions (`pkg_refresh` / `pkg_install`), the only places that
invoke a distro package manager:

| Need | Debian family | RHEL family | Alpine |
|------|---------------|-------------|--------|
| Python + venv | `python3 python3-venv python3-pip` | `python3 python3-pip` (+ AppStream interpreter, see below) | `python3 py3-pip` |
| TLS tooling | `openssl` | `openssl` | `openssl` |
| Downloads / release channel | `curl ca-certificates` | `curl ca-certificates` | `curl ca-certificates` |
| Safe-upgrade staging (git) | `git` | `git` | `git` |
| Bind-address detection (`ip`, `ss`) | present | `iproute2` | `iproute2` |
| Default shell (`/bin/bash`) | present | present | `bash` (auto-installed) |
| Let's Encrypt (only with `--domain`) | `certbot` | `certbot` (EPEL enabled automatically when needed) | `certbot` |

## Python interpreter selection

UAEG requires Python >= 3.11. The installer resolves the interpreter in
this order:

1. `python3` if it already satisfies >= 3.11 (Debian 12+, Ubuntu 24.04+,
   Alpine 3.19+, RHEL 10, Fedora);
2. `python3.13` / `python3.12` / `python3.11` if one of them is already
   installed (RHEL 9 ships 3.9 as `python3` but offers 3.11/3.12 as
   AppStreams);
3. on the RHEL family, the newest available AppStream interpreter package
   (`python3.13` → `python3.12` → `python3.11`, each with its `-pip`) is
   installed automatically;
4. otherwise the installer refuses with per-family instructions.

The virtualenv is created with the selected interpreter. An existing venv is
never rebuilt during upgrades.

## Service management per family

| Operation | systemd (Debian/RHEL) | OpenRC (Alpine) |
|-----------|------------------------|-----------------|
| Unit location | `/etc/systemd/system/uaeg.service` | `/etc/init.d/uaeg` |
| Start / stop / restart / status | `systemctl <op> uaeg` | `rc-service uaeg <op>` |
| Enable at boot | `systemctl enable uaeg` | `rc-update add uaeg default` |
| Logs | journald (`journalctl -u uaeg`) | `/var/log/uaeg.log` |

`install.sh --start|--stop|--restart|--status` uses whichever init system is
detected automatically, and so do `uaeg status` / `uaeg doctor` (init-system
detection: `/run/systemd/system` present → systemd, `rc-service` present →
OpenRC — 2026-12-13 hardening; previously the CLI always called `systemctl`, so
Alpine hosts reported a bogus failure). The OpenRC unit is supervised by
`supervise-daemon` (equivalent to `Restart=on-failure` under systemd — the
`supervisor="supervise-daemon"` line is REQUIRED for the unit's
`--env UAEG_CONFIG=... --env UAEG_DATA_DIR=...` arguments and log redirection to
be honored at all; fixed 2026-12-13) and writes its log to
`/var/log/uaeg.log` (add logrotate to taste).

Hosts with **no** supported init system (containers, minimal chroots) fall
back to the documented `--no-service` behavior — run the server directly
with `uaeg serve`.

## Firewall handling

`--open-firewall` opens the MCP port (and the public dashboard port, when
applicable) in the **detected** firewall: `ufw` on the Debian family,
`firewalld` (permanent + reload) on the RHEL family. When no supported
firewall is detected the installer says so explicitly and prints the port
to open manually (Alpine ships no enabled firewall by default).

## certbot (Let's Encrypt)

`--domain` provisions a certificate via certbot's standalone mode. The
package is installed through the family's package manager; on the RHEL
family, EPEL is enabled automatically when the base repos do not carry
certbot. The renewal hook (`/etc/letsencrypt/renewal-hooks/deploy/uaeg.sh`)
restarts UAEG through whichever init system is present.

## Verified behaviors per family

Evidence levels used below (they are NOT interchangeable — a family is
never described as validated on real hardware when only CI or container
evidence exists):

- **CI** — exercised by the required GitHub Actions jobs on every push.
- **CI container** — exercised inside a digest-pinned container in CI.
- **Real VPS** — executed on a dedicated host per the acceptance runbook,
  with recorded evidence. **No family currently holds real-VPS validation
  for v1.1.0**; the Debian 13 leg is the sole initial production-acceptance
  target and is pending (see `report/V3_PLATFORM_ACCEPTANCE.md`, BLOCKED).
- **Production-validated** — operated in a real deployment after release.
  v1.1.0 has not shipped; no family holds this status.

| Capability | Debian | RHEL | Alpine |
|------------|:------:|:----:|:------:|
| Fresh install + service registration | CI (contract suite) | CI container (os-support tests) | CI container (os-support tests) |
| Verified safe upgrade (contract U-1..U-12) | CI (contract suite) | same code path, same scripts | same code path, same scripts |
| Portable version comparator (no GNU `sort -V`) | tested | tested | tested (busybox) |
| systemd-run transient scopes (background jobs survive restarts) | tested | present (systemd) | absent — jobs run in the legacy detached mode with a loud warning |
| `systemctl`-free operation | n/a | n/a | full (`rc-service`/`rc-update`) |

The "Full" status in the matrix above means: the installer supports the
family and its behaviors are locked by CI / CI-container evidence. It
does not mean the family is validated on a real VPS or in production.

Known family-specific notes:

- **RHEL**: SELinux enforcing is fine for the default install (the service
  runs as root); custom policies that block `systemd-run --scope` make
  background jobs fall back to the legacy mode (warning in the log).
- **Alpine**: BusyBox coreutils are sufficient; the installer avoids GNU-only
  constructs (`sort -V` was replaced by a pure-bash comparator). `hostname -I`
  is unavailable — the installer detects addresses via `ip route get`
  (iproute2 is installed automatically).

## Adding a new distribution

Map its `/etc/os-release` `ID` (or an `ID_LIKE` ancestor) to a family inside
`detect_os()` in `install.sh` — that is the entire change. Verify with:

```bash
bash tests/test_os_support.sh          # detection fixtures, comparators, unit writers
```

The CI additionally runs the detection tests inside `alpine:3.20` and
`rockylinux:9` containers.
