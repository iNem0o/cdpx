"""Capture primitives: screenshot, PDF, console.

Agent usecases:
- screenshot: raw "vision" — check a render, a visual state, a CSS bug.
- pdf: archiving a page state (deliverable SEO audit, acceptance proof).
- console: THE missing feedback loop for front-end dev — an agent that
  doesn't read the console navigates blind on a broken JS app.
"""

from __future__ import annotations

import base64
import json
import math
import pathlib
from collections.abc import Iterable

from cdpx.cdp_types import CDPEvent
from cdpx.client import CDPClient, validate_time_budget
from cdpx.private_files import atomic_write_bytes
from cdpx.security import RedactionContext, redact_text

CONSOLE_EVENTS = ("Runtime.consoleAPICalled", "Runtime.exceptionThrown")


def _write_private(path: pathlib.Path, data: bytes) -> None:
    atomic_write_bytes(path, data)


#: Chrome refuses capture surfaces beyond this many CSS pixels per side.
MAX_CLIP_SIDE = 16384.0
MAX_PADDING = 512.0

#: Reads the element box in document coordinates and the visible viewport in
#: one round trip. Read-only: the page is neither scrolled nor mutated, so an
#: element capture stays an observation.
_GEOMETRY_EXPR = r"""
(() => {
  const selector = __CDPX_SELECTOR__;
  const view = window.visualViewport;
  const viewport = {
    x: view ? view.pageLeft : window.scrollX,
    y: view ? view.pageTop : window.scrollY,
    width: view ? view.width : window.innerWidth,
    height: view ? view.height : window.innerHeight
  };
  if (selector === null) return JSON.stringify({viewport, box: null, found: true});
  const element = document.querySelector(selector);
  if (!element || !element.isConnected) {
    return JSON.stringify({viewport, box: null, found: false});
  }
  const rect = element.getBoundingClientRect();
  return JSON.stringify({
    viewport,
    found: true,
    box: {
      x: rect.x + window.scrollX,
      y: rect.y + window.scrollY,
      width: rect.width,
      height: rect.height
    }
  });
})() /* __cdpx_capture_geometry */
"""


class CaptureTargetError(ValueError):
    """The requested capture region cannot be resolved on the current page."""


def parse_clip(value: str) -> tuple[float, float, float, float]:
    """Parse ``x,y,width,height`` CSS pixels in document coordinates."""
    parts = [item.strip() for item in value.split(",")]
    if len(parts) != 4:
        raise ValueError("clip must be x,y,width,height")
    try:
        x, y, width, height = (float(item) for item in parts)
    except ValueError as error:
        raise ValueError("clip values must be numbers") from error
    return validate_clip(x, y, width, height)


def validate_clip(
    x: float, y: float, width: float, height: float
) -> tuple[float, float, float, float]:
    values = (x, y, width, height)
    if any(isinstance(item, bool) or not isinstance(item, int | float) for item in values):
        raise ValueError("clip values must be numbers")
    if not all(math.isfinite(float(item)) for item in values):
        raise ValueError("clip values must be finite")
    if x < 0 or y < 0:
        raise ValueError("clip x and y must be non-negative")
    if not (0 < width <= MAX_CLIP_SIDE and 0 < height <= MAX_CLIP_SIDE):
        raise ValueError(f"clip width and height must be in (0, {MAX_CLIP_SIDE:g}]")
    return float(x), float(y), float(width), float(height)


def validate_padding(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("padding must be a number")
    if not math.isfinite(float(value)) or not 0 <= value <= MAX_PADDING:
        raise ValueError(f"padding must be between 0 and {MAX_PADDING:g}")
    return float(value)


def _geometry(client: CDPClient, selector: str | None) -> dict:
    expr = _GEOMETRY_EXPR.replace("__CDPX_SELECTOR__", json.dumps(selector))
    res = client.send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
    if "exceptionDetails" in res:
        raise CaptureTargetError(f"capture geometry unavailable: {selector}")
    raw = res.get("result", {}).get("value")
    try:
        geometry = json.loads(raw) if isinstance(raw, str) else None
    except json.JSONDecodeError:
        geometry = None
    if not isinstance(geometry, dict) or not isinstance(geometry.get("viewport"), dict):
        raise CaptureTargetError("capture geometry unavailable")
    return geometry


def _rounded(region: dict[str, float]) -> dict[str, float]:
    return {key: round(float(region[key]), 2) for key in ("x", "y", "width", "height")}


def _resolve_region(
    client: CDPClient,
    *,
    selector: str | None,
    clip: tuple[float, float, float, float] | None,
    padding: float,
) -> tuple[dict[str, float], bool]:
    """Return the clip region and whether it lies beyond the visible viewport."""
    geometry = _geometry(client, selector)
    if selector is not None:
        box = geometry.get("box")
        if not geometry.get("found") or not isinstance(box, dict):
            raise CaptureTargetError(f"selector not found: {selector}")
        try:
            x = float(box["x"]) - padding
            y = float(box["y"]) - padding
            width = float(box["width"]) + 2 * padding
            height = float(box["height"]) + 2 * padding
        except (KeyError, TypeError, ValueError) as error:
            raise CaptureTargetError(f"invalid element box: {selector}") from error
        if float(box["width"]) <= 0 or float(box["height"]) <= 0:
            raise CaptureTargetError(f"element has an empty box: {selector}")
        # Padding never reaches before the document origin.
        width += min(x, 0)
        height += min(y, 0)
        x, y = max(x, 0), max(y, 0)
        try:
            x, y, width, height = validate_clip(
                x, y, min(width, MAX_CLIP_SIDE), min(height, MAX_CLIP_SIDE)
            )
        except ValueError as error:
            raise CaptureTargetError(f"{error}: {selector}") from error
    elif clip is not None:
        x, y, width, height = clip
    else:  # pragma: no cover - callers resolve a region only when requested
        raise CaptureTargetError("capture region required")
    viewport = geometry["viewport"]
    try:
        left, top = float(viewport["x"]), float(viewport["y"])
        right = left + float(viewport["width"])
        bottom = top + float(viewport["height"])
    except (KeyError, TypeError, ValueError) as error:
        raise CaptureTargetError("invalid viewport geometry") from error
    beyond = x < left or y < top or x + width > right or y + height > bottom
    return {"x": x, "y": y, "width": width, "height": height}, beyond


def screenshot(
    client: CDPClient,
    path: str,
    full_page: bool = False,
    fmt: str = "png",
    *,
    selector: str | None = None,
    clip: tuple[float, float, float, float] | None = None,
    padding: float = 0.0,
) -> dict:
    """Capture the viewport, the full page, one element or a document region.

    ``selector`` and ``clip`` crop the capture to a region expressed in CSS
    pixels and document coordinates. A region already visible is captured
    without ``captureBeyondViewport`` so the page is not relaid out; only a
    region outside the viewport requests the larger surface.
    """
    if sum(bool(item) for item in (full_page, selector is not None, clip is not None)) > 1:
        raise ValueError("full_page, selector and clip are mutually exclusive")
    if padding and selector is None:
        raise ValueError("padding requires selector")
    padding = validate_padding(padding)
    if clip is not None:
        clip = validate_clip(*clip)
    params: dict = {"format": fmt}
    region: dict[str, float] | None = None
    if full_page:
        params["captureBeyondViewport"] = True
    elif selector is not None or clip is not None:
        region, beyond = _resolve_region(client, selector=selector, clip=clip, padding=padding)
        params["clip"] = {**region, "scale": 1}
        if beyond:
            params["captureBeyondViewport"] = True
    res = client.send("Page.captureScreenshot", params, timeout=30)
    data = base64.b64decode(res["data"])
    out = pathlib.Path(path)
    _write_private(out, data)
    result: dict = {"path": str(out), "bytes": len(data), "format": fmt, "full_page": full_page}
    if region is not None:
        result["clip"] = _rounded(region)
    if selector is not None:
        result["selector"] = selector
        result["padding"] = padding
    return result


def pdf(client: CDPClient, path: str) -> dict:
    res = client.send("Page.printToPDF", {"printBackground": True}, timeout=60)
    data = base64.b64decode(res["data"])
    out = pathlib.Path(path)
    _write_private(out, data)
    return {"path": str(out), "bytes": len(data)}


def _summarize_arg(arg: dict) -> str:
    if "value" in arg:
        return str(arg["value"])
    if "description" in arg:
        return arg["description"]
    return arg.get("type", "?")


def console_capture(
    client: CDPClient,
    duration: float = 2.0,
    context: RedactionContext | None = None,
) -> dict:
    """Enables Runtime and collects logs + exceptions for `duration` seconds.

    Stable output contract: list of entries {kind, type, text, ts}.
    """
    duration = validate_time_budget(duration, "console capture duration")
    client.send("Runtime.enable")
    events = client.collect_events(duration, CONSOLE_EVENTS)
    entries = list(console_entries(events, context=context))
    errors = sum(1 for e in entries if e["type"] == "error" or e["kind"] == "exception")
    return {"entries": entries, "count": len(entries), "errors": errors, "duration": duration}


def console_entries(
    events: Iterable[CDPEvent], context: RedactionContext | None = None
) -> Iterable[dict]:
    redaction = context or RedactionContext()
    for index, ev in enumerate(events):
        p = ev.get("params", {})
        if ev["method"] == "Runtime.consoleAPICalled":
            text = " ".join(_summarize_arg(a) for a in p.get("args", []))
            yield {
                "kind": "console",
                "type": p.get("type", "log"),
                "text": redact_text(
                    text,
                    context=redaction,
                    path=f"$.entries[{index}].text",
                ),
                "ts": p.get("timestamp"),
            }
        else:
            details = p.get("exceptionDetails", {})
            text = details.get("exception", {}).get("description") or details.get("text", "")
            yield {
                "kind": "exception",
                "type": "error",
                "text": redact_text(
                    str(text),
                    context=redaction,
                    path=f"$.entries[{index}].text",
                ),
                "ts": p.get("timestamp"),
            }


def console_follow(
    client: CDPClient,
    max_entries: int | None = None,
    context: RedactionContext | None = None,
) -> Iterable[dict]:
    """Stream of console entries. The CLI serializes it as compact NDJSON."""
    client.send("Runtime.enable")
    emitted = 0
    while max_entries is None or emitted < max_entries:
        events = client.collect_events(0.25, CONSOLE_EVENTS)
        for entry in console_entries(events, context=context):
            yield entry
            emitted += 1
            if max_entries is not None and emitted >= max_entries:
                return
