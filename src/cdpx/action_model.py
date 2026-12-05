"""Domain model for the small, shell-free browser action language."""

from __future__ import annotations

import math
from dataclasses import dataclass

#: Viewport profile names shared by the action grammar and the emulation
#: primitive (the primitive imports this — the action layer stays primitive-free).
VIEWPORT_PROFILES = ("desktop", "mobile")

USAGE = (
    "supported action: goto <url>, wait <selector> [--hidden], click <selector>, "
    "hover <selector>, type <selector> <text> [--clear] [--key-events], key <key>, "
    "eval <js>, viewport <desktop|mobile>, "
    "scroll --selector <css> [--block start|center|end|nearest] | "
    "--by <x,y> [--container <css>] | --to <x,y|top|bottom> [--container <css>]"
)

#: ``scrollIntoView`` block alignments and named ``scroll --to`` positions.
SCROLL_BLOCKS = ("start", "center", "end", "nearest")
SCROLL_POSITIONS = ("top", "bottom")
#: Bound on any scroll offset, in CSS pixels: far beyond any real document,
#: small enough to reject typos such as an extra zero run.
MAX_SCROLL_PIXELS = 1_000_000.0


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
class ScrollAction:
    """Scroll an element into view (``into_view``), or the window or a
    scrollable ``container`` by a delta (``by``) or to a position (``to``,
    explicit ``x``/``y`` or a named ``position``)."""

    mode: str
    selector: str | None = None
    block: str = "start"
    container: str | None = None
    x: float = 0.0
    y: float = 0.0
    position: str | None = None
    verb: str = "scroll"


def scroll_offset(x: object, y: object, *, signed: bool) -> tuple[float, float]:
    """Validate a scroll delta (``signed``) or a non-negative position."""
    values = (x, y)
    if any(isinstance(item, bool) or not isinstance(item, int | float) for item in values):
        raise ValueError("scroll offsets must be numbers")
    numbers = tuple(float(item) for item in values)  # type: ignore[arg-type]
    if not all(math.isfinite(item) for item in numbers):
        raise ValueError("scroll offsets must be finite")
    if any(abs(item) > MAX_SCROLL_PIXELS for item in numbers):
        raise ValueError(f"scroll offsets must stay within {MAX_SCROLL_PIXELS:g} pixels")
    if not signed and any(item < 0 for item in numbers):
        raise ValueError("scroll positions must be non-negative")
    return numbers[0], numbers[1]


def parse_scroll_pair(value: str, *, signed: bool) -> tuple[float, float]:
    """Parse ``x,y`` CSS pixels for ``--by`` (signed) or ``--to``."""
    parts = [item.strip() for item in value.split(",")]
    if len(parts) != 2:
        raise ValueError("scroll offsets must be x,y")
    try:
        x, y = (float(item) for item in parts)
    except ValueError as error:
        raise ValueError("scroll offsets must be numbers") from error
    return scroll_offset(x, y, signed=signed)


def scroll_action(
    *,
    selector: str | None = None,
    block: str | None = None,
    by: tuple[float, float] | None = None,
    to: tuple[float, float] | str | None = None,
    container: str | None = None,
) -> ScrollAction:
    """Build a validated scroll action from exactly one of selector/by/to."""
    if sum(item is not None for item in (selector, by, to)) != 1:
        raise ValueError("scroll requires exactly one of selector, by or to")
    for name, css in (("selector", selector), ("container", container)):
        if css is not None and (not isinstance(css, str) or not css):
            raise ValueError(f"scroll {name} must be a non-empty CSS selector")
    if selector is not None:
        if container is not None:
            raise ValueError("scroll container applies to by/to, not selector")
        if block is not None and block not in SCROLL_BLOCKS:
            raise ValueError(f"scroll block must be one of: {', '.join(SCROLL_BLOCKS)}")
        return ScrollAction("into_view", selector=selector, block=block or "start")
    if block is not None:
        raise ValueError("scroll block requires selector")
    if by is not None:
        x, y = scroll_offset(*by, signed=True)
        return ScrollAction("by", container=container, x=x, y=y)
    if isinstance(to, str):
        if to not in SCROLL_POSITIONS:
            raise ValueError(f"scroll to must be x,y or one of: {', '.join(SCROLL_POSITIONS)}")
        return ScrollAction("to", container=container, position=to)
    assert to is not None
    x, y = scroll_offset(*to, signed=False)
    return ScrollAction("to", container=container, x=x, y=y)


def _parse_scroll(arguments: list[str]) -> ScrollAction:
    if len(arguments) % 2:
        raise ValueError(USAGE)
    options = dict(zip(arguments[::2], arguments[1::2], strict=True))
    if len(options) * 2 != len(arguments) or not set(options) <= {
        "--selector",
        "--block",
        "--by",
        "--to",
        "--container",
    }:
        raise ValueError(USAGE)
    to_value = options.get("--to")
    to: tuple[float, float] | str | None = to_value
    if to_value is not None and to_value not in SCROLL_POSITIONS:
        to = parse_scroll_pair(to_value, signed=False)
    by_value = options.get("--by")
    return scroll_action(
        selector=options.get("--selector"),
        block=options.get("--block"),
        by=parse_scroll_pair(by_value, signed=True) if by_value is not None else None,
        to=to,
        container=options.get("--container"),
    )


def _pixels(value: float) -> str:
    return str(int(value)) if value.is_integer() else repr(value)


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
    | ScrollAction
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
    if verb == "scroll" and arguments:
        return _parse_scroll(arguments)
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
    if isinstance(action, ScrollAction):
        if action.mode == "into_view":
            assert action.selector is not None
            block = ["--block", action.block] if action.block != "start" else []
            return [action.verb, "--selector", action.selector, *block]
        container = ["--container", action.container] if action.container is not None else []
        if action.mode == "by":
            return [action.verb, "--by", f"{_pixels(action.x)},{_pixels(action.y)}", *container]
        target = action.position or f"{_pixels(action.x)},{_pixels(action.y)}"
        return [action.verb, "--to", target, *container]
    raise AssertionError(f"unhandled action: {action!r}")
