"""Contract of the composed action language, parsed once at the boundaries."""

import pytest

from cdpx.action_model import (
    ClickAction,
    EvalAction,
    GotoAction,
    HoverAction,
    KeyAction,
    TypeAction,
    ViewportAction,
    WaitAction,
    action_argv,
    parse_action,
)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["goto", "http://site.test/"], GotoAction("http://site.test/")),
        (["wait", "#ready"], WaitAction("#ready")),
        (["click", "#submit"], ClickAction("#submit")),
        (["hover", ".help"], HoverAction(".help")),
        (["wait", ".loader", "--hidden"], WaitAction(".loader", state="hidden")),
        (["type", "#name", "Ada"], TypeAction("#name", "Ada")),
        (["type", "#name", "Ada", "--clear"], TypeAction("#name", "Ada", clear=True)),
        (
            ["type", "#code", "012345", "--key-events"],
            TypeAction("#code", "012345", mode="key_events"),
        ),
        (["key", "Enter"], KeyAction("Enter")),
        (["viewport", "desktop"], ViewportAction("desktop")),
        (
            ["eval", "document.title", "||", "'untitled'"],
            EvalAction("document.title || 'untitled'"),
        ),
    ],
)
def test_action_model_round_trips_cli_argv(argv, expected):
    parsed = parse_action(argv)

    assert parsed == expected
    assert parse_action(action_argv(parsed)) == expected


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["shell", "rm", "-rf"],
        ["click"],
        ["type", "#field", "value", "--unknown"],
        ["hover"],
        ["hover", "#a", "#b"],
        ["wait", "#a", "--visible"],
    ],
)
def test_action_model_rejects_ambiguous_or_unknown_argv(argv):
    with pytest.raises(ValueError, match="supported action|missing action"):
        parse_action(argv)
