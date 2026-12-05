"""Mechanical release guards (HARNESS §6).

Version, MIT license, public metadata, and GitHub Actions stay aligned with
the local gate. These tests run inside ``./dev check``.
"""

import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import yaml
from tools import harness
from tools.release_pins import version_pins

from cdpx import __version__

PYPROJECT = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
REPOSITORY_URL = "https://github.com/inem0o/cdpx"


def test_action_journal_layer_does_not_depend_on_browser_primitives():
    journal_source = Path("src/cdpx/journal.py").read_text(encoding="utf-8")
    action_source = Path("src/cdpx/action_model.py").read_text(encoding="utf-8")

    assert "cdpx.primitives" not in journal_source
    assert "cdpx.primitives" not in action_source


def test_direct_framework_gates_preserve_host_artifact_ownership(monkeypatch):
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    def fake_run(command, *, env=None):
        calls.append((tuple(command), env))

    monkeypatch.setattr(os, "getuid", lambda: 4242)
    monkeypatch.setattr(os, "getgid", lambda: 4343)
    monkeypatch.setattr(harness, "run", fake_run)

    for suite in ("symfony", "shopware"):
        calls.clear()
        harness.framework_e2e(suite)

        assert len(calls) == 3
        for command, env in calls:
            assert command[:2] == ("docker", "compose")
            assert env is not None
            assert env["CDPX_E2E_UID"] == "4242"
            assert env["CDPX_E2E_GID"] == "4343"


def test_version_has_single_source():
    """Static package metadata and runtime metadata resolve the same version."""
    assert PYPROJECT["project"]["version"] == __version__
    assert "dynamic" not in PYPROJECT["project"]
    assert __version__.count(".") == 2  # x.y.z
    assert __version__ == "0.4.1"


def test_release_version_pins_move_together():
    """Every surface that pins the release version carries the same X.Y.Z:
    the CI build argument, the launcher, the bake default, the installer
    default, the packaging examples, the launcher test and the installation
    documentation. The pin registry is shared with ``./dev bump``
    (``tools.release_pins``), so the rewriter and this guard cannot
    diverge; a bump that misses one file fails here and names it, and a
    release preparation cannot ship a stale pin."""
    for source, tokens in version_pins(__version__).items():
        text = Path(source).read_text(encoding="utf-8")
        for token in tokens:
            assert token in text, f"{source}: stale version pin, expected {token!r}"


def test_pages_reads_the_installer_default_version():
    """The Pages guard extracts the installer's default version with sed
    before deciding whether that release is complete; the expression must
    keep matching the pinned line that ``./dev bump`` rewrites."""
    pages = Path(".github/workflows/pages.yml").read_text(encoding="utf-8")
    match = re.search(r"sed -n '([^']+)' packaging/install", pages)
    assert match is not None
    result = subprocess.run(
        ["sed", "-n", match.group(1), "packaging/install"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == f"v{__version__}"


def test_license_is_declared_and_present():
    """The MIT license is declared as an SPDX expression, the LICENSE file
    tells the same story, and no private or deprecated classifier blocks
    publication."""
    project = PYPROJECT["project"]
    #: the SPDX declaration and the LICENSE file text must carry the same
    #: license, with the right copyright holder
    assert project["license"] == "MIT"
    license_text = Path("LICENSE").read_text(encoding="utf-8")
    assert license_text.startswith("MIT License\n")
    assert "Copyright (c) 2026 inem0o" in license_text
    #: neither an anti-upload guard nor a License:: classifier (deprecated
    #: by PEP 639): the package is publishable as-is and the license lives
    #: in license-files
    assert "Private :: Do Not Upload" not in project["classifiers"]
    assert not any(item.startswith("License ::") for item in project["classifiers"])
    assert project["license-files"] == ["LICENSE"]


def test_markdown_dependency_and_vendored_mermaid_notice_are_pinned():
    """The markdown dependency is bounded on major version and the
    vendored mermaid bundle is hash-pinned with license and third-party
    notice: no anonymous third-party code travels inside the package."""
    #: the <5 bound prevents a markdown-it-py major bump from silently
    #: changing the rendering of proof reports
    assert "markdown-it-py>=4.2,<5" in PYPROJECT["project"]["dependencies"]
    bundle = Path("src/cdpx/proofing/vendor/mermaid-11.16.0.min.js")
    license_path = Path("src/cdpx/proofing/vendor/LICENSE.mermaid")
    notice = Path("THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    #: the bundle and its license are shipped, and the hash freezes the
    #: artifact: any substitution breaks the build instead of going unnoticed
    assert bundle.is_file() and license_path.is_file()
    assert hashlib.sha256(bundle.read_bytes()).hexdigest() == (
        "74d7c46dabca328c2294733910a8aa1ed0c37451776e8d5295da38a2b758fb9b"
    )
    #: the third-party notice cites the exact version and the MIT license
    #: accompanies the vendoring, a condition for clean redistribution
    assert "mermaid@11.16.0" in notice and "LICENSE.mermaid" in notice
    assert "MIT License" in license_path.read_text(encoding="utf-8")


def test_vendored_xterm_bundle_and_notice_are_pinned():
    """The vendored xterm player (js and css) is hash-pinned and
    accompanied by its license and third-party notice: same requirement as
    for mermaid."""
    bundle = Path("src/cdpx/proofing/vendor/xterm-5.5.0.min.js")
    stylesheet = Path("src/cdpx/proofing/vendor/xterm-5.5.0.min.css")
    license_path = Path("src/cdpx/proofing/vendor/LICENSE.xterm")
    notice = Path("THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert bundle.is_file() and stylesheet.is_file() and license_path.is_file()
    #: the player bundle is pinned: any substitution breaks the build
    assert hashlib.sha256(bundle.read_bytes()).hexdigest() == (
        "4196e242ef1cf4c2adead8d97f4a772a69576076f70b095e004b4abbb049e7bf"
    )
    assert hashlib.sha256(stylesheet.read_bytes()).hexdigest() == (
        "f7f724aea2bb620a6482bfb8e4bdecfae1152b0c7facef55fbda61f3b6cfedb2"
    )
    #: the MIT license and third-party notice accompany the vendoring
    assert "@xterm/xterm@5.5.0" in notice and "LICENSE.xterm" in notice
    assert "Copyright" in license_path.read_text(encoding="utf-8")


def test_rgaa_sources_and_axe_provider_are_offline_pinned_and_noticed():
    """Normative RGAA data and advisory provider code cannot drift or fetch at runtime."""
    data = Path("src/cdpx/rgaa/data/4.1.2")
    expected = {
        "criteres.json": "25f71c18150d15514253badd883d0c62e329bc3928814779dc4b41497002a13a",
        "methodologies.json": "199dcd99b3c9783465c74936e721f2d905bfbd286ff6a3197358912e2ba1b84d",
        "glossaire.json": "6855035e03fd9c47aee743976897f9958539e5b2be88996a41a1b273e29e01a4",
        "catalog.json": "6ea60cdcc68076948deb0d1efbe4651329f2a361af2bd5787b68fe0829f75686",
        "automation-matrix.json": (
            "67385c87f39ee3767059ade41475d799ab72a6c50be80d5c498bf1e11b30e903"
        ),
    }
    for name, digest in expected.items():
        assert hashlib.sha256((data / name).read_bytes()).hexdigest() == digest
    axe = Path("src/cdpx/rgaa/vendor/axe-core-4.10.3.min.js")
    assert hashlib.sha256(axe.read_bytes()).hexdigest() == (
        "880970c081707360e64f34cea25ff91892f5bc95675b0776925b9709dd8a68bb"
    )
    assert Path("src/cdpx/rgaa/vendor/LICENSE.axe-core").is_file()
    notices = Path("THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "Licence Ouverte 2.0" in notices
    assert "axe-core@4.10.3" in notices


def test_public_project_metadata_points_to_github():
    """The package's public metadata (author, repository, issues, changelog)
    all point to the canonical GitHub repository."""
    project = PYPROJECT["project"]
    #: every URL published on PyPI derives from the same repository: no
    #: dead link nor leftover from a former hosting
    assert project["authors"] == [{"name": "inem0o"}]
    assert project["description"].startswith("Supervised browser automation CLI")
    assert project["urls"]["Repository"] == REPOSITORY_URL
    assert project["urls"]["Issues"] == f"{REPOSITORY_URL}/issues"
    assert project["urls"]["Changelog"].startswith(REPOSITORY_URL)


def test_changelog_covers_current_version():
    """The CHANGELOG contains a section for the package's current version:
    impossible to tag a release without release notes."""
    changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")
    #: the section is searched for the version imported from the package,
    #: not a hand-copied value: the version/notes link is mechanical
    assert f"## [{__version__}]" in changelog, f"CHANGELOG has no entry for {__version__}"


def test_python_floor_matches_ruff_target():
    """The declared Python floor and the ruff/mypy targets name the same
    version: tooling cannot validate syntax the package doesn't promise to
    support."""
    constraint = PYPROJECT["project"]["requires-python"]
    floor = constraint.split(",", 1)[0].removeprefix(">=").strip()
    ruff_target = PYPROJECT["tool"]["ruff"]["target-version"]
    #: ruff and mypy are derived from the same requires-python floor:
    #: raising one without the others would be a silent misalignment
    assert ruff_target == "py" + floor.replace(".", ""), (
        f"requires-python {floor} and ruff target-version {ruff_target} misaligned"
    )
    mypy_target = PYPROJECT["tool"]["mypy"]["python_version"]
    assert mypy_target == floor


def test_dev_extra_pins_the_toolchain():
    """The uv development group freezes the internal gate toolchain."""
    dev = PYPROJECT["dependency-groups"]["dev"]
    for tool in ("pytest", "pytest-cov", "ruff", "build", "mypy"):
        #: every tool of the gate must be installable via the extra,
        #: otherwise the check would depend on a particular workstation
        assert any(dep.startswith(tool) for dep in dev), f"missing dev tool: {tool}"


def test_multistage_images_share_a_pinned_python_314_toolchain():
    """Development, CI, runtime and embedded outputs derive from one file."""
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "python:3.14-slim-bookworm@sha256:" in dockerfile
    assert "uv sync --frozen" in dockerfile
    assert "pip install -e" not in dockerfile
    for stage in ("dev", "ci", "runtime", "embedded"):
        assert re.search(rf"^FROM .+ AS {stage}$", dockerfile, re.MULTILINE)
    assert ".gitlab-ci.yml" not in dockerfile
    for image in re.findall(r"^ARG \w+_IMAGE=(.+)$", dockerfile, re.MULTILINE):
        assert re.fullmatch(r".+@sha256:[0-9a-f]{64}", image)


def test_release_portal_and_ci_require_all_runtime_proofs():
    """The single development portal is replayed by CI and release."""
    dev = Path("dev").read_text(encoding="utf-8")
    harness = Path("tools/harness.py").read_text(encoding="utf-8")
    makefile = Path("Makefile").read_text(encoding="utf-8")
    assert "python -m tools.harness" in dev
    assert "def check_local()" in harness and "def check()" in harness
    assert '"test-symfony-e2e"' in harness and '"test-shopware-e2e"' in harness
    assert "test-symfony-e2e" in dev and "test-shopware-e2e" in dev
    assert "build_internal()" in harness
    assert "$(HARNESS)" in makefile

    #: GitHub Actions is the only CI configuration
    assert not Path(".gitlab-ci.yml").exists()
    ci = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "./dev check-local" in ci
    assert "./dev check" in ci
    assert "ubuntu-24.04-arm" in ci and "macos-15" in ci
    assert "include-hidden-files: true" in ci
    assert "name: PR Gate / Required" in ci
    assert "if: ${{ always() }}" in ci
    assert "GITHUB_STEP_SUMMARY" in ci
    assert "scripts/github_summary.py" in ci
    assert ".ci-artifacts/make-release.log" not in ci
    assert "tee .ci-artifacts" not in ci
    assert 'CDPX_PROOF_RETENTION_DAYS: "14"' in ci
    assert "path: .proof/shareable/" in ci
    assert "paths:" not in ci and "paths-ignore:" not in ci
    assert "branches: [main]" in ci
    assert "refs/heads/master" not in ci
    assert "actions/dependency-review-action@bbc44d14a204704ccc493733616cd1e93a0321ec" in ci
    assert "fail-on-severity: moderate" in ci

    pages = Path(".github/workflows/pages.yml").read_text(encoding="utf-8")
    assert "      - main" in pages
    assert "master" not in pages
    #: the bump merge reaches main before the release assets exist; Pages
    #: serves packaging/install only once its default version is released
    #: with SHA256SUMS, otherwise the verified installer of the latest release
    assert "cp packaging/install site/install" in pages
    assert "grep -qx SHA256SUMS" in pages
    assert "gh release download --pattern install --pattern SHA256SUMS" in pages
    assert "sha256sum -c -" in pages

    compose = Path("docker-compose.symfony-e2e.yml").read_text(encoding="utf-8")
    assert "CDPX_PROOF_RETENTION_DAYS" in compose


def test_github_workflows_are_parseable_and_actions_are_sha_pinned():
    """GitHub workflows are valid YAML and every third-party action is
    pinned by full SHA: nothing mutable in the CI chain."""
    workflows = sorted(Path(".github/workflows").glob("*.yml"))
    #: the workflow inventory is exhaustive: a workflow added must go
    #: through this guard or be explicitly listed
    assert {path.name for path in workflows} == {"ci.yml", "pages.yml", "release.yml"}
    for path in workflows:
        text = path.read_text(encoding="utf-8")
        parsed = yaml.load(text, Loader=yaml.BaseLoader)
        #: BaseLoader proves the file is parseable YAML with the minimal
        #: keys of a workflow, with no interpretation of values
        assert isinstance(parsed, dict) and "on" in parsed and "jobs" in parsed
        for action in re.findall(r"^\s*uses:\s*([^\s#]+)", text, flags=re.MULTILINE):
            #: a tag or branch can be rewritten after the fact; only a
            #: 40-character SHA actually pins the code executed by the CI
            assert re.fullmatch(r"[^/@]+/[^/@]+@[0-9a-f]{40}", action), (
                f"action not SHA-pinned in {path}: {action}"
            )


def test_ci_and_release_workflows_keep_permissions_narrow():
    """The CI stays read-only (neither OIDC nor pull_request_target) and
    the release grants each job exactly the permission it needs."""
    ci_text = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    #: the CI can write nothing, issues no OIDC token, and does not expose
    #: secrets to fork code
    assert re.search(r"^permissions:\n  contents: read$", ci_text, re.MULTILINE)
    assert "id-token: write" not in ci_text
    assert "pull_request_target" not in ci_text

    ci = yaml.load(ci_text, Loader=yaml.BaseLoader)
    assert ci["jobs"]["dependency-review"]["if"] == "${{ github.event_name == 'pull_request' }}"
    assert "dependency-review" in ci["jobs"]["required"]["needs"]

    release_text = Path(".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "tags:" in release_text and 'tags: ["v*"]' in release_text
    assert "environment:" in release_text and "name: release" in release_text
    assert "pypi" not in release_text.lower()
    assert "gh release create" in release_text
    assert "GH_REPO: ${{ github.repository }}" in release_text
    assert "SHA256SUMS" in release_text
    assert "DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}" in release_text
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" "origin/$DEFAULT_BRANCH"' in release_text
    assert "docker buildx build" not in release_text

    release = yaml.load(release_text, Loader=yaml.BaseLoader)
    jobs = release["jobs"]
    assert jobs["promote"]["permissions"] == {
        "actions": "read",
        "contents": "write",
        "packages": "write",
    }
    #: the installer flips to the new version only after the release and
    #: its assets exist: the dispatch job runs after promotion and can only
    #: start workflows
    assert jobs["pages"]["needs"] == "promote"
    assert jobs["pages"]["permissions"] == {"actions": "write"}
    assert 'gh workflow run pages.yml --ref "$DEFAULT_BRANCH"' in release_text


def test_public_community_files_and_generated_artifact_policy():
    """Community files and GitHub configuration exist, and generated
    artifacts stay out of the repository as well as the Docker context."""
    #: community health files condition the reception of contributions on
    #: a public repository
    for name in ("CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md", "SUPPORT.md"):
        assert Path(name).is_file(), f"missing community file: {name}"
    #: issue/PR templates and dependabot are part of the GitHub-side
    #: tooled contribution contract
    for name in (
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/ISSUE_TEMPLATE/feature_request.yml",
        ".github/ISSUE_TEMPLATE/config.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/dependabot.yml",
        ".coderabbit.yaml",
    ):
        assert Path(name).is_file(), f"missing GitHub configuration: {name}"

    dependabot = yaml.safe_load(Path(".github/dependabot.yml").read_text(encoding="utf-8"))
    updates = dependabot["updates"]
    assert {update["package-ecosystem"] for update in updates} == {
        "uv",
        "github-actions",
        "docker",
        "composer",
    }
    for update in updates:
        assert update["groups"]["compatible"]["update-types"] == ["minor", "patch"]
    docker = next(update for update in updates if update["package-ecosystem"] == "docker")
    assert docker["directories"] == ["/", "/packaging", "/tests/symfony-app"]

    coderabbit = yaml.safe_load(Path(".coderabbit.yaml").read_text(encoding="utf-8"))
    assert coderabbit["reviews"]["request_changes_workflow"] is False
    assert coderabbit["reviews"]["auto_review"] == {"enabled": True, "drafts": False}

    gitignore = Path(".gitignore").read_text(encoding="utf-8")
    dockerignore = Path(".dockerignore").read_text(encoding="utf-8")
    #: generated outputs (proofs, CI artifacts) and editorial content leak
    #: into neither git nor the Docker image
    assert ".proof/" in gitignore
    assert ".ci-artifacts/" in gitignore
    assert ".proof" in dockerignore
    assert ".ci-artifacts" in dockerignore
    assert "article/" in dockerignore and "presentation/" in dockerignore
    assert Path("MANIFEST.in").is_file()


def test_github_templates_enforce_the_project_contract():
    """The GitHub templates (PR, bug, feature) mechanically recall the
    project contract: required gate, harness invariants, and Definition of
    Done — a contributor cannot ignore them by accident."""
    pr_template = Path(".github/PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    #: the PR template names the blocking check, refuses the checkbox as
    #: proof, and covers each harness invariant
    assert "PR Gate / Required" in pr_template
    assert "declarative checkbox never replaces" in pr_template
    for requirement in ("CLI contract", "CDP protocol", "Fixture", "Security", "./dev release"):
        assert requirement.lower() in pr_template.lower()

    bug = yaml.safe_load(Path(".github/ISSUE_TEMPLATE/bug_report.yml").read_text())
    #: the bug report forces the fields necessary for a reproduction that
    #: complies with the CLI contract (command, outputs, version, environment)
    assert bug["labels"] == ["bug"]
    bug_ids = {item.get("id") for item in bug["body"]}
    assert {"command", "stdout-stderr", "version", "environment"} <= bug_ids

    feature = yaml.safe_load(Path(".github/ISSUE_TEMPLATE/feature_request.yml").read_text())
    #: the feature request embeds the harness's Definition of Done as
    #: checkboxes: primitive, CLI, protocol, fixture, e2e
    assert feature["labels"] == ["enhancement"]
    dod = next(item for item in feature["body"] if item.get("id") == "definition-of-done")
    labels = " ".join(option["label"] for option in dod["attributes"]["options"])
    for requirement in ("primitive", "subcommand", "JSON", "protocol", "fixture", "E2E"):
        assert requirement.lower() in labels.lower()

    contributing = Path("CONTRIBUTING.md").read_text(encoding="utf-8")
    #: CONTRIBUTING routes to the GitHub doc and names the same required
    #: check as the PR template: a single vocabulary for the gate
    assert "docs/GITHUB.md" in contributing and "PR Gate / Required" in contributing


def test_derived_symfony_fixtures_retain_upstream_notice():
    """Material derived from Symfony keeps its upstream license notice, and
    the reference app locks in only MIT/BSD-3-Clause dependencies."""
    notice = Path("tests/fixtures/profiler/LICENSE.SYMFONY").read_text(encoding="utf-8")
    fixture_readme = Path("tests/fixtures/profiler/README.md").read_text(encoding="utf-8")
    #: the derived fixture keeps the upstream copyright and its README
    #: points to the notice: provenance stays traceable
    assert "Copyright (c) 2004-present Fabien Potencier" in notice
    assert "Permission is hereby granted" in notice
    assert "LICENSE.SYMFONY" in fixture_readme

    composer = json.loads(Path("tests/symfony-app/composer.lock").read_text(encoding="utf-8"))
    licenses = {
        license_name
        for package in composer["packages"]
        for license_name in package.get("license", [])
    }
    #: the composer lock cannot introduce any more restrictive license
    #: into the repository via the reference app's dependencies
    assert licenses <= {"MIT", "BSD-3-Clause"}
