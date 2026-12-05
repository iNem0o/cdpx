"""Device, network, and CPU emulation profiles."""

from __future__ import annotations

import re
from typing import Any

from cdpx.action_model import VIEWPORT_PROFILES
from cdpx.client import CDPClient

PRESETS: dict[str, dict[str, Any]] = {
    "desktop": {
        "metrics": {
            "width": 1440,
            "height": 900,
            "deviceScaleFactor": 1,
            "mobile": False,
        },
    },
    "mobile": {
        "metrics": {
            "width": 390,
            "height": 844,
            "deviceScaleFactor": 3,
            "mobile": True,
        },
        "ua": "cdpx-mobile/1.0",
    },
    "slow-3g": {
        "network": {
            "offline": False,
            "latency": 400,
            "downloadThroughput": 50 * 1024,
            "uploadThroughput": 50 * 1024,
        }
    },
    "cpu-4x": {"cpu": 4},
}


def set_viewport(client: CDPClient, profile: str) -> dict[str, Any]:
    """Applies the device-metrics part of a viewport profile (desktop or
    mobile) without network/CPU/UA side effects. Scenario steps use it to
    switch viewport mid-journey — e.g. capture the desktop and mobile
    variants of one evidence outcome in a single run."""
    if profile not in VIEWPORT_PROFILES:
        raise ValueError(f"unknown viewport profile: {profile}")
    client.send("Network.enable")
    client.send("Emulation.setDeviceMetricsOverride", dict(PRESETS[profile]["metrics"]))
    return {"profile": profile, "applied": True}


def emulate(client: CDPClient, preset: str | None = None, reset: bool = False) -> dict[str, Any]:
    if reset:
        client.send("Emulation.clearDeviceMetricsOverride")
        # empty userAgent = Chrome restores the default UA (verified e2e); without
        # this call, the mobile preset's UA survived the reset.
        client.send("Emulation.setUserAgentOverride", {"userAgent": ""})
        client.send(
            "Network.emulateNetworkConditions",
            {
                "offline": False,
                "latency": 0,
                "downloadThroughput": -1,
                "uploadThroughput": -1,
            },
        )
        client.send("Emulation.setCPUThrottlingRate", {"rate": 1})
        return {"reset": True}
    if preset not in PRESETS:
        raise ValueError(f"unknown preset: {preset}")
    spec = PRESETS[preset]
    client.send("Network.enable")
    if "metrics" in spec:
        client.send("Emulation.setDeviceMetricsOverride", spec["metrics"])
    if "ua" in spec:
        client.send("Emulation.setUserAgentOverride", {"userAgent": spec["ua"]})
    if "network" in spec:
        client.send("Network.emulateNetworkConditions", spec["network"])
    if "cpu" in spec:
        client.send("Emulation.setCPUThrottlingRate", {"rate": spec["cpu"]})
    return {"preset": preset, "applied": True}


# -- document-start scripts: frozen clock and declared init scripts ------------

_TIMEZONE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}\Z")

_FROZEN_CLOCK_TEMPLATE = r"""
(() => {
  // cdpx frozen clock: `new Date()`, `Date()` and `Date.now()` return a
  // fixed instant so relative dates render identically on every run. Dates
  // built from explicit arguments, timers and performance.now() are untouched.
  const frozen = __CDPX_EPOCH_MS__;
  const NativeDate = globalThis.Date;
  if (NativeDate.__cdpxFrozen === frozen) return;
  class FrozenDate extends NativeDate {
    constructor(...args) {
      if (args.length === 0) {
        super(frozen);
      } else {
        super(...args);
      }
    }
    static now() {
      return frozen;
    }
  }
  Object.defineProperty(FrozenDate, "__cdpxFrozen", {value: frozen});
  const CdpxDate = new Proxy(FrozenDate, {
    apply() {
      return new NativeDate(frozen).toString();
    }
  });
  Object.defineProperty(globalThis, "Date", {
    value: CdpxDate,
    writable: true,
    configurable: true,
    enumerable: false
  });
})();
"""


def frozen_clock_source(epoch_ms: int) -> str:
    """Return the closed document-start script that freezes ``Date``."""
    if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, int):
        raise ValueError("frozen clock requires integer epoch milliseconds")
    # ECMAScript time values are bounded to +/- 8.64e15 ms.
    if not -8_640_000_000_000_000 <= epoch_ms <= 8_640_000_000_000_000:
        raise ValueError("frozen clock outside the ECMAScript date range")
    return _FROZEN_CLOCK_TEMPLATE.replace("__CDPX_EPOCH_MS__", str(epoch_ms))


def validate_timezone(value: Any) -> str:
    if not isinstance(value, str) or not _TIMEZONE_RE.fullmatch(value):
        raise ValueError("timezone must be an IANA identifier such as Europe/Paris")
    return value


def set_timezone(client: CDPClient, timezone: str) -> dict[str, Any]:
    client.send("Emulation.setTimezoneOverride", {"timezoneId": validate_timezone(timezone)})
    return {"timezone": timezone}


def add_document_script(client: CDPClient, source: str) -> str:
    """Register ``source`` to run before any page script of later documents.

    The registration belongs to this CDP connection; callers must remove it
    with :func:`remove_document_script` before reporting their result.
    """
    registered = client.send("Page.addScriptToEvaluateOnNewDocument", {"source": source})
    identifier = registered.get("identifier")
    if isinstance(identifier, bool) or not isinstance(identifier, str) or not identifier:
        raise ValueError("Chrome did not register the document-start script")
    return identifier


def remove_document_script(client: CDPClient, identifier: str) -> None:
    client.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": identifier})
