"""The camera frame Redis wire formats: one owner for their fields and keys.

Wire format 2 (per-camera streams, registry, heartbeat) is specified in ``docs/CAMERA_STREAM_SPEC.md`` and
implemented at the end of this module. Wire format 1, below, is the single ``camera_frames`` stream, kept
while brokers migrate.

The ``camera_frames`` Redis stream message (wire format 1):

``my_depthai``'s broker publishes these messages and consumers (``shared.camera_service`` and any other
reader) decode them. This module owns the wire format so the producer and every consumer agree on it, and
``is_inspectable_frame`` gives consumers a single check for "may this go to inference / decode".

Pure Python (no redis, numpy or cv2), so any module can import it.

Wire format (Redis stream fields, all values bytes):

====================  =======================================================================
``camera_id``         the config *key* (e.g. ``camera_1``), not the device id
``cam_type``          camera component type (``color``, ``left``, ``right``)
``output_type``       ``preview`` / ``video`` / ``fullvideo`` / ``still``
``timestamp``         UTC ISO-8601
``frame``             JPEG bytes
``shape``             ``"h,w,c"`` of the *source* frame before JPEG encoding
``encoding``          ``jpeg``
``is_fallback``       ``1`` for the broker's synthetic "CAMERA OFFLINE" placeholder, else ``0``
``capture_timestamp`` optional: UTC ISO-8601 time the *device* captured the frame (``timestamp`` is
                      when the broker published it). Absent for fallback frames and older brokers.
====================  =======================================================================

Consumers must treat a missing ``is_fallback`` as ``0`` (older brokers did not send it), and a missing
``capture_timestamp`` as "unknown" (decoded as ``""``).

Versioning (``WIRE_FORMAT_VERSION``)
------------------------------------

The producer (``mydepthai``'s broker) and its consumers are separate packages that other projects pin
independently, so this format is a contract with a version. The version is **not** sent in the message
and no consumer needs it to decode a frame: it names the table above, so a project can say "wire format 1"
instead of a commit.

* Compatible, no version bump: adding a field. Consumers ignore fields they don't know
  (``decode_frame_message`` does), and a producer that omits a new field must still be readable by a
  consumer that expects it.
* Incompatible, bumps ``WIRE_FORMAT_VERSION``: removing or renaming a field, changing its type, or changing
  what a value means. State it in the changelog below and in the release notes of both ``tep-shared`` and
  ``mydepthai``, and release the producer and the consumers together.

Changelog:

* **1**: the eight fields above. ``is_fallback`` was added after the first brokers, so it is read as
  optional; every other field is always sent.
* **1** (compatible addition, tep-shared 0.3.0): optional ``capture_timestamp``. Sent only when the
  producer knows the device capture time; omitted otherwise.
"""

import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, TypedDict, Union

#: The version of the message contract described in the module docstring. Not sent on the wire.
WIRE_FORMAT_VERSION = 1

SUPPORTED_ENCODING = "jpeg"


class CameraFrameMessage(TypedDict):
    """A decoded ``camera_frames`` stream entry."""

    camera_id: str
    cam_type: str
    output_type: str
    timestamp: str
    frame: bytes
    shape: Optional[Tuple[int, int, int]]
    encoding: str
    is_fallback: bool
    capture_timestamp: str  # "" when the producer did not send it


def encode_frame_message(
    *,
    camera_id: str,
    cam_type: str,
    output_type: str,
    frame: bytes,
    shape: Tuple[int, int, int],
    is_fallback: bool = False,
    encoding: str = SUPPORTED_ENCODING,
    timestamp: Optional[str] = None,
    capture_timestamp: Optional[str] = None,
) -> Dict[str, bytes]:
    """Build the field dict to ``XADD``. ``timestamp`` defaults to now (UTC ISO-8601).

    ``capture_timestamp`` (UTC ISO-8601, the device's capture time) is added only when given, so a
    producer that does not know it sends exactly the original eight fields.
    """
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).isoformat()
    height, width, channels = shape
    fields: Dict[str, bytes] = {
        "camera_id": camera_id.encode("utf-8"),
        "cam_type": cam_type.encode("utf-8"),
        "output_type": output_type.encode("utf-8"),
        "timestamp": timestamp.encode("utf-8"),
        "frame": frame,
        "shape": f"{height},{width},{channels}".encode("utf-8"),
        "encoding": encoding.encode("utf-8"),
        "is_fallback": b"1" if is_fallback else b"0",
    }
    if capture_timestamp is not None:
        fields["capture_timestamp"] = capture_timestamp.encode("utf-8")
    return fields


def _parse_shape(raw: bytes) -> Optional[Tuple[int, int, int]]:
    try:
        parts = tuple(int(p) for p in raw.decode("utf-8").split(","))
    except (ValueError, UnicodeDecodeError):
        return None
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def decode_frame_message(data: Union[Mapping[bytes, bytes], Mapping[str, bytes]]) -> CameraFrameMessage:
    """Decode a stream entry's fields. Accepts bytes or str keys; never raises on missing fields.

    Missing fields take the same defaults the hand-written decoders used: ``camera_id``
    ``"unknown"``, ``encoding`` ``"jpeg"``, ``is_fallback`` ``False`` (a missing flag means a
    real frame), everything else empty. Check :func:`is_inspectable_frame` before using
    ``frame``.
    """
    fields: Dict[str, bytes] = {
        (k.decode("utf-8") if isinstance(k, bytes) else k): v for k, v in data.items()
    }
    return CameraFrameMessage(
        camera_id=fields.get("camera_id", b"unknown").decode("utf-8"),
        cam_type=fields.get("cam_type", b"").decode("utf-8"),
        output_type=fields.get("output_type", b"").decode("utf-8"),
        timestamp=fields.get("timestamp", b"").decode("utf-8"),
        frame=fields.get("frame", b""),
        shape=_parse_shape(fields.get("shape", b"")),
        encoding=fields.get("encoding", b"jpeg").decode("utf-8"),
        is_fallback=fields.get("is_fallback", b"0") == b"1",
        capture_timestamp=fields.get("capture_timestamp", b"").decode("utf-8"),
    )


def is_inspectable_frame(message: CameraFrameMessage) -> bool:
    """True if the frame is a real, decodable capture (not a placeholder, empty or non-JPEG).

    This is the single gate for anomaly detection and barcode decode. Live-view callers that
    want to *show* the placeholder should not use it.
    """
    return bool(message["frame"]) and not message["is_fallback"] and message["encoding"] == SUPPORTED_ENCODING


def parse_frame_timestamp(raw: str) -> Optional[datetime]:
    """Parse a message's ISO-8601 ``timestamp`` (or ``capture_timestamp``)
    to an aware UTC datetime; ``None`` if absent/invalid.

    A naive timestamp is read as UTC, which is what the broker writes.
    """
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------------------------------------
# Wire format 2: per-camera streams, registry and heartbeat (docs/CAMERA_STREAM_SPEC.md)
# ---------------------------------------------------------------------------------------------------------

#: The version of the per-camera stream contract (docs/CAMERA_STREAM_SPEC.md). Sent in every entry as ``v``.
FRAME_STREAM_VERSION = 2

#: Default seconds of frames each camera output keeps (plan decision Q-S2 B).
DEFAULT_BUFFER_SECONDS = 5.0
#: Default largest frame the writer accepts.
DEFAULT_MAX_FRAME_BYTES = 8 * 1024 * 1024
#: Shortest heartbeat TTL, whatever the frame rate.
MIN_ALIVE_TTL_MS = 2000

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class UnknownFrameVersion(ValueError):
    """An entry carries a ``v`` this code doesn't know; readers refuse it rather than guess."""


def validate_name(name: str, what: str = "name") -> str:
    """Return ``name`` if it is a valid camera id or output type (``[A-Za-z0-9_.-]+``), else raise."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(f"invalid {what} {name!r}: use letters, digits, '_', '.' or '-'")
    return name


def _p(prefix: str) -> str:
    return f"{prefix}:" if prefix else ""


def frames_key(camera_id: str, output_type: str, prefix: str = "") -> str:
    """The stream key of one camera output."""
    return f"{_p(prefix)}frames:{camera_id}:{output_type}"


def registry_key(prefix: str = "") -> str:
    """The hash that holds one registry record per camera."""
    return f"{_p(prefix)}cameras"


def alive_key(camera_id: str, prefix: str = "") -> str:
    """The heartbeat key of a camera; it exists while the camera is live."""
    return f"{_p(prefix)}camera:{camera_id}:alive"


def buffer_length(buffer_seconds: float, fps: float) -> int:
    """Entries a stream keeps: ``max(2, ceil(buffer_seconds x fps))``."""
    if fps <= 0 or buffer_seconds <= 0:
        return 2
    return max(2, math.ceil(buffer_seconds * fps))


def alive_ttl_ms(fps: float) -> int:
    """Heartbeat TTL: three frame intervals, at least ``MIN_ALIVE_TTL_MS``."""
    if fps <= 0:
        return MIN_ALIVE_TTL_MS
    return max(MIN_ALIVE_TTL_MS, math.ceil(3000.0 / fps))


class FrameEntry(TypedDict):
    """A decoded wire-format-2 stream entry."""

    entry_id: str
    v: int
    camera_id: str
    cam_type: str
    output_type: str
    capture_timestamp: str
    captured_at: Optional[datetime]
    capture_source: str
    timestamp: str
    seq: int
    boot_id: str
    encoding: str
    shape: Optional[Tuple[int, int, int]]
    size: int
    frame: bytes


def encode_frame_entry(
    *,
    camera_id: str,
    cam_type: str,
    output_type: str,
    frame: bytes,
    shape: Tuple[int, int, int],
    capture_timestamp: str,
    capture_source: str,
    seq: int,
    boot_id: str,
    encoding: str = SUPPORTED_ENCODING,
    timestamp: Optional[str] = None,
) -> Dict[str, bytes]:
    """Build the field dict of a wire-format-2 entry (spec section 4)."""
    if capture_source not in ("device", "broker"):
        raise ValueError(f"capture_source must be 'device' or 'broker', got {capture_source!r}")
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).isoformat()
    height, width, channels = shape
    return {
        "v": str(FRAME_STREAM_VERSION).encode("ascii"),
        "camera_id": camera_id.encode("utf-8"),
        "cam_type": cam_type.encode("utf-8"),
        "output_type": output_type.encode("utf-8"),
        "capture_timestamp": capture_timestamp.encode("utf-8"),
        "capture_source": capture_source.encode("ascii"),
        "timestamp": timestamp.encode("utf-8"),
        "seq": str(int(seq)).encode("ascii"),
        "boot_id": boot_id.encode("utf-8"),
        "encoding": encoding.encode("utf-8"),
        "shape": f"{height},{width},{channels}".encode("utf-8"),
        "size": str(len(frame)).encode("ascii"),
        "frame": frame,
    }


def _int(raw: bytes, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def decode_frame_entry(
    entry_id: Union[bytes, str], data: Union[Mapping[bytes, bytes], Mapping[str, bytes]]
) -> FrameEntry:
    """Decode a wire-format-2 entry. Raises :class:`UnknownFrameVersion` for a ``v`` other than 2."""
    fields: Dict[str, bytes] = {
        (k.decode("utf-8") if isinstance(k, bytes) else k): v for k, v in data.items()
    }
    version = _int(fields.get("v", b""), -1)
    if version != FRAME_STREAM_VERSION:
        raise UnknownFrameVersion(f"frame entry version {version} (this code reads {FRAME_STREAM_VERSION})")
    capture = fields.get("capture_timestamp", b"").decode("utf-8")
    frame = fields.get("frame", b"")
    return FrameEntry(
        entry_id=entry_id.decode("ascii") if isinstance(entry_id, bytes) else entry_id,
        v=version,
        camera_id=fields.get("camera_id", b"").decode("utf-8"),
        cam_type=fields.get("cam_type", b"").decode("utf-8"),
        output_type=fields.get("output_type", b"").decode("utf-8"),
        capture_timestamp=capture,
        captured_at=parse_frame_timestamp(capture),
        capture_source=fields.get("capture_source", b"").decode("utf-8"),
        timestamp=fields.get("timestamp", b"").decode("utf-8"),
        seq=_int(fields.get("seq", b"")),
        boot_id=fields.get("boot_id", b"").decode("utf-8"),
        encoding=fields.get("encoding", b"jpeg").decode("utf-8"),
        shape=_parse_shape(fields.get("shape", b"")),
        size=_int(fields.get("size", b""), len(frame)),
        frame=frame,
    )


def encode_registry_record(
    *,
    camera_id: str,
    cam_type: str,
    outputs: Sequence[str],
    fps: Mapping[str, float],
    buffer_seconds: float,
    boot_id: str,
    last_capture_timestamp: str,
    last_seq: Mapping[str, int],
    drops: Mapping[str, int],
) -> bytes:
    """The JSON registry record of one camera (spec section 6)."""
    return json.dumps(
        {
            "v": FRAME_STREAM_VERSION,
            "camera_id": camera_id,
            "cam_type": cam_type,
            "outputs": list(outputs),
            "fps": dict(fps),
            "buffer_seconds": buffer_seconds,
            "boot_id": boot_id,
            "last_capture_timestamp": last_capture_timestamp,
            "last_seq": dict(last_seq),
            "drops": dict(drops),
        },
        sort_keys=True,
    ).encode("utf-8")


def decode_registry_record(raw: Union[bytes, str]) -> Optional[Dict[str, Any]]:
    """A registry record as a dict, or ``None`` if it is unreadable or of an unknown version."""
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("v") != FRAME_STREAM_VERSION:
        return None
    return record
