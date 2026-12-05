"""Every primitive is validated against the mock: we check both the OUTPUT
(stable JSON contract) and the emitted PROTOCOL (recorded methods/params)."""

import json
import pathlib
import stat
import time
from typing import cast

import pytest

from cdpx import discovery
from cdpx.action_model import ClickAction, EvalAction, GotoAction, TypeAction
from cdpx.client import CDPClient, CDPError, CDPTimeout
from cdpx.orchestration import OrchestrationContext
from cdpx.policy import PolicyError
from cdpx.primitives import (
    actions,
    audit,
    capture,
    dev,
    diagnostics,
    emulation,
    frames,
    inputs,
    interception,
    js,
    nav,
    net,
    recording,
    state,
)
from cdpx.security import RedactionContext

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def orchestration(
    origins: str = "http://*.test", redaction: RedactionContext | None = None
) -> OrchestrationContext:
    return OrchestrationContext.from_origins(origins, redaction=redaction)


@pytest.fixture()
def client(mock):
    target_id = next(iter(mock.targets))
    mock.targets[target_id]["url"] = "http://demo.test/page"
    target = discovery.pick_page("127.0.0.1", mock.http_port, target_id)
    with CDPClient(target["webSocketDebuggerUrl"], timeout=5) as c:
        yield c


# -- nav --------------------------------------------------------------------------


def test_navigate_waits_load(mock, client):
    """Navigation only returns control after the load event, and emits
    exactly one Page.navigate, to the requested URL unchanged."""
    res = nav.navigate(client, "http://site.test/page", wait="load")
    #: success exposes the frame that was actually navigated, proof that load was awaited
    assert res["ok"] is True and res["frameId"] == "FRAME1"
    #: on the protocol side, a single navigation goes out with the URL unaltered
    assert mock.commands_for("Page.navigate") == [{"url": "http://site.test/page"}]


def test_navigate_shares_one_deadline_across_protocol_calls(monkeypatch):
    """Page.enable, Page.navigate and the lifecycle wait consume one budget."""

    class TimedClient:
        def __init__(self):
            self.timeouts = []

        def send(self, method, params=None, timeout=30.0):
            self.timeouts.append(timeout)
            if method == "Page.navigate":
                return {"frameId": "FRAME1", "loaderId": "LOADER1"}
            return {}

        def wait_event(self, name, timeout=30.0):
            self.timeouts.append(timeout)
            return {"method": name}

    ticks = iter((0.0, 1.0, 2.0, 3.0, 4.0))
    monkeypatch.setattr(nav.time, "monotonic", lambda: next(ticks))
    timed = TimedClient()

    nav.navigate(cast(CDPClient, timed), "http://site.test/page", timeout=10.0)

    assert timed.timeouts == [9.0, 8.0, 7.0]


def test_navigate_returns_on_same_document_navigation_without_waiting():
    """A fragment/hash-route goto has no loaderId and fires no load event:
    navigate must return instead of waiting for the whole deadline."""

    class HashClient:
        def __init__(self):
            self.waited = []

        def send(self, method, params=None, timeout=30.0):
            if method == "Page.navigate":
                return {"frameId": "FRAME1"}
            return {}

        def wait_event(self, name, timeout=30.0):
            self.waited.append(name)
            raise AssertionError("same-document navigation must not wait")

    hashed = HashClient()
    res = nav.navigate(cast(CDPClient, hashed), "http://site.test/admin#/sw/product/index")
    assert res["ok"] is True and res["same_document"] is True and res["loaderId"] is None
    assert hashed.waited == []


def test_navigate_raises_typed_error_with_failed_result(client, monkeypatch):
    real_send = client.send

    def send(method, params=None, **kwargs):
        if method == "Page.navigate":
            return {"frameId": "FRAME1", "errorText": "ERR_NAME_NOT_RESOLVED"}
        return real_send(method, params, **kwargs)

    monkeypatch.setattr(client, "send", send)

    with pytest.raises(nav.NavigationError) as excinfo:
        nav.navigate(client, "http://bad.test/")

    assert excinfo.value.result == {
        "url": "http://bad.test/",
        "frameId": "FRAME1",
        "loaderId": None,
        "errorText": "ERR_NAME_NOT_RESOLVED",
        "waited": "load",
        "ok": False,
    }


def test_navigate_rejects_unknown_wait_before_protocol(mock, client):
    with pytest.raises(ValueError, match="unknown navigation wait"):
        nav.navigate(client, "http://site.test/page", wait="networkidle")  # type: ignore[arg-type]

    assert mock.commands == []


def test_wait_for_polls_until_found(mock, client):
    """wait_for probes the DOM at a regular interval and stops as soon as the
    selector appears, without any superfluous polling afterwards."""
    mock.on_eval("querySelector", False, False, True)
    res = nav.wait_for(client, "#late-content", timeout=2, poll=0.01)
    #: three probes for three scripted responses: the loop stops as soon as
    #: the element first appears
    assert res["found"] is True
    assert len(mock.commands_for("Runtime.evaluate")) == 3


def test_wait_for_times_out(mock, client):
    """A selector that never appears raises CDPTimeout at the deadline instead
    of blocking the session indefinitely."""
    mock.on_eval("querySelector", False)
    #: the time budget turns absence into an explicit error, never an infinite wait
    with pytest.raises(CDPTimeout):
        nav.wait_for(client, "#never", timeout=0.15, poll=0.02)


def test_wait_for_visible_polls_until_element_has_a_non_zero_box(mock, client):
    """wait_for_visible demands more than DOM presence: the injected probe
    checks connection, non-hiding styles and a non-zero box before declaring
    the element visible."""
    mock.on_eval("__cdpx_visible", False, False, True)

    res = nav.wait_for_visible(client, "#late-content", timeout=2, poll=0.01)

    #: visibility is confirmed for the requested selector, not another one
    assert res["visible"] is True
    assert res["selector"] == "#late-content"
    calls = mock.commands_for("Runtime.evaluate")
    #: the loop kept probing until the state flipped, then stopped
    assert len(calls) == 3
    expression = calls[0]["expression"]
    #: the probe covers every CSS hiding mode and the real geometry,
    #: not just the presence of a node in the DOM
    assert ".isConnected" in expression
    assert 'style.display === "none"' in expression
    assert 'style.visibility === "hidden"' in expression
    assert 'style.visibility === "collapse"' in expression
    assert "rect.width > 0 && rect.height > 0" in expression


def test_wait_for_visible_times_out_while_element_stays_hidden(mock, client):
    """An element that stays hidden indefinitely raises CDPTimeout with a
    'not visible' diagnostic, distinct from pure absence from the DOM."""
    mock.on_eval("__cdpx_visible", False)

    #: the message distinguishes persistent invisibility from a selector that cannot be found
    with pytest.raises(CDPTimeout, match="not visible"):
        nav.wait_for_visible(client, "#hidden", timeout=0.15, poll=0.02)


# -- js ---------------------------------------------------------------------------


def test_evaluate_value_and_exception(mock, client):
    """evaluate returns the raw JS value and converts the protocol's
    exceptionDetails into a Python JSException carrying the original message."""
    mock.on_eval("1 + 1", 2)
    #: the computed value passes through without wrapping or conversion
    assert js.evaluate(client, "1 + 1") == 2
    mock.on_eval("boom", {"raw": {"exceptionDetails": {"text": "ReferenceError: boom"}}})
    #: a JS error becomes a typed exception on the Python side, message preserved
    with pytest.raises(js.JSException, match="boom"):
        js.evaluate(client, "boom()")


def test_get_text_and_html_and_count(mock, client):
    """Each DOM reader (text, HTML, count) wraps the evaluated value under
    its JSON contract key, without transforming the content."""
    mock.on_eval("innerText", "Bonjour")
    #: each read primitive returns the page's value under its contractual key
    assert js.get_text(client, "#intro")["text"] == "Bonjour"
    mock.on_eval("outerHTML", "<p>x</p>")
    assert js.get_html(client, "p")["html"] == "<p>x</p>"
    mock.on_eval("querySelectorAll", 3)
    assert js.count(client, "h1")["count"] == 3


# -- inputs -----------------------------------------------------------------------


ACTIONABLE = {
    "attached": True,
    "visible": True,
    "enabled": True,
    "stable": True,
    "receives_events": True,
    "editable": True,
    "rect": {"x": 10, "y": 20, "width": 100, "height": 30},
}


@pytest.mark.scenario(
    feature="dom-interaction",
    journey="submit-form",
    scenario_id="dom-interaction.dispatch-input-protocol-contract",
    target="cdp-mock",
    proof_level="contract",
    proves=["The click emits the moved/pressed/released mouse sequence at the element's center."],
)
def test_click_dispatches_mouse_events_at_center(mock, client, evidence_case):
    """A click first probes actionability then emits the trusted
    moved/pressed/released mouse sequence, aimed at the element's geometric
    center."""
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))

    res = inputs.click(client, "#submit-btn")

    #: the reported point is the exact center of the probed rect, not a corner
    assert (res["x"], res["y"]) == (60.0, 35.0)
    #: the complete Input sequence mimics a real user, every event at the
    #: same point and with the same button
    assert mock.commands_for("Input.dispatchMouseEvent") == [
        {
            "type": "mouseMoved",
            "x": 60.0,
            "y": 35.0,
            "button": "left",
            "clickCount": 1,
        },
        {
            "type": "mousePressed",
            "x": 60.0,
            "y": 35.0,
            "button": "left",
            "clickCount": 1,
        },
        {
            "type": "mouseReleased",
            "x": 60.0,
            "y": 35.0,
            "button": "left",
            "clickCount": 1,
        },
    ]
    (probe,) = mock.commands_for("Runtime.evaluate")
    #: the probe is an awaited promise whose value comes back serialized
    assert probe["awaitPromise"] is True
    assert probe["returnByValue"] is True
    expression = probe["expression"]
    #: the probe checks stability (double rAF), disabled state, inertness and
    #: hit-testing of the click point before allowing any event at all
    assert expression.count("requestAnimationFrame") == 2
    assert '.matches(":disabled")' in expression
    assert "aria-disabled" in expression
    assert '.closest("[inert]")' in expression
    assert "pointerEvents" in expression
    assert "document.elementFromPoint" in expression
    assert "element.contains(hit)" in expression

    # Secondary evidence: the log of emitted Input events attests the trusted
    # mouse sequence aimed at the element's geometric center.
    if evidence_case is not None:
        evidence_case.attach_json(
            "Input.dispatchMouseEvent sequence for the click (center 60,35)",
            {
                "point": {"x": res["x"], "y": res["y"]},
                "mouse_events": mock.commands_for("Input.dispatchMouseEvent"),
            },
        )


def test_click_applies_remaining_budget_to_probe_and_mouse_sequence(mock, client, monkeypatch):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    original_send = client.send
    observed_timeouts: list[float | None] = []
    budgets = iter((4.0, 3.0, 2.0, 1.0))

    def send(method, params=None, timeout=None):
        observed_timeouts.append(timeout)
        return original_send(method, params, timeout)

    monkeypatch.setattr(client, "send", send)

    inputs.click(client, "#submit-btn", remaining=lambda: next(budgets))

    assert observed_timeouts == [4.0, 3.0, 2.0, 1.0]


def test_click_stops_before_command_when_remaining_budget_is_exhausted(mock, client):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    calls = 0

    def remaining() -> float:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise CDPTimeout("interception timeout")
        return 1.0

    with pytest.raises(CDPTimeout, match="interception timeout"):
        inputs.click(client, "#submit-btn", remaining=remaining)

    assert [call["type"] for call in mock.commands_for("Input.dispatchMouseEvent")] == [
        "mouseMoved"
    ]


def test_type_text_applies_remaining_budget_to_probe_clear_and_key_sequence(
    mock, client, monkeypatch
):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.on_eval("__cdpx_prepare_text", True)
    original_send = client.send
    observed_timeouts: list[float | None] = []
    budgets = iter((7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0))

    def send(method, params=None, timeout=None):
        observed_timeouts.append(timeout)
        return original_send(method, params, timeout)

    monkeypatch.setattr(client, "send", send)

    inputs.type_text(
        client,
        "#otp",
        "7",
        clear=True,
        mode="key_events",
        remaining=lambda: next(budgets),
    )

    assert observed_timeouts == [7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0]


def test_type_text_applies_remaining_budget_to_origin_guards(mock, client, monkeypatch):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.on_eval("__cdpx_prepare_text", True)
    original_send = client.send
    command_timeouts: list[float | None] = []
    guard_timeouts: list[float | None] = []
    budgets = iter((9.0, 8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0))

    def send(method, params=None, timeout=None):
        command_timeouts.append(timeout)
        return original_send(method, params, timeout)

    monkeypatch.setattr(client, "send", send)

    def guard(remaining):
        guard_timeouts.append(remaining() if remaining is not None else None)

    inputs.type_text(
        client,
        "#otp",
        "7",
        mode="key_events",
        origin_guard=guard,
        remaining=lambda: next(budgets),
    )

    assert command_timeouts == [9.0, 8.0, 6.0, 4.0, 2.0]
    assert guard_timeouts == [7.0, 5.0, 3.0, 1.0]


def test_type_text_stops_before_next_character_when_budget_expires(mock, client):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.on_eval("__cdpx_prepare_text", True)
    calls = 0

    def remaining() -> float:
        nonlocal calls
        calls += 1
        if calls == 6:
            raise CDPTimeout("typed action timeout")
        return 1.0

    with pytest.raises(CDPTimeout, match="typed action timeout"):
        inputs.type_text(
            client,
            "#otp",
            "72",
            mode="key_events",
            remaining=remaining,
        )

    typed = [
        event["text"]
        for event in mock.commands_for("Input.dispatchKeyEvent")
        if event["type"] == "char"
    ]
    assert typed == ["7"]


def test_click_element_not_found(mock, client):
    """A selector detached from the DOM fails the click with ElementNotFound
    without any mouse event reaching the page."""
    mock.on_eval("__cdpx_actionability", json.dumps({**ACTIONABLE, "attached": False}))

    #: the absence is reported via a dedicated exception with an actionable message
    with pytest.raises(inputs.ElementNotFound, match="selector not found"):
        inputs.click(client, "#ghost")
    #: fail-closed: despite the failure, the page received no mouse event
    assert mock.commands_for("Input.dispatchMouseEvent") == []


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"visible": False}, "not visible"),
        ({"enabled": False}, "disabled"),
        ({"stable": False}, "unstable"),
        ({"receives_events": False}, "covered"),
    ],
)
def test_click_refuses_non_actionable_element_without_input(mock, client, state, message):
    """Every actionability defect (invisible, disabled, unstable,
    covered) blocks the click with its own diagnostic, before any mouse
    event is emitted."""
    mock.on_eval("__cdpx_actionability", json.dumps({**ACTIONABLE, **state}))

    #: the refusal precisely names the defect encountered, whatever the case
    with pytest.raises(inputs.ElementNotInteractable, match=message):
        inputs.click(client, "#blocked")

    #: the guard acts before the protocol: the page sees nothing go through
    assert mock.commands_for("Input.dispatchMouseEvent") == []


def test_type_text_clear_selects_then_deletes_through_input_domain(mock, client):
    """--clear empties the field via selection then Backspace through the
    Input domain — never by assigning value — and the output masks the
    typed text."""
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.on_eval("__cdpx_prepare_text", True)

    res = inputs.type_text(client, "#name", "Léo", clear=True)

    #: the output confirms typing and clearing without ever reproducing the entered text
    assert res == {
        "typed": True,
        "value_masked": True,
        "selector": "#name",
        "cleared": True,
    }
    assert "Léo" not in json.dumps(res, ensure_ascii=False)
    evaluations = mock.commands_for("Runtime.evaluate")
    #: only two evaluations: actionability probe then field preparation
    assert len(evaluations) == 2
    prepare = evaluations[1]["expression"]
    #: preparation selects the content via the DOM API, without directly
    #: assigning value, which would bypass reactive frameworks
    assert "el.select()" in prepare
    assert "range.selectNodeContents(el)" in prepare
    assert "selection.removeAllRanges()" in prepare
    assert "el.value =" not in prepare
    #: clearing is a real Backspace keystroke through the Input domain
    assert mock.commands_for("Input.dispatchKeyEvent") == [
        {
            "type": "rawKeyDown",
            "key": "Backspace",
            "code": "Backspace",
            "windowsVirtualKeyCode": 8,
        },
        {
            "type": "keyUp",
            "key": "Backspace",
            "code": "Backspace",
            "windowsVirtualKeyCode": 8,
        },
    ]
    #: the text enters via insertText, like a trusted keystroke
    assert mock.commands_for("Input.insertText") == [{"text": "Léo"}]
    methods = [method for _, method, _ in mock.commands]
    #: the protocol order is deterministic: probes, clearing, then insertion
    assert methods == [
        "Runtime.evaluate",
        "Runtime.evaluate",
        "Input.dispatchKeyEvent",
        "Input.dispatchKeyEvent",
        "Input.insertText",
    ]


def test_type_text_key_events_emits_each_character_without_leaking(mock, client):
    """key_events reproduces a physical digit sequence for segmented OTP widgets."""
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.on_eval("__cdpx_prepare_text", True)

    result = inputs.type_text(client, "#otp", "07", mode="key_events")

    assert result == {
        "typed": True,
        "value_masked": True,
        "selector": "#otp",
        "cleared": False,
        "mode": "key_events",
    }
    assert "07" not in json.dumps(result)
    assert mock.commands_for("Input.insertText") == []
    events = mock.commands_for("Input.dispatchKeyEvent")
    assert [event["type"] for event in events] == [
        "rawKeyDown",
        "char",
        "keyUp",
        "rawKeyDown",
        "char",
        "keyUp",
    ]
    assert [event.get("text") for event in events if event["type"] == "char"] == ["0", "7"]
    assert [event["code"] for event in events if event["type"] == "rawKeyDown"] == [
        "Digit0",
        "Digit7",
    ]


def test_type_text_key_events_rejects_non_ascii_before_browser_effect(mock, client):
    with pytest.raises(ValueError, match="printable ASCII"):
        inputs.type_text(client, "#otp", "é", mode="key_events")

    assert mock.commands == []


def test_type_text_key_events_maps_punctuation_to_physical_us_keys(mock, client):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.on_eval("__cdpx_prepare_text", True)

    inputs.type_text(client, "#code", "-./!_?", mode="key_events")

    downs = [
        event
        for event in mock.commands_for("Input.dispatchKeyEvent")
        if event["type"] == "rawKeyDown"
    ]
    assert [
        (event["key"], event["code"], event["windowsVirtualKeyCode"], event.get("modifiers", 0))
        for event in downs
    ] == [
        ("-", "Minus", 189, 0),
        (".", "Period", 190, 0),
        ("/", "Slash", 191, 0),
        ("!", "Digit1", 49, 8),
        ("_", "Minus", 189, 8),
        ("?", "Slash", 191, 8),
    ]
    chars = [
        event for event in mock.commands_for("Input.dispatchKeyEvent") if event["type"] == "char"
    ]
    assert [event["unmodifiedText"] for event in chars] == ["-", ".", "/", "1", "-", "/"]


@pytest.mark.parametrize(
    ("mode", "key_delay_ms", "message"),
    [
        ("key_events", 0, "printable ASCII"),
        ("insert_text", 10, "requires key_events"),
    ],
)
def test_frame_type_validates_text_and_options_before_browser_effect(
    mock, client, mode, key_delay_ms, message
):
    with pytest.raises(ValueError, match=message):
        inputs.type_text_in_frame(
            client,
            "iframe.card",
            "é" if mode == "key_events" else "secret",
            frame_origin="https://frames.test",
            mode=mode,
            key_delay_ms=key_delay_ms,
        )

    assert mock.commands == []


@pytest.mark.parametrize(
    "frame_origin",
    ["https://*.frames.test", "https://frames.test/card", "https://user@frames.test"],
)
def test_frame_type_requires_an_exact_origin_before_browser_effect(mock, client, frame_origin):
    with pytest.raises(PolicyError, match="origin|credentials"):
        inputs.type_text_in_frame(
            client,
            "iframe.card",
            "secret",
            frame_origin=frame_origin,
        )

    assert mock.commands == []


def test_frame_candidate_origins_are_all_validated_before_browser_effect(mock, client):
    with pytest.raises(PolicyError, match="concrete origin"):
        inputs.type_text_in_candidate_frame(
            client,
            (
                ("iframe.valid", "http://local-frame.test", "one"),
                ("iframe.wildcard", "https://*.frames.test", "two"),
            ),
        )

    assert mock.commands == []


def test_frame_type_timeout_stops_paced_input_before_next_character(mock, client, monkeypatch):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.script_frame("iframe.card", "https://frames.test/card")
    slept = False

    def sleep(_delay):
        nonlocal slept
        slept = True

    def remaining():
        if slept:
            raise CDPTimeout("scenario frame_type timeout")
        return 1.0

    monkeypatch.setattr(inputs.time, "sleep", sleep)

    with pytest.raises(CDPTimeout, match="frame_type timeout"):
        inputs.type_text_in_frame(
            client,
            "iframe.card",
            "12",
            frame_origin="https://frames.test",
            mode="key_events",
            key_delay_ms=250,
            remaining=remaining,
        )

    typed = [
        event["text"]
        for event in mock.commands_for("Input.dispatchKeyEvent")
        if event["type"] == "char"
    ]
    assert typed == ["1"]


def test_frame_candidate_type_rejects_zero_matches_without_input(mock, client):
    with pytest.raises(inputs.ElementNotInteractable, match="none of the declared"):
        inputs.type_text_in_candidate_frame(
            client,
            (
                ("iframe.adyen", "https://adyen.test", "one"),
                ("iframe.checkout", "https://checkout.test", "two"),
            ),
        )

    assert mock.commands_for("Input.dispatchMouseEvent") == []
    assert mock.commands_for("Input.dispatchKeyEvent") == []
    assert mock.commands_for("Input.insertText") == []


def test_frame_candidate_type_rejects_multiple_matches_without_input(mock, client):
    mock.script_frame("iframe.adyen", "https://adyen.test/card")
    mock.script_frame("iframe.checkout", "https://checkout.test/card")

    with pytest.raises(inputs.ElementNotInteractable, match="multiple declared"):
        inputs.type_text_in_candidate_frame(
            client,
            (
                ("iframe.adyen", "https://adyen.test", "one"),
                ("iframe.checkout", "https://checkout.test", "two"),
            ),
        )

    assert mock.commands_for("Input.dispatchMouseEvent") == []
    assert mock.commands_for("Input.dispatchKeyEvent") == []
    assert mock.commands_for("Input.insertText") == []


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"visible": False}, "not visible"),
        ({"enabled": False}, "disabled"),
        ({"editable": False}, "not editable"),
    ],
)
def test_type_text_refuses_invalid_target_without_input(mock, client, state, message):
    """An invisible, disabled or non-editable field blocks typing with its
    dedicated diagnostic, without any key or insertion reaching the page."""
    mock.on_eval("__cdpx_actionability", json.dumps({**ACTIONABLE, **state}))

    #: the diagnostic names the precise defect that prevents input
    with pytest.raises(inputs.ElementNotInteractable, match=message):
        inputs.type_text(client, "#blocked", "secret", clear=True)

    #: nothing was typed: no keyboard event and no text insertion
    assert mock.commands_for("Input.dispatchKeyEvent") == []
    assert mock.commands_for("Input.insertText") == []


def test_type_text_refuses_missing_target_without_input(mock, client):
    """A selector absent from the DOM fails typing with ElementNotFound —
    distinct from non-interactivity — and the keyboard stays silent."""
    mock.on_eval("__cdpx_actionability", json.dumps({**ACTIONABLE, "attached": False}))

    #: absence is distinguished from non-interactivity by the exception type
    with pytest.raises(inputs.ElementNotFound, match="selector not found"):
        inputs.type_text(client, "#missing", "secret", clear=True)

    #: no input, not even partial, escapes to the page
    assert mock.commands_for("Input.dispatchKeyEvent") == []
    assert mock.commands_for("Input.insertText") == []


def test_press_key_enter_sequence(mock, client):
    """Enter, a printing key, emits the full sequence with a char event;
    a key outside the registry is rejected before any emission."""
    inputs.press_key(client, "Enter")
    keys = mock.commands_for("Input.dispatchKeyEvent")
    #: Enter produces a character: the char event is interleaved in the sequence
    assert [k["type"] for k in keys] == ["rawKeyDown", "char", "keyUp"]
    #: a key absent from the supported registry is rejected outright
    with pytest.raises(ValueError):
        inputs.press_key(client, "F13")


def test_press_key_backspace_sequence(mock, client):
    """Backspace, a glyph-less key, only emits rawKeyDown/keyUp: no stray
    char event should pollute the field."""
    result = inputs.press_key(client, "Backspace")

    #: an editing key without a character does not generate a char event
    assert result == {"pressed": "Backspace"}
    assert [event["type"] for event in mock.commands_for("Input.dispatchKeyEvent")] == [
        "rawKeyDown",
        "keyUp",
    ]


def test_press_key_uses_independent_cleanup_budget_after_deadline(mock, client):
    cleanup: dict[str, str] = {}

    with pytest.raises(CDPTimeout, match="functional deadline"):
        inputs.press_key(
            client,
            "Tab",
            remaining=lambda: 1.0,
            after_key_down=lambda: (_ for _ in ()).throw(CDPTimeout("functional deadline")),
            cleanup_remaining=lambda: 0.5,
            cleanup_status=cleanup,
        )

    assert [event["type"] for event in mock.commands_for("Input.dispatchKeyEvent")] == [
        "rawKeyDown",
        "keyUp",
    ]
    assert cleanup["key_up"] == "completed"


def test_press_key_cleans_up_when_raw_key_down_times_out_after_effect(mock, client, monkeypatch):
    original_send = client.send
    cleanup: dict[str, str] = {}

    def timeout_after_key_down(method, params=None, timeout=None):
        result = original_send(method, params, timeout)
        if method == "Input.dispatchKeyEvent" and params["type"] == "rawKeyDown":
            raise CDPTimeout("key down response timeout")
        return result

    monkeypatch.setattr(client, "send", timeout_after_key_down)

    with pytest.raises(CDPTimeout, match="key down response timeout"):
        inputs.press_key(
            client,
            "Tab",
            remaining=lambda: 1.0,
            cleanup_remaining=lambda: 0.5,
            cleanup_status=cleanup,
        )

    assert [event["type"] for event in mock.commands_for("Input.dispatchKeyEvent")] == [
        "rawKeyDown",
        "keyUp",
    ]
    assert cleanup["key_up"] == "completed"


def test_press_key_sends_nothing_when_local_deadline_expires_before_key_down(mock, client):
    cleanup: dict[str, str] = {}

    with pytest.raises(CDPTimeout, match="deadline before key down"):
        inputs.press_key(
            client,
            "Tab",
            remaining=lambda: (_ for _ in ()).throw(CDPTimeout("deadline before key down")),
            cleanup_remaining=lambda: 0.5,
            cleanup_status=cleanup,
        )

    assert mock.commands_for("Input.dispatchKeyEvent") == []
    assert cleanup["key_up"] == "not_attempted"


@pytest.mark.parametrize(
    ("key", "types"),
    [
        ("Space", ["rawKeyDown", "char", "keyUp"]),
        ("Delete", ["rawKeyDown", "keyUp"]),
        ("Home", ["rawKeyDown", "keyUp"]),
        ("ArrowLeft", ["rawKeyDown", "keyUp"]),
        ("ArrowRight", ["rawKeyDown", "keyUp"]),
        ("PageDown", ["rawKeyDown", "keyUp"]),
    ],
)
def test_press_key_supports_common_navigation_and_editing_keys(mock, client, key, types):
    """The registry covers common navigation and editing keys, each with its
    exact sequence: the char event only appears for keys that print a
    character."""
    #: the emitted sequence matches the nature of the key (with or without a glyph)
    assert inputs.press_key(client, key) == {"pressed": key}
    assert [event["type"] for event in mock.commands_for("Input.dispatchKeyEvent")] == types


def test_press_key_normalizes_unambiguous_case_aliases(mock, client):
    result = inputs.press_key(client, "PAGEDOWN")

    assert result == {"pressed": "PageDown", "requested": "PAGEDOWN"}
    assert mock.commands_for("Input.dispatchKeyEvent")[0]["key"] == "PageDown"


# -- capture ----------------------------------------------------------------------


def test_screenshot_writes_valid_png(mock, client, tmp_path):
    """The capture writes a real PNG protected at 0600 and propagates
    full_page through to the protocol's captureBeyondViewport parameter."""
    out = tmp_path / "shot.png"
    res = capture.screenshot(client, str(out), full_page=True)
    #: the file is a real PNG, private (0600), and its size is reported
    assert out.read_bytes().startswith(b"\x89PNG")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert res["bytes"] > 0
    #: full_page does translate into captureBeyondViewport on the protocol side
    assert mock.commands_for("Page.captureScreenshot")[0]["captureBeyondViewport"] is True


def test_screenshot_selector_clips_to_the_element_box_without_scrolling(mock, client, tmp_path):
    """An element capture reads the box in document coordinates and crops
    the capture to it (plus padding), without scrolling or mutating the
    page: a visible element needs no larger capture surface."""
    out = tmp_path / "element.png"
    res = capture.screenshot(client, str(out), selector="#card", padding=4)
    params = mock.commands_for("Page.captureScreenshot")[0]
    #: the mock element is 100x50 at (10, 20); padding grows each side
    assert params["clip"] == {"x": 6.0, "y": 16.0, "width": 108.0, "height": 58.0, "scale": 1}
    assert "captureBeyondViewport" not in params
    assert res["clip"] == {"x": 6.0, "y": 16.0, "width": 108.0, "height": 58.0}
    assert res["selector"] == "#card" and res["padding"] == 4
    assert out.read_bytes().startswith(b"\x89PNG")
    #: the geometry probe is read-only: no scrollIntoView, no style write
    probe = mock.commands_for("Runtime.evaluate")[0]["expression"]
    assert "scrollIntoView" not in probe and ".style" not in probe


def test_screenshot_padding_never_reaches_before_the_document_origin(mock, client, tmp_path):
    capture.screenshot(client, str(tmp_path / "e.png"), selector="#card", padding=50)
    clip = mock.commands_for("Page.captureScreenshot")[0]["clip"]
    assert clip["x"] == 0 and clip["y"] == 0
    assert clip["width"] == 160 and clip["height"] == 120


def test_screenshot_region_outside_viewport_requests_beyond_viewport(mock, client, tmp_path):
    capture.screenshot(client, str(tmp_path / "r.png"), clip=(0, 900, 300, 200))
    params = mock.commands_for("Page.captureScreenshot")[0]
    assert params["clip"] == {"x": 0.0, "y": 900.0, "width": 300.0, "height": 200.0, "scale": 1}
    assert params["captureBeyondViewport"] is True


@pytest.mark.parametrize(
    ("geometry", "message"),
    [
        ({"viewport": {"x": 0, "y": 0, "width": 8, "height": 6}, "found": False}, "not found"),
        (
            {
                "viewport": {"x": 0, "y": 0, "width": 8, "height": 6},
                "found": True,
                "box": {"x": 1, "y": 1, "width": 0, "height": 5},
            },
            "empty box",
        ),
    ],
)
def test_screenshot_selector_fails_before_capture(mock, client, tmp_path, geometry, message):
    mock.on_eval("__cdpx_capture_geometry", json.dumps(geometry))
    with pytest.raises(capture.CaptureTargetError, match=message):
        capture.screenshot(client, str(tmp_path / "x.png"), selector="#missing")
    assert mock.commands_for("Page.captureScreenshot") == []
    assert not (tmp_path / "x.png").exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"full_page": True, "selector": "#a"},
        {"selector": "#a", "clip": (0, 0, 1, 1)},
        {"padding": 3},
        {"clip": (0, 0, 0, 10)},
        {"clip": (-1, 0, 10, 10)},
        {"selector": "#a", "padding": 513},
    ],
)
def test_screenshot_rejects_ambiguous_regions_before_cdp(mock, client, tmp_path, kwargs):
    with pytest.raises(ValueError):
        capture.screenshot(client, str(tmp_path / "x.png"), **kwargs)
    assert mock.commands_for("Page.captureScreenshot") == []


@pytest.mark.parametrize("value", ["1,2,3", "a,b,c,d", "0,0,0,5", "0,0,nan,5", "0,0,20000,5"])
def test_parse_clip_rejects_invalid_regions(value):
    with pytest.raises(ValueError):
        capture.parse_clip(value)


def test_pdf_writes_valid_signature(mock, client, tmp_path):
    """The PDF export writes a file with a valid %PDF signature and protects
    it at 0600 like any produced evidence."""
    out = tmp_path / "page.pdf"
    capture.pdf(client, str(out))
    #: real format signature and private permissions, just like the PNG
    assert out.read_bytes().startswith(b"%PDF")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_console_capture_normalizes_entries(mock, client):
    """The console capture aggregates raw events into normalized entries
    (kind/type/text/ts) and counts errors separately from the total volume."""
    mock.script_console(
        [
            {
                "type": "log",
                "args": [
                    {"type": "string", "value": "fixture-log"},
                    {"type": "number", "value": 42},
                ],
                "timestamp": 10.0,
            },
            {
                "type": "error",
                "args": [{"type": "string", "value": "fixture-error"}],
                "timestamp": 11.0,
            },
        ]
    )
    res = capture.console_capture(client, duration=0.3)
    #: the count distinguishes the total volume from errors alone
    assert res["count"] == 2 and res["errors"] == 1
    #: heterogeneous args (string + number) are flattened into a single timestamped text
    assert res["entries"][0] == {
        "kind": "console",
        "type": "log",
        "text": "fixture-log 42",
        "ts": 10.0,
    }


def test_console_follow_yields_ndjson_ready_entries(mock, client):
    """Follow mode produces entries directly serializable as NDJSON, in the
    same format as the one-shot capture."""
    mock.script_console(
        [
            {
                "type": "warn",
                "args": [{"type": "string", "value": "fixture-warn"}],
                "timestamp": 12.0,
            }
        ]
    )
    entries = list(capture.console_follow(client, max_entries=1))
    #: each entry in the stream is already an NDJSON line conforming to the contract
    assert entries == [{"kind": "console", "type": "warn", "text": "fixture-warn", "ts": 12.0}]


@pytest.mark.scenario(
    feature="state-session",
    journey="read-session",
    scenario_id="state-session.redact-sensitive-session-data",
    target="cdp-mock",
    proof_level="contract",
    proves=["Secret, Bearer, JWT and URL credentials are absent from console output."],
)
def test_console_entries_redact_credentials_tokens_and_sensitive_urls(evidence_case):
    """No secret survives in the console output: the registered secret, the
    Bearer token, JWT and URL credentials/query are all redacted, and the
    redaction declares itself in the report."""
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123"
    context = RedactionContext.from_secrets(["registered-secret"])
    events = [
        {
            "method": "Runtime.consoleAPICalled",
            "params": {
                "type": "log",
                "args": [
                    {"value": "registered-secret"},
                    {"value": "Bearer bearer-secret"},
                    {
                        "value": (
                            "https://alice:password@example.test/callback?code=secret#fragment"
                        )
                    },
                ],
                "timestamp": 1.0,
            },
        },
        {
            "method": "Runtime.exceptionThrown",
            "params": {
                "exceptionDetails": {"exception": {"description": f"failure jwt={jwt}"}},
                "timestamp": 2.0,
            },
        },
    ]

    entries = list(capture.console_entries(events, context=context))
    serialized = json.dumps(entries)

    #: neither the registered secret value, nor the Bearer token, nor the
    #: JWT, nor the URL credentials reach the serialized output
    assert "registered-secret" not in serialized
    assert "bearer-secret" not in serialized
    assert jwt not in serialized
    assert "alice" not in serialized and "password" not in serialized
    #: the URL stays readable: only the sensitive parameter is replaced by the marker
    assert "https://example.test/callback?code=***" in entries[0]["text"]
    #: the redaction declares itself in the report, proof that it actually acted
    assert context.report.redacted is True

    # Secondary evidence: the already-redacted console output, where no canary appears.
    if evidence_case is not None:
        evidence_case.attach_json("Redacted console entries (no secret)", entries)


# -- net --------------------------------------------------------------------------


@pytest.mark.scenario(
    feature="browser-capture-observability",
    journey="inspect-runtime",
    scenario_id="browser-capture-observability.collect-observability-protocol-contract",
    target="cdp-mock",
    proof_level="contract",
    proves=["The network capture summarizes total/failures/errors/bytes with masked URLs."],
)
def test_network_capture_assembles_requests(mock, client, evidence_case):
    """The network capture correlates request/response/finish by requestId,
    summarizes failures, HTTP errors and bytes, and masks credentials and
    tokens in every output URL."""
    navigation_url = "http://browser:password@s.test/network.html?token=navigation-secret#fragment"
    mock.script_network(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "request": {
                        "url": "http://alice:password@s.test/api/json?token=one&token=two#part",
                        "method": "GET",
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "response": {
                        "url": "http://alice:password@s.test/api/json?token=three#response",
                        "status": 200,
                        "mimeType": "application/json",
                    },
                },
            },
            {
                "method": "Network.loadingFinished",
                "params": {"requestId": "R1", "encodedDataLength": 123},
            },
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R2",
                    "type": "Fetch",
                    "request": {"url": "http://s.test/api/status/500", "method": "GET"},
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R2",
                    "response": {"status": 500, "mimeType": "application/json"},
                },
            },
            {
                "method": "Network.loadingFailed",
                "params": {"requestId": "R3", "errorText": "net::ERR_ABORTED"},
            },
        ]
    )
    res = net.capture(client, navigation_url, settle=0.2)
    #: the summary counts the network abort as a failure and the 500 as an application error
    assert res["summary"] == {"total": 3, "failed": 1, "errors_4xx_5xx": 1, "bytes": 123}
    #: the navigation URL loses its credentials, token value and fragment on output
    assert res["url"] == "http://s.test/network.html?token=***"
    r1 = next(r for r in res["requests"] if r["requestId"] == "R1")
    #: status and bytes come from the three events correlated by requestId
    assert r1["status"] == 200 and r1["encodedBytes"] == 123
    #: each request URL is masked independently of the navigation one
    assert r1["url"] == "http://s.test/api/json?token=***"
    #: navigation goes out with the raw URL: masking is an output artifact,
    #: not an alteration of browser behavior
    assert mock.commands_for("Page.navigate") == [{"url": navigation_url}]

    # Secondary evidence: the network summary and the already-masked URLs of
    # the net.capture contract, with no credential or token value.
    if evidence_case is not None:
        evidence_case.attach_json(
            "net.capture summary (masked URLs)",
            {
                "url": res["url"],
                "summary": res["summary"],
                "requests": [
                    {"requestId": r["requestId"], "url": r.get("url"), "status": r.get("status")}
                    for r in res["requests"]
                ],
            },
        )


def test_network_capture_masks_registered_secret_in_url_path(mock, client):
    """A registered secret is masked even when lodged in the URL path,
    including in its percent-encoded form."""
    secret = "reset-token-canary"
    navigation_url = f"http://s.test/reset/{secret}"
    mock.script_network(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "type": "Fetch",
                    "request": {
                        "url": "http://s.test/api/reset%2Dtoken%2Dcanary",
                        "method": "GET",
                    },
                },
            }
        ]
    )

    result = net.capture(
        client,
        navigation_url,
        settle=0,
        context=RedactionContext.from_secrets([secret]),
    )

    serialized = json.dumps(result)
    #: the secret value cannot be found anywhere in the output, even percent-encoded
    assert secret not in serialized and "reset%2Dtoken%2Dcanary" not in serialized
    #: URLs keep their structure, only the secret segment becomes the marker
    assert result["url"] == "http://s.test/reset/***"
    assert result["requests"][0]["url"] == "http://s.test/api/***"


# -- dev loop ---------------------------------------------------------------------


def _profiler_network_script(base_url: str, headers: dict) -> list[dict]:
    return [
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "R1",
                "response": {
                    "url": f"{base_url}/api/profiler-sim",
                    "status": 200,
                    "headers": headers,
                },
            },
        }
    ]


@pytest.mark.scenario(
    feature="dev-profiler-diff",
    journey="read-profiler",
    scenario_id="dev-profiler-diff.exercise-profiler-protocol-contract",
    target="cdp-mock",
    proof_level="contract",
    proves=["The profiler exposes a masked token and SQL metrics parsed from the db panel."],
)
def test_profiler_reads_debug_token_link_and_parses_panels(
    mock, client, fixtures_http, evidence_case
):
    """The profiler follows X-Debug-Token-Link, fetches the db panel in page
    context and extracts its SQL metrics, without ever letting the token
    appear in the output."""
    link = f"{fixtures_http.base_url}/_profiler/fixed-token"
    mock.on_eval("window.location.href", f"{fixtures_http.base_url}/api/profiler-sim")
    mock.script_network(
        _profiler_network_script(fixtures_http.base_url, {"X-Debug-Token-Link": link})
    )
    db_html = (FIXTURES / "profiler" / "db.html").read_text(encoding="utf-8")
    mock.on_eval(
        "__cdpx_profiler_panels",
        json.dumps([{"panel": "db", "status": 200, "html": db_html}]),
    )
    res = dev.profiler(client, f"{fixtures_http.base_url}/api/profiler-sim", panels=["db"])
    #: the token exists but only its presence is announced: no trace of its
    #: value either in the profiler URL or anywhere else in the output
    assert "token" not in res and res["token_present"] is True
    assert res["profiler_url"].endswith("/_profiler/***")
    assert "fixed-token" not in json.dumps(res)
    #: the reported status is that of the panel's actual fetch, not of the audited page
    assert res["profiler_status"] == 200  # actual status of the panel fetch
    #: the panel HTML is actually parsed: SQL requests and duplicates counted
    assert res["panels"]["db"]["queries"] == 6
    assert res["panels"]["db"]["duplicates"] == 4
    #: the output contract stays minimal, with no residual exploratory fields
    assert "signals" not in res and "profiler_bytes" not in res
    #: network listening was enabled in order to see the debug headers go by
    assert mock.commands_for("Network.enable") == [{}]
    # emitted protocol: a single page-context fetch, awaited promise
    (call,) = [
        item
        for item in mock.commands_for("Runtime.evaluate")
        if "__cdpx_profiler_panels" in item["expression"]
    ]
    #: the awaited browser program receives the trusted token URL as its base,
    #: probes request, then selects the advertised DB collector.
    assert call["awaitPromise"] is True
    assert f'const base = "{link}"' in call["expression"]
    assert '["db",["db","app.connection_collector"]]' in call["expression"]

    # Secondary evidence: the profiler output (masked token, parsed SQL metrics).
    if evidence_case is not None:
        evidence_case.attach_json("Profiler output (masked token, db panel)", res)


def test_profiler_prefers_redirect_response_token(mock, client, fixtures_http):
    """On a 302, the token carried by redirectResponse — the only place
    Chrome exposes it — wins over the one on the followed page, and the
    reported status is that of the redirection."""
    # Chrome does not emit responseReceived for a 302: the redirection token
    # only exists in requestWillBeSent.redirectResponse and must win over the
    # one on the followed page.
    base = fixtures_http.base_url
    mock.on_eval("window.location.href", f"{base}/scenario/profiler/baseline")
    mock.script_network(
        [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "R1",
                    "request": {"url": f"{base}/scenario/profiler/baseline"},
                    "redirectResponse": {
                        "url": f"{base}/scenario/profiler/routing-redirect",
                        "status": 302,
                        "headers": {"X-Debug-Token-Link": f"{base}/_profiler/redir-token"},
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "R1",
                    "response": {
                        "url": f"{base}/scenario/profiler/baseline",
                        "status": 200,
                        "headers": {"X-Debug-Token-Link": f"{base}/_profiler/final-token"},
                    },
                },
            },
        ]
    )
    res = dev.profiler(client, f"{base}/scenario/profiler/routing-redirect", panels=[])
    #: a token was indeed retained, and neither the redirection one nor the
    #: final page one leaks in clear text in the output
    assert "token" not in res and res["token_present"] is True
    assert res["profiler_url"].endswith("/_profiler/***")
    assert "redir-token" not in json.dumps(res)
    assert "final-token" not in json.dumps(res)
    #: the reported status is that of the intercepted redirection, not the final 200
    assert res["status"] == 302


def test_profiler_falls_back_to_debug_token(mock, client, fixtures_http):
    """Without X-Debug-Token-Link, the X-Debug-Token header is enough: the
    profiler URL is reconstructed and the header itself is masked in the
    output."""
    mock.on_eval("window.location.href", f"{fixtures_http.base_url}/api/profiler-sim")
    mock.script_network(
        _profiler_network_script(fixtures_http.base_url, {"X-Debug-Token": "fixed-token"})
    )
    res = dev.profiler(client, f"{fixtures_http.base_url}/api/profiler-sim", panels=[])
    #: presence reported without disclosing the token: URL masked, header
    #: masked, no occurrence of the value in the serialized output
    assert "token" not in res and res["token_present"] is True
    assert res["profiler_url"].endswith("/_profiler/***")
    assert res["response_headers"]["x-debug-token"] == "***"
    assert "fixed-token" not in json.dumps(res)
    # token-only probe: no panel fetch
    #: with no panel requested, no page-context fetch is even attempted
    assert res["panels"] == {} and res["profiler_status"] is None
    assert mock.commands_for("Runtime.evaluate") == []
    assert mock.commands_for("Page.getFrameTree") == [{}]


def test_profiler_rejects_requested_origin_before_navigation(mock, client):
    """An origin outside the allowlist is rejected before enabling network
    or navigating: the guard operates upstream of any protocol."""
    #: the refusal is an explicit ValueError, not a navigation aborted mid-flight
    with pytest.raises(ValueError, match="origin rejected"):
        dev.profiler(
            client,
            "https://attacker.example/report",
            panels=["db"],
            context=orchestration("http://allowed.test"),
        )

    #: proof of fail-closed: no CDP command went out to the browser
    assert mock.commands_for("Network.enable") == []
    assert mock.commands_for("Page.navigate") == []


def test_profiler_rejects_cross_origin_header_before_panel_fetch(mock, client):
    """An X-Debug-Token-Link pointing to a foreign origin is treated as
    hostile: refusal before any panel fetch."""
    url = "http://allowed.test/report"
    mock.on_eval("window.location.href", url)
    mock.script_network(
        _profiler_network_script(
            "http://allowed.test",
            {"X-Debug-Token-Link": "https://attacker.example/_profiler/stolen"},
        )
    )

    #: the header forged by the server triggers the origin refusal
    with pytest.raises(ValueError, match="origin rejected"):
        dev.profiler(client, url, panels=["db"])

    #: no panel fetch was attempted toward the foreign origin
    assert not any(
        "__cdpx_profiler_panels" in call["expression"]
        for call in mock.commands_for("Runtime.evaluate")
    )


def test_profiler_rejects_forbidden_final_url_before_panel_fetch(mock, client):
    """Even when the requested URL is allowed, a redirection to a forbidden
    origin blocks the profiler before the panel fetch: the real destination
    is what counts."""
    requested = "http://allowed.test/report"
    mock.on_eval("window.location.href", "https://attacker.example/redirected")
    mock.script_network(
        _profiler_network_script(
            "http://allowed.test",
            {"X-Debug-Token-Link": "http://allowed.test/_profiler/token"},
        )
    )

    #: it is the final URL after redirection that is judged, not the requested one
    with pytest.raises(ValueError, match="origin rejected"):
        dev.profiler(
            client,
            requested,
            panels=["db"],
            context=orchestration("http://allowed.test"),
        )

    #: no panel was fetched from the hijacked page
    assert not any(
        "__cdpx_profiler_panels" in call["expression"]
        for call in mock.commands_for("Runtime.evaluate")
    )


def test_dom_diff_runs_action_and_returns_unified_diff(mock, client):
    """dom-diff actually executes the action between two snapshots and
    returns a diff that localizes the DOM mutation."""
    before = ["<body>", '  <div#result[data-state="idle"]>']
    after = ["<body>", '  <div#result[data-state="submitted"]>', '    "OK:Léo"']
    mock.on_eval("__cdpx_dom_snapshot", json.dumps(before), json.dumps(after))
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    res = dev.dom_diff(client, ClickAction("#submit-btn"))
    #: the diff detects the mutation and exposes the changed line, usable as-is
    assert res["changed"] is True
    assert any("submitted" in line for line in res["diff"])
    #: the action was not simulated: the full mouse sequence really went out
    assert [m["type"] for m in mock.commands_for("Input.dispatchMouseEvent")] == [
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
    ]


def test_dom_diff_is_stable_across_runs_on_same_state(mock, client):
    """Two runs of dom-diff on an identical DOM state produce a strictly
    identical diff: the output is deterministic, not run-dependent."""
    before = ["<body>", '  <div#result[data-state="idle"]>']
    after = ["<body>", '  <div#result[data-state="submitted"]>', '    "OK:Léo"']
    #: the mock replays exactly the same before/after pair for each run
    mock.on_eval(
        "__cdpx_dom_snapshot",
        json.dumps(before),
        json.dumps(after),
        json.dumps(before),
        json.dumps(after),
    )
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    first = dev.dom_diff(client, ClickAction("#submit-btn"))
    second = dev.dom_diff(client, ClickAction("#submit-btn"))

    #: the diff is strictly identical from one run to the next, line by line
    assert first["diff"] == second["diff"]
    #: stability covers the whole output, not just the diff field
    assert first == second
    #: guard: the compared diff is not trivially empty
    assert first["changed"] is True
    assert first["lines"] > 0


# -- state ------------------------------------------------------------------------


def test_cookies_masked_by_default(mock, client):
    """Cookie values are masked by default; reading them in clear text
    requires the explicit show_values opt-in."""
    res = state.get_cookies(client)
    #: by default the output declares itself masked and shows only the marker
    assert res["values_masked"] is True
    assert res["cookies"][0]["value"] == "***"
    res2 = state.get_cookies(client, show_values=True)
    #: the opt-in reveals the real value: masking is not destructive
    assert res2["cookies"][0]["value"] == "secret-session-token"


def test_set_and_clear_cookies(mock, client):
    """set_cookie really writes into the browser's cookie jar and
    clear_cookies empties it via the modern Storage API."""
    state.set_cookie(client, "flag", "1", "http://127.0.0.1/")
    #: the set cookie is visible on the browser side, not merely accepted by the API
    assert any(c["name"] == "flag" for c in mock.cookies)
    res = state.clear_cookies(client)
    #: the purge announces the method used and the jar is actually empty
    assert res["method"] == "Storage.clearCookies"
    assert mock.cookies == []


def test_clear_cookies_falls_back_to_network_method(mock, client):
    """When Storage.clearCookies fails, the Network-domain fallback succeeds
    and the output announces the method actually used."""
    # Supported endpoint exposing cookie clearing through Network.
    mock.fail_on("Storage.clearCookies")
    res = state.clear_cookies(client)
    #: the output tells the truth: it is the fallback method that cleaned up
    assert res == {"cleared": True, "method": "Network.clearBrowserCookies"}
    #: the order proves the modern attempt happens first, the fallback only after
    assert [m for (_t, m, _p) in mock.commands] == [
        "Storage.clearCookies",
        "Network.clearBrowserCookies",
    ]
    #: the fallback actually emptied the jar, not just returned a status
    assert mock.cookies == []


def test_get_storage_masks_values_by_default_with_explicit_opt_in(mock, client):
    """Storage is masked by default (values replaced, values_masked flag
    raised) and only show_values=True delivers the real data."""
    secret = "storage-secret-value"
    mock.on_eval("localStorage", json.dumps({"cdpx-key": secret}))
    res = state.get_storage(client, "local")
    shown = state.get_storage(client, "local", show_values=True)

    #: the default read counts the entries but replaces every value, and the
    #: secret value is absent from the entire serialized output
    assert res == {
        "kind": "local",
        "entries": {"cdpx-key": "***"},
        "count": 1,
        "values_masked": True,
    }
    assert secret not in json.dumps(res)
    #: the opt-in returns the same keys with clear-text values, flag lowered
    assert shown == {
        "kind": "local",
        "entries": {"cdpx-key": secret},
        "count": 1,
        "values_masked": False,
    }
    #: two reads = two distinct evaluations, no implicit caching
    assert len(mock.commands_for("Runtime.evaluate")) == 2


def test_storage_rejects_unknown_kind_before_evaluation(mock, client):
    with pytest.raises(ValueError, match="unknown storage"):
        state.get_storage(client, "persistent")  # type: ignore[arg-type]

    assert mock.commands == []


# -- audit ------------------------------------------------------------------------

SEO_OK = {
    "url": "http://127.0.0.1/seo.html",
    "lang": "fr",
    "title": "SEO fixture — compliant page",
    "metas": {"description": "ok", "robots": "index,follow"},
    "canonical": "http://127.0.0.1/seo.html",
    "robots": "index,follow",
    "h1": ["Compliant unique H1"],
    "hreflang": [{"lang": "fr", "href": "/seo.html"}, {"lang": "en", "href": "/en/seo.html"}],
    "jsonld": [{"@type": "Product", "sku": "FIX-001"}],
    "images_without_alt": 0,
    "links": {"internal": 1, "external": 1, "nofollow": 1},
}

SEO_BROKEN = {
    "url": "http://127.0.0.1/seo-broken.html",
    "lang": None,
    "title": "",
    "metas": {},
    "canonical": None,
    "robots": None,
    "h1": ["First H1", "Second H1 (error)"],
    "hreflang": [],
    "jsonld": [],
    "images_without_alt": 2,
    "links": {"internal": 0, "external": 0, "nofollow": 0},
}


def test_seo_clean_page_no_findings(mock, client):
    """A compliant SEO page produces no finding — zero false positives —
    while still delivering informative data (title width, JSON-LD)."""
    mock.on_eval("__cdpx_seo", json.dumps(SEO_OK))
    res = audit.seo(client)
    #: no false positive on the compliant reference page
    assert res["findings"] == []
    #: informative metrics are still provided even with no problem detected
    assert res["title_px_estimate"] > 0
    assert res["jsonld"][0]["@type"] == "Product"


def test_seo_broken_page_findings(mock, client):
    """Every major SEO defect on the broken page produces its own named
    finding: title, description, canonical, multiple h1s and images without
    alt."""
    mock.on_eval("__cdpx_seo", json.dumps(SEO_BROKEN))
    res = audit.seo(client)
    #: each shortcoming is labeled in clear text, directly usable from the CLI
    assert "missing title" in res["findings"]
    assert "missing meta description" in res["findings"]
    assert "missing canonical" in res["findings"]
    assert "2 h1 (expected: 1)" in res["findings"]
    assert "2 image(s) without alt" in res["findings"]


def test_seo_advanced_findings(mock, client):
    """The audit detects subtle cases: duplicate h1s (case-folded
    comparison), malformed JSON-LD and incomplete Product."""
    payload = {
        **SEO_OK,
        "h1": ["Same", "Same"],
        "jsonld": [{"@type": "Product"}, {"__parse_error": "SyntaxError"}],
        "images_without_alt": 1,
    }
    mock.on_eval("__cdpx_seo", json.dumps(payload))
    res = audit.seo(client)
    #: duplicates are spotted regardless of case, and JSON-LD is judged on
    #: both its syntactic validity AND its business completeness
    assert "duplicate h1: same" in res["findings"]
    assert "invalid JSON-LD" in res["findings"]
    assert "incomplete Product JSON-LD (sku or name required)" in res["findings"]


def test_seo_accepts_top_level_jsonld_arrays_and_reports_scalars(mock, client):
    """A JSON-LD script containing a top-level array is unfolded and
    audited object by object; a scalar is reported without crashing the
    audit."""
    payload = {
        **SEO_OK,
        "jsonld": [
            [{"@type": "Product", "name": "Valid"}, {"@type": "Product"}],
            "not-an-object",
        ],
    }
    mock.on_eval("__cdpx_seo", json.dumps(payload))
    res = audit.seo(client)
    #: the incomplete object nested in the array is found, and the scalar
    #: produces a finding instead of an exception
    assert res["findings"] == [
        "incomplete Product JSON-LD (sku or name required)",
        "unsupported scalar JSON-LD",
    ]


def test_metrics(mock, client):
    """Performance domain metrics are flattened under their original name,
    numeric values intact."""
    res = audit.metrics(client)
    #: the protocol's counters pass through without conversion or renaming
    assert res["Nodes"] == 42 and res["JSHeapUsedSize"] == 1048576


# -- interception, emulation, diagnostics, recording --------------------------


def test_intercept_goto_fulfills_matching_request(mock, client):
    """A '=> 503' rule artificially fulfills the intercepted request with
    that status and logs the corresponding hit."""
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "I1",
                    "request": {"url": "http://s.test/api/payment", "method": "POST"},
                },
            }
        ]
    )
    res = interception.intercept_goto(
        client,
        "http://s.test/checkout",
        rules=["*payment* => 503"],
        allowed_origins=("http://s.test",),
    )
    #: the logged hit links the intercepted URL to the applied rule's action
    assert res["hits"] == [{"url": "http://s.test/api/payment", "action": "503"}]
    #: the request was fulfilled on the protocol side with the simulated status
    assert mock.commands_for("Fetch.fulfillRequest")[0]["responseCode"] == 503


def test_intercept_goto_blocks_and_continues(mock, client):
    """Every intercepted request gets its own decision: the rule blocks A
    while B, with no matching rule, continues by default."""
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {"requestId": "A", "request": {"url": "http://s.test/a"}},
            },
            {
                "method": "Fetch.requestPaused",
                "params": {"requestId": "B", "request": {"url": "http://s.test/b"}},
            },
        ]
    )
    res = interception.intercept_goto(
        client, "http://s.test/", rules=["*a => block"], allowed_origins=("http://s.test",)
    )
    #: the log distinguishes the targeted block from the default continuation
    assert res["hits"] == [
        {"url": "http://s.test/a", "action": "block"},
        {"url": "http://s.test/b", "action": "continue"},
    ]
    #: on the protocol side, A fails and B continues — both decisions are explicit
    assert mock.commands_for("Fetch.failRequest")[0]["requestId"] == "A"
    assert mock.commands_for("Fetch.continueRequest")[0]["requestId"] == "B"


@pytest.mark.parametrize(
    "rule",
    [
        "broken",
        "=> block",
        "* =>",
        "* => typo",
        "* => Continue",
        "* => 199",
        "* => 600",
        "* => 200.0",
    ],
)
def test_intercept_rejects_invalid_rule_before_cdp(mock, client, rule):
    """Any syntactically invalid rule (missing pattern, unknown action,
    out-of-bounds or non-integer status) is rejected before any CDP exchange
    whatsoever."""
    #: the rule grammar is validated statically, whatever the specific defect
    with pytest.raises(ValueError):
        interception.intercept_goto(
            client, "http://s.test/", rules=[rule], allowed_origins=("http://s.test",)
        )
    #: fail-closed: the browser saw nothing go through
    assert mock.commands == []


def test_intercept_prevalidates_every_rule_before_cdp(mock, client):
    """An invalid rule in second position condemns the whole batch: every
    rule is validated before the first CDP command."""
    #: a valid rule in first position is not enough to start the interception
    with pytest.raises(ValueError):
        interception.intercept_goto(
            client,
            "http://s.test/",
            rules=["*first* => continue", "*second* => typo"],
            allowed_origins=("http://s.test",),
        )
    #: no partial command: it's all or nothing
    assert mock.commands == []


@pytest.mark.parametrize(
    ("operation", "kwargs"),
    [
        (capture.console_capture, {"duration": -0.1}),
        (net.capture, {"url": "http://s.test/", "settle": -0.1}),
        (dev.profiler, {"url": "http://s.test/", "settle": -0.1}),
        (diagnostics.vitals, {"url": "http://s.test/", "settle": -0.1}),
        (
            interception.intercept_goto,
            {
                "rules": [],
                "url": "http://s.test/",
                "settle": -0.1,
                "allowed_origins": ("http://s.test",),
            },
        ),
    ],
)
def test_event_primitives_reject_negative_budgets_before_cdp(mock, client, operation, kwargs):
    with pytest.raises(ValueError):
        operation(client, **kwargs)

    assert mock.commands == []


def test_intercept_zero_timeout_is_immediate_and_uses_cdp_timeout(mock, client):
    with pytest.raises(CDPTimeout, match="interception timeout"):
        interception.intercept_goto(
            client,
            "http://s.test/",
            rules=[],
            allowed_origins=("http://s.test",),
            timeout=0,
            settle=0,
        )

    assert mock.commands == []


@pytest.mark.parametrize("status", [200, 599])
def test_intercept_accepts_status_bounds(mock, client, status):
    """Statuses at the bounds of the accepted domain (200 and 599) pass
    validation and are actually applied to the intercepted request."""
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "I1",
                    "request": {"url": "http://s.test/api/status"},
                },
            }
        ]
    )
    res = interception.intercept_goto(
        client,
        "http://s.test/",
        rules=[f"*status* => {status}"],
        allowed_origins=("http://s.test",),
        settle=0,
    )
    #: the boundary status carries through to the protocol's fulfillRequest, unrounded
    assert res["hits"] == [{"url": "http://s.test/api/status", "action": str(status)}]
    assert mock.commands_for("Fetch.fulfillRequest")[0]["responseCode"] == status


def test_intercept_accepts_explicit_continue(mock, client):
    """The explicit 'continue' action lets the intercepted request through
    while still logging it as a hit."""
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "I1",
                    "request": {"url": "http://s.test/api/continue"},
                },
            }
        ]
    )
    res = interception.intercept_goto(
        client,
        "http://s.test/",
        rules=["*continue* => continue"],
        allowed_origins=("http://s.test",),
        settle=0,
    )
    #: the hit is logged even when the rule lets the request through
    assert res["hits"] == [{"url": "http://s.test/api/continue", "action": "continue"}]
    #: the request continues on its way via continueRequest, unaltered
    assert mock.commands_for("Fetch.continueRequest") == [{"requestId": "I1"}]


@pytest.mark.parametrize(
    ("rule", "method"),
    [
        (None, "Fetch.continueRequest"),
        ("* => block", "Fetch.failRequest"),
        ("* => 503", "Fetch.fulfillRequest"),
    ],
)
def test_intercept_fetch_decisions_use_remaining_budget(mock, client, monkeypatch, rule, method):
    original_send = client.send
    observed_timeout = None

    def send(cdp_method, params=None, timeout=None):
        nonlocal observed_timeout
        if cdp_method == method:
            observed_timeout = timeout
        return original_send(cdp_method, params, timeout)

    monkeypatch.setattr(client, "send", send)
    rules = [] if rule is None else [interception.parse_intercept_rule(rule)]
    event = {
        "method": "Fetch.requestPaused",
        "params": {
            "requestId": "DECISION",
            "request": {"url": "http://s.test/api/decision"},
        },
    }

    interception._resolve_paused_request(
        client,
        rules,
        event,
        [],
        remaining=lambda: 0.75,
    )

    assert observed_timeout == 0.75


def test_intercept_forbidden_document_release_uses_remaining_budget(mock, client, monkeypatch):
    original_send = client.send
    observed_timeout = None

    def send(method, params=None, timeout=None):
        nonlocal observed_timeout
        if method == "Fetch.continueRequest":
            observed_timeout = timeout
        return original_send(method, params, timeout)

    monkeypatch.setattr(client, "send", send)
    event = {
        "method": "Fetch.requestPaused",
        "params": {
            "requestId": "FORBIDDEN-DOCUMENT",
            "frameId": "MAIN",
            "resourceType": "Document",
            "request": {"url": "https://forbidden.example/redirected"},
        },
    }

    with pytest.raises(ValueError, match="origin rejected"):
        interception._guard_main_document_origin(
            client,
            event,
            main_frame_id="MAIN",
            allowed_origins=("http://s.test",),
            remaining=lambda: 0.5,
        )

    assert observed_timeout == 0.5


def test_intercept_goto_requires_allowed_origins(mock, client):
    """The public goto route cannot skip the origin guard: allowed_origins is
    a mandatory parameter, exactly like for the click route."""
    with pytest.raises(TypeError):
        interception.intercept_goto(client, "http://s.test/", rules=["* => block"])
    #: fail-closed before any CDP traffic
    assert mock.commands == []


def test_intercept_goto_continues_forbidden_document_before_rules(mock, client):
    """An allowed URL redirecting to a forbidden origin is judged BEFORE any
    rule can affect it: the forbidden document continues untouched, no rule
    is applied to it and the command fails."""
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "FORBIDDEN-DOC",
                    "frameId": "FRAME1",
                    "resourceType": "Document",
                    "request": {"url": "https://forbidden.example/redirected"},
                },
            }
        ]
    )
    with pytest.raises(PolicyError, match="origin rejected"):
        interception.intercept_goto(
            client,
            "http://s.test/redirecting",
            rules=["* => 503"],
            allowed_origins=("http://s.test",),
        )
    #: the forbidden document was released intact — no rule reached it
    assert mock.commands_for("Fetch.continueRequest") == [{"requestId": "FORBIDDEN-DOC"}]
    assert mock.commands_for("Fetch.failRequest") == []
    assert mock.commands_for("Fetch.fulfillRequest") == []
    assert mock.commands_for("Page.navigate")


def test_intercept_hits_bounded_at_source(mock, client):
    """The primitive itself bounds recorded hits while still resolving every
    paused request: memory, step results and artifacts cannot grow with the
    wire traffic, and the totals keep the real counts."""
    total = interception.MAX_INTERCEPT_HITS + 20
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": f"R{n}",
                    "request": {"url": f"http://s.test/asset/{n}"},
                },
            }
            for n in range(total)
        ]
    )
    res = interception.intercept_goto(
        client,
        "http://s.test/",
        rules=["* => continue"],
        allowed_origins=("http://s.test",),
        settle=0,
    )
    assert len(res["hits"]) == interception.MAX_INTERCEPT_HITS
    assert res["count"] == interception.MAX_INTERCEPT_HITS
    assert res["hits_total"] == total
    assert res["hits_limit"] == interception.MAX_INTERCEPT_HITS
    assert res["hits_truncated"] is True
    #: every paused request was resolved even beyond the recording limit
    assert res["matched_count"] == total
    assert len(mock.commands_for("Fetch.continueRequest")) == total


def test_intercept_truncates_long_hit_urls(mock, client):
    """Recorded hit URLs are bounded: an extremely long URL cannot inflate
    the proof artifacts."""
    long_url = "http://s.test/path?" + "a" * 5000
    mock.script_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {"requestId": "L1", "request": {"url": long_url}},
            }
        ]
    )
    res = interception.intercept_goto(
        client,
        "http://s.test/",
        rules=["* => block"],
        allowed_origins=("http://s.test",),
        settle=0,
    )
    assert len(res["hits"]) == 1
    hit = res["hits"][0]
    assert len(hit["url"]) == interception.MAX_INTERCEPT_URL_CHARS
    assert hit["url_truncated"] is True
    assert hit["action"] == "block"


def test_intercept_click_fulfills_request_and_cleans_up(mock, client):
    """The trusted click runs between Fetch.enable and an explicit disable."""
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps({"x": 10, "y": 20, "width": 30, "height": 40}),
    )
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "CLICK1",
                    "request": {"url": "http://s.test/api/echo", "method": "DELETE"},
                },
            }
        ]
    )

    result = interception.intercept_click(
        client,
        "#request-button",
        rules=["*api/echo* => 503"],
        allowed_origins=("http://s.test",),
        settle=0.01,
    )

    assert result == {
        "action": {
            "argv": ["click", "#request-button"],
            "result": {"clicked": "#request-button", "x": 25.0, "y": 40.0},
        },
        "rules": ["*api/echo* => 503"],
        "hits": [{"url": "http://s.test/api/echo", "action": "503"}],
        "count": 1,
        "hits_total": 1,
        "hits_limit": 200,
        "hits_truncated": False,
        "matched_count": 1,
        "effective_count": 1,
        "settle": 0.01,
    }
    methods = [method for (_target, method, _params) in mock.commands]
    assert methods.index("Fetch.enable") < methods.index("Input.dispatchMouseEvent")
    assert methods.index("Input.dispatchMouseEvent") < methods.index("Fetch.fulfillRequest")
    assert methods[-1] == "Fetch.disable"


def test_intercept_click_zero_settle_drains_events_buffered_by_click(mock, client):
    """settle=0 still resolves Fetch events buffered by mouseReleased."""
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps({"x": 10, "y": 20, "width": 30, "height": 40}),
    )
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "CLICK-ZERO",
                    "request": {"url": "http://s.test/api/echo", "method": "DELETE"},
                },
            }
        ]
    )

    result = interception.intercept_click(
        client,
        "#request-button",
        rules=["*api/echo* => 503"],
        allowed_origins=("http://s.test",),
        settle=0,
    )

    assert result["effective_count"] == 1
    assert result["hits"] == [{"url": "http://s.test/api/echo", "action": "503"}]
    assert mock.commands_for("Fetch.fulfillRequest")[0]["requestId"] == "CLICK-ZERO"


def test_intercept_click_cleanup_stops_mock_fetch_events(mock, client):
    """The protocol-faithful mock stops pausing requests after Fetch.disable."""
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    paused_event = {
        "method": "Fetch.requestPaused",
        "params": {
            "requestId": "CLEANUP",
            "request": {"url": "http://s.test/api/cleanup", "method": "POST"},
        },
    }
    network_event = {
        "method": "Network.requestWillBeSent",
        "params": {"requestId": "VISIBLE-AFTER-CLEANUP"},
    }
    mock.script_click_network([paused_event, network_event])

    interception.intercept_click(
        client,
        "#request-button",
        rules=["*api* => 503"],
        allowed_origins=("http://s.test",),
        settle=0,
    )
    inputs.click(client, "#request-button")

    assert client.drain_events() == [network_event]
    assert [call["requestId"] for call in mock.commands_for("Fetch.fulfillRequest")] == ["CLEANUP"]


def test_intercept_click_zero_settle_releases_traffic_after_snapshot(mock, client):
    """settle=0 applies rules once, then continues newly buffered pauses untouched."""
    mock.on_eval(
        "__cdpx_actionability",
        json.dumps({"x": 10, "y": 20, "width": 30, "height": 40}),
    )
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "SNAPSHOT",
                    "request": {"url": "http://s.test/api/snapshot", "method": "POST"},
                },
            }
        ]
    )
    mock.script_fetch_resolution(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "AFTER-SNAPSHOT",
                    "request": {"url": "http://s.test/api/later", "method": "POST"},
                },
            }
        ]
    )

    result = interception.intercept_click(
        client,
        "#request-button",
        rules=["*api* => 503"],
        allowed_origins=("http://s.test",),
        settle=0,
    )

    assert result["hits"] == [{"url": "http://s.test/api/snapshot", "action": "503"}]
    assert result["matched_count"] == 1 and result["effective_count"] == 1
    assert [call["requestId"] for call in mock.commands_for("Fetch.fulfillRequest")] == ["SNAPSHOT"]
    assert [call["requestId"] for call in mock.commands_for("Fetch.continueRequest")] == [
        "AFTER-SNAPSHOT"
    ]
    assert mock.commands_for("Fetch.disable") == [{}]


def test_intercept_click_cleanup_releases_pause_delivered_after_disable_response(mock, client):
    """Cleanup observes a pause that races with the Fetch.disable response."""
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.script_fetch_disable(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "DISABLE-RACE",
                    "request": {"url": "http://s.test/api/later", "method": "GET"},
                },
            }
        ]
    )

    result = interception.intercept_click(
        client,
        "#request-button",
        rules=["*api* => 503"],
        allowed_origins=("http://s.test",),
        settle=0,
    )

    assert result["matched_count"] == 0 and result["effective_count"] == 0
    methods = [method for (_target, method, _params) in mock.commands]
    assert methods.index("Fetch.disable") < methods.index("Fetch.continueRequest")
    assert mock.commands_for("Fetch.continueRequest") == [{"requestId": "DISABLE-RACE"}]
    assert mock.commands_for("Fetch.enable") == [
        {"patterns": [{"urlPattern": "*"}]},
        {"patterns": [{"urlPattern": "*"}]},
    ]
    assert mock.commands_for("Fetch.disable") == [{}, {}]


def test_intercept_click_poll_is_capped_by_remaining_quiet_period():
    """A short settle never inherits the collector's 250 ms polling cap."""

    class QuietClient:
        def __init__(self):
            self.timeouts: list[float] = []

        def drain_events(self):
            return []

        def next_event(self, timeout):
            self.timeouts.append(timeout)
            time.sleep(timeout)
            raise CDPTimeout("quiet")

    quiet_client = QuietClient()
    interception._collect_until_quiet(
        cast(CDPClient, quiet_client),
        [],
        [],
        settle=0.01,
        remaining=lambda: 1.0,
        wait_for_load=False,
    )

    assert quiet_client.timeouts
    assert max(quiet_client.timeouts) <= 0.01


def test_intercept_click_no_matching_rule_is_explicit_success(mock, client):
    """Unmatched traffic continues while the result records a zero match count."""
    mock.on_eval("__cdpx_actionability", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "CLICK2",
                    "request": {"url": "http://s.test/api/other"},
                },
            }
        ]
    )

    result = interception.intercept_click(
        client,
        "#request-button",
        rules=["*api/echo* => 503"],
        allowed_origins=("http://s.test",),
        settle=0.01,
    )

    assert result["hits"] == [{"url": "http://s.test/api/other", "action": "continue"}]
    assert result["matched_count"] == 0 and result["effective_count"] == 0
    assert mock.commands_for("Fetch.continueRequest") == [{"requestId": "CLICK2"}]
    assert mock.commands_for("Fetch.disable") == [{}]


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"attached": False}, "selector not found"),
        ({"attached": True, "visible": False}, "element not visible"),
    ],
)
def test_intercept_click_action_errors_still_disable_fetch(mock, client, state, message):
    mock.on_eval("__cdpx_actionability", json.dumps(state))

    with pytest.raises(inputs.ElementNotFound, match=message):
        interception.intercept_click(
            client,
            "#missing",
            rules=["* => block"],
            allowed_origins=("http://s.test",),
            settle=0.01,
        )

    assert mock.commands_for("Input.dispatchMouseEvent") == []
    assert mock.commands_for("Fetch.disable") == [{}]


def test_intercept_click_action_timeout_still_disables_fetch(mock, client, monkeypatch):
    def exhausted_click(_client, selector, button="left", *, remaining=None):
        del selector, button
        assert remaining is not None
        raise CDPTimeout("interception timeout during click")

    monkeypatch.setattr(inputs, "click", exhausted_click)

    with pytest.raises(CDPTimeout, match="interception timeout"):
        interception.intercept_click(
            client,
            "#slow",
            rules=["* => block"],
            allowed_origins=("http://s.test",),
            # Leave setup headroom under loaded CI; the mocked click is the
            # deterministic timeout boundary exercised by this test.
            timeout=1.0,
            settle=0.01,
        )

    assert mock.commands_for("Fetch.disable") == [{}]


def test_intercept_fetch_decision_timeout_still_uses_separate_cleanup_budget(
    mock, client, monkeypatch
):
    mock.on_eval("__cdpx_actionability", json.dumps(ACTIONABLE))
    mock.script_click_network(
        [
            {
                "method": "Fetch.requestPaused",
                "params": {
                    "requestId": "SLOW-DECISION",
                    "request": {"url": "http://s.test/api/slow"},
                },
            }
        ]
    )
    original_send = client.send
    observed_timeouts: dict[str, float | None] = {}

    def send(method, params=None, timeout=None):
        if method == "Fetch.failRequest":
            observed_timeouts[method] = timeout
            raise CDPTimeout("response to Fetch.failRequest")
        if method == "Fetch.disable":
            observed_timeouts[method] = timeout
        return original_send(method, params, timeout)

    monkeypatch.setattr(client, "send", send)

    with pytest.raises(CDPTimeout, match=r"Fetch\.failRequest"):
        interception.intercept_click(
            client,
            "#request-button",
            rules=["*slow* => block"],
            allowed_origins=("http://s.test",),
            timeout=1.0,
            settle=0,
        )

    assert observed_timeouts["Fetch.failRequest"] is not None
    assert 0 < cast(float, observed_timeouts["Fetch.failRequest"]) <= 1.0
    assert observed_timeouts["Fetch.disable"] is not None
    assert 0 < cast(float, observed_timeouts["Fetch.disable"]) <= 2.0
    assert mock.commands_for("Fetch.disable") == [{}]


def test_intercept_click_cleanup_failure_is_an_execution_error(mock, client):
    mock.on_eval("__cdpx_actionability", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    mock.fail_on("Fetch.disable")

    with pytest.raises(CDPError, match=r"Fetch\.disable"):
        interception.intercept_click(
            client,
            "#request-button",
            rules=["*api/echo* => 503"],
            allowed_origins=("http://s.test",),
            settle=0.01,
        )

    assert mock.commands_for("Fetch.disable") == [{}]


def test_emulate_mobile_and_reset(mock, client):
    """Mobile emulation applies the device override, and the reset restores
    every dimension, including the UA, via the complete protocol sequence."""
    #: the mobile profile is applied with the matching device flag
    assert emulation.emulate(client, "mobile")["applied"] is True
    assert mock.commands_for("Emulation.setDeviceMetricsOverride")[0]["mobile"] is True
    mock.commands.clear()
    assert emulation.emulate(client, reset=True)["reset"] is True
    # Full reset sequence. setUserAgentOverride "" restores the default UA
    # and clearDeviceMetricsOverride lifts the device override.
    #: the reset sequence covers device, UA, network and CPU — nothing is forgotten
    assert [m for (_t, m, _p) in mock.commands] == [
        "Emulation.clearDeviceMetricsOverride",
        "Emulation.setUserAgentOverride",
        "Network.emulateNetworkConditions",
        "Emulation.setCPUThrottlingRate",
    ]
    #: empty UA = back to Chrome's default UA; rate 1 = CPU unthrottled
    assert mock.commands_for("Emulation.setUserAgentOverride")[0] == {"userAgent": ""}
    assert mock.commands_for("Emulation.setCPUThrottlingRate")[0] == {"rate": 1}


def vitals_snapshot(metric_updates: dict | None = None, **overrides) -> dict:
    """A valid isolated-world collector snapshot for scripted reads.

    The mock mirrors real Chrome's `returnByValue`: the object comes back
    as a plain Python dict, not as a JSON string.
    """
    snapshot = {
        "schema": "cdpx.vitals/v3",
        "collector_version": 3,
        "document_observed": True,
        "arm_scope": "capture-time",
        "supported": {"lcp": True, "layout_shift": True, "event_timing": True},
        "errors": [],
        "dropped_entries": 0,
        "interaction_entry_count": 0,
        "metrics": {
            "lcp": 12,
            "cls": 0.1,
            "raw_sum": 0.15,
            "inp": 0,
            "total_entries": 2,
            "ignored_recent_input": 0,
            "winning_window": {
                "value": 0.1,
                "start_time": 1200,
                "end_time": 1800,
                "duration": 600,
                "entry_count": 1,
                "entries": [
                    {
                        "value": 0.1,
                        "start_time": 1200,
                        "duration": 0,
                        "had_recent_input": False,
                        "sources": [
                            {
                                "node": {
                                    "tag": "main",
                                    "id": "content",
                                    "classes": ["ready"],
                                    "selector": "#content",
                                },
                                "previous_rect": {
                                    "x": 0,
                                    "y": 100,
                                    "width": 800,
                                    "height": 200,
                                },
                                "current_rect": {
                                    "x": 0,
                                    "y": 200,
                                    "width": 800,
                                    "height": 200,
                                },
                            }
                        ],
                        "source_count": 1,
                        "sources_truncated": False,
                    }
                ],
                "entries_truncated": False,
            },
        },
        "context": {
            "navigation_type": "navigate",
            "document_url": "http://s.test/vitals.html",
            "time_origin": 1730000000000,
            "viewport": {"width": 1440, "height": 900, "dpr": 1},
        },
    }
    if metric_updates is not None:
        snapshot["metrics"].update(metric_updates)
    # A partial `metrics` override merges into the valid defaults (and a
    # partial winning window/entry merges into the valid default one), so
    # each tampering case fails on ITS targeted validation instead of an
    # incidental missing-field error; `metrics: None` stays a full
    # replacement (metrics block missing).
    overrides = dict(overrides)
    if isinstance(overrides.get("metrics"), dict):
        metrics = overrides.pop("metrics")
        absent = object()
        window = metrics.pop("winning_window", absent)
        snapshot["metrics"].update(metrics)
        default_window = snapshot["metrics"]["winning_window"]
        if window is absent:
            pass
        elif window is None:
            snapshot["metrics"]["winning_window"] = None
        elif isinstance(window, dict):
            entries = window.pop("entries", None)
            default_window.update(window)
            if isinstance(entries, list):
                default_entries = default_window["entries"]
                default_window["entries"] = [
                    {**default_entries[min(i, len(default_entries) - 1)], **entry}
                    if isinstance(entry, dict)
                    else entry
                    for i, entry in enumerate(entries)
                ]
    snapshot.update(overrides)
    return snapshot


def test_vitals_arms_isolated_world_and_reads_values(mock, client):
    """vitals arms the collector inside a CDP isolated world BEFORE the
    requested interaction, then reads the vitals snapshot from that world;
    the result carries the collector status, the interaction record and the
    document binding."""
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot())
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    res = diagnostics.vitals(client, "http://s.test/vitals.html", click_selector="#inp-button")
    #: the reported metrics really come from the collector armed in the page
    assert res["status"] == "measured"
    assert res["schema"] == "cdpx.vitals/v3"
    assert res["metrics"]["lcp"] == {"status": "measured", "value": 12}
    assert res["metrics"]["cls"]["value"] == 0.1
    assert res["metrics"]["cls"]["raw_sum"] == 0.15
    assert res["metrics"]["cls"]["value"] != res["metrics"]["cls"]["raw_sum"]
    assert res["metrics"]["cls"]["winning_window"]["entries"][0]["sources"][0] == {
        "node": {
            "tag": "main",
            "id": "content",
            "classes": ["ready"],
            "selector": "#content",
        },
        "previous_rect": {"x": 0, "y": 100, "width": 800, "height": 200},
        "current_rect": {"x": 0, "y": 200, "width": 800, "height": 200},
    }
    assert res["metrics"]["inp"] == {"status": "measured", "value": 0}
    #: the collector status distinguishes a real measurement from a failure
    assert res["collector"] == {
        "document_observed": True,
        "scope": "isolated-world/main-frame",
        "arm_scope": "capture-time",
        "supported": {"lcp": True, "layout_shift": True, "event_timing": True},
        "dropped_entries": 0,
        "errors": [],
    }
    #: the interaction record distinguishes a click that produced no entry
    #: from a capture that never observed the interaction
    assert res["interaction"] == {"requested": True, "observed": False, "entry_count": 0}
    #: the proof is bound to the real document and measurement conditions
    assert res["url"] == "http://s.test/vitals.html"
    assert res["document"]["requested_url"] == "http://s.test/vitals.html"
    assert res["document"]["document_url"] == "http://s.test/vitals.html"
    assert res["document"]["time_origin"] == 1730000000000
    assert res["document"]["navigation_source"] == "goto"
    assert res["document"]["navigation_step"] is None
    assert res["document"]["navigation_type"] == "navigate"
    assert res["document"]["frame_scope"] == "main-frame"
    assert res["document"]["viewport"] == {"width": 1440, "height": 900, "dpr": 1.0}
    assert res["captured_at"].endswith("Z")
    assert res["browser_version"] == "Chrome/126.0.0.0"
    #: the collector lives in an isolated world created for the main frame
    assert mock.commands_for("Page.createIsolatedWorld") == [
        {"frameId": "FRAME1", "worldName": "cdpx-vitals"}
    ]
    snapshot_evals = [
        params
        for (_target, method, params) in mock.commands
        if method == "Runtime.evaluate" and "__cdpxVitalsRead()" in params.get("expression", "")
    ]
    assert len(snapshot_evals) == 1
    assert snapshot_evals[0]["contextId"] == 1
    #: the world is armed BEFORE the interaction so the Event Timing observer
    #: is live when the click happens
    world_index = next(
        index
        for index, (_target, method, _params) in enumerate(mock.commands)
        if method == "Page.createIsolatedWorld"
    )
    click_index = next(
        index
        for index, (_target, method, _params) in enumerate(mock.commands)
        if method == "Input.dispatchMouseEvent"
    )
    assert world_index < click_index
    #: nothing is registered for future documents on this standalone path
    assert mock.commands_for("Page.addScriptToEvaluateOnNewDocument") == []
    #: the INP click did happen
    assert mock.commands_for("Input.dispatchMouseEvent")


def test_vitals_collector_uses_official_session_windows(mock, client):
    """The armed collector starts a new CLS window after a one-second gap
    or five seconds from the first entry, while retaining a separate raw sum."""
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot(
            {
                "lcp": 0,
                "cls": 0.25,
                "raw_sum": 0.35,
                "total_entries": 3,
                "ignored_recent_input": 1,
                "winning_window": {
                    "value": 0.25,
                    "start_time": 6200,
                    "end_time": 6400,
                    "duration": 200,
                    "entry_count": 2,
                    "entries": [
                        {
                            "value": 0.1,
                            "start_time": 6200,
                            "duration": 0,
                            "had_recent_input": False,
                            "sources": [],
                            "source_count": 0,
                            "sources_truncated": False,
                        },
                        {
                            "value": 0.15,
                            "start_time": 6400,
                            "duration": 0,
                            "had_recent_input": False,
                            "sources": [],
                            "source_count": 0,
                            "sources_truncated": False,
                        },
                    ],
                    "entries_truncated": False,
                },
            }
        ),
    )

    result = diagnostics.vitals(client, "http://s.test/vitals.html")

    source = next(
        params["expression"]
        for (_target, method, params) in mock.commands
        if method == "Runtime.evaluate" and "reduceLayoutShift" in params.get("expression", "")
    )
    assert "start - current.last_time < 1000" in source
    assert "start - current.start_time < 5000" in source
    assert "raw_sum" in source
    assert result["metrics"]["cls"]["value"] == 0.25
    assert result["metrics"]["cls"]["raw_sum"] == 0.35
    assert result["metrics"]["cls"]["winning_window"]["entry_count"] == 2


def test_vitals_click_accepts_explicit_default_port_in_current_origin(mock, client):
    """Characterization of the vitals click's canonical origin guard: a
    current URL carrying an explicit default port (:80) is accepted against
    http://*.test — a deliberate divergence from the old fnmatch matcher,
    which used to refuse it, now pinned."""
    mock.on_eval("window.location.href", "http://s.test:80/vitals.html")
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot({"lcp": 5, "cls": 0.0, "inp": 1, "raw_sum": 0.0, "winning_window": None}),
    )
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    res = diagnostics.vitals(
        client,
        "http://s.test/vitals.html",
        click_selector="#go",
        origins="http://*.test",
    )
    #: the policy's canonical matcher normalizes the default port: click allowed
    assert mock.commands_for("Input.dispatchMouseEvent")
    assert res["metrics"]["inp"]["value"] == 1


def test_profiler_fails_fast_on_navigation_error(mock, client, monkeypatch):
    """Characterization of the profiler's fail-fast behavior: an errorText
    from Page.navigate fails immediately, without waiting for loadEventFired
    until the timeout as the old behavior used to — a deliberate divergence,
    pinned here."""
    real_send = client.send

    def send(method, params=None, **kwargs):
        if method == "Page.navigate":
            return {"frameId": "F1", "errorText": "ERR_CONNECTION_REFUSED"}
        return real_send(method, params, **kwargs)

    monkeypatch.setattr(client, "send", send)
    with pytest.raises(nav.NavigationError, match="ERR_CONNECTION_REFUSED"):
        dev.profiler(client, "http://s.test/page")
    #: the failure precedes any reading of the page: no JS evaluation emitted
    assert mock.commands_for("Runtime.evaluate") == []


def test_vitals_rechecks_redirected_origin_before_click(mock, client):
    """Even after an allowed navigation, a redirection outside the permitted
    origins blocks the INP click: the mutation is re-judged against the real
    URL, and the redirected document is never touched by the collector."""
    mock.on_eval("window.location.href", "https://prod.example/redirected")
    #: the mutation is refused based on the real destination, not the requested URL
    with pytest.raises(PolicyError, match="origin rejected"):
        diagnostics.vitals(
            client,
            "http://allowed.test/vitals.html",
            click_selector="#go",
            origins="http://*.test",
        )
    #: no click was emitted toward the hijacked page
    assert mock.commands_for("Input.dispatchMouseEvent") == []
    #: no isolated world was created and no collector snapshot was read on
    #: the forbidden document: the refusal precedes any measurement
    assert mock.commands_for("Page.createIsolatedWorld") == []
    assert not any(
        "__cdpxVitalsRead()" in params.get("expression", "")
        for (_target, method, params) in mock.commands
        if method == "Runtime.evaluate"
    )


def test_vitals_fails_loudly_when_collector_cannot_be_read(mock, client):
    """A collector that cannot produce its snapshot fails the capture
    instead of degrading into a silent zero report."""
    mock.on_eval(
        "__cdpxVitalsRead()",
        {"raw": {"exceptionDetails": {"text": "ReferenceError: __cdpxVitalsRead is not defined"}}},
    )
    with pytest.raises(js.JSException, match="ReferenceError"):
        diagnostics.collect_vitals(client, settle=0)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"schema": "cdpx.vitals/v1"}, "schema mismatch"),
        ({"collector_version": 1}, "version mismatch"),
        ({"document_observed": False}, "did not observe"),
        ({"metrics": None}, "metrics block missing"),
        ({"metrics": {"cls": -0.1}}, "cls: outside physical bounds"),
        ({"metrics": {"raw_sum": float("nan")}}, "finite"),
        ({"metrics": {"cls": 0.5, "raw_sum": 0.1}}, "incoherent"),
        ({"metrics": {"total_entries": -3}}, "non-negative"),
        (
            {
                "metrics": {
                    "cls": 0.1,
                    "raw_sum": 0.1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 10,
                        "entry_count": 0,
                        "entries": [{"value": 0.1}],
                        "entries_truncated": False,
                    },
                }
            },
            "entry_count below retained entries",
        ),
        (
            {
                "metrics": {
                    "cls": 0.1,
                    "raw_sum": 0.1,
                    "total_entries": 1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 10,
                        "entry_count": 5,
                        "entries": [],
                        "entries_truncated": False,
                    },
                }
            },
            "entry_count above total_entries",
        ),
        (
            {"metrics": {"cls": 0.1, "raw_sum": 0.1, "total_entries": 1, "winning_window": None}},
            "without a winning window",
        ),
        (
            {
                "metrics": {
                    "cls": 0.2,
                    "raw_sum": 0.2,
                    "total_entries": 1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 10,
                        "entry_count": 1,
                        "entries": [{"value": 0.1, "had_recent_input": False}],
                        "entries_truncated": False,
                    },
                }
            },
            "winning_window.value differs from cls",
        ),
        (
            {
                "metrics": {
                    "cls": 0.1,
                    "raw_sum": 0.1,
                    "total_entries": 1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 4,
                        "entry_count": 1,
                        "entries": [{"value": 0.1, "had_recent_input": False}],
                        "entries_truncated": False,
                    },
                }
            },
            "duration differs from end_time - start_time",
        ),
        (
            {
                "metrics": {
                    "cls": 0.1,
                    "raw_sum": 0.1,
                    "total_entries": 1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 10,
                        "entry_count": 1,
                        "entries": [{"value": 0.1, "had_recent_input": True}],
                        "entries_truncated": False,
                    },
                }
            },
            "retains an entry with had_recent_input",
        ),
        (
            {
                "metrics": {
                    "cls": 0.1,
                    "raw_sum": 0.1,
                    "total_entries": 1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 10,
                        "entry_count": 1,
                        "entries": [{"value": 0.05, "had_recent_input": False}],
                        "entries_truncated": False,
                    },
                }
            },
            "sum of its retained entries",
        ),
        (
            {"metrics": {"cls": 0.0, "raw_sum": 0.1, "total_entries": 0, "winning_window": None}},
            "raw_sum above zero without eligible entries",
        ),
        (
            {
                "metrics": {
                    "cls": 0.1,
                    "raw_sum": 0.1,
                    "total_entries": 1,
                    "winning_window": {
                        "value": 0.1,
                        "start_time": 0,
                        "end_time": 10,
                        "duration": 10,
                        "entry_count": 1,
                        "entries": [
                            {
                                "value": 0.1,
                                "had_recent_input": False,
                                "sources": [
                                    {
                                        "node": {
                                            "tag": 12,
                                            "id": "i",
                                            "classes": [],
                                            "selector": "#i",
                                        }
                                    }
                                ],
                                "source_count": 1,
                            }
                        ],
                        "entries_truncated": False,
                    },
                }
            },
            "entries.sources.node.tag: string required",
        ),
        ({"errors": "nope"}, "errors block: list required"),
        ({"dropped_entries": -1}, "dropped_entries: non-negative integer required"),
        ({"arm_scope": "whenever"}, "arm_scope: document-start or capture-time required"),
        (
            {"context": {"navigation_type": "navigate", "viewport": {"width": 1, "height": 1}}},
            "document binding missing from collector snapshot",
        ),
        (
            {"context": {"document_url": "http://s.test/", "time_origin": "yesterday"}},
            "time_origin: finite number required",
        ),
    ],
)
def test_vitals_refuses_tampered_or_incoherent_snapshots(mock, client, overrides, reason):
    """Snapshots with a missing marker, negative, non-finite, over-bound or
    incoherent values are refused: the result is unavailable with a reason,
    never a plausible-looking zero."""
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot(**overrides))
    res = diagnostics.collect_vitals(client, settle=0)
    assert res["status"] == "unavailable"
    assert res["metrics"] is None
    assert reason in res["unavailable_reason"], res["unavailable_reason"]
    assert res["collector"]["errors"]


def test_vitals_bounds_entries_sources_and_strings(mock, client):
    """Entry, source, class and string limits are enforced by the
    normalization with coherent truncation metadata."""
    oversized_entry = {
        "value": 0.01,
        "start_time": 100.0,
        "duration": 0.0,
        "had_recent_input": False,
        "sources": [
            {
                "node": {
                    "tag": "div",
                    "id": "i" * 200,
                    "classes": [f"c{n}" for n in range(8)],
                    "selector": "#" + "s" * 400,
                },
                "previous_rect": {"x": 0, "y": 0, "width": 10, "height": 10},
                "current_rect": {"x": 0, "y": 5, "width": 10, "height": 10},
            }
            for _ in range(8)
        ],
        "source_count": 8,
        "sources_truncated": True,
    }
    winning = {
        "value": 0.6,
        "start_time": 100.0,
        "end_time": 200.0,
        "duration": 100.0,
        "entry_count": 60,
        "entries": [dict(oversized_entry, start_time=100.0 + n) for n in range(60)],
        "entries_truncated": True,
    }
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot(
            {"cls": 0.6, "raw_sum": 0.9, "total_entries": 60, "winning_window": winning}
        ),
    )
    res = diagnostics.collect_vitals(client, settle=0)
    window = res["metrics"]["cls"]["winning_window"]
    assert window["entry_count"] == 60
    assert len(window["entries"]) == diagnostics.MAX_CLS_ENTRIES
    assert window["entries_truncated"] is True
    first = window["entries"][0]
    assert len(first["sources"]) == diagnostics.MAX_CLS_SOURCES_PER_ENTRY
    assert first["source_count"] == 8 and first["sources_truncated"] is True
    node = first["sources"][0]["node"]
    assert len(node["id"]) == 120
    assert len(node["selector"]) == 240
    assert node["classes"] == [f"c{n}" for n in range(diagnostics.MAX_CLS_CLASSES_PER_NODE)]


def test_vitals_settle_keeps_passive_events_buffered(mock, client):
    """A vitals capture must not consume console/network events owed to the
    passive collectors: the settle wait buffers without draining."""
    mock.script_console([{"type": "error", "args": [{"value": "boom"}], "timestamp": 1.0}])
    client.send("Runtime.enable")
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot())
    diagnostics.collect_vitals(client, settle=0.2)
    #: the console event was buffered by the settle wait, not consumed
    assert any(ev["method"] == "Runtime.consoleAPICalled" for ev in client.events)
    #: a second capture leaves it intact as well
    diagnostics.collect_vitals(client, settle=0.1)
    assert any(ev["method"] == "Runtime.consoleAPICalled" for ev in client.events)


def test_vitals_reuses_isolated_world_across_captures(mock, client):
    """Successive captures reuse the same isolated world: one collector, no
    duplicated observers, and nothing registered for future documents."""
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot())
    handle = diagnostics.install_vitals_observer(client)
    diagnostics.collect_vitals(client, settle=0, handle=handle)
    diagnostics.collect_vitals(client, settle=0, handle=handle)
    assert len(mock.commands_for("Page.createIsolatedWorld")) == 1
    snapshot_calls = [
        params
        for (_target, method, params) in mock.commands
        if method == "Runtime.evaluate" and "__cdpxVitalsRead()" in params.get("expression", "")
    ]
    assert len(snapshot_calls) == 2
    #: no new-document script: no instrumentation can leak into navigations
    assert mock.commands_for("Page.addScriptToEvaluateOnNewDocument") == []
    #: without a handle, each capture arms its own world
    diagnostics.collect_vitals(client, settle=0)
    assert len(mock.commands_for("Page.createIsolatedWorld")) == 2


def test_vitals_rearms_after_context_loss(mock, client, monkeypatch):
    """A navigation destroys the previous execution context: the next
    capture re-arms the collector transparently and still measures."""
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot())
    handle = diagnostics.install_vitals_observer(client)
    real_send = client.send
    reads = {"n": 0}

    def send(method, params=None, **kwargs):
        if method == "Runtime.evaluate" and "__cdpxVitalsRead()" in (params or {}).get(
            "expression", ""
        ):
            reads["n"] += 1
            if reads["n"] == 1:
                raise CDPError(-32000, "Cannot find context with specified id")
        return real_send(method, params, **kwargs)

    monkeypatch.setattr(client, "send", send)
    res = diagnostics.collect_vitals(client, settle=0, handle=handle)
    assert res["status"] == "measured"
    assert len(mock.commands_for("Page.createIsolatedWorld")) == 2


def test_vitals_refuses_forbidden_redirect_before_any_collector_read(mock, client):
    """An allowed URL that HTTP-redirects to a forbidden origin is refused
    immediately after the navigation: no isolated world is created and no
    collector snapshot is read on the forbidden document."""
    mock.on_eval("window.location.href", "https://prod.example/redirected")
    with pytest.raises(PolicyError, match="origin rejected"):
        diagnostics.vitals(client, "http://allowed.test/vitals.html", origins="http://*.test")
    assert mock.commands_for("Page.createIsolatedWorld") == []
    assert not any(
        "__cdpxVitalsRead()" in params.get("expression", "")
        for (_target, method, params) in mock.commands
        if method == "Runtime.evaluate"
    )


def test_vitals_refuses_forbidden_click_destination_before_collector_read(mock, client):
    """A click that leads to a forbidden origin is judged right after the
    interaction: the collector armed on the allowed document is never read
    on the hijacked document."""
    mock.on_eval(
        "window.location.href", "http://allowed.test/vitals.html", "https://prod.example/hijacked"
    )
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    with pytest.raises(PolicyError, match="origin rejected"):
        diagnostics.vitals(
            client,
            "http://allowed.test/vitals.html",
            click_selector="#go",
            origins="http://*.test",
        )
    #: the click happened, but the hijacked document was never read
    assert mock.commands_for("Input.dispatchMouseEvent")
    assert not any(
        "__cdpxVitalsRead()" in params.get("expression", "")
        for (_target, method, params) in mock.commands
        if method == "Runtime.evaluate"
    )


def test_vitals_reports_partial_when_the_browser_announces_dropped_entries(mock, client):
    """A browser that abandoned buffered entries degrades the report to
    'partial' instead of presenting a truncated history as a full measure."""
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot({"cls": 0.1, "raw_sum": 0.1}, dropped_entries=7),
    )
    res = diagnostics.collect_vitals(client, settle=0)
    assert res["status"] == "partial"
    assert res["partial_reasons"]
    assert "7" in res["partial_reasons"][0]
    assert res["metrics"]["cls"]["value"] == 0.1
    assert res["collector"]["dropped_entries"] == 7


def test_vitals_marks_unsupported_entry_types_instead_of_silent_zeros(mock, client):
    """An entry type the browser does not implement is reported as
    'unsupported' with a null value, never as a measured zero, and its
    absence does not invalidate the correctly measured CLS."""
    mock.on_eval(
        "__cdpxVitalsRead()",
        vitals_snapshot(
            {"inp": 0, "lcp": 0},
            supported={"lcp": False, "layout_shift": True, "event_timing": False},
        ),
    )
    res = diagnostics.collect_vitals(client, settle=0)
    assert res["status"] == "measured"
    assert res["metrics"]["lcp"] == {"status": "unsupported", "value": None}
    assert res["metrics"]["inp"] == {"status": "unsupported", "value": None}
    assert res["metrics"]["cls"] == {
        "status": "measured",
        "value": 0.1,
        "raw_sum": 0.15,
        "total_entries": 2,
        "ignored_recent_input": 0,
        "winning_window": res["metrics"]["cls"]["winning_window"],
    }
    assert res["collector"]["supported"] == {
        "lcp": False,
        "layout_shift": True,
        "event_timing": False,
    }


def test_vitals_registers_and_releases_the_new_document_collector(mock, client):
    """Journey arming registers the collector for future documents and the
    release removes the registration: no instrumentation survives the run."""
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot(arm_scope="document-start"))
    handle = diagnostics.install_vitals_observer(client, for_future_documents=True)
    assert handle["script_id"] == "SCRIPT-1"
    assert mock.commands_for("Page.addScriptToEvaluateOnNewDocument") == [
        {"source": diagnostics.VITALS_COLLECTOR_SOURCE, "worldName": "cdpx-vitals"}
    ]
    res = diagnostics.collect_vitals(client, settle=0, handle=handle)
    assert res["collector"]["arm_scope"] == "document-start"
    diagnostics.release_vitals_collector(client, handle)
    assert mock.commands_for("Page.removeScriptToEvaluateOnNewDocument") == [
        {"identifier": "SCRIPT-1"}
    ]
    assert handle == {}
    #: releasing twice is a no-op
    diagnostics.release_vitals_collector(client, handle)
    assert len(mock.commands_for("Page.removeScriptToEvaluateOnNewDocument")) == 1


def test_vitals_threads_the_global_timeout_budget(mock, client, monkeypatch):
    """--timeout is the budget of the whole vitals command: every CDP call
    after the navigation carries an explicit remaining-time timeout."""
    mock.on_eval("__cdpxVitalsRead()", vitals_snapshot())
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    calls: list[tuple[str, dict, float | None]] = []
    real_send = client.send

    def send(method, params=None, timeout=None):
        calls.append((method, params or {}, timeout))
        return real_send(method, params, timeout=timeout)

    monkeypatch.setattr(client, "send", send)
    diagnostics.vitals(client, "http://s.test/vitals.html", timeout=5, click_selector="#inp-button")
    for method in ("Browser.getVersion", "Page.getFrameTree", "Page.createIsolatedWorld"):
        budgets = [timeout for name, _p, timeout in calls if name == method]
        assert budgets and all(timeout is not None for timeout in budgets), method
    collector_evals = [
        timeout
        for name, params, timeout in calls
        if name == "Runtime.evaluate" and "__cdpx" in params.get("expression", "")
    ]
    #: the collector install and the snapshot read are budget-bound too
    assert collector_evals and all(timeout is not None for timeout in collector_evals)


def test_a11y_compacts_ax_tree(mock, client):
    """The accessibility tree is compacted into a flat list of nodes that
    keep their role usable for the audit."""
    res = diagnostics.a11y(client)
    #: compaction preserves the node count and their meaningful roles
    assert res["count"] == 2
    assert res["nodes"][1]["role"] == "button"


def test_coverage_aggregates_files(mock, client):
    """Coverage aggregates JS and CSS per file under a stable contract; with
    no measurable data, the percentage is None rather than a false zero."""
    res = diagnostics.coverage(client, "http://s.test/")
    #: the per-file contract is complete and the indeterminate stays None, not 0
    assert res["files"][0] == {
        "url": "http://fixture/app.js",
        "functions": 1,
        "used_ranges": 0,
        "total_bytes": 0,
        "used_bytes": 0,
        "unused_bytes": 0,
        "coverage_percent": None,
    }
    #: the JS and CSS aggregates separate used from unused
    assert res["js"] == {"total_bytes": 0, "used_bytes": 0, "unused_bytes": 0}
    assert res["css"] == {"rules": 2, "used": 1, "unused": 1}


def test_coverage_reports_byte_coverage_not_range_counts(mock, client, monkeypatch):
    """JS coverage is measured in bytes actually executed — dead ranges
    subtracted, overlaps deduced — not in the number of ranges."""
    original_send = client.send

    def send(method, params=None, timeout=None):
        if method == "Profiler.takePreciseCoverage":
            return {
                "result": [
                    {
                        "url": "http://fixture/app.js",
                        "functions": [
                            {"ranges": [{"startOffset": 0, "endOffset": 100, "count": 1}]},
                            {"ranges": [{"startOffset": 20, "endOffset": 40, "count": 0}]},
                        ],
                    }
                ]
            }
        return original_send(method, params, timeout)

    monkeypatch.setattr(client, "send", send)
    res = diagnostics.coverage(client, "http://s.test/")
    #: 100 bytes with 20 dead give 80%: the calculation subtracts the
    #: unexecuted ranges instead of counting the ranges
    assert res["js"] == {"total_bytes": 100, "used_bytes": 80, "unused_bytes": 20}
    assert res["files"][0]["coverage_percent"] == 80.0


def test_frame_text_reads_iframe_content(mock, client):
    """frame_text reads the text inside an iframe via its contentDocument,
    out of reach of a querySelector on the host page."""
    mock.on_eval("contentDocument", "iframe text")
    #: the returned text comes from the embedded document, not the host page
    assert frames.frame_text(client, "#child-marker")["text"] == "iframe text"


def test_record_executes_action_and_journals_result(mock, client, tmp_path):
    """record actually executes the action (protocol emitted) and journals
    the complete NDJSON event: action, outcome and structured result."""
    path = tmp_path / "record.ndjson"
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    res = recording.record(client, str(path), ClickAction("#submit"), context=orchestration())
    #: the summary reports a success and exactly one journaled event
    assert res["ok"] is True and res["recorded"] == 1
    # the action was actually executed (protocol emitted), not merely journaled
    #: proof of real execution: the complete mouse sequence really went out to the page
    assert [m["type"] for m in mock.commands_for("Input.dispatchMouseEvent")] == [
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
    ]
    event = json.loads(path.read_text().splitlines()[0])
    #: the NDJSON journal keeps the action, its outcome and its result, the basis for replay
    assert event["action"] == ["click", "#submit"]
    assert event["ok"] is True
    assert event["result"]["clicked"] == "#submit"


def test_record_journals_failure_then_raises(mock, client, tmp_path):
    """An action failure is first journaled (ok=false + error) and then the
    exception propagates up to the CLI: the journal never loses the
    failure."""
    path = tmp_path / "record.ndjson"
    mock.on_eval("getBoundingClientRect", None)  # element not found
    #: the failure propagates as a typed exception, after the journal is written
    with pytest.raises(inputs.ElementNotFound):
        recording.record(client, str(path), ClickAction("#missing"), context=orchestration())
    event = json.loads(path.read_text().splitlines()[0])
    #: the trace keeps the attempted action, its failure and the error message
    assert event["ok"] is False and event["action"] == ["click", "#missing"]
    assert "#missing" in event["result"]["error"]


def test_replay_reexecutes_journal_against_browser(mock, client, tmp_path):
    """replay re-executes every journal event against the browser, in
    recording order, and reports a faithful, complete replay."""
    path = tmp_path / "record.ndjson"
    mock.on_eval("getBoundingClientRect", json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}))
    recording.record(client, str(path), GotoAction("http://site.test/"), context=orchestration())
    recording.record(client, str(path), ClickAction("#submit"), context=orchestration())
    mock.commands.clear()
    res = recording.replay(client, str(path), context=orchestration())
    #: the summary attests two events read, two played, no divergence
    assert res == {"path": str(path), "events": 2, "played": 2, "ok": True}
    # the replay really re-emitted navigation then click, in journal order
    methods = [m for (_t, m, _p) in mock.commands]
    #: the order of the re-emitted protocol respects the journal order
    assert methods.index("Page.navigate") < methods.index("Input.dispatchMouseEvent")


def test_replay_rejects_v1_type_without_exposing_text(client, tmp_path, monkeypatch):
    """A v1 journal containing clear-text typed text is refused without
    being replayed and without the inherited sensitive value leaking into
    the summary."""
    path = tmp_path / "schema-v1-type.ndjson"
    path.write_text(
        '{"action":["type","#name","schema-v1-secret"],"ok":true,'
        '"result":{"typed":"schema-v1-secret","selector":"#name","cleared":false}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        recording.actions,
        "run_action",
        lambda _client, _action: {
            "typed": True,
            "value_masked": True,
            "selector": "#name",
            "cleared": False,
        },
    )

    result = recording.replay(client, str(path), context=orchestration())

    #: clean refusal: no action played on a sensitive archive format
    assert result["ok"] is False and result["played"] == 0
    #: the refusal is justified and the inherited secret value appears nowhere
    assert "sensitive v1 action refused" in result["divergence"]
    assert "schema-v1-secret" not in json.dumps(result)


@pytest.mark.scenario(
    feature="orchestration-control",
    journey="replay-flow",
    scenario_id="orchestration-control.enforce-replay-contract",
    target="cdp-mock",
    proof_level="contract",
    proves=["The replay stops dead at the first divergence, without replaying what follows."],
)
def test_replay_stops_at_first_divergence(mock, client, tmp_path, evidence_case):
    """The replay stops dead at the first divergence: the offending event is
    identified and the following events are never executed."""
    path = tmp_path / "record.ndjson"
    path.write_text(
        '{"action":["goto","http://site.test/"],"ok":true}\n'
        '{"action":["click","#gone"],"ok":true}\n'
        '{"action":["goto","http://after.test/"],"ok":true}\n',
        encoding="utf-8",
    )
    mock.on_eval("getBoundingClientRect", None)  # the replayed click fails
    res = recording.replay(client, str(path), context=orchestration())
    #: only one action played before the failure, divergence localized to the offender
    assert res["ok"] is False and res["played"] == 1
    assert res["divergence"].startswith("event 1:")
    # clean stop: the next journal action was not replayed
    #: the navigation that followed the offending click was never re-emitted
    assert [p.get("url") for p in mock.commands_for("Page.navigate")] == ["http://site.test/"]

    # Secondary evidence: the replayed NDJSON journal (typed as logs) and the
    # divergence object that documents the clean stop at the first mismatch.
    if evidence_case is not None:
        evidence_case.attach_file(path, "Replayed record.ndjson journal")
        evidence_case.attach_json(
            "Replay divergence (clean stop)",
            {"ok": res["ok"], "played": res["played"], "divergence": res["divergence"]},
        )


def test_replay_divergence_on_journaled_failure(mock, client, tmp_path):
    """An event journaled as a failure is an immediate divergence: it does
    not get replayed and nothing goes out to the browser."""
    path = tmp_path / "record.ndjson"
    path.write_text('{"action":["click","#submit"],"ok":false}\n', encoding="utf-8")
    res = recording.replay(client, str(path), context=orchestration())
    #: the divergence cites the journaled failure without having tried to reproduce it
    assert res["ok"] is False and res["divergence"] == "event 0: ok=false journaled"
    #: fail-closed: no CDP command was emitted
    assert mock.commands == []  # a failed record is never replayed


def test_replay_validates_journal_before_any_execution(mock, client, tmp_path):
    """The entire journal is validated (JSON, action present, max_actions
    budget) before any execution whatsoever: any corruption blocks
    everything."""
    path = tmp_path / "record.ndjson"
    path.write_text('{"action":["goto","http://x.test/"],"ok":true}\n{not-json}\n', "utf-8")
    res = recording.replay(client, str(path), context=orchestration())
    #: the corrupted line is localized and even the first valid line is not
    #: replayed
    assert res["ok"] is False and res["divergence"].startswith("line 2:")
    assert mock.commands == []  # corrupted journal -> nothing is replayed
    path.write_text('{"ok":true}\n', encoding="utf-8")
    #: an entry without an action is an invalid journal, reported by its line
    assert (
        recording.replay(client, str(path), context=orchestration())["divergence"]
        == "line 1: missing action"
    )
    path.write_text('{"action":["goto","http://x.test/"],"ok":true}\n' * 3, encoding="utf-8")
    #: exceeding the action budget raises before any protocol emission
    with pytest.raises(ValueError):
        recording.replay(client, str(path), max_actions=2, context=orchestration())
    assert mock.commands == []  # budget exceeded -> nothing is replayed


def test_replay_validates_action_grammar_before_any_execution(mock, client, tmp_path):
    """A verb outside the grammar in the journal is refused at validation,
    before even the first action — however valid — gets replayed."""
    path = tmp_path / "record.ndjson"
    path.write_text(
        '{"action":["goto","http://x.test/"],"ok":true,"result":{"ok":true}}\n'
        '{"action":["shell","oops"],"ok":true,"result":{}}\n',
        encoding="utf-8",
    )
    res = recording.replay(client, str(path), context=orchestration())
    #: the forbidden verb is spotted at its line and nothing was executed, not
    #: even the otherwise valid first action
    assert res["ok"] is False and res["divergence"].startswith("line 2:")
    assert mock.commands == []


def test_replay_compares_semantic_results(mock, client, tmp_path):
    """The replay compares results semantically: a diverging significant
    field is reported with path/expected/actual, while volatile fields like
    elapsed_ms are ignored."""
    path = tmp_path / "record.ndjson"
    path.write_text(
        '{"action":["goto","http://x.test/"],"ok":true,'
        '"result":{"url":"http://other.test/","ok":true,"elapsed_ms":999}}\n',
        encoding="utf-8",
    )
    res = recording.replay(client, str(path), context=orchestration())
    #: the structured divergence cites only the significant field (url), not
    #: the volatile timing, even though it differs too
    assert res["ok"] is False and res["played"] == 1
    assert res["divergence"] == {
        "event": 0,
        "kind": "result_mismatch",
        "differences": [
            {"path": "$.url", "expected": "http://other.test/", "actual": "http://x.test/"}
        ],
    }


def test_replay_origin_guard_follows_goto_before_mutation(mock, client, tmp_path):
    """The origin guard follows the journal's navigation: a goto to a
    forbidden origin blocks the replay before the mutation that follows."""
    path = tmp_path / "record.ndjson"
    path.write_text(
        '{"action":["goto","http://prod.example/"],"ok":true}\n'
        '{"action":["click","#submit"],"ok":true}\n',
        encoding="utf-8",
    )
    mock.on_eval("window.location.href", "http://prod.example/")
    res = recording.replay(client, str(path), context=orchestration())
    #: the forbidden navigation blocks the replay before even the first action
    assert res["ok"] is False and res["played"] == 0
    #: the refusal is justified by the origin and the click never went out
    assert "origin rejected" in str(res["divergence"])
    assert mock.commands_for("Input.dispatchMouseEvent") == []


def test_replay_origin_guard_uses_redirect_destination_before_mutation(mock, client, tmp_path):
    """It is the real destination after redirection that gets judged: an
    allowed goto that ends up outside the zone blocks the following mutation
    as soon as the URL is first read."""
    path = tmp_path / "record.ndjson"
    path.write_text(
        '{"action":["goto","http://allowed.test/start"],"ok":true}\n'
        '{"action":["click","#submit"],"ok":true}\n',
        encoding="utf-8",
    )
    mock.on_eval("window.location.href", "https://prod.example/redirected")

    res = recording.replay(client, str(path), context=orchestration())

    #: the goto did play but the mutation that follows is refused
    assert res["ok"] is False and res["played"] == 1
    #: origin refused: the mouse stays silent facing the hijacked page
    assert "origin rejected" in str(res["divergence"])
    assert mock.commands_for("Input.dispatchMouseEvent") == []
    location_reads = [
        params
        for params in mock.commands_for("Runtime.evaluate")
        if params["expression"] == "window.location.href"
    ]
    #: a single URL read was enough: the refusal is immediate, never retried
    assert len(location_reads) == 1  # real destination refused immediately after goto


def test_replay_rejects_forbidden_goto_before_navigation(mock, client, tmp_path):
    """A journal goto to a forbidden origin is refused before navigating:
    the guard also covers actions that move the context."""
    path = tmp_path / "record.ndjson"
    path.write_text(
        '{"action":["goto","https://forbidden.example/"],"ok":true}\n',
        encoding="utf-8",
    )

    result = recording.replay(
        client,
        str(path),
        context=orchestration("http://allowed.test"),
    )

    #: replay refused with zero actions played, justified by the forbidden origin
    assert result["ok"] is False and result["played"] == 0
    assert "origin rejected" in result["divergence"]
    #: the forbidden navigation was never emitted toward the browser
    assert mock.commands_for("Page.navigate") == []


def test_record_rejects_forbidden_goto_before_navigation_or_journal(mock, client, tmp_path):
    """record refuses a goto outside the origins before navigating AND
    before opening the journal: a forbidden action leaves no artifact
    behind."""
    path = tmp_path / "record.ndjson"

    #: the prohibition kicks in upstream of any side effect
    with pytest.raises(ValueError, match="origin rejected"):
        recording.record(
            client,
            str(path),
            GotoAction("https://forbidden.example/"),
            context=orchestration("http://allowed.test"),
        )

    #: no navigation emitted, no journal file created on disk
    assert mock.commands_for("Page.navigate") == []
    assert not path.exists()


@pytest.mark.parametrize(
    ("events", "played"),
    [
        ('{"action":["click","#submit"],"ok":true}\n', 0),
        (
            '{"action":["goto","http://allowed.test/start"],"ok":true}\n'
            '{"action":["click","#submit"],"ok":true}\n',
            1,
        ),
    ],
)
def test_replay_origin_guard_fails_closed_when_current_url_is_unknown(
    mock, client, tmp_path, events, played
):
    """When the current URL cannot be determined, the guard fails closed:
    the mutation is refused, whether or not the journal starts with an
    allowed goto."""
    path = tmp_path / "record.ndjson"
    path.write_text(events, encoding="utf-8")
    mock.on_eval("window.location.href", None)

    res = recording.replay(client, str(path), context=orchestration())

    #: the replay stops exactly where the URL becomes necessary for the judgment
    assert res["ok"] is False and res["played"] == played
    #: the reason is indeterminacy, and no click went out blindly
    assert "unable to determine the current URL" in str(res["divergence"])
    assert mock.commands_for("Input.dispatchMouseEvent") == []


def test_replay_origin_guard_is_kept_after_mutation(mock, client, tmp_path):
    """The guard stays active after every mutation: a post-click redirection
    outside the allowed zone is detected and reported as a divergence."""
    path = tmp_path / "record.ndjson"
    path.write_text('{"action":["click","#submit"],"ok":true}\n', encoding="utf-8")
    mock.on_eval(
        "window.location.href",
        "http://allowed.test/form",
        "https://prod.example/redirected",
    )
    mock.on_eval(
        "getBoundingClientRect",
        json.dumps({"x": 0, "y": 0, "width": 10, "height": 10}),
    )

    res = recording.replay(client, str(path), context=orchestration())

    #: the click did play, then the resulting destination was refused
    assert res["ok"] is False and res["played"] == 1
    assert "destination after action: origin rejected" in str(res["divergence"])
    #: the mutation really had taken place (complete mouse sequence) before detection
    assert len(mock.commands_for("Input.dispatchMouseEvent")) == 3


def test_run_action_dispatches_and_rejects_unknown(mock, client):
    """run_action routes every known verb to its primitive — protocol proof
    included — and rejects every verb outside the grammar, including an
    empty action."""

    res = actions.run_action_argv(client, ["goto", "http://site.test/"])
    #: the goto verb reaches the real navigation primitive, protocol emitted
    assert res["ok"] is True
    assert mock.commands_for("Page.navigate") == [{"url": "http://site.test/"}]
    mock.on_eval("2 + 2", 4)
    #: the eval verb returns the value computed by the page
    assert actions.run_action(client, EvalAction("2 + 2")) == {"value": 4}
    #: an unknown verb and an empty action are both refused by the grammar
    with pytest.raises(ValueError):
        actions.run_action_argv(client, ["shell", "rm -rf /"])
    with pytest.raises(ValueError):
        actions.run_action_argv(client, [])


def test_run_action_passes_one_remaining_budget_to_type(monkeypatch, client):
    observed: dict[str, object] = {}

    def type_text(
        _client,
        selector,
        text,
        clear=False,
        *,
        mode="insert_text",
        origin_guard=None,
        remaining=None,
    ):
        observed.update(
            selector=selector,
            text=text,
            clear=clear,
            mode=mode,
            origin_guard=origin_guard,
            remaining=remaining,
        )
        return {"typed": True, "value_masked": True}

    monkeypatch.setattr(inputs, "type_text", type_text)

    result = actions.run_action(
        client,
        TypeAction("#otp", "secret", clear=True, mode="key_events"),
        timeout=1.0,
    )

    assert result == {"typed": True, "value_masked": True}
    assert observed["text"] == "secret"
    remaining = observed["remaining"]
    assert callable(remaining)
    assert 0 < remaining() <= 1.0
