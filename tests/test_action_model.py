"""Contract of the composed action language, parsed once at the boundaries."""

import pytest

from cdpx.action_model import (
    ClickAction,
    EvalAction,
    GotoAction,
    HoverAction,
    KeyAction,
    ScrollAction,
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
        (["scroll", "--selector", "#card"], ScrollAction("into_view", selector="#card")),
        (
            ["scroll", "--selector", "#card", "--block", "center"],
            ScrollAction("into_view", selector="#card", block="center"),
        ),
        (["scroll", "--by", "0,-120.5"], ScrollAction("by", x=0.0, y=-120.5)),
        (
            ["scroll", "--to", "10,2400", "--container", "#panel"],
            ScrollAction("to", container="#panel", x=10.0, y=2400.0),
        ),
        (["scroll", "--to", "bottom"], ScrollAction("to", position="bottom")),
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
        ["scroll"],
        ["scroll", "--selector"],
        ["scroll", "--selector", "#a", "--selector", "#b"],
        ["scroll", "--delta", "0,1"],
    ],
)
def test_action_model_rejects_ambiguous_or_unknown_argv(argv):
    with pytest.raises(ValueError, match="supported action|missing action"):
        parse_action(argv)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["scroll", "--selector", "#a", "--by", "0,1"], "exactly one"),
        (["scroll", "--selector", "#a", "--block", "top"], "block must be one of"),
        (["scroll", "--by", "0,1", "--block", "center"], "block requires selector"),
        (["scroll", "--selector", "#a", "--container", "#p"], "container applies"),
        (["scroll", "--to", "-5,0"], "non-negative"),
        (["scroll", "--to", "middle"], "x,y"),
        (["scroll", "--by", "0,2000000"], "within"),
        (["scroll", "--by", "inf,0"], "finite"),
    ],
)
def test_action_model_rejects_invalid_scroll(argv, message):
    with pytest.raises(ValueError, match=message):
        parse_action(argv)
