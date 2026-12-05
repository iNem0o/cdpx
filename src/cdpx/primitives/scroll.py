"""Scroll primitive: bring an element into view or move a scroll position.

Agent usecases: put a card, a footer or a lazy-loaded section in the
viewport before a viewport screenshot, trigger infinite scroll or sticky
headers, or reset a scrollable panel before a capture.

The scroll runs as one closed template whose only inputs are a JSON spec
(selectors, alignment, numbers): no caller text becomes code. Scrolling is
``instant`` so a page-level ``scroll-behavior: smooth`` cannot leave the
capture mid-animation. The page still observes it (``scroll`` events, lazy
loading, intersection observers), which is why the command is an
interaction rather than an observation.
"""

from __future__ import annotations

import json
from typing import Any

from cdpx.action_model import ScrollAction
from cdpx.client import CDPClient
from cdpx.primitives import js
from cdpx.primitives.inputs import ElementNotFound

_SCROLL_EXPR = r"""
(() => {
  const spec = __CDPX_SPEC__;
  const root = document.scrollingElement || document.documentElement;
  const read = (element) => element === null
    ? {
        x: window.scrollX,
        y: window.scrollY,
        max_x: Math.max(0, root.scrollWidth - root.clientWidth),
        max_y: Math.max(0, root.scrollHeight - root.clientHeight)
      }
    : {
        x: element.scrollLeft,
        y: element.scrollTop,
        max_x: Math.max(0, element.scrollWidth - element.clientWidth),
        max_y: Math.max(0, element.scrollHeight - element.clientHeight)
      };
  const find = (selector) => {
    const element = document.querySelector(selector);
    return element && element.isConnected ? element : null;
  };
  if (spec.mode === "into_view") {
    const element = find(spec.selector);
    if (element === null) return JSON.stringify({found: false});
    const before = read(null);
    element.scrollIntoView({block: spec.block, inline: "nearest", behavior: "instant"});
    const box = element.getBoundingClientRect();
    // display:none (on the element or an ancestor) leaves an empty box at
    // the origin and visibility hidden/collapse renders nothing: neither
    // can appear in a capture, whatever its coordinates say.
    const style = window.getComputedStyle(element);
    const rendered = style.display !== "none"
      && style.visibility !== "hidden"
      && style.visibility !== "collapse"
      && box.width > 0
      && box.height > 0;
    return JSON.stringify({
      found: true,
      before,
      after: read(null),
      rect: {x: box.x, y: box.y, width: box.width, height: box.height},
      rendered,
      viewport: {width: window.innerWidth, height: window.innerHeight}
    });
  }
  let container = null;
  if (spec.container !== null) {
    container = find(spec.container);
    if (container === null) return JSON.stringify({found: false});
  }
  const scroller = container === null ? window : container;
  const before = read(container);
  if (spec.mode === "by") {
    scroller.scrollBy({left: spec.x, top: spec.y, behavior: "instant"});
  } else if (spec.position === "top") {
    scroller.scrollTo({left: before.x, top: 0, behavior: "instant"});
  } else if (spec.position === "bottom") {
    scroller.scrollTo({left: before.x, top: before.max_y, behavior: "instant"});
  } else {
    scroller.scrollTo({left: spec.x, top: spec.y, behavior: "instant"});
  }
  return JSON.stringify({found: true, before, after: read(container)});
})() /* __cdpx_scroll */
"""


def _spec(action: ScrollAction) -> dict[str, Any]:
    return {
        "mode": action.mode,
        "selector": action.selector,
        "block": action.block,
        "container": action.container,
        "x": action.x,
        "y": action.y,
        "position": action.position,
    }


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("scroll geometry unavailable")
    return round(float(value), 2)


def _position(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise ValueError("scroll geometry unavailable")
    return {key: _number(raw.get(key)) for key in ("x", "y", "max_x", "max_y")}


def scroll(
    client: CDPClient,
    action: ScrollAction,
    *,
    timeout: float | None = None,
) -> dict:
    """Run one validated scroll action and report the resulting position."""
    expression = _SCROLL_EXPR.replace("__CDPX_SPEC__", json.dumps(_spec(action)))
    raw = js.evaluate(client, expression, timeout=timeout)
    try:
        state = json.loads(raw) if isinstance(raw, str) else None
    except json.JSONDecodeError:
        state = None
    if not isinstance(state, dict):
        raise ValueError("scroll geometry unavailable")
    if not state.get("found"):
        missing = action.selector if action.mode == "into_view" else action.container
        raise ElementNotFound(f"selector not found: {missing}")
    before = _position(state.get("before"))
    after = _position(state.get("after"))
    result: dict[str, Any] = {"scrolled": True, "mode": action.mode}
    if action.mode == "into_view":
        result.update(selector=action.selector, block=action.block)
    else:
        result["container"] = action.container
        if action.mode == "by":
            result["delta"] = {"x": action.x, "y": action.y}
        elif action.position is not None:
            result["position"] = action.position
    result.update(after)
    result["moved"] = (before["x"], before["y"]) != (after["x"], after["y"])
    if action.mode == "into_view":
        rect = state.get("rect")
        viewport = state.get("viewport")
        if isinstance(rect, dict) and isinstance(viewport, dict):
            box = {key: _number(rect.get(key)) for key in ("x", "y", "width", "height")}
            width, height = _number(viewport.get("width")), _number(viewport.get("height"))
            result["rect"] = box
            result["in_viewport"] = (
                state.get("rendered") is True
                and box["width"] > 0
                and box["height"] > 0
                and box["x"] >= 0
                and box["y"] >= 0
                and box["x"] + box["width"] <= width
                and box["y"] + box["height"] <= height
            )
    return result
