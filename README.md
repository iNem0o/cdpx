# cdpx

cdpx is supervised browser automation for coding agents and the developers
steering them: it turns a disposable development Chrome into a scriptable,
measurable and policy-bound interface. Focused Chrome DevTools Protocol
actions cover rendered-page inspection, trusted user input, audits, state
control and reproducible browser evidence — proven on Symfony and Shopware
development, e-commerce journeys and SEO work.

One command performs one browser action. stdout contains one JSON object,
stderr carries diagnostics, and exit codes remain stable. The same commands
run against the deterministic mock, a real Chrome and Dockerized Symfony and
Shopware reference applications.

> **Version 0.5.0 — pre-1.0 beta.** The supported surface is documented and
> tested end to end. Contract changes remain possible before 1.0 and are
> recorded in the [changelog](CHANGELOG.md).

cdpx is available under the [MIT license](LICENSE). The repository is
[github.com/inem0o/cdpx](https://github.com/inem0o/cdpx).

## What cdpx does

| Usage family | Purpose | Representative commands |
| --- | --- | --- |
| **See** | Inspect the rendered page and browser activity | `text`, `html`, `console`, `network` |
| **Measure** | Read timings, metrics and Symfony diagnostics | `metrics`, `vitals`, `profiler`, `dom-diff` |
| **Audit** | Check rendered SEO, accessibility and coverage | `seo`, `a11y`, `coverage` |
| **Reproduce** | Control state, conditions and repeatable journeys | `cookies`, `storage`, `emulate`, `record`, `replay` |
| **Prove** | Capture pixels, PDFs and executable scenarios | `screenshot`, `pdf`, `scenario`, `./dev proof` |
| **Lock down** | Bind every action to a supervised target and policy | `session`, origin allowlists, authorities, leases |

Navigation, synchronization and trusted input form the shared foundation:
cdpx knows which page it owns, waits for useful browser state and uses the
CDP Input domain for real interactions.

cdpx is not a general computer-use layer: no vision model, no coordinate
clicking, no attachment to a personal Chrome profile and no automation of
third-party production sites. It drives disposable loopback development
browsers through DOM selectors, explicit policy and supervised sessions.

## How cdpx runs

Three different things answer to the name `cdpx`. Knowing which one you are
invoking removes most of the confusion between using cdpx and developing it:

| You invoke | What it is | Who uses it |
| --- | --- | --- |
| `cdpx` (installed launcher) | A small POSIX launcher at `~/.local/bin/cdpx`. It pins an exact GHCR image digest, keeps one hardened runtime container per workspace and forwards every command into it with `docker exec`. | Anyone using cdpx on a project — **installed mode**. |
| `cdpx` (in-image CLI) | The browser-automation CLI inside the pinned image — the commands documented below. The launcher makes it feel native; sidecar and embedded integrations call it directly. | The same users, transparently through the launcher or an integration. |
| `./dev` | The contributor harness in a git checkout: local image builds, lint, tests and release gates. | Only people changing cdpx itself — **dev mode**. |

Installed mode is documented in [Installation](docs/INSTALLATION.md); dev
mode in the [development portal](docs/DEVELOPMENT.md) and the
[contribution guide](CONTRIBUTING.md).

## Installation

Docker is the only runtime dependency. The portable launcher selects an
immutable production image containing Python 3.14, Chromium and cdpx:

```bash
curl -fsSL https://inem0o.github.io/cdpx/install | sh
cdpx --version
```

Linux is supported, WSL2 follows the Linux contract and macOS launcher
support is beta. The experimental embedded bundle is available to
Linux/glibc container integrators. See
[Installation](docs/INSTALLATION.md), [workspace configuration](docs/CONFIGURATION.md)
and the [integration guide](docs/INTEGRATION.md).

### Let your agent set up cdpx

Already running an AI coding agent? Paste this prompt:

```text
Help me understand and set up cdpx for this project. Read https://inem0o.github.io/cdpx/agent-guide.md first, then walk me through installation, project configuration, and a safe local smoke test step by step.
```

The [agent guide](docs/AGENT-GUIDE.md) teaches the concepts, installation,
project initialization, first supervised session and common fixes. It also
offers the separate `cdpx` skill for agents that support reusable skills.

To contribute to cdpx itself, use a development checkout instead — see the
[development portal](docs/DEVELOPMENT.md).

## Quickstart

The bundled reference site keeps this walkthrough on loopback; with an
installed launcher the same commands work against any loopback URL of your
own application. Contributors start the reference site from a checkout in
one terminal:

```bash
./dev fixtures
```

Start a supervised disposable Chrome in another terminal:

```bash
eval "$(cdpx session start \
  --run-id demo \
  --authority interaction \
  --origins "http://127.0.0.1:*" \
  --ttl 1800 \
  --export)"
```

The exported identity triple (`CDPX_SESSION`, `CDPX_RUN_ID`,
`CDPX_TARGET`) binds every command to the assigned run and page:

```bash
export FORM_NAME=Ada

cdpx goto http://127.0.0.1:8899/form.html
cdpx wait "#name"
cdpx type "#name" --secret-env FORM_NAME --clear
cdpx click "#submit-btn"
cdpx text "#result"
cdpx screenshot -o state.jpg --format jpeg
cdpx session stop
```

From a checkout, `./dev mock` provides the same supervised contract without
Chrome: it prints the exports, stays in the foreground and performs a
complete teardown on Ctrl-C.

## Command surface

The command families are grouped below. `cdpx --help` documents common options,
and [docs/PRIMITIVES.md](docs/PRIMITIVES.md) provides the full contract and
examples.

| Area | Commands |
| --- | --- |
| Target and navigation | `cdpx tabs`, `cdpx version`, `cdpx goto`, `cdpx wait` |
| DOM and input | `cdpx eval`, `cdpx text`, `cdpx html`, `cdpx count`, `cdpx click`, `cdpx hover`, `cdpx scroll`, `cdpx type`, `cdpx key` |
| Capture and observation | `cdpx screenshot`, `cdpx pdf`, `cdpx console`, `cdpx network`, `cdpx metrics` |
| State | `cdpx cookies`, `cdpx storage` |
| Audits | `cdpx seo`, `cdpx vitals`, `cdpx a11y`, `cdpx coverage`, `cdpx rgaa` |
| Developer diagnostics | `cdpx profiler`, `cdpx dom-diff` |
| Orchestration | `cdpx intercept`, `cdpx emulate`, `cdpx frame`, `cdpx record`, `cdpx replay`, `cdpx scenario` |
| Supervision | `cdpx session` |

The feature specifications connect these commands to concrete
workflows:

- [Navigation and synchronization](docs/features/browser-navigation.md)
- [DOM and user actions](docs/features/dom-interaction.md)
- [Capture and observability](docs/features/browser-capture-observability.md)
- [State and session](docs/features/state-session.md)
- [SEO, performance and accessibility](docs/features/seo-performance-accessibility.md)
- [RGAA catalog, page scans and declared samples](docs/features/rgaa-audit.md)
- [Symfony profiler and DOM diff](docs/features/dev-profiler-diff.md)
- [Interception and orchestration](docs/features/orchestration-control.md)
- [Harness and proof cockpit](docs/features/harness-proof-cockpit.md)

## Stable execution contract

- stdout is one compact JSON object; `--pretty` requests indented JSON.
- stderr contains diagnostics.
- `exit 0` means success, `exit 1` an execution failure and `exit 2` an
  invalid invocation.
- Streams and journals use compact NDJSON, one object per line.
- `--limit`, `--full` and `--max-actions` make volume and action budgets
  explicit.
- `--timeout` bounds browser and lifecycle waits.
- Browser commands require `--session`, `--run-id` and `--target`, or their
  matching environment variables, to identify the complete supervised
  assignment. `cdpx scenario validate FILE` is deliberately browser-free.
- `CDPX_TRUST_CA_DIR` and `CDPX_IGNORE_TLS_ERRORS` bridge the
  `runtime.trust_ca` and `session.ignore_tls_errors` configuration into the
  container, so a session can reach local HTTPS served behind a development
  CA (`mkcert`, traefik) — see [configuration](docs/CONFIGURATION.md#local-https-mkcert-traefik).

Authorities are cumulative: `observation` permits bounded reads,
`interaction` adds trusted input, and `privileged` covers JavaScript,
cookies, storage, profiler access, interception, emulation and scenario
capture preparation. Composed
commands are checked before the first browser effect.

Versioned `cdpx.scenario/v1` journeys may include reusable local
`cdpx.scenario-fragment/v1` step files. Run `cdpx scenario validate FILE`
without a browser session to inspect the flattened order, qualified labels,
authority, secret references, dependency hashes and composition digest.

Sensitive input stays out of argv and journals through `--secret-env`,
`--value-env`, `@env:NAME` and scenario `secret_ref` references. Cookie and
storage values are redacted by default.

## Security model

- The debugging endpoint stays on loopback and uses a disposable profile.
- The `CDPX_ORIGINS` allowlist is mandatory and checked before and after
  navigation.
- A single command owns the session lease at a time.
- DOM, console, network and profiler data are untrusted. Output objects carry
  `_cdpx.content_trust: "untrusted"`.
- Screenshots, PDFs and other opaque artifacts remain private unless a human
  explicitly reviews them.
- The supervisor closes the target, stops Chrome and deletes private state on
  stop, expiry or owner exit.

Read [HARNESS.md](HARNESS.md) for the normative rules and
[SECURITY.md](SECURITY.md) for private vulnerability reporting.

## Contributing to cdpx

Clone the repository and use `./dev`, the contributor harness: it builds the
pinned images and runs every gate, and `./dev check` must be green before
review. Unit tests validate both returned JSON and emitted protocol against
the CDP mock; real Chrome and Symfony are mandatory for the release verdict.
See the [development portal](docs/DEVELOPMENT.md) and the
[contribution guide](CONTRIBUTING.md).

## Reference documentation

Using cdpx (installed mode):

- [Product rationale and design](docs/CONTEXT.md)
- [Primitive catalog](docs/PRIMITIVES.md)
- [Session and Chrome lifecycle](docs/SESSION-LIFECYCLE.md)
- [Installation and updates](docs/INSTALLATION.md)
- [Workspace configuration](docs/CONFIGURATION.md)
- [Application and sidecar integration](docs/INTEGRATION.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Support policy](SUPPORT.md)

Developing cdpx:

- [Development portal](docs/DEVELOPMENT.md)
- [Validation and proof](docs/VALIDATION.md)
- [GitHub governance](docs/GITHUB.md)
- [Release procedure](docs/RELEASING.md)
- [Release architecture](docs/RELEASE-ARCHITECTURE.md)
- [OCI runtime architecture decision](docs/architecture/decisions/0001-oci-runtime-and-digest-promotion.md)
- [Typed scenario composition decision](docs/architecture/decisions/0002-compose-scenarios-with-typed-fragments.md)
- [Contribution guide](CONTRIBUTING.md)

The proof cockpit renders this curated documentation offline. Usage questions
and reproducible defects belong in
[GitHub issues](https://github.com/inem0o/cdpx/issues); vulnerabilities do
not.
