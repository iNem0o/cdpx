# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
cdpx uses semantic versioning.

## [0.5.0] — 2026-12-06

### Added

- Scenario `context.clock.starts_at` selects a ticking clock: every journey
  document starts at that ISO 8601 instant (explicit offset required), then
  `new Date()`, `Date()` and `Date.now()` advance with the real time elapsed
  in the document (`performance.now()`). A frozen clock (`frozen_at`) never
  advances, so a `Date.now()`-based debounce, such as the lodash-style ones
  in the Shopware 6.7 administration, re-arms forever and a click that
  should open a modal does nothing; the ticking clock lets it fire while
  dates still render near the declared instant. `frozen_at` and `starts_at`
  are mutually exclusive; `frozen_at` keeps its behavior, and `scenario
  validate` and run results report whichever key was declared. The
  published schema declares the new key.

### Fixed

- `cdpx --help`, `cdpx <command> --help` and `-h` no longer create
  `<workspace>/.cdpx/runtime/`, compile a plan or start the runtime
  container. The launcher answers help for `init`, `runtime` and `update`
  itself and renders every other help page with the in-image parser in a
  throwaway container without network or workspace mount. `cdpx --version`
  and `cdpx update` no longer create the runtime state directory either.
  A `-h`/`--help` inside the composed action of `dom-diff`, `emulate`,
  `intercept` or `record` stays action text forwarded to the command.

## [0.4.1] — 2026-12-05

### Added

- `cdpx scroll` brings an element into view
  (`--selector CSS [--block start|center|end|nearest]`) or scrolls the page,
  or a scrollable element given with `--container`, by a delta
  (`--by X,Y`) or to a position (`--to X,Y|top|bottom`). The scroll is
  instant, so a page-level `scroll-behavior: smooth` cannot leave a capture
  mid-animation, and runs as one closed template whose selectors and
  offsets are JSON data. The output reports the resulting offsets, the
  scrollable bounds and `moved`, plus the element box and `in_viewport`
  for `--selector`. The page observes the scroll (handlers, lazy loading,
  intersection observers), so it requires `interaction` authority, like
  `hover`. It joins the composed action language, so `record`, `replay`,
  `dom-diff` and `emulate` accept it, and scenarios gain an additive
  `scroll` step (`scroll: "#card"`, `{selector, block}`,
  `{by: {x, y}, container}` or `{to: {x, y} | top | bottom, container}`),
  declared in the published schema. This replaces the `eval` that
  documentation journeys needed to reveal a card before a capture.
- A scheduled, advisory CI job (`Maintenance / Chromium pin freshness`)
  warns when the Chromium pinned in the Dockerfile lags behind the live
  Debian Bookworm security suite for amd64 or arm64. It never fails and is
  not part of the required pull request gate.

### Fixed

- The GitHub Pages installer no longer defaults to a version whose release
  assets do not exist yet. Merging a version bump used to republish
  `https://inem0o.github.io/cdpx/install` immediately, so a default install
  or `cdpx update` failed on the missing `SHA256SUMS` until the tag
  workflow finished. Pages now serves `packaging/install` only when its
  default version is released with `cdpx`, `install` and `SHA256SUMS`, and
  otherwise keeps the verified installer of the latest release; the release
  workflow dispatches Pages on `main` once the release is created.

## [0.4.0] — 2026-12-05

### Added

- `screenshot --selector CSS [--padding PX]` crops the capture to one
  element box and `screenshot --clip X,Y,W,H` to a document region. The
  page is neither scrolled nor modified; a visible region is captured
  without `captureBeyondViewport`. The output adds `clip` (and `selector`,
  `padding`). Scenario `capture`/`artifacts` lists accept the same options
  as `{screenshot: {selector, padding}}`, `{screenshot: {clip: {...}}}` or
  `{screenshot: {full_page: true}}`; several screenshots at one checkpoint
  are numbered `-2`, `-3` after the first, which keeps its historical name.
- Scenario steps `hide`, `mask` and `disable_animations` prepare a
  deterministic capture without hand-written eval: `hide` adds a
  `visibility: hidden !important` rule for current and later matches,
  `mask` paints opaque boxes (`#FF00FF` by default) over the current
  matches, and `disable_animations` settles running animations and zeroes
  CSS animation/transition timings. They run a closed, data-only template
  and require `privileged` authority, like `eval` and emulation.
- Scenario `context.clock` (`frozen_at` with an explicit offset,
  `timezone`) freezes `new Date()`, `Date()` and `Date.now()` in every
  journey document and overrides the time zone; `context.init_scripts`
  runs up to 10 workspace-confined UTF-8 files before page scripts. Both are
  registered through `Page.addScriptToEvaluateOnNewDocument` before the
  first step, removed before the run reports, and require `privileged`.
  Init scripts are composition dependencies with the new
  `kind: "init_script"`, so they enter the scenario digest;
  `scenario validate` reports `clock` and `init_scripts` (path and SHA-256
  only).
- Scenario steps `screencast_start`/`screencast_stop` record
  `Page.startScreencast` frames, acknowledged as soon as cdpx reads them,
  into `NNN-label-screencast/` with a `cdpx.screencast/v1` manifest
  (timestamps, offsets, hashes) and an ffmpeg concat list. Frames are
  `opaque-restricted`, bounded by `max_frames`, deleted when the next origin
  check refuses the document, never written once the stop is requested
  (frames Chrome still sends are only acknowledged), and refused around
  `frame_type`. `wait_ms`
  now reads the CDP socket while waiting instead of sleeping, so late events
  are buffered for the passive collectors.
- A scenario `eval` step may be written `{expression, export: true}` to
  expose its result as `value` with `value_exported: true`. The default
  string form, `export: false` and every eval error stay masked; an exported
  value is still redacted, bounded to 65,536 bytes of compact JSON
  (`value_truncated`/`value_bytes` beyond) and flagged by
  `scenario validate` as `exports_result: true`.
- `CDPClient.set_event_handler` and `CDPClient.send_detached` let a
  primitive consume an event type during any read and send fire-and-forget
  commands; `SecureArtifactWriter.write_bytes(defer_manifest=True)`,
  `flush_manifest()` and `discard()` support bursts of artifacts.

- `cdpx hover <selector>` moves the trusted pointer to an element centre
  (one `mouseMoved`, same actionability as `click` except `enabled`,
  `interaction` authority) and `cdpx wait <selector> --hidden` waits until
  no rendered element matches. Both are part of the composed action
  language (`hover <selector>`, `wait <selector> --hidden`), so `record`,
  `replay`, `dom-diff` and `emulate` accept them, and scenarios gain
  `hover` and `wait_hidden` steps. Existing `cdpx.record/v2` journals are
  unchanged and still replay. The CLI contract, proof gate and site now
  count 33 commands.

- The launcher accepts a leading `--workspace DIR` (or `CDPX_WORKSPACE`
  on the host) to choose the workspace instead of the Git root, e.g. a
  sub-project of a monorepo. The directory is canonicalized, must contain
  the current directory and cannot be `/`; invalid values exit 2. Without
  either, discovery is unchanged.

### Changed

- Registered-secret redaction is now exact-value. A secret of 16 characters
  or more is still masked anywhere, including inside a longer token; a
  shorter secret is masked wherever it appears as a whole token (neighbours
  other than letters, digits, `_` and `-`). A weak secret such as
  `shopware` no longer rewrites artifact paths like
  `/home/dev/shopware-rag-poc/...` into `/home/dev/***-rag-poc/...`, while
  quoted values, `key=value` pairs, path segments, URL components and free
  text keep being masked. Bearer/JWT, header, cookie and URL rules are
  unchanged.
- Runtime and development images now pin Chromium 156.0.8078.129 from Debian
  Bookworm security after the previous pinned package (152.0.7977.82) left
  the repository, which broke every image build.
- The Symfony reference application behind the Symfony runtime gate now runs
  Symfony 8.1 with DoctrineBundle 3 on PHP 8.4+, instead of a mix of Symfony
  7.4 and 8.x components.
- The pinned Chromium is now resolved from a frozen snapshot.debian.org view
  of Debian Bookworm security, so the pinned Chromium packages remain
  available for image builds after Debian replaces them.
- The Shopware reference application behind the Shopware runtime gate now
  runs Shopware 6.7.16.2 with patched Symfony 7.4 components, phpseclib and
  Twig, so `composer audit` reports no advisory.
- Dependabot groups Symfony packages of the Symfony reference application and
  now also watches the Shopware reference application.

### Fixed

- `cdpx goto`, the `goto` action and the scenario `goto` step no longer
  hang until the deadline on a same-document navigation (fragment or SPA
  hash route): when Chrome returns no `loaderId`, no lifecycle event will
  fire, so navigation returns at once with `"same_document": true`.
- The published `schemas/scenario-fragment-v1.json` now declares the
  `viewport` step (`desktop` or `mobile`) that the scenario parser already
  accepted, so a schema-validated scenario no longer rejects a journey the
  CLI runs. A contract test now requires one schema step definition per
  parser verb.
- `scenario validate` reported `required_authority: "observation"` for a
  scenario whose only elevated step was `viewport`, while `scenario run`
  required `privileged`. The static plan now uses the same classification as
  the run preflight.
- `profiler` returned `major: null` for every `shopware_feature_flags` row on
  Shopware 6.7.16+, whose "Parent major" column shows a version such as
  `v6.8.0.0` or `–` instead of a checkmark/x icon. `major` stays a boolean,
  true when a parent major version is shown; the icon column of older
  Shopware versions is still recognized.

## [0.3.1] — 2026-09-12

### Fixed

- `scenario` preflight rejected `viewport` steps: `ViewportAction` was
  missing from the action authority matrix, so any scenario carrying a
  viewport step failed with "preflighted action list required". The step is
  classified as **privileged** authority, like the CLI `emulate` command:
  a device-metrics override resizes the window — resize handlers fire and
  responsive layouts change — and emulation stays behind privileged
  authority per HARNESS.md.

## [0.3.0] — 2026-09-12

### Added

- `vitals` now reports a versioned `cdpx.vitals/v3` result: collector
  availability (`status`, `document_observed`, `arm_scope`, `supported`,
  `dropped_entries`, `errors`), per-metric availability, interaction record,
  document binding (requested/final URL, time origin, navigation
  source/step, main-frame scope, viewport, capture timestamp, browser
  version) and bounded winning-window entries with DOM sources and
  before/current rectangles. The collector runs inside a CDP isolated world:
  page JavaScript cannot falsify it. A capture without an observable
  collector reports `status: "unavailable"` with a reason instead of a
  silent zero.
- Scenarios can capture `vitals`, use a bounded `wait_ms`, and apply existing
  interception rules around journey navigations and trusted clicks while
  reporting matched/effective counts.
- `eval --file` and `eval --stdin` accept UTF-8 scripts up to 1,000,000 bytes
  and report source kind plus SHA-256 without echoing the script.
- A `desktop` emulation preset (1440x900, scale factor 1) is available for
  `emulate desktop` and as a scenario context, alongside `mobile`, for
  switching viewport profiles mid-journey.
- `cdpx rgaa` adds an integrity-checked offline RGAA 4.1.2 catalog with all
  13 themes, 106 criteria and 258 official tests; conservative page verdicts;
  passive, interactive and privileged scopes; an isolated advisory axe-core
  provider; and deterministic declared multi-page sample validation/runs.
- Public RGAA result/sample schemas, an exhaustive generated 258-row
  automation matrix, provenance/security/architecture records, protocol mock
  coverage and accessible/regressed real-Chromium fixtures document and prove
  the new workflow without ever claiming automatic certification.

### Changed

- **`vitals` contract v3 (migration from `cdpx.vitals/v2`):** `metrics` is
  now a map of per-metric availability entries (`{"status": "measured" |
  "unsupported", "value": ...}`; the `cls` entry keeps `raw_sum`,
  `total_entries`, `ignored_recent_input` and `winning_window`), so an entry
  type the browser does not implement is reported `"unsupported"` with a
  null value instead of a silent zero. `status` gains `"partial"` for
  browser-announced dropped performance entries (`partial_reasons`, metrics
  attached) beside `"measured"` and `"unavailable"`; arming/reading failures
  now fail the command instead of being reported as `"unavailable"`.
  `collector` replaces the always-true `installed` flag with `arm_scope`
  (`document-start` | `capture-time`) and `dropped_entries`; `interaction`
  distinguishes a requested click that produced no observable entry
  (`requested`/`observed`/`entry_count`); `document` reads the final URL
  atomically with the metrics, adds `performance.timeOrigin` and, in
  scenarios, keeps the requested URL distinct from the displayed one with
  the navigation source (`goto`/`click`/`redirect`/`current-document`) and
  the step that produced it. The standalone `cdpx vitals` command arms the
  collector BEFORE the optional `--click` (the Event Timing observer is live
  during the interaction) and judges the real origin immediately after the
  navigation and the interaction — a forbidden document is never measured;
  scenario vitals captures register the collector before the first
  navigation and embed a `measurement_environment` block (emulation,
  interception rules, scenario digest).
- **`vitals` CLS semantics (migration from v1):** before this change the top-level
  `cls` field was a raw sum of layout-shift entries; it is now the official
  maximum session window. Old `cls` value → new `metrics.cls.raw_sum`; new
  `metrics.cls` → official maximum session window over eligible entries
  (`hadRecentInput` excluded from both). The `schema` field lets consumers
  distinguish the contracts. `metrics.lcp` and `metrics.inp` are documented
  as approximate signals, not the official LCP/INP algorithms.
- Interception hits are bounded at the source: recorded hits are capped per
  action (URLs capped too) while `hits_total`/`hits_limit`/`hits_truncated`
  keep the exact totals; scenario step results no longer duplicate the
  bounded aggregate.
- A `vitals` settle wait no longer consumes buffered console/network events
  owed to passive collectors.
- Named keys accept unambiguous case-insensitive aliases and report their
  canonical spelling.

### Fixed

- RGAA native probes now run in an isolated execution world, preserve incomplete
  and truncated coverage as review work, use one deadline/action budget, retain
  reports after collector or page errors, and avoid automatic contrast, focus,
  spacing, accessible-name, and applicability conclusions from partial evidence.
- RGAA sample parsing rejects YAML ambiguity, symlink traversal, empty or
  duplicate test selections, while public result bounding preserves every
  normative test/criterion/theme/page array and publishes all RGAA schemas.
- RGAA qualification now exercises passive, interactive, privileged, hybrid,
  and multi-page flows in real Chromium. It fixes invalid focus/text-spacing
  probe syntax, makes direct navigation failures return complete error reports,
  shares navigation and axe work across the global deadline, rejects explicit
  empty CLI selections and non-regular manifest inputs without blocking, and
  keeps the 32-command proof/site inventory synchronized.
- RGAA origin-policy violations now escape every collector and stop samples;
  operational failures emit a complete report with exit 1 and an explicit
  execution status. Exact document identity is checked between collectors,
  open shadow roots no longer break passive scans, environment hashing is
  bounded, and focus/key/text-spacing cleanup outcomes are reported.
- RGAA 8.1.1 now resolves doctype presence only, while missing root language
  for 8.3.1 stays under review. Partial sample coverage cannot aggregate to a
  pass, normative catalog/sample plans ignore generic list truncation, and
  non-text YAML keys fail as clean usage errors.
- RGAA environment fingerprints are now hashed outside the page and work on
  non-secure HTTP development origins. Navigation `errorText` responses keep
  complete direct/sample reports, absent and empty titles are distinguished
  for 8.6.1, and YAML sample test IDs are normalized one item at a time.
- RGAA probe timeouts no longer terminate target-wide JavaScript, focus
  restoration retains id-less controls inside nested open shadow roots, AX
  evidence uses a bounded root query, action plans include navigation, and all
  bounded result variants remain valid against their published schemas.
- RGAA final verification now preserves complete JSON and collected evidence on
  deadline expiry. Passive/spacing probes share node and byte budgets and use
  Chromium execution timeouts; focus/key cleanup has an independent guarded
  budget. Environment components, AX target correlation, manual-scan URLs and
  sample validation action/collector plans are now reported unambiguously.
- RGAA initial verification and axe provider failures now preserve the full
  report; title, raw attribute and ancestor evidence is bounded without false
  automatic failures, finalization severity is monotone, and axe receives a
  renderer-side deadline.

## [0.2.0] — 2026-08-30

### Added

- Scenario `profiler` captures now accept explicit panels and an optional
  request selector over path prefix, Document/XHR/Fetch type and HTTP method.
  Explicit selectors fail closed instead of silently profiling the current
  document, while artifacts record safe selection metadata.
- `cdpx profiler` now probes advertised collector IDs and reports a bounded
  `profile` descriptor. A composable Shopware adapter selects the DAL
  collector directly and exposes active rules and cache-tag emissions through
  stable semantic panels.
- `cdpx profiler` now exposes lightweight `shopware_feature_flags` by default
  and bounded `shopware_cart` diagnostics only through an explicit panel or
  `--panels all`. Cart keeps localized display strings and pipeline priorities
  while deliberately omitting hidden dumps, payloads and serialized objects.
- Database profiler output now extracts leading Shopware DAL query tags and
  their best-effort source location without changing the existing query and
  repetition lists.
- Versioned `cdpx.scenario/v1` journeys can compose nested local
  `cdpx.scenario-fragment/v1` step files through explicit `include` nodes.
  Expansion is deterministic, workspace-confined and cycle/budget guarded;
  run results carry qualified labels, source provenance, dependency hashes
  and a composition digest.
- `cdpx scenario validate <file.yml>` compiles and inspects a complete
  scenario without a browser session or secret materialization, reporting
  its ordered plan, required authority and referenced environment names.
- Public JSON Schemas describe executable scenarios and reusable fragments.
- `cdpx intercept` can compose a trusted `click <selector>` as well as
  `goto <url>`, report matched and effective request counts, and explicitly
  disable Fetch after success or failure so interception cannot leak into the
  next action.

### Changed

- Profiler panel selection is now defined by reusable panel specs: an omitted
  `--panels` selects lightweight defaults, while `--panels all` also fetches
  extended panels whose collector IDs were advertised by the common probe.
- Click interception now validates top-level document destinations before a
  rule can affect them, and short or zero `--settle` periods drain buffered
  requests without overrunning their quiet deadline.
- Runtime and development images now pin Chromium 151.0.7922.173 from Debian
  Bookworm security after the previous pinned package left the repository.

### Fixed

- Composed `type` actions now consume one timeout across actionability,
  preparation, optional clearing and trusted key events, so a long referenced
  secret cannot continue dispatching characters after its action budget. The
  same deadline also bounds the current-origin checks between key events.
- Scenario validation now reports non-string keys inside `frame_type`
  candidates as exit-2 usage errors instead of leaking an internal traceback.
- Direct Symfony and Shopware gates now pass the invoking UID/GID into Compose,
  preserving ownership of their bind-mounted proof artifacts on Linux hosts.
- Paced `frame_type` input now consumes the scenario timeout across frame
  discovery, focus, origin guards, keyboard events and delays, and invalid
  typing options fail before the hosted frame receives a click. Declared frame
  origins must be concrete HTTP(S) origins, and printable punctuation now emits
  its physical US-key metadata and modifiers.
- Click interception now explicitly continues paused requests buffered after a
  zero-settle snapshot, including events delivered while Fetch is being
  disabled, preventing cleanup from leaving an observed request without a
  protocol decision.
- Declarative scenarios now expand `${NAME}`, `${NAME:-default}` and `$$` in
  `context.base_url` before strict HTTP(S) origin preflight. Missing variables
  fail as usage errors without exposing their values; scenario secrets remain
  on the existing `secret_ref` path.
- The embedded installer now resolves its public `/opt/cdpx/install` symlink
  before locating the bundle, so it links `cdpx` to the bundled native entry
  point instead of the nonexistent `/opt/bin/native-cdpx` path.

## [0.1.4] — 2026-07-23

### Added

- `runtime.trust_ca` in `cdpx.yaml` lists workspace CA certificates (PEM),
  bind-mounted read-only and imported into a per-session trust store at
  `session start`, so a supervised Chrome trusts a local development
  authority (`mkcert`, traefik) instead of failing with
  `ERR_CERT_AUTHORITY_INVALID`. Copy only `rootCA.pem`; a file containing a
  `PRIVATE KEY` block is rejected at compilation. The runtime image now
  bundles `certutil` (via `libnss3-tools`) to perform the import.
- `session.ignore_tls_errors` in `cdpx.yaml` and the matching
  `cdpx session start --ignore-tls-errors` flag launch Chrome with
  `--ignore-certificate-errors`, a dev-only fallback for local HTTPS behind
  an untrusted development CA.

### Changed

- **Breaking**: session manifests move from `cdpx.session/v2` to
  `cdpx.session/v3`. An active session created by an older version fails
  closed; clear it with `cdpx runtime reset --force`.

## [0.1.3] — 2026-07-22

### Added

- `runtime.extra_hosts` in `cdpx.yaml` maps hostnames to an IP address or
  to `host-gateway` (`--add-host`), so a runtime joined to a development
  stack network resolves names the stack only registers in the host's
  `/etc/hosts`.
- Environment interpolation in `cdpx.yaml` values: `${NAME}`,
  `${NAME:-default}` and `$$` resolve against the calling environment at
  plan compilation, letting stack tooling drive the network name and
  extra hosts through exported variables.

### Changed

- **Breaking**: `$` is now reserved in every `cdpx.yaml` string value.
  A literal `$` accepted by earlier releases must be escaped as `$$`;
  any other bare `$` fails compilation with a `malformed placeholder`
  error.

### Documentation

- The README, homepage and installation guide now separate installed mode
  (launcher deployment, updates, constraints, uninstall) from dev mode
  (contributing through `./dev`), and a "How cdpx runs" section
  disambiguates the installed launcher, the in-image CLI and the
  contributor harness. The homepage version badge is corrected and now
  covered by the release version-pin test.

## [0.1.2] — 2026-07-21

### Added

- A public agent-assisted onboarding guide and reusable `cdpx` skill for safe
  project setup, supervised browser use and troubleshooting.

## [0.1.1] — 2026-07-19

### Fixed

- The released launcher refused to run: the release digest substitution
  also rewrote the unreleased-guard pattern, so every published launcher
  matched its own digest. The substitution is now anchored to the
  `DEFAULT_IMAGE` line and the launcher test bakes a digest exactly as
  the release workflow does.

## [0.1.0] — 2026-07-19

### Added

- 31 supervised Chrome DevTools Protocol commands covering navigation, DOM
  interaction, capture, observation, state, rendered-page audits, Symfony
  diagnostics and repeatable browser journeys.
- Disposable loopback Chrome sessions with an exact session/run/target
  identity, origin allowlists, authority levels, exclusive leases and bounded
  teardown.
- Deterministic CDP mock tests, real-Chrome scenarios, a Dockerized Symfony
  reference application and a private proof cockpit.
- One pinned, multi-stage OCI toolchain for development, validation, release
  and the production runtime, exposed locally through the Docker-only `./dev`
  portal.
- A digest-pinned `cdpx` host launcher that manages one hardened runtime per
  working tree, validates `cdpx.yaml`, and exposes runtime lifecycle commands.
- Multi-architecture OCI releases for amd64 and arm64, plus an optional
  relocatable embedded Linux artifact for environments that cannot run
  containers.
- Normative user and integrator documentation for installation, configuration,
  development, runtime integration, release architecture and troubleshooting.

### Changed

- The public distribution is now the signed-off OCI image promoted by digest;
  PyPI wheels and source archives are internal build evidence only.
- Session manifests use `cdpx.session/v2` and attest the runtime identity.
- Python 3.14 is the single interpreter baseline across local development, CI
  and release.

### Security

- Cookie, storage and sensitive input values are redacted by default.
- Page, console, network and profiler content is marked as untrusted.
- Browser writes remain inside private session artifact directories; opaque
  files are excluded from automatic sharing.
- The production runtime is read-only, capability-free, protected by
  `no-new-privileges`, and receives configuration through a mode-0600
  environment file rather than command-line secrets.
