"""Screencast primitive: timestamped frames of the page while cdpx works.

Agent usecase: keep a reviewable motion trace of a journey (a transition, a
spinner, an offcanvas opening) instead of a single still frame.

Chrome pushes ``Page.screencastFrame`` events and sends the next frame only
after the previous one is acknowledged. The capture therefore registers a
client event handler that writes and acknowledges each frame as soon as it is
read, during any CDP exchange of the journey. Frames are opaque artifacts;
the manifest and the ffmpeg concat list are internal text. Encoding a video
is left to the reviewer (see ``ASSEMBLE_COMMAND``): cdpx ships no encoder.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any

from cdpx.artifacts import ArtifactClassification, ArtifactEntry, SecureArtifactWriter
from cdpx.cdp_types import CDPEvent
from cdpx.client import CDPClient

SCHEMA = "cdpx.screencast/v1"
FRAME_EVENT = "Page.screencastFrame"
FORMATS = ("jpeg", "png")
DEFAULT_MAX_FRAMES = 600
MAX_FRAMES = 2000
MAX_DIMENSION = 4096
MAX_EVERY_NTH_FRAME = 60
ASSEMBLE_COMMAND = (
    "ffmpeg -f concat -safe 0 -i frames.ffconcat -fps_mode vfr -pix_fmt yuv420p screencast.mp4"
)
#: Display time given to the last frame in the concat list.
LAST_FRAME_SECONDS = 0.5


@dataclass(frozen=True)
class ScreencastOptions:
    format: str = "jpeg"
    quality: int = 80
    max_width: int | None = None
    max_height: int | None = None
    every_nth_frame: int = 1
    max_frames: int = DEFAULT_MAX_FRAMES

    def __post_init__(self) -> None:
        if self.format not in FORMATS:
            raise ValueError("screencast format must be jpeg or png")
        _bounded_int(self.quality, "quality", 1, 100)
        _bounded_int(self.every_nth_frame, "every_nth_frame", 1, MAX_EVERY_NTH_FRAME)
        _bounded_int(self.max_frames, "max_frames", 1, MAX_FRAMES)
        for name in ("max_width", "max_height"):
            value = getattr(self, name)
            if value is not None:
                _bounded_int(value, name, 1, MAX_DIMENSION)

    def cdp_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {"format": self.format, "everyNthFrame": self.every_nth_frame}
        if self.format == "jpeg":
            params["quality"] = self.quality
        if self.max_width is not None:
            params["maxWidth"] = self.max_width
        if self.max_height is not None:
            params["maxHeight"] = self.max_height
        return params

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "format": self.format,
            "every_nth_frame": self.every_nth_frame,
            "max_frames": self.max_frames,
        }
        if self.format == "jpeg":
            data["quality"] = self.quality
        if self.max_width is not None:
            data["max_width"] = self.max_width
        if self.max_height is not None:
            data["max_height"] = self.max_height
        return data


def _bounded_int(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"screencast {name} must be an integer between {low} and {high}")
    return value


@dataclass
class Screencast:
    """One start/stop capture written under ``directory`` of a run."""

    client: CDPClient
    writer: SecureArtifactWriter
    directory: str
    options: ScreencastOptions = field(default_factory=ScreencastOptions)
    frames: list[dict[str, Any]] = field(default_factory=list)
    dropped_frames: int = 0
    discarded_frames: int = 0
    invalid_frames: int = 0
    _verified: int = 0
    _active: bool = False

    def start(self) -> None:
        self.client.send("Page.enable")
        self.client.set_event_handler(FRAME_EVENT, self._on_frame)
        self._active = True
        try:
            self.client.send("Page.startScreencast", self.options.cdp_params())
        except Exception:
            self.client.set_event_handler(FRAME_EVENT, None)
            self._active = False
            raise

    @property
    def active(self) -> bool:
        return self._active

    def mark_verified(self) -> None:
        """Frames read so far belong to a document whose origin was allowed."""
        self._verified = len(self.frames)

    def discard_unverified(self) -> None:
        """Delete frames read since the last allowed-origin checkpoint."""
        for frame in self.frames[self._verified :]:
            self.writer.discard(f"{self.directory}/{frame['file']}")
        self.discarded_frames += len(self.frames) - self._verified
        del self.frames[self._verified :]
        self.writer.flush_manifest()

    def stop(self) -> ArtifactEntry:
        """Stop the capture and write the manifest plus the concat list.

        Recording ends when the stop is requested, not when Chrome answers:
        frames still queued before the ``Page.stopScreencast`` reply are only
        acknowledged. They follow the last origin checkpoint, so writing them
        could leak a refused document into the evidence after its discard.
        """
        was_active = self._active
        self._active = False
        try:
            if was_active:
                self.client.send("Page.stopScreencast")
        finally:
            self.client.set_event_handler(FRAME_EVENT, None)
            self.writer.flush_manifest()
        self.writer.write_text(
            f"{self.directory}/frames.ffconcat",
            self._concat_list(),
            classification=ArtifactClassification.INTERNAL,
        )
        return self.writer.write_json(
            f"{self.directory}/manifest.json",
            self.manifest(),
            classification=ArtifactClassification.INTERNAL,
        )

    def manifest(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "options": self.options.as_dict(),
            "frame_count": len(self.frames),
            "dropped_frames": self.dropped_frames,
            "discarded_frames": self.discarded_frames,
            "invalid_frames": self.invalid_frames,
            "frames": self.frames,
            "concat_list": "frames.ffconcat",
            "assemble": ASSEMBLE_COMMAND,
        }

    def _on_frame(self, event: CDPEvent) -> None:
        params = event.get("params") or {}
        session_id = params.get("sessionId")
        if isinstance(session_id, int) and not isinstance(session_id, bool):
            # Acknowledge first: Chrome holds the next frame until it is acked.
            self.client.send_detached("Page.screencastFrameAck", {"sessionId": session_id})
        if not self._active:
            return
        if len(self.frames) >= self.options.max_frames:
            self.dropped_frames += 1
            return
        try:
            data = base64.b64decode(params.get("data", ""), validate=True)
        except binascii.Error, ValueError, TypeError:
            self.invalid_frames += 1
            return
        if not data:
            self.invalid_frames += 1
            return
        metadata = params.get("metadata") or {}
        timestamp = metadata.get("timestamp")
        if isinstance(timestamp, bool) or not isinstance(timestamp, int | float):
            timestamp = None
        name = f"frame-{len(self.frames) + 1:06d}.{self.options.format}"
        entry = self.writer.write_bytes(
            f"{self.directory}/{name}",
            data,
            classification=ArtifactClassification.OPAQUE_RESTRICTED,
            mime=f"image/{self.options.format}",
            defer_manifest=True,
        )
        first = self.frames[0]["timestamp"] if self.frames else timestamp
        frame: dict[str, Any] = {
            "file": name,
            "timestamp": timestamp,
            "offset_ms": (
                round((timestamp - first) * 1000, 1)
                if timestamp is not None and first is not None
                else None
            ),
            "bytes": entry.bytes,
            "sha256": entry.sha256,
        }
        for source, target in (
            ("deviceWidth", "device_width"),
            ("deviceHeight", "device_height"),
            ("pageScaleFactor", "page_scale_factor"),
            ("scrollOffsetX", "scroll_offset_x"),
            ("scrollOffsetY", "scroll_offset_y"),
        ):
            value = metadata.get(source)
            if isinstance(value, int | float) and not isinstance(value, bool):
                frame[target] = value
        self.frames.append(frame)

    def _concat_list(self) -> str:
        lines = ["ffconcat version 1.0"]
        for index, frame in enumerate(self.frames):
            lines.append(f"file '{frame['file']}'")
            following = self.frames[index + 1] if index + 1 < len(self.frames) else None
            duration = LAST_FRAME_SECONDS
            if (
                following is not None
                and frame["timestamp"] is not None
                and following["timestamp"] is not None
            ):
                duration = max(following["timestamp"] - frame["timestamp"], 0.001)
            lines.append(f"duration {duration:.3f}")
        if self.frames:
            # The concat demuxer ignores the last duration unless the final
            # file is listed once more.
            lines.append(f"file '{self.frames[-1]['file']}'")
        return "\n".join(lines) + "\n"
