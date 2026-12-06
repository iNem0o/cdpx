"""Declarative business scenario runner.

A scenario is a bounded YAML orchestration layer over existing cdpx primitives.
It deliberately reuses the primitive contracts instead of becoming a shell-like
macro language.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from cdpx.action_model import (
    BrowserAction,
    ClickAction,
    EvalAction,
    GotoAction,
    HoverAction,
    KeyAction,
    ScrollAction,
    TypeAction,
    ViewportAction,
    scroll_action,
)
from cdpx.artifacts import ArtifactClassification, ArtifactEntry, SecureArtifactWriter
from cdpx.cdp_types import CDPEvent
from cdpx.client import CDPClient, CDPError, CDPTimeout
from cdpx.orchestration import OrchestrationContext
from cdpx.policy import PolicyError, action_authority, assert_url_allowed, parse_exact_origin
from cdpx.primitives import (
    actions,
    capture,
    dev,
    diagnostics,
    emulation,
    inputs,
    interception,
    js,
    nav,
    profiler,
    screencast,
)
from cdpx.runtime_config import ConfigurationError, interpolate_environment_text
from cdpx.security import (
    MASK,
    RedactionContext,
    redact_headers,
    redact_text,
    redact_tree,
    redact_url,
)

STEP_ACTIONS = {
    "goto",
    "wait_visible",
    "wait_hidden",
    "click",
    "hover",
    "scroll",
    "type",
    "frame_type",
    "key",
    "eval",
    "wait_text",
    "wait_ms",
    "viewport",
    "hide",
    "mask",
    "disable_animations",
    "screencast_start",
    "screencast_stop",
}
SCREENCAST_VERBS = {"screencast_start", "screencast_stop"}
STEP_KEYS = STEP_ACTIONS | {"label", "capture"}
#: Browser-free authority classification used by ``scenario validate``. It
#: mirrors ``policy.action_authority`` for the materialized actions so the
#: static plan never under-reports what ``scenario run`` will require.
STEP_AUTHORITY = {
    "click": "interaction",
    "hover": "interaction",
    "scroll": "interaction",
    "type": "interaction",
    "frame_type": "interaction",
    "key": "interaction",
    "eval": "privileged",
    "viewport": "privileged",
    # Capture preparation rewrites the page's presentation (stylesheet rule,
    # overlay boxes, settled animations). It runs a closed template, but it
    # still mutates the document, so it stays behind the same boundary as
    # eval and emulation.
    "hide": "privileged",
    "mask": "privileged",
    "disable_animations": "privileged",
}
ASSERTIONS = {"no_console_errors", "network_errors_max", "text_contains"}
ARTIFACTS = {"screenshot", "console", "network", "profiler", "vitals"}
MAX_WAIT_MS = 60_000
MAX_INTERCEPTION_HITS = 200
PROFILER_RESOURCE_TYPES = {"document", "xhr", "fetch"}
_HTTP_METHOD_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
MAX_INIT_SCRIPTS = 10
#: Upper bound of an exported eval result once serialized as compact JSON.
MAX_EXPORTED_EVAL_BYTES = 65_536
MAX_INIT_SCRIPT_BYTES = 1_000_000
CONTEXT_KEYS = {"base_url", "emulation", "intercept", "clock", "init_scripts"}
SCENARIO_SCHEMA = "cdpx.scenario/v1"
FRAGMENT_SCHEMA = "cdpx.scenario-fragment/v1"
VALIDATION_SCHEMA = "cdpx.scenario-validation/v1"
ACTION_ERRORS = (
    ValueError,
    TimeoutError,
    CDPError,
    CDPTimeout,
    js.JSException,
    inputs.ElementNotFound,
)


class ScenarioUsageError(ValueError):
    """Invalid scenario file or CLI-level scenario invocation."""


class ProfilerRequestNotFound(ValueError):
    """No observed profiler response matched an explicit request selector."""


@dataclass(frozen=True)
class IncludeSite:
    path: str
    step: int

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "step": self.step}


@dataclass(frozen=True)
class StepSource:
    path: str
    step: int
    include_chain: tuple[IncludeSite, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "step": self.step,
            "include_chain": [site.as_dict() for site in self.include_chain],
        }


@dataclass(frozen=True)
class ScenarioDependency:
    path: str
    sha256: str
    kind: Literal["scenario", "fragment", "init_script"]

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "sha256": self.sha256, "kind": self.kind}


@dataclass(frozen=True)
class InitScript:
    """A workspace-local script run before page scripts of every document.

    Only the logical path and SHA-256 ever reach outputs; the source stays in
    memory for ``Page.addScriptToEvaluateOnNewDocument``.
    """

    path: str
    sha256: str
    source: str = field(repr=False)

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "sha256": self.sha256}


@dataclass(frozen=True)
class ClockSpec:
    """Scenario clock: ``frozen_at`` pins "now", ``starts_at`` lets it tick."""

    frozen_at: str | None = None
    epoch_ms: int | None = None
    timezone: str | None = None
    starts_at: str | None = None

    @property
    def mode(self) -> str | None:
        if self.epoch_ms is None:
            return None
        return "ticking" if self.starts_at is not None else "frozen"

    def as_dict(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in (
                ("frozen_at", self.frozen_at),
                ("starts_at", self.starts_at),
                ("timezone", self.timezone),
            )
            if value is not None
        }


@dataclass(frozen=True)
class ScenarioComposition:
    entrypoint: str
    sha256: str
    dependencies: tuple[ScenarioDependency, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "entrypoint": self.entrypoint,
            "sha256": self.sha256,
            "dependencies": [dependency.as_dict() for dependency in self.dependencies],
        }


@dataclass(frozen=True)
class ProfilerRequestSelector:
    url_prefix: str | None = None
    resource_type: Literal["document", "xhr", "fetch"] | None = None
    method: str | None = None

    def as_dict(self) -> dict[str, str]:
        return {
            key: value
            for key, value in (
                ("url_prefix", self.url_prefix),
                ("resource_type", self.resource_type),
                ("method", self.method),
            )
            if value is not None
        }


@dataclass(frozen=True)
class ProfilerCapture:
    panels: tuple[str, ...] | None = None
    request: ProfilerRequestSelector | None = None


@dataclass(frozen=True)
class ScreenshotCapture:
    """Structured screenshot capture: one element, one region or the full page."""

    selector: str | None = None
    clip: tuple[float, float, float, float] | None = None
    padding: float = 0.0
    full_page: bool = False


@dataclass(frozen=True)
class CaptureSpec:
    kind: str
    profiler: ProfilerCapture | None = None
    screenshot: ScreenshotCapture | None = None


@dataclass
class ScenarioStep:
    index: int
    verb: str
    value: Any
    label: str
    capture: list[CaptureSpec] = field(default_factory=list)
    source: StepSource | None = None


@dataclass
class Scenario:
    name: str
    base_url: str
    emulation: str | None
    intercept_rules: tuple[str, ...]
    steps: list[ScenarioStep]
    assertions: list[dict[str, Any]]
    artifacts: list[CaptureSpec]
    composition: ScenarioComposition | None = None
    clock: ClockSpec | None = None
    init_scripts: tuple[InitScript, ...] = ()

    @property
    def document_preparation(self) -> bool:
        """Whether the run alters every document before its own scripts run."""
        return self.clock is not None or bool(self.init_scripts)


@dataclass(frozen=True)
class ScenarioOperation:
    step: ScenarioStep
    action: BrowserAction | None = None
    wait_kind: Literal["visible", "hidden", "text", "delay"] | None = None
    selector: str | None = None
    expected: str | None = None
    delay_ms: int = 0
    frame_origin: str | None = None
    frame_candidates: tuple[tuple[str, str, str], ...] = ()
    frame_mode: str = "insert_text"
    frame_key_delay_ms: int = 0
    style_kind: str | None = None
    style_selectors: tuple[str, ...] = ()
    style_color: str = capture.DEFAULT_MASK_COLOR
    screencast_options: screencast.ScreencastOptions | None = None


@dataclass(frozen=True)
class PreparedScenario:
    scenario: Scenario
    context: OrchestrationContext
    operations: tuple[ScenarioOperation, ...]


@dataclass
class ScenarioRun:
    name: str
    evidence_dir: Path
    writer: SecureArtifactWriter = field(repr=False)
    findings: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    #: Document binding of the current measurement target, kept separately:
    #: the URL requested by the last goto, the URL actually displayed, and
    #: how the displayed document was reached (goto | click | redirect |
    #: current-document) with the step that produced it.
    last_requested_url: str | None = None
    last_document_url: str | None = None
    last_navigation_source: str = "current-document"
    last_navigation_step: str | None = None
    composition: ScenarioComposition | None = None
    interception_rules: tuple[str, ...] = ()
    interception_hits: list[dict[str, Any]] = field(default_factory=list)
    interception_count: int = 0
    interception_matched_count: int = 0
    interception_effective_count: int = 0
    vitals_handle: dict[str, Any] = field(default_factory=dict)
    browser_version: str | None = None
    #: Origin policy and reproduction conditions embedded in vitals artifacts.
    allowed_origins: tuple[str, ...] = ()
    measurement_environment: dict[str, Any] | None = None
    clock: dict[str, Any] | None = None
    init_scripts: list[dict[str, str]] = field(default_factory=list)
    screencast_recorder: screencast.Screencast | None = None
    screencast_label: str | None = None

    def finding(
        self,
        code: str,
        message: str,
        *,
        severity: str = "error",
        step: str | None = None,
    ) -> None:
        item = {"severity": severity, "code": code, "message": message}
        if step:
            item["step"] = step
        self.findings.append(item)

    @property
    def verdict(self) -> str:
        return "fail" if any(f["severity"] == "error" for f in self.findings) else "pass"

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "name": self.name,
            "verdict": self.verdict,
            "findings": self.findings,
            "evidence_dir": str(self.evidence_dir),
            "steps": self.steps,
            "assertions": self.assertions,
            "artifacts": self.artifacts,
        }
        if self.composition is not None:
            result["composition"] = self.composition.as_dict()
        if self.clock is not None:
            result["clock"] = self.clock
        if self.init_scripts:
            result["init_scripts"] = self.init_scripts
        if self.interception_rules:
            result["interception"] = {
                "rules": list(self.interception_rules),
                "hits": self.interception_hits,
                "count": self.interception_count,
                "hits_truncated": self.interception_count > len(self.interception_hits),
                "matched_count": self.interception_matched_count,
                "effective_count": self.interception_effective_count,
            }
        return result


class PassiveCollector:
    def __init__(self, context: OrchestrationContext) -> None:
        self.context = context
        self.redaction = context.redaction
        self.console_entries: list[dict[str, Any]] = []
        self.requests: dict[str, dict[str, Any]] = {}
        self.profiler_hits: list[dict[str, Any]] = []

    def enable(self, client: CDPClient) -> None:
        client.send("Runtime.enable")
        client.send("Network.enable")
        self.drain(client, 0)

    def drain(self, client: CDPClient, settle: float) -> None:
        events = client.collect_events(
            settle,
            capture.CONSOLE_EVENTS + dev.NET_EVENTS + _NET_EVENTS,
        )
        self._ingest(events)

    def console(self) -> dict[str, Any]:
        errors = sum(
            1
            for entry in self.console_entries
            if entry["type"] == "error" or entry["kind"] == "exception"
        )
        return {
            "entries": self.console_entries,
            "count": len(self.console_entries),
            "errors": errors,
        }

    def network(self) -> dict[str, Any]:
        requests = list(self.requests.values())
        return {"requests": requests, "summary": _network_summary(requests)}

    def profiler(
        self,
        client: CDPClient,
        timeout: float,
        options: ProfilerCapture | None = None,
    ) -> dict[str, Any] | None:
        request = options.request if options is not None else None
        panels = (
            list(options.panels) if options is not None and options.panels is not None else None
        )
        if not self.profiler_hits:
            if request is not None:
                raise ProfilerRequestNotFound(_profiler_request_not_found(request))
            return None
        page_url = _current_url(client)
        if request is not None:
            hit = next(
                (
                    candidate
                    for candidate in reversed(self.profiler_hits)
                    if _matches_profiler_request(candidate, request)
                ),
                None,
            )
            if hit is None:
                raise ProfilerRequestNotFound(_profiler_request_not_found(request))
            selection = _profiler_selection("request_selector", hit, request=request)
        else:
            comparable_page_url = redact_url(
                page_url,
                context=self.redaction,
                path="$.network.url",
            )
            # Browser subresources (notably /favicon.ico) can also carry Symfony's
            # profiler headers. Prefer the hit for the document that is currently
            # displayed instead of blindly taking the most recent response. Hits
            # are normalized during comparison so query-string redaction does not
            # accidentally make the favicon win.
            hit = next(
                (
                    candidate
                    for candidate in reversed(self.profiler_hits)
                    if _same_page_url(candidate.get("url"), comparable_page_url)
                ),
                None,
            )
            if hit is None:
                hit = self.profiler_hits[-1]
                mode = "latest_observed"
            else:
                mode = "current_document"
            selection = _profiler_selection(mode, hit)
        report = profiler.collect_profiler_report(
            client,
            hit,
            panels=panels,
            timeout=timeout,
            context=self.context,
            page_url=page_url,
        )
        report["selection"] = selection
        return report

    def _ingest(self, events: list[CDPEvent]) -> None:
        self.console_entries.extend(
            capture.console_entries(
                _events(events, capture.CONSOLE_EVENTS),
                context=self.redaction,
            )
        )
        for ev in _events(events, _NET_EVENTS):
            params = ev.get("params", {})
            request_id = params.get("requestId")
            if not request_id:
                continue
            entry = self.requests.setdefault(request_id, {"requestId": request_id})
            if ev["method"] == "Network.requestWillBeSent":
                # On redirects this event describes the new request while the
                # redirectResponse belongs to the previous one. Capture its
                # profiler hit before replacing the request metadata.
                hit = dev.find_profiler_hit([ev], entry.get("url") or "")
                if hit:
                    self.profiler_hits.append(
                        _profiler_hit(
                            hit,
                            request_id=request_id,
                            method=entry.get("method"),
                            resource_type=entry.get("resourceType") or params.get("type"),
                        )
                    )
                request = params.get("request", {})
                request_url = request.get("url")
                entry["url"] = (
                    redact_url(request_url, context=self.redaction, path="$.network.url")
                    if isinstance(request_url, str)
                    else request_url
                )
                entry["method"] = request.get("method")
                entry["resourceType"] = params.get("type")
            elif ev["method"] == "Network.responseReceived":
                response = params.get("response", {})
                headers = redact_headers(
                    response.get("headers", {}),
                    context=self.redaction,
                    path="$.network.headers",
                )
                response_url = response.get("url")
                if isinstance(response_url, str):
                    entry["url"] = redact_url(
                        response_url,
                        context=self.redaction,
                        path="$.network.url",
                    )
                entry["status"] = response.get("status")
                entry["mimeType"] = response.get("mimeType")
                entry["headers"] = headers
                hit = dev.find_profiler_hit([ev], entry.get("url") or "")
                if hit:
                    self.profiler_hits.append(
                        _profiler_hit(
                            hit,
                            request_id=request_id,
                            method=entry.get("method"),
                            resource_type=params.get("type") or entry.get("resourceType"),
                        )
                    )
            elif ev["method"] == "Network.loadingFinished":
                entry["encodedBytes"] = params.get("encodedDataLength")
            elif ev["method"] == "Network.loadingFailed":
                entry["failed"] = params.get("errorText", "failed")


_NET_EVENTS = (
    "Network.requestWillBeSent",
    "Network.responseReceived",
    "Network.loadingFinished",
    "Network.loadingFailed",
)


def _same_page_url(candidate: Any, page_url: str) -> bool:
    if not isinstance(candidate, str):
        return False
    normalized_candidate = redact_url(candidate)
    normalized_page = redact_url(page_url)
    return (
        urllib.parse.urldefrag(normalized_candidate).url
        == urllib.parse.urldefrag(normalized_page).url
    )


def _profiler_hit(
    hit: dict[str, Any],
    *,
    request_id: str,
    method: Any,
    resource_type: Any,
) -> dict[str, Any]:
    enriched = dict(hit)
    enriched["request_id"] = request_id
    if isinstance(method, str) and method:
        enriched["method"] = method.upper()
    if isinstance(resource_type, str) and resource_type:
        enriched["resource_type"] = resource_type.lower()
    return enriched


def _matches_profiler_request(hit: Mapping[str, Any], request: ProfilerRequestSelector) -> bool:
    if request.url_prefix is not None:
        url = hit.get("url")
        if not isinstance(url, str) or not urllib.parse.urlparse(url).path.startswith(
            request.url_prefix
        ):
            return False
    if request.resource_type is not None and hit.get("resource_type") != request.resource_type:
        return False
    return request.method is None or hit.get("method") == request.method


def _profiler_selection(
    mode: str,
    hit: Mapping[str, Any] | None = None,
    *,
    request: ProfilerRequestSelector | None = None,
) -> dict[str, Any]:
    selection: dict[str, Any] = {"mode": mode}
    if request is not None:
        selection["criteria"] = request.as_dict()
    if hit is not None:
        matched = {
            key: hit[key] for key in ("resource_type", "method") if isinstance(hit.get(key), str)
        }
        if matched:
            selection["matched"] = matched
    return selection


def _profiler_request_not_found(request: ProfilerRequestSelector) -> str:
    criteria = ", ".join(f"{key}={value}" for key, value in request.as_dict().items())
    return f"no observed profiler response matched request selector: {criteria}"


def load(
    path: str | Path,
    *,
    root: str | Path | None = None,
    max_actions: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> Scenario:
    from cdpx.scenario_compiler import compile_scenario

    return compile_scenario(path, root=root, max_actions=max_actions, environ=environ)


def parse(
    raw: Any,
    *,
    source: Path | None = None,
    step_sources: list[StepSource] | None = None,
    composition: ScenarioComposition | None = None,
    environ: Mapping[str, str] | None = None,
    init_scripts: tuple[InitScript, ...] = (),
) -> Scenario:
    where = f"{source}: " if source else ""
    if not isinstance(raw, dict):
        raise ScenarioUsageError(f"{where}scenario must be a YAML object")
    _unknown(raw, {"schema", "name", "context", "steps", "assertions", "artifacts"}, where)
    schema = raw.get("schema")
    if schema is not None and schema != SCENARIO_SCHEMA:
        raise ScenarioUsageError(f"{where}unexpected scenario schema: {schema}")
    name = _required_str(raw, "name", where)
    context = _required_dict(raw, "context", where)
    _unknown(context, CONTEXT_KEYS, f"{where}context.")
    if "init_scripts" in context and not init_scripts:
        # Paths are resolved, confined and hashed by the scenario compiler;
        # a raw mapping cannot smuggle script source past that boundary.
        raise ScenarioUsageError(f"{where}context.init_scripts requires the scenario compiler")
    clock = _parse_clock(context["clock"], where) if "clock" in context else None
    raw_base_url = _required_str(context, "base_url", f"{where}context.")
    if environ is None:
        environ = os.environ
    try:
        base_url = interpolate_environment_text(
            raw_base_url,
            f"{where}context.base_url",
            environ,
        )
    except ConfigurationError as error:
        raise ScenarioUsageError(str(error)) from error
    if not base_url:
        raise ScenarioUsageError(f"{where}context.base_url must be a non-empty string")
    emulation_preset = context.get("emulation")
    if emulation_preset is not None and emulation_preset not in emulation.PRESETS:
        raise ScenarioUsageError(f"{where}context.emulation unknown: {emulation_preset}")
    intercept_rules = _parse_intercept_rules(context.get("intercept", []), where)
    steps = _parse_steps(raw.get("steps"), where, sources=step_sources)
    _validate_screencast_sequence(steps, where)
    assertions = _parse_assertions(raw.get("assertions", []), where)
    artifacts = _parse_artifacts(raw.get("artifacts", []), where, "artifacts")
    _validate_sensitive_captures(steps, artifacts, where)
    return Scenario(
        name=name,
        base_url=base_url,
        emulation=emulation_preset,
        intercept_rules=intercept_rules,
        steps=steps,
        assertions=assertions,
        artifacts=artifacts,
        composition=composition,
        clock=clock,
        init_scripts=init_scripts,
    )


def _parse_clock(value: Any, where: str) -> ClockSpec:
    field = f"{where}context.clock"
    if not isinstance(value, dict) or not value:
        raise ScenarioUsageError(
            f"{field} must be an object with frozen_at or starts_at and/or timezone"
        )
    _unknown(value, {"frozen_at", "starts_at", "timezone"}, f"{field}.")
    if "frozen_at" in value and "starts_at" in value:
        raise ScenarioUsageError(
            f"{field} accepts frozen_at (frozen) or starts_at (ticking), not both"
        )
    frozen_at = starts_at = None
    epoch_ms = None
    for key, mode in (("frozen_at", "frozen"), ("starts_at", "ticking")):
        if key in value:
            instant, epoch_ms = _parse_clock_instant(value[key], f"{field}.{key}", mode)
            if mode == "frozen":
                frozen_at = instant
            else:
                starts_at = instant
    timezone = value.get("timezone")
    if "timezone" in value:
        try:
            emulation.validate_timezone(timezone)
        except ValueError as error:
            raise ScenarioUsageError(f"{field}.timezone: {error}") from error
    return ClockSpec(frozen_at=frozen_at, epoch_ms=epoch_ms, timezone=timezone, starts_at=starts_at)


def _parse_clock_instant(value: Any, field: str, mode: str) -> tuple[str, int]:
    if isinstance(value, datetime):
        # YAML turns unquoted timestamps into datetime objects.
        moment = value
        value = value.isoformat()
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError as error:
            raise ScenarioUsageError(f"{field} must be an ISO 8601 date-time") from error
    else:
        raise ScenarioUsageError(f"{field} must be an ISO 8601 date-time")
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ScenarioUsageError(f"{field} requires an explicit offset (Z or +01:00)")
    epoch_ms = round(moment.timestamp() * 1000)
    try:
        emulation.clock_source(epoch_ms, mode)
    except ValueError as error:
        raise ScenarioUsageError(f"{field}: {error}") from error
    return value, epoch_ms


def eval_expression(step: ScenarioStep) -> str:
    value = step.value
    return value["expression"] if isinstance(value, dict) else value


def exports_eval_result(step: ScenarioStep) -> bool:
    """Whether an eval step explicitly opted into exporting its result."""
    return step.verb == "eval" and isinstance(step.value, dict) and step.value.get("export") is True


def operation_authority(operation: ScenarioOperation) -> str:
    """Authority required by one prepared operation, as enforced at run time."""
    if operation.action is not None:
        return action_authority(operation.action).value
    return STEP_AUTHORITY.get(operation.step.verb, "observation")


def validation_result(scenario: Scenario) -> dict[str, Any]:
    """Return a secret-free, browser-free plan for a compiled scenario."""
    rank = {"observation": 0, "interaction": 1, "privileged": 2}
    authority = "observation"
    secret_refs: set[str] = set()
    steps = []
    for step in scenario.steps:
        candidate = STEP_AUTHORITY.get(step.verb, "observation")
        if rank[candidate] > rank[authority]:
            authority = candidate
        if step.verb in {"type", "frame_type"} and isinstance(step.value, dict):
            secret_ref = step.value.get("secret_ref")
            if isinstance(secret_ref, str) and secret_ref:
                secret_refs.add(secret_ref)
            candidates = step.value.get("candidates")
            if isinstance(candidates, list):
                for frame_candidate in candidates:
                    candidate_secret_ref = frame_candidate.get("secret_ref")
                    if isinstance(candidate_secret_ref, str) and candidate_secret_ref:
                        secret_refs.add(candidate_secret_ref)
        item: dict[str, Any] = {
            "index": step.index,
            "label": step.label,
            "verb": step.verb,
        }
        if exports_eval_result(step):
            item["exports_result"] = True
        if step.source is not None:
            item["source"] = step.source.as_dict()
        steps.append(item)
    if (
        scenario.emulation
        or scenario.intercept_rules
        or scenario.document_preparation
        or has_capture(scenario.artifacts, "profiler")
        or any(has_capture(step.capture, "profiler") for step in scenario.steps)
    ):
        authority = "privileged"
    result: dict[str, Any] = {
        "schema": VALIDATION_SCHEMA,
        "ok": True,
        "name": scenario.name,
        "required_authority": authority,
        "secret_refs": sorted(secret_refs),
        "step_count": len(scenario.steps),
        "steps": steps,
    }
    if scenario.clock is not None:
        result["clock"] = scenario.clock.as_dict()
    if scenario.init_scripts:
        result["init_scripts"] = [script.as_dict() for script in scenario.init_scripts]
    if scenario.composition is not None:
        result.update(
            {
                "entrypoint": scenario.composition.entrypoint,
                "sha256": scenario.composition.sha256,
                "dependencies": [
                    dependency.as_dict() for dependency in scenario.composition.dependencies
                ],
            }
        )
    return result


def run(
    client: CDPClient,
    scenario: Scenario | PreparedScenario,
    *,
    evidence_root: str | Path = ".cdpx-evidence",
    timeout: float = 15.0,
    settle: float = 0.5,
    context: OrchestrationContext | None = None,
    run_id: str | None = None,
    artifact_ttl: float = 86400,
) -> dict[str, Any]:
    if isinstance(scenario, PreparedScenario):
        prepared = scenario
        if context is not None and context is not prepared.context:
            raise ScenarioUsageError("scenario prepared with a different context")
    else:
        if context is None:
            raise ScenarioUsageError("orchestration context required")
        prepared = prepare(scenario, context)
    scenario_spec = prepared.scenario
    context = prepared.context
    redaction = context.redaction
    allowed_origins = context.origins
    writer = SecureArtifactWriter(
        evidence_root,
        _run_key(scenario_spec.name, run_id=run_id),
        ttl=artifact_ttl,
        redaction_context=redaction,
    )
    run_state = ScenarioRun(
        scenario_spec.name,
        writer.run_dir,
        writer,
        composition=scenario_spec.composition,
        interception_rules=scenario_spec.intercept_rules,
    )
    collector = PassiveCollector(context)
    collector.enable(client)
    run_state.browser_version = diagnostics.browser_version(client)
    if scenario_spec.emulation:
        emulation.emulate(client, scenario_spec.emulation)
    run_state.allowed_origins = tuple(allowed_origins)
    run_state.measurement_environment = _vitals_measurement_environment(scenario_spec)
    document_scripts: list[str] = []

    try:
        # Document-start preparation is registered before the first step so
        # every journey document sees the scenario clock and the declared init
        # scripts before its own scripts; registrations are removed below.
        _prepare_documents(client, scenario_spec, document_scripts)
        try:
            # Baseline document binding: a first-step click that navigates
            # must be detectable against the document the scenario started on.
            run_state.last_document_url = _current_url(client)
        except ACTION_ERRORS:
            pass
        if _has_vitals_capture(scenario_spec):
            # The collector is registered BEFORE the first navigation so every
            # journey document is instrumented from its first script; the
            # registration is removed before the run reports its result.
            run_state.vitals_handle = diagnostics.install_vitals_observer(
                client,
                for_future_documents=True,
            )

        origin_allowed = True
        for operation in prepared.operations:
            step_ok, origin_allowed = _execute_scenario_operation(
                client,
                operation,
                scenario_spec,
                allowed_origins,
                run_state,
                collector,
                redaction,
                timeout=timeout,
                settle=settle,
            )
            if not step_ok:
                break

        collector.drain(client, settle)
        if origin_allowed:
            origin_allowed = _record_current_origin(
                client,
                allowed_origins,
                run_state,
                redaction,
                step="final",
                error_path="$.final.origin_error",
            )
        _screencast_checkpoint(run_state, origin_allowed)
        if run_state.screencast_recorder is not None:
            # A screencast left running stops before the final proofs.
            _stop_screencast(run_state)
        if origin_allowed:
            _run_assertions(client, collector, run_state, scenario_spec.assertions)
            origin_allowed = _record_current_origin(
                client,
                allowed_origins,
                run_state,
                redaction,
                step="assertions",
                error_path="$.assertions.origin_error",
            )
        if origin_allowed:
            _capture_many(
                client,
                collector,
                run_state,
                scenario_spec.artifacts,
                "final",
                None,
                timeout,
            )
    finally:
        if run_state.screencast_recorder is not None:
            try:
                run_state.screencast_recorder.discard_unverified()
                _stop_screencast(run_state)
            except ACTION_ERRORS as error:
                run_state.finding("artifact_failed", f"screencast proof unavailable: {error}")
        if run_state.vitals_handle:
            diagnostics.release_vitals_collector(client, run_state.vitals_handle)
        for identifier in reversed(document_scripts):
            emulation.remove_document_script(client, identifier)
    if scenario_spec.clock is not None:
        run_state.clock = scenario_spec.clock.as_dict()
    if scenario_spec.init_scripts:
        run_state.init_scripts = [script.as_dict() for script in scenario_spec.init_scripts]
    result = redact_tree(run_state.as_dict(), context=redaction)
    writer.write_json(
        "scenario-result.json",
        result,
        classification=ArtifactClassification.INTERNAL,
        upload_allowed=False,
    )
    return result


def _prepare_documents(
    client: CDPClient,
    scenario: Scenario,
    registered: list[str],
) -> None:
    clock = scenario.clock
    if clock is not None and clock.timezone is not None:
        emulation.set_timezone(client, clock.timezone)
    if clock is not None and clock.epoch_ms is not None and clock.mode is not None:
        registered.append(
            emulation.add_document_script(
                client, emulation.clock_source(clock.epoch_ms, clock.mode)
            )
        )
    for script in scenario.init_scripts:
        registered.append(emulation.add_document_script(client, script.source))


def _execute_scenario_operation(
    client: CDPClient,
    operation: ScenarioOperation,
    scenario: Scenario,
    allowed_origins: tuple[str, ...],
    run_state: ScenarioRun,
    collector: PassiveCollector,
    redaction: RedactionContext,
    *,
    timeout: float,
    settle: float,
) -> tuple[bool, bool]:
    step = operation.step
    record = {
        "index": step.index,
        "label": step.label,
        "verb": step.verb,
        "ok": True,
    }
    if step.source is not None:
        record["source"] = step.source.as_dict()
    started = time.monotonic()
    previous_document_url = run_state.last_document_url
    try:
        _assert_origin(client, scenario, step, allowed_origins)
        if run_state.screencast_recorder is not None and run_state.screencast_recorder.active:
            run_state.screencast_recorder.mark_verified()
        if step.verb == "goto":
            # The requested URL is recorded even when the navigation fails:
            # the binding distinguishes what was asked from what is displayed.
            run_state.last_requested_url = _absolute_url(scenario.base_url, step.value)
        if step.verb in SCREENCAST_VERBS:
            result = _screencast_operation(client, operation, run_state)
        else:
            result = _run_operation(
                client,
                operation,
                timeout,
                settle,
                allowed_origins,
                scenario.intercept_rules,
            )
        if scenario.intercept_rules and step.verb in {"goto", "click"}:
            _record_interception(run_state, step, result)
        record["result"] = _persistable_step_result(step, result, redaction)
    except ACTION_ERRORS as error:
        record["ok"] = False
        if step.verb == "eval":
            redaction.mark("$.step.error")
            safe_error = MASK
            record["error_masked"] = True
        else:
            safe_error = redact_text(str(error), context=redaction, path="$.step.error")
        record["error"] = safe_error
        run_state.finding("step_failed", safe_error, step=step.label)
    finally:
        record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
        run_state.steps.append(record)
        collector.drain(client, settle)

    origin_allowed = _record_current_origin(
        client,
        allowed_origins,
        run_state,
        redaction,
        step=step.label,
        error_path="$.step.origin_error",
        record=record,
        verb=step.verb,
        previous_document_url=previous_document_url,
    )
    _screencast_checkpoint(run_state, origin_allowed)
    if origin_allowed:
        _capture_many(
            client,
            collector,
            run_state,
            step.capture,
            step.label,
            step.index,
            timeout,
        )
    return bool(record["ok"]), origin_allowed


def _screencast_operation(
    client: CDPClient,
    operation: ScenarioOperation,
    run_state: ScenarioRun,
) -> dict[str, Any]:
    step = operation.step
    if step.verb == "screencast_start":
        options = operation.screencast_options
        assert options is not None
        directory = f"{step.index:03d}-{slugify(step.label)}-screencast"
        recorder = screencast.Screencast(client, run_state.writer, directory, options=options)
        recorder.start()
        run_state.screencast_recorder = recorder
        run_state.screencast_label = step.label
        return {"started": True, "directory": directory, **options.as_dict()}
    return _stop_screencast(run_state)


def _stop_screencast(run_state: ScenarioRun) -> dict[str, Any]:
    recorder = run_state.screencast_recorder
    if recorder is None:
        raise ScenarioUsageError("screencast_stop without an active screencast")
    run_state.screencast_recorder = None
    entry = recorder.stop()
    record = _artifact(
        "screencast",
        run_state.screencast_label or "screencast",
        entry,
        run_state.evidence_dir,
    )
    summary = {
        "frame_count": len(recorder.frames),
        "dropped_frames": recorder.dropped_frames,
        "discarded_frames": recorder.discarded_frames,
        "frames_dir": str(run_state.evidence_dir / recorder.directory),
    }
    run_state.artifacts.append({**record, **summary})
    return {"stopped": True, **summary}


def _screencast_checkpoint(run_state: ScenarioRun, origin_allowed: bool) -> None:
    """Keep only frames whose document passed the origin policy."""
    recorder = run_state.screencast_recorder
    if recorder is None or not recorder.active:
        return
    if origin_allowed:
        recorder.mark_verified()
    else:
        recorder.discard_unverified()


def _record_current_origin(
    client: CDPClient,
    allowed_origins: tuple[str, ...],
    run_state: ScenarioRun,
    redaction: RedactionContext,
    *,
    step: str,
    error_path: str,
    record: dict[str, Any] | None = None,
    verb: str | None = None,
    previous_document_url: str | None = None,
) -> bool:
    try:
        actual_url = _assert_current_origin(client, allowed_origins)
    except ACTION_ERRORS as error:
        safe_error = redact_text(str(error), context=redaction, path=error_path)
        if record is not None and record["ok"]:
            record["ok"] = False
            record["error"] = safe_error
        run_state.finding("origin_refused", safe_error, step=step)
        return False
    run_state.last_document_url = actual_url
    goto_completed = verb == "goto" and (record is None or record.get("ok") is not False)
    if goto_completed:
        # A successful goto (re)binds the journey to the document it asked for.
        run_state.last_navigation_source = (
            "redirect" if actual_url != run_state.last_requested_url else "goto"
        )
        run_state.last_navigation_step = step
        return True
    if previous_document_url is None or actual_url == previous_document_url:
        # Same document (or no baseline to compare against): a non-goto step
        # cannot prove that it navigated, so the existing binding is kept.
        return True
    # A navigation the step triggered indirectly: a trusted click, or a
    # script-driven redirect. The proof binds to the document the step
    # opened, not to the last goto.
    run_state.last_navigation_source = "click" if verb == "click" else "redirect"
    run_state.last_navigation_step = step
    run_state.last_requested_url = None
    return True


def _parse_steps(
    value: Any,
    where: str,
    *,
    sources: list[StepSource] | None = None,
) -> list[ScenarioStep]:
    if not isinstance(value, list) or not value:
        raise ScenarioUsageError(f"{where}steps must be a non-empty list")
    if sources is not None and len(sources) != len(value):
        raise RuntimeError("compiled scenario step provenance mismatch")
    steps = []
    for index, item in enumerate(value):
        source = sources[index] if sources is not None else None
        prefix = _step_prefix(where, index, source)
        if not isinstance(item, dict):
            raise ScenarioUsageError(f"{prefix}must be an object")
        _unknown(item, STEP_KEYS, prefix)
        verbs = [key for key in STEP_ACTIONS if key in item]
        if len(verbs) != 1:
            raise ScenarioUsageError(f"{prefix}must declare exactly one action")
        verb = verbs[0]
        label = item.get("label") or f"{index:03d}-{verb}"
        if not isinstance(label, str) or not label:
            raise ScenarioUsageError(f"{prefix}label must be a non-empty string")
        capture_items = _parse_artifacts(item.get("capture", []), where, f"steps[{index}].capture")
        _validate_step_value(verb, item[verb], prefix)
        steps.append(
            ScenarioStep(
                index=index,
                verb=verb,
                value=item[verb],
                label=label,
                capture=capture_items,
                source=source,
            )
        )
    return steps


def _step_prefix(where: str, index: int, source: StepSource | None) -> str:
    if source is None:
        return f"{where}steps[{index}]."
    locations = [*source.include_chain, IncludeSite(source.path, source.step)]
    return " -> ".join(f"{item.path}:steps[{item.step}]" for item in locations) + "."


def _parse_assertions(value: Any, where: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ScenarioUsageError(f"{where}assertions must be a list")
    assertions = []
    for index, item in enumerate(value):
        prefix = f"{where}assertions[{index}]."
        if not isinstance(item, dict):
            raise ScenarioUsageError(f"{prefix}must be an object")
        _unknown(item, ASSERTIONS, prefix)
        if len(item) != 1:
            raise ScenarioUsageError(f"{prefix}must declare exactly one assertion")
        name, assertion_value = next(iter(item.items()))
        if name == "no_console_errors" and not isinstance(assertion_value, bool):
            raise ScenarioUsageError(f"{prefix}{name} must be boolean")
        if name == "network_errors_max" and (
            not isinstance(assertion_value, int) or isinstance(assertion_value, bool)
        ):
            raise ScenarioUsageError(f"{prefix}{name} must be an integer")
        if name == "text_contains":
            _require_pair(assertion_value, f"{prefix}{name}")
        assertions.append(item)
    return assertions


def _parse_artifacts(value: Any, where: str, field_name: str) -> list[CaptureSpec]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ScenarioUsageError(f"{where}{field_name} must be a list")
    captures = [
        _parse_capture_item(item, f"{where}{field_name}[{index}]")
        for index, item in enumerate(value)
    ]
    if sum(capture.kind == "profiler" for capture in captures) > 1:
        raise ScenarioUsageError(f"{where}{field_name}: profiler capture must be unique")
    return captures


def _parse_intercept_rules(value: Any, where: str) -> tuple[str, ...]:
    field = f"{where}context.intercept"
    if not isinstance(value, list):
        raise ScenarioUsageError(f"{field} must be a list")
    if not value:
        return ()
    if any(not isinstance(rule, str) or not rule for rule in value):
        raise ScenarioUsageError(f"{field} entries must be non-empty strings")
    if len(value) > 20:
        raise ScenarioUsageError(f"{field} accepts at most 20 rules")
    try:
        for rule in value:
            interception.parse_intercept_rule(rule)
    except ValueError as error:
        raise ScenarioUsageError(f"{field}: {error}") from error
    return tuple(value)


def _parse_capture_item(value: Any, field: str) -> CaptureSpec:
    if isinstance(value, str):
        if value not in ARTIFACTS:
            raise ScenarioUsageError(f"{field}: unknown artifact: {value}")
        return CaptureSpec(value)
    if not isinstance(value, dict):
        raise ScenarioUsageError(
            f"{field} must be an artifact name, a profiler object or a screenshot object"
        )
    _unknown(value, {"profiler", "screenshot"}, f"{field}.")
    if set(value) == {"screenshot"}:
        return CaptureSpec(
            "screenshot",
            screenshot=_parse_screenshot_capture(value["screenshot"], f"{field}.screenshot"),
        )
    if set(value) != {"profiler"}:
        raise ScenarioUsageError(f"{field} must declare exactly one profiler capture")
    options = value["profiler"]
    if not isinstance(options, dict):
        raise ScenarioUsageError(f"{field}.profiler must be an object")
    _unknown(options, {"panels", "request"}, f"{field}.profiler.")
    panels = (
        _parse_profiler_panels(options["panels"], f"{field}.profiler.panels")
        if "panels" in options
        else None
    )
    request = (
        _parse_profiler_request(options["request"], f"{field}.profiler.request")
        if "request" in options
        else None
    )
    return CaptureSpec("profiler", ProfilerCapture(panels=panels, request=request))


def _parse_screenshot_capture(value: Any, field: str) -> ScreenshotCapture:
    if not isinstance(value, dict):
        raise ScenarioUsageError(f"{field} must be an object")
    _unknown(value, {"selector", "clip", "padding", "full_page"}, f"{field}.")
    selector = value.get("selector")
    if "selector" in value and (not isinstance(selector, str) or not selector):
        raise ScenarioUsageError(f"{field}.selector must be a non-empty string")
    full_page = value.get("full_page", False)
    if not isinstance(full_page, bool):
        raise ScenarioUsageError(f"{field}.full_page must be boolean")
    clip: tuple[float, float, float, float] | None = None
    if "clip" in value:
        raw_clip = value["clip"]
        if not isinstance(raw_clip, dict):
            raise ScenarioUsageError(f"{field}.clip must be an object {{x, y, width, height}}")
        _unknown(raw_clip, {"x", "y", "width", "height"}, f"{field}.clip.")
        if set(raw_clip) != {"x", "y", "width", "height"}:
            raise ScenarioUsageError(f"{field}.clip requires x, y, width and height")
        try:
            clip = capture.validate_clip(
                raw_clip["x"], raw_clip["y"], raw_clip["width"], raw_clip["height"]
            )
        except ValueError as error:
            raise ScenarioUsageError(f"{field}.clip: {error}") from error
    if sum((selector is not None, clip is not None, full_page)) > 1:
        raise ScenarioUsageError(f"{field}: selector, clip and full_page are mutually exclusive")
    padding = value.get("padding", 0)
    try:
        padding = capture.validate_padding(padding)
    except ValueError as error:
        raise ScenarioUsageError(f"{field}.padding: {error}") from error
    if padding and selector is None:
        raise ScenarioUsageError(f"{field}.padding requires selector")
    return ScreenshotCapture(selector=selector, clip=clip, padding=padding, full_page=full_page)


def _parse_profiler_panels(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ScenarioUsageError(f"{field} must be a list")
    if any(not isinstance(item, str) for item in value):
        raise ScenarioUsageError(f"{field} entries must be strings")
    if len(set(value)) != len(value):
        raise ScenarioUsageError(f"{field} entries must be unique")
    try:
        return tuple(profiler.normalize_panels(value))
    except ValueError as error:
        raise ScenarioUsageError(f"{field}: {error}") from error


def _parse_profiler_request(value: Any, field: str) -> ProfilerRequestSelector:
    if not isinstance(value, dict):
        raise ScenarioUsageError(f"{field} must be an object")
    _unknown(value, {"url_prefix", "resource_type", "method"}, f"{field}.")
    if not value:
        raise ScenarioUsageError(f"{field} must declare at least one selector")
    for selector in ("url_prefix", "resource_type", "method"):
        if selector in value and value[selector] is None:
            raise ScenarioUsageError(f"{field}.{selector} must not be null")
    url_prefix = value.get("url_prefix")
    if url_prefix is not None and (
        not isinstance(url_prefix, str)
        or not url_prefix.startswith("/")
        or url_prefix.startswith("//")
        or "?" in url_prefix
        or "#" in url_prefix
    ):
        raise ScenarioUsageError(
            f"{field}.url_prefix must be an absolute path prefix without query or fragment"
        )
    resource_type = value.get("resource_type")
    if resource_type is not None and (
        not isinstance(resource_type, str) or resource_type not in PROFILER_RESOURCE_TYPES
    ):
        choices = ", ".join(sorted(PROFILER_RESOURCE_TYPES))
        raise ScenarioUsageError(f"{field}.resource_type must be one of: {choices}")
    method = value.get("method")
    if method is not None and (
        not isinstance(method, str) or not method or not _HTTP_METHOD_RE.fullmatch(method)
    ):
        raise ScenarioUsageError(f"{field}.method must be a valid HTTP method")
    return ProfilerRequestSelector(
        url_prefix=url_prefix,
        resource_type=cast(Literal["document", "xhr", "fetch"] | None, resource_type),
        method=method.upper() if isinstance(method, str) else None,
    )


def has_capture(captures: Iterable[CaptureSpec], kind: str) -> bool:
    return any(capture.kind == kind for capture in captures)


def _validate_step_value(verb: str, value: Any, prefix: str) -> None:
    if verb == "eval" and isinstance(value, dict):
        _unknown(value, {"expression", "export"}, f"{prefix}{verb}.")
        expression = value.get("expression")
        if not isinstance(expression, str) or not expression:
            raise ScenarioUsageError(f"{prefix}{verb}.expression must be a non-empty string")
        if "export" in value and not isinstance(value["export"], bool):
            raise ScenarioUsageError(f"{prefix}{verb}.export must be boolean")
    elif verb in {"goto", "wait_visible", "wait_hidden", "click", "hover", "key", "eval"}:
        if not isinstance(value, str) or not value:
            raise ScenarioUsageError(f"{prefix}{verb} must be a non-empty string")
    elif verb == "wait_text":
        _require_pair(value, f"{prefix}{verb}")
    elif verb == "wait_ms":
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_WAIT_MS:
            raise ScenarioUsageError(
                f"{prefix}{verb} must be an integer between 0 and {MAX_WAIT_MS}"
            )
    elif verb == "hide":
        try:
            capture.validate_style_selectors(value)
        except ValueError as error:
            raise ScenarioUsageError(f"{prefix}{verb}: {error}") from error
    elif verb == "mask":
        _mask_spec(value, f"{prefix}{verb}")
    elif verb == "scroll":
        _scroll_spec(value, f"{prefix}{verb}")
    elif verb == "disable_animations":
        if value is not True:
            raise ScenarioUsageError(f"{prefix}{verb} must be true")
    elif verb == "screencast_start":
        _screencast_options(value, f"{prefix}{verb}")
    elif verb == "screencast_stop":
        if value is not True:
            raise ScenarioUsageError(f"{prefix}{verb} must be true")
    elif verb == "viewport":
        if value not in emulation.VIEWPORT_PROFILES:
            raise ScenarioUsageError(
                f"{prefix}{verb} must be one of: {', '.join(emulation.VIEWPORT_PROFILES)}"
            )
    elif verb in {"type", "frame_type"}:
        if isinstance(value, dict):
            fields = {"selector", "secret_ref"}
            if verb == "type":
                fields.add("clear")
                fields.add("mode")
            if verb == "frame_type":
                fields.add("frame_origin")
                fields.add("candidates")
                fields.add("mode")
                fields.add("key_delay_ms")
            _unknown(value, fields, f"{prefix}{verb}.")
            candidates = value.get("candidates")
            has_candidates = isinstance(candidates, list) and bool(candidates)
            if verb == "type" and not isinstance(value.get("selector"), str):
                raise ScenarioUsageError(f"{prefix}{verb}.selector must be a string")
            has_secret_ref = isinstance(value.get("secret_ref"), str) and bool(value["secret_ref"])
            if verb == "type" and not has_secret_ref:
                raise ScenarioUsageError(f"{prefix}{verb} requires secret_ref")
            if verb == "type" and "clear" in value and not isinstance(value["clear"], bool):
                raise ScenarioUsageError(f"{prefix}{verb}.clear must be boolean")
            if value.get("mode", "insert_text") not in {
                "insert_text",
                "key_events",
            }:
                raise ScenarioUsageError(f"{prefix}{verb}.mode must be insert_text or key_events")
            if verb == "frame_type":
                key_delay_ms = value.get("key_delay_ms", 0)
                if (
                    not isinstance(key_delay_ms, int)
                    or isinstance(key_delay_ms, bool)
                    or not 0 <= key_delay_ms <= 250
                ):
                    raise ScenarioUsageError(
                        f"{prefix}{verb}.key_delay_ms must stay between 0 and 250"
                    )
                if key_delay_ms and value.get("mode", "insert_text") != "key_events":
                    raise ScenarioUsageError(
                        f"{prefix}{verb}.key_delay_ms requires key_events mode"
                    )
                has_single = (
                    isinstance(value.get("selector"), str)
                    and bool(value["selector"])
                    and isinstance(value.get("frame_origin"), str)
                    and bool(value["frame_origin"])
                )
                if has_single == has_candidates:
                    raise ScenarioUsageError(
                        f"{prefix}{verb} requires either selector/frame_origin or candidates"
                    )
                if has_candidates:
                    if has_secret_ref:
                        raise ScenarioUsageError(
                            f"{prefix}{verb}.secret_ref must be declared on each candidate"
                        )
                    assert isinstance(candidates, list)
                    for index, candidate in enumerate(candidates):
                        candidate_prefix = f"{prefix}{verb}.candidates[{index}]."
                        if not isinstance(candidate, dict):
                            raise ScenarioUsageError(f"{candidate_prefix}must be an object")
                        _unknown(
                            candidate,
                            {"selector", "frame_origin", "secret_ref"},
                            candidate_prefix,
                        )
                        if (
                            not isinstance(candidate.get("selector"), str)
                            or not candidate["selector"]
                        ):
                            raise ScenarioUsageError(
                                f"{candidate_prefix}selector must be a non-empty string"
                            )
                        if (
                            not isinstance(candidate.get("frame_origin"), str)
                            or not candidate["frame_origin"]
                        ):
                            raise ScenarioUsageError(
                                f"{candidate_prefix}frame_origin must be a non-empty string"
                            )
                        _validate_exact_frame_origin(
                            candidate["frame_origin"],
                            f"{candidate_prefix}frame_origin",
                        )
                        if (
                            not isinstance(candidate.get("secret_ref"), str)
                            or not candidate["secret_ref"]
                        ):
                            raise ScenarioUsageError(
                                f"{candidate_prefix}secret_ref must be a non-empty string"
                            )
                else:
                    _validate_exact_frame_origin(
                        value["frame_origin"],
                        f"{prefix}{verb}.frame_origin",
                    )
                    if not has_secret_ref:
                        raise ScenarioUsageError(f"{prefix}{verb} requires secret_ref")
        else:
            # The [selector, text] form would put the secret in plaintext in
            # the YAML: refused at validation time, with the step's position.
            raise ScenarioUsageError(f"{prefix}{verb} requires an object with secret_ref")


_SCREENCAST_FIELDS = {
    "format",
    "quality",
    "max_width",
    "max_height",
    "every_nth_frame",
    "max_frames",
}


def _screencast_options(value: Any, field: str) -> screencast.ScreencastOptions:
    if value is True:
        return screencast.ScreencastOptions()
    if not isinstance(value, dict):
        raise ScenarioUsageError(f"{field} must be true or an options object")
    _unknown(value, _SCREENCAST_FIELDS, f"{field}.")
    try:
        return screencast.ScreencastOptions(**value)
    except ValueError as error:
        raise ScenarioUsageError(f"{field}: {error}") from error


def _validate_screencast_sequence(steps: list[ScenarioStep], where: str) -> None:
    active: ScenarioStep | None = None
    for step in steps:
        prefix = _step_prefix(where, step.index, step.source)
        if step.verb == "screencast_start":
            if active is not None:
                raise ScenarioUsageError(
                    f"{prefix}screencast_start: a screencast started at {active.label} is active"
                )
            active = step
        elif step.verb == "screencast_stop":
            if active is None:
                raise ScenarioUsageError(f"{prefix}screencast_stop without an active screencast")
            active = None


def _scroll_offset_spec(value: Any, field: str) -> tuple[Any, Any]:
    if not isinstance(value, dict):
        raise ScenarioUsageError(f"{field} must be an object with x and/or y")
    _unknown(value, {"x", "y"}, f"{field}.")
    if not value:
        raise ScenarioUsageError(f"{field} must declare x and/or y")
    return value.get("x", 0), value.get("y", 0)


def _scroll_spec(value: Any, field: str) -> ScrollAction:
    """A selector string, or one object form: ``{selector, block}``,
    ``{by: {x, y}, container}`` or ``{to: {x, y}|top|bottom, container}``."""
    if isinstance(value, str):
        if not value:
            raise ScenarioUsageError(f"{field} must be a non-empty string or an object")
        return scroll_action(selector=value)
    if not isinstance(value, dict):
        raise ScenarioUsageError(f"{field} must be a selector string or an object")
    _unknown(value, {"selector", "block", "by", "to", "container"}, f"{field}.")
    by = _scroll_offset_spec(value["by"], f"{field}.by") if "by" in value else None
    to = value.get("to")
    if isinstance(to, dict):
        to = _scroll_offset_spec(to, f"{field}.to")
    elif to is not None and not isinstance(to, str):
        raise ScenarioUsageError(f"{field}.to must be top, bottom or an object with x and/or y")
    for key in ("selector", "block", "container"):
        if key in value and not isinstance(value[key], str):
            raise ScenarioUsageError(f"{field}.{key} must be a string")
    try:
        return scroll_action(
            selector=value.get("selector"),
            block=value.get("block"),
            by=by,
            to=to,
            container=value.get("container"),
        )
    except ValueError as error:
        raise ScenarioUsageError(f"{field}: {error}") from error


def _mask_spec(value: Any, field: str) -> tuple[tuple[str, ...], str]:
    selectors: Any = value
    color = capture.DEFAULT_MASK_COLOR
    if isinstance(value, dict):
        _unknown(value, {"selectors", "color"}, f"{field}.")
        selectors = value.get("selectors")
        color = value.get("color", color)
    try:
        return capture.validate_style_selectors(selectors), capture.validate_mask_color(color)
    except ValueError as error:
        raise ScenarioUsageError(f"{field}: {error}") from error


def _validate_exact_frame_origin(value: str, field: str) -> None:
    try:
        parse_exact_origin(value)
    except PolicyError as exc:
        raise ScenarioUsageError(
            f"{field} must be one exact HTTP(S) origin without wildcard, path, or credentials"
        ) from exc


def prepare(scenario: Scenario, context: OrchestrationContext) -> PreparedScenario:
    operations: list[ScenarioOperation] = []
    for step in scenario.steps:
        if step.verb == "goto":
            operation = ScenarioOperation(
                step,
                action=GotoAction(_absolute_url(scenario.base_url, step.value)),
            )
        elif step.verb == "wait_visible":
            operation = ScenarioOperation(step, wait_kind="visible", selector=step.value)
        elif step.verb == "wait_hidden":
            operation = ScenarioOperation(step, wait_kind="hidden", selector=step.value)
        elif step.verb == "hover":
            operation = ScenarioOperation(step, action=HoverAction(step.value))
        elif step.verb == "scroll":
            operation = ScenarioOperation(step, action=_scroll_spec(step.value, step.label))
        elif step.verb == "wait_text":
            selector, expected = step.value
            operation = ScenarioOperation(
                step,
                wait_kind="text",
                selector=selector,
                expected=expected,
            )
        elif step.verb == "wait_ms":
            operation = ScenarioOperation(step, wait_kind="delay", delay_ms=step.value)
        elif step.verb == "click":
            operation = ScenarioOperation(step, action=ClickAction(step.value))
        elif step.verb == "key":
            operation = ScenarioOperation(step, action=KeyAction(step.value))
        elif step.verb == "viewport":
            operation = ScenarioOperation(step, action=ViewportAction(step.value))
        elif step.verb == "eval":
            operation = ScenarioOperation(step, action=EvalAction(eval_expression(step)))
        elif step.verb == "hide":
            operation = ScenarioOperation(
                step,
                style_kind="hide",
                style_selectors=capture.validate_style_selectors(step.value),
            )
        elif step.verb == "mask":
            selectors, color = _mask_spec(step.value, step.label)
            operation = ScenarioOperation(
                step, style_kind="mask", style_selectors=selectors, style_color=color
            )
        elif step.verb == "disable_animations":
            operation = ScenarioOperation(step, style_kind="disable_animations")
        elif step.verb == "screencast_start":
            operation = ScenarioOperation(
                step, screencast_options=_screencast_options(step.value, step.label)
            )
        elif step.verb == "screencast_stop":
            operation = ScenarioOperation(step)
        elif step.verb == "type":
            operation = ScenarioOperation(
                step,
                action=_type_action(step.value, context=context.redaction),
            )
        elif step.verb == "frame_type":
            candidates = step.value.get("candidates")
            frame_candidates = (
                tuple(
                    (
                        candidate["selector"],
                        candidate["frame_origin"],
                        _secret_text(candidate["secret_ref"], context=context.redaction),
                    )
                    for candidate in candidates
                )
                if isinstance(candidates, list)
                else ()
            )
            frame_origin = step.value.get("frame_origin")
            if isinstance(frame_origin, str):
                assert_url_allowed(frame_origin, context.origins)
            for _, candidate_origin, _ in frame_candidates:
                assert_url_allowed(candidate_origin, context.origins)
            operation = ScenarioOperation(
                step,
                action=(
                    # Runtime candidate selection remains a composed frame
                    # operation, but its representative action makes the
                    # interaction authority explicit during preflight.
                    TypeAction(
                        frame_candidates[0][0],
                        frame_candidates[0][2],
                        mode=step.value.get("mode", "insert_text"),
                    )
                    if frame_candidates
                    else _type_action(step.value, context=context.redaction)
                ),
                frame_origin=frame_origin,
                frame_candidates=frame_candidates,
                frame_mode=step.value.get("mode", "insert_text"),
                frame_key_delay_ms=step.value.get("key_delay_ms", 0),
            )
        else:  # pragma: no cover - the parser validates STEP_ACTIONS
            raise ScenarioUsageError(f"unknown action: {step.verb}")
        operations.append(operation)
    return PreparedScenario(scenario, context, tuple(operations))


def _run_operation(
    client: CDPClient,
    operation: ScenarioOperation,
    timeout: float,
    settle: float,
    allowed_origins: tuple[str, ...],
    intercept_rules: tuple[str, ...],
) -> dict:
    if operation.step.verb == "frame_type":
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise CDPTimeout(f"scenario frame_type timeout after {timeout}s")
            return budget

        if operation.frame_candidates:
            return inputs.type_text_in_candidate_frame(
                client,
                operation.frame_candidates,
                mode=operation.frame_mode,
                key_delay_ms=operation.frame_key_delay_ms,
                remaining=remaining,
            )
        assert isinstance(operation.action, TypeAction)
        assert operation.frame_origin is not None
        return inputs.type_text_in_frame(
            client,
            operation.action.selector,
            operation.action.text,
            frame_origin=operation.frame_origin,
            mode=operation.frame_mode,
            key_delay_ms=operation.frame_key_delay_ms,
            remaining=remaining,
        )
    if isinstance(operation.action, GotoAction) and intercept_rules:
        return interception.intercept_goto(
            client,
            operation.action.url,
            rules=list(intercept_rules),
            timeout=timeout,
            settle=settle,
            allowed_origins=allowed_origins,
        )
    if isinstance(operation.action, ClickAction) and intercept_rules:
        return interception.intercept_click(
            client,
            operation.action.selector,
            rules=list(intercept_rules),
            allowed_origins=allowed_origins,
            timeout=timeout,
            settle=settle,
        )
    if operation.action is not None:
        return actions.run_action(
            client,
            operation.action,
            timeout,
            origin_guard=lambda remaining: assert_url_allowed(
                _current_url(client, timeout=remaining() if remaining is not None else None),
                allowed_origins,
            ),
        )
    if operation.style_kind is not None:
        return capture.apply_capture_style(
            client,
            operation.style_kind,
            operation.style_selectors,
            color=operation.style_color,
        )
    if operation.wait_kind == "visible" and operation.selector is not None:
        return nav.wait_for_visible(client, operation.selector, timeout=timeout)
    if operation.wait_kind == "hidden" and operation.selector is not None:
        return nav.wait_for_hidden(client, operation.selector, timeout=timeout)
    if (
        operation.wait_kind == "text"
        and operation.selector is not None
        and operation.expected is not None
    ):
        return _wait_text(client, operation.selector, operation.expected, timeout)
    if operation.wait_kind == "delay":
        seconds = operation.delay_ms / 1000
        if seconds > timeout:
            raise CDPTimeout(
                f"scenario wait_ms {operation.delay_ms} exceeds step timeout {timeout}s"
            )
        # Reading the socket while waiting keeps acknowledging screencast
        # frames and buffers late events for the passive collectors.
        client.settle(seconds)
        return {"waited_ms": operation.delay_ms}
    raise ScenarioUsageError(f"operation not materialized: {operation.step.label}")


def _record_interception(
    run_state: ScenarioRun,
    step: ScenarioStep,
    result: dict[str, Any],
) -> None:
    hits = result.get("hits")
    if isinstance(hits, list):
        for hit in hits:
            if isinstance(hit, dict) and len(run_state.interception_hits) < MAX_INTERCEPTION_HITS:
                run_state.interception_hits.append({**hit, "step": step.label})
    hits_total = result.get("hits_total")
    if hits_total is None:
        hits_total = len(hits) if isinstance(hits, list) else 0
    run_state.interception_count += _non_negative_int(hits_total)
    run_state.interception_matched_count += _non_negative_int(result.get("matched_count"))
    run_state.interception_effective_count += _non_negative_int(result.get("effective_count"))


def _non_negative_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _type_action(value: Any, *, context: RedactionContext) -> TypeAction:
    if isinstance(value, dict):
        secret_ref = value["secret_ref"]
        text = _secret_text(secret_ref, context=context)
        selector = value.get("selector")
        assert isinstance(selector, str)
        return TypeAction(
            selector,
            text,
            clear=bool(value.get("clear")),
            mode=value.get("mode", "insert_text"),
        )
    raise ScenarioUsageError("scenario type requires secret_ref")


def _secret_text(secret_ref: str, *, context: RedactionContext) -> str:
    if secret_ref not in os.environ:
        raise ScenarioUsageError(f"secret_ref not found: {secret_ref}")
    text = os.environ[secret_ref]
    context.register_secret(text)
    return text


def _validate_sensitive_captures(
    steps: list[ScenarioStep], artifacts: list[CaptureSpec], where: str
) -> None:
    sensitive = False
    recording = False
    for step in steps:
        if step.verb == "screencast_start":
            if sensitive:
                raise ScenarioUsageError(
                    f"{where}steps[{step.index}]: screencast forbidden after frame_type"
                )
            recording = True
        elif step.verb == "screencast_stop":
            recording = False
        if step.verb == "frame_type":
            if recording:
                raise ScenarioUsageError(
                    f"{where}steps[{step.index}]: frame_type forbidden while a screencast is active"
                )
            sensitive = True
        if sensitive and has_capture(step.capture, "screenshot"):
            raise ScenarioUsageError(
                f"{where}steps[{step.index}].capture: screenshot forbidden after frame_type"
            )
    if sensitive and has_capture(artifacts, "screenshot"):
        raise ScenarioUsageError(
            f"{where}artifacts: final screenshot forbidden when frame_type is used"
        )


def _persistable_step_result(
    step: ScenarioStep,
    result: dict[str, Any],
    context: RedactionContext,
) -> dict[str, Any]:
    if step.verb != "eval":
        safe = redact_tree(result, context=context)
        if isinstance(safe, dict) and "hits" in safe:
            # The bounded aggregate lives in result["interception"]; step
            # results must not duplicate it (or the raw wire traffic).
            safe = {key: value for key, value in safe.items() if key != "hits"}
            safe["hits_omitted"] = True
        return safe if isinstance(safe, dict) else {"redacted": True}
    if exports_eval_result(step):
        return _exported_eval_result(step, result, context)
    context.mark(f"$.steps[{step.index}].result.value")
    return {"value": MASK, "value_masked": True}


def _exported_eval_result(
    step: ScenarioStep,
    result: dict[str, Any],
    context: RedactionContext,
) -> dict[str, Any]:
    """Expose an opted-in eval value after redaction and a size bound.

    The value is page-derived and stays untrusted data: registered secrets,
    URLs and sensitive keys are still redacted, and an oversized value is
    replaced by its size rather than truncated mid-structure.
    """
    path = f"$.steps[{step.index}].result.value"
    safe = redact_tree(result.get("value"), context=context, path=path)
    encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), default=str)
    size = len(encoded.encode("utf-8"))
    if size > MAX_EXPORTED_EVAL_BYTES:
        context.mark(path)
        return {
            "value": None,
            "value_exported": True,
            "value_truncated": True,
            "value_bytes": size,
        }
    return {"value": safe, "value_exported": True}


def _wait_text(client: CDPClient, selector: str, expected: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_text = None
    while True:
        last_text = js.get_text(client, selector)["text"]
        if last_text is not None and expected in last_text:
            return {"selector": selector, "text": last_text, "contains": expected}
        if time.monotonic() >= deadline:
            raise CDPTimeout(f"text not found after {timeout}s: {selector} contains {expected}")
        time.sleep(0.05)


def _run_assertions(
    client: CDPClient,
    collector: PassiveCollector,
    run_state: ScenarioRun,
    assertions: list[dict[str, Any]],
) -> None:
    for assertion in assertions:
        name, expected = next(iter(assertion.items()))
        record = {"name": name, "expected": expected, "ok": True}
        if name == "no_console_errors":
            errors = collector.console()["errors"]
            record["actual"] = errors
            record["ok"] = not expected or errors == 0
        elif name == "network_errors_max":
            errors = _network_errors(collector.network()["summary"])
            record["actual"] = errors
            record["ok"] = errors <= expected
        elif name == "text_contains":
            selector, text = expected
            actual = js.get_text(client, selector)["text"]
            record["actual"] = actual
            record["ok"] = actual is not None and text in actual
        if not record["ok"]:
            run_state.finding(
                f"assertion_{name}",
                f"assertion failed: {name}",
            )
        run_state.assertions.append(redact_tree(record, context=collector.redaction))


def _capture_many(
    client: CDPClient,
    collector: PassiveCollector,
    run_state: ScenarioRun,
    artifacts: list[CaptureSpec],
    label: str,
    index: int | None,
    timeout: float,
) -> None:
    seen: dict[str, int] = {}
    for artifact in artifacts:
        seen[artifact.kind] = seen.get(artifact.kind, 0) + 1
        try:
            _capture_one(
                client,
                collector,
                run_state,
                artifact,
                label,
                index,
                timeout,
                ordinal=seen[artifact.kind],
            )
        except ACTION_ERRORS as e:
            run_state.finding(
                "artifact_failed",
                f"{artifact.kind} proof unavailable: {e}",
                step=label,
            )


def _capture_one(
    client: CDPClient,
    collector: PassiveCollector,
    run_state: ScenarioRun,
    artifact: CaptureSpec,
    label: str,
    index: int | None,
    timeout: float,
    *,
    ordinal: int = 1,
) -> None:
    kind = artifact.kind
    stem = f"final-{kind}" if index is None else f"{index:03d}-{slugify(label)}-{kind}"
    if ordinal > 1:
        # Several captures of one kind at a checkpoint (e.g. two element
        # crops): the first keeps the historical name, the next are numbered.
        stem = f"{stem}-{ordinal}"
    if kind == "screenshot":
        options = artifact.screenshot or ScreenshotCapture()
        result = capture.screenshot(
            client,
            str(run_state.evidence_dir / f"{stem}.png"),
            full_page=options.full_page,
            selector=options.selector,
            clip=options.clip,
            padding=options.padding,
        )
        entry = run_state.writer.register_file(
            result["path"],
            classification=ArtifactClassification.OPAQUE_RESTRICTED,
            upload_allowed=False,
        )
        record = _artifact("screenshot", label, entry, run_state.evidence_dir)
        for key in ("full_page", "clip", "selector", "padding"):
            if key in result and (key != "full_page" or result[key]):
                record[key] = result[key]
        run_state.artifacts.append(record)
        return
    if kind == "console":
        entry = run_state.writer.write_json(f"{stem}.json", collector.console())
        run_state.artifacts.append(_artifact("console", label, entry, run_state.evidence_dir))
        return
    if kind == "network":
        entry = run_state.writer.write_json(f"{stem}.json", collector.network())
        run_state.artifacts.append(_artifact("network", label, entry, run_state.evidence_dir))
        return
    if kind == "vitals":
        entry = run_state.writer.write_json(
            f"{stem}.json",
            diagnostics.collect_vitals(
                client,
                settle=0,
                handle=run_state.vitals_handle,
                requested_url=run_state.last_requested_url,
                browser_version=run_state.browser_version,
                allowed_origins=run_state.allowed_origins or None,
                navigation_source=run_state.last_navigation_source,
                navigation_step=run_state.last_navigation_step,
                measurement_environment=run_state.measurement_environment,
                origin_guard=lambda: _assert_current_origin(client, run_state.allowed_origins),
            ),
        )
        run_state.artifacts.append(_artifact("vitals", label, entry, run_state.evidence_dir))
        return
    if kind == "profiler":
        try:
            profiler_result = collector.profiler(client, timeout, artifact.profiler)
        except ProfilerRequestNotFound as error:
            run_state.finding(
                "profiler_request_not_found",
                str(error),
                step=label,
            )
            return
        if profiler_result is None and run_state.last_document_url:
            panels = (
                list(artifact.profiler.panels)
                if artifact.profiler is not None and artifact.profiler.panels is not None
                else None
            )
            profiler_result = dev.profiler(
                client,
                run_state.last_document_url,
                panels=panels,
                timeout=timeout,
                context=collector.context,
            )
            profiler_result["selection"] = _profiler_selection("fallback_navigation")
        if profiler_result is None:
            run_state.finding(
                "profiler_unavailable",
                "X-Debug-Token-Link/X-Debug-Token header not found",
                severity="warning",
                step=label,
            )
            return
        entry = run_state.writer.write_json(
            f"{stem}.json",
            redact_tree(profiler_result, context=collector.redaction),
        )
        run_state.artifacts.append(_artifact("profiler", label, entry, run_state.evidence_dir))


def _artifact(
    kind: str,
    label: str,
    entry: ArtifactEntry,
    evidence_dir: Path,
) -> dict[str, Any]:
    return {
        "type": kind,
        "label": label,
        "path": str(evidence_dir / entry.path),
        "bytes": entry.bytes,
        "mime": entry.mime,
        "sha256": entry.sha256,
        "classification": entry.classification,
        "upload_allowed": entry.upload_allowed,
    }


def _has_vitals_capture(scenario: Scenario) -> bool:
    return has_capture(scenario.artifacts, "vitals") or any(
        has_capture(step.capture, "vitals") for step in scenario.steps
    )


def _vitals_measurement_environment(scenario: Scenario) -> dict[str, Any]:
    """Reproduction conditions embedded in scenario vitals artifacts.

    A CLS measurement depends on the emulation (load order under network/CPU
    throttling) and on the interception rules applied around the journey; the
    artifact carries them plus the scenario digest so the proof is
    self-sufficient without its scenario-result.json sibling.
    """
    preset = (
        dict(emulation.PRESETS[scenario.emulation])
        if scenario.emulation in emulation.PRESETS
        else None
    )
    return {
        "emulation": scenario.emulation,
        "emulation_profile": preset,
        "interception_active": bool(scenario.intercept_rules),
        "interception_rules": list(scenario.intercept_rules),
        "scenario_sha256": scenario.composition.sha256 if scenario.composition else None,
    }


def _assert_origin(
    client: CDPClient,
    scenario: Scenario,
    step: ScenarioStep,
    origins: tuple[str, ...],
) -> None:
    if step.verb == "goto":
        assert_url_allowed(_absolute_url(scenario.base_url, step.value), origins)
    else:
        assert_url_allowed(_current_url(client), origins)


def _assert_current_origin(client: CDPClient, origins: tuple[str, ...]) -> str:
    current_url = _current_url(client)
    assert_url_allowed(current_url, origins)
    return current_url


def _current_url(client: CDPClient, *, timeout: float | None = None) -> str:
    current_url = js.evaluate(client, "window.location.href", timeout=timeout)
    if not isinstance(current_url, str):
        raise ScenarioUsageError("current URL cannot be determined")
    return current_url


def _absolute_url(base_url: str, value: str) -> str:
    return urllib.parse.urljoin(base_url.rstrip("/") + "/", value)


def _events(events: list[CDPEvent], names: tuple[str, ...]) -> list[CDPEvent]:
    return [event for event in events if event.get("method") in names]


def _network_summary(requests: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(requests),
        "failed": sum(1 for r in requests if r.get("failed")),
        "errors_4xx_5xx": sum(1 for r in requests if (r.get("status") or 0) >= 400),
        "bytes": sum(r.get("encodedBytes") or 0 for r in requests),
    }


def _network_errors(summary: dict[str, int]) -> int:
    return summary.get("failed", 0) + summary.get("errors_4xx_5xx", 0)


def _run_key(name: str, *, run_id: str | None = None) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    prefix = f"{run_id}-" if run_id else ""
    return slugify(f"{prefix}{name}-{stamp}")


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-")
    return slug[:120] or "scenario"


def _required_str(data: dict[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ScenarioUsageError(f"{where}{key} must be a non-empty string")
    return value


def _required_dict(data: dict[str, Any], key: str, where: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ScenarioUsageError(f"{where}{key} must be an object")
    return value


def _require_pair(value: Any, label: str) -> None:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not isinstance(value[0], str)
        or not isinstance(value[1], str)
    ):
        raise ScenarioUsageError(f"{label} must be [selector, text]")


def _unknown(data: dict[str, Any], allowed: set[str], where: str) -> None:
    non_string = [key for key in data if not isinstance(key, str)]
    if non_string:
        rendered = ", ".join(sorted(repr(key) for key in non_string))
        raise ScenarioUsageError(f"{where}field names must be strings: {rendered}")
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ScenarioUsageError(f"{where}unknown field(s): {', '.join(unknown)}")
