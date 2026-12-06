import json
import stat
from pathlib import Path

import pytest

from cdpx import discovery, scenario_compiler, scenarios
from cdpx.action_model import TypeAction
from cdpx.artifacts import scan_canaries
from cdpx.cli import main
from cdpx.client import CDPClient
from cdpx.orchestration import OrchestrationContext
from cdpx.primitives import emulation, profiler


def client_for(mock):
    target_id = next(iter(mock.targets))
    mock.targets[target_id]["url"] = "http://shop.test/"
    target = discovery.pick_page("127.0.0.1", mock.http_port, target_id)
    return CDPClient(target["webSocketDebuggerUrl"], timeout=5)


def orchestration(origins: str = "http://*.test") -> OrchestrationContext:
    return OrchestrationContext.from_origins(origins)


def vitals_snapshot(metric_updates: dict | None = None, **overrides) -> dict:
    """A valid isolated-world collector snapshot for scripted reads."""
    snapshot = {
        "schema": "cdpx.vitals/v3",
        "collector_version": 3,
        "document_observed": True,
        "arm_scope": "document-start",
        "supported": {"lcp": True, "layout_shift": True, "event_timing": True},
        "errors": [],
        "dropped_entries": 0,
        "interaction_entry_count": 0,
        "metrics": {
            "lcp": 0,
            "cls": 0,
            "raw_sum": 0,
            "inp": 0,
            "total_entries": 0,
            "ignored_recent_input": 0,
            "winning_window": None,
        },
        "context": {
            "navigation_type": "navigate",
            "document_url": "http://shop.test/product",
            "time_origin": 1730000000000,
            "viewport": {"width": 1440, "height": 900, "dpr": 1},
        },
    }
    if metric_updates is not None:
        snapshot["metrics"].update(metric_updates)
    snapshot.update(overrides)
    return snapshot


def test_passive_profiler_prefers_current_document_over_late_favicon(monkeypatch):
    collector = scenarios.PassiveCollector(orchestration())
    collector.profiler_hits = [
        {
            "url": "http://shop.test/scenario/profiler/baseline?variant=baseline",
            "link": "http://shop.test/_profiler/main",
        },
        {
            "url": "http://shop.test/favicon.ico",
            "link": "http://shop.test/_profiler/favicon",
        },
    ]
    monkeypatch.setattr(
        scenarios,
        "_current_url",
        lambda client: "http://shop.test/scenario/profiler/baseline?variant=baseline#result",
    )
    monkeypatch.setattr(
        profiler,
        "collect_profiler_report",
        lambda client, hit, **kwargs: hit,
    )

    result = collector.profiler(object(), 1.0)

    assert result["link"] == "http://shop.test/_profiler/main"


def test_passive_profiler_selects_latest_matching_request(monkeypatch):
    collector = scenarios.PassiveCollector(orchestration())
    collector.profiler_hits = [
        {
            "url": "http://shop.test/checkout/cart",
            "link": "http://shop.test/_profiler/document",
            "method": "GET",
            "resource_type": "document",
        },
        {
            "url": "http://shop.test/checkout/cart/line-item",
            "link": "http://shop.test/_profiler/first-fetch",
            "method": "POST",
            "resource_type": "fetch",
        },
        {
            "url": "http://shop.test/favicon.ico",
            "link": "http://shop.test/_profiler/favicon",
            "method": "GET",
            "resource_type": "other",
        },
        {
            "url": "http://shop.test/checkout/cart/recalculate?token=secret",
            "link": "http://shop.test/_profiler/latest-fetch",
            "method": "POST",
            "resource_type": "fetch",
        },
    ]
    monkeypatch.setattr(scenarios, "_current_url", lambda client: "http://shop.test/checkout")
    monkeypatch.setattr(
        profiler,
        "collect_profiler_report",
        lambda client, hit, **kwargs: {"url": hit["url"], "link": hit["link"]},
    )
    options = scenarios.ProfilerCapture(
        panels=("db",),
        request=scenarios.ProfilerRequestSelector(
            url_prefix="/checkout/cart",
            resource_type="fetch",
            method="POST",
        ),
    )

    result = collector.profiler(object(), 1.0, options)

    assert result["link"] == "http://shop.test/_profiler/latest-fetch"
    assert result["selection"] == {
        "mode": "request_selector",
        "criteria": {
            "url_prefix": "/checkout/cart",
            "resource_type": "fetch",
            "method": "POST",
        },
        "matched": {"resource_type": "fetch", "method": "POST"},
    }


def test_passive_profiler_explicit_selector_fails_closed(monkeypatch):
    collector = scenarios.PassiveCollector(orchestration())
    collector.profiler_hits = [
        {
            "url": "http://shop.test/checkout",
            "link": "http://shop.test/_profiler/document",
            "method": "GET",
            "resource_type": "document",
        }
    ]
    monkeypatch.setattr(scenarios, "_current_url", lambda client: "http://shop.test/checkout")
    options = scenarios.ProfilerCapture(
        request=scenarios.ProfilerRequestSelector(url_prefix="/checkout/cart")
    )

    with pytest.raises(scenarios.ProfilerRequestNotFound, match="url_prefix=/checkout/cart"):
        collector.profiler(object(), 1.0, options)


def test_passive_collector_correlates_profiler_request_metadata():
    collector = scenarios.PassiveCollector(orchestration())

    collector._ingest(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "request": {"url": "http://shop.test/checkout/cart", "method": "POST"},
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "response": {
                        "url": "http://shop.test/checkout/cart",
                        "status": 200,
                        "headers": {"X-Debug-Token-Link": "http://shop.test/_profiler/target"},
                    },
                },
            },
        ]
    )

    assert collector.profiler_hits[0]["request_id"] == "R1"
    assert collector.profiler_hits[0]["method"] == "POST"
    assert collector.profiler_hits[0]["resource_type"] == "fetch"


def test_passive_collector_keeps_previous_request_metadata_for_redirect_hit():
    collector = scenarios.PassiveCollector(orchestration())

    collector._ingest(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Document",
                    "request": {"url": "http://shop.test/old", "method": "POST"},
                },
            },
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Document",
                    "redirectResponse": {
                        "url": "http://shop.test/old",
                        "status": 302,
                        "headers": {"X-Debug-Token": "redirect-token"},
                    },
                    "request": {"url": "http://shop.test/new", "method": "GET"},
                },
            },
        ]
    )

    assert collector.profiler_hits[0]["url"] == "http://shop.test/old"
    assert collector.profiler_hits[0]["method"] == "POST"
    assert collector.profiler_hits[0]["resource_type"] == "document"
    assert collector.requests["R1"]["url"] == "http://shop.test/new"
    assert collector.requests["R1"]["method"] == "GET"


def test_parse_scenario_with_step_capture():
    """The parser turns a complete declarative scenario into a typed object
    that preserves the emulation context and the captures attached to each step."""
    scenario = scenarios.parse(
        {
            "name": "checkout_guest_add_to_cart",
            "context": {"base_url": "http://shop.localhost", "emulation": "mobile"},
            "steps": [
                {
                    "label": "product",
                    "goto": "/produit/42",
                    "capture": ["screenshot", "console"],
                },
                {"wait_text": ["#count", "1"]},
            ],
            "assertions": [{"text_contains": ["#count", "1"]}],
            "artifacts": ["network"],
        }
    )

    #: the name, the context's emulation, and the per-step captures survive
    #: parsing with no loss and no overwriting default value
    assert scenario.name == "checkout_guest_add_to_cart"
    assert scenario.emulation == "mobile"
    assert [capture.kind for capture in scenario.steps[0].capture] == ["screenshot", "console"]


def test_parse_scenario_accepts_desktop_emulation_preset():
    """The desktop preset (1440x900, scale factor 1) is a first-class context
    emulation value: evidence capture lanes rely on it for PC-sized proofs."""
    scenario = scenarios.parse(
        {
            "name": "evidence_desktop_capture",
            "context": {"base_url": "http://shop.localhost", "emulation": "desktop"},
            "steps": [{"goto": "/produit/42"}],
        }
    )

    assert scenario.emulation == "desktop"
    assert scenario.emulation in emulation.PRESETS
    metrics = emulation.PRESETS["desktop"]["metrics"]
    assert metrics["width"] == 1440 and metrics["height"] == 900
    assert metrics["deviceScaleFactor"] == 1


def test_scenario_viewport_step_applies_device_metrics(mock, tmp_path):
    """A viewport step switches device metrics mid-journey (single run): the
    evidence lanes capture the desktop and mobile variants of one outcome
    without a second supervised session."""
    scenario = scenarios.parse(
        {
            "name": "dual_variant_capture",
            "context": {"base_url": "http://shop.test", "emulation": "desktop"},
            "steps": [
                {"label": "open", "goto": "/product"},
                {"viewport": "mobile"},
                {"viewport": "desktop"},
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )

    assert result["verdict"] == "pass"
    overrides = mock.commands_for("Emulation.setDeviceMetricsOverride")
    assert overrides == [
        {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        {"width": 390, "height": 844, "deviceScaleFactor": 3, "mobile": True},
        {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
    ]


def test_scenario_structured_screenshots_crop_elements_and_regions(mock, tmp_path):
    """A checkpoint can keep several crops: an element with padding and a
    document region. The first screenshot keeps the historical file name,
    the next ones are numbered, and every crop records its region."""
    scenario = scenarios.parse(
        {
            "name": "doc_captures",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "label": "rules",
                    "goto": "/admin",
                    "capture": [
                        {"screenshot": {"selector": "#rule-builder", "padding": 8}},
                        {"screenshot": {"clip": {"x": 0, "y": 0, "width": 640, "height": 400}}},
                        "screenshot",
                    ],
                }
            ],
            "artifacts": [{"screenshot": {"full_page": True}}],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )

    assert result["verdict"] == "pass", result["findings"]
    shots = [artifact for artifact in result["artifacts"] if artifact["type"] == "screenshot"]
    assert [Path(shot["path"]).name for shot in shots] == [
        "000-rules-screenshot.png",
        "000-rules-screenshot-2.png",
        "000-rules-screenshot-3.png",
        "final-screenshot.png",
    ]
    assert shots[0]["selector"] == "#rule-builder" and shots[0]["padding"] == 8
    assert shots[0]["clip"] == {"x": 2.0, "y": 12.0, "width": 116.0, "height": 66.0}
    assert shots[1]["clip"] == {"x": 0.0, "y": 0.0, "width": 640.0, "height": 400.0}
    assert "clip" not in shots[2] and shots[3]["full_page"] is True
    captures = mock.commands_for("Page.captureScreenshot")
    assert [("clip" in params) for params in captures] == [True, True, False, False]
    assert captures[3]["captureBeyondViewport"] is True


def test_scenario_missing_screenshot_element_is_an_artifact_finding(mock, tmp_path):
    mock.on_eval(
        "__cdpx_capture_geometry",
        json.dumps({"viewport": {"x": 0, "y": 0, "width": 8, "height": 6}, "found": False}),
    )
    scenario = scenarios.parse(
        {
            "name": "missing_crop",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/", "capture": [{"screenshot": {"selector": "#gone"}}]}],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["verdict"] == "fail"
    assert result["findings"][0]["code"] == "artifact_failed"
    assert "selector not found" in result["findings"][0]["message"]


def test_structured_screenshot_stays_forbidden_after_frame_type():
    with pytest.raises(scenarios.ScenarioUsageError, match="screenshot forbidden"):
        scenarios.parse(
            {
                "name": "psp",
                "context": {"base_url": "https://shop.test"},
                "steps": [
                    {
                        "frame_type": {
                            "selector": "iframe",
                            "frame_origin": "https://psp.test",
                            "secret_ref": "CARD",
                        }
                    },
                    {"wait_ms": 0, "capture": [{"screenshot": {"selector": "#ok"}}]},
                ],
            }
        )


def test_parse_rejects_unknown_viewport_profile():
    with pytest.raises(scenarios.ScenarioUsageError, match="viewport"):
        scenarios.parse(
            {
                "name": "bad_viewport",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"viewport": "tablet"}],
            }
        )


def test_parse_attributed_vitals_journey_with_bounded_wait_and_interception():
    scenario = scenarios.parse(
        {
            "name": "blocked_widget",
            "context": {
                "base_url": "http://shop.test",
                "intercept": ["*widget.js* => block"],
            },
            "steps": [
                {"goto": "/product"},
                {"key": "PageDown"},
                {"click": "#load-widget"},
                {"wait_ms": 750},
            ],
            "artifacts": ["vitals"],
        }
    )

    assert scenario.intercept_rules == ("*widget.js* => block",)
    assert scenario.steps[-1].value == 750
    assert scenario.artifacts == [scenarios.CaptureSpec("vitals")]
    assert scenarios.validation_result(scenario)["required_authority"] == "privileged"


@pytest.mark.parametrize("wait_ms", [-1, 60_001, True, 1.5])
def test_parse_rejects_unbounded_scenario_wait(wait_ms):
    with pytest.raises(scenarios.ScenarioUsageError, match="wait_ms"):
        scenarios.parse(
            {
                "name": "bad_wait",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"wait_ms": wait_ms}],
            }
        )


def test_parse_structured_profiler_capture_for_step_and_final_artifact():
    scenario = scenarios.parse(
        {
            "name": "targeted-profiler",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "goto": "/checkout",
                    "capture": [
                        {
                            "profiler": {
                                "panels": ["time", "db", "shopware_cart"],
                                "request": {
                                    "url_prefix": "/checkout/cart",
                                    "resource_type": "fetch",
                                    "method": "post",
                                },
                            }
                        }
                    ],
                }
            ],
            "artifacts": [{"profiler": {"panels": []}}],
        }
    )

    checkpoint = scenario.steps[0].capture[0]
    assert checkpoint.kind == "profiler"
    assert checkpoint.profiler == scenarios.ProfilerCapture(
        panels=("time", "db", "shopware_cart"),
        request=scenarios.ProfilerRequestSelector(
            url_prefix="/checkout/cart",
            resource_type="fetch",
            method="POST",
        ),
    )
    assert scenario.artifacts == [
        scenarios.CaptureSpec("profiler", scenarios.ProfilerCapture(panels=()))
    ]
    assert scenarios.validation_result(scenario)["required_authority"] == "privileged"


@pytest.mark.parametrize(
    ("profiler_options", "message"),
    [
        ({"panels": ["db", "db"]}, "entries must be unique"),
        ({"panels": ["unknown"]}, "unknown panel"),
        ({"request": {}}, "at least one selector"),
        ({"request": {"url_prefix": None}}, "url_prefix must not be null"),
        ({"request": {"resource_type": None}}, "resource_type must not be null"),
        ({"request": {"method": None}}, "method must not be null"),
        (
            {"request": {"url_prefix": "/checkout", "method": None}},
            "method must not be null",
        ),
        ({"request": {"url_prefix": "https://shop.test/cart"}}, "absolute path prefix"),
        ({"request": {"url_prefix": "/cart?token=secret"}}, "without query"),
        ({"request": {"resource_type": "image"}}, "must be one of"),
        ({"request": {"method": "BAD METHOD"}}, "valid HTTP method"),
    ],
)
def test_parse_rejects_invalid_structured_profiler_capture(profiler_options, message):
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.parse(
            {
                "name": "invalid-profiler",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"goto": "/", "capture": [{"profiler": profiler_options}]}],
            }
        )


def test_parse_rejects_duplicate_profiler_capture():
    with pytest.raises(scenarios.ScenarioUsageError, match="profiler capture must be unique"):
        scenarios.parse(
            {
                "name": "duplicate-profiler",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"goto": "/", "capture": ["profiler", {"profiler": {}}]}],
            }
        )


def test_parse_rejects_unknown_field():
    """An unknown key in the YAML is a usage error right at parsing: a
    typo cannot silently disable a step or an assertion."""
    #: the rejection names the faulty field before any contact with a browser
    with pytest.raises(scenarios.ScenarioUsageError, match="unknown field"):
        scenarios.parse(
            {
                "name": "bad",
                "context": {"base_url": "http://x.test"},
                "steps": [{"goto": "/"}],
                "unexpected": True,
            }
        )


def test_parse_rejects_cleartext_type_pair():
    """The [selector, text] form of a type step would put the secret in
    the clear in the YAML: it is refused right at validation, step
    position included, before any preparation or connection."""
    #: the refusal happens at parsing, localized, and names the secret_ref requirement
    with pytest.raises(
        scenarios.ScenarioUsageError, match=r"steps\[0\]\.type requires an object with secret_ref"
    ):
        scenarios.parse(
            {
                "name": "cleartext",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"type": ["#password", "hunter2"]}],
            }
        )


def test_parse_rejects_boolean_network_error_limit_to_match_the_schema():
    with pytest.raises(scenarios.ScenarioUsageError, match="network_errors_max must be an integer"):
        scenarios.parse(
            {
                "name": "boolean_limit",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"goto": "/"}],
                "assertions": [{"network_errors_max": True}],
            }
        )


def test_load_expands_nested_fragments_with_qualified_labels_and_provenance(tmp_path):
    """A scenario compiles nested fragments depth-first at the include site,
    qualifies their labels, and retains a portable source chain for every
    expanded step."""
    fragments = tmp_path / "fragments"
    fragments.mkdir()
    (fragments / "confirm.yml").write_text(
        """
schema: cdpx.scenario-fragment/v1
name: confirmation
steps:
  - label: done
    wait_text: ["#status", "added"]
""",
        encoding="utf-8",
    )
    (fragments / "cart.yml").write_text(
        """
schema: cdpx.scenario-fragment/v1
name: add_to_cart
steps:
  - label: add
    click: "#add"
  - include:
      path: confirm.yml
      as: confirm
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "checkout.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: checkout
context:
  base_url: http://shop.test
steps:
  - label: product
    goto: /product
  - include:
      path: fragments/cart.yml
      as: cart
  - label: finish
    wait_visible: "#receipt"
""",
        encoding="utf-8",
    )

    scenario = scenarios.load(entrypoint)

    assert [step.label for step in scenario.steps] == [
        "product",
        "cart.add",
        "cart.confirm.done",
        "finish",
    ]
    assert [step.index for step in scenario.steps] == [0, 1, 2, 3]
    assert scenario.steps[2].source is not None
    assert scenario.steps[2].source.as_dict() == {
        "path": "fragments/confirm.yml",
        "step": 0,
        "include_chain": [
            {"path": "checkout.yml", "step": 1},
            {"path": "fragments/cart.yml", "step": 1},
        ],
    }
    assert scenario.composition is not None
    assert [item.path for item in scenario.composition.dependencies] == [
        "checkout.yml",
        "fragments/cart.yml",
        "fragments/confirm.yml",
    ]
    assert len(scenario.composition.sha256) == 64


def test_load_interpolates_base_url_with_workspace_placeholder_rules(tmp_path):
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: environment_base_url
context:
  base_url: "${APP_URL:-http://fallback.test}/$$health"
steps:
  - goto: /
""",
        encoding="utf-8",
    )

    resolved = scenarios.load(entrypoint, environ={"APP_URL": "http://shop.test"})
    defaulted = scenarios.load(entrypoint, environ={})

    assert resolved.base_url == "http://shop.test/$health"
    assert defaulted.base_url == "http://fallback.test/$health"


def test_load_rejects_undefined_base_url_variable_without_exposing_values(tmp_path):
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: missing_environment_base_url
context:
  base_url: "${MISSING_APP_URL}"
steps:
  - goto: /
""",
        encoding="utf-8",
    )

    with pytest.raises(scenarios.ScenarioUsageError) as excinfo:
        scenarios.load(
            entrypoint,
            environ={"UNRELATED_SECRET": "should-never-appear"},
        )

    message = str(excinfo.value)
    assert "context.base_url: undefined environment variable: MISSING_APP_URL" in message
    assert "should-never-appear" not in message


def test_fragment_paths_are_relative_to_the_including_file_not_cwd(tmp_path, monkeypatch):
    """Changing cwd cannot change which fragment an include resolves."""
    bundle = tmp_path / "bundle"
    nested = bundle / "flows"
    fragments = bundle / "fragments"
    other = tmp_path / "other"
    nested.mkdir(parents=True)
    fragments.mkdir()
    other.mkdir()
    (fragments / "shared.yml").write_text(
        """
schema: cdpx.scenario-fragment/v1
name: shared
steps:
  - click: "#shared"
""",
        encoding="utf-8",
    )
    entrypoint = nested / "checkout.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: checkout
context:
  base_url: http://shop.test
steps:
  - include:
      path: ../fragments/shared.yml
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(other)

    scenario = scenarios.load(entrypoint, root=bundle)

    assert [step.label for step in scenario.steps] == ["shared.000-click"]
    assert scenario.steps[0].source is not None
    assert scenario.steps[0].source.path == "fragments/shared.yml"


@pytest.mark.parametrize(
    ("include_path", "message"),
    [
        ("https://example.test/fragment.yml", "remote include forbidden"),
        ("/tmp/fragment.yml", "absolute include forbidden"),
        (r"C:\\scenarios\\fragment.yml", "absolute include forbidden"),
        ("fragments/*.yml", "glob include forbidden"),
        ("../outside.yml", "escapes scenario root"),
    ],
)
def test_load_rejects_non_portable_include_paths(tmp_path, include_path, message):
    scenario_root = tmp_path / "scenarios"
    scenario_root.mkdir()
    (tmp_path / "outside.yml").write_text("outside: true\n", encoding="utf-8")
    entrypoint = scenario_root / "checkout.yml"
    entrypoint.write_text(
        f"""
schema: cdpx.scenario/v1
name: checkout
context:
  base_url: http://shop.test
steps:
  - include:
      path: {include_path}
""",
        encoding="utf-8",
    )

    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.load(entrypoint, root=scenario_root)


def test_load_rejects_a_fragment_symlink_that_escapes_the_root(tmp_path):
    scenario_root = tmp_path / "scenarios"
    scenario_root.mkdir()
    outside = tmp_path / "outside.yml"
    outside.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: outside
steps:
  - click: "#outside"
""",
        encoding="utf-8",
    )
    (scenario_root / "linked.yml").symlink_to(outside)
    entrypoint = scenario_root / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: symlink_escape
context:
  base_url: http://shop.test
steps:
  - include: {path: linked.yml}
""",
        encoding="utf-8",
    )

    with pytest.raises(scenarios.ScenarioUsageError, match="escapes scenario root"):
        scenarios.load(entrypoint, root=scenario_root)


def test_load_rejects_fragment_cycles_with_the_complete_chain(tmp_path):
    (tmp_path / "a.yml").write_text(
        """
schema: cdpx.scenario-fragment/v1
name: a
steps:
  - include:
      path: b.yml
""",
        encoding="utf-8",
    )
    (tmp_path / "b.yml").write_text(
        """
schema: cdpx.scenario-fragment/v1
name: b
steps:
  - include:
      path: a.yml
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "root.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: root
context:
  base_url: http://shop.test
steps:
  - include:
      path: a.yml
""",
        encoding="utf-8",
    )

    with pytest.raises(scenarios.ScenarioUsageError, match="include cycle") as excinfo:
        scenarios.load(entrypoint)

    assert "a.yml -> b.yml -> a.yml" in str(excinfo.value)


def test_load_requires_unique_include_aliases_and_reserves_with(tmp_path):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: shared
steps:
  - click: "#button"
""",
        encoding="utf-8",
    )
    duplicate = tmp_path / "duplicate.yml"
    duplicate.write_text(
        """
schema: cdpx.scenario/v1
name: duplicate
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml}
  - include: {path: fragment.yml}
""",
        encoding="utf-8",
    )
    parameterized = tmp_path / "parameterized.yml"
    parameterized.write_text(
        """
schema: cdpx.scenario/v1
name: parameterized
context:
  base_url: http://shop.test
steps:
  - include:
      path: fragment.yml
      with: {selector: "#button"}
""",
        encoding="utf-8",
    )

    with pytest.raises(scenarios.ScenarioUsageError, match="duplicate include alias: shared"):
        scenarios.load(duplicate)
    with pytest.raises(scenarios.ScenarioUsageError, match=r"unknown field\(s\): with"):
        scenarios.load(parameterized)


@pytest.mark.parametrize(
    "invalid_yaml",
    [
        """schema: cdpx.scenario/v1
name: invalid
context: {base_url: http://shop.test}
steps: []
1: value
""",
        """schema: cdpx.scenario/v1
name: invalid
context: {base_url: http://shop.test}
steps:
  - include:
      path: fragment.yml
      1: value
""",
    ],
)
def test_load_rejects_non_string_yaml_keys_as_usage_errors(tmp_path, invalid_yaml):
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(invalid_yaml, encoding="utf-8")

    with pytest.raises(scenarios.ScenarioUsageError, match="field names must be strings: 1"):
        scenarios.load(entrypoint)


@pytest.mark.parametrize(
    ("fragment_header", "message"),
    [
        ("name: legacy_fragment", "unexpected fragment schema"),
        (
            "schema: cdpx.scenario-fragment/v1\nname: owns_context\ncontext: {}",
            r"unknown field\(s\): context",
        ),
    ],
)
def test_fragments_are_versioned_and_cannot_own_scenario_context(
    tmp_path, fragment_header, message
):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        f"""
{fragment_header}
steps:
  - click: "#button"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: root
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml}
""",
        encoding="utf-8",
    )

    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.load(entrypoint)


def test_load_applies_max_actions_after_fragment_expansion(tmp_path):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: shared
steps:
  - click: "#one"
  - click: "#two"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "root.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: root
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml}
  - wait_visible: "#done"
""",
        encoding="utf-8",
    )

    with pytest.raises(
        scenarios.ScenarioUsageError,
        match=r"--max-actions budget exceeded: 3 > 2",
    ):
        scenarios.load(entrypoint, max_actions=2)


def test_compiler_enforces_hard_include_depth_limit(tmp_path, monkeypatch):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: fragment
steps:
  - click: "#button"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: depth
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(scenario_compiler, "MAX_INCLUDE_DEPTH", 0)

    with pytest.raises(scenarios.ScenarioUsageError, match="maximum include depth exceeded"):
        scenarios.load(entrypoint)


def test_compiler_enforces_hard_file_limit(tmp_path, monkeypatch):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: fragment
steps:
  - click: "#button"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: files
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(scenario_compiler, "MAX_SCENARIO_FILES", 1)

    with pytest.raises(scenarios.ScenarioUsageError, match="scenario file limit exceeded"):
        scenarios.load(entrypoint)


def test_compiler_enforces_hard_expanded_step_limit(tmp_path, monkeypatch):
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: steps
context:
  base_url: http://shop.test
steps:
  - click: "#one"
  - click: "#two"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(scenario_compiler, "MAX_EXPANDED_STEPS", 1)

    with pytest.raises(scenarios.ScenarioUsageError, match="step limit exceeded"):
        scenarios.load(entrypoint)


def test_load_reads_a_fragment_once_when_included_multiple_times(tmp_path, monkeypatch):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: shared
steps:
  - click: "#button"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "root.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: root
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml, as: first}
  - include: {path: fragment.yml, as: second}
""",
        encoding="utf-8",
    )
    original = Path.read_bytes
    reads = 0

    def counted(path):
        nonlocal reads
        if path.resolve() == fragment.resolve():
            reads += 1
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", counted)

    scenario = scenarios.load(entrypoint)

    assert [step.label for step in scenario.steps] == ["first.000-click", "second.000-click"]
    assert reads == 1


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="scenario-run",
    scenario_id="orchestration-control.run-declarative-business-scenario",
    target="cdp-mock",
    proof_level="contract",
    proves=["A nominal scenario returns a pass verdict and materializes its proofs in order."],
)
def test_run_scenario_happy_path_with_checkpoint_artifacts(mock, tmp_path, evidence_case):
    """A nominal scenario (goto, click, wait_text) passes on the mock and
    materializes the checkpoint captures then the final artifacts to disk,
    in the declared order."""
    mock.on_eval(
        "getBoundingClientRect",
        json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}),
    )
    mock.on_eval("innerText", "0", "1", "1")
    mock.on_eval("querySelector", True)
    scenario = scenarios.parse(
        {
            "name": "cart",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"label": "product", "goto": "/product", "capture": ["screenshot", "network"]},
                {"label": "add", "click": "#add", "capture": ["console"]},
                {"label": "cart_count", "wait_text": ["#cart-count", "1"]},
            ],
            "assertions": [
                {"no_console_errors": True},
                {"network_errors_max": 0},
                {"text_contains": ["#cart-count", "1"]},
            ],
            "artifacts": ["screenshot", "console", "network"],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )

    #: pass verdict with no findings at all: the three steps and the three
    #: observability assertions all succeeded
    assert result["verdict"] == "pass"
    assert result["findings"] == []
    assert len(result["steps"]) == 3
    artifact_types = [artifact["type"] for artifact in result["artifacts"]]
    #: the checkpoint captures precede the final artifacts, in the order
    #: the scenario requested them
    assert artifact_types == [
        "screenshot",
        "network",
        "console",
        "screenshot",
        "console",
        "network",
    ]
    #: each artifact announced in the result actually exists on disk
    assert all(Path(artifact["path"]).exists() for artifact in result["artifacts"])

    if evidence_case is not None:
        for index, artifact in enumerate(result["artifacts"]):
            label = f"{artifact['type']} #{index}"
            if artifact["type"] == "screenshot":
                evidence_case.attach_screenshot(artifact["path"], label=label)
            else:
                evidence_case.attach_file(artifact["path"], label)


def test_scenario_captures_vitals_and_proves_interception_matches(mock, tmp_path):
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps({"x": 10, "y": 20, "width": 30, "height": 40}),
    )
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot({"lcp": 120}))
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "WIDGET1",
                    "request": {"url": "http://shop.test/assets/widget.js"},
                    "resourceType": "Script",
                    "frameId": "FRAME1",
                },
            }
        ]
    )
    scenario = scenarios.parse(
        {
            "name": "blocked_widget",
            "context": {
                "base_url": "http://shop.test",
                "intercept": ["*widget.js* => block"],
            },
            "steps": [
                {"goto": "/product"},
                {"key": "PageDown"},
                {"click": "#load-widget"},
                {"wait_ms": 0},
            ],
            "artifacts": ["vitals"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=1,
            settle=0,
            context=orchestration(),
        )

    assert result["verdict"] == "pass"
    assert result["interception"]["matched_count"] == 1
    assert result["interception"]["effective_count"] == 1
    assert result["interception"]["hits"] == [
        {"url": "http://shop.test/assets/widget.js", "action": "block", "step": "002-click"}
    ]
    vitals_artifact = next(item for item in result["artifacts"] if item["type"] == "vitals")
    captured = json.loads(Path(vitals_artifact["path"]).read_text(encoding="utf-8"))
    assert captured["status"] == "measured"
    assert captured["metrics"]["cls"]["value"] == 0
    assert captured["metrics"]["cls"]["raw_sum"] == 0
    #: the proof is bound to the journey's document and conditions
    assert captured["document"]["requested_url"] == "http://shop.test/product"
    assert captured["document"]["document_url"] == "http://shop.test/product"
    assert captured["document"]["navigation_source"] == "goto"
    goto_label = next(step["label"] for step in result["steps"] if step["verb"] == "goto")
    assert captured["document"]["navigation_step"] == goto_label
    assert captured["browser_version"] == "Chrome/126.0.0.0"
    assert captured["captured_at"].endswith("Z")
    #: the collector is registered BEFORE the first navigation so the journey
    #: document is instrumented from its first script, and the registration
    #: is removed once the run is over
    registrations = mock.commands_for("Page.addScriptToEvaluateOnNewDocument")
    assert registrations
    navigate_index = next(
        index
        for index, (_target, method, _params) in enumerate(mock.commands)
        if method == "Page.navigate"
    )
    registration_index = next(
        index
        for index, (_target, method, _params) in enumerate(mock.commands)
        if method == "Page.addScriptToEvaluateOnNewDocument"
    )
    assert registration_index < navigate_index
    assert mock.commands_for("Page.createIsolatedWorld")
    assert mock.commands_for("Page.removeScriptToEvaluateOnNewDocument") == [
        {"identifier": "SCRIPT-1"}
    ]
    #: the artifact carries the reproduction conditions of the measurement
    assert captured["measurement_environment"] == {
        "emulation": None,
        "emulation_profile": None,
        "interception_active": True,
        "interception_rules": ["*widget.js* => block"],
        "scenario_sha256": None,
    }
    #: step results never duplicate the bounded interception aggregate
    click_step = next(step for step in result["steps"] if step["verb"] == "click")
    assert "hits" not in click_step["result"]
    assert click_step["result"]["hits_omitted"] is True
    assert click_step["result"]["matched_count"] == 1
    assert mock.commands_for("Fetch.failRequest") == [
        {"requestId": "WIDGET1", "errorReason": "BlockedByClient"}
    ]


def test_scenario_vitals_without_goto_measures_current_document(mock, tmp_path):
    """A scenario without any goto still produces a bound vitals proof for
    the current document: the collector arms inside an isolated world and
    reports its availability status explicitly."""
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot(
            {
                "cls": 0.05,
                "raw_sum": 0.05,
                "total_entries": 1,
                "winning_window": {
                    "value": 0.05,
                    "start_time": 100,
                    "end_time": 100,
                    "duration": 0,
                    "entry_count": 1,
                    "entries": [
                        {
                            "value": 0.05,
                            "start_time": 100,
                            "duration": 0,
                            "had_recent_input": False,
                            "sources": [],
                            "source_count": 0,
                            "sources_truncated": False,
                        }
                    ],
                    "entries_truncated": False,
                },
            },
            context={
                "navigation_type": "navigate",
                "document_url": "http://shop.test/",
                "time_origin": 1730000000000,
                "viewport": {"width": 1440, "height": 900, "dpr": 1},
            },
        ),
    )
    scenario = scenarios.parse(
        {
            "name": "no_navigation_vitals",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"wait_ms": 0}],
            "artifacts": ["vitals"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=1,
            settle=0,
            context=orchestration(),
        )

    assert result["verdict"] == "pass"
    vitals_artifact = next(item for item in result["artifacts"] if item["type"] == "vitals")
    captured = json.loads(Path(vitals_artifact["path"]).read_text(encoding="utf-8"))
    assert captured["status"] == "measured"
    assert captured["metrics"]["cls"]["value"] == 0.05
    assert captured["document"]["requested_url"] is None
    assert captured["document"]["document_url"] == "http://shop.test/"
    assert captured["document"]["navigation_source"] == "current-document"
    assert captured["document"]["navigation_step"] is None


def test_scenario_vitals_keeps_requested_url_distinct_from_redirected_document(mock, tmp_path):
    """After an allowed redirect the proof keeps BOTH URLs: the requested
    one and the document actually displayed, with the 'redirect' source."""
    mock.on_eval("window.location.href", "http://shop.test/final")
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot(
            context={
                "navigation_type": "navigate",
                "document_url": "http://shop.test/final",
                "time_origin": 1730000000000,
                "viewport": {"width": 1440, "height": 900, "dpr": 1},
            }
        ),
    )
    scenario = scenarios.parse(
        {
            "name": "redirected_vitals",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/product"}, {"wait_ms": 0}],
            "artifacts": ["vitals"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=1,
            settle=0,
            context=orchestration(),
        )

    assert result["verdict"] == "pass"
    vitals_artifact = next(item for item in result["artifacts"] if item["type"] == "vitals")
    captured = json.loads(Path(vitals_artifact["path"]).read_text(encoding="utf-8"))
    assert captured["status"] == "measured"
    #: the requested URL survives the redirect instead of being overwritten
    assert captured["document"]["requested_url"] == "http://shop.test/product"
    assert captured["document"]["document_url"] == "http://shop.test/final"
    assert captured["document"]["navigation_source"] == "redirect"
    goto_label = next(step["label"] for step in result["steps"] if step["verb"] == "goto")
    assert captured["document"]["navigation_step"] == goto_label


def test_scenario_vitals_binds_click_opened_document(mock, tmp_path):
    """A trusted click that opens a new document rebinds the proof: the
    requested URL becomes null and the result references the click step."""
    mock.on_eval(
        "window.location.href",
        "http://shop.test/page",
        "http://shop.test/page",
        "http://shop.test/checkout",
    )
    mock.on_eval("__cdpx_actionability", json.dumps({"x": 10, "y": 20, "width": 30, "height": 40}))
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot(
            context={
                "navigation_type": "navigate",
                "document_url": "http://shop.test/checkout",
                "time_origin": 1730000000000,
                "viewport": {"width": 1440, "height": 900, "dpr": 1},
            }
        ),
    )
    scenario = scenarios.parse(
        {
            "name": "click_navigating_vitals",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/page"}, {"click": "#go"}, {"wait_ms": 0}],
            "artifacts": ["vitals"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=1,
            settle=0,
            context=orchestration(),
        )

    assert result["verdict"] == "pass"
    vitals_artifact = next(item for item in result["artifacts"] if item["type"] == "vitals")
    captured = json.loads(Path(vitals_artifact["path"]).read_text(encoding="utf-8"))
    assert captured["status"] == "measured"
    #: the metrics belong to the document the click opened, not to the last goto
    assert captured["document"]["requested_url"] is None
    assert captured["document"]["document_url"] == "http://shop.test/checkout"
    assert captured["document"]["navigation_source"] == "click"
    click_label = next(step["label"] for step in result["steps"] if step["verb"] == "click")
    assert captured["document"]["navigation_step"] == click_label


def test_scenario_interception_aggregate_stays_bounded(mock, tmp_path):
    """Thousands of intercepted requests keep the aggregate bounded: the
    totals stay exact, the recorded hits are capped and the truncation is
    announced."""
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps({"x": 10, "y": 20, "width": 30, "height": 40}),
    )
    total = scenarios.MAX_INTERCEPTION_HITS + 50
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": f"BULK{n}",
                    "request": {"url": f"http://shop.test/asset/{n}"},
                    "resourceType": "Script",
                    "frameId": "FRAME1",
                },
            }
            for n in range(total)
        ]
    )
    scenario = scenarios.parse(
        {
            "name": "flooded_interception",
            "context": {
                "base_url": "http://shop.test",
                "intercept": ["* => continue"],
            },
            "steps": [
                {"goto": "/product"},
                {"click": "#load-widget"},
                {"wait_ms": 0},
            ],
            "artifacts": [],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=2,
            settle=0,
            context=orchestration(),
        )

    assert result["verdict"] == "pass"
    #: the aggregate keeps the exact totals while the recorded hits stay capped
    assert result["interception"]["count"] == total
    assert len(result["interception"]["hits"]) == scenarios.MAX_INTERCEPTION_HITS
    assert result["interception"]["hits_truncated"] is True
    assert result["interception"]["matched_count"] == total
    #: every paused request was resolved even beyond the recording cap
    assert len(mock.commands_for("Fetch.continueRequest")) == total


def test_scenario_wait_visible_requires_visibility_not_only_dom_attachment(mock, tmp_path):
    """wait_visible is not satisfied by an element merely attached to the
    DOM: it keeps probing the page until visibility is actually acquired."""
    mock.on_eval("__cdpx_visible", False, True)
    mock.on_eval("querySelector", True)
    scenario = scenarios.parse(
        {
            "name": "visible",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"wait_visible": "#revealed"}],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=0.5,
            settle=0,
            context=orchestration(),
        )

    #: the step only succeeds once visibility is actually observed
    assert result["verdict"] == "pass"
    assert result["steps"][0]["result"]["visible"] is True
    visibility_checks = [
        item
        for item in mock.commands_for("Runtime.evaluate")
        if "__cdpx_visible" in item["expression"]
    ]
    #: two visibility probes were emitted: the first response (invisible)
    #: did force a new attempt instead of concluding
    assert len(visibility_checks) == 2


def test_scenario_wait_visible_uses_the_declared_run_timeout(mock, tmp_path, monkeypatch):
    observed = []

    def wait_for_visible(client, selector, timeout=10.0, poll=0.05):
        observed.append((selector, timeout))
        return {"visible": True, "selector": selector, "elapsed_ms": 0.0}

    monkeypatch.setattr(scenarios.nav, "wait_for_visible", wait_for_visible)
    mock.on_eval("querySelector", True)
    scenario = scenarios.parse(
        {
            "name": "bounded-provider-wait",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"wait_visible": "iframe.payment-field"}],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            timeout=30.0,
            settle=0,
            context=orchestration(),
        )

    assert result["verdict"] == "pass"
    assert observed == [("iframe.payment-field", 30.0)]


def test_run_scenario_profiler_artifact_obeys_contract(mock, tmp_path):
    """The mock pins scenario orchestration, persistence and redaction;
    framework compatibility remains owned by the Symfony runtime suite."""
    fixtures = Path(__file__).parent / "fixtures" / "profiler"
    mock.on_eval("window.location.href", "http://shop.test/")
    mock.script_network(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "request": {
                        "url": "http://shop.test/checkout/cart",
                        "method": "POST",
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "response": {
                        "url": "http://shop.test/checkout/cart",
                        "status": 200,
                        "headers": {"X-Debug-Token-Link": "http://shop.test/_profiler/fixed-token"},
                    },
                },
            },
        ]
    )
    panel_fixtures = {
        "shopware_rules": "shopware-rules",
        "shopware_cache_tags": "shopware-cache-tags",
        "shopware_feature_flags": "shopware-feature-flags",
        "shopware_cart": "shopware-cart",
    }
    payload = json.dumps(
        [
            {
                "panel": key,
                "status": 200,
                "html": (
                    fixtures / f"{panel_fixtures.get(key, profiler.PANEL_SOURCES[key])}.html"
                ).read_text(encoding="utf-8"),
            }
            for key in profiler.ALL_PANELS
        ]
    )
    mock.on_eval("__cdpx_profiler_panels", payload)
    scenario = scenarios.parse(
        {
            "name": "profiler_capture",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/"}],
            "artifacts": [
                {
                    "profiler": {
                        "panels": ["time", "db", "shopware_cart"],
                        "request": {
                            "url_prefix": "/checkout/cart",
                            "resource_type": "fetch",
                            "method": "POST",
                        },
                    }
                }
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )

    assert result["verdict"] == "pass"
    (artifact,) = [a for a in result["artifacts"] if a["type"] == "profiler"]
    data = json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
    #: the proof attests that a token existed without ever writing its value
    assert data["token_present"] is True
    assert "token" not in data
    assert data["panels"].keys() == {"time", "db", "shopware_cart"}
    assert data["selection"] == {
        "mode": "request_selector",
        "criteria": {
            "url_prefix": "/checkout/cart",
            "resource_type": "fetch",
            "method": "POST",
        },
        "matched": {"resource_type": "fetch", "method": "POST"},
    }
    #: no out-of-contract field leaks into the persisted artifact
    assert "signals" not in data
    panel_calls = [
        call
        for call in mock.commands_for("Runtime.evaluate")
        if "__cdpx_profiler_panels" in call["expression"]
    ]
    #: the contract test proves that scenario collection emitted the panel
    #: fetch; the real Symfony suite proves what the collectors return
    assert len(panel_calls) == 1
    expression = panel_calls[0]["expression"]
    assert '"time",["time"]' in expression
    assert '"db",["db","app.connection_collector"]' in expression
    assert '"shopware_cart",["Shopware\\\\Core' in expression
    assert '"twig"' not in expression


def test_run_scenario_missing_profiler_request_is_error_without_fallback(mock, tmp_path):
    mock.on_eval("window.location.href", "http://shop.test/")
    mock.script_network(
        [
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "type": "Document",
                    "response": {
                        "url": "http://shop.test/",
                        "status": 200,
                        "headers": {"X-Debug-Token-Link": "http://shop.test/_profiler/document"},
                    },
                },
            }
        ]
    )
    scenario = scenarios.parse(
        {
            "name": "missing-targeted-profiler",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/"}],
            "artifacts": [
                {
                    "profiler": {
                        "request": {
                            "url_prefix": "/checkout/cart",
                            "resource_type": "fetch",
                        }
                    }
                }
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )

    assert result["verdict"] == "fail"
    assert result["artifacts"] == []
    assert result["findings"] == [
        {
            "severity": "error",
            "code": "profiler_request_not_found",
            "message": (
                "no observed profiler response matched request selector: "
                "url_prefix=/checkout/cart, resource_type=fetch"
            ),
            "step": "final",
        }
    ]
    assert len(mock.commands_for("Page.navigate")) == 1


def test_run_scenario_failure_still_captures_checkpoint_and_final(mock, tmp_path):
    """A step's failure does not sacrifice the proof: the captures of the
    failed checkpoint and the final artifacts are still produced, and the
    finding designates the faulty step."""
    mock.on_eval("getBoundingClientRect", None)
    scenario = scenarios.parse(
        {
            "name": "missing_button",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"label": "broken_click", "click": "#missing", "capture": ["console"]}],
            "artifacts": ["screenshot"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )

    #: the click on a missing element yields a fail verdict without raising
    assert result["verdict"] == "fail"
    assert result["steps"][0]["ok"] is False
    #: the checkpoint capture and the final screenshot exist despite the
    #: interruption, and the finding does incriminate the step
    assert [artifact["type"] for artifact in result["artifacts"]] == ["console", "screenshot"]
    assert result["findings"][0]["code"] == "step_failed"


def test_run_scenario_console_and_network_assertions_fail(mock, tmp_path):
    """Observability assertions see the passive events: a console error
    and a 5xx response each suffice to produce their own dedicated finding."""
    mock.script_console(
        [{"type": "error", "args": [{"type": "string", "value": "boom"}], "timestamp": 1.0}]
    )
    mock.script_network(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "request": {"url": "http://shop.test/api", "method": "GET"},
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "response": {"url": "http://shop.test/api", "status": 500},
                },
            },
        ]
    )
    scenario = scenarios.parse(
        {
            "name": "bad_observability",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/"}],
            "assertions": [{"no_console_errors": True}, {"network_errors_max": 0}],
            "artifacts": ["console", "network"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )

    #: each violated assertion produces its own identifiable finding,
    #: instead of an undifferentiated global failure
    assert result["verdict"] == "fail"
    assert [finding["code"] for finding in result["findings"]] == [
        "assertion_no_console_errors",
        "assertion_network_errors_max",
    ]


def test_final_drain_precedes_console_and_network_assertions(mock, tmp_path, monkeypatch):
    """Events that arrive only at the very last drain still count in the
    assertions AND in the artifacts: no blind window between the last step
    and the judgment."""

    class LateCollector(scenarios.PassiveCollector):
        def __init__(self, context=None):
            super().__init__(context)
            self.drain_count = 0

        def drain(self, client, settle):
            self.drain_count += 1
            if self.drain_count != 3:
                return
            self.console_entries.append(
                {
                    "kind": "console",
                    "type": "error",
                    "text": "late console error",
                    "ts": 2.0,
                }
            )
            self.requests["LATE"] = {
                "requestId": "LATE",
                "url": "http://shop.test/api/late",
                "method": "GET",
                "status": 500,
            }

    monkeypatch.setattr(scenarios, "PassiveCollector", LateCollector)
    scenario = scenarios.parse(
        {
            "name": "late_observability",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/"}],
            "assertions": [
                {"no_console_errors": True},
                {"network_errors_max": 0},
            ],
            "artifacts": ["console", "network"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )

    #: the console error and the 500 injected after the last step are
    #: still counted by both assertions
    assert result["verdict"] == "fail"
    assert [record["actual"] for record in result["assertions"]] == [1, 1]
    artifacts = {
        artifact["type"]: json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
        for artifact in result["artifacts"]
    }
    #: the written artifacts tell the same story as the verdict: no
    #: possible divergence between the proof and the judgment
    assert artifacts["console"]["errors"] == result["assertions"][0]["actual"]
    assert artifacts["network"]["summary"]["errors_4xx_5xx"] == result["assertions"][1]["actual"]


def test_scenario_network_evidence_redacts_sensitive_headers(mock, tmp_path):
    """The network artifact written to disk redacts headers carrying
    secrets (Authorization, Set-Cookie) while keeping harmless headers
    readable for diagnosis."""
    mock.script_network(
        [
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "response": {
                        "url": "http://shop.test/",
                        "status": 200,
                        "headers": {
                            "Authorization": "Bearer secret",
                            "Set-Cookie": "session=secret",
                            "Content-Type": "text/html",
                        },
                    },
                },
            }
        ]
    )
    scenario = scenarios.parse(
        {
            "name": "redacted",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/"}],
            "artifacts": ["network"],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0.01, context=orchestration()
        )
    artifact = next(a for a in result["artifacts"] if a["type"] == "network")
    data = json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
    headers = data["requests"][0]["headers"]
    #: only sensitive headers are replaced by the redaction marker;
    #: Content-Type stays intact for analysis
    assert headers == {
        "Authorization": "***",
        "Set-Cookie": "***",
        "Content-Type": "text/html",
    }


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="scenario-run",
    scenario_id="orchestration-control.run-declarative-business-scenario",
    target="cdp-mock",
    proof_level="contract",
    proves=["A redirect off the allowlist stops the scenario before capture or mutation."],
)
def test_strict_scenario_stops_after_redirect_before_next_mutation_or_capture(mock, tmp_path):
    """A redirect to a non-allowed origin stops the scenario before any
    subsequent capture or mutation: guard against sending actions or
    proofs to an unexpected domain."""
    mock.on_eval("window.location.href", "https://forbidden.example/redirected")
    scenario = scenarios.parse(
        {
            "name": "redirect_guard",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"goto": "/start", "capture": ["screenshot"]},
                {"click": "#danger"},
            ],
            "artifacts": ["network"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://shop.test"),
            settle=0,
        )

    #: the origin refusal is an explicit finding, not a generic failure
    assert result["verdict"] == "fail"
    assert result["steps"][0]["ok"] is False
    assert [finding["code"] for finding in result["findings"]] == ["origin_refused"]
    #: after the forbidden redirect, neither capture nor click were emitted:
    #: the stop precedes any interaction with the compromised page
    assert result["artifacts"] == []
    assert mock.commands_for("Input.dispatchMouseEvent") == []


@pytest.mark.scenario(
    feature="state-session",
    journey="read-session",
    scenario_id="state-session.redact-sensitive-session-data",
    target="cdp-mock",
    proof_level="contract",
    proves=["A secret_ref typed on the CDP side stays absent from the result and any proof."],
)
def test_scenario_secret_ref_never_reaches_outputs_or_evidence(mock, tmp_path, monkeypatch):
    """A keystroke via secret_ref transmits the secret value to the
    browser while keeping it out of the JSON result and every proof file,
    even when the page echoes it in console."""
    secret = "checkout-password-canary-9347"
    monkeypatch.setenv("CHECKOUT_PASSWORD", secret)
    mock.script_console(
        [{"type": "log", "args": [{"type": "string", "value": secret}], "timestamp": 1.0}]
    )
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps(
            {
                "attached": True,
                "visible": True,
                "enabled": True,
                "stable": True,
                "receives_events": True,
                "editable": True,
                "rect": {"x": 1, "y": 1, "width": 10, "height": 10},
            }
        ),
    )
    mock.on_eval("__cdpx_prepare_text", True)
    scenario = scenarios.parse(
        {
            "name": "secret_ref",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "type": {
                        "selector": "#password",
                        "secret_ref": "CHECKOUT_PASSWORD",
                        "clear": True,
                    }
                }
            ],
            "artifacts": ["console", "network"],
        }
    )

    context = orchestration()
    prepared = scenarios.prepare(scenario, context)
    monkeypatch.setenv("CHECKOUT_PASSWORD", "changed-after-preflight")
    with client_for(mock) as client:
        result = scenarios.run(
            client,
            prepared,
            evidence_root=tmp_path,
            settle=0,
        )

    serialized = json.dumps(result, ensure_ascii=False)
    #: the result announces the keystroke as masked and the canary is
    #: absent from its entire serialization
    assert secret not in serialized
    assert result["steps"][0]["result"]["typed"] is True
    assert result["steps"][0]["result"]["value_masked"] is True
    #: no file in the evidence directory contains the canary
    assert scan_canaries(result["evidence_dir"], [secret]) == []
    chars = [item["text"] for item in mock.commands_for("Input.insertText")]
    #: the secret value was nonetheless typed in full on the CDP side:
    #: masking did not amputate the input
    assert "".join(chars) == secret


def test_scenario_type_accepts_key_events_without_exposing_secret(monkeypatch):
    secret = "012345"
    monkeypatch.setenv("CHECKOUT_OTP", secret)
    scenario = scenarios.parse(
        {
            "name": "segmented-code",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "type": {
                        "selector": ".code-digit",
                        "secret_ref": "CHECKOUT_OTP",
                        "mode": "key_events",
                    }
                }
            ],
        }
    )

    prepared = scenarios.prepare(scenario, orchestration())
    action = prepared.operations[0].action
    assert isinstance(action, TypeAction)
    assert action.mode == "key_events"
    assert secret not in json.dumps(scenario.steps[0].value)


def test_scenario_frame_type_checks_origin_and_keeps_secret_out_of_evidence(
    mock, tmp_path, monkeypatch
):
    secret = "4242424242424242"
    monkeypatch.setenv("CHECKOUT_CARD", secret)
    actionable = json.dumps(
        {
            "attached": True,
            "visible": True,
            "enabled": True,
            "stable": True,
            "receives_events": True,
            "editable": False,
            "rect": {"x": 10, "y": 20, "width": 200, "height": 40},
        }
    )
    mock.on_eval("__cdpx_actionability", actionable)
    mock.script_frame("iframe.card-number", "https://frames.checkout.test/card-number.html")
    scenario = scenarios.parse(
        {
            "name": "hosted_card",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"goto": "/checkout", "capture": ["screenshot"]},
                {
                    "frame_type": {
                        "selector": "iframe.card-number",
                        "frame_origin": "https://frames.checkout.test",
                        "secret_ref": "CHECKOUT_CARD",
                    }
                },
            ],
            "artifacts": ["network"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://*.test,https://*.test"),
            settle=0,
        )

    assert result["verdict"] == "pass"
    assert result["steps"][1]["result"] == {
        "typed": True,
        "value_masked": True,
        "selector": "iframe.card-number",
        "frame_origin": "https://frames.checkout.test",
        "cleared": False,
    }
    assert secret not in json.dumps(result)
    assert scan_canaries(result["evidence_dir"], [secret]) == []
    assert mock.commands_for("Input.insertText")[-1]["text"] == secret
    assert len(mock.commands_for("Input.dispatchMouseEvent")) == 3
    assert mock.commands_for("DOM.getDocument") == [{"depth": 0}] * 3
    assert (
        mock.commands_for("DOM.querySelector")
        == [{"nodeId": 1, "selector": "iframe.card-number"}] * 3
    )
    assert mock.commands_for("DOM.describeNode") == [{"nodeId": 2}] * 3
    assert mock.commands_for("Page.getFrameTree") == [{}] * 3


def test_scenario_frame_type_selects_one_allowlisted_runtime_candidate(mock, tmp_path, monkeypatch):
    adyen_secret = "adyen-card-secret"
    checkout_secret = "checkout-card-secret"
    monkeypatch.setenv("ADYEN_CARD", adyen_secret)
    monkeypatch.setenv("CHECKOUT_CARD", checkout_secret)
    delays = []
    monkeypatch.setattr(scenarios.inputs.time, "sleep", delays.append)
    actionable = json.dumps(
        {
            "attached": True,
            "visible": True,
            "enabled": True,
            "stable": True,
            "receives_events": True,
            "editable": False,
            "rect": {"x": 10, "y": 20, "width": 200, "height": 40},
        }
    )
    mock.on_eval("__cdpx_actionability", actionable)
    mock.script_frame("iframe.checkout", "https://js.checkout.test/card-number.html")
    scenario = scenarios.parse(
        {
            "name": "hosted_card_candidates",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "frame_type": {
                        "candidates": [
                            {
                                "selector": "iframe.adyen",
                                "frame_origin": "https://adyen.test",
                                "secret_ref": "ADYEN_CARD",
                            },
                            {
                                "selector": "iframe.checkout",
                                "frame_origin": "https://js.checkout.test",
                                "secret_ref": "CHECKOUT_CARD",
                            },
                        ],
                        "mode": "key_events",
                        "key_delay_ms": 30,
                    }
                }
            ],
        }
    )
    assert scenarios.validation_result(scenario)["secret_refs"] == [
        "ADYEN_CARD",
        "CHECKOUT_CARD",
    ]

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://*.test,https://*.test"),
            settle=0,
        )

    assert result["verdict"] == "pass"
    assert result["steps"][0]["result"] == {
        "typed": True,
        "value_masked": True,
        "selector": "iframe.checkout",
        "frame_origin": "https://js.checkout.test",
        "cleared": False,
        "mode": "key_events",
    }
    assert adyen_secret not in json.dumps(result)
    assert checkout_secret not in json.dumps(result)
    typed_chars = [
        command["text"]
        for command in mock.commands_for("Input.dispatchKeyEvent")
        if command["type"] == "char"
    ]
    assert "".join(typed_chars) == checkout_secret
    assert mock.commands_for("Input.insertText") == []
    assert delays == [0.03] * len(checkout_secret)


@pytest.mark.parametrize("key_delay_ms", [-1, 251, True])
def test_scenario_frame_type_rejects_unbounded_key_delays(monkeypatch, key_delay_ms):
    monkeypatch.setenv("CHECKOUT_CARD", "card-secret")
    with pytest.raises(scenarios.ScenarioUsageError, match="key_delay_ms"):
        scenarios.parse(
            {
                "name": "invalid_key_delay",
                "context": {"base_url": "http://shop.test"},
                "steps": [
                    {
                        "frame_type": {
                            "selector": "iframe.card-number",
                            "frame_origin": "https://frames.checkout.test",
                            "secret_ref": "CHECKOUT_CARD",
                            "mode": "key_events",
                            "key_delay_ms": key_delay_ms,
                        }
                    }
                ],
            }
        )


def test_scenario_frame_type_rejects_key_delay_without_key_events(monkeypatch):
    monkeypatch.setenv("CHECKOUT_CARD", "card-secret")
    with pytest.raises(scenarios.ScenarioUsageError, match="requires key_events"):
        scenarios.parse(
            {
                "name": "invalid_key_delay_mode",
                "context": {"base_url": "http://shop.test"},
                "steps": [
                    {
                        "frame_type": {
                            "selector": "iframe.card-number",
                            "frame_origin": "https://frames.checkout.test",
                            "secret_ref": "CHECKOUT_CARD",
                            "key_delay_ms": 30,
                        }
                    }
                ],
            }
        )


def test_scenario_frame_type_rejects_clear_even_when_false():
    with pytest.raises(scenarios.ScenarioUsageError, match=r"unknown field.*clear"):
        scenarios.parse(
            {
                "name": "unsupported_frame_clear",
                "context": {"base_url": "http://shop.test"},
                "steps": [
                    {
                        "frame_type": {
                            "selector": "iframe.card-number",
                            "frame_origin": "https://frames.checkout.test",
                            "secret_ref": "CHECKOUT_CARD",
                            "clear": False,
                        }
                    }
                ],
            }
        )


@pytest.mark.parametrize(
    "frame_origin",
    [
        "https://*.checkout.test",
        "https://frames.checkout.test/path",
        "https://user@frames.checkout.test",
    ],
)
def test_scenario_frame_type_requires_one_exact_origin(frame_origin):
    with pytest.raises(scenarios.ScenarioUsageError, match=r"one exact HTTP\(S\) origin"):
        scenarios.parse(
            {
                "name": "invalid_frame_origin",
                "context": {"base_url": "http://shop.test"},
                "steps": [
                    {
                        "frame_type": {
                            "selector": "iframe.card-number",
                            "frame_origin": frame_origin,
                            "secret_ref": "CHECKOUT_CARD",
                        }
                    }
                ],
            }
        )


def test_scenario_frame_type_rejects_mismatched_runtime_origin(mock, tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKOUT_CARD", "card-secret")
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps(
            {
                "attached": True,
                "visible": True,
                "enabled": True,
                "stable": True,
                "receives_events": True,
                "editable": False,
                "rect": {"x": 1, "y": 1, "width": 10, "height": 10},
            }
        ),
    )
    mock.script_frame("iframe.card-number", "https://evil.test/field")
    scenario = scenarios.parse(
        {
            "name": "origin_guard",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "frame_type": {
                        "selector": "iframe.card-number",
                        "frame_origin": "https://frames.checkout.test",
                        "secret_ref": "CHECKOUT_CARD",
                    }
                }
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://*.test,https://*.test"),
            settle=0,
        )

    assert result["verdict"] == "fail"
    assert "origin rejected" in result["steps"][0]["error"]
    assert mock.commands_for("Input.insertText") == []
    assert mock.commands_for("Input.dispatchMouseEvent") == []


def test_scenario_frame_type_rechecks_current_frame_url_after_focus(mock, tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKOUT_CARD", "card-secret")
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps(
            {
                "attached": True,
                "visible": True,
                "enabled": True,
                "stable": True,
                "receives_events": True,
                "editable": False,
                "rect": {"x": 1, "y": 1, "width": 10, "height": 10},
            }
        ),
    )
    mock.script_frame(
        "iframe.card-number",
        "https://frames.checkout.test/field",
        "https://evil.test/redirected",
    )
    scenario = scenarios.parse(
        {
            "name": "origin_drift_after_focus",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "frame_type": {
                        "selector": "iframe.card-number",
                        "frame_origin": "https://frames.checkout.test",
                        "secret_ref": "CHECKOUT_CARD",
                    }
                }
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://*.test,https://*.test"),
            settle=0,
        )

    assert result["verdict"] == "fail"
    assert "origin rejected" in result["steps"][0]["error"]
    assert len(mock.commands_for("Input.dispatchMouseEvent")) == 3
    assert mock.commands_for("Input.insertText") == []


def test_scenario_frame_type_rechecks_current_frame_url_during_paced_input(
    mock, tmp_path, monkeypatch
):
    monkeypatch.setenv("CHECKOUT_CARD", "1234")
    monkeypatch.setattr(scenarios.inputs.time, "sleep", lambda _delay: None)
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps(
            {
                "attached": True,
                "visible": True,
                "enabled": True,
                "stable": True,
                "receives_events": True,
                "editable": False,
                "rect": {"x": 1, "y": 1, "width": 10, "height": 10},
            }
        ),
    )
    mock.script_frame(
        "iframe.card-number",
        "https://frames.checkout.test/field",
        "https://frames.checkout.test/field",
        "https://evil.test/redirected",
    )
    scenario = scenarios.parse(
        {
            "name": "origin_drift_during_typing",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "frame_type": {
                        "selector": "iframe.card-number",
                        "frame_origin": "https://frames.checkout.test",
                        "secret_ref": "CHECKOUT_CARD",
                        "mode": "key_events",
                        "key_delay_ms": 30,
                    }
                }
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://*.test,https://*.test"),
            settle=0,
        )

    typed = [
        command["text"]
        for command in mock.commands_for("Input.dispatchKeyEvent")
        if command["type"] == "char"
    ]
    assert result["verdict"] == "fail"
    assert "origin rejected" in result["steps"][0]["error"]
    # The redirect becomes visible after rawKeyDown; the secret-bearing
    # character event is withheld from the new frame.
    assert typed == []


def test_scenario_timeout_stops_paced_frame_type_before_next_character(mock, tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKOUT_CARD", "12")
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps(
            {
                "attached": True,
                "visible": True,
                "enabled": True,
                "stable": True,
                "receives_events": True,
                "editable": False,
                "rect": {"x": 1, "y": 1, "width": 10, "height": 10},
            }
        ),
    )
    mock.script_frame("iframe.card-number", "https://frames.checkout.test/field")
    scenario = scenarios.parse(
        {
            "name": "paced_frame_timeout",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "frame_type": {
                        "selector": "iframe.card-number",
                        "frame_origin": "https://frames.checkout.test",
                        "secret_ref": "CHECKOUT_CARD",
                        "mode": "key_events",
                        "key_delay_ms": 250,
                    }
                }
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            context=orchestration("http://*.test,https://*.test"),
            timeout=0.2,
            settle=0,
        )

    typed = [
        command["text"]
        for command in mock.commands_for("Input.dispatchKeyEvent")
        if command["type"] == "char"
    ]
    assert result["verdict"] == "fail"
    assert "scenario frame_type timeout" in result["steps"][0]["error"]
    assert typed == ["1"]


@pytest.mark.parametrize(
    "scenario_tail,match",
    [
        ({"steps": [{"capture": ["screenshot"]}]}, "screenshot forbidden after frame_type"),
        ({"artifacts": ["screenshot"]}, "final screenshot forbidden"),
    ],
)
def test_scenario_frame_type_rejects_sensitive_screenshots(scenario_tail, match):
    steps = [
        {
            "frame_type": {
                "selector": "iframe.card-number",
                "frame_origin": "https://frames.checkout.test",
                "secret_ref": "CHECKOUT_CARD",
            }
        }
    ]
    if "steps" in scenario_tail:
        steps.append({"wait_visible": "#done", **scenario_tail["steps"][0]})
    raw = {
        "name": "screenshot_guard",
        "context": {"base_url": "http://shop.test"},
        "steps": steps,
        "artifacts": scenario_tail.get("artifacts", []),
    }

    with pytest.raises(scenarios.ScenarioUsageError, match=match):
        scenarios.parse(raw)


def test_scenario_literal_type_is_rejected_before_cdp(mock):
    """A literal text in a type step is forbidden right at parsing: only
    the secret_ref path exists, and the rejection emits nothing to Chrome."""
    #: the refusal happens at scenario analysis, before any session
    with pytest.raises(scenarios.ScenarioUsageError, match="text|secret_ref"):
        scenarios.parse(
            {
                "name": "literal_type",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"type": {"selector": "#field", "text": "literal"}}],
            }
        )

    #: no CDP command was emitted during the rejection
    assert mock.commands == []


@pytest.mark.parametrize("fails", [False, True])
def test_scenario_eval_never_persists_result_or_error(mock, tmp_path, fails):
    """The return of an eval step — value or exception message — is masked
    everywhere: JSON output and proof files, regardless of the
    evaluation's outcome."""
    canary = "scenario-eval-canary-5571"
    if fails:
        mock.on_eval(
            "window.readSensitive",
            {"raw": {"exceptionDetails": {"text": f"failure contained {canary}"}}},
        )
    else:
        mock.on_eval("window.readSensitive", canary)
    scenario = scenarios.parse(
        {
            "name": "eval_result",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"eval": "window.readSensitive()"}],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )

    #: the canary returned by the page leaks neither into the serialized
    #: result nor into the evidence files
    assert canary not in json.dumps(result, ensure_ascii=False)
    assert scan_canaries(result["evidence_dir"], [canary]) == []
    step = result["steps"][0]
    #: whichever path (success or exception), the exposed field is the
    #: masking marker accompanied by its explicit flag
    if fails:
        assert step["error"] == "***" and step["error_masked"] is True
    else:
        assert step["result"] == {"value": "***", "value_masked": True}


def test_scenario_artifacts_are_private_classified_and_manifested(mock, tmp_path):
    """A run's artifacts are private to the owner, classified according to
    their sensitivity, forbidden from upload, and all inventoried in the
    evidence directory's manifest."""
    scenario = scenarios.parse(
        {
            "name": "private_evidence",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"goto": "/"}],
            "artifacts": ["screenshot", "console"],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )

    run_dir = Path(result["evidence_dir"])
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    #: the evidence directory and each of its files are unreadable to any
    #: other user on the machine
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o600 for path in run_dir.iterdir() if path.is_file()
    )
    classes = {artifact["type"]: artifact["classification"] for artifact in result["artifacts"]}
    #: the screenshot (opaque content) and the console each receive the
    #: appropriate classification, and nothing is declared uploadable
    assert classes == {"screenshot": "opaque-restricted", "console": "internal"}
    assert all(not artifact["upload_allowed"] for artifact in result["artifacts"])
    #: the manifest references every produced artifact, result included
    assert {entry["path"] for entry in manifest["artifacts"]} >= {
        "final-screenshot.png",
        "final-console.json",
        "scenario-result.json",
    }


def run_cli(mock, capsys, *argv):
    manifest = mock.cli_manifest
    code = main(
        [
            "--session",
            str(mock.cli_manifest_path),
            "--run-id",
            manifest.run_id,
            "--target",
            manifest.target_id,
            "--timeout",
            "5",
            *argv,
        ]
    )
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="scenario-run",
    scenario_id="orchestration-control.run-declarative-business-scenario",
    target="cdp-mock",
    proof_level="contract",
    proves=["The scenario run subcommand returns exit 0 and a single JSON object on stdout."],
)
def test_scenario_cli_run_passes_with_json(mock, cli_manifest, capsys, tmp_path, evidence_case):
    """The scenario run subcommand reads a YAML file, executes the
    scenario on the supervised session, and honors the CLI contract:
    exit 0 and a single JSON object carrying the verdict on stdout."""
    scenario = tmp_path / "scenario.yml"
    scenario.write_text(
        """
name: cli_pass
context:
  base_url: http://shop.test
steps:
  - goto: /
artifacts:
  - network
""",
        encoding="utf-8",
    )

    code, out, err = run_cli(
        mock,
        capsys,
        "scenario",
        "run",
        str(scenario),
        "--settle",
        "0.01",
    )

    #: exit 0 and a stdout parsable as JSON: the agent pipe can consume
    #: the verdict without cleanup
    assert code == 0, f"stderr={err}\nstdout={out}"
    data = json.loads(out)
    assert data["name"] == "cli_pass"
    assert data["verdict"] == "pass"

    if evidence_case is not None:
        evidence_case.attach_command_output(
            "scenario run (in-process)",
            ["cdpx", "scenario", "run", scenario.name, "--settle", "0.01"],
            out,
            err,
            code,
        )


def test_scenario_cli_expands_base_url_before_origin_preflight_and_navigation(
    mock, cli_manifest, capsys, tmp_path, monkeypatch
):
    scenario = tmp_path / "scenario.yml"
    scenario.write_text(
        """
name: environment_base_url
context:
  base_url: "${APP_URL}"
steps:
  - goto: child
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_URL", "http://shop.test/root")

    code, out, err = run_cli(
        mock,
        capsys,
        "scenario",
        "run",
        str(scenario),
        "--settle",
        "0",
    )

    assert code == 0, f"stderr={err}\nstdout={out}"
    assert mock.commands_for("Page.navigate") == [{"url": "http://shop.test/root/child"}]


def test_scenario_cli_missing_base_url_variable_is_usage_error_without_cdp_effect(
    mock, cli_manifest, capsys, tmp_path, monkeypatch
):
    scenario = tmp_path / "scenario.yml"
    scenario.write_text(
        """
name: missing_environment_base_url
context:
  base_url: "${MISSING_APP_URL}"
steps:
  - goto: /
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("MISSING_APP_URL", raising=False)
    monkeypatch.setenv("UNRELATED_SECRET", "should-never-appear")

    code, out, err = run_cli(mock, capsys, "scenario", "run", str(scenario))

    assert code == 2
    assert out == ""
    assert "undefined environment variable: MISSING_APP_URL" in err
    assert "should-never-appear" not in err
    assert mock.commands == []


@pytest.mark.parametrize("expanded_url", ["https://outside.example/", "ftp://shop.test/"])
def test_scenario_cli_rejects_expanded_base_url_outside_http_allowlist_before_cdp(
    mock, cli_manifest, capsys, tmp_path, monkeypatch, expanded_url
):
    scenario = tmp_path / "scenario.yml"
    scenario.write_text(
        """
name: rejected_environment_base_url
context:
  base_url: "${APP_URL}"
steps:
  - goto: /
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_URL", expanded_url)

    code, out, err = run_cli(mock, capsys, "scenario", "run", str(scenario))

    assert code == 1
    assert out == ""
    assert "origin rejected" in err or "HTTP(S) origin" in err
    assert mock.commands == []


def test_scenario_cli_invalid_file_exits_2(mock, cli_manifest, capsys, tmp_path):
    """An invalid scenario file is treated as a usage error: exit 2 and
    the diagnostic on stderr, never on stdout."""
    scenario = tmp_path / "bad.yml"
    scenario.write_text("[]\n", encoding="utf-8")

    code, _, err = run_cli(mock, capsys, "scenario", "run", str(scenario))

    #: code 2 reserves the exit for usage errors, and the explanation
    #: goes out on the diagnostic channel
    assert code == 2
    assert "scenario must be a YAML object" in err


def test_scenario_validate_compiles_without_a_session_or_secret_values(capsys, tmp_path):
    """Structural validation is a browser-free developer command: it
    expands fragments, reports the authority and secret references, and
    does not require the referenced environment values to exist."""
    fragment = tmp_path / "login.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: login
steps:
  - type:
      selector: "#password"
      secret_ref: VALIDATE_MISSING_PASSWORD
  - eval: window.applicationReady
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: validate_composition
context:
  base_url: http://shop.test
steps:
  - include: {path: login.yml, as: buyer}
""",
        encoding="utf-8",
    )

    code = main(["scenario", "validate", str(entrypoint)])
    output = capsys.readouterr()

    assert code == 0, output.err
    assert output.err == ""
    result = json.loads(output.out)
    assert result["schema"] == "cdpx.scenario-validation/v1"
    assert result["ok"] is True
    assert result["name"] == "validate_composition"
    assert result["required_authority"] == "privileged"
    assert result["secret_refs"] == ["VALIDATE_MISSING_PASSWORD"]
    assert [step["label"] for step in result["steps"]] == [
        "buyer.000-type",
        "buyer.001-eval",
    ]
    assert result["dependencies"][1]["path"] == "login.yml"
    assert len(result["sha256"]) == 64
    assert "_cdpx" not in result


def test_scenario_validate_rejects_non_string_candidate_keys_without_traceback(capsys, tmp_path):
    entrypoint = tmp_path / "invalid-candidate.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: invalid_candidate
context:
  base_url: http://shop.test
steps:
  - frame_type:
      candidates:
        - selector: iframe.card
          frame_origin: https://frames.test
          secret_ref: CARD_SECRET
          1: value
""",
        encoding="utf-8",
    )

    code = main(["scenario", "validate", str(entrypoint)])
    output = capsys.readouterr()

    assert code == 2
    assert output.out == ""
    assert "field names must be strings: 1" in output.err
    assert "Traceback" not in output.err


def test_scenario_validation_reports_secret_reference_without_environment_value(monkeypatch):
    secret = "validation-secret-canary-4821"
    monkeypatch.setenv("VALIDATION_PASSWORD", secret)
    scenario = scenarios.parse(
        {
            "name": "validation_redaction",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {
                    "type": {
                        "selector": "#password",
                        "secret_ref": "VALIDATION_PASSWORD",
                    }
                }
            ],
        }
    )

    result = scenarios.validation_result(scenario)

    assert result["secret_refs"] == ["VALIDATION_PASSWORD"]
    assert secret not in json.dumps(result)


def test_scenario_cli_run_executes_composed_steps_and_reports_sources(
    mock, cli_manifest, capsys, tmp_path
):
    """The run path executes the flattened fragment with the same CDP
    protocol as inline steps and exposes qualified labels plus composition
    provenance in its result."""
    mock.on_eval("__cdpx_visible", True)
    mock.on_eval(
        "getBoundingClientRect",
        json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}),
    )
    fragment = tmp_path / "interaction.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: interaction
steps:
  - label: ready
    wait_visible: "#button"
  - label: submit
    click: "#button"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: composed_run
context:
  base_url: http://shop.test
steps:
  - label: page
    goto: /
  - include: {path: interaction.yml, as: form}
""",
        encoding="utf-8",
    )

    code, out, err = run_cli(
        mock,
        capsys,
        "scenario",
        "run",
        str(entrypoint),
        "--settle",
        "0",
    )

    assert code == 0, f"stderr={err}\nstdout={out}"
    result = json.loads(out)
    assert [step["label"] for step in result["steps"]] == ["page", "form.ready", "form.submit"]
    assert result["steps"][1]["source"] == {
        "path": "interaction.yml",
        "step": 0,
        "include_chain": [{"path": "scenario.yml", "step": 1}],
    }
    assert result["composition"]["entrypoint"] == "scenario.yml"
    assert len(mock.commands_for("Page.navigate")) == 1
    assert mock.commands_for("Input.dispatchMouseEvent")


def test_scenario_cli_budget_failure_happens_before_any_cdp_effect(
    mock, cli_manifest, capsys, tmp_path
):
    fragment = tmp_path / "fragment.yml"
    fragment.write_text(
        """
schema: cdpx.scenario-fragment/v1
name: fragment
steps:
  - click: "#one"
  - click: "#two"
""",
        encoding="utf-8",
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
schema: cdpx.scenario/v1
name: budget
context:
  base_url: http://shop.test
steps:
  - include: {path: fragment.yml}
""",
        encoding="utf-8",
    )
    manifest = mock.cli_manifest

    code = main(
        [
            "--session",
            str(mock.cli_manifest_path),
            "--run-id",
            manifest.run_id,
            "--target",
            manifest.target_id,
            "--max-actions",
            "1",
            "scenario",
            "run",
            str(entrypoint),
        ]
    )
    output = capsys.readouterr()

    assert code == 2
    assert output.out == ""
    assert "--max-actions budget exceeded: 2 > 1" in output.err
    assert mock.commands == []


def _style_specs(mock) -> list[dict]:
    specs = []
    for params in mock.commands_for("Runtime.evaluate"):
        expression = params["expression"]
        if "__cdpx_capture_style" in expression:
            start = expression.index("const spec = ") + len("const spec = ")
            specs.append(json.loads(expression[start : expression.index(";\n", start)]))
    return specs


def test_scenario_capture_preparation_steps_hide_mask_and_settle(mock, tmp_path):
    """hide/mask/disable_animations send closed, data-only templates: the
    selectors and the colour travel as JSON, never as script source."""
    mock.on_eval("__cdpx_capture_style", json.dumps({"matched": 2}))
    scenario = scenarios.parse(
        {
            "name": "deterministic_capture",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"goto": "/admin"},
                {"hide": [".sw-notification-center", "#banner"]},
                {"mask": ".sw-avatar"},
                {"mask": {"selectors": ["[data-relative-date]"], "color": "#000"}},
                {"disable_animations": True, "capture": ["screenshot"]},
            ],
        }
    )

    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )

    assert result["verdict"] == "pass", result["findings"]
    assert _style_specs(mock) == [
        {"kind": "hide", "selectors": [".sw-notification-center", "#banner"], "color": "#FF00FF"},
        {"kind": "mask", "selectors": [".sw-avatar"], "color": "#FF00FF"},
        {"kind": "mask", "selectors": ["[data-relative-date]"], "color": "#000"},
        {"kind": "disable_animations", "selectors": [], "color": "#FF00FF"},
    ]
    assert result["steps"][1]["result"] == {"kind": "hide", "matched": 2, "selectors": 2}
    assert result["steps"][3]["result"]["color"] == "#000"
    assert result["steps"][4]["result"] == {"kind": "disable_animations", "matched": 2}


def test_scenario_capture_preparation_failure_is_a_step_failure(mock, tmp_path):
    mock.on_eval(
        "__cdpx_capture_style",
        {"raw": {"exceptionDetails": {"text": "SyntaxError: invalid selector"}}},
    )
    scenario = scenarios.parse(
        {
            "name": "bad_selector",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"hide": "div:::nope"}, {"goto": "/never"}],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["verdict"] == "fail"
    assert result["steps"][0]["ok"] is False and len(result["steps"]) == 1
    assert mock.commands_for("Page.navigate") == []


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ({"hide": []}, "non-empty"),
        ({"hide": ["a { color: red"]}, "unsupported character"),
        ({"hide": ["a"] * 51}, "at most 50"),
        ({"mask": {"selectors": ["a"], "color": "red"}}, "#RGB"),
        ({"mask": {"selectors": ["a"], "opacity": 1}}, "unknown field"),
        ({"disable_animations": False}, "must be true"),
    ],
)
def test_parse_rejects_invalid_capture_preparation(step, message):
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.parse(
            {"name": "bad", "context": {"base_url": "http://shop.test"}, "steps": [step]}
        )


def test_scenario_capture_preparation_requires_privileged_before_cdp(
    mock, cli_manifest, capsys, tmp_path
):
    """Rewriting the page presentation is refused to an interaction session
    before any CDP effect, and `scenario validate` announces privileged."""
    import dataclasses

    from cdpx.session import write_manifest

    mock.cli_manifest = dataclasses.replace(cli_manifest, authority="interaction")
    mock.cli_manifest_path = write_manifest(mock.cli_manifest)
    scenario = tmp_path / "scenario.yml"
    scenario.write_text(
        """
name: hide_banner
context:
  base_url: http://shop.test
steps:
  - goto: /
  - hide: ["#banner"]
""",
        encoding="utf-8",
    )
    code, _, err = run_cli(mock, capsys, "scenario", "run", str(scenario))
    assert code == 1 and "requires privileged" in err
    assert mock.commands_for("Page.navigate") == []
    assert main(["scenario", "validate", str(scenario)]) == 0
    assert json.loads(capsys.readouterr().out)["required_authority"] == "privileged"


def _write_clock_scenario(tmp_path, extra_context: str = "") -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "seed.js").write_text(
        "window.__cdpxSeed = 42; /* init-script-canary-8812 */\n", encoding="utf-8"
    )
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        f"""
schema: cdpx.scenario/v1
name: frozen_docs
context:
  base_url: http://shop.test
  clock:
    frozen_at: "2026-03-01T09:30:00+01:00"
    timezone: Europe/Paris
  init_scripts: [scripts/seed.js]{extra_context}
steps:
  - goto: /admin
""",
        encoding="utf-8",
    )
    return entrypoint


def test_frozen_clock_and_init_scripts_wrap_every_document(mock, tmp_path):
    """The clock and init scripts are registered before the first navigation,
    in declared order, and removed before the run reports; outputs carry the
    script path and SHA-256, never its source."""
    entrypoint = _write_clock_scenario(tmp_path)
    scenario = scenarios.load(entrypoint, root=tmp_path)

    assert scenario.clock is not None and scenario.clock.epoch_ms == 1772353800000
    assert [dependency.kind for dependency in scenario.composition.dependencies] == [
        "scenario",
        "init_script",
    ]
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path / "evidence", settle=0, context=orchestration()
        )

    assert result["verdict"] == "pass", result["findings"]
    methods = [method for _target, method, _params in mock.commands]
    first_navigation = methods.index("Page.navigate")
    registrations = [
        index
        for index, method in enumerate(methods)
        if method == "Page.addScriptToEvaluateOnNewDocument"
    ]
    assert len(registrations) == 2 and max(registrations) < first_navigation
    assert methods.index("Emulation.setTimezoneOverride") < first_navigation
    assert mock.commands_for("Emulation.setTimezoneOverride") == [{"timezoneId": "Europe/Paris"}]
    sources = [p["source"] for p in mock.commands_for("Page.addScriptToEvaluateOnNewDocument")]
    assert "const epoch = 1772353800000;" in sources[0]
    assert "const ticking = false;" in sources[0]
    assert "init-script-canary-8812" in sources[1]
    removals = mock.commands_for("Page.removeScriptToEvaluateOnNewDocument")
    removed = [params["identifier"] for params in removals]
    assert sorted(removed) == ["SCRIPT-1", "SCRIPT-2"] and mock.new_document_scripts == {}
    assert result["clock"] == {"frozen_at": "2026-03-01T09:30:00+01:00", "timezone": "Europe/Paris"}
    assert result["init_scripts"][0]["path"] == "scripts/seed.js"
    assert len(result["init_scripts"][0]["sha256"]) == 64
    assert "init-script-canary-8812" not in json.dumps(result)
    assert scan_canaries(result["evidence_dir"], ["init-script-canary-8812"]) == []


def test_init_script_registrations_are_removed_when_a_step_fails(mock, tmp_path):
    entrypoint = _write_clock_scenario(tmp_path)
    mock.fail_on("Page.navigate")
    scenario = scenarios.load(entrypoint, root=tmp_path)
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path / "evidence", settle=0, context=orchestration()
        )
    assert result["verdict"] == "fail"
    assert mock.new_document_scripts == {}


def test_scenario_validate_reports_clock_scripts_and_privileged(tmp_path, capsys):
    entrypoint = _write_clock_scenario(tmp_path)
    assert main(["scenario", "validate", str(entrypoint)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["required_authority"] == "privileged"
    assert result["clock"]["timezone"] == "Europe/Paris"
    assert result["init_scripts"][0]["path"] == "scripts/seed.js"
    assert result["dependencies"][1]["kind"] == "init_script"
    assert "init-script-canary-8812" not in json.dumps(result)


@pytest.mark.parametrize(
    ("context", "message"),
    [
        ({"clock": {}}, "frozen_at or starts_at and/or timezone"),
        ({"clock": {"starts_at": "2026-03-01T09:30:00"}}, "explicit offset"),
        ({"clock": {"starts_at": 12}}, "starts_at must be an ISO 8601"),
        (
            {"clock": {"frozen_at": "2026-03-01T08:30:00Z", "starts_at": "2026-03-01T08:30:00Z"}},
            "not both",
        ),
        ({"clock": {"mode": "ticking"}}, "unknown field"),
        ({"clock": {"frozen_at": "2026-03-01T09:30:00"}}, "explicit offset"),
        ({"clock": {"frozen_at": "yesterday"}}, "ISO 8601"),
        ({"clock": {"timezone": "Paris; drop"}}, "IANA"),
        ({"clock": {"speed": 2}}, "unknown field"),
        ({"init_scripts": ["seed.js"]}, "requires the scenario compiler"),
    ],
)
def test_parse_rejects_invalid_clock_and_raw_init_scripts(context, message):
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.parse(
            {
                "name": "bad_clock",
                "context": {"base_url": "http://shop.test", **context},
                "steps": [{"goto": "/"}],
            }
        )


def test_yaml_timestamp_frozen_at_is_accepted(tmp_path):
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
name: yaml_timestamp
context:
  base_url: http://shop.test
  clock: {frozen_at: 2026-03-01T08:30:00Z}
steps:
  - goto: /
""",
        encoding="utf-8",
    )
    assert scenarios.load(entrypoint, root=tmp_path).clock.epoch_ms == 1772353800000


def test_ticking_clock_parses_and_registers_a_ticking_script(mock, tmp_path):
    """starts_at selects the ticking clock: same epoch and registration as the
    frozen clock, but the script advances Date.now() with performance.now()
    and the run reports starts_at instead of frozen_at."""
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        """
name: ticking_docs
context:
  base_url: http://shop.test
  clock: {starts_at: 2026-03-01T08:30:00Z, timezone: Europe/Paris}
steps:
  - goto: /admin
""",
        encoding="utf-8",
    )
    scenario = scenarios.load(entrypoint, root=tmp_path)
    clock = scenario.clock
    assert clock is not None and clock.epoch_ms == 1772353800000
    assert clock.mode == "ticking" and clock.frozen_at is None
    assert scenarios.validation_result(scenario)["required_authority"] == "privileged"
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path / "evidence", settle=0, context=orchestration()
        )
    assert result["verdict"] == "pass", result["findings"]
    assert result["clock"] == {"starts_at": "2026-03-01T08:30:00+00:00", "timezone": "Europe/Paris"}
    (source,) = [p["source"] for p in mock.commands_for("Page.addScriptToEvaluateOnNewDocument")]
    assert "const epoch = 1772353800000;" in source
    assert "const ticking = true;" in source
    assert mock.new_document_scripts == {}


def test_clock_source_modes_differ_only_by_the_ticking_flag():
    frozen = emulation.clock_source(1772353800000)
    ticking = emulation.clock_source(1772353800000, "ticking")
    assert "const ticking = false;" in frozen and "const ticking = true;" in ticking
    assert frozen.replace("false;", "true;", 1) == ticking
    # The elapsed time comes from a monotonic clock captured when the
    # document script starts; Dates built from explicit arguments are untouched.
    assert "const origin = perfNow ? perfNow() : 0;" in ticking
    assert "epoch + Math.floor(perfNow() - origin)" in ticking
    assert "super(...args);" in ticking
    assert "return new NativeDate(current()).toString();" in ticking
    assert "__CDPX_" not in ticking


@pytest.mark.parametrize(
    ("epoch_ms", "mode", "message"),
    [
        (0, "fast", "clock mode must be one of frozen, ticking"),
        (True, "ticking", "integer epoch milliseconds"),
        (1.5, "frozen", "integer epoch milliseconds"),
        (8_640_000_000_000_001, "ticking", "ECMAScript date range"),
    ],
)
def test_clock_source_rejects_invalid_inputs(epoch_ms, mode, message):
    with pytest.raises(ValueError, match=message):
        emulation.clock_source(epoch_ms, mode)


@pytest.mark.parametrize(
    ("paths", "message"),
    [
        ("[/etc/passwd]", "absolute init script forbidden"),
        ("[../outside.js]", "escapes scenario root"),
        ("['scripts/*.js']", "glob init script forbidden"),
        ("[https://cdn.test/a.js]", "remote init script forbidden"),
        ("[missing.js]", "unreadable init script"),
        ("[empty.js]", "init script is empty"),
        ("[seed.js, seed.js]", "same script twice"),
        ("[]", "non-empty list"),
    ],
)
def test_compiler_confines_init_scripts(tmp_path, paths, message):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "outside.js").write_text("1", encoding="utf-8")
    (root / "seed.js").write_text("1", encoding="utf-8")
    (root / "empty.js").write_text("  \n", encoding="utf-8")
    entrypoint = root / "scenario.yml"
    entrypoint.write_text(
        f"name: confined\ncontext:\n  base_url: http://shop.test\n  init_scripts: {paths}\n"
        "steps:\n  - goto: /\n",
        encoding="utf-8",
    )
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.load(entrypoint, root=root)


def test_compiler_bounds_init_script_size(tmp_path, monkeypatch):
    monkeypatch.setattr(scenario_compiler, "MAX_INIT_SCRIPT_BYTES", 8)
    (tmp_path / "big.js").write_text("x" * 9, encoding="utf-8")
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        "name: big\ncontext:\n  base_url: http://shop.test\n  init_scripts: [big.js]\n"
        "steps:\n  - goto: /\n",
        encoding="utf-8",
    )
    with pytest.raises(scenarios.ScenarioUsageError, match="exceeds 8 bytes"):
        scenarios.load(entrypoint, root=tmp_path)


def test_document_preparation_requires_privileged_before_cdp(mock, cli_manifest, capsys, tmp_path):
    import dataclasses

    from cdpx.session import write_manifest

    mock.cli_manifest = dataclasses.replace(cli_manifest, authority="interaction")
    mock.cli_manifest_path = write_manifest(mock.cli_manifest)
    entrypoint = tmp_path / "scenario.yml"
    entrypoint.write_text(
        "name: clock\ncontext:\n  base_url: http://shop.test\n"
        "  clock: {frozen_at: '2026-03-01T08:30:00Z'}\nsteps:\n  - goto: /\n",
        encoding="utf-8",
    )
    code, _, err = run_cli(mock, capsys, "scenario", "run", str(entrypoint))
    assert code == 1 and "requires privileged" in err
    assert mock.commands_for("Page.addScriptToEvaluateOnNewDocument") == []
    assert mock.commands_for("Page.navigate") == []


def test_scenario_screencast_writes_acknowledged_frames_and_manifest(mock, tmp_path):
    """Every Page.screencastFrame is written and acknowledged as soon as it is
    read; the stop step publishes a manifest and an ffmpeg concat list, and
    frames stay opaque while the manifest is internal."""
    mock.screencast_frames = 4
    scenario = scenarios.parse(
        {
            "name": "motion",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"label": "rec", "screencast_start": {"format": "png", "max_width": 640}},
                {"goto": "/admin"},
                {"wait_ms": 50},
                {"screencast_stop": True},
            ],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )

    assert result["verdict"] == "pass", result["findings"]
    assert mock.commands_for("Page.startScreencast") == [
        {"format": "png", "everyNthFrame": 1, "maxWidth": 640}
    ]
    acks = mock.commands_for("Page.screencastFrameAck")
    assert [ack["sessionId"] for ack in acks] == [1, 2, 3, 4]
    assert len(mock.commands_for("Page.stopScreencast")) == 1
    record = next(a for a in result["artifacts"] if a["type"] == "screencast")
    assert record["label"] == "rec" and record["frame_count"] == 4
    frames_dir = Path(record["frames_dir"])
    assert frames_dir.name == "000-rec-screencast"
    manifest = json.loads(Path(record["path"]).read_text(encoding="utf-8"))
    assert manifest["schema"] == "cdpx.screencast/v1"
    assert [frame["file"] for frame in manifest["frames"]] == [
        f"frame-00000{n}.png" for n in range(1, 5)
    ]
    assert [frame["offset_ms"] for frame in manifest["frames"]] == [0.0, 40.0, 80.0, 120.0]
    assert manifest["frames"][0]["device_width"] == 800
    concat = (frames_dir / "frames.ffconcat").read_text(encoding="utf-8").splitlines()
    assert concat[:3] == ["ffconcat version 1.0", "file 'frame-000001.png'", "duration 0.040"]
    assert concat[-1] == "file 'frame-000004.png'"
    evidence = json.loads(
        (Path(result["evidence_dir"]) / "manifest.json").read_text(encoding="utf-8")
    )
    classes = {entry["path"]: entry["classification"] for entry in evidence["artifacts"]}
    assert classes["000-rec-screencast/frame-000001.png"] == "opaque-restricted"
    assert classes["000-rec-screencast/manifest.json"] == "internal"
    assert stat.S_IMODE((frames_dir / "frame-000001.png").stat().st_mode) == 0o600


def test_scenario_screencast_bounds_frames_and_stops_at_the_end(mock, tmp_path):
    mock.screencast_frames = 5
    scenario = scenarios.parse(
        {
            "name": "bounded_motion",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"screencast_start": {"max_frames": 2}}, {"goto": "/"}],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    record = next(a for a in result["artifacts"] if a["type"] == "screencast")
    assert record["frame_count"] == 2 and record["dropped_frames"] == 3
    #: dropped frames are still acknowledged so Chrome never stalls
    assert len(mock.commands_for("Page.screencastFrameAck")) == 5
    assert len(mock.commands_for("Page.stopScreencast")) == 1


def test_scenario_screencast_discards_frames_of_a_refused_origin(mock, tmp_path):
    """Frames read after the last allowed-origin checkpoint are deleted when
    the next check refuses the document."""
    target = next(iter(mock.targets))
    # Baseline, then before/after the start step and before the click: allowed.
    allowed = ["http://shop.test/"] * 4
    mock.on_eval("window.location.href", *allowed, "https://evil.example/")
    scenario = scenarios.parse(
        {
            "name": "redirected_motion",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"screencast_start": True}, {"click": "#leave"}],
        }
    )
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    with client_for(mock) as client:
        mock.targets[target]["url"] = "http://shop.test/"
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["verdict"] == "fail"
    record = next(a for a in result["artifacts"] if a["type"] == "screencast")
    assert record["frame_count"] + record["discarded_frames"] == 3
    assert record["discarded_frames"] >= 1
    kept = sorted(Path(record["frames_dir"]).glob("frame-*"))
    assert len(kept) == record["frame_count"]


def test_scenario_screencast_drops_frames_queued_before_the_stop_reply(mock, tmp_path):
    """Regression: frames Chrome still pushes between Page.stopScreencast and
    its reply follow the refused-origin discard; they are acknowledged but
    never written, so no refused document survives in the evidence."""
    target = next(iter(mock.targets))
    mock.screencast_frames_before_stop_reply = 2
    allowed = ["http://shop.test/"] * 4
    mock.on_eval("window.location.href", *allowed, "https://evil.example/")
    scenario = scenarios.parse(
        {
            "name": "redirected_motion",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"screencast_start": True}, {"click": "#leave"}],
        }
    )
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    with client_for(mock) as client:
        mock.targets[target]["url"] = "http://shop.test/"
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["verdict"] == "fail"
    #: the two in-flight frames were delivered and acknowledged after the stop
    assert [ack["sessionId"] for ack in mock.commands_for("Page.screencastFrameAck")] == [
        1,
        2,
        3,
        4,
        5,
    ]
    record = next(a for a in result["artifacts"] if a["type"] == "screencast")
    assert record["frame_count"] + record["discarded_frames"] == 3
    kept = sorted(Path(record["frames_dir"]).glob("frame-*"))
    assert len(kept) == record["frame_count"]
    manifest = json.loads(Path(record["path"]).read_text(encoding="utf-8"))
    assert {frame["file"] for frame in manifest["frames"]} == {path.name for path in kept}


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([{"screencast_stop": True}], "without an active screencast"),
        ([{"screencast_start": True}, {"screencast_start": True}], "is active"),
        ([{"screencast_start": {"format": "webm"}}], "jpeg or png"),
        ([{"screencast_start": {"max_frames": 5000}}], "max_frames"),
        ([{"screencast_start": {"fps": 30}}], "unknown field"),
        (
            [
                {"screencast_start": True},
                {
                    "frame_type": {
                        "selector": "iframe",
                        "frame_origin": "https://psp.test",
                        "secret_ref": "CARD",
                    }
                },
            ],
            "frame_type forbidden while a screencast is active",
        ),
        (
            [
                {
                    "frame_type": {
                        "selector": "iframe",
                        "frame_origin": "https://psp.test",
                        "secret_ref": "CARD",
                    }
                },
                {"screencast_start": True},
            ],
            "screencast forbidden after frame_type",
        ),
    ],
)
def test_parse_rejects_invalid_screencast_sequences(steps, message):
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.parse(
            {"name": "bad", "context": {"base_url": "https://shop.test"}, "steps": steps}
        )


def test_scenario_eval_export_is_explicit_redacted_and_bounded(mock, tmp_path, monkeypatch):
    """Only an eval step with `export: true` exposes its value; the value
    still goes through redaction (a registered secret never leaks), the
    default form stays masked, and errors stay masked even when exported."""
    secret = "export-secret-canary-3301"
    monkeypatch.setenv("EXPORT_PASSWORD", secret)
    box = {"x": 12, "y": 40, "width": 300, "height": 120}
    mock.on_eval("__cdpx_actionability", True)
    mock.on_eval("__cdpx_prepare_text", True)
    mock.on_eval("window.measureCard", json.dumps(box))
    mock.on_eval("window.echoSecret", {"typed": "x", "note": f"value {secret}"})
    mock.on_eval("window.hidden", "page-value-7781")
    mock.on_eval("window.explode", {"raw": {"exceptionDetails": {"text": "boom page-error-5150"}}})
    scenario = scenarios.parse(
        {
            "name": "exported_eval",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"type": {"selector": "#password", "secret_ref": "EXPORT_PASSWORD"}},
                {"eval": {"expression": "window.measureCard()", "export": True}},
                {"eval": {"expression": "window.echoSecret()", "export": True}},
                {"eval": "window.hidden()"},
                {"eval": {"expression": "window.hidden()", "export": False}},
                {"eval": {"expression": "window.explode()", "export": True}},
            ],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client,
            scenario,
            evidence_root=tmp_path,
            settle=0,
            context=orchestration(),
        )
    steps = result["steps"]
    assert steps[1]["result"] == {"value": json.dumps(box), "value_exported": True}
    assert steps[2]["result"]["value_exported"] is True
    assert steps[2]["result"]["value"] == {"typed": "***", "note": "value ***"}
    assert steps[3]["result"] == {"value": "***", "value_masked": True}
    assert steps[4]["result"] == {"value": "***", "value_masked": True}
    assert steps[5]["error"] == "***" and steps[5]["error_masked"] is True
    rendered = json.dumps(result)
    assert secret not in rendered and "page-value-7781" not in rendered
    assert "page-error-5150" not in rendered
    assert scan_canaries(result["evidence_dir"], [secret, "page-value-7781"]) == []


def test_scenario_eval_export_replaces_oversized_values_by_their_size(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(scenarios, "MAX_EXPORTED_EVAL_BYTES", 32)
    mock.on_eval("window.big", "x" * 64)
    scenario = scenarios.parse(
        {
            "name": "big_eval",
            "context": {"base_url": "http://shop.test"},
            "steps": [{"eval": {"expression": "window.big()", "export": True}}],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["steps"][0]["result"] == {
        "value": None,
        "value_exported": True,
        "value_truncated": True,
        "value_bytes": 66,
    }


def test_scenario_validate_flags_exported_eval_steps():
    scenario = scenarios.parse(
        {
            "name": "plan",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"eval": {"expression": "1", "export": True}},
                {"eval": "2"},
            ],
        }
    )
    plan = scenarios.validation_result(scenario)
    assert plan["required_authority"] == "privileged"
    assert plan["steps"][0]["exports_result"] is True
    assert "exports_result" not in plan["steps"][1]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"export": True}, "expression must be a non-empty string"),
        ({"expression": "1", "export": "yes"}, "export must be boolean"),
        ({"expression": "1", "share": True}, "unknown field"),
    ],
)
def test_parse_rejects_invalid_eval_objects(value, message):
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.parse(
            {"name": "bad", "context": {"base_url": "http://shop.test"}, "steps": [{"eval": value}]}
        )


def test_weak_secret_never_leaks_nor_corrupts_evidence_paths(mock, tmp_path, monkeypatch):
    """Regression: a weak secret_ref value equal to part of the workspace
    path (`shopware` in `.../shopware-rag-poc/...`) used to turn artifact
    paths into `.../***-rag-poc/...`. Paths now stay usable while the typed
    value is still absent from every output and evidence file."""
    monkeypatch.setenv("ADMIN_PASSWORD", "shopware")
    mock.on_eval("__cdpx_actionability", True)
    mock.on_eval("__cdpx_prepare_text", True)
    mock.on_eval("window.echo", "typed shopware into the form")
    evidence_root = tmp_path / "shopware-rag-poc" / "evidence"
    scenario = scenarios.parse(
        {
            "name": "weak_secret",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"type": {"selector": "#password", "secret_ref": "ADMIN_PASSWORD"}},
                {"eval": {"expression": "window.echo()", "export": True}},
            ],
            "artifacts": ["screenshot"],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=evidence_root, settle=0, context=orchestration()
        )
    assert result["verdict"] == "pass", result["findings"]
    shot = result["artifacts"][0]["path"]
    assert "/shopware-rag-poc/evidence/" in shot and Path(shot).is_file()
    assert result["evidence_dir"].startswith(str(evidence_root))
    assert result["steps"][1]["result"]["value"] == "typed *** into the form"
    rendered = json.dumps(result).replace("shopware-rag-poc", "")
    assert "shopware" not in rendered
    stored = (Path(result["evidence_dir"]) / "scenario-result.json").read_text(encoding="utf-8")
    assert "shopware" not in stored.replace("shopware-rag-poc", "")


def test_scenario_scroll_step_forms_run_as_interaction(mock, tmp_path):
    """scroll accepts a selector string and the selector, by and to object
    forms; each runs the closed scroll template and the journey requires
    interaction authority."""
    scenario = scenarios.parse(
        {
            "name": "reveal-card",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"goto": "/product"},
                {"scroll": "#card"},
                {"scroll": {"selector": "#card", "block": "center"}, "capture": ["screenshot"]},
                {"scroll": {"by": {"y": -200}, "container": "#panel"}},
                {"scroll": {"to": "top"}},
                {"scroll": {"to": {"x": 0, "y": 600}}},
            ],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["verdict"] == "pass", result["findings"]
    scrolls = [step["result"] for step in result["steps"][1:]]
    assert [item["mode"] for item in scrolls] == ["into_view", "into_view", "by", "to", "to"]
    assert scrolls[1]["block"] == "center" and scrolls[2]["container"] == "#panel"
    assert scrolls[2]["delta"] == {"x": 0.0, "y": -200.0}
    assert scrolls[3]["position"] == "top"
    templates = [
        params["expression"]
        for params in mock.commands_for("Runtime.evaluate")
        if "__cdpx_scroll" in params["expression"]
    ]
    assert len(templates) == 5
    assert mock.commands_for("Input.dispatchMouseEvent") == []
    assert scenarios.validation_result(scenario)["required_authority"] == "interaction"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "non-empty"),
        (42, "selector string or an object"),
        ({}, "exactly one of selector, by or to"),
        ({"selector": "#a", "by": {"y": 1}}, "exactly one"),
        ({"selector": "#a", "block": "top"}, "block must be one of"),
        ({"selector": "#a", "container": "#p"}, "container applies"),
        ({"by": {}}, "x and/or y"),
        ({"by": {"y": "100"}}, "must be numbers"),
        ({"by": {"z": 1}}, "unknown field"),
        ({"to": "middle"}, "x,y or one of"),
        ({"to": {"y": -1}}, "non-negative"),
        ({"to": 5}, "top, bottom or an object"),
        ({"selector": 5}, "selector must be a string"),
        ({"selector": "#a", "smooth": True}, "unknown field"),
    ],
)
def test_scenario_scroll_step_rejects_invalid_specs(value, message):
    with pytest.raises(scenarios.ScenarioUsageError, match=message):
        scenarios.parse(
            {
                "name": "bad-scroll",
                "context": {"base_url": "http://shop.test"},
                "steps": [{"scroll": value}],
            }
        )


def test_scenario_hover_and_wait_hidden_steps(mock, tmp_path):
    """hover is a trusted interaction step; wait_hidden waits for a spinner
    or overlay to go away within the scenario timeout."""
    mock.on_eval("__cdpx_hidden", "visible", "hidden")
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    scenario = scenarios.parse(
        {
            "name": "tooltip",
            "context": {"base_url": "http://shop.test"},
            "steps": [
                {"goto": "/admin"},
                {"wait_hidden": ".sw-loader"},
                {"hover": ".sw-help-text", "capture": ["screenshot"]},
            ],
        }
    )
    with client_for(mock) as client:
        result = scenarios.run(
            client, scenario, evidence_root=tmp_path, settle=0, context=orchestration()
        )
    assert result["verdict"] == "pass", result["findings"]
    assert result["steps"][1]["result"]["hidden"] is True
    assert result["steps"][1]["result"]["attached"] is True
    assert result["steps"][2]["result"]["hovered"] is True
    assert [e["type"] for e in mock.commands_for("Input.dispatchMouseEvent")] == ["mouseMoved"]
    plan = scenarios.validation_result(scenario)
    assert plan["required_authority"] == "interaction"
