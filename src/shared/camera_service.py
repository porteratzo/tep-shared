"""Camera frame service client - Redis Streams based.

Reads the per-camera streams of wire format 2 (docs/CAMERA_STREAM_SPEC.md): ``cameras()``, ``latest()``,
``latest_many()``, ``recent()``, ``near()`` and ``live()``. While a deployment still runs a broker that only
writes the old single ``camera_frames`` stream (wire format 1), the client falls back to it: it uses the new
layout when the ``cameras`` registry exists and the old stream otherwise (spec section 12), so the broker and
its readers can be upgraded in either order.

The wire-format-2 operations raise :class:`FrameStoreError` when Redis can't be reached, so a caller can tell
"Redis is down" apart from "this camera has no frame". The older ``get_frame*`` / ``list_camera_ids`` methods
keep their old contract and return empty values instead.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, cast

from shared.core.camera_stream import (
    FrameEntry,
    UnknownFrameVersion,
    alive_key,
    buffer_length,
    decode_frame_entry,
    decode_frame_message,
    decode_registry_record,
    frames_key,
    parse_frame_timestamp,
    registry_key,
)

try:
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
except ImportError:
    raise ImportError("redis package required. Install with: pip install redis")

logger = logging.getLogger(__name__)

FRAME_LOG_INTERVAL_SECONDS = 20.0

# How long the "does the registry exist" answer is reused before asking Redis again.
LAYOUT_CHECK_SECONDS = 2.0
# Page size of near()'s backwards walk, and the most entries one recent()/near() call reads.
NEAR_PAGE_SIZE = 4
MAX_READ_ENTRIES = 1000
# Entries of the old shared stream scanned when emulating the new operations over it.
LEGACY_SCAN_COUNT = 100


class FrameStoreError(RuntimeError):
    """Redis could not be read (down, timed out, refused). Distinct from "no frame"."""


CameraRecord = Dict[str, Any]


class CameraServiceClient:
    """
    Client for fetching frames from camera_broker via Redis Streams.

    Consumes frames published by ``mydepthai.broker.camera_broker`` to Redis Streams.
    Supports multiple cameras with cam_type and output_type filtering.
    """

    def __init__(
        self,
        redis_host: str,
        redis_port: int,
        redis_db: int = 0,
        redis_password: Optional[str] = None,
        stream_name: str = "camera_frames",
        block_ms: int = 1000,
        filter_cam_type: Optional[str] = None,
        filter_output_type: Optional[str] = None,
        max_connections: int = 50,
        socket_timeout: int = 5,
        socket_connect_timeout: int = 5,
        frames_prefix: str = "",
        legacy_fallback: bool = True,
    ):
        """
        Initialize camera service client.

        Args:
            redis_host: Redis server host
            redis_port: Redis server port
            redis_db: Redis database number
            redis_password: Redis password (if required)
            stream_name: Redis stream name to consume from
            block_ms: Block timeout for reading (milliseconds)
            filter_cam_type: Optional filter for camera type (e.g., 'color', 'depth')
            filter_output_type: Optional filter for output type (e.g., 'video', 'preview')
            frames_prefix: key prefix of the per-camera streams (``redis.frames.prefix``), empty by default
            legacy_fallback: read ``stream_name`` (wire format 1) when the ``cameras`` registry is missing
        """
        self.stream_name = stream_name
        self.frames_prefix = frames_prefix
        self.legacy_fallback = legacy_fallback
        self.socket_timeout = socket_timeout
        self._layout_checked_at = float("-inf")
        self._layout_v2 = False
        self.filter_cam_type = filter_cam_type
        self.filter_output_type = filter_output_type
        self.is_connected = False
        self._last_frame_log_time: float = 0.0

        # Initialize Redis connection
        self.redis_client = redis.Redis(
            host=redis_host,
            port=redis_port,
            db=redis_db,
            password=redis_password,
            decode_responses=False,  # Need bytes for image data
            max_connections=max_connections,
            socket_timeout=socket_timeout,
            socket_connect_timeout=socket_connect_timeout,
            # Fail fast: one immediate retry covers a pooled connection that went stale when Redis
            # restarted. redis-py 6+ otherwise retries 3 times with backoff, several seconds per call
            # while Redis is down, which would stall every inspection that asks for a frame.
            retry=Retry(NoBackoff(), 1),
        )

        # Test connection
        try:
            self.redis_client.ping()
            self.is_connected = True
            logger.info(f"Connected to Redis at {redis_host}:{redis_port}")
        except redis.ConnectionError as e:
            self.is_connected = False
            logger.error(f"Failed to connect to Redis: {e}")
            raise

    def _decode_message(self, data: dict[bytes, bytes]) -> dict[str, Any]:
        """Decode raw Redis message byte values via the shared ``camera_frames`` codec."""
        msg = decode_frame_message(data)
        return {
            "camera_id": msg["camera_id"],
            "cam_type": msg["cam_type"],
            "output_type": msg["output_type"],
            "timestamp": msg["timestamp"],
            "frame_bytes": msg["frame"],
            "encoding": msg["encoding"],
            # Producer-side placeholder ("CAMERA OFFLINE"); a missing field means a real frame.
            "is_fallback": msg["is_fallback"],
        }

    def _frame_passes_filters(self, msg: dict, camera_id: Optional[str]) -> bool:
        """Return True if a decoded message passes all active filters."""
        if camera_id and msg["camera_id"] != camera_id:
            return False
        if self.filter_cam_type and msg["cam_type"] != self.filter_cam_type:
            return False
        if self.filter_output_type and msg["output_type"] != self.filter_output_type:
            return False
        return True

    def get_frame(
        self, camera_id: Optional[str] = None, include_fallback: bool = False
    ) -> tuple[Optional[str], Optional[bytes]]:
        """:meth:`get_frame_with_timestamp` without the capture time (live-view and debug callers)."""
        cam_id, frame_bytes, _captured_at = self.get_frame_with_timestamp(camera_id, include_fallback)
        return cam_id, frame_bytes

    def get_frame_with_timestamp(
        self, camera_id: Optional[str] = None, include_fallback: bool = False
    ) -> tuple[Optional[str], Optional[bytes], Optional[datetime]]:
        """
        Fetch the most recent frame from the camera broker via Redis Streams.

        Also returns when the broker captured it (the message's ``timestamp``, UTC; ``None`` if the
        field is missing or unparsable), so callers can reject frames the stream merely still holds
        after the camera or broker died (review 2026-10-21 §1.2).

        Always returns the latest available frame, skipping any backlog. Fallback
        frames (the broker's synthetic "CAMERA OFFLINE" placeholder, ``is_fallback=1``)
        are skipped unless ``include_fallback`` is set: they must never reach anomaly
        detection. Only live-view callers should opt in.

        Args:
            camera_id: Optional camera identifier to filter by
            include_fallback: Also return fallback placeholder frames (display only)

        Returns:
            tuple: (camera_id, frame_bytes, captured_at) or (None, None, None) on error
        """
        try:
            if self._uses_v2():
                return self._v2_frame_with_timestamp(camera_id)
            # Read recent messages in reverse order to get the latest first.
            # Using xrevrange avoids accumulating a backlog when the consumer
            # is slower than the producer.
            messages = cast(List[Any], self.redis_client.xrevrange(self.stream_name, count=20))

            if not messages:
                logger.debug("No frames available in stream")
                return None, None, None

            saw_fallback = False
            for _message_id, data in messages:
                msg = self._decode_message(data)
                if not self._frame_passes_filters(msg, camera_id):
                    continue
                if msg["is_fallback"] and not include_fallback:
                    saw_fallback = True
                    continue
                if not msg["frame_bytes"]:
                    logger.warning(f"Received message with no frame data from {msg['camera_id']}")
                    continue
                if msg["encoding"] != "jpeg":
                    logger.warning(f"Unsupported encoding: {msg['encoding']}")
                    continue

                self.is_connected = True
                now = time.time()
                if now - self._last_frame_log_time >= FRAME_LOG_INTERVAL_SECONDS:
                    logger.info(
                        f"Fetched frame from camera {msg['camera_id']} "
                        f"(type={msg['cam_type']}, output={msg['output_type']}) at {msg['timestamp']}"
                    )
                    self._last_frame_log_time = now
                return msg["camera_id"], msg["frame_bytes"], parse_frame_timestamp(msg["timestamp"])

            if saw_fallback:
                # Only placeholders are available: the camera is down, not "connected".
                self.is_connected = False
                logger.warning("Only fallback (camera offline) frames available; skipping")
            else:
                logger.debug("No frames matching filter criteria")
            return None, None, None

        except redis.ConnectionError as e:
            self.is_connected = False
            logger.error(f"Redis connection error: {e}")
            return None, None, None
        except Exception as e:
            self.is_connected = False
            logger.error(f"Error fetching frame from Redis: {e}")
            return None, None, None

    def list_camera_ids(self, count: int = 100) -> List[str]:
        """Return the distinct camera ids currently publishing to the stream.

        Scans the most recent `count` messages (default 100, vs. get_frame's 20 —
        wide enough that several interleaved cameras each still show up) and
        returns their camera_id values, most-recently-seen first, deduplicated.
        Used to fan scheduled capture/inspection out per camera (AD-B4) instead of
        picking whichever camera happens to publish the single newest message.
        """
        try:
            if self._uses_v2():
                live = [r for r in self.cameras() if r.get("live")]
                live.sort(key=lambda r: str(r.get("last_capture_timestamp", "")), reverse=True)
                return [str(r["camera_id"]) for r in live]
            return self._legacy_camera_ids(count)
        except Exception as e:
            logger.error(f"Error listing camera ids from Redis: {e}")
            return []

    def _v2_frame_with_timestamp(
        self, camera_id: Optional[str]
    ) -> tuple[Optional[str], Optional[bytes], Optional[datetime]]:
        """``get_frame_with_timestamp`` over the per-camera streams (no placeholders exist there)."""
        if camera_id:
            candidates = [camera_id]
        else:
            candidates = [str(r["camera_id"]) for r in self.cameras() if r.get("live")]
        entries = [e for e in self.latest_many(candidates).values() if e and e["frame"]]
        entries = [e for e in entries if e["encoding"] == "jpeg"]
        if not entries:
            logger.debug("No frames matching filter criteria")
            return None, None, None
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        entry = max(entries, key=lambda e: e["captured_at"] or oldest)
        now = time.time()
        if now - self._last_frame_log_time >= FRAME_LOG_INTERVAL_SECONDS:
            logger.info(
                f"Fetched frame from camera {entry['camera_id']} "
                f"(type={entry['cam_type']}, output={entry['output_type']}) at {entry['capture_timestamp']}"
            )
            self._last_frame_log_time = now
        return entry["camera_id"], entry["frame"], entry["captured_at"]

    # -- layout ----------------------------------------------------------------------------------------------

    def _uses_v2(self) -> bool:
        """True when the ``cameras`` registry exists (or fallback is off), checked every few seconds."""
        if not self.legacy_fallback:
            return True
        now = time.monotonic()
        if now - self._layout_checked_at < LAYOUT_CHECK_SECONDS:
            return self._layout_v2
        exists = self.redis_client.exists(registry_key(self.frames_prefix))
        # Anything but a real integer (a test double, say) means "no registry".
        self._layout_v2 = isinstance(exists, int) and not isinstance(exists, bool) and exists > 0
        self._layout_checked_at = now
        return self._layout_v2

    def _wrap(self, exc: Exception) -> FrameStoreError:
        self.is_connected = False
        logger.error("Frame store unavailable: %s", exc)
        return FrameStoreError(str(exc))

    # -- wire format 2 operations ----------------------------------------------------------------------------

    def cameras(self) -> List[CameraRecord]:
        """Every registered camera: its registry record (spec section 6) plus ``live`` (heartbeat present).

        Sorted by camera id. Records of an unknown version are left out. Under the legacy fallback the
        records are built from the old stream and carry ``live=True`` for each camera seen in it.
        Raises :class:`FrameStoreError` if Redis can't be read.
        """
        try:
            if not self._uses_v2():
                return [
                    {"camera_id": cam, "outputs": [], "live": True, "legacy": True}
                    for cam in sorted(self._legacy_camera_ids(LEGACY_SCAN_COUNT))
                ]
            raw = cast(Mapping[bytes, bytes], self.redis_client.hgetall(registry_key(self.frames_prefix)))
            records: List[CameraRecord] = []
            for cam_raw, rec_raw in sorted(raw.items()):
                record = decode_registry_record(rec_raw)
                if record is None:
                    logger.warning("Skipping unreadable registry record of camera %r", cam_raw)
                    continue
                if self.filter_cam_type and record.get("cam_type") != self.filter_cam_type:
                    continue
                records.append(record)
            if records:
                pipe = self.redis_client.pipeline(transaction=False)
                for record in records:
                    pipe.exists(alive_key(record["camera_id"], self.frames_prefix))
                for record, alive in zip(records, pipe.execute()):
                    record["live"] = bool(alive)
            self.is_connected = True
            return records
        except FrameStoreError:
            raise
        except redis.RedisError as exc:
            raise self._wrap(exc) from exc

    def _record(self, camera_id: str) -> Optional[CameraRecord]:
        raw = self.redis_client.hget(registry_key(self.frames_prefix), camera_id)
        return decode_registry_record(raw) if raw else None

    def _output_for(self, record: Optional[CameraRecord], output_type: Optional[str]) -> Optional[str]:
        if output_type:
            return output_type
        if self.filter_output_type:
            return self.filter_output_type
        outputs = (record or {}).get("outputs") or []
        return str(outputs[0]) if outputs else None

    def _decode_entries(self, entries: Sequence[Any]) -> List[FrameEntry]:
        decoded: List[FrameEntry] = []
        for entry_id, data in entries:
            try:
                decoded.append(decode_frame_entry(entry_id, data))
            except UnknownFrameVersion as exc:
                logger.warning("Skipping frame entry %r: %s", entry_id, exc)
        return decoded

    def latest(self, camera_id: str, output_type: Optional[str] = None) -> Optional[FrameEntry]:
        """The newest frame of one camera output (``None`` if it has none).

        ``output_type`` defaults to the client's ``filter_output_type``, else the camera's first output.
        Judge freshness on the entry's ``captured_at``, not on when you read it.
        Raises :class:`FrameStoreError` if Redis can't be read.
        """
        return self.latest_many([camera_id], output_type).get(camera_id)

    def latest_many(
        self, camera_ids: Sequence[str], output_type: Optional[str] = None
    ) -> Dict[str, Optional[FrameEntry]]:
        """:meth:`latest` for several cameras in one round trip (a station's members, say)."""
        try:
            if not self._uses_v2():
                return {cam: self._legacy_latest(cam, output_type) for cam in camera_ids}
            raw = cast(
                List[Optional[bytes]],
                (
                    self.redis_client.hmget(registry_key(self.frames_prefix), list(camera_ids))
                    if camera_ids
                    else []
                ),
            )
            result: Dict[str, Optional[FrameEntry]] = {}
            keys: List[Tuple[str, str]] = []
            for cam, rec_raw in zip(camera_ids, raw):
                out = self._output_for(decode_registry_record(rec_raw) if rec_raw else None, output_type)
                result[cam] = None
                if out:
                    keys.append((cam, frames_key(cam, out, self.frames_prefix)))
            if keys:
                pipe = self.redis_client.pipeline(transaction=False)
                for _cam, key in keys:
                    pipe.xrevrange(key, count=1)
                for (cam, _key), entries in zip(keys, pipe.execute()):
                    decoded = self._decode_entries(entries or [])
                    result[cam] = decoded[0] if decoded else None
            self.is_connected = True
            return result
        except FrameStoreError:
            raise
        except redis.RedisError as exc:
            raise self._wrap(exc) from exc

    def _cap(self, record: Optional[CameraRecord], out: str) -> int:
        """Most entries a camera output's stream holds (its buffer), bounded by ``MAX_READ_ENTRIES``."""
        try:
            fps = float(((record or {}).get("fps") or {}).get(out, 0))
            seconds = float((record or {}).get("buffer_seconds", 0))
        except (TypeError, ValueError):
            return MAX_READ_ENTRIES
        if fps <= 0 or seconds <= 0:
            return MAX_READ_ENTRIES
        # MAXLEN ~ may keep a little more than the target; allow for it.
        return min(MAX_READ_ENTRIES, 2 * buffer_length(seconds, fps) + 100)

    def recent(self, camera_id: str, k: int, output_type: Optional[str] = None) -> List[FrameEntry]:
        """Up to ``k`` newest frames of one camera output, newest first (``k`` capped at its buffer)."""
        if k <= 0:
            return []
        try:
            if not self._uses_v2():
                return self._legacy_entries(camera_id, output_type)[:k]
            record = self._record(camera_id)
            out = self._output_for(record, output_type)
            if not out:
                return []
            entries = self.redis_client.xrevrange(
                frames_key(camera_id, out, self.frames_prefix), count=min(k, self._cap(record, out))
            )
            self.is_connected = True
            return self._decode_entries(cast(List[Any], entries))
        except FrameStoreError:
            raise
        except redis.RedisError as exc:
            raise self._wrap(exc) from exc

    def near(
        self,
        camera_id: str,
        t: datetime,
        tolerance: timedelta,
        output_type: Optional[str] = None,
    ) -> Optional[FrameEntry]:
        """The frame whose capture time is closest to ``t``, if one is within ``tolerance``; else ``None``.

        Walks the stream backwards in small pages and stops once it is past ``t - tolerance``, so it reads
        only as far back as it has to. ``t`` must be timezone-aware (UTC capture times are compared).
        """
        if t.tzinfo is None:
            raise ValueError("near() needs a timezone-aware datetime")
        try:
            if not self._uses_v2():
                return _closest(self._legacy_entries(camera_id, output_type), t, tolerance)
            record = self._record(camera_id)
            out = self._output_for(record, output_type)
            if not out:
                return None
            key = frames_key(camera_id, out, self.frames_prefix)
            cap = self._cap(record, out)
            best: Optional[FrameEntry] = None
            best_gap: Optional[timedelta] = None
            read = 0
            upper: Any = "+"
            skip_first = False
            while read < cap:
                # Inclusive upper bound plus a skipped duplicate keeps this working on Redis 6.0 (no "(id").
                page = cast(List[Any], self.redis_client.xrevrange(key, max=upper, count=NEAR_PAGE_SIZE + 1))
                if skip_first:
                    page = page[1:]
                if not page:
                    break
                past = False
                for entry in self._decode_entries(page):
                    read += 1
                    captured = entry["captured_at"]
                    if captured is None:
                        continue
                    gap = abs(captured - t)
                    if gap <= tolerance and (best_gap is None or gap < best_gap):
                        best, best_gap = entry, gap
                    if captured < t - tolerance:
                        past = True
                        break
                if past:
                    break
                upper, skip_first = page[-1][0], True
            self.is_connected = True
            return best
        except FrameStoreError:
            raise
        except redis.RedisError as exc:
            raise self._wrap(exc) from exc

    def live(
        self,
        camera_ids: Sequence[str],
        last_ids: Optional[Mapping[str, str]] = None,
        block_ms: int = 1000,
        output_type: Optional[str] = None,
    ) -> Dict[str, FrameEntry]:
        """Wait up to ``block_ms`` for new frames and return the newest frame of each camera that has one.

        For viewers: pass back the ``entry_id`` values you were given as ``last_ids`` on the next call. A
        camera with no ``last_ids`` entry gets its current newest frame at once. Always returns the newest
        frame, never a backlog. Not available under the legacy fallback (returns ``latest_many`` instead).
        """
        last_ids = dict(last_ids or {})
        # Stay well inside the socket timeout, or a quiet stream reads as a dead connection.
        block_ms = max(0, min(int(block_ms), int(self.socket_timeout * 1000) - 500))
        try:
            if not self._uses_v2():
                return {cam: e for cam, e in self.latest_many(camera_ids, output_type).items() if e}
            first = {cam for cam in camera_ids if cam not in last_ids}
            newest = {cam: e for cam, e in self.latest_many(sorted(first), output_type).items() if e}
            if newest or not last_ids:
                return newest
            raw = cast(
                List[Optional[bytes]],
                self.redis_client.hmget(registry_key(self.frames_prefix), list(last_ids)),
            )
            streams: Dict[Any, Any] = {}
            key_to_cam: Dict[str, str] = {}
            for cam, rec_raw in zip(last_ids, raw):
                out = self._output_for(decode_registry_record(rec_raw) if rec_raw else None, output_type)
                if out:
                    key = frames_key(cam, out, self.frames_prefix)
                    streams[key] = last_ids[cam]
                    key_to_cam[key] = cam
            if not streams:
                return {}
            woke = cast(List[Any], self.redis_client.xread(streams, count=1, block=block_ms) or [])
            changed = sorted(
                key_to_cam[(k.decode("utf-8") if isinstance(k, bytes) else k)] for k, _entries in woke
            )
            return {cam: e for cam, e in self.latest_many(changed, output_type).items() if e}
        except FrameStoreError:
            raise
        except redis.RedisError as exc:
            raise self._wrap(exc) from exc

    # -- legacy (wire format 1) emulation --------------------------------------------------------------------

    def _legacy_entries(self, camera_id: Optional[str], output_type: Optional[str]) -> List[FrameEntry]:
        """Real frames of the old shared stream for one camera, newest first, as wire-2-shaped entries."""
        messages = cast(List[Any], self.redis_client.xrevrange(self.stream_name, count=LEGACY_SCAN_COUNT))
        out: List[FrameEntry] = []
        for message_id, data in messages:
            msg = decode_frame_message(data)
            if not self._frame_passes_filters(dict(msg), camera_id) or msg["is_fallback"]:
                continue
            if output_type and msg["output_type"] != output_type:
                continue
            if not msg["frame"] or msg["encoding"] != "jpeg":
                continue
            capture = msg["capture_timestamp"] or msg["timestamp"]
            out.append(
                FrameEntry(
                    entry_id=message_id.decode("ascii") if isinstance(message_id, bytes) else message_id,
                    v=1,
                    camera_id=msg["camera_id"],
                    cam_type=msg["cam_type"],
                    output_type=msg["output_type"],
                    capture_timestamp=capture,
                    captured_at=parse_frame_timestamp(capture),
                    capture_source="device" if msg["capture_timestamp"] else "broker",
                    timestamp=msg["timestamp"],
                    seq=-1,
                    boot_id="",
                    encoding=msg["encoding"],
                    shape=msg["shape"],
                    size=len(msg["frame"]),
                    frame=msg["frame"],
                )
            )
        return out

    def _legacy_latest(self, camera_id: str, output_type: Optional[str]) -> Optional[FrameEntry]:
        entries = self._legacy_entries(camera_id, output_type)
        return entries[0] if entries else None

    def _legacy_camera_ids(self, count: int) -> List[str]:
        messages = cast(List[Any], self.redis_client.xrevrange(self.stream_name, count=count))
        ids: List[str] = []
        seen: set = set()
        for _message_id, data in messages:
            msg = self._decode_message(data)
            if not self._frame_passes_filters(msg, None) or msg["is_fallback"]:
                continue
            cam_id = msg["camera_id"]
            if cam_id and cam_id not in seen:
                seen.add(cam_id)
                ids.append(cam_id)
        return ids

    def check_connection(self) -> bool:
        """
        Check if Redis connection is healthy.

        Returns:
            True if connection is active
        """
        try:
            self.redis_client.ping()
            self.is_connected = True
            return True
        except Exception as e:
            logger.warning(f"Connection check failed: {e}")
            self.is_connected = False
            return False

    def close(self) -> None:
        """Close Redis connection."""
        if self.redis_client is not None:
            try:
                self.redis_client.close()
                logger.info("Redis connection closed")
            except Exception as e:
                logger.error(f"Error closing Redis connection: {e}")


def _closest(entries: Sequence[FrameEntry], t: datetime, tolerance: timedelta) -> Optional[FrameEntry]:
    """The entry whose capture time is closest to ``t`` within ``tolerance`` (``None`` if none is)."""
    best: Optional[FrameEntry] = None
    best_gap: Optional[timedelta] = None
    for entry in entries:
        captured = entry["captured_at"]
        if captured is None:
            continue
        gap = abs(captured - t)
        if gap <= tolerance and (best_gap is None or gap < best_gap):
            best, best_gap = entry, gap
    return best
