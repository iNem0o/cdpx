# Development portal

This document is for people changing cdpx itself. To install and use cdpx
on a project, see [Installation](INSTALLATION.md) instead.

`./dev` is the canonical development, CI and local release-readiness portal.
Docker is its only host dependency. The pinned Python 3.14 toolchain,
Chromium, uv, linters, type checker, tests, Docker CLI and Compose plugin all
live in multi-stage targets from the same `Dockerfile`.

## Get a development checkout

Development needs only Docker:

```bash
git clone https://github.com/inem0o/cdpx.git
cd cdpx
./dev setup
./dev check-local
```

No host Python environment is read or modified.

## The ./dev commands

| Command | Purpose |
| --- | --- |
| `./dev setup` | build the development and production targets |
| `./dev check-local` | Ruff, format, mypy, unit, 85% line and 75% branch coverage |
| `./dev check` | blocking real Chrome, Symfony, Shopware and proof gate |
| `./dev proof` | regenerate the private proof cockpit |
| `./dev release` | full gate plus internal wheel build |
| `./dev bump X.Y.Z` | move every release version pin and stamp the changelog |
| `./dev test-e2e` | real Chrome tests |
| `./dev image` | production runtime image |
| `./dev shell` | shell in the development image |
| `./dev fixtures` | reference site on port 8899 |
| `./dev mock` | protocol-faithful mock |
| `./dev site-record` | regenerate site casts |
| `./dev fmt` | Ruff formatting and safe fixes |
| `./dev clean` | remove generated workspace artifacts |

The worktree is mounted at the same absolute path, preserving Git worktree
semantics and artifact paths. `.cache/` contains BuildKit and tool caches.
The source tree is mounted over the image snapshot so a short-loop invocation
does not need to rebuild for every edit.

Every worktree derives a stable 12-character identity from its canonical
path. Local development images (`cdpx-dev:wt-<id>` and
`cdpx-runtime:wt-<id>`), Compose projects, caches, proof artifacts and the
persistent runtime all use that identity or remain below that worktree. Two
worktrees can therefore build and validate concurrently without retagging or
tearing down each other's Docker resources. `CDPX_DEV_IMAGE` and
`CDPX_RUNTIME_IMAGE` may override the local tags for an isolated CI daemon;
they are development controls, not runtime image selection for end users.

The full gate also assigns a worktree-specific Compose project. Site cast
recording uses its own worktree-specific project and joins the recorder to
that project's network instead of publishing a host port, so recordings work
on every platform and never contend for host ports. Proof generation refuses
a second writer in the same worktree, while separate worktrees remain
independent. The launcher similarly serializes only plan compilation and cold
runtime creation; commands against already-started independent sessions still
run concurrently.

This isolates cdpx resources, not the application under test. Parallel
worktrees must still use distinct application Compose projects, networks,
databases or test-data namespaces when their browser actions mutate state.

`Makefile` remains a thin internal compatibility facade for Compose and
proof scripts. Public instructions and CI must call `./dev`; new behavior is
registered once in `tools/harness.py`, not independently in Make and YAML.

## Pinned Chromium

The `browser-base` stage of the `Dockerfile` installs one exact Chromium
build, `CHROMIUM_VERSION`, for amd64 and arm64. Debian security keeps only
the latest Chromium build, so the stage adds a frozen
[snapshot.debian.org](https://snapshot.debian.org/) view of
`bookworm-security`, selected by `CHROMIUM_SNAPSHOT`, next to the live
sources. The pinned package therefore stays installable after Debian
publishes a newer one. The snapshot source is verified with the Debian
archive keyring; `Check-Valid-Until: no` accepts its frozen, expired
`Release` file, and apt retries absorb the slower snapshot mirror.

The scheduled CI run includes the advisory
`Maintenance / Chromium pin freshness` job: it warns when the live suite
publishes another Chromium version, without failing any gate. To bump:

1. take the new `~deb12u` version from the freshness warning or from
   `https://snapshot.debian.org/mr/package/chromium/`;
2. list its files with
   `curl -s 'https://snapshot.debian.org/mr/package/chromium/<version>/binfiles/chromium/<version>?fileinfo=1'`
   and note the latest `first_seen` timestamp of the amd64 and arm64
   packages;
3. pick the first `debian-security` snapshot at or after that time from
   `https://snapshot.debian.org/archive/debian-security/?year=<YYYY>&month=<MM>`;
4. set `CHROMIUM_VERSION` and `CHROMIUM_SNAPSHOT` together, then run
   `./dev setup` and `./dev check`.

## CI and the Docker socket

CI invokes `./dev`, exactly like a contributor. Development and CI mount the
host Docker socket only to run nested integration scenarios; this is
container-outside-of-container, not a privileged production runtime. Run
such jobs only on trusted runners and never expose the socket to untrusted
services.

## Development image override

The `CDPX_IMAGE_REF` environment variable makes the launcher run an
arbitrary image instead of the released digest. It exists only for
development and controlled integration tests — end-user image selection is
release-controlled. See [RELEASING.md](RELEASING.md) for how releases pin
the digest.

To exercise the source launcher against a locally built worktree image with a
memorable name:

```bash
CDPX_RUNTIME_IMAGE=cdpx-runtime:review ./dev image
CDPX_IMAGE_REF=cdpx-runtime:review ./cdpx --version
```

## Documentation gate

Before review, run `./dev check`. A public command, option, configuration key
or integration mode must update the appropriate user and integrator
documents plus `docs/surfaces.yaml`; the documentation gate verifies that
mapping.
