"""Domain model for the small, shell-free browser action language."""

from __future__ import annotations

from dataclasses import dataclass

#: Viewport profile names shared by the action grammar and the emulation
#: primitive (the primitive imports this — the action layer stays primitive-free).
VIEWPORT_PROFILES = ("desktop", "mobile")

USAGE = (
    "supported action: goto <url>, wait <selector> [--hidden], click <selector>, "
    "hover <selector>, type <selector> <text> [--clear] [--key-events], key <key>, "
    "eval <js>, viewport <desktop|mobile>"
)


@dataclass(frozen=True)
class GotoAction:
    url: str
    verb: str = "goto"


#: ``attached``: the selector matches a node; ``hidden``: no rendered match
#: (absent, detached, display/visibility hidden or an empty box).
WAIT_STATES = ("attached", "hidden")


@dataclass(frozen=True)
class WaitAction:
    selector: str
    verb: str = "wait"
    state: str = "attached"


@dataclass(frozen=True)
class ClickAction:
    selector: str
    verb: str = "click"


@dataclass(frozen=True)
class HoverAction:
    selector: str
    verb: str = "hover"


@dataclass(frozen=True)
class TypeAction:
    selector: str
    text: str
    clear: bool = False
    mode: str = "insert_text"
    verb: str = "type"


@dataclass(frozen=True)
class KeyAction:
    key: str
    verb: str = "key"


@dataclass(frozen=True)
class EvalAction:
    expression: str
    verb: str = "eval"


@dataclass(frozen=True)
class ViewportAction:
    profile: str
    verb: str = "viewport"


type BrowserAction = (
    GotoAction
    | WaitAction
    | ClickAction
    | HoverAction
    | TypeAction
    | KeyAction
    | EvalAction
    | ViewportAction
)


def parse_action(argv: list[str]) -> BrowserAction:
    """Parse and validate the positional CLI/journal representation once."""
    if not argv or not all(isinstance(item, str) for item in argv):
        raise ValueError(f"missing action ({USAGE})" if not argv else USAGE)
    verb, arguments = argv[0], argv[1:]
    if verb == "goto" and len(arguments) == 1:
        return GotoAction(arguments[0])
    if verb == "wait" and len(arguments) == 1:
        return WaitAction(arguments[0])
    if verb == "wait" and len(arguments) == 2 and arguments[1] == "--hidden":
        return WaitAction(arguments[0], state="hidden")
    if verb == "click" and len(arguments) == 1:
        return ClickAction(arguments[0])
    if verb == "hover" and len(arguments) == 1:
        return HoverAction(arguments[0])
    if verb == "type" and 2 <= len(arguments) <= 4:
        flags = arguments[2:]
        if len(flags) != len(set(flags)) or not set(flags) <= {"--clear", "--key-events"}:
            raise ValueError(USAGE)
        return TypeAction(
            arguments[0],
            arguments[1],
            clear="--clear" in flags,
            mode="key_events" if "--key-events" in flags else "insert_text",
        )
    if verb == "key" and len(arguments) == 1:
        return KeyAction(arguments[0])
    if verb == "eval" and arguments:
        return EvalAction(" ".join(arguments))
    if verb == "viewport" and len(arguments) == 1 and arguments[0] in VIEWPORT_PROFILES:
        return ViewportAction(arguments[0])
    raise ValueError(USAGE)


def action_argv(action: BrowserAction) -> list[str]:
    """Render the stable CLI representation at an external boundary."""
    if isinstance(action, GotoAction):
        return [action.verb, action.url]
    if isinstance(action, WaitAction):
        hidden = ["--hidden"] if action.state == "hidden" else []
        return [action.verb, action.selector, *hidden]
    if isinstance(action, ClickAction | HoverAction):
        return [action.verb, action.selector]
    if isinstance(action, TypeAction):
        flags = (["--clear"] if action.clear else []) + (
            ["--key-events"] if action.mode == "key_events" else []
        )
        return [action.verb, action.selector, action.text, *flags]
    if isinstance(action, KeyAction):
        return [action.verb, action.key]
    if isinstance(action, EvalAction):
        return [action.verb, action.expression]
    if isinstance(action, ViewportAction):
        return [action.verb, action.profile]
    raise AssertionError(f"unhandled action: {action!r}")
