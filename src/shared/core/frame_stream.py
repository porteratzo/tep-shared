"""Writer side of the per-camera frame streams (docs/CAMERA_STREAM_SPEC.md, wire format 2).

The camera broker is the only writer, and it writes only through :class:`FrameStreamWriter`, so key names
and the entry layout live in one place (spec section 7, rule 5). The writer does one non-transactional
pipeline per frame: ``XADD`` to the camera output's stream, ``HSET`` of the camera's registry record and
``SET ... PX`` of its heartbeat (plus the old ``camera_frames`` entry while ``legacy_stream`` is on).

It never raises on a Redis failure: it counts the frame as dropped and returns ``False``, so the caller's
capture loop keeps going. Reconnect and backoff are the caller's (the broker already has them); the writer
only needs a working client on the next call.

The broker owns the bounded per-output queue (spec section 7, rule 1) and reports frames that queue drops with
:meth:`FrameStreamWriter.count_queue_drop`, so every drop shows up in the camera's registry record.
"""

import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from shared.core.camera_stream import (
    DEFAULT_BUFFER_SECONDS,
    DEFAULT_MAX_FRAME_BYTES,
    SUPPORTED_ENCODING,
    alive_key,
    alive_ttl_ms,
    buffer_length,
    encode_frame_entry,
    encode_frame_message,
    encode_registry_record,
    frames_key,
    registry_key,
    validate_name,
)

logger = logging.getLogger(__name__)

DROP_KINDS = ("queue", "redis", "oversize")


class FrameStreamWriter:
    """Publishes frames to the per-camera streams, registry and heartbeat.

    Args:
        redis_client: a ``redis.Redis`` with ``decode_responses=False`` and short socket timeouts.
        prefix: optional key prefix (spec section 3), empty by default.
        buffer_seconds: default seconds each camera output keeps (Q-S2 B); ``camera_buffer_seconds`` overrides
            it per camera.
        max_frame_bytes: frames larger than this are refused and counted as ``oversize`` drops.
        legacy_stream: also write the wire-format-1 entry to this stream name (``None`` = don't). Transition
            only (spec section 12).
        legacy_maxlen: ``MAXLEN ~`` of the legacy stream (0 = no trimming).
        boot_id: fixed id for tests; a random one is chosen otherwise.
    """

    def __init__(
        self,
        redis_client: Any,
        *,
        prefix: str = "",
        buffer_seconds: float = DEFAULT_BUFFER_SECONDS,
        camera_buffer_seconds: Optional[Mapping[str, float]] = None,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        legacy_stream: Optional[str] = None,
        legacy_maxlen: int = 100,
        boot_id: Optional[str] = None,
    ) -> None:
        self.redis_client = redis_client
        self.prefix = prefix
        self.buffer_seconds = float(buffer_seconds)
        self.camera_buffer_seconds = {k: float(v) for k, v in (camera_buffer_seconds or {}).items()}
        self.max_frame_bytes = int(max_frame_bytes)
        self.legacy_stream = legacy_stream
        self.legacy_maxlen = int(legacy_maxlen)
        self.boot_id = boot_id or uuid.uuid4().hex
        self._lock = threading.Lock()
        self._seq: Dict[Tuple[str, str], int] = {}
        self._last_seq: Dict[str, Dict[str, int]] = {}
        self._drops: Dict[str, Dict[str, int]] = {}
        self._outputs: Dict[str, Tuple[str, ...]] = {}
        self._fps: Dict[str, Dict[str, float]] = {}

    # -- bookkeeping -----------------------------------------------------------------------------------------

    def buffer_seconds_for(self, camera_id: str) -> float:
        return self.camera_buffer_seconds.get(camera_id, self.buffer_seconds)

    def _next_seq(self, camera_id: str, output_type: str) -> int:
        key = (camera_id, output_type)
        seq = self._seq.get(key, -1) + 1
        self._seq[key] = seq
        return seq

    def _count_drop(self, camera_id: str, kind: str) -> None:
        drops = self._drops.setdefault(camera_id, {k: 0 for k in DROP_KINDS})
        drops[kind] = drops.get(kind, 0) + 1

    def count_queue_drop(self, camera_id: str, output_type: str) -> None:
        """Record a frame the caller's queue dropped; it still uses up a ``seq`` number."""
        with self._lock:
            self._next_seq(camera_id, output_type)
            self._count_drop(camera_id, "queue")

    def drops(self, camera_id: str) -> Dict[str, int]:
        """Drop counters of a camera (``queue``, ``redis``, ``oversize``)."""
        with self._lock:
            return dict(self._drops.get(camera_id, {k: 0 for k in DROP_KINDS}))

    # -- writing ---------------------------------------------------------------------------------------------

    def publish(
        self,
        *,
        camera_id: str,
        cam_type: str,
        output_type: str,
        frame: bytes,
        shape: Tuple[int, int, int],
        fps: float,
        outputs: Sequence[str],
        capture_timestamp: Optional[str] = None,
        encoding: str = SUPPORTED_ENCODING,
    ) -> bool:
        """Write one frame. Returns ``True`` when Redis accepted it, ``False`` when it was dropped.

        ``capture_timestamp`` is the device capture time (UTC ISO-8601) on the host clock; when the device
        gave none, the broker's receive time is used and marked ``capture_source=broker``.
        """
        validate_name(camera_id, "camera id")
        validate_name(output_type, "output type")
        now = datetime.now(timezone.utc).isoformat()
        source = "device" if capture_timestamp else "broker"
        captured = capture_timestamp or now
        with self._lock:
            seq = self._next_seq(camera_id, output_type)
            if len(frame) > self.max_frame_bytes:
                self._count_drop(camera_id, "oversize")
                logger.warning(
                    "Camera %r %s: frame of %d bytes is over the %d-byte limit; dropped",
                    camera_id,
                    output_type,
                    len(frame),
                    self.max_frame_bytes,
                )
                return False
            self._outputs[camera_id] = tuple(outputs) or (output_type,)
            self._fps.setdefault(camera_id, {})[output_type] = float(fps)
            last_seq = self._last_seq.setdefault(camera_id, {})
            last_seq[output_type] = seq
            buffer_s = self.buffer_seconds_for(camera_id)
            record = encode_registry_record(
                camera_id=camera_id,
                cam_type=cam_type,
                outputs=self._outputs[camera_id],
                fps=self._fps[camera_id],
                buffer_seconds=buffer_s,
                boot_id=self.boot_id,
                last_capture_timestamp=captured,
                last_seq=last_seq,
                drops=self._drops.get(camera_id, {k: 0 for k in DROP_KINDS}),
            )
        entry = encode_frame_entry(
            camera_id=camera_id,
            cam_type=cam_type,
            output_type=output_type,
            frame=frame,
            shape=shape,
            capture_timestamp=captured,
            capture_source=source,
            seq=seq,
            boot_id=self.boot_id,
            encoding=encoding,
            timestamp=now,
        )
        try:
            pipe = self.redis_client.pipeline(transaction=False)
            pipe.xadd(
                frames_key(camera_id, output_type, self.prefix),
                entry,  # type: ignore[arg-type]
                maxlen=buffer_length(buffer_s, fps),
                approximate=True,
            )
            pipe.hset(registry_key(self.prefix), camera_id, record)
            pipe.set(alive_key(camera_id, self.prefix), self.boot_id, px=alive_ttl_ms(fps))
            if self.legacy_stream:
                pipe.xadd(
                    self.legacy_stream,
                    encode_frame_message(  # type: ignore[arg-type]
                        camera_id=camera_id,
                        cam_type=cam_type,
                        output_type=output_type,
                        frame=frame,
                        shape=shape,
                        encoding=encoding,
                        timestamp=now,
                        capture_timestamp=captured if source == "device" else None,
                    ),
                    maxlen=self.legacy_maxlen if self.legacy_maxlen > 0 else None,
                    approximate=True,
                )
            pipe.execute()
            return True
        except Exception as exc:  # any Redis failure is a drop, never an exception into the capture loop
            with self._lock:
                self._count_drop(camera_id, "redis")
            logger.warning("Camera %r %s: frame not published (%s); dropped", camera_id, output_type, exc)
            return False

    def remove_camera(self, camera_id: str, outputs: Sequence[str] = ()) -> None:
        """Delete a camera that left the config: its registry record, heartbeat and streams."""
        outs = set(outputs) | set(self._outputs.get(camera_id, ()))
        keys = [alive_key(camera_id, self.prefix)] + [frames_key(camera_id, o, self.prefix) for o in outs]
        try:
            pipe = self.redis_client.pipeline(transaction=False)
            pipe.hdel(registry_key(self.prefix), camera_id)
            pipe.delete(*keys)
            pipe.execute()
        except Exception as exc:
            logger.warning("Could not remove camera %r from Redis: %s", camera_id, exc)
        with self._lock:
            for key in [k for k in self._seq if k[0] == camera_id]:
                del self._seq[key]
            for table in (self._last_seq, self._drops, self._outputs, self._fps):
                table.pop(camera_id, None)  # type: ignore[attr-defined]
