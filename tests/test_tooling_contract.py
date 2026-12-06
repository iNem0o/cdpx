from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

import yaml

from cdpx.cli import build_parser
from cdpx.primitives import profiler


def test_every_new_surface_has_user_and_integrator_documentation():
    catalog = yaml.safe_load(Path("docs/surfaces.yaml").read_text(encoding="utf-8"))

    assert catalog["schema"] == "cdpx.documentation/v1"
    identifiers: set[str] = set()
    for surface in catalog["surfaces"]:
        assert surface["id"] not in identifiers
        identifiers.add(surface["id"])
        for field in ("implementation", "user", "integrator"):
            path = Path(surface[field])
            assert path.is_file(), f"{surface['id']}: missing {field}: {path}"
        assert Path(surface["user"]).suffix in {".md", ".json"}
        assert Path(surface["integrator"]).suffix in {".md", ".json", ".yml", ".embedded"}


def test_config_schema_names_every_supported_key():
    schema = json.loads(Path("schemas/cdpx.schema.json").read_text(encoding="utf-8"))
    source = Path("src/cdpx/runtime_config.py").read_text(encoding="utf-8")

    assert schema["$id"].endswith("/schema/cdpx-v1.json")
    for key in (
        "network",
        "extra_hosts",
        "idle_timeout",
        "shm_size",
        "required",
        "optional",
        "set",
        "source",
        "target",
        "read_only",
        "ttl",
        "origins",
    ):
        assert f'"{key}"' in source
        assert key in json.dumps(schema)


def test_scenario_and_fragment_schemas_publish_the_composition_contract():
    scenario = json.loads(Path("schemas/scenario-v1.json").read_text(encoding="utf-8"))
    fragment = json.loads(Path("schemas/scenario-fragment-v1.json").read_text(encoding="utf-8"))
    assert scenario["$id"].endswith("/schema/scenario-v1.json")
    assert fragment["$id"].endswith("/schema/scenario-fragment-v1.json")
    assert scenario["properties"]["schema"]["const"] == "cdpx.scenario/v1"
    assert fragment["properties"]["schema"]["const"] == "cdpx.scenario-fragment/v1"
    assert scenario["properties"]["steps"]["items"]["$ref"].endswith(
        "scenario-fragment-v1.json#/$defs/step"
    )
    include = fragment["$defs"]["includeStep"]["properties"]["include"]
    assert include["additionalProperties"] is False
    assert set(include["properties"]) == {"path", "as"}
    assert "with" not in include["properties"]
    frame_type = fragment["$defs"]["frameTypeStep"]["properties"]["frame_type"]
    assert frame_type["additionalProperties"] is False
    assert "candidates" in frame_type["properties"]
    assert frame_type["properties"]["key_delay_ms"] == {
        "type": "integer",
        "minimum": 0,
        "maximum": 250,
    }
    delay_contract = frame_type["allOf"][0]
    assert delay_contract["if"]["required"] == ["key_delay_ms"]
    assert delay_contract["if"]["properties"]["key_delay_ms"] == {"minimum": 1}
    assert delay_contract["then"]["required"] == ["mode"]
    assert delay_contract["then"]["properties"]["mode"] == {"const": "key_events"}
    candidate = frame_type["properties"]["candidates"]["items"]
    assert set(candidate["required"]) == {"selector", "frame_origin", "secret_ref"}
    assert candidate["properties"]["frame_origin"] == frame_type["properties"]["frame_origin"]
    capture_item = fragment["$defs"]["captureItem"]
    assert capture_item["oneOf"] == [
        {"$ref": "#/$defs/artifact"},
        {"$ref": "#/$defs/profilerCapture"},
        {"$ref": "#/$defs/screenshotCapture"},
    ]
    profiler_capture_item = fragment["$defs"]["profilerCaptureItem"]
    assert profiler_capture_item["oneOf"] == [
        {"const": "profiler"},
        {"$ref": "#/$defs/profilerCapture"},
    ]
    capture = fragment["$defs"]["capture"]
    assert capture["contains"] == {"$ref": "#/$defs/profilerCaptureItem"}
    assert capture["minContains"] == 0
    assert capture["maxContains"] == 1
    profiler_capture = fragment["$defs"]["profilerCapture"]["properties"]["profiler"]
    assert profiler_capture["additionalProperties"] is False
    assert profiler_capture["properties"]["panels"]["uniqueItems"] is True
    assert profiler_capture["properties"]["panels"]["items"]["enum"] == list(profiler.ALL_PANELS)
    request = profiler_capture["properties"]["request"]
    assert request["minProperties"] == 1
    assert set(request["properties"]) == {"url_prefix", "resource_type", "method"}
    assert scenario["properties"]["artifacts"]["items"] == {
        "$ref": "scenario-fragment-v1.json#/$defs/captureItem"
    }
    assert scenario["properties"]["artifacts"]["contains"] == {
        "$ref": "scenario-fragment-v1.json#/$defs/profilerCaptureItem"
    }
    assert scenario["properties"]["artifacts"]["minContains"] == 0
    assert scenario["properties"]["artifacts"]["maxContains"] == 1


def test_rgaa_result_and_sample_schemas_publish_prudent_contracts():
    result = json.loads(Path("schemas/rgaa-result-v1.json").read_text(encoding="utf-8"))
    sample = json.loads(Path("schemas/rgaa-sample-v1.json").read_text(encoding="utf-8"))

    assert result["$id"].endswith("/schema/rgaa-result-v1.json")
    assert result["properties"]["summary"]["properties"]["certification_claim"] == {"const": False}
    assert result["properties"]["tests"]["minItems"] == 258
    assert sample["$id"].endswith("/schema/rgaa-sample-v1.json")
    assert sample["properties"]["pages"]["maxItems"] == 50
    assert sample["properties"]["pages"]["items"]["properties"]["tests"]["minItems"] == 1
    published = {path.name: path for path in Path("schemas").glob("rgaa-*.json")}
    packaged = {path.name: path for path in Path("src/cdpx/schemas").glob("rgaa-*.json")}
    assert published and set(published) == set(packaged)
    for name, path in published.items():
        assert packaged[name].read_bytes() == path.read_bytes()


def test_portable_scripts_are_posix_and_shellcheck_clean():
    scripts = [
        Path("cdpx"),
        Path("dev"),
        Path("packaging/install"),
        Path("packaging/native-python"),
        Path("packaging/native-chromium"),
        Path("packaging/native-certutil"),
        Path("packaging/native-cdpx"),
        Path("packaging/embedded-install"),
        Path("tests/test_launcher.sh"),
        Path("tests/e2e/run_framework_suite"),
    ]
    for script in scripts:
        assert script.read_text(encoding="utf-8").startswith("#!/bin/sh")
        assert os.access(script, os.X_OK), f"not executable: {script}"

    subprocess.run(["shellcheck", *map(str, scripts)], check=True)


def _launcher_word_list(name: str) -> set[str]:
    match = re.search(rf'^{name}="([^"]*)"$', Path("cdpx").read_text(encoding="utf-8"), re.M)
    assert match, f"launcher defines no {name}"
    return set(match.group(1).split())


def _value_options(parser: argparse.ArgumentParser) -> set[str]:
    return {
        option
        for action in parser._actions
        if action.option_strings and action.nargs != 0
        for option in action.option_strings
    }


def test_launcher_help_detection_mirrors_the_parser_remainder_surface():
    """The POSIX launcher decides help before reaching the in-image parser.
    Its REMAINDER command list and value-taking options must match argparse,
    otherwise -h/--help inside composed-action text is mistaken for help."""
    parser = build_parser()
    remainder: dict[str, argparse.ArgumentParser] = {}

    def walk(current: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    walk(child, (*path, name))
            elif action.nargs == argparse.REMAINDER:
                # The launcher only models top-level REMAINDER commands.
                assert len(path) == 1, f"nested REMAINDER command: {' '.join(path)}"
                remainder[path[0]] = current

    walk(parser, ())
    assert _launcher_word_list("GLOBAL_VALUE_OPTIONS") == _value_options(parser)
    assert _launcher_word_list("REMAINDER_COMMANDS") == set(remainder)
    assert _launcher_word_list("REMAINDER_VALUE_OPTIONS") == {
        f"{command}:{option}"
        for command, child in remainder.items()
        for option in _value_options(child)
    }


def test_embedded_installer_resolves_the_public_bundle_symlink(tmp_path):
    bundle = tmp_path / "opt" / "cdpx"
    bundle_bin = bundle / "bin"
    bundle_bin.mkdir(parents=True)

    installer = bundle_bin / "embedded-install"
    installer.write_bytes(Path("packaging/embedded-install").read_bytes())
    installer.chmod(0o755)
    (bundle_bin / "native-cdpx").touch(mode=0o755)
    (bundle / "install").symlink_to("bin/embedded-install")

    target = tmp_path / "usr" / "local" / "bin" / "cdpx"
    completed = subprocess.run(
        [str(bundle / "install"), "--link", str(target)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "installed": "embedded",
        "path": str(target),
    }
    assert target.is_symlink()
    assert os.readlink(target) == str(bundle_bin / "native-cdpx")


def test_dockerfile_uses_one_pinned_multistage_toolchain():
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

    for image in re.findall(r"^ARG \w+_IMAGE=(.+)$", dockerfile, re.MULTILINE):
        assert re.fullmatch(r".+@sha256:[0-9a-f]{64}", image)
    for stage in ("dev", "ci", "runtime", "embedded"):
        assert re.search(rf"^FROM .+ AS {stage}$", dockerfile, re.MULTILINE)
    assert "python:3.14" in dockerfile
    assert "COPY --from=docker-cli" in dockerfile


def test_framework_gates_use_only_the_supervised_ci_chromium():
    helper_source = Path("src/cdpx/testing/e2e.py").read_text(encoding="utf-8")
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

    assert 'PINNED_CHROMIUM = Path("/usr/bin/chromium")' in helper_source
    assert "chrome_bin=str(PINNED_CHROMIUM)" in helper_source
    assert '"chromium=' in dockerfile
    for suite in ("symfony", "shopware"):
        test_source = Path(f"tests/e2e/test_e2e_{suite}.py").read_text(encoding="utf-8")
        compose_source = Path(f"docker-compose.{suite}-e2e.yml").read_text(encoding="utf-8")
        assert "managed_runtime_session" in test_source
        assert "tests/e2e/run_framework_suite" in compose_source
        assert f'"{suite}"' in compose_source
        for bypass in ("subprocess.Popen", "discovery.new_tab", "shutil.which", "CHROME_BIN"):
            assert bypass not in test_source


def test_release_promotes_candidate_digest_and_never_publishes_python_package():
    ci = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    release = Path(".github/workflows/release.yml").read_text(encoding="utf-8")

    assert "sha-$GITHUB_SHA-amd64" in ci
    assert "sha-$GITHUB_SHA-arm64" in ci
    assert "imagetools create" in ci
    assert "environment:\n      name: release" in release
    assert "imagetools create" in release
    assert "$REGISTRY_IMAGE@$digest" in release
    assert "docker buildx build" not in release
    assert "pypi" not in release.lower()
    assert "gh-action-pypi-publish" not in release


#: One minimal valid example per executable scenario verb. A verb accepted by
#: the parser but missing here (or from the published schema) fails the
#: contract tests below, so the CLI and the JSON schema cannot drift apart.
SCENARIO_STEP_EXAMPLES: dict[str, dict] = {
    "goto": {"goto": "/product"},
    "wait_visible": {"wait_visible": "#ready"},
    "wait_hidden": {"wait_hidden": ".sw-loader"},
    "click": {"click": "#buy"},
    "hover": {"hover": ".sw-help-text"},
    "scroll": {"scroll": {"selector": "#card", "block": "center"}},
    "type": {"type": {"selector": "#password", "secret_ref": "CONTRACT_SECRET"}},
    "frame_type": {
        "frame_type": {
            "selector": "iframe#card",
            "frame_origin": "https://psp.test",
            "secret_ref": "CONTRACT_SECRET",
        }
    },
    "key": {"key": "Enter"},
    "eval": {"eval": "window.ready === true"},
    "wait_text": {"wait_text": ["#status", "ok"]},
    "wait_ms": {"wait_ms": 250},
    "viewport": {"viewport": "mobile"},
    "hide": {"hide": [".sw-notification-center", "#cookie-banner"]},
    "mask": {"mask": {"selectors": [".sw-avatar"], "color": "#222222"}},
    "disable_animations": {"disable_animations": True},
    "screencast_start": {"screencast_start": {"format": "jpeg", "max_frames": 120}},
    "screencast_stop": {"screencast_stop": True},
}


def _scenario_schema_validator():
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    scenario = json.loads(Path("schemas/scenario-v1.json").read_text(encoding="utf-8"))
    fragment = json.loads(Path("schemas/scenario-fragment-v1.json").read_text(encoding="utf-8"))
    registry = Registry().with_resources(
        (document["$id"], Resource.from_contents(document)) for document in (scenario, fragment)
    )
    Draft202012Validator.check_schema(scenario)
    Draft202012Validator.check_schema(fragment)
    return Draft202012Validator(scenario, registry=registry)


def _example_scenario(step: dict) -> dict:
    steps = [{**step, "label": "contract"}]
    # A screencast_stop is only meaningful after a start.
    if "screencast_stop" in step:
        steps.insert(0, {"screencast_start": True})
    return {
        "schema": "cdpx.scenario/v1",
        "name": "schema_contract",
        "context": {"base_url": "http://shop.test"},
        "steps": steps,
    }


def test_published_scenario_schema_declares_every_parser_step():
    from cdpx import scenarios

    assert set(SCENARIO_STEP_EXAMPLES) == scenarios.STEP_ACTIONS
    fragment = json.loads(Path("schemas/scenario-fragment-v1.json").read_text(encoding="utf-8"))
    declared = {
        next(iter(fragment["$defs"][ref["$ref"].rsplit("/", 1)[1]]["required"]))
        for ref in fragment["$defs"]["step"]["oneOf"]
    }
    assert declared == scenarios.STEP_ACTIONS | {"include"}


def test_every_parser_step_example_validates_against_the_published_schema(monkeypatch):
    from cdpx import scenarios

    monkeypatch.setenv("CONTRACT_SECRET", "contract-secret-value")
    validator = _scenario_schema_validator()
    for verb, step in SCENARIO_STEP_EXAMPLES.items():
        document = _example_scenario(step)
        errors = [error.message for error in validator.iter_errors(document)]
        assert errors == [], f"{verb}: {errors}"
        assert scenarios.parse(document).steps[-1].verb == verb


def test_schema_rejects_what_the_parser_rejects_for_viewport():
    validator = _scenario_schema_validator()
    assert not validator.is_valid(_example_scenario({"viewport": "tablet"}))


def test_scenario_validate_authority_matches_run_preflight_for_every_step(monkeypatch):
    """`scenario validate` must never under-report the authority that the
    run preflight will demand for the same materialized actions."""
    from cdpx import scenarios
    from cdpx.orchestration import OrchestrationContext
    from cdpx.policy import Authority, authority_rank

    monkeypatch.setenv("CONTRACT_SECRET", "contract-secret-value")
    context = OrchestrationContext.from_origins("http://*.test,https://*.test")
    for verb, step in SCENARIO_STEP_EXAMPLES.items():
        scenario = scenarios.parse(_example_scenario(step))
        planned = scenarios.validation_result(scenario)["required_authority"]
        prepared = scenarios.prepare(scenario, context)
        enforced = max(
            (scenarios.operation_authority(op) for op in prepared.operations),
            key=lambda value: authority_rank(Authority(value)),
        )
        assert planned == enforced, f"{verb}: validate={planned} run={enforced}"


def test_structured_screenshot_capture_schema_matches_the_parser():
    from cdpx import scenarios

    validator = _scenario_schema_validator()
    accepted = [
        {"selector": "#rule-builder", "padding": 8},
        {"clip": {"x": 0, "y": 40, "width": 1200, "height": 600}},
        {"full_page": True},
        {"selector": ".card", "full_page": False},
    ]
    rejected = [
        {"selector": "#a", "clip": {"x": 0, "y": 0, "width": 1, "height": 1}},
        {"selector": "#a", "full_page": True},
        {"padding": 4},
        {"clip": {"x": -1, "y": 0, "width": 1, "height": 1}},
        {"clip": {"x": 0, "y": 0, "width": 0, "height": 1}},
        {"selector": "#a", "padding": 600},
        {"selector": "#a", "scale": 2},
    ]
    for options in accepted:
        document = _example_scenario({"goto": "/", "capture": [{"screenshot": options}]})
        assert validator.is_valid(document), options
        scenarios.parse(document)
    for options in rejected:
        document = _example_scenario({"goto": "/", "capture": [{"screenshot": options}]})
        assert not validator.is_valid(document), options
        try:
            scenarios.parse(document)
        except scenarios.ScenarioUsageError:
            continue
        raise AssertionError(f"parser accepted {options}")


def test_capture_preparation_schema_matches_the_parser():
    from cdpx import scenarios

    validator = _scenario_schema_validator()
    cases = [
        ({"hide": "#banner"}, True),
        ({"hide": ["a", "b"]}, True),
        ({"hide": []}, False),
        ({"hide": ["a { color: red"]}, False),
        ({"hide": ["a /* x */"]}, False),
        ({"mask": {"selectors": "a", "color": "#abc"}}, True),
        ({"mask": {"selectors": ["a"], "color": "red"}}, False),
        ({"mask": {"color": "#abc"}}, False),
        ({"disable_animations": True}, True),
        ({"disable_animations": False}, False),
    ]
    for step, valid in cases:
        document = _example_scenario(step)
        assert validator.is_valid(document) is valid, step
        try:
            scenarios.parse(document)
            parsed = True
        except scenarios.ScenarioUsageError:
            parsed = False
        assert parsed is valid, step


def test_published_scenario_context_matches_the_parser(tmp_path):
    from cdpx import scenarios

    schema = json.loads(Path("schemas/scenario-v1.json").read_text(encoding="utf-8"))
    context = schema["properties"]["context"]
    assert set(context["properties"]) == scenarios.CONTEXT_KEYS
    validator = _scenario_schema_validator()
    document = _example_scenario({"goto": "/"})
    document["context"].update(
        {
            "clock": {"frozen_at": "2026-03-01T08:30:00Z", "timezone": "Europe/Paris"},
            "init_scripts": ["scripts/seed.js"],
        }
    )
    assert validator.is_valid(document)
    ticking = _example_scenario({"goto": "/"})
    ticking["context"]["clock"] = {"starts_at": "2026-03-01T08:30:00Z"}
    assert validator.is_valid(ticking)
    both = {"frozen_at": "2026-03-01T08:30:00Z", "starts_at": "2026-03-01T08:30:00Z"}
    for bad in (
        {"clock": {}},
        {"clock": both},
        {"clock": {"mode": "ticking"}},
        {"init_scripts": ["/abs.js"]},
        {"init_scripts": []},
    ):
        candidate = _example_scenario({"goto": "/"})
        candidate["context"].update(bad)
        assert not validator.is_valid(candidate), bad


def test_eval_export_schema_matches_the_parser():
    from cdpx import scenarios

    validator = _scenario_schema_validator()
    for value, valid in (
        ("window.ready", True),
        ({"expression": "window.box()", "export": True}, True),
        ({"expression": "window.box()"}, True),
        ({"export": True}, False),
        ({"expression": "1", "export": "yes"}, False),
        ({"expression": "1", "share": True}, False),
    ):
        document = _example_scenario({"eval": value})
        assert validator.is_valid(document) is valid, value
        try:
            scenarios.parse(document)
            parsed = True
        except scenarios.ScenarioUsageError:
            parsed = False
        assert parsed is valid, value
