"""Real Chrome E2E.

Chrome/Chromium is a mandatory dependency of the e2e gate: if no binary is
available, the suite fails instead of producing a false success via skip.
The scenarios run the same fixtures as the mock tests, but against a real
browser + the fixture server.

Launch target:
  chromium --headless=new --remote-debugging-port=0 ... (handled here)
  ./dev test-e2e
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from cdpx import discovery, proof, scenarios
from cdpx.action_model import ClickAction, GotoAction, TypeAction
from cdpx.client import CDPClient, CDPError, CDPTimeout
from cdpx.orchestration import OrchestrationContext
from cdpx.primitives import (
    actions,
    audit,
    capture,
    dev,
    diagnostics,
    emulation,
    frames,
    inputs,
    interception,
    js,
    nav,
    net,
    recording,
    state,
)
from cdpx.rgaa import scanner as rgaa_scanner
from cdpx.rgaa.plan import ExecutionBudget
from cdpx.rgaa.sample import compile_sample as compile_rgaa_sample
from cdpx.rgaa.sample import run_sample as run_rgaa_sample
from cdpx.rgaa.scanner import scan as rgaa_scan
from cdpx.session import SessionManifest, start_session, stop_session
from cdpx.testing.e2e import (
    attach_cli_run,
    attach_screenshot,
    free_loopback_port,
    run_cli,
    stop_process,
    successful_json,
    wait_for_chrome,
)
from cdpx.testing.evidence import ARTIFACT_TYPES
from cdpx.testing.fixture_server import FixtureServer

SCENARIO_FIXTURES = Path(__file__).parents[1] / "fixtures" / "scenarios"

CHROME_BIN = next(
    (
        b
        for b in (
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "chrome",
        )
        if shutil.which(b)
    ),
    None,
)

if CHROME_BIN is None:
    pytest.fail("Chrome/Chromium required for cdpx e2e", pytrace=False)


@pytest.fixture(scope="module")
def chrome():
    profile = tempfile.mkdtemp(prefix="cdpx-e2e-")
    port = free_loopback_port()
    log_path = Path(profile) / "chrome-stderr.log"
    stderr = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            CHROME_BIN,
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-sandbox",
            "--disable-gpu",
            "--host-resolver-rules=MAP app.test 127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=stderr,
    )
    try:
        wait_for_chrome(proc, port, log_path)
        yield port
    finally:
        stop_process(proc)
        stderr.close()
        shutil.rmtree(profile, ignore_errors=True)


@pytest.fixture()
def page(chrome, fixtures_http, evidence_case):
    target = discovery.new_tab("127.0.0.1", chrome, "about:blank")
    with CDPClient(target["webSocketDebuggerUrl"], timeout=15) as c:
        yield c, fixtures_http.base_url
        attach_screenshot(evidence_case, c, "final")
    discovery.close_tab("127.0.0.1", chrome, target["id"])


@pytest.fixture()
def cli_page(managed_cli_session, fixtures_http):
    manifest, path = managed_cli_session
    yield manifest, path, fixtures_http.base_url


@pytest.fixture(scope="module")
def managed_cli_session(tmp_path_factory):
    runtime = tmp_path_factory.mktemp("cdpx-managed-e2e")
    manifest, path = start_session(
        run_id="e2e-cli",
        authority="privileged",
        origins="http://127.0.0.1:*",
        ttl=900,
        owner_pid=os.getpid(),
        chrome_bin=CHROME_BIN,
        root=runtime,
    )
    try:
        yield manifest, path
    finally:
        if path.exists():
            stop_session(path, run_id=manifest.run_id, target_id=manifest.target_id)


def cli_json(session: tuple[SessionManifest, Path], *args: str) -> dict | list:
    manifest, path = session
    return successful_json(run_cli(manifest, path, *args))


def attach_cli_screenshot(
    evidence_case,
    session: tuple[SessionManifest, Path],
    label: str = "final",
) -> None:
    manifest, _ = session
    with CDPClient(manifest.websocket_url, timeout=10) as client:
        attach_screenshot(evidence_case, client, label)


@pytest.mark.scenario(
    feature="browser-navigation",
    journey="open-page",
    scenario_id="browser-navigation.open-page-success",
    proves=["The installed CLI manages a real Chrome target lifecycle."],
)
def test_cli_browser_lifecycle_black_box(managed_cli_session, fixtures_http, evidence_case):
    """The installed CLI drives a real Chrome lifecycle end to end: browser
    identity, navigation, then tab inventory on the supervised target —
    without ever touching a raw endpoint."""
    manifest, path = managed_cli_session
    version_proc = run_cli(manifest, path, "version")
    attach_cli_run(evidence_case, "cdpx version", version_proc)
    version = successful_json(version_proc)
    #: the browser answers with a real Chrome/Chromium identity
    assert version["Browser"].startswith(("Chrome/", "HeadlessChrome/", "Chromium/"))
    assert version["Protocol-Version"]

    navigated = cli_json(
        managed_cli_session,
        "goto",
        f"{fixtures_http.base_url}/index.html",
    )
    #: the navigation lands on the loopback reference site
    assert navigated["ok"] is True
    listed = cli_json(managed_cli_session, "tabs", "list")
    #: the supervised session only sees its own target
    assert listed["count"] == 1
    assert listed["tabs"][0]["id"] == manifest.target_id
    attach_cli_screenshot(evidence_case, managed_cli_session, "assigned-target")


@pytest.mark.scenario(
    feature="dom-interaction",
    journey="submit-form",
    scenario_id="dom-interaction.submit-form-like-user",
    proves=["The installed CLI submits a real form through trusted keyboard input."],
)
def test_cli_dom_and_keyboard_black_box(cli_page, evidence_case, monkeypatch):
    """A real form is submitted by trusted keyboard input, the secret value
    passing through the environment without ever appearing in argv."""
    manifest, path, base = cli_page
    session = (manifest, path)
    navigated = cli_json(session, "goto", f"{base}/form.html")
    #: the form page is loaded up to the load event
    assert navigated["ok"] is True and navigated["waited"] == "load"
    assert cli_json(session, "count", "input,button")["count"] == 3

    monkeypatch.setenv("E2E_FORM_TEXT", "Keyboard E2E")
    cli_json(session, "type", "#name", "--secret-env", "E2E_FORM_TEXT", "--clear")
    #: the Enter key triggers submission the way a human would
    assert cli_json(session, "key", "Enter")["pressed"] == "Enter"
    html = cli_json(session, "html", "#result")
    #: the final DOM proves the submission with the value typed on keyboard
    assert 'data-state="submitted"' in html["html"]
    assert "OK:Keyboard E2E" in html["html"]
    attach_cli_screenshot(evidence_case, session)


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="scenario-run",
    scenario_id="orchestration-control.type-secret-into-cross-origin-frame",
    proves=["A real cross-origin field receives a referenced secret without a screenshot."],
)
def test_declarative_scenario_types_secret_into_cross_origin_frame(
    chrome, tmp_path, monkeypatch, evidence_case
):
    """The scenario runner focuses a real cross-origin iframe through the
    browser input pipeline and inserts the secret into its sole card-like
    field without producing a screenshot after the sensitive step."""
    outer_root = tmp_path / "outer"
    frame_root = tmp_path / "frame"
    outer_root.mkdir()
    frame_root.mkdir()
    (frame_root / "field.html").write_text(
        "<!doctype html><style>"
        "html,body,input{box-sizing:border-box;width:100%;height:100%;margin:0}"
        '</style><input id="card-number" autocomplete="cc-number" autofocus>',
        encoding="utf-8",
    )
    with FixtureServer(frame_root) as frame_server:
        (outer_root / "checkout.html").write_text(
            f"""<!doctype html><iframe class="card-number"
            src="{frame_server.base_url}/field.html"
            style="width:320px;height:56px;border:0"></iframe>""",
            encoding="utf-8",
        )
        with FixtureServer(outer_root) as outer_server:
            secret = "4242424242424242"
            monkeypatch.setenv("E2E_CARD_NUMBER", secret)
            scenario = scenarios.parse(
                {
                    "name": "cross_origin_card",
                    "context": {"base_url": outer_server.base_url},
                    "steps": [
                        {"goto": "/checkout.html"},
                        {"wait_visible": "iframe.card-number"},
                        {
                            "frame_type": {
                                "selector": "iframe.card-number",
                                "frame_origin": frame_server.base_url,
                                "secret_ref": "E2E_CARD_NUMBER",
                            }
                        },
                    ],
                    "artifacts": [],
                }
            )
            target = discovery.new_tab("127.0.0.1", chrome, "about:blank")
            try:
                with CDPClient(target["webSocketDebuggerUrl"], timeout=15) as client:
                    result = scenarios.run(
                        client,
                        scenario,
                        evidence_root=tmp_path / "evidence",
                        context=OrchestrationContext.from_origins("http://127.0.0.1:*"),
                        settle=0,
                    )
                    frame_tree = client.send("Page.getFrameTree")["frameTree"]
                    child_frame = frame_tree["childFrames"][0]["frame"]["id"]
                    world = client.send(
                        "Page.createIsolatedWorld",
                        {"frameId": child_frame, "worldName": "cdpx-e2e-verification"},
                    )
                    observed = client.send(
                        "Runtime.evaluate",
                        {
                            "expression": "document.querySelector('#card-number').value",
                            "contextId": world["executionContextId"],
                            "returnByValue": True,
                        },
                    )["result"]["value"]
            finally:
                discovery.close_tab("127.0.0.1", chrome, target["id"])

    assert result["verdict"] == "pass"
    assert result["artifacts"] == []
    assert observed == secret
    if evidence_case is not None:
        evidence_case.attach_command_output(
            "frame-type-result",
            ["cdpx", "scenario", "run", "cross-origin-card.yml"],
            json.dumps(result, ensure_ascii=False),
            "",
            0,
        )


@pytest.mark.scenario(
    feature="browser-capture-observability",
    journey="capture-page",
    scenario_id="browser-capture-observability.persist-screenshot-proof",
    proves=["The installed CLI writes valid JPEG and PDF artifacts."],
)
def test_cli_jpeg_and_pdf_artifacts_black_box(cli_page, tmp_path, evidence_case):
    """The CLI's full-page JPEG and PDF captures produce real files of the
    announced format, confined to the supervised session's artifact
    directory rather than the raw requested path."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/long.html")
    jpeg = tmp_path / "black-box-full.jpg"
    pdf = tmp_path / "black-box.pdf"

    shot = cli_json(
        session,
        "screenshot",
        "-o",
        str(jpeg),
        "--format",
        "jpeg",
        "--full-page",
    )
    printed = cli_json(session, "pdf", "-o", str(pdf))
    jpeg_path = Path(shot["path"])
    pdf_path = Path(printed["path"])
    #: the announced size matches the real signed JPEG file, and the raw
    #: path passed via -o is never written: the artifact is relocated under
    #: the session
    assert shot["format"] == "jpeg" and shot["full_page"] is True
    assert shot["bytes"] == jpeg_path.stat().st_size > 1000 and not jpeg.exists()
    assert jpeg_path.read_bytes().startswith(b"\xff\xd8\xff")
    #: same contract for the PDF: non-trivial file, %PDF- signature, session confinement
    assert printed["bytes"] == pdf_path.stat().st_size > 1000 and not pdf.exists()
    assert pdf_path.read_bytes().startswith(b"%PDF-")
    if evidence_case is not None:
        # Binaries: JPEG relocated as type screenshot, PDF as type file — both
        # opaque-restricted (not inlined). The derived JSON makes size, format
        # and observed signatures readable without exposing binary content.
        evidence_case.attach_file(jpeg_path, "jpeg-full-page", "screenshot")
        evidence_case.attach_file(pdf_path, "pdf-print")
        evidence_case.attach_json(
            "observed-binary-artifacts",
            {
                "jpeg": {
                    "format": shot["format"],
                    "full_page": shot["full_page"],
                    "bytes": jpeg_path.stat().st_size,
                    "signature": jpeg_path.read_bytes()[:3].hex(),
                },
                "pdf": {
                    "bytes": pdf_path.stat().st_size,
                    "signature": pdf_path.read_bytes()[:5].decode("ascii"),
                },
            },
        )
    attach_cli_screenshot(evidence_case, session)


@pytest.mark.scenario(
    feature="browser-capture-observability",
    journey="inspect-runtime",
    scenario_id="browser-capture-observability.inspect-runtime-failures",
    proves=["Console follow streams bounded NDJSON from real Chrome."],
)
def test_cli_console_follow_is_bounded_ndjson(cli_page, evidence_case):
    """`console --follow --max N` stops on its own after exactly N NDJSON
    events from a real Chrome, mixing console logs and uncaught
    exceptions."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/console.html")
    proc = run_cli(manifest, path, "console", "--follow", "--max", "4")
    attach_cli_run(evidence_case, "console-follow-max-4", proc)
    #: the bounded follow ends cleanly, with no stray diagnostic
    assert proc.returncode == 0 and proc.stderr == ""
    entries = [json.loads(line) for line in proc.stdout.splitlines()]
    #: each line of the stream is a self-contained JSON object and the --max bound is exact
    assert len(entries) == 4
    #: the stream mixes both event families, with the messages planted by the fixture
    assert {entry["kind"] for entry in entries} == {"console", "exception"}
    assert any("fixture-log" in entry["text"] for entry in entries)
    assert any("fixture-uncaught" in entry["text"] for entry in entries)
    attach_cli_screenshot(evidence_case, session)


@pytest.mark.scenario(
    feature="state-session",
    journey="prepare-session",
    scenario_id="state-session.prepare-repeatable-session",
    proves=["Cookie secrets stay masked and session storage is observable."],
)
def test_cli_cookie_masking_and_session_storage_black_box(cli_page, evidence_case, monkeypatch):
    """Masking sensitive values is the default end to end: cookies and
    sessionStorage come out masked, and a cookie set via the environment
    stays masked even under --show-values."""
    manifest, path, base = cli_page
    session_context = (manifest, path)
    cli_json(session_context, "goto", f"{base}/storage.html")
    secret = "synthetic-e2e-cookie-value"
    monkeypatch.setenv("E2E_COOKIE_VALUE", secret)
    set_result = cli_json(
        session_context,
        "cookies",
        "set",
        "--name",
        "blackBoxCookie",
        "--value-env",
        "E2E_COOKIE_VALUE",
        "--url",
        f"{base}/",
    )
    #: Chrome accepts the cookie whose secret value never transited through argv
    assert set_result["success"] is True

    masked_proc = run_cli(manifest, path, "cookies", "get")
    masked = successful_json(masked_proc)
    #: by default no value comes out: masking is announced, secret absent from the raw stream
    assert masked["values_masked"] is True
    assert secret not in masked_proc.stdout
    assert all(cookie["value"] == "***" for cookie in masked["cookies"])

    shown_proc = run_cli(manifest, path, "cookies", "get", "--show-values")
    shown = successful_json(shown_proc)
    #: even explicit unmasking does not reveal a secret coming from the environment
    assert shown["values_masked"] is False
    assert any(
        cookie["name"] == "blackBoxCookie" and cookie["value"] == "***"
        for cookie in shown["cookies"]
    )
    assert secret not in shown_proc.stdout
    if evidence_case is not None:
        # The masked run is safe (all values "***"): full transcript attached.
        # The --show-values run, on the other hand, reveals cookie values in
        # the clear (fixture values, not environment secrets) — so we do NOT
        # attach its raw transcript. The derived JSON proves the contrast
        # between masked-by-default and --show-values without exposing any value.
        attach_cli_run(evidence_case, "cookies-get-masked", masked_proc)
        evidence_case.attach_json(
            "cookies-masking-contrast",
            {
                "masked_run": {
                    "values_masked": masked["values_masked"],
                    "distinct_values": sorted({cookie["value"] for cookie in masked["cookies"]}),
                },
                "shown_run": {
                    "values_masked": shown["values_masked"],
                    "env_cookie_stays_masked": any(
                        cookie["name"] == "blackBoxCookie" and cookie["value"] == "***"
                        for cookie in shown["cookies"]
                    ),
                    "secret_absent_from_stdout": secret not in shown_proc.stdout,
                },
            },
        )
    session_storage = cli_json(session_context, "storage", "--kind", "session")
    #: sessionStorage applies the same default masking policy
    assert session_storage["entries"] == {"cdpx-session": "***"}
    assert session_storage["values_masked"] is True
    shown_session = cli_json(
        session_context,
        "storage",
        "--kind",
        "session",
        "--show-values",
    )
    #: --show-values returns the innocuous value actually set by the page
    assert shown_session["entries"] == {"cdpx-session": "yes"}
    #: cleanup brings the cookie context back to a verifiably clean state
    assert cli_json(session_context, "cookies", "clear")["cleared"] is True
    assert cli_json(session_context, "cookies", "get")["count"] == 0
    attach_cli_screenshot(evidence_case, session_context)


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="replay-flow",
    scenario_id="orchestration-control.orchestrate-replay-and-emulation",
    proves=["Network and CPU presets wrap a real composed navigation."],
)
def test_cli_slow_3g_and_cpu_emulation_black_box(cli_page, evidence_case):
    """The composed form `emulate <preset> -- goto` genuinely applies the
    network and CPU presets around a navigation, and faithfully reports the
    result of the delegated action."""
    manifest, path, base = cli_page
    session = (manifest, path)
    slow = cli_json(session, "emulate", "slow-3g", "--", "goto", f"{base}/index.html")
    #: the slow-3g preset is applied and the measured latency shows a real network slowdown
    assert slow["applied"] is True and slow["action"]["result"]["ok"] is True
    assert slow["action"]["result"]["elapsed_ms"] >= 200

    cpu = cli_json(session, "emulate", "cpu-4x", "--", "goto", f"{base}/index.html")
    #: the CPU preset also applies and the report identifies the composed action executed
    assert cpu["applied"] is True and cpu["action"]["result"]["ok"] is True
    assert cpu["action"]["argv"][0] == "goto"
    attach_cli_screenshot(evidence_case, session)


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="run-quality-gate",
    scenario_id="harness-proof-cockpit.run-local-quality-gate",
    proves=["The CLI enforces stdout, stderr, and exit-code contracts end to end."],
)
def test_cli_stdout_stderr_and_exit_contract(cli_page, evidence_case):
    """The CLI contract (stdout = a single JSON object, stderr =
    diagnostics, exit 0/1/2) holds against a real Chrome for success,
    runtime error, and usage error."""
    manifest, path, base = cli_page
    session = (manifest, path)
    success = run_cli(manifest, path, "goto", f"{base}/form.html")
    attach_cli_run(evidence_case, "exit-0-success", success)
    #: success only uses stdout, with a single parsable JSON object
    assert success.returncode == 0 and success.stderr == ""
    assert json.loads(success.stdout)["ok"] is True

    runtime_error = run_cli(manifest, path, "click", "#missing")
    attach_cli_run(evidence_case, "exit-1-runtime-error", runtime_error)
    #: a missing selector is a runtime error: code 1, diagnostic outside stdout
    assert runtime_error.returncode == 1 and runtime_error.stdout == ""
    assert "selector not found" in runtime_error.stderr

    usage_error = run_cli(manifest, path, "goto")
    attach_cli_run(evidence_case, "exit-2-usage-error", usage_error)
    #: a malformed invocation stands out with code 2, reserved for usage errors
    assert usage_error.returncode == 2 and usage_error.stdout == ""
    assert "the following arguments are required: url" in usage_error.stderr
    attach_cli_screenshot(evidence_case, session)


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.publish-feature-proof",
    proves=["The offline Docs route renders the real session Mermaid diagrams."],
)
def test_proof_cockpit_renders_offline_docs_and_mermaid(page, tmp_path, evidence_case):
    """The shareable proof renders its Docs route entirely offline in a real
    Chrome: the session lifecycle Mermaid diagrams become SVGs with no
    external script and no network request."""
    client, _base = page
    summary = {
        "ok": True,
        "generated_at": "2026-07-15T00:00:00+00:00",
        "git": {"branch": "e2e", "sha": "test"},
        "feature_inventory": {"features": [], "totals": {}},
        "documentation": proof.build_documentation_catalog(),
        "totals": {},
        "scenario_totals": {},
    }
    proof_dir = tmp_path / ".proof"
    report = proof_dir / "proof-report.html"
    proof._write_private_text(report, proof.render_html(summary))
    staging = proof.build_shareable_proof(
        proof_dir,
        canaries=["never-present"],
        pre_redacted_paths={"proof-report.html"},
    )

    target = (
        staging / ".proof" / "proof-report.html"
    ).as_uri() + "#/docs/view/docs/SESSION-LIFECYCLE.md"
    #: the shareable version opens over file:// with no server at all
    assert nav.navigate(client, target)["ok"] is True
    nav.wait_for(client, ".panel.doc", timeout=20)
    runtime_state = js.evaluate(
        client,
        "({runtime: typeof window.mermaid, "
        "sources: document.querySelectorAll('pre.mermaid').length, title: document.title, "
        "app: document.querySelector('#app')?.textContent.slice(0, 80)})",
    )
    #: the Mermaid runtime is embedded in the page itself, not loaded from a CDN
    assert runtime_state["runtime"] == "object", runtime_state
    nav.wait_for(client, ".panel.doc .mermaid svg, .mermaid-error", timeout=20)
    mermaid_state = js.evaluate(
        client,
        "({"
        "svg: document.querySelectorAll('.panel.doc .mermaid svg').length,"
        "sources: document.querySelectorAll('.panel.doc pre.mermaid').length,"
        "errors: Array.from(document.querySelectorAll('.mermaid-error'), node => node.textContent),"
        "runtime: typeof window.mermaid"
        "})",
    )
    #: all four source diagrams are rendered to SVG with no parsing error
    assert mermaid_state == {"svg": 4, "sources": 4, "errors": [], "runtime": "object"}
    #: hermeticity proven: no external script declared, no network resource loaded
    external_scripts = js.evaluate(client, "document.querySelectorAll('script[src]').length")
    network_resources = js.evaluate(client, "performance.getEntriesByType('resource').length")
    assert external_scripts == 0
    assert network_resources == 0
    if evidence_case is not None:
        # Documented offline rendering: the Mermaid state (4 sources -> 4 SVG,
        # 0 error) and the hermeticity probes (no script[src], no network
        # resource) prove that the shareable Docs route holds on file:// alone.
        evidence_case.attach_json(
            "mermaid-offline-rendering",
            {
                "mermaid": mermaid_state,
                "hermeticity": {
                    "external_scripts": external_scripts,
                    "network_resources": network_resources,
                },
            },
        )

    js.evaluate(
        client,
        "location.hash = '#/docs/view/docs/features/state-session.md'",
    )
    nav.wait_for(client, ".panel.doc #intent")
    #: hash navigation to a feature sheet works and the offline menu references it
    assert "Session state and controls" in js.evaluate(
        client,
        "document.querySelector('#docsNav').innerText",
    )


# === Proof cockpit: behavioral coverage of the SPA ===
# A shareable report is generated ONCE per module (rendering ~4 MB) from a
# rich synthetic summary, then each test probes a view or a modal viewer via
# CDP. Everything goes through the cdpx.proof facade (render_html,
# build_shareable_proof): these tests are the behavioral safety net for the
# the published behavior of proof.py.

COCKPIT_FEATURE = "demo-checkout"
COCKPIT_JOURNEY = "buy-item"
COCKPIT_PASS_NODEID = "tests/e2e/demo_checkout.py::test_pay_success"
COCKPIT_FAIL_NODEID = "tests/e2e/demo_checkout.py::test_pay_declined"
COCKPIT_EVIDENCE_PREFIX = ".proof/evidence/artifacts/e2e/demo-checkout"


def _demo_cast() -> str:
    lines = [
        json.dumps({"version": 2, "width": 40, "height": 10}),
        json.dumps([0.2, "o", "$ cdpx tabs list\r\n"]),
        json.dumps([0.6, "o", '{"count": 1}\r\n']),
    ]
    return "\n".join(lines) + "\n"


def _artifact_bodies(screenshot_path: Path) -> dict[str, dict]:
    """One demo body per type of the closed taxonomy.

    Inlinable types (_INLINE_TYPES from proof.py) carry inline_content —
    an attach that fell back to the opaque `file` type would be invisible in
    the modal; screenshot points to a real PNG, video/file assume the
    download fallback.
    """

    console_payload = json.dumps(
        {
            "entries": [
                {"kind": "console", "type": "log", "text": "fixture-log ready"},
                {"kind": "console", "type": "warning", "text": "deprecated API"},
                {"kind": "exception", "type": "error", "text": "fixture-uncaught boom"},
            ]
        }
    )
    network_payload = json.dumps(
        {
            "summary": {"total": 2, "errors_4xx_5xx": 1, "failed": 0, "bytes": 640},
            "requests": [
                {
                    "method": "GET",
                    "url": "http://demo.test/api/json",
                    "status": 200,
                    "resourceType": "xhr",
                    "encodedBytes": 512,
                },
                {
                    "method": "GET",
                    "url": "http://demo.test/api/status/500",
                    "status": 500,
                    "resourceType": "xhr",
                    "encodedBytes": 128,
                },
            ],
        }
    )
    return {
        "asciinema": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/session.cast",
            "inline_content": _demo_cast(),
        },
        "command": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/goto.txt",
            "inline_content": (
                '$ cdpx goto http://demo.test/\n--- stdout ---\n{"ok": true}\n'
                "--- stderr ---\n\n--- exit_code: 0 ---\n"
            ),
            "meta": {
                "argv": ["cdpx", "goto", "http://demo.test/"],
                "exit_code": 0,
                "duration_s": 0.42,
            },
        },
        "console": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/console.json",
            "inline_content": console_payload,
        },
        "file": {"path": f"{COCKPIT_EVIDENCE_PREFIX}/dump.bin", "inline_skipped": "unreadable"},
        "json": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/verdict.json",
            "inline_content": json.dumps({"verdict": "pass", "steps": [1, 2, 3]}),
        },
        "log-excerpt": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/excerpt.txt",
            "inline_content": "healthy line\nERROR payment declined\nnext line",
            "meta": {"source": ".proof/app.log", "pattern": "ERROR", "matched_lines": [2]},
        },
        "logs": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/run.log",
            "inline_content": "line one\nline two\nline three",
        },
        "network": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/network.json",
            "inline_content": network_payload,
        },
        "profiler": {
            "path": f"{COCKPIT_EVIDENCE_PREFIX}/profiler.json",
            "inline_content": json.dumps(
                {"profiler_status": 200, "token_present": True, "panels": {"db": {"queries": 6}}}
            ),
        },
        "screenshot": {"path": str(screenshot_path), "bytes": screenshot_path.stat().st_size},
        "video": {"path": f"{COCKPIT_EVIDENCE_PREFIX}/replay.webm", "inline_skipped": "size"},
    }


def _taxonomy_artifacts(screenshot_path: Path) -> list[dict]:
    bodies = _artifact_bodies(screenshot_path)
    artifacts = []
    # Iteration over the real taxonomy: a type added to ARTIFACT_TYPES with no
    # demo body here raises KeyError — the new type must receive its
    # synthetic proof AND its viewer, never a silent omission.
    for index, artifact_type in enumerate(sorted(ARTIFACT_TYPES)):
        body = bodies[artifact_type]
        artifacts.append(
            {
                "type": artifact_type,
                "label": f"demo-{artifact_type}",
                "bytes": len(body.get("inline_content", "")) or 512,
                "created_at": f"2026-07-15T00:00:{index + 1:02d}+00:00",
                **body,
            }
        )
    return artifacts


def _cockpit_run(
    nodeid: str,
    short_id: str,
    status: str,
    artifacts: list[dict],
    *,
    intent: str,
    assertions: list[dict],
    message: str = "",
    failed_line: int = 0,
) -> dict:
    return {
        "nodeid": nodeid,
        "suite": "e2e",
        "status": status,
        "feature": COCKPIT_FEATURE,
        "journey": COCKPIT_JOURNEY,
        "scenario": short_id,
        "scenario_id": f"{COCKPIT_FEATURE}.{short_id}",
        "started_at": "2026-07-15T00:00:00+00:00",
        "duration_s": 1.2,
        "intent": intent,
        "assertions": assertions,
        "failed_line": failed_line,
        "message": message,
        "artifacts": artifacts,
    }


def _proofs_for(run: dict) -> list[dict]:
    return [
        {
            "scenario": run["nodeid"],
            "scenario_id": run["scenario_id"],
            "type": artifact["type"],
            "label": artifact["label"],
            "path": artifact["path"],
        }
        for artifact in run["artifacts"]
    ]


def _scenario_node(short_id: str, title: str, texts: dict[str, str], run: dict) -> dict:
    return {
        "id": short_id,
        "scenario_id": f"{COCKPIT_FEATURE}.{short_id}",
        "journey": COCKPIT_JOURNEY,
        "title": title,
        "tests": [run["nodeid"]],
        "expected_proofs": ["junit"],
        "matched_tests": [run["nodeid"]],
        "matched_scenarios": [run],
        "proofs": _proofs_for(run),
        "gaps": [],
        **texts,
    }


def _cockpit_summary(screenshot_path: Path) -> dict:
    help_proc = subprocess.run(
        [sys.executable, "-m", "cdpx.cli", "--help"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    help_commands = proof.parse_help_commands(help_proc.stdout)
    run_pass = _cockpit_run(
        COCKPIT_PASS_NODEID,
        "pay-success",
        "passed",
        _taxonomy_artifacts(screenshot_path),
        intent="The customer settles their cart and receives proof of purchase.",
        assertions=[
            {
                "line": 12,
                "end_line": 12,
                "text": "the cart is charged the correct amount",
                "code_excerpt": "assert total == 42",
                "kind": "assert",
                "status": "",
            },
            {
                "line": 15,
                "end_line": 15,
                "text": "the receipt is issued to the customer",
                "code_excerpt": "assert receipt.sent",
                "kind": "assert",
                "status": "",
            },
        ],
    )
    run_fail = _cockpit_run(
        COCKPIT_FAIL_NODEID,
        "pay-declined",
        "failed",
        [
            {
                "type": "screenshot",
                "label": "payment-failure",
                "path": str(screenshot_path),
                "bytes": screenshot_path.stat().st_size,
                "created_at": "2026-07-15T00:00:02+00:00",
            }
        ],
        intent="A declined payment must stay a visible failure, never a false green.",
        assertions=[
            {
                "line": 30,
                "end_line": 30,
                "text": "the order is created",
                "code_excerpt": "assert order.id",
                "kind": "assert",
                "status": "",
            },
            {
                "line": 34,
                "end_line": 34,
                "text": "the payment is accepted",
                "code_excerpt": "assert paid",
                "kind": "assert",
                "status": "failed",
            },
        ],
        message="AssertionError: payment declined",
        failed_line=34,
    )
    node_pass = _scenario_node(
        "pay-success",
        "Pay successfully",
        {
            "ui_text": "The customer settles their cart.",
            "report_text": "This scenario proves the nominal payment.",
            "given": "A cart ready to be settled.",
            "when": "The customer confirms the payment.",
            "then": "The receipt is issued.",
        },
        run_pass,
    )
    node_fail = _scenario_node(
        "pay-declined",
        "Payment declined",
        {
            "ui_text": "A declined payment is reported to the customer.",
            "report_text": "This scenario proves the visibility of payment declines.",
            "given": "A card declined by the bank.",
            "when": "The customer attempts to pay.",
            "then": "The decline is explained with no receipt issued.",
        },
        run_fail,
    )
    journey = {
        "id": COCKPIT_JOURNEY,
        "title": "Buy an item",
        "entrypoint": "cdpx goto",
        "scenarios": [node_pass, node_fail],
        "matched_tests": [COCKPIT_PASS_NODEID, COCKPIT_FAIL_NODEID],
        "matched_scenarios": [run_pass, run_fail],
        "proofs": _proofs_for(run_pass) + _proofs_for(run_fail),
        "gaps": [],
    }
    feature = {
        "id": COCKPIT_FEATURE,
        "title": "Demo checkout",
        "status": "active",
        "summary": "Synthetic checkout flow built to exercise the cockpit.",
        "entrypoints": ["cdpx goto"],
        "path_globs": [],
        "test_globs": [],
        "docs": [],
        "journeys": [journey],
        "scenarios": [node_pass, node_fail],
        "expected_proofs": ["junit"],
        "source": "docs/features/demo-checkout.md",
        "sections": [],
        "doc_html": ("<h2>Usage</h2><p>Demo documentation for the checkout flow.</p>"),
        "matched_entrypoints": [],
        "matched_paths": [],
        "matched_tests": [COCKPIT_PASS_NODEID, COCKPIT_FAIL_NODEID],
        "matched_scenarios": [run_pass, run_fail],
        "proofs": _proofs_for(run_pass) + _proofs_for(run_fail),
        "changed_paths": [],
        "gaps": [],
    }
    entrypoints = [
        {
            "id": f"cdpx {command['name']}",
            "type": "cli",
            "source": "src/cdpx/cli.py",
            "label": command.get("help", ""),
        }
        for command in help_commands
    ]
    cast_text = _demo_cast()
    return {
        "ok": False,
        "generated_at": "2026-07-15T00:00:00+00:00",
        "git": {"branch": "e2e-cockpit", "sha": "0000000", "changed_files": []},
        "environment": {"python": "3.12", "platform": "e2e-fixture", "chrome_or_chromium": True},
        "cli_help": ".proof/cdpx-help.txt",
        "totals": {"tests": 13, "passed": 12, "skipped": 0, "failed": 1, "unavailable": 0},
        "scenario_totals": {
            "scenarios": 2,
            "unit": 0,
            "integration": 0,
            "e2e": 2,
            "symfony": 0,
            "screenshots": 2,
            "missing_e2e_captures": [],
        },
        "scenario_evidence": {
            "suites": {"unit": [], "integration": [], "e2e": [run_pass, run_fail], "symfony": []},
            "files": [],
            "totals": {
                "scenarios": 2,
                "unit": 0,
                "integration": 0,
                "e2e": 2,
                "symfony": 0,
                "screenshots": 2,
                "missing_e2e_captures": [],
            },
        },
        "feature_inventory": {
            "features": [feature],
            "entrypoints": entrypoints,
            "feature_by_entrypoint": {"cdpx goto": COCKPIT_FEATURE},
            "totals": {
                "features": 1,
                "entrypoints": len(entrypoints),
                "mapped_entrypoints": 1,
                "scenarios": 2,
                "documented_scenarios": 2,
                "warnings": 1,
                "violations": 1,
            },
            "violations": ["scenario unmapped: tests/e2e/demo_checkout.py::test_flaky"],
            "warnings": ["source path unmapped: src/demo/extra.py"],
            "docs_dir": "docs/features",
        },
        "documentation": {"documents": [], "tree": {}},
        "commands": [
            {
                "id": "ruff-check",
                "label": "Ruff lint",
                "argv": ["ruff", "check", "src", "tests"],
                "log": ".proof/ruff-check.log",
                "exit_code": 0,
                "duration_s": 2.5,
                "status": "ok",
                "log_tail": "All checks passed!",
            },
            {
                "id": "unit",
                "label": "Unit pytest",
                "argv": ["pytest", "tests"],
                "log": ".proof/make-check-pytest.log",
                "exit_code": 0,
                "duration_s": 30.0,
                "status": "ok",
                "log_tail": "430 passed",
            },
            {
                "id": "e2e",
                "label": "Pytest E2E Chrome",
                "argv": ["pytest", "tests/e2e"],
                "log": ".proof/e2e-chrome.log",
                "exit_code": 1,
                "duration_s": 61.4,
                "status": "failed",
                "log_tail": f"FAILED {COCKPIT_FAIL_NODEID}",
            },
        ],
        "junit": {
            "unit": {
                "path": ".proof/unit-junit.xml",
                "exists": True,
                "tests": 10,
                "passed": 10,
                "failures": 0,
                "errors": 0,
                "skipped": 0,
                "time_s": 3.2,
                "parse_error": None,
                "cases": [],
                "focus": [
                    {
                        "classname": "tests.test_cli",
                        "name": "test_pretty",
                        "time_s": 0.5,
                        "status": "passed",
                        "message": "",
                    }
                ],
            },
            "e2e": {
                "path": ".proof/e2e-junit.xml",
                "exists": True,
                "tests": 2,
                "passed": 1,
                "failures": 1,
                "errors": 0,
                "skipped": 0,
                "time_s": 61.0,
                "parse_error": None,
                "cases": [],
                "focus": [
                    {
                        "classname": "tests.e2e.demo_checkout",
                        "name": "test_pay_declined",
                        "time_s": 1.4,
                        "status": "failed",
                        "message": "AssertionError",
                    }
                ],
            },
            "symfony": {
                "path": ".proof/symfony-e2e-junit.xml",
                "exists": True,
                "tests": 1,
                "passed": 1,
                "failures": 0,
                "errors": 0,
                "skipped": 0,
                "time_s": 12.0,
                "parse_error": None,
                "cases": [],
                "focus": [],
            },
        },
        "casts": [
            {
                "id": "cdpx-help",
                "status": "generated",
                "path": ".proof/cdpx-help.cast",
                "bytes": len(cast_text),
            }
        ],
        "evidence_catalog": [
            {
                "type": "asciinema",
                "name": "cdpx-help",
                "path": ".proof/cdpx-help.cast",
                "status": "generated",
                "roi": "Terminal replay of the demo.",
                "inline_content": cast_text,
            },
            {
                "type": "screenshot",
                "name": "Capture UI",
                "path": "",
                "status": "not-needed",
                "roi": "Not generated automatically.",
            },
        ],
        "project": {
            "name": "cdpx",
            "version": "0.0-e2e",
            "mission": ("Chrome DevTools Protocol primitives CLI for the demo proof."),
            "cli_command_count": len(help_commands),
            "cli_commands": [command["name"] for command in help_commands],
            "docs": ["README.md", "HARNESS.md"],
            "fixtures": ["tests/fixtures/index.html"],
        },
        "validation_matrix": [{"capability": "Session and security", "proof": "Policy proofs"}],
        "coverage_groups": [
            {"suite": "e2e", "module": "demo_checkout", "tests": 2, "failed": 1, "skipped": 0}
        ],
        "risks": [
            {
                "risk": "Chrome required.",
                "mitigation": "./dev proof fails without a browser.",
                "rollback": "Install Chrome then retry.",
            }
        ],
        "unknowns": [
            {
                "item": "External network",
                "why": "Loopback fixtures only.",
                "how_to_verify": "Inspect the network logs.",
            }
        ],
        "proof_failures": ["command failed: Pytest E2E Chrome (.proof/e2e-chrome.log)"],
    }


@pytest.fixture(scope="module")
def cockpit_report(tmp_path_factory):
    """Shareable proof report generated once for the whole module: the HTML
    rendering (~4 MB, Mermaid + xterm bundles included) is too costly to
    rebuild for every SPA test."""
    root = tmp_path_factory.mktemp("cdpx-cockpit")
    screenshot = root / "demo-capture.png"
    screenshot.write_bytes((Path(__file__).parents[1] / "fixtures" / "pixel.png").read_bytes())
    summary = _cockpit_summary(screenshot)
    proof_dir = root / ".proof"
    proof._write_private_text(proof_dir / "proof-report.html", proof.render_html(summary))
    staging = proof.build_shareable_proof(
        proof_dir,
        canaries=["never-present"],
        pre_redacted_paths={"proof-report.html"},
    )
    return (staging / ".proof" / "proof-report.html").as_uri()


def _js_ready(client: CDPClient, expression: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if js.evaluate(client, expression) is True:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"cockpit never ready: {expression}")
        time.sleep(0.05)


def _click(client: CDPClient, selector: str) -> None:
    clicked = js.evaluate(
        client,
        "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
        " if (!el) return false; el.click(); return true; })()",
    )
    assert clicked is True, f"element not found on click: {selector}"


def _open_cockpit(client: CDPClient, report_url: str, route: str, ready: str) -> None:
    assert nav.navigate(client, f"{report_url}#{route}")["ok"] is True
    _js_ready(client, ready)


def _goto_route(client: CDPClient, route: str, ready: str) -> None:
    js.evaluate(client, "location.hash = " + json.dumps("#" + route))
    _js_ready(client, ready)


def _open_artifact_modal(client: CDPClient, artifact_type: str) -> None:
    selector = (
        "#app .timeline-row .shot"
        if artifact_type == "screenshot"
        else f'#app .timeline-row .chip[title="{artifact_type}"]'
    )
    _click(client, selector)
    state = js.evaluate(
        client,
        "({hidden: document.getElementById('artifact-modal').hidden,"
        " type: document.querySelector('.modal-type').textContent})",
    )
    assert state == {"hidden": False, "type": artifact_type}, state


def _close_modal(client: CDPClient) -> None:
    inputs.press_key(client, "Escape")
    assert js.evaluate(client, "document.getElementById('artifact-modal').hidden") is True


def _expand_test_card(client: CDPClient) -> None:
    """Expand the test card the way a reader would.

    A passed test's card is a <details> collapsed by default: its content
    responds to programmatic click() but is not focusable while the card is
    closed — a real user must open it to reach the chips.
    """

    expanded = js.evaluate(
        client,
        "(() => { const card = document.querySelector('#app .test-card');"
        " if (!card) return false; card.open = true; return card.open; })()",
    )
    assert expanded is True


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.navigate-cockpit-views",
    proves=["The cockpit SPA drills down from features to journeys, scenarios and test cards."],
)
def test_cockpit_features_view_drills_down_to_scenario(page, cockpit_report, evidence_case):
    """The cockpit home renders verdict and metrics, then the Features ->
    sheet -> journey -> scenario drill-down lands on the test card with
    breadcrumb, status pills, BDD block and annotated timeline."""
    client, _base = page
    _open_cockpit(client, cockpit_report, "/features", "!!document.querySelector('#app .metrics')")

    home = js.evaluate(
        client,
        "({verdict: document.querySelector('.metrics .metric strong').textContent,"
        " tests: document.querySelectorAll('.metrics .metric strong')[1].textContent,"
        " cards: document.querySelectorAll('#app .grid .card').length,"
        " cardPill: document.querySelector('#app .grid .card .pill').textContent,"
        " sideEntry: document.querySelector("
        "'#featureNav a[data-feature-id=\"demo-checkout\"]').textContent})",
    )
    #: the home announces the red verdict and the run's test count, and the
    #: synthetic feature appears as a card as well as in the sidebar
    assert home["verdict"] == "FAILED"
    assert home["tests"] == "12/13"
    assert home["cards"] == 1 and home["cardPill"] == "failed"
    assert "Demo checkout" in home["sideEntry"]
    assert "1 journeys" in home["sideEntry"]

    _click(client, '#app .grid .card h2 a[href="#/features/demo-checkout"]')
    _js_ready(client, "document.querySelector('#app h1')?.textContent === 'Demo checkout'")
    feature_view = js.evaluate(
        client,
        "({crumbs: document.querySelector('#app .crumbs').textContent,"
        " pill: document.querySelector('#app .meta .pill').textContent,"
        " doc: document.querySelector('#app .panel.doc').textContent,"
        " journeyLink: !!document.querySelector("
        "'#app a[href=\"#/features/demo-checkout/journeys/buy-item\"]')})",
    )
    #: the feature sheet carries its breadcrumb, its failure pill, its
    #: rendered user doc and the link to its journey
    assert "Features" in feature_view["crumbs"]
    assert feature_view["pill"] == "failed"
    assert "Demo documentation" in feature_view["doc"]
    assert feature_view["journeyLink"] is True

    _click(client, '#app a[href="#/features/demo-checkout/journeys/buy-item"]')
    _js_ready(client, "document.querySelector('#app h1')?.textContent === 'Buy an item'")
    journey_view = js.evaluate(
        client,
        "({entrypoint: document.querySelector('#app p code').textContent,"
        " rows: document.querySelectorAll('#app .scenario-list .scenario-row').length,"
        " pills: Array.from("
        "document.querySelectorAll('#app .scenario-row .pill'), n => n.textContent)})",
    )
    #: the journey lists its two documented scenarios with their own verdict
    assert journey_view["entrypoint"] == "cdpx goto"
    assert journey_view["rows"] == 2
    assert journey_view["pills"] == ["ok", "failed"]

    _click(client, '#app a[href="#/features/demo-checkout/scenarios/pay-success"]')
    _js_ready(client, "document.querySelector('#app h1')?.textContent === 'Pay successfully'")
    scenario_view = js.evaluate(
        client,
        "({crumbLinks: document.querySelectorAll('#app .crumbs a').length,"
        " bdd: Array.from(document.querySelectorAll('#app .bdd h3'), n => n.textContent),"
        " given: document.querySelector('#app .bdd div p').textContent,"
        " cardPill: document.querySelector('#app .test-card summary .pill').textContent,"
        " nodeid: document.querySelector('#app .test-card summary code').textContent,"
        " intent: document.querySelector('#app .test-intent').textContent,"
        " okMarks: document.querySelectorAll('#app .assertion-row.assertion-ok').length,"
        " timeline: document.querySelectorAll('#app .timeline-row').length})",
    )
    #: the scenario sheet traces back to the test: full breadcrumb,
    #: documented Given/When/Then block, passed test card with intent
    assert scenario_view["crumbLinks"] == 3
    assert scenario_view["bdd"] == ["Given", "When", "Then"]
    assert scenario_view["given"] == "A cart ready to be settled."
    assert scenario_view["cardPill"] == "passed"
    assert scenario_view["nodeid"] == COCKPIT_PASS_NODEID
    assert "settles their cart" in scenario_view["intent"]
    #: the annotated timeline paints both assertions of the passed test in
    #: green and the timeline exposes one artifact per taxonomy type
    assert scenario_view["okMarks"] == 2
    assert scenario_view["timeline"] == len(ARTIFACT_TYPES)
    if evidence_case is not None:
        evidence_case.attach_json(
            "cockpit-drilldown",
            {
                "home": home,
                "feature": feature_view,
                "journey": journey_view,
                "scenario": scenario_view,
            },
        )


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.navigate-cockpit-views",
    proves=["A red run surfaces read-first failures and a dedicated gaps view."],
)
def test_cockpit_read_first_and_gaps_surface_failures(page, cockpit_report, evidence_case):
    """On a red run, the home opens with "Read first" (proof failures and
    failed tests whose link leads to their scenario sheet), the top bar
    counts the gaps, and the #/gaps route details violations, warnings and
    proof failures."""
    client, _base = page
    _open_cockpit(
        client, cockpit_report, "/features", "!!document.querySelector('#app .read-first')"
    )

    read_first = js.evaluate(
        client,
        "({heading: document.querySelector('.read-first h2').textContent,"
        " items: Array.from("
        "document.querySelectorAll('.read-first li'), n => n.textContent.trim()),"
        " failedPill: document.querySelector('.read-first li .pill.failed')?.textContent,"
        " failedHref: document.querySelector('.read-first li a')?.getAttribute('href'),"
        " gapsSup: document.querySelector('[data-route=\"/gaps\"] sup')?.textContent,"
        " gapsSupBad: !!document.querySelector('[data-route=\"/gaps\"] sup.sup-bad'),"
        " runSup: document.querySelector('[data-route=\"/run\"] sup.sup-bad')?.textContent})",
    )
    #: the "Read first" panel names the failed command AND the failed test,
    #: with its status pill
    assert read_first["heading"] == "Read first"
    assert any("command failed: Pytest E2E Chrome" in item for item in read_first["items"])
    assert any(COCKPIT_FAIL_NODEID in item for item in read_first["items"])
    assert read_first["failedPill"] == "failed"
    #: the top bar aggregates the gaps (1 violation + 1 warning + 1 proof
    #: failure) and the number of failed tests on the Run link
    assert read_first["gapsSup"] == "3" and read_first["gapsSupBad"] is True
    assert read_first["runSup"] == "1"

    _click(client, ".read-first li a")
    _js_ready(client, "document.querySelector('#app h1')?.textContent === 'Payment declined'")
    failed_scenario = js.evaluate(
        client,
        "({title: document.querySelector('#app h1').textContent,"
        " crumbs: document.querySelector('#app .crumbs').textContent})",
    )
    #: the failed test's link lands on its scenario sheet (and not on the
    #: "View not found" fallback): declined scenario's title and full breadcrumb
    assert failed_scenario["title"] == "Payment declined"
    assert "Demo checkout" in failed_scenario["crumbs"]
    assert "Buy an item" in failed_scenario["crumbs"]

    _goto_route(
        client, "/gaps", "document.querySelector('#app h1')?.textContent === 'Gaps and violations'"
    )
    gaps = js.evaluate(
        client,
        "({panels: Array.from(document.querySelectorAll('#app .panel h2'), n => n.textContent),"
        " violations: document.querySelectorAll('#app .panel')[0].textContent,"
        " warnings: document.querySelectorAll('#app .panel')[1].textContent,"
        " failures: document.querySelectorAll('#app .panel')[2].textContent})",
    )
    #: the Gaps view separates inventory violations, warnings and proof
    #: failures, each rendering its exact textual diagnostic
    assert gaps["panels"] == ["Violations", "Warnings", "Proof failures"]
    assert "scenario unmapped" in gaps["violations"]
    assert "source path unmapped" in gaps["warnings"]
    assert "command failed: Pytest E2E Chrome" in gaps["failures"]
    if evidence_case is not None:
        evidence_case.attach_json(
            "read-first-and-gaps",
            {"read_first": read_first, "failed_scenario": failed_scenario, "gaps": gaps},
        )


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.inspect-artifact-viewers",
    proves=["Every inlined textual artifact type opens in its dedicated modal viewer."],
)
def test_modal_renders_every_textual_viewer(page, cockpit_report, evidence_case):
    """Every inlined textual proof opens in its dedicated viewer: console
    filterable by level, network table, JSON tree, profiler, numbered logs,
    highlighted log excerpt and command transcript."""
    client, _base = page
    _open_cockpit(
        client,
        cockpit_report,
        "/features/demo-checkout/scenarios/pay-success",
        "!!document.querySelector('#app .artifact-timeline')",
    )
    _expand_test_card(client)

    chips = js.evaluate(
        client,
        "({total: document.querySelectorAll('#app .timeline-row a').length,"
        " openable: document.querySelectorAll('#app .timeline-row [data-modal-group]').length})",
    )
    #: every type of the closed taxonomy produces a chip able to
    #: open the modal — a type added without a viewer would break this count
    assert chips == {"total": len(ARTIFACT_TYPES), "openable": len(ARTIFACT_TYPES)}

    _open_artifact_modal(client, "console")
    console_view = js.evaluate(
        client,
        "({filters: Array.from("
        "document.querySelectorAll('.modal-content .console-filter'), n => n.textContent.trim()),"
        " lines: document.querySelectorAll('.modal-content .console-line').length})",
    )
    #: the console counts its messages by level and renders each line
    assert console_view["filters"] == ["error (1)", "warn (1)", "log (1)"]
    assert console_view["lines"] == 3
    _click(client, '.modal-content [data-console-level="log"]')
    #: unchecking a level hides exactly the lines of that level
    assert (
        js.evaluate(
            client, "document.querySelectorAll('.modal-content .console-line[hidden]').length"
        )
        == 1
    )
    _close_modal(client)

    _open_artifact_modal(client, "network")
    network_view = js.evaluate(
        client,
        "({summary: document.querySelector('.modal-content .viewer-summary').textContent,"
        " rows: document.querySelectorAll('.modal-content tbody tr').length,"
        " bad: document.querySelectorAll('.modal-content .net-status.net-bad').length,"
        " ok: document.querySelectorAll('.modal-content .net-status.net-ok').length})",
    )
    #: the network table renders the aggregated summary and colors the HTTP statuses
    assert "2 requests" in network_view["summary"]
    assert "1 4xx/5xx errors" in network_view["summary"]
    assert network_view["rows"] == 2
    assert network_view["bad"] == 1 and network_view["ok"] == 1
    _close_modal(client)

    _open_artifact_modal(client, "json")
    json_view = js.evaluate(
        client,
        "({nodes: document.querySelectorAll("
        "'.modal-content .json-view details.json-node').length,"
        " keys: Array.from("
        "document.querySelectorAll('.modal-content .json-key'), n => n.textContent)})",
    )
    #: JSON is rendered as a collapsible tree, with visible keys
    assert json_view["nodes"] >= 2
    assert "verdict" in json_view["keys"] and "steps" in json_view["keys"]
    _close_modal(client)

    _open_artifact_modal(client, "profiler")
    profiler_view = js.evaluate(
        client,
        "({chips: document.querySelectorAll('.modal-content .viewer-summary .chip').length,"
        " tree: !!document.querySelector('.modal-content .json-view')})",
    )
    #: the profiler summarizes its scalars as chips and keeps the full JSON tree
    assert profiler_view["chips"] == 2 and profiler_view["tree"] is True
    _close_modal(client)

    _open_artifact_modal(client, "logs")
    logs_view = js.evaluate(
        client,
        "({lines: document.querySelectorAll('.modal-content .log-view .log-line').length,"
        " numbered: document.querySelectorAll('.modal-content .log-num').length})",
    )
    #: full logs are numbered line by line
    assert logs_view == {"lines": 3, "numbered": 3}
    _close_modal(client)

    _open_artifact_modal(client, "log-excerpt")
    excerpt_view = js.evaluate(
        client,
        "({banner: document.querySelector('.modal-content .viewer-summary').textContent,"
        " hits: document.querySelectorAll('.modal-content .log-hit').length,"
        " numbered: document.querySelectorAll('.modal-content .log-num').length})",
    )
    #: the excerpt shows source and pattern ("motif"), highlights the
    #: matching line and does not number (the original file's line numbers
    #: are lost)
    assert "source" in excerpt_view["banner"] and "pattern" in excerpt_view["banner"]
    assert excerpt_view["hits"] == 1 and excerpt_view["numbered"] == 0
    _close_modal(client)

    _open_artifact_modal(client, "command")
    command_view = js.evaluate(
        client,
        "({exit: document.querySelector('.modal-content .command-head .pill').textContent,"
        " argv: document.querySelector('.modal-content .command-head code').textContent,"
        " stdout: document.querySelector('.modal-content .stream-out pre').textContent,"
        " stderr: document.querySelector('.modal-content .stream-err pre').textContent})",
    )
    #: the command transcript separates stdout/stderr, recalls the exact
    #: argv and the exit code as a pill
    assert command_view["exit"] == "exit 0"
    assert command_view["argv"] == "$ cdpx goto http://demo.test/"
    assert '{"ok": true}' in command_view["stdout"]
    assert command_view["stderr"] == "(empty)"
    _close_modal(client)
    if evidence_case is not None:
        evidence_case.attach_json(
            "textual-viewers",
            {
                "chips": chips,
                "console": console_view,
                "network": network_view,
                "json": json_view,
                "profiler": profiler_view,
                "logs": logs_view,
                "log_excerpt": excerpt_view,
                "command": command_view,
            },
        )


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.inspect-artifact-viewers",
    proves=["Media artifacts get zoom, download fallback and an embedded xterm cast player."],
)
def test_modal_renders_media_and_cast_viewers(page, cockpit_report, evidence_case):
    """Non-inlinable proofs have their own viewer: zoomable screenshot with
    relative timestamp, video in a local native player, opaque file with a
    download fallback, and an asciinema cast played in an xterm terminal."""
    client, _base = page
    _open_cockpit(
        client,
        cockpit_report,
        "/features/demo-checkout/scenarios/pay-success",
        "!!document.querySelector('#app .artifact-timeline')",
    )
    _expand_test_card(client)

    _open_artifact_modal(client, "screenshot")
    shot = js.evaluate(
        client,
        "({img: !!document.querySelector("
        "'.modal-content figure.viewer-media img[data-zoomable]'),"
        " captured: document.querySelector('.modal-context-body').textContent})",
    )
    #: the image is zoomable and the context dates the capture relative to
    #: the test run's start
    assert shot["img"] is True
    assert "(+" in shot["captured"]
    _click(client, ".modal-content img[data-zoomable]")
    #: a click zooms in, the next one restores — toggle with no residual state
    assert (
        js.evaluate(
            client, "document.querySelector('.modal-content img').classList.contains('zoomed')"
        )
        is True
    )
    _click(client, ".modal-content img[data-zoomable]")
    assert (
        js.evaluate(
            client, "document.querySelector('.modal-content img').classList.contains('zoomed')"
        )
        is False
    )
    _close_modal(client)

    _open_artifact_modal(client, "video")
    video_view = js.evaluate(
        client,
        "({player: !!document.querySelector('.modal-content video[controls]'),"
        " src: document.querySelector('.modal-content video')?.getAttribute('src')})",
    )
    #: the video (never inlined) is served by a native player pointing at
    #: the private proof's local file
    assert video_view["player"] is True
    assert video_view["src"] == "evidence/artifacts/e2e/demo-checkout/replay.webm"
    _close_modal(client)

    _open_artifact_modal(client, "file")
    fallback = js.evaluate(
        client,
        "({text: document.querySelector('.modal-content .viewer-fallback').textContent,"
        " link: document.querySelector('.modal-content .viewer-fallback a')?.textContent})",
    )
    #: an opaque file owns its fallback: reason for not embedding and a
    #: download link to the artifact
    assert "Content not embedded" in fallback["text"]
    assert fallback["link"] == "open the file"
    _close_modal(client)

    _open_artifact_modal(client, "asciinema")
    cast_view = js.evaluate(
        client,
        "({xterm: !!document.querySelector('.modal-content [data-cast-screen] .xterm'),"
        " time: document.querySelector('.modal-content [data-cast-time]').textContent,"
        " scrubMax: document.querySelector('.modal-content [data-cast-scrub]').max,"
        " play: document.querySelector('.modal-content [data-cast-play]').textContent})",
    )
    #: the cast player initializes a real xterm terminal, settled at the end
    #: of the cast, with a scrubber bounded to the real duration and a play button
    assert cast_view["xterm"] is True
    assert cast_view["time"] == "0.6s / 0.6s"
    assert cast_view["scrubMax"] == "600"
    assert "play" in cast_view["play"]
    _click(client, ".modal-content [data-cast-rawtoggle]")
    raw_view = js.evaluate(
        client,
        "({raw: document.querySelector('.modal-content [data-cast-raw]').hidden,"
        " screen: document.querySelector('.modal-content [data-cast-screen]').hidden,"
        " text: document.querySelector('.modal-content [data-cast-raw]').textContent})",
    )
    #: the raw fallback view replaces the screen and renders the cast's text
    #: stripped of control sequences
    assert raw_view["raw"] is False and raw_view["screen"] is True
    assert "cdpx tabs list" in raw_view["text"]
    _close_modal(client)
    if evidence_case is not None:
        evidence_case.attach_json(
            "media-and-cast-viewers",
            {"screenshot": shot, "video": video_view, "file": fallback, "cast": cast_view},
        )


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.inspect-artifact-viewers",
    proves=["The artifact modal is fully keyboard drivable with a focus trap."],
)
def test_modal_keyboard_navigation_and_focus_trap(page, cockpit_report, evidence_case):
    """The modal is fully keyboard drivable: initial focus on Close,
    previous/next arrows bounded to the list, Tab trapped at the modal's
    extremities, and Escape closes while restoring focus to the origin
    element."""
    client, _base = page
    _open_cockpit(
        client,
        cockpit_report,
        "/features/demo-checkout/scenarios/pay-success",
        "!!document.querySelector('#app .artifact-timeline')",
    )
    #: the card must be expanded for the chip to be focusable, a condition
    #: for the focus restoration tested on close
    _expand_test_card(client)
    chip_selector = '#app .timeline-row .chip[title="command"]'
    opened = js.evaluate(
        client,
        "(() => { const el = document.querySelector(" + json.dumps(chip_selector) + ");"
        " if (!el) return false; el.focus(); el.click(); return true; })()",
    )
    assert opened is True
    #: on open, focus jumps to the modal's Close button
    assert js.evaluate(client, "document.activeElement.classList.contains('modal-close')") is True

    order = sorted(ARTIFACT_TYPES)
    total = len(order)
    position = order.index("command") + 1
    counter = "document.querySelector('.modal-counter').textContent"
    #: the counter locates the open artifact in the test's timeline
    assert js.evaluate(client, counter) == f"{position}/{total}"
    inputs.press_key(client, "ArrowLeft")
    assert js.evaluate(client, counter) == f"{position - 1}/{total}"
    inputs.press_key(client, "ArrowLeft")
    #: the previous arrow is bounded: no going past the list at the first item
    assert js.evaluate(client, counter) == f"{position - 1}/{total}"
    inputs.press_key(client, "ArrowRight")
    #: the next arrow returns exactly to the starting artifact
    assert js.evaluate(client, counter) == f"{position}/{total}"

    focusables_expr = (
        "Array.from(document.getElementById('artifact-modal')"
        ".querySelectorAll('button, a[href], video'))"
    )
    focus_count = js.evaluate(
        client,
        "(() => { const f = " + focusables_expr + "; f[f.length - 1].focus();"
        " return f.length; })()",
    )
    assert focus_count >= 2
    inputs.press_key(client, "Tab")
    #: from the last focusable, Tab loops back to the first (Close button)
    assert js.evaluate(client, "document.activeElement.classList.contains('modal-close')") is True
    shift_tab = {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9, "modifiers": 8}
    client.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", **shift_tab})
    client.send("Input.dispatchKeyEvent", {"type": "keyUp", **shift_tab})
    #: Shift+Tab from the first focusable wraps back to the last: keyboard
    #: navigation stays confined to the modal in both directions
    assert (
        js.evaluate(
            client,
            "(() => { const f = " + focusables_expr + ";"
            " return document.activeElement === f[f.length - 1]; })()",
        )
        is True
    )

    inputs.press_key(client, "Escape")
    closed = js.evaluate(
        client,
        "({hidden: document.getElementById('artifact-modal').hidden,"
        " bodyOpen: document.body.classList.contains('modal-open'),"
        " content: document.querySelector('.modal-content').innerHTML,"
        " focusRestored: document.activeElement === document.querySelector("
        + json.dumps(chip_selector)
        + ")})",
    )
    #: Escape closes, empties the content, releases the body and returns
    #: focus to the chip that opened the modal
    assert closed == {"hidden": True, "bodyOpen": False, "content": "", "focusRestored": True}
    if evidence_case is not None:
        evidence_case.attach_json(
            "modal-keyboard", {"total": total, "position": position, "closed": closed}
        )


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.navigate-cockpit-views",
    proves=["The run view renders command timeline, JUnit tables and playable casts."],
)
def test_cockpit_run_view_lists_commands_timeline_and_casts(page, cockpit_report, evidence_case):
    """The Run view tells the story of the proof run: a proportional
    timeline of commands (failure in red), command and JUnit tables, log
    tails, and the casts section with its gate table and its xterm-playable
    chip."""
    client, _base = page
    _open_cockpit(client, cockpit_report, "/run", "!!document.querySelector('#app .run-timeline')")

    run_view = js.evaluate(
        client,
        "({bars: document.querySelectorAll('.run-timeline .tl-bar').length,"
        " badBars: document.querySelectorAll('.run-timeline .tl-bad').length,"
        " badTitle: document.querySelector('.run-timeline .tl-bad').title,"
        " commandRows: document.querySelectorAll('#app .table-wrap')[0]"
        ".querySelectorAll('tbody tr').length,"
        " commandText: document.querySelectorAll('#app .table-wrap')[0].textContent,"
        " suiteRows: document.querySelectorAll('#app .table-wrap')[1]"
        ".querySelectorAll('tbody tr').length,"
        " suiteText: document.querySelectorAll('#app .table-wrap')[1].textContent,"
        " headings: Array.from(document.querySelectorAll('#app h2'), n => n.textContent),"
        " castChip: !!document.querySelector('#app .badges .chip[title=\"asciinema\"]'),"
        " castText: document.querySelectorAll('#app .table-wrap')[3].textContent,"
        " tails: Array.from("
        "document.querySelectorAll('#app details summary'), n => n.textContent).join(' ')})",
    )
    #: the timeline draws one bar per command and paints the failure in
    #: red, with the detail on hover
    assert run_view["bars"] == 3 and run_view["badBars"] == 1
    assert "Pytest E2E Chrome" in run_view["badTitle"]
    #: the command table lists every command's proof with its log
    assert run_view["commandRows"] == 3
    assert "Ruff lint" in run_view["commandText"]
    assert ".proof/e2e-chrome.log" in run_view["commandText"]
    #: the three JUnit suites (unit, e2e, symfony) are aggregated
    assert run_view["suiteRows"] == 3
    assert "symfony" in run_view["suiteText"]
    #: the gate's casts section lists the generated cast and log tails
    #: stay accessible as a fallback
    assert "Demo casts" in run_view["headings"]
    assert run_view["castChip"] is True
    assert "cdpx-help" in run_view["castText"]
    assert "Log tails" in run_view["tails"]
    #: the failed command's log tail is indeed embedded in the view
    assert js.evaluate(
        client,
        "document.querySelector('#app').textContent.includes("
        + json.dumps(f"FAILED {COCKPIT_FAIL_NODEID}")
        + ")",
    )

    _click(client, '#app .badges .chip[title="asciinema"]')
    cast_modal = js.evaluate(
        client,
        "({hidden: document.getElementById('artifact-modal').hidden,"
        " xterm: !!document.querySelector('.modal-content .xterm')})",
    )
    #: the catalog cast opens from the Run view in the xterm player
    assert cast_modal == {"hidden": False, "xterm": True}
    _close_modal(client)
    if evidence_case is not None:
        evidence_case.attach_json("run-view", {"run": run_view, "cast_modal": cast_modal})


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.navigate-cockpit-views",
    proves=["CLI surface and validation matrix render from the embedded payload."],
)
def test_cockpit_cli_and_validation_views(page, cockpit_report, evidence_case):
    """The CLI view lists the 34 real subcommands with their feature
    attachment, and the Validation view renders the capability matrix,
    coverage by module, risks and accepted unknowns."""
    client, _base = page
    _open_cockpit(
        client,
        cockpit_report,
        "/cli",
        "document.querySelector('#app h1')?.textContent === 'CLI surface and entrypoints'",
    )
    cli_view = js.evaluate(
        client,
        "({intro: document.querySelector('#app p').textContent,"
        " rows: document.querySelectorAll('#app tbody tr').length,"
        " body: document.querySelector('#app tbody').textContent,"
        " mapped: !!document.querySelector('#app tbody a[href=\"#/features/demo-checkout\"]')})",
    )
    #: the CLI contract (34 real subcommands, extracted from the real
    #: binary's help) is visible as-is in the cockpit
    assert cli_view["rows"] == 34
    assert "34 cdpx subcommands" in cli_view["intro"]
    assert "cdpx goto" in cli_view["body"] and "cdpx tabs" in cli_view["body"]
    #: each entrypoint shows its attachment: link to the feature when it
    #: exists, explicit mention otherwise
    assert cli_view["mapped"] is True
    assert "unattached" in cli_view["body"]

    _goto_route(
        client,
        "/validation",
        "document.querySelector('#app h1')?.textContent === 'Validation matrix'",
    )
    validation_view = js.evaluate(
        client,
        "({headings: Array.from(document.querySelectorAll('#app h2'), n => n.textContent),"
        " tables: document.querySelectorAll('#app .table-wrap table').length,"
        " text: document.querySelector('#app').textContent})",
    )
    #: the Validation view aligns its four panes, each with its table
    assert validation_view["headings"] == [
        "Proof by capability",
        "Tests by module",
        "Risks and mitigations",
        "Accepted unknowns",
    ]
    assert validation_view["tables"] == 4
    #: matrix, coverage, risks and unknowns render the run's data
    assert "Session and security" in validation_view["text"]
    assert "demo_checkout" in validation_view["text"]
    assert "./dev proof fails without a browser." in validation_view["text"]
    assert "Loopback fixtures only." in validation_view["text"]
    if evidence_case is not None:
        evidence_case.attach_json(
            "cli-and-validation-views", {"cli": cli_view, "validation": validation_view}
        )


@pytest.mark.scenario(
    feature="harness-proof-cockpit",
    journey="publish-proof",
    scenario_id="harness-proof-cockpit.navigate-cockpit-views",
    proves=["Project context renders and unknown routes fall back to a not-found view."],
)
def test_cockpit_project_view_and_unknown_route(page, cockpit_report, evidence_case):
    """The Project view renders mission, version, git/environment context
    and the docs/fixtures inventories; an unknown route lands on the
    "View not found" view that names the offending path instead of an
    empty page."""
    client, _base = page
    _open_cockpit(
        client,
        cockpit_report,
        "/project",
        "document.querySelector('#app h1')?.textContent === 'Project context'",
    )
    project_view = js.evaluate(
        client,
        "({mission: document.querySelector('#app .panel').textContent,"
        " lists: Array.from("
        "document.querySelectorAll('#app .two .panel'), n => n.textContent)})",
    )
    #: the mission panel aggregates mission, version, git branch and environment
    assert "Chrome DevTools Protocol" in project_view["mission"]
    assert "0.0-e2e" in project_view["mission"]
    assert "e2e-cockpit" in project_view["mission"]
    assert "Chrome/Chromium present" in project_view["mission"]
    #: the project's docs and fixtures are inventoried in two panels
    assert any("README.md" in item for item in project_view["lists"])
    assert any("tests/fixtures/index.html" in item for item in project_view["lists"])

    _goto_route(
        client,
        "/nowhere",
        "document.querySelector('#app h1')?.textContent === 'View not found'",
    )
    not_found = js.evaluate(
        client,
        "({crumb: document.querySelector('#app .crumbs').textContent,"
        " route: document.querySelector('#app p code').textContent})",
    )
    #: the unknown route is named in the fallback view, breadcrumb included
    assert not_found["route"] == "/nowhere"
    assert "Not found" in not_found["crumb"]
    if evidence_case is not None:
        evidence_case.attach_json(
            "project-view-and-not-found", {"project": project_view, "not_found": not_found}
        )


def test_navigate_and_read_title(page):
    """A direct CDP navigation loads the reference site and the page's JS
    context reflects the document actually loaded."""
    c, base = page
    nav.navigate(c, f"{base}/index.html")
    #: the title read via Runtime proves the right page is loaded and executable
    assert js.evaluate(c, "document.title") == "cdpx fixtures — home"


@pytest.mark.scenario(
    feature="browser-navigation",
    journey="wait-spa-content",
    scenario_id="browser-navigation.wait-for-rendered-state",
    proves=["Real Chrome waits for DOM content injected after the initial page load."],
)
def test_wait_for_late_spa_content(page, evidence_case):
    """wait_for genuinely waits for content injected late by an SPA instead
    of concluding on the first pass."""
    c, base = page
    nav.navigate(c, f"{base}/spa.html")
    res = nav.wait_for(c, "#late-content", timeout=5)
    #: the element is found and the measured delay proves a real wait
    #: (the fixture only injects the content after ~250 ms)
    assert res["found"] and res["elapsed_ms"] >= 250
    attach_screenshot(evidence_case, c, "late-spa-content")


def test_form_click_and_type(page):
    """The synthetic typing then click trigger the form's real logic: the
    final DOM contains the submitted value."""
    c, base = page
    nav.navigate(c, f"{base}/form.html")
    inputs.type_text(c, "#name", "Léo")
    inputs.click(c, "#submit-btn")
    #: the submit handler saw the typed value — the whole
    #: type/click/JS chain genuinely worked
    assert js.get_text(c, "#result")["text"] == "OK:Léo"


def test_rich_interactions_enforce_hit_test_and_clear_with_input_events(page):
    """The hit test denies clicks and typing on any non-actionable element
    (hidden, disabled, inert, covered...), and --clear empties the field via
    real input events that controlled frameworks can observe."""
    c, base = page
    nav.navigate(c, f"{base}/interactions-rich.html")

    for selector, reason in (
        ("#hidden-button", "not visible"),
        ("#disabled-button", "disabled"),
        ("#aria-disabled-button", "disabled"),
        ("#inert-button", "disabled"),
        ("#pointer-events-button", "disabled"),
        ("#covered-button", "covered"),
    ):
        #: each cause of non-actionability is denied with its precise reason, before the click
        with pytest.raises(inputs.ElementNotInteractable, match=reason):
            inputs.click(c, selector)

    snapshot = js.evaluate(c, "window.interactionFixture.snapshot()")
    #: the page confirms that none of the denied clicks leaked through to the handlers
    assert snapshot["clicks"] == {
        "hidden": 0,
        "disabled": 0,
        "ariaDisabled": 0,
        "inert": 0,
        "pointerEvents": 0,
        "covered": 0,
        "descendant": 0,
    }

    inputs.click(c, "#descendant-button")
    #: a click point that lands on a descendant of the selector stays a legitimate click
    assert js.evaluate(c, "window.interactionFixture.snapshot().clicks.descendant") == 1

    for selector, reason in (
        ("#hidden-button", "not visible"),
        ("#disabled-button", "disabled"),
        ("#descendant-button", "not editable"),
    ):
        #: typing applies the same guards, plus the denial of non-editable elements
        with pytest.raises(inputs.ElementNotInteractable, match=reason):
            inputs.type_text(c, selector, "must-not-be-typed")

    type_result = inputs.type_text(c, "#controlled-input", "fresh", clear=True)
    #: the typing succeeds and the typed value does not leak into the JSON output
    assert type_result["typed"] is True
    assert type_result["value_masked"] is True
    assert "fresh" not in json.dumps(type_result, ensure_ascii=False)
    snapshot = js.evaluate(c, "window.interactionFixture.snapshot()")
    #: the field and its controlled mirror see the new value, and --clear
    #: emitted the expected beforeinput/input instead of silently overwriting
    assert snapshot["input"] == "fresh"
    assert snapshot["mirror"] == "fresh"
    assert any(
        event["type"] == "beforeinput" and event["value"] == "initial"
        for event in snapshot["inputEvents"]
    )
    assert any(
        event["type"] == "input" and event["value"] == "" for event in snapshot["inputEvents"]
    )

    for key in ("Home", "Delete", "End", "Space"):
        #: each special key is transmitted and acknowledged by the protocol
        assert inputs.press_key(c, key) == {"pressed": key}
    snapshot = js.evaluate(c, "window.interactionFixture.snapshot()")
    #: the final content proves the keys moved a real cursor and edited the field
    assert snapshot["input"] == "resh "
    assert snapshot["mirror"] == "resh "


def test_key_events_complete_a_segmented_code_widget_in_real_chrome(page):
    """Discrete trusted key events drive focus across a six-field OTP control."""
    c, base = page
    nav.navigate(c, f"{base}/interactions-rich.html")

    result = inputs.type_text(c, ".code-digit", "012345", mode="key_events")

    assert result["mode"] == "key_events"
    snapshot = js.evaluate(c, "window.interactionFixture.snapshot()")
    assert snapshot["segmentedCode"] == "012345"
    assert snapshot["segmentedComplete"] == "complete"


def test_console_capture_real(page):
    """The windowed console capture observes both the logs AND the
    exceptions emitted by a real page, with an aggregated error count."""
    c, base = page
    c.send("Runtime.enable")
    nav.navigate(c, f"{base}/console.html")
    res = capture.console_capture(c, duration=1.0)
    texts = [e["text"] for e in res["entries"]]
    #: the log planted by the fixture is captured and the uncaught exception counts as an error
    assert any("fixture-log" in t for t in texts)
    assert res["errors"] >= 1


def test_network_capture_real(page):
    """The network capture observes a page's real traffic: HTTP failures
    are aggregated and each request is rendered individually."""
    c, base = page
    res = net.capture(c, f"{base}/network.html", settle=1.0)
    #: the fixture's deliberate 500 call is counted as a failure
    assert res["summary"]["errors_4xx_5xx"] >= 1  # /api/status/500
    urls = [r.get("url", "") for r in res["requests"]]
    #: the per-request detail makes individual API calls traceable
    assert any("/api/json" in u for u in urls)


@pytest.mark.scenario(
    feature="dev-profiler-diff",
    journey="diff-dom-action",
    scenario_id="dev-profiler-diff.diff-dom-after-action",
    proves=["A real Chrome action produces a readable DOM diff and screenshot."],
)
def test_dom_diff_real(page, evidence_case):
    """dom-diff executes the enclosed action and makes the DOM change it
    triggers readable."""
    c, base = page
    nav.navigate(c, f"{base}/form.html")
    inputs.type_text(c, "#name", "Léo")
    res = dev.dom_diff(c, ClickAction("#submit-btn"))
    #: the diff materializes the mutation triggered by the click (transition to submitted state)
    assert res["changed"] is True
    assert any("submitted" in line for line in res["diff"])
    attach_screenshot(evidence_case, c, "dom-diff-after-action")


def test_a11y_and_frame_real(page):
    """A real page's accessibility tree is usable and frame_text reaches
    content inside a child iframe."""
    c, base = page
    nav.navigate(c, f"{base}/iframe.html")
    tree = diagnostics.a11y(c)
    #: Chrome exposes a non-empty a11y tree for the host page
    assert tree["count"] > 0
    #: the text read does come from the child document, not the host page
    assert frames.frame_text(c, "#child-marker")["text"] == "Iframe content"


@pytest.mark.scenario(
    feature="rgaa-audit",
    journey="scan-rendered-page",
    scenario_id="rgaa-audit.resolve-deterministic-subset",
    proves=[
        "The pinned RGAA catalog stays exhaustive while real Chromium proves "
        "clear structural failures."
    ],
)
def test_rgaa_native_scan_real(page, evidence_case):
    """The native engine resolves only its modeled subset in real Chromium;
    every other official test remains visible and unresolved."""
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    baseline = rgaa_scan(c, selected_tests=("2.1.1", "3.2.1", "8.3.1", "11.1.1"))
    baseline_tests = {test["id"]: test for test in baseline["tests"]}
    assert baseline["summary"]["official_tests"] == 258
    assert baseline_tests["8.3.1"]["verdict"] == "pass"
    assert all(
        baseline_tests[test_id]["verdict"] == "needs_review"
        for test_id in ("2.1.1", "3.2.1", "11.1.1")
    )
    assert baseline_tests["1.1.1"]["verdict"] == "not_tested"

    nav.navigate(c, f"{base}/rgaa-broken.html")
    broken = rgaa_scan(c, selected_tests=("2.1.1", "3.2.1", "8.3.1", "11.1.1"))
    broken_tests = {test["id"]: test for test in broken["tests"]}
    assert broken_tests["2.1.1"]["verdict"] == "fail"
    assert broken_tests["8.3.1"]["verdict"] == "needs_review"
    assert all(
        broken_tests[test_id]["verdict"] == "needs_review" for test_id in ("3.2.1", "11.1.1")
    )
    assert broken["summary"]["certification_claim"] is False
    if evidence_case is not None:
        evidence_case.attach_json(
            "RGAA baseline and controlled regression",
            {"baseline": baseline["summary"], "regression": broken["summary"]},
        )


def test_rgaa_native_probe_isolated_from_hostile_main_world(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-hostile.html")
    report = rgaa_scan(c, selected_tests=("2.1.1",))
    result = next(test for test in report["tests"] if test["id"] == "2.1.1")
    assert result["verdict"] == "fail"
    assert report["collector_status"]["passive-dom-css"]["isolated_world"] is True


def test_rgaa_native_probe_walks_nested_open_shadow_roots(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-shadow.html")

    report = rgaa_scan(
        c,
        selected_tests=("2.1.1", "3.2.1", "6.1.1", "11.1.1", "11.9.1"),
    )
    assert report["execution_status"] == "complete"
    assert report["collector_status"]["passive-dom-css"]["status"] == "ok"
    assert all(
        test["verdict"] != "error"
        for test in report["tests"]
        if test["id"] in {"2.1.1", "3.2.1", "6.1.1", "11.1.1", "11.9.1"}
    )


def test_rgaa_name_sources_cover_shadow_image_and_external_form_controls(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    js.evaluate(
        c,
        """(() => {
          document.body.innerHTML = '<form id="checkout"></form>' +
            '<input type="image" form="checkout" alt="Send" style="width:20px;height:20px">' +
            '<button form="checkout" style="width:20px;height:20px"></button>' +
            '<label for="duplicate">Wrong tree</label><div id="host"></div>';
          const root = document.querySelector('#host').attachShadow({mode: 'open'});
          root.innerHTML = '<span id="label">Shadow action</span>' +
            '<a href="#" aria-labelledby="label" ' +
            'style="display:block;width:20px;height:20px"></a>' +
            '<input id="duplicate" style="width:20px;height:20px">';
        })()""",
    )

    report = rgaa_scan(c, selected_tests=("6.1.1", "11.1.1", "11.9.1"))
    results = {test["id"]: test for test in report["tests"]}

    assert results["6.1.1"]["findings"] == []
    assert len(results["11.1.1"]["findings"]) == 1
    assert len(results["11.9.1"]["findings"]) == 1


def test_rgaa_environment_hash_works_on_non_secure_http_origin(page):
    c, base = page
    port = base.rsplit(":", 1)[1]
    url = f"http://app.test:{port}/rgaa.html"
    nav.navigate(c, url)

    assert js.evaluate(c, "globalThis.isSecureContext") is False
    report = rgaa_scan(c, selected_tests=("8.1.1",))

    assert report["execution_status"] == "complete"
    assert report["collector_status"]["environment"]["status"] == "ok"
    assert len(report["environment"]["page"]["dom_sha256"]) == 64


def test_rgaa_probe_timeout_does_not_interrupt_main_world_javascript(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    js.evaluate(c, "globalThis.__cdpxMainTicks = 0; setInterval(() => __cdpxMainTicks++, 10)")
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)

    with pytest.raises((CDPError, CDPTimeout)):
        rgaa_scanner._load_probe(
            c,
            context_id,
            "(() => { const end = performance.now() + 1000; "
            "while (performance.now() < end) {} "
            "globalThis.__cdpxLateProbeEffect = true; return '{}'; })()",
            ExecutionBudget.start(0.2),
        )

    time.sleep(0.1)
    assert js.evaluate(c, "globalThis.__cdpxMainTicks") > 0
    assert (
        js.evaluate(
            c,
            "globalThis.__cdpxLateProbeEffect === true",
            context_id=context_id,
        )
        is False
    )


@pytest.mark.parametrize(
    ("setup", "scope", "test_id"),
    [
        (
            "document.body.replaceChildren(Object.assign(document.createElement('p'), "
            "{textContent: 'X'.repeat(20_000_000)}))",
            "privileged",
            "10.12.1",
        ),
        (
            "document.body.innerHTML='<a href=/ id=target></a>'; "
            "document.querySelector('#target').append(...Array.from({length: 6000}, "
            "() => document.createElement('span')))",
            "passive",
            "6.1.1",
        ),
        (
            "document.body.replaceChildren(...Array.from({length: 6001}, (_, index) => "
            "Object.assign(document.createElement('button'), {textContent: String(index)})))",
            "passive",
            "11.9.1",
        ),
        (
            "document.body.innerHTML = Array.from({length: 500}, (_, index) => "
            "`<label for=f${index}>Field ${index}</label><input id=f${index}>`).join('')",
            "passive",
            "11.1.1",
        ),
    ],
)
def test_rgaa_adversarial_dom_work_is_bounded(page, setup, scope, test_id):
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    js.evaluate(c, setup)

    report = rgaa_scan(c, scope=scope, selected_tests=(test_id,), timeout=10)
    collector_name = "text-spacing" if test_id == "10.12.1" else "passive-dom-css"
    collector = report["collector_status"][collector_name]

    assert collector["nodes_examined"] <= 5000
    assert collector["bytes_examined"] <= 262144
    assert collector["execution_timed_out"] is False
    assert collector["subtree_truncated"] is True


def test_rgaa_title_evidence_is_independent_and_truncation_never_fails(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    js.evaluate(
        c,
        "document.title = 'Titre parfaitement pertinent'; "
        "document.body.replaceChildren(...Array.from({length: 6000}, "
        "() => document.createElement('span')))",
    )

    report = rgaa_scan(c, selected_tests=("8.6.1",), timeout=10)
    result = next(test for test in report["tests"] if test["id"] == "8.6.1")
    assert result["verdict"] == "needs_review"
    assert result["evidence"][0]["title"] == "Titre parfaitement pertinent"
    assert result["evidence"][0]["evidence_complete"] is True

    js.evaluate(c, "document.title = ' '.repeat(300) + 'Titre pertinent'")
    report = rgaa_scan(c, selected_tests=("8.6.1",), timeout=10)
    result = next(test for test in report["tests"] if test["id"] == "8.6.1")
    assert result["verdict"] == "needs_review"
    assert result["evidence"][0]["title"] == "Titre pertinent"
    assert result["evidence"][0]["evidence_complete"] is True

    js.evaluate(c, "document.title = ' '.repeat(5000) + 'Titre hors frontière'")
    report = rgaa_scan(c, selected_tests=("8.6.1",), timeout=10)
    result = next(test for test in report["tests"] if test["id"] == "8.6.1")
    assert result["verdict"] == "needs_review"
    assert result["findings"] == []
    assert result["evidence"][0]["value_truncated"] is True
    assert result["evidence"][0]["evidence_complete"] is False


def test_rgaa_passive_probe_bounds_raw_attributes_and_ancestor_walks(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    js.evaluate(
        c,
        "(() => { const input = document.createElement('input'); "
        "input.setAttribute('role', 'A'.repeat(2_000_000)); "
        "document.body.replaceChildren(input); let root = document.body; "
        "for (let index = 0; index < 2000; index++) { "
        "const wrapper = document.createElement('div'); wrapper.append('x'); "
        "root.append(wrapper); root = wrapper; } return true; })()",
    )
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)

    observation = rgaa_scanner._load_probe(
        c, context_id, rgaa_scanner.PASSIVE_PROBE, ExecutionBudget.start(10)
    )

    assert len(observation["fields"]["items"][0]["role"]) <= 64
    assert observation["nodes_examined"] <= 5000
    assert observation["bytes_examined"] <= 262144
    assert observation["subtree_truncated"] is True


def test_rgaa_focus_and_key_cleanup_survive_expired_functional_deadline(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-shadow.html")
    js.evaluate(
        c,
        "(() => { document.addEventListener('keydown', () => { "
        "const end = performance.now() + 750; while (performance.now() < end) {} "
        "}, {once: true, capture: true}); return true; })()",
    )

    report = rgaa_scan(c, scope="interactive", selected_tests=("10.7.1",), timeout=0.5)
    focus = report["collector_status"]["focus"]

    assert report["execution_status"] == "partial"
    assert focus["key_up"] == "completed"
    assert focus["focus_restoration"] == "completed"


def test_rgaa_focus_restoration_runs_when_blur_response_times_out(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-shadow.html")
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)
    js.evaluate(
        c,
        "(() => { let button = document.activeElement; "
        "while (button?.shadowRoot?.activeElement) button = button.shadowRoot.activeElement; "
        "const nativeBlur = button.blur.bind(button); button.blur = () => { nativeBlur(); "
        "const end = performance.now() + 750; while (performance.now() < end) {} }; "
        "return true; })()",
        context_id=context_id,
    )

    focus = rgaa_scanner._collect_focus(
        c,
        context_id,
        ExecutionBudget.start(0.5),
        identity,
        None,
    )

    assert focus["focus_reset"] == "failed"
    assert focus["focus_restoration"] == "completed"
    assert (
        js.evaluate(
            c,
            "document.querySelector('#component').shadowRoot.querySelector('#nested')"
            ".shadowRoot.activeElement?.localName",
        )
        == "button"
    )


def test_rgaa_focus_deadline_before_reset_preserves_initial_focus(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-shadow.html")
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)

    class ExpiringBeforeResetBudget:
        def __init__(self):
            self.calls = 0

        def remaining(self):
            self.calls += 1
            if self.calls >= 3:
                raise CDPTimeout("RGAA global deadline exceeded before focus reset")
            return 1.0

        def consume(self, _label):
            raise AssertionError("focus traversal must not start")

    focus = rgaa_scanner._collect_focus(
        c,
        context_id,
        ExpiringBeforeResetBudget(),
        identity,
        lambda _remaining: None,
    )

    assert focus["focus_reset"] == "not_attempted"
    assert focus["focus_restoration"] == "not_possible"
    assert (
        js.evaluate(
            c,
            "document.querySelector('#component').shadowRoot.querySelector('#nested')"
            ".shadowRoot.activeElement?.localName",
        )
        == "button"
    )


def test_rgaa_same_origin_document_drift_blocks_tab(page, monkeypatch):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-shadow.html")
    destination = f"{base}/rgaa-focus-drift.html"
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)
    original_evaluate = rgaa_scanner.js.evaluate

    def navigate_after_reset(client, expression, *args, **kwargs):
        result = original_evaluate(client, expression, *args, **kwargs)
        if "__cdpx_rgaa_focus_reset" in expression:
            nav.navigate(client, destination, timeout=2)
        return result

    monkeypatch.setattr(rgaa_scanner.js, "evaluate", navigate_after_reset)

    with pytest.raises(rgaa_scanner.DocumentStateDrift):
        rgaa_scanner._collect_focus(
            c,
            context_id,
            ExecutionBudget.start(5),
            identity,
            None,
        )

    assert rgaa_scanner._document_identity(c, 2).url == destination
    assert js.evaluate(c, "document.body.dataset.keydowns") == "0"


def test_rgaa_focus_restores_idless_control_in_nested_shadow_root(page):
    c, base = page
    nav.navigate(c, f"{base}/rgaa-shadow.html")
    assert (
        js.evaluate(
            c,
            "document.querySelector('#component').shadowRoot.querySelector('#nested')"
            ".shadowRoot.activeElement?.localName",
        )
        == "button"
    )

    report = rgaa_scan(c, scope="interactive", selected_tests=("10.7.1",), timeout=10)

    assert report["collector_status"]["focus"]["focus_restoration"] == "completed"
    assert (
        js.evaluate(
            c,
            "document.querySelector('#component').shadowRoot.querySelector('#nested')"
            ".shadowRoot.activeElement?.localName",
        )
        == "button"
    )


def test_rgaa_spacing_cleanup_outcomes_match_document_state(page, monkeypatch):
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)
    original_load_probe = rgaa_scanner._load_probe
    original_evaluate = rgaa_scanner.js.evaluate

    def inject_style_then_timeout(client, context, expression, budget, **kwargs):
        if "__cdpx_rgaa_text_spacing_v2" not in expression:
            return original_load_probe(client, context, expression, budget, **kwargs)
        original_evaluate(
            client,
            "(() => { const style = document.createElement('style'); "
            "style.setAttribute('data-cdpx-rgaa-spacing', 'timeout'); "
            "globalThis.__cdpxRgaaSpacingStyle = style; document.head.appendChild(style); "
            "return true; })()",
            context_id=context,
        )
        raise CDPTimeout("text-spacing probe timed out")

    monkeypatch.setattr(rgaa_scanner, "_load_probe", inject_style_then_timeout)
    with pytest.raises(rgaa_scanner.SpacingCollectorError) as successful_cleanup:
        rgaa_scanner._collect_spacing(c, context_id, ExecutionBudget.start(2))
    assert successful_cleanup.value.cleanup == {"attempted": True, "completed": True}
    assert js.evaluate(c, "document.querySelectorAll('[data-cdpx-rgaa-spacing]').length") == 0

    def fail_cleanup_before_send(client, expression, *args, **kwargs):
        if "__cdpx_rgaa_text_spacing_cleanup" in expression:
            raise CDPTimeout("cleanup timed out before send")
        return original_evaluate(client, expression, *args, **kwargs)

    monkeypatch.setattr(rgaa_scanner.js, "evaluate", fail_cleanup_before_send)
    with pytest.raises(rgaa_scanner.SpacingCollectorError) as failed_cleanup:
        rgaa_scanner._collect_spacing(c, context_id, ExecutionBudget.start(2))
    assert failed_cleanup.value.cleanup["attempted"] is True
    assert failed_cleanup.value.cleanup["completed"] is False
    assert "cleanup timed out" in failed_cleanup.value.cleanup["error"]
    assert js.evaluate(c, "document.querySelectorAll('[data-cdpx-rgaa-spacing]').length") == 1

    monkeypatch.setattr(rgaa_scanner.js, "evaluate", original_evaluate)
    nav.navigate(c, f"{base}/rgaa.html")
    identity = rgaa_scanner._document_identity(c, 2)
    context_id = rgaa_scanner._isolated_world(c, ExecutionBudget.start(2), identity)

    def navigate_after_probe(client, context, expression, budget, **kwargs):
        observation = original_load_probe(client, context, expression, budget, **kwargs)
        if "__cdpx_rgaa_text_spacing_v2" in expression:
            nav.navigate(client, f"{base}/rgaa-focus-drift.html", timeout=2)
        return observation

    monkeypatch.setattr(rgaa_scanner, "_load_probe", navigate_after_probe)
    observation = rgaa_scanner._collect_spacing(c, context_id, ExecutionBudget.start(5))

    assert observation["cleanup"]["attempted"] is True
    assert observation["cleanup"]["completed"] is False
    assert observation["cleanup"]["error"]
    assert js.evaluate(c, "document.querySelectorAll('[data-cdpx-rgaa-spacing]').length") == 0


def test_rgaa_cli_navigation_error_text_keeps_full_report(managed_cli_session, evidence_case):
    manifest, path = managed_cli_session
    unavailable = free_loopback_port()

    proc = run_cli(
        manifest,
        path,
        "--timeout",
        "5",
        "rgaa",
        "scan",
        f"http://127.0.0.1:{unavailable}/unreachable",
        "--tests",
        "8.1.1",
    )
    attach_cli_run(evidence_case, "RGAA navigation errorText report", proc)

    assert proc.returncode == 1 and proc.stderr == ""
    report = json.loads(proc.stdout)
    assert report["execution_status"] == "error"
    assert report["collector_status"]["page-navigation"]["status"] == "error"
    assert len(report["tests"]) == 258


def test_rgaa_installed_cli_covers_catalog_scopes_and_samples(cli_page, tmp_path, evidence_case):
    manifest, path, base = cli_page

    catalog_proc = run_cli(manifest, path, "--limit", "1", "rgaa", "catalog")
    attach_cli_run(evidence_case, "RGAA complete catalog through installed CLI", catalog_proc)
    catalog = successful_json(catalog_proc)
    assert len(catalog["tests"]) == 258

    passive = successful_json(
        run_cli(
            manifest,
            path,
            "--timeout",
            "20",
            "rgaa",
            "scan",
            f"{base}/rgaa-shadow.html",
            "--tests",
            "2.1.1,8.3.1",
            timeout=30,
        )
    )
    assert passive["execution_status"] == "complete"

    interactive = successful_json(
        run_cli(
            manifest,
            path,
            "--timeout",
            "20",
            "rgaa",
            "scan",
            f"{base}/rgaa.html",
            "--scope",
            "interactive",
            "--tests",
            "10.7.1",
            timeout=30,
        )
    )
    assert interactive["collector_status"]["focus"]["status"] == "ok"

    privileged = successful_json(
        run_cli(
            manifest,
            path,
            "--timeout",
            "20",
            "rgaa",
            "scan",
            f"{base}/rgaa.html",
            "--scope",
            "privileged",
            "--tests",
            "10.12.1",
            timeout=30,
        )
    )
    assert privileged["collector_status"]["text-spacing"]["status"] == "ok"

    hybrid = successful_json(
        run_cli(
            manifest,
            path,
            "--timeout",
            "20",
            "rgaa",
            "scan",
            f"{base}/rgaa.html",
            "--engine",
            "hybrid",
            "--tests",
            "1.1.1",
            timeout=30,
        )
    )
    assert hybrid["providers"][0]["status"] == "ok"

    sample = tmp_path / "rgaa-cli-sample.yml"
    sample.write_text(
        f"""schema: cdpx.rgaa.sample/v1
pages:
  - id: baseline
    url: {base}/rgaa.html
    tests: [2.1.1, 8.3.1]
  - id: shadow
    url: {base}/rgaa-shadow.html
    tests: [2.1.1, 8.3.1]
""",
        encoding="utf-8",
    )
    plan = successful_json(
        run_cli(manifest, path, "--limit", "1", "rgaa", "sample", "validate", str(sample))
    )
    assert plan["page_count"] == len(plan["pages"]) == 2
    sample_result = successful_json(
        run_cli(
            manifest,
            path,
            "--timeout",
            "30",
            "rgaa",
            "sample",
            "run",
            str(sample),
            timeout=40,
        )
    )
    assert sample_result["execution_status"] == "complete"
    assert len(sample_result["pages"]) == 2


def test_rgaa_interactive_privileged_and_hybrid_scopes_real(page):
    """Every RGAA scope and the advisory provider execute in real Chromium."""
    c, base = page
    nav.navigate(c, f"{base}/rgaa.html")

    interactive = rgaa_scan(
        c,
        scope="interactive",
        selected_tests=("10.7.1", "12.8.1"),
        timeout=10,
    )
    interactive_tests = {test["id"]: test for test in interactive["tests"]}
    assert interactive["collector_status"]["focus"]["status"] == "ok", interactive[
        "collector_status"
    ]["focus"]
    assert interactive["actions_used"] > 0
    assert interactive_tests["10.7.1"]["verdict"] == "needs_review"
    assert interactive_tests["12.8.1"]["verdict"] == "needs_review"

    privileged = rgaa_scan(
        c,
        scope="privileged",
        selected_tests=("10.12.1",),
        timeout=10,
    )
    spacing = next(test for test in privileged["tests"] if test["id"] == "10.12.1")
    assert privileged["collector_status"]["text-spacing"]["status"] == "ok"
    assert spacing["verdict"] == "needs_review"

    hybrid = rgaa_scan(c, engine="hybrid", selected_tests=("1.1.1",), timeout=15)
    image_alt = next(test for test in hybrid["tests"] if test["id"] == "1.1.1")
    assert hybrid["providers"][0]["name"] == "axe-core"
    assert hybrid["providers"][0]["status"] == "ok"
    assert hybrid["providers"][0]["authority"] == "advisory"
    assert image_alt["verdict"] == "needs_review"


def test_rgaa_declared_sample_runs_multiple_real_pages(page, tmp_path):
    c, base = page
    manifest = tmp_path / "rgaa-sample.yml"
    manifest.write_text(
        f"""schema: cdpx.rgaa.sample/v1
scope: passive
engine: native
pages:
  - id: baseline
    url: {base}/rgaa.html
    tests: [2.1.1, 8.3.1]
  - id: regression
    url: {base}/rgaa-broken.html
    tests: [2.1.1, 8.3.1]
""",
        encoding="utf-8",
    )

    result = run_rgaa_sample(c, compile_rgaa_sample(manifest), timeout=15)
    tests = {test["id"]: test for test in result["tests"]}

    assert [page_result["page_id"] for page_result in result["pages"]] == [
        "baseline",
        "regression",
    ]
    assert all(len(page_result["report"]["tests"]) == 258 for page_result in result["pages"])
    assert tests["2.1.1"]["verdict"] == "fail"
    assert tests["8.3.1"]["verdict"] == "needs_review"
    assert result["summary"]["certification_claim"] is False


def test_coverage_real(page):
    """CSS coverage measured on a real page is consistent: used and unused
    rules split the total exactly."""
    c, base = page
    res = diagnostics.coverage(c, f"{base}/coverage.html")
    #: the fixture exposes at least one sheet whose rules are genuinely exercised
    assert res["count"] >= 1
    assert res["css"]["rules"] >= 1
    assert res["css"]["used"] >= 1
    #: the used/unused partition is exact — no rule lost or counted twice
    assert res["css"]["used"] + res["css"]["unused"] == res["css"]["rules"]


def test_intercept_real_fulfill_block_continue(page):
    """Network interception applies the three verdicts (rewrite to 204,
    block, pass through) on real traffic, and the page observes exactly the
    altered responses."""
    c, base = page
    res = interception.intercept_goto(
        c,
        f"{base}/intercept.html",
        rules=[
            "*api/status/500* => 204",
            "*api/slow* => block",
        ],
        allowed_origins=("http://127.0.0.1:*",),
        settle=1.0,
    )
    actions = {hit["action"] for hit in res["hits"]}
    #: all three interception verdicts were exercised during the navigation
    assert {"204", "block", "continue"}.issubset(actions)
    deadline = time.monotonic() + 3
    text = ""
    while time.monotonic() < deadline:
        text = js.get_text(c, "#intercept-result")["text"] or ""
        if "pending" not in text:
            break
        time.sleep(0.1)
    #: the page itself saw the passed-through response untouched, the
    #: response rewritten to 204 and the blocked call ending in an error
    assert "/api/json:200" in text
    assert "/api/status/500:204" in text
    assert "/api/slow?ms=120:ERR" in text


def test_intercept_click_real_cli_and_cleanup_isolation(cli_page, evidence_case):
    """A trusted click receives the forced response, then Fetch is gone."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/intercept.html")

    intercepted = cli_json(
        session,
        "intercept",
        "--rule",
        "*api/echo* => 503",
        "--settle",
        "0.5",
        "click",
        "#request-button",
    )

    assert intercepted["action"]["argv"] == ["click", "#request-button"]
    assert intercepted["matched_count"] >= 1 and intercepted["effective_count"] >= 1
    assert any(hit["action"] == "503" and "/api/echo" in hit["url"] for hit in intercepted["hits"])
    assert cli_json(session, "text", "#click-result")["text"] == "DELETE /api/echo:503"

    cli_json(session, "click", "#request-button")
    deadline = time.monotonic() + 3
    normal_text = ""
    while time.monotonic() < deadline:
        normal_text = cli_json(session, "text", "#click-result")["text"] or ""
        if normal_text.endswith(":200"):
            break
        time.sleep(0.05)

    assert normal_text == "DELETE /api/echo:200"
    attach_cli_screenshot(evidence_case, session, "intercept-click-cleanup")


def test_intercept_click_zero_settle_releases_redirect_pause_real(cli_page, evidence_case):
    """A redirect paused while resolving the snapshot is continued during cleanup."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/intercept.html")

    intercepted = cli_json(
        session,
        "intercept",
        "--rule",
        "*redirect-echo* => continue",
        "--settle",
        "0",
        "click",
        "#chained-request-button",
    )

    # A zero settle window includes only events synchronously buffered by the
    # click response; Chrome may deliver this pause just before or after that
    # snapshot, so cleanup correctness is proved by the completed request.
    assert intercepted["matched_count"] in {0, 1}
    assert intercepted["effective_count"] == 0
    deadline = time.monotonic() + 3
    text = ""
    while time.monotonic() < deadline:
        text = cli_json(session, "text", "#chained-click-result")["text"] or ""
        if text.endswith(":200"):
            break
        time.sleep(0.05)

    assert text == "GET /api/redirect-echo:200"
    attach_cli_screenshot(evidence_case, session, "intercept-zero-settle-cleanup")


def test_intercept_click_real_leaves_forbidden_document_untouched(cli_page, evidence_case):
    """A forbidden top-level document passes unchanged before origin denial."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/intercept.html")

    proc = run_cli(
        manifest,
        path,
        "intercept",
        "--rule",
        "* => 503",
        "--settle",
        "0.5",
        "click",
        "#forbidden-navigation",
    )
    attach_cli_run(evidence_case, "intercept-click-forbidden-origin", proc)

    try:
        assert proc.returncode == 1 and not proc.stdout
        assert "origin rejected" in proc.stderr

        with CDPClient(manifest.websocket_url, timeout=10) as client:
            deadline = time.monotonic() + 3
            current_url = ""
            main_title = ""
            while time.monotonic() < deadline:
                current_url = js.evaluate(client, "window.location.href") or ""
                main_title = js.get_text(client, "#main-title")["text"] or ""
                if current_url.startswith("http://localhost:") and main_title == "cdpx fixtures":
                    break
                time.sleep(0.05)
            assert current_url.startswith("http://localhost:")
            assert main_title == "cdpx fixtures"
            attach_screenshot(evidence_case, client, "intercept-forbidden-document-continued")
    finally:
        # Navigation itself is the page's natural click effect. Restore the
        # shared supervised target to its allowed origin for following tests.
        cli_json(session, "goto", f"{base}/intercept.html")


def test_intercept_goto_real_leaves_forbidden_redirect_untouched(cli_page, evidence_case):
    """An allowed URL that redirects to a forbidden origin is judged by the
    origin guard BEFORE any rule can affect the redirected document: the
    forbidden document continues intact, no rule is applied to it and the
    command fails."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/intercept.html")

    #: the rule targets ONLY the forbidden redirected document: the initial
    #: allowed document passes untouched, so the redirect actually happens
    #: and the guard must judge the forbidden document before any rule.
    proc = run_cli(
        manifest,
        path,
        "intercept",
        "--rule",
        "*localhost* => 503",
        "--settle",
        "0.5",
        "goto",
        f"{base}/api/redirect-external",
    )
    attach_cli_run(evidence_case, "intercept-goto-forbidden-redirect", proc)

    try:
        assert proc.returncode == 1 and not proc.stdout
        assert "origin rejected" in proc.stderr

        with CDPClient(manifest.websocket_url, timeout=10) as client:
            deadline = time.monotonic() + 3
            current_url = ""
            main_title = ""
            while time.monotonic() < deadline:
                current_url = js.evaluate(client, "window.location.href") or ""
                main_title = js.get_text(client, "#main-title")["text"] or ""
                if current_url.startswith("http://localhost:") and main_title == "cdpx fixtures":
                    break
                time.sleep(0.05)
            #: the forbidden document was continued intact: the fixture title
            #: proves the global 503 rule never reached it
            assert current_url.startswith("http://localhost:")
            assert main_title == "cdpx fixtures"
            attach_screenshot(evidence_case, client, "intercept-forbidden-redirect-continued")
    finally:
        cli_json(session, "goto", f"{base}/intercept.html")


def test_vitals_real_forbidden_redirect_never_measures_the_document(cli_page, evidence_case):
    """An allowed URL that HTTP-redirects to a forbidden origin is refused
    immediately after the navigation: the command fails before creating the
    isolated world or reading any collector snapshot, and the forbidden
    document continues untouched."""
    manifest, path, base = cli_page
    session = (manifest, path)
    proc = run_cli(manifest, path, "vitals", f"{base}/api/redirect-external")
    attach_cli_run(evidence_case, "vitals-forbidden-redirect", proc)

    try:
        assert proc.returncode == 1 and not proc.stdout
        assert "origin rejected" in proc.stderr

        with CDPClient(manifest.websocket_url, timeout=10) as client:
            deadline = time.monotonic() + 3
            current_url = ""
            main_title = ""
            while time.monotonic() < deadline:
                current_url = js.evaluate(client, "window.location.href") or ""
                main_title = js.get_text(client, "#main-title")["text"] or ""
                if current_url.startswith("http://localhost:") and main_title == "cdpx fixtures":
                    break
                time.sleep(0.05)
            #: the forbidden document was never disturbed by the measurement
            assert current_url.startswith("http://localhost:")
            assert main_title == "cdpx fixtures"
            attach_screenshot(evidence_case, client, "vitals-forbidden-redirect-continued")
    finally:
        cli_json(session, "goto", f"{base}/intercept.html")


def test_vitals_real_forbidden_click_destination_never_measures_the_document(
    cli_page, evidence_case
):
    """A click that leads to a forbidden origin is judged immediately after
    the interaction: the collector armed on the allowed document is never
    read on the hijacked document and the command fails."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/intercept.html")

    proc = run_cli(
        manifest,
        path,
        "vitals",
        f"{base}/intercept.html",
        "--click",
        "#forbidden-navigation",
        "--settle",
        "1.0",
    )
    attach_cli_run(evidence_case, "vitals-forbidden-click-destination", proc)

    try:
        assert proc.returncode == 1 and not proc.stdout
        assert "origin rejected" in proc.stderr

        with CDPClient(manifest.websocket_url, timeout=10) as client:
            deadline = time.monotonic() + 3
            current_url = ""
            main_title = ""
            while time.monotonic() < deadline:
                current_url = js.evaluate(client, "window.location.href") or ""
                main_title = js.get_text(client, "#main-title")["text"] or ""
                if current_url.startswith("http://localhost:") and main_title == "cdpx fixtures":
                    break
                time.sleep(0.05)
            #: the forbidden document was reached by the click and left intact
            assert current_url.startswith("http://localhost:")
            assert main_title == "cdpx fixtures"
            attach_screenshot(evidence_case, client, "vitals-forbidden-click-continued")
    finally:
        cli_json(session, "goto", f"{base}/intercept.html")


def test_vitals_real_with_interaction(page):
    """The Web Vitals signals are measured on a real page through the
    isolated-world collector, the INP being triggered by a synthetic click
    whose trace the page keeps."""
    c, base = page
    res = diagnostics.vitals(c, f"{base}/vitals.html", click_selector="#inp-button", settle=1.0)
    #: the measurement succeeded and carries its availability status
    assert res["status"] == "measured"
    assert res["schema"] == "cdpx.vitals/v3"
    assert res["collector"]["document_observed"] is True
    assert res["collector"]["supported"] == {
        "lcp": True,
        "layout_shift": True,
        "event_timing": True,
    }
    assert res["collector"]["errors"] == []
    assert res["collector"]["dropped_entries"] == 0
    #: all metrics are present with their per-metric availability
    metrics = res["metrics"]
    assert set(metrics) == {"lcp", "cls", "inp"}
    assert all(metric["status"] == "measured" for metric in metrics.values())
    assert metrics["lcp"]["value"] >= 0
    assert metrics["cls"]["value"] >= 0
    assert metrics["cls"]["raw_sum"] >= metrics["cls"]["value"]
    assert metrics["inp"]["value"] >= 0
    #: the proof is bound to the real document, not just the requested URL
    assert res["url"].endswith("/vitals.html")
    assert res["document"]["document_url"].endswith("/vitals.html")
    assert res["document"]["navigation_source"] == "goto"
    assert res["document"]["frame_scope"] == "main-frame"
    assert res["document"]["viewport"]["width"] > 0
    assert isinstance(res["document"]["time_origin"], int | float)
    assert res["captured_at"].endswith("Z")
    #: the interaction that feeds the INP genuinely reached the page
    assert js.evaluate(c, "document.body.dataset.clicked") == "1"
    #: the main world cannot see the collector: no falsification surface
    assert js.evaluate(c, "typeof __cdpxVitalsRead") == "undefined"
    assert js.evaluate(c, "typeof window.__cdpxVitals") == "undefined"


def test_vitals_real_interaction_entry_is_observed(page):
    """A controlled interaction of 48 ms (inside the 16..103 ms window the
    Event Timing API exposes) produces a real observed entry because the
    collector is armed BEFORE the click: the INP approximation is a measured
    duration, never a late-observer silent zero."""
    c, base = page
    res = diagnostics.vitals(
        c, f"{base}/vitals-interaction.html", click_selector="#slow-button", settle=1.0
    )
    assert res["status"] == "measured"
    assert res["interaction"]["requested"] is True
    assert res["interaction"]["observed"] is True
    assert res["interaction"]["entry_count"] >= 1
    inp = res["metrics"]["inp"]
    assert inp["status"] == "measured"
    assert 16 <= inp["value"] <= 103
    assert js.evaluate(c, "document.body.dataset.interacted") == "1"


def test_vitals_real_uses_cls_session_window_and_attributes_source(page):
    """Two groups of fixture shifts separated by more than one second prove
    that CLS is the winning session window rather than the visit-wide sum."""
    client, base = page

    result = diagnostics.vitals(client, f"{base}/vitals-windows.html", settle=2.0)

    metrics = result["metrics"]
    assert metrics["cls"]["value"] > 0
    assert metrics["cls"]["raw_sum"] > metrics["cls"]["value"]
    assert metrics["cls"]["total_entries"] >= 3
    window = metrics["cls"]["winning_window"]
    assert window is not None
    assert window["entry_count"] >= 2
    assert window["entries_truncated"] is False
    sources = [source for entry in window["entries"] for source in entry["sources"]]
    assert sources
    assert any(source["node"] for source in sources)
    assert any(source["previous_rect"] != source["current_rect"] for source in sources)


def _reduce_entries_in_fresh_document(client, entries):
    """Arm the collector in a fresh document and feed it synthetic entries
    through the shipped pure reducer, then return the snapshot."""
    nav.navigate(client, "about:blank", timeout=10)
    handle = diagnostics.install_vitals_observer(client)
    expression = (
        "(() => { const entries = "
        + json.dumps(entries)
        + "; for (const entry of entries) globalThis.__cdpxVitalsReduce(entry);"
        " return __cdpxVitalsRead(); })()"
    )
    response = client.send(
        "Runtime.evaluate",
        {"expression": expression, "contextId": handle["context_id"], "returnByValue": True},
    )
    assert "exceptionDetails" not in response, response
    return response["result"]["value"]


def test_vitals_cls_reducer_boundaries_in_real_chrome(page):
    """The exact shipped reducer is executed in a real Chrome against
    synthetic entries at the session-window boundaries: 999.999 ms stays in
    the window, 1000 ms opens a new one; 4999.999 ms from the window start
    stays, 5000 ms opens a new one; ties keep the first window;
    hadRecentInput entries neither join nor extend a window; malformed
    entries are ignored."""
    client, _base = page

    #: 1000 ms gap boundary
    snapshot = _reduce_entries_in_fresh_document(
        client,
        [
            {"value": 0.1, "startTime": 0, "hadRecentInput": False},
            {"value": 0.2, "startTime": 999.999, "hadRecentInput": False},
        ],
    )
    assert snapshot["metrics"]["cls"] == pytest.approx(0.3)
    assert snapshot["metrics"]["winning_window"]["entry_count"] == 2
    snapshot = _reduce_entries_in_fresh_document(
        client,
        [
            {"value": 0.1, "startTime": 0, "hadRecentInput": False},
            {"value": 0.2, "startTime": 999.999, "hadRecentInput": False},
            {"value": 0.4, "startTime": 1999.999, "hadRecentInput": False},
        ],
    )
    assert snapshot["metrics"]["cls"] == pytest.approx(0.4)
    assert snapshot["metrics"]["winning_window"]["entry_count"] == 1
    assert snapshot["metrics"]["raw_sum"] == pytest.approx(0.7)

    #: 5000 ms span boundary with sub-second gaps
    sequence = [
        {"value": 0.1 + 0.1 * n, "startTime": 900 * n, "hadRecentInput": False} for n in range(6)
    ]
    snapshot = _reduce_entries_in_fresh_document(
        client,
        sequence
        + [
            {"value": 0.05, "startTime": 4999.999, "hadRecentInput": False},
        ],
    )
    assert snapshot["metrics"]["winning_window"]["entry_count"] == 7
    assert snapshot["metrics"]["cls"] == pytest.approx(2.15)
    snapshot = _reduce_entries_in_fresh_document(
        client,
        sequence
        + [
            {"value": 0.05, "startTime": 5000, "hadRecentInput": False},
        ],
    )
    assert snapshot["metrics"]["winning_window"]["entry_count"] == 6
    assert snapshot["metrics"]["cls"] == pytest.approx(2.1)
    assert snapshot["metrics"]["total_entries"] == 7

    #: equal window values keep the first window
    snapshot = _reduce_entries_in_fresh_document(
        client,
        [
            {"value": 0.3, "startTime": 0, "hadRecentInput": False},
            {"value": 0.3, "startTime": 1000, "hadRecentInput": False},
        ],
    )
    assert snapshot["metrics"]["cls"] == pytest.approx(0.3)
    assert snapshot["metrics"]["winning_window"]["start_time"] == 0

    #: hadRecentInput and malformed entries never join or extend a window
    snapshot = _reduce_entries_in_fresh_document(
        client,
        [
            {"value": 0.1, "startTime": 0, "hadRecentInput": False},
            {"value": 0.5, "startTime": 100, "hadRecentInput": True},
            {"value": "oops", "startTime": 200, "hadRecentInput": False},
            {"value": -1, "startTime": 250, "hadRecentInput": False},
            {"value": 0.2, "startTime": 300, "hadRecentInput": False},
        ],
    )
    metrics = snapshot["metrics"]
    assert metrics["total_entries"] == 2
    assert metrics["ignored_recent_input"] == 1
    assert metrics["raw_sum"] == pytest.approx(0.3)
    assert metrics["cls"] == pytest.approx(0.3)
    assert metrics["winning_window"]["entry_count"] == 2
    assert metrics["winning_window"]["start_time"] == 0


def test_vitals_real_ignores_shift_within_recent_input(page):
    """A shift fired synchronously after a trusted click carries
    hadRecentInput and is excluded, while a delayed shift on the same page
    is counted: both paths are proven against real Chrome."""
    client, base = page
    res = diagnostics.vitals(
        client,
        f"{base}/vitals-recent-input.html",
        click_selector="#shift-button",
        settle=1.5,
    )
    assert res["status"] == "measured"
    metrics = res["metrics"]["cls"]
    assert metrics["ignored_recent_input"] >= 1
    assert metrics["total_entries"] >= 1
    assert metrics["raw_sum"] > 0
    window = metrics["winning_window"]
    assert window is not None
    assert window["entry_count"] >= 1
    assert all(entry["had_recent_input"] is False for entry in window["entries"])


def test_vitals_real_ignores_page_tampering(page):
    """A page that predefines window.__cdpxVitals, reassigns it, floods it
    with thousands of entries and replaces JSON.stringify cannot falsify the
    proof: the collector lives in an isolated world and reports its own
    honest measurement."""
    client, base = page
    nav.navigate(client, f"{base}/vitals-tamper.html", timeout=10)
    time.sleep(0.4)
    res = diagnostics.collect_vitals(client, settle=0.5, requested_url=f"{base}/vitals-tamper.html")
    assert res["status"] == "measured"
    metrics = res["metrics"]["cls"]
    #: the falsified near-zero CLS never surfaces: the real shift is reported
    assert metrics["value"] > 0.01
    assert metrics["winning_window"] is not None
    #: the flooded/negative fields and the 5000-entry array are absent
    assert "flood" not in metrics
    assert "negative" not in metrics
    assert len(json.dumps(res)) < 20_000
    #: the main world still only sees the page's own fake object
    assert js.evaluate(client, "typeof __cdpxVitalsRead") == "undefined"
    assert js.evaluate(client, "typeof window.__cdpxVitals") == "object"


def test_vitals_real_repeated_captures_stay_stable(page):
    """Successive measurements in the same connection do not accumulate
    observers or double-count buffered entries."""
    client, base = page
    first = diagnostics.vitals(client, f"{base}/vitals-windows.html", settle=1.5)
    second = diagnostics.vitals(client, f"{base}/vitals-windows.html", settle=1.5)
    for res in (first, second):
        assert res["status"] == "measured"
        assert res["metrics"]["cls"]["value"] > 0
        assert res["metrics"]["cls"]["total_entries"] >= 3
    assert second["metrics"]["cls"]["total_entries"] == first["metrics"]["cls"]["total_entries"]
    assert second["metrics"]["cls"]["raw_sum"] == pytest.approx(first["metrics"]["cls"]["raw_sum"])


@pytest.mark.scenario(
    feature="seo-performance-accessibility",
    journey="audit-seo-rendered-dom",
    scenario_id="seo-performance-accessibility.audit-rendered-seo-and-a11y",
    proves=["SEO audit surfaces edge-case findings from the rendered DOM."],
)
def test_seo_edge_real(page):
    """The SEO audit detects edge cases: pixel-width estimate of the title,
    duplicated h1s, invalid JSON-LD and incomplete Product."""
    c, base = page
    nav.navigate(c, f"{base}/seo-edge.html")
    res = audit.seo(c)
    #: the title's width is estimated in pixels, beyond a simple character count
    assert res["title_px_estimate"] > 0
    #: each trap set by the fixture surfaces as an explicit, actionable finding
    assert "duplicate h1: duplicate product" in res["findings"]
    assert "invalid JSON-LD" in res["findings"]
    assert "incomplete Product JSON-LD (sku or name required)" in res["findings"]


def test_origin_guard_cli_real(managed_cli_session, fixtures_http, evidence_case):
    """The supervised session's origin guard blocks any navigation outside
    the authorized origins, via the CLI contract's error channel."""
    manifest, path = managed_cli_session
    cli_json(managed_cli_session, "goto", f"{fixtures_http.base_url}/index.html")
    proc = run_cli(manifest, path, "goto", "https://blocked.example/")
    attach_cli_run(evidence_case, "goto-origin-rejected", proc)
    with CDPClient(manifest.websocket_url, timeout=10) as client:
        attach_screenshot(evidence_case, client, "origin-guard-final")
    #: navigating to a forbidden origin fails with a runtime error and an explicit denial
    assert proc.returncode == 1
    assert "origin rejected" in proc.stderr


def test_metrics_real(page):
    """Chrome's performance metrics are collected on a real page with live
    values, not complacent zeros."""
    c, base = page
    nav.navigate(c, f"{base}/index.html")
    res = audit.metrics(c)
    #: non-zero DOM nodes, documents and JS heap prove a real collection, not a stub
    assert res["Nodes"] > 0 and res["Documents"] > 0
    assert res["JSHeapUsedSize"] > 0


def test_pdf_real(page, tmp_path):
    """Printing via CDP produces a real, non-trivial PDF document on
    disk."""
    c, base = page
    nav.navigate(c, f"{base}/index.html")
    dest = tmp_path / "page.pdf"
    res = capture.pdf(c, str(dest))
    #: plausible size and %PDF- signature attest to a genuinely printed document
    assert res["bytes"] > 1000
    assert dest.read_bytes().startswith(b"%PDF-")


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="replay-flow",
    scenario_id="orchestration-control.orchestrate-replay-and-emulation",
    proves=[
        "Record then replay reconstructs a bounded flow and halts at the first divergence.",
    ],
)
def test_record_replay_real(chrome, fixtures_http, evidence_case, tmp_path, monkeypatch):
    """A recorded flow acts immediately and then replays in full on a
    blank tab; an altered journal triggers a detected divergence and a
    clean stop at the right event."""
    journal = tmp_path / "session.ndjson"
    base = fixtures_http.base_url
    context = OrchestrationContext.from_origins("http://127.0.0.1:*")
    monkeypatch.setenv("FORM_NAME", "Léo")
    tab = discovery.new_tab("127.0.0.1", chrome, "about:blank")
    try:
        with CDPClient(tab["webSocketDebuggerUrl"], timeout=15) as c:
            recording.record(
                c,
                str(journal),
                GotoAction(f"{base}/form.html"),
                context=context,
            )
            recording.record(
                c,
                str(journal),
                TypeAction("#name", "@env:FORM_NAME", clear=True),
                context=context,
            )
            recording.record(
                c,
                str(journal),
                ClickAction("#submit-btn"),
                context=context,
            )
            #: recording is not passive: each step acted on the page as it captured it
            assert js.get_text(c, "#result")["text"] == "OK:Léo"  # record really DID act
    finally:
        discovery.close_tab("127.0.0.1", chrome, tab["id"])
    # full replay on a blank tab: the flow reconstructs itself
    tab = discovery.new_tab("127.0.0.1", chrome, "about:blank")
    try:
        with CDPClient(tab["webSocketDebuggerUrl"], timeout=15) as c:
            res = recording.replay(c, str(journal), context=context)
            #: the replay reconstructs the three steps on its own and reaches the same final DOM
            assert res["ok"] is True and res["played"] == 3
            assert js.get_text(c, "#result")["text"] == "OK:Léo"
            attach_screenshot(evidence_case, c, "replay-final")
            if evidence_case is not None:
                # Intact replayable journal (.ndjson typed logs/internal): the
                # @env secret never appears in it, only the reference is persisted.
                evidence_case.attach_file(journal, "replayable-journal-ndjson", "logs")
            # altered journal (selector gone) -> divergence, clean stop
            journal.write_text(
                journal.read_text().replace("#submit-btn", "#gone"), encoding="utf-8"
            )
            broken = recording.replay(c, str(journal), context=context)
            #: the divergence is localized to the altered event and the
            #: replay stops right there instead of continuing blindly
            assert broken["ok"] is False and broken["played"] == 2
            assert broken["divergence"].startswith("event 2:")
            if evidence_case is not None:
                # Divergence result: clean stop at the altered event (played=2),
                # readable proof of refusing to replay blindly after a broken journal.
                evidence_case.attach_json("replay-divergence", broken)
    finally:
        discovery.close_tab("127.0.0.1", chrome, tab["id"])


def test_emulate_composed_action_real(chrome, fixtures_http, evidence_case):
    """Mobile emulation applied in the same CDP connection as the composed
    action is visible to the page during the goto (device and user-agent)."""
    # Acting under emulation = an action in the SAME connection (the
    # overrides die with it): the page sees the mobile device during the goto.
    tab = discovery.new_tab("127.0.0.1", chrome, "about:blank")
    try:
        with CDPClient(tab["webSocketDebuggerUrl"], timeout=15) as c:
            emulation.emulate(c, "mobile")
            result = actions.run_action(c, GotoAction(f"{fixtures_http.base_url}/index.html"))
            #: the page loaded under emulation sees the mobile preset's screen and user-agent
            assert result["ok"] is True
            assert js.evaluate(c, "screen.width") == 390
            assert "cdpx-mobile" in js.evaluate(c, "navigator.userAgent")
            attach_screenshot(evidence_case, c, "mobile-final")
    finally:
        discovery.close_tab("127.0.0.1", chrome, tab["id"])


def test_emulate_mobile_and_reset_real(chrome, fixtures_http, evidence_case):
    """Two properties of emulate proven against real Chrome: --reset
    restores BOTH device AND user-agent within the connection, and the
    overrides die with the CDP connection — an isolated invocation does not
    pollute the page."""
    # Semantics proven against real Chrome:
    # 1. intra-connection, `--reset` restores BOTH device AND user-agent
    #    including the mobile preset's user agent;
    # 2. emulation overrides die with the CDP connection — an isolated cdpx
    #    invocation therefore does NOT leave the page emulated behind it
    #    (hence the composed form `emulate <preset> -- <action>`).
    tab = discovery.new_tab("127.0.0.1", chrome, "about:blank")
    try:
        with CDPClient(tab["webSocketDebuggerUrl"], timeout=15) as c:
            nav.navigate(c, f"{fixtures_http.base_url}/index.html")
            initial = js.evaluate(c, "screen.width")
            emulation.emulate(c, "mobile")
            #: the mobile preset is effective on the page's side, screen and user-agent included
            assert js.evaluate(c, "screen.width") == 390
            assert "cdpx-mobile" in js.evaluate(c, "navigator.userAgent")
            emulation.emulate(c, reset=True)
            #: --reset restores both dimensions, including the user agent
            assert js.evaluate(c, "screen.width") == initial
            assert "cdpx-mobile" not in js.evaluate(c, "navigator.userAgent")
            emulation.emulate(c, "mobile")  # reapply the override, then the connection closes
        with CDPClient(tab["webSocketDebuggerUrl"], timeout=15) as c:
            #: after the connection closes, the reapplied override is gone:
            #: no phantom emulation survives an isolated invocation
            assert js.evaluate(c, "screen.width") == initial  # died with the connection
            attach_screenshot(evidence_case, c, "final")
    finally:
        discovery.close_tab("127.0.0.1", chrome, tab["id"])


def materialize_scenario(template: str, base_url: str, tmp_path: Path) -> Path:
    src = SCENARIO_FIXTURES / template
    dest = tmp_path / template
    dest.write_text(src.read_text(encoding="utf-8").replace("__BASE_URL__", base_url), "utf-8")
    fragment_source = SCENARIO_FIXTURES / "fragments"
    if fragment_source.is_dir():
        shutil.copytree(fragment_source, tmp_path / "fragments", dirs_exist_ok=True)
    return dest


def run_scenario_cli(
    session: tuple[SessionManifest, Path],
    scenario: Path,
    *,
    timeout: float = 10.0,
) -> tuple[int, dict, str]:
    manifest, path = session
    proc = run_cli(
        manifest,
        path,
        "--timeout",
        str(timeout),
        "scenario",
        "run",
        str(scenario),
        "--settle",
        "0.5",
        timeout=max(timeout * 8, 20),
    )
    payload = json.loads(proc.stdout) if proc.stdout else {}
    return proc.returncode, payload, proc.stderr


def attach_scenario_run(evidence_case, result: dict, label: str) -> None:
    if evidence_case is None:
        return
    evidence_case.attach_json(label, result, f"{label}.json")
    for artifact in result.get("artifacts", []):
        path = Path(artifact["path"])
        if path.exists():
            evidence_case.attach_file(
                path,
                f"{label}-{artifact['label']}-{artifact['type']}",
                "json" if artifact["type"] == "vitals" else artifact["type"],
            )


def scenario_artifact_json(result: dict, kind: str) -> dict:
    artifact = next(item for item in result["artifacts"] if item["type"] == kind)
    return json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="scenario-run",
    scenario_id="orchestration-control.run-declarative-business-scenario-in-chrome",
    proves=[
        "A YAML scenario drives a real browser through form navigation and interaction.",
        "Checkpoint and final artifacts are collected as proof files.",
    ],
)
def test_declarative_scenario_static_form_real(
    managed_cli_session, fixtures_http, tmp_path, evidence_case, monkeypatch
):
    """A declarative YAML scenario drives a real browser (navigation +
    form) to a pass verdict, collecting the checkpoint and end-of-flow
    artifacts as proof."""
    monkeypatch.setenv("E2E_FORM_NAME", "Leo")
    scenario = materialize_scenario("static_form_pass.yml", fixtures_http.base_url, tmp_path)
    code, result, err = run_scenario_cli(managed_cli_session, scenario)

    attach_scenario_run(evidence_case, result, "static-form-scenario")
    #: the business scenario ends with the expected verdict, with diagnostics attached on failure
    assert code == 0, f"stderr={err}\nresult={json.dumps(result, ensure_ascii=False, indent=2)}"
    assert result["verdict"] == "pass"
    #: the real-browser journey was compiled from the reusable interaction
    #: fragment, and its qualified labels survive into the evidence result
    assert any(step["label"] == "form.submit" for step in result["steps"])
    assert any(
        dependency["path"] == "fragments/static_form_interaction.yml"
        for dependency in result["composition"]["dependencies"]
    )
    #: the checkpoint and end-of-flow visual proofs are indeed collected
    assert any(artifact["label"] == "form_page" for artifact in result["artifacts"])
    assert any(artifact["label"] == "final" for artifact in result["artifacts"])


@pytest.mark.scenario(
    feature="seo-performance-accessibility",
    journey="measure-vitals",
    scenario_id="seo-performance-accessibility.attribute-late-cls-and-block-cause",
    target="chrome",
    proof_level="runtime",
    proves=[
        "A scenario attributes a late layout shift after scroll without raw CDP access.",
        "A scenario-scoped blocking rule proves causality and reports its effective match.",
    ],
)
def test_scenario_attributes_late_cls_and_proves_blocked_control(
    managed_cli_session, fixtures_http, tmp_path, evidence_case
):
    """The causal proof is repeated: two active runs and two blocked runs
    must agree, so the verdict does not rest on a single lucky measurement."""
    active_path = materialize_scenario(
        "vitals_journey_active.yml", fixtures_http.base_url, tmp_path
    )
    blocked_path = materialize_scenario(
        "vitals_journey_blocked.yml", fixtures_http.base_url, tmp_path
    )
    active_runs = []
    blocked_runs = []
    for repetition in range(2):
        active_code, active, active_err = run_scenario_cli(
            managed_cli_session, active_path, timeout=5
        )
        attach_scenario_run(evidence_case, active, f"vitals-journey-active-{repetition}")
        assert active_code == 0, active_err
        active_vitals = scenario_artifact_json(active, "vitals")
        assert active_vitals["status"] == "measured"
        assert active_vitals["metrics"]["cls"]["value"] > 0
        active_cls = active_vitals["metrics"]["cls"]
        assert active_cls["raw_sum"] >= active_cls["value"]
        active_window = active_vitals["metrics"]["cls"]["winning_window"]
        assert active_window is not None
        sources = [source for entry in active_window["entries"] for source in entry["sources"]]
        assert any(
            source["node"] and source["node"]["id"] == "shifted-content" for source in sources
        )
        #: the journey document was instrumented from its first script
        assert active_vitals["collector"]["arm_scope"] == "document-start"
        #: each proof is bound to the journey's document
        assert active_vitals["document"]["requested_url"].endswith("/vitals-journey.html")
        assert active_vitals["document"]["document_url"].endswith("/vitals-journey.html")
        assert active_vitals["document"]["navigation_source"] == "goto"
        #: the artifact is self-sufficient about the measurement conditions
        environment = active_vitals["measurement_environment"]
        assert environment["emulation"] is None
        assert environment["interception_active"] is False
        assert isinstance(environment["scenario_sha256"], str) and environment["scenario_sha256"]
        active_runs.append(active_vitals["metrics"])

        blocked_code, blocked, blocked_err = run_scenario_cli(
            managed_cli_session, blocked_path, timeout=5
        )
        attach_scenario_run(evidence_case, blocked, f"vitals-journey-blocked-{repetition}")
        assert blocked_code == 0, blocked_err
        blocked_vitals = scenario_artifact_json(blocked, "vitals")
        assert blocked_vitals["status"] == "measured"
        assert blocked_vitals["metrics"]["cls"]["value"] == 0
        assert blocked_vitals["measurement_environment"]["interception_active"] is True
        assert blocked["interception"]["matched_count"] == 1
        assert blocked["interception"]["effective_count"] == 1
        assert any(hit["action"] == "block" for hit in blocked["interception"]["hits"])
        blocked_runs.append(blocked_vitals["metrics"])

    #: the repeated control/variant runs agree: the causal contrast is stable
    assert all(run["cls"]["value"] > 0 for run in active_runs)
    assert all(run["cls"]["value"] == 0 for run in blocked_runs)


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="scenario-run",
    scenario_id="orchestration-control.run-declarative-business-scenario-in-chrome",
    proves=[
        "A YAML scenario returns one fail verdict when console and network assertions fail.",
        "Failure evidence still includes checkpoint and final artifacts.",
    ],
)
def test_declarative_scenario_static_observability_fail_real(
    managed_cli_session, fixtures_http, tmp_path, evidence_case
):
    """When the observability assertions (console, network) fail, the
    scenario renders a single fail verdict with identifiable findings,
    without breaking proof collection."""
    scenario = materialize_scenario(
        "static_observability_fail.yml", fixtures_http.base_url, tmp_path
    )
    code, result, _ = run_scenario_cli(managed_cli_session, scenario)

    attach_scenario_run(evidence_case, result, "static-observability-scenario")
    #: the business failure uses the runtime error channel with an explicit verdict
    assert code == 1
    assert result["verdict"] == "fail"
    #: each violated assertion produces its coded finding, usable by a machine
    assert {finding["code"] for finding in result["findings"]} >= {
        "assertion_no_console_errors",
        "assertion_network_errors_max",
    }


@pytest.mark.scenario(
    feature="seo-performance-accessibility",
    journey="audit-seo-rendered-dom",
    scenario_id="seo-performance-accessibility.audit-rendered-seo-and-a11y",
    proves=["SEO audit stays clean on a healthy page and flags a broken one."],
)
def test_seo_audit_real(page):
    """The SEO audit returns a clean report on a healthy page (JSON-LD
    parsing included) and flags the defects of a broken one."""
    c, base = page
    nav.navigate(c, f"{base}/seo.html")
    res = audit.seo(c)
    #: the healthy reference page triggers no false positive and its JSON-LD is parsed correctly
    assert res["findings"] == []
    assert res["jsonld"][0]["sku"] == "FIX-001"
    nav.navigate(c, f"{base}/seo-broken.html")
    broken = audit.seo(c)
    #: the same audit on the broken page detects the duplicate h1
    assert "2 h1 (expected: 1)" in broken["findings"]


def test_cookies_and_storage_real(page):
    """Cookies set by the page are readable via CDP and localStorage comes
    out masked by default, unmasking staying an explicit choice."""
    c, base = page
    nav.navigate(c, f"{base}/storage.html")
    cookies = state.get_cookies(c, show_values=True)["cookies"]
    #: the cookie created in JavaScript by the page is visible via CDP
    assert any(ck["name"] == "jsCookie" for ck in cookies)
    storage = state.get_storage(c, "local")
    #: by default the storage value is masked, with the flag that announces it
    assert storage["entries"].get("cdpx-key") == "***"
    assert storage["values_masked"] is True
    shown = state.get_storage(c, "local", show_values=True)
    #: explicit unmasking returns the real value set by the fixture
    assert shown["entries"].get("cdpx-key") == "cdpx-value"


def test_screenshot_real(page, tmp_path, evidence_case):
    """The screenshot command writes a real, non-trivial PNG from a page
    loaded in Chrome."""
    c, base = page
    nav.navigate(c, f"{base}/index.html")
    out = tmp_path / "e2e.png"
    res = capture.screenshot(c, str(out))
    if evidence_case is not None:
        evidence_case.attach_screenshot(out, "screenshot-command")
    #: the size and PNG signature attest to an image genuinely captured
    assert res["bytes"] > 1000
    assert out.read_bytes().startswith(b"\x89PNG")


def test_full_page_screenshot_captures_long_page(page, tmp_path, evidence_case):
    """The full-page capture embeds content beyond the viewport: it is
    strictly heavier than the standard capture of the same long page."""
    c, base = page
    nav.navigate(c, f"{base}/long.html")
    normal = tmp_path / "normal.png"
    full = tmp_path / "full.png"
    normal_res = capture.screenshot(c, str(normal))
    full_res = capture.screenshot(c, str(full), full_page=True)
    if evidence_case is not None:
        evidence_case.attach_screenshot(normal, "normal-screenshot")
        evidence_case.attach_screenshot(full, "full-page-screenshot")
    #: the full-page version's extra weight proves the offscreen content is
    #: indeed included, and the file stays a valid PNG
    assert full_res["full_page"] is True
    assert full_res["bytes"] > normal_res["bytes"]
    assert full.read_bytes().startswith(b"\x89PNG")


def _png_size(path: Path) -> tuple[int, int]:
    header = path.read_bytes()[:24]
    assert header.startswith(b"\x89PNG\r\n\x1a\n")
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


def test_screenshot_element_and_region_crops_real(page, tmp_path, evidence_case):
    """Element and region captures crop real Chrome pixels to the CSS box:
    the PNG dimensions equal the element box plus padding, including an
    element below the fold, and the page scroll position is untouched."""
    c, base = page
    nav.navigate(c, f"{base}/capture.html")
    dpr = js.evaluate(c, "window.devicePixelRatio")
    card = tmp_path / "card.png"
    res = capture.screenshot(c, str(card), selector="#card", padding=10)
    assert res["clip"] == {"x": 30.0, "y": 20.0, "width": 260.0, "height": 140.0}
    assert _png_size(card) == (round(260 * dpr), round(140 * dpr))
    below = tmp_path / "below.png"
    capture.screenshot(c, str(below), selector="#offscreen")
    assert _png_size(below) == (round(200 * dpr), round(80 * dpr))
    region = tmp_path / "region.png"
    capture.screenshot(c, str(region), clip=(0, 0, 120, 60))
    assert _png_size(region) == (round(120 * dpr), round(60 * dpr))
    assert js.evaluate(c, "window.scrollY") == 0
    if evidence_case is not None:
        evidence_case.attach_screenshot(card, "element-screenshot")


@pytest.mark.scenario(
    feature="browser-capture-observability",
    journey="capture-page",
    scenario_id="browser-capture-observability.prepare-deterministic-capture",
    proves=["Real Chrome hides, masks and settles animations before a capture."],
)
def test_capture_preparation_hides_masks_and_settles_real(page, tmp_path, evidence_case):
    """In real Chrome, hide keeps the layout but makes matches invisible
    (including elements added later), mask paints an opaque box exactly over
    the element, and disable_animations leaves no running animation."""
    c, base = page
    nav.navigate(c, f"{base}/capture.html")
    assert js.evaluate(c, "document.getAnimations().length") >= 1
    hidden = capture.apply_capture_style(c, "hide", (".toast",))
    assert hidden == {"kind": "hide", "matched": 1, "selectors": 1}
    late_visibility = js.evaluate(
        c,
        "(() => { const t = document.createElement('div'); t.className = 'toast';"
        " document.body.appendChild(t); return getComputedStyle(t).visibility; })()",
    )
    assert late_visibility == "hidden"
    masked = capture.apply_capture_style(c, "mask", ("#avatar",), color="#000000")
    assert masked["matched"] == 1
    box = json.loads(
        js.evaluate(
            c,
            "JSON.stringify((() => { const m = document.querySelector('#cdpx-capture-masks div');"
            " const r = m.getBoundingClientRect(); return {x: r.x, y: r.y, w: r.width,"
            " h: r.height, bg: getComputedStyle(m).backgroundColor}; })())",
        )
    )
    assert box == {"x": 400, "y": 30, "w": 64, "h": 64, "bg": "rgb(0, 0, 0)"}
    settled = capture.apply_capture_style(c, "disable_animations")
    assert settled["matched"] >= 1
    running = "document.getAnimations().filter(a => a.playState === 'running').length"
    assert js.evaluate(c, running) == 0
    shot = tmp_path / "prepared.png"
    capture.screenshot(c, str(shot), clip=(300, 0, 200, 120))
    if evidence_case is not None:
        evidence_case.attach_screenshot(shot, "prepared-capture")


def test_declarative_scenario_freezes_clock_and_runs_init_script_real(page, tmp_path):
    """In real Chrome the frozen clock and the init script run before the
    page's own inline script, Dates built from arguments still work, and
    the registrations no longer apply once the run has returned."""
    c, base = page
    (tmp_path / "seed.js").write_text("window.__cdpxSeed = 42;\n", encoding="utf-8")
    (tmp_path / "scenario.yml").write_text(
        f"""
name: frozen_clock_real
context:
  base_url: {base}
  clock: {{frozen_at: "2026-03-01T08:30:00Z", timezone: Asia/Tokyo}}
  init_scripts: [seed.js]
steps:
  - goto: /capture.html
assertions:
  - text_contains: ["#rendered-at", "2026-03-01T08:30:00.000Z"]
  - text_contains: ["#seed", "42"]
""",
        encoding="utf-8",
    )
    scenario = scenarios.load(tmp_path / "scenario.yml", root=tmp_path)
    result = scenarios.run(
        c,
        scenario,
        evidence_root=tmp_path / "evidence",
        context=OrchestrationContext.from_origins("http://127.0.0.1:*"),
        settle=0,
    )
    assert result["verdict"] == "pass", result["findings"]
    probe = json.loads(
        js.evaluate(
            c,
            "JSON.stringify({now: Date.now(), call: typeof Date(), year: new Date(2020, 0, 1)"
            ".getFullYear(), inst: new Date() instanceof Date, parsed: Date.parse("
            "'2000-01-01T00:00:00Z'), tz: Intl.DateTimeFormat().resolvedOptions().timeZone})",
        )
    )
    assert probe == {
        "now": 1772353800000,
        "call": "string",
        "year": 2020,
        "inst": True,
        "parsed": 946684800000,
        "tz": "Asia/Tokyo",
    }
    nav.navigate(c, f"{base}/capture.html")
    assert js.evaluate(c, "Date.now()") != 1772353800000
    assert js.evaluate(c, "String(window.__cdpxSeed)") == "undefined"


def _run_clock_scenario(c, base, tmp_path, clock: str, steps: str) -> dict:
    tmp_path.mkdir()
    (tmp_path / "scenario.yml").write_text(
        f"""
name: clock_debounce_real
context:
  base_url: {base}
  clock: {clock}
steps:
  - goto: /clock.html
{steps}
""",
        encoding="utf-8",
    )
    scenario = scenarios.load(tmp_path / "scenario.yml", root=tmp_path)
    return scenarios.run(
        c,
        scenario,
        evidence_root=tmp_path / "evidence",
        context=OrchestrationContext.from_origins("http://127.0.0.1:*"),
        settle=0,
    )


def test_declarative_scenario_ticking_clock_lets_debounces_fire_real(page, tmp_path):
    """A Date.now()-based debounce never fires under the frozen clock, so a
    click that opens a modal does nothing (the Shopware admin case). The
    ticking clock starts at the same instant, then advances with real time:
    the debounce fires, and explicit-argument Dates stay untouched."""
    c, base = page
    epoch = 1772353800000
    frozen = _run_clock_scenario(
        c,
        base,
        tmp_path / "frozen",
        '{frozen_at: "2026-03-01T08:30:00Z"}',
        "  - click: '#open'\n  - wait_ms: 500",
    )
    assert frozen["verdict"] == "pass", frozen["findings"]
    assert js.evaluate(c, "document.getElementById('modal').hidden") is True
    assert js.evaluate(c, "Date.now()") == epoch

    ticking = _run_clock_scenario(
        c,
        base,
        tmp_path / "ticking",
        '{starts_at: "2026-03-01T08:30:00Z", timezone: Asia/Tokyo}',
        "  - click: '#open'\n  - wait_visible: '#modal'",
    )
    assert ticking["verdict"] == "pass", ticking["findings"]
    assert ticking["clock"] == {"starts_at": "2026-03-01T08:30:00Z", "timezone": "Asia/Tokyo"}
    started = js.evaluate(c, "Date.parse(document.getElementById('started-at').textContent)")
    assert epoch <= started < epoch + 5000
    first = js.evaluate(c, "Date.now()")
    time.sleep(0.2)
    probe = json.loads(
        js.evaluate(
            c,
            "JSON.stringify({now: Date.now(), implicit: new Date().getTime(),"
            " call: Date.parse(Date()), year: new Date(2020, 0, 1).getFullYear(),"
            " inst: new Date() instanceof Date, parsed: Date.parse('2000-01-01T00:00:00Z')})",
        )
    )
    assert started <= first < epoch + 60_000
    assert probe["now"] - first >= 150
    assert probe["now"] <= probe["implicit"] < probe["now"] + 1000
    # Date() has a one-second resolution string form.
    assert probe["now"] - 2000 <= probe["call"] <= probe["implicit"]
    assert probe["year"] == 2020 and probe["inst"] is True
    assert probe["parsed"] == 946684800000


@pytest.mark.scenario(
    feature="browser-capture-observability",
    journey="capture-page",
    scenario_id="browser-capture-observability.record-screencast-frames",
    proves=["Real Chrome streams acknowledged JPEG screencast frames until the stop."],
)
def test_screencast_records_acknowledged_frames_real(page, tmp_path, evidence_case):
    """Real Chrome keeps pushing frames only because each one is acknowledged
    while cdpx reads the socket: an animated page yields several valid JPEG
    frames with increasing timestamps, and stopping ends the stream."""
    from cdpx.artifacts import SecureArtifactWriter
    from cdpx.primitives import screencast

    c, base = page
    writer = SecureArtifactWriter(tmp_path, "screencast-e2e")
    recorder = screencast.Screencast(
        c, writer, "motion", options=screencast.ScreencastOptions(max_width=640, max_frames=50)
    )
    recorder.start()
    nav.navigate(c, f"{base}/capture.html")
    c.settle(1.5)
    entry = recorder.stop()
    manifest = json.loads((writer.run_dir / entry.path).read_text(encoding="utf-8"))
    assert manifest["frame_count"] >= 3, manifest
    stamps = [frame["timestamp"] for frame in manifest["frames"]]
    assert stamps == sorted(stamps)
    first = writer.run_dir / "motion" / manifest["frames"][0]["file"]
    assert first.read_bytes().startswith(b"\xff\xd8")
    c.settle(0.3)
    assert len(list((writer.run_dir / "motion").glob("frame-*"))) == manifest["frame_count"]


@pytest.mark.scenario(
    feature="dom-interaction",
    journey="submit-form",
    scenario_id="dom-interaction.scroll-into-view-real",
    proves=["Real Chrome reveals a card instantly and scrolls a panel independently."],
)
def test_scroll_cli_reveals_card_and_scrolls_container_real(cli_page, evidence_case):
    """In real Chrome, `cdpx scroll` brings a card below the fold into view
    instantly despite a page-level `scroll-behavior: smooth`, the page
    observes the scroll (IntersectionObserver, scroll listener), and a
    scrollable panel moves by a delta and to its bottom while the window
    stays put."""
    manifest, path, base = cli_page
    session = (manifest, path)
    cli_json(session, "goto", f"{base}/scroll.html")
    revealed = cli_json(session, "scroll", "--selector", "#card")
    #: start alignment puts the card top at the viewport top, read
    #: synchronously: no smooth animation is left running
    assert revealed["mode"] == "into_view" and revealed["moved"] is True
    assert revealed["y"] == 2000 and revealed["rect"]["y"] == 0
    assert revealed["in_viewport"] is True
    cli_json(session, "wait", "body[data-card=seen][data-scrolled=yes]")
    attach_cli_screenshot(evidence_case, session, "card-in-view")

    centered = cli_json(session, "scroll", "--selector", "#card", "--block", "center")
    rect = centered["rect"]
    viewport_height = cli_json(session, "eval", "window.innerHeight")["value"]
    assert abs(rect["y"] + rect["height"] / 2 - viewport_height / 2) <= 1

    panel = cli_json(session, "scroll", "--by", "0,300", "--container", "#panel")
    assert panel["container"] == "#panel" and panel["y"] == 300 and panel["max_y"] > 300
    bottom = cli_json(session, "scroll", "--to", "bottom", "--container", "#panel")
    assert bottom["y"] == bottom["max_y"] == panel["max_y"]
    page_offset = cli_json(session, "eval", "window.scrollY")["value"]
    assert abs(page_offset - centered["y"]) <= 1

    top = cli_json(session, "scroll", "--to", "top")
    assert top["y"] == 0 and top["moved"] is True
    still = cli_json(session, "scroll", "--by=0,-50")
    assert still["y"] == 0 and still["moved"] is False
    end = cli_json(session, "scroll", "--to", "bottom")
    assert end["y"] == end["max_y"] > 2000

    #: a matched element that cannot appear in a capture is never reported
    #: in the viewport: display:none through an ancestor, visibility hidden
    for selector in ("#nested", "#ghost"):
        hidden = cli_json(session, "scroll", "--selector", selector)
        assert hidden["in_viewport"] is False, (selector, hidden)


def test_wait_hidden_then_hover_real(page):
    """In real Chrome, wait --hidden returns once the overlay stops
    rendering, after which hover reaches a disabled control: `:hover` styles
    and mouseenter handlers react to the trusted pointer."""
    from cdpx.primitives import inputs

    c, base = page
    nav.navigate(c, f"{base}/capture.html")
    with pytest.raises(inputs.ElementNotInteractable, match="covered"):
        inputs.hover(c, "#help")
    hidden = nav.wait_for_hidden(c, "#loader", timeout=5)
    assert hidden["hidden"] is True and hidden["attached"] is True
    assert hidden["elapsed_ms"] > 0
    result = inputs.hover(c, "#help")
    assert result["hovered"] is True
    assert js.evaluate(c, "document.body.dataset.tooltip") == "shown"
    assert js.evaluate(c, "getComputedStyle(document.querySelector('#help')).backgroundColor") == (
        "rgb(1, 2, 3)"
    )


@pytest.mark.scenario(
    feature="browser-navigation",
    journey="open-page",
    scenario_id="browser-navigation.return-on-same-document-navigation",
    proves=["Real Chrome returns from a hash-route goto without waiting for load."],
)
def test_goto_hash_route_returns_without_waiting_for_load_real(page):
    """Regression: a goto that only changes the fragment (SPA hash route,
    e.g. Shopware Administration `#/sw/product/index`) used to wait for a
    load event that never fires and time out."""
    c, base = page
    nav.navigate(c, f"{base}/capture.html")
    res = nav.navigate(c, f"{base}/capture.html#/sw/product/index", timeout=5)
    assert res["ok"] is True and res.get("same_document") is True
    assert res["elapsed_ms"] < 2000
    assert js.evaluate(c, "location.hash") == "#/sw/product/index"


def test_json_endpoint_reachable_from_page(page):
    """The fixture server is reachable from the page's context: a real
    same-origin fetch succeeds and returns the expected JSON."""
    c, base = page
    nav.navigate(c, f"{base}/index.html")
    raw = js.evaluate(c, f"fetch('{base}/api/json').then(r => r.text())", await_promise=True)
    #: the response parsed from the page proves the full fetch -> fixture server chain
    assert json.loads(raw)["ok"] is True
