"""Writer and reader against a real Redis: the behaviors docs/CAMERA_STREAM_SPEC.md section 14 lists."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from shared.camera_service import FrameStoreError
from shared.core.camera_stream import encode_frame_message, frames_key
from shared.core.frame_stream import FrameStreamWriter

T0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def _writer(redis_raw: Any, space: dict, **kw: Any) -> FrameStreamWriter:
    return FrameStreamWriter(redis_raw, prefix=space["prefix"], **kw)


def _pub(
    writer: FrameStreamWriter, cam: str, at: datetime | None = None, fps: float = 5.0, **kw: Any
) -> bool:
    return writer.publish(
        camera_id=cam,
        cam_type="color",
        output_type="video",
        frame=kw.pop("frame", JPEG),
        shape=(4, 4, 3),
        fps=fps,
        outputs=["video"],
        capture_timestamp=at.isoformat() if at else None,
        **kw,
    )


def test_slow_camera_keeps_its_newest_frame_beside_a_fast_one(
    redis_raw: Any, space: dict, make_client: Any
) -> None:
    writer = _writer(redis_raw, space)
    assert _pub(writer, "slow", T0, fps=1)
    for i in range(300):
        _pub(writer, "fast", T0 + timedelta(milliseconds=33 * i), fps=30)
    client = make_client()
    slow = client.latest("slow")
    assert slow is not None and slow["captured_at"] == T0
    both = client.latest_many(["slow", "fast", "unknown"])
    assert both["fast"] is not None and both["fast"]["seq"] == 299
    assert both["unknown"] is None


def test_buffer_is_bounded(redis_raw: Any, space: dict, make_client: Any) -> None:
    writer = _writer(redis_raw, space, buffer_seconds=5)
    for i in range(500):
        _pub(writer, "cam", T0 + timedelta(milliseconds=200 * i), fps=5)
    length = redis_raw.xlen(frames_key("cam", "video", space["prefix"]))
    assert 25 <= length <= 200  # MAXLEN ~ 25 trims in whole nodes, never unbounded
    recent = make_client().recent("cam", 10)
    assert [e["seq"] for e in recent] == list(range(499, 489, -1))


def test_near_returns_the_closest_frame_within_tolerance(
    redis_raw: Any, space: dict, make_client: Any
) -> None:
    writer = _writer(redis_raw, space, buffer_seconds=10)
    for i in range(40):
        _pub(writer, "cam", T0 + timedelta(milliseconds=100 * i), fps=10)
    client = make_client()
    hit = client.near("cam", T0 + timedelta(milliseconds=530), timedelta(milliseconds=50))
    assert hit is not None and hit["seq"] == 5
    assert client.near("cam", T0 - timedelta(seconds=5), timedelta(milliseconds=50)) is None
    assert client.near("cam", T0 + timedelta(seconds=60), timedelta(milliseconds=50)) is None
    with pytest.raises(ValueError):
        client.near("cam", T0.replace(tzinfo=None), timedelta(seconds=1))


def test_heartbeat_expires_but_last_frame_stays(redis_raw: Any, space: dict, make_client: Any) -> None:
    writer = _writer(redis_raw, space)
    _pub(writer, "cam", T0, fps=30)  # TTL is the 2 s minimum
    client = make_client()
    assert [r["live"] for r in client.cameras()] == [True]
    assert client.list_camera_ids() == ["cam"]
    time.sleep(2.2)
    assert [r["live"] for r in client.cameras()] == [False]
    assert client.list_camera_ids() == []
    latest = client.latest("cam")
    assert latest is not None and latest["captured_at"] == T0  # stale by capture time, not hidden


def test_broker_restart_changes_boot_id_and_restarts_seq(
    redis_raw: Any, space: dict, make_client: Any
) -> None:
    first = _writer(redis_raw, space, boot_id="boot-a")
    for i in range(3):
        _pub(first, "cam", T0 + timedelta(seconds=i))
    second = _writer(redis_raw, space, boot_id="boot-b")
    _pub(second, "cam", T0 + timedelta(seconds=10))
    client = make_client()
    latest = client.latest("cam")
    assert latest is not None and (latest["boot_id"], latest["seq"]) == ("boot-b", 0)
    assert client.cameras()[0]["boot_id"] == "boot-b"
    assert [e["boot_id"] for e in client.recent("cam", 4)] == ["boot-b", "boot-a", "boot-a", "boot-a"]


def _dead_redis(like: Any) -> Any:
    """A client with ``like``'s retry policy whose server is gone."""
    import shared.camera_service as cs

    return cs.redis.Redis(
        host="127.0.0.1", port=1, socket_timeout=0.2, socket_connect_timeout=0.2, retry=like.get_retry()
    )


def test_redis_down_is_a_drop_for_the_writer_and_an_error_for_the_reader(make_client: Any) -> None:
    client = make_client()
    dead = _dead_redis(client.redis_client)
    writer = FrameStreamWriter(dead)
    assert _pub(writer, "cam", T0) is False
    assert writer.drops("cam")["redis"] == 1

    client.redis_client = dead
    client.legacy_fallback = False
    started = time.monotonic()
    with pytest.raises(FrameStoreError):
        client.latest("cam")
    assert time.monotonic() - started < 1.0  # fails fast, no multi-second retry backoff
    assert client.is_connected is False
    assert client.get_frame_with_timestamp("cam") == (None, None, None)  # old contract: empty, no raise
    assert client.list_camera_ids() == []


def test_redis_back_after_failures(redis_raw: Any, space: dict, make_client: Any) -> None:
    client = make_client()
    writer = _writer(redis_raw, space)
    good = writer.redis_client
    writer.redis_client = _dead_redis(client.redis_client)
    assert _pub(writer, "cam", T0) is False
    writer.redis_client = good  # the broker reconnects; the writer just needs a working client
    assert _pub(writer, "cam", T0 + timedelta(seconds=1))
    record = client.cameras()[0]
    assert record["drops"]["redis"] == 1
    assert record["last_seq"]["video"] == 1  # the dropped frame left a seq gap


@pytest.mark.real_redis
def test_full_redis_refuses_frames_and_counts_them(redis_raw: Any, space: dict) -> None:
    writer = _writer(redis_raw, space)
    assert _pub(writer, "cam", T0)
    old_limit, old_policy = (redis_raw.config_get(k)[k] for k in ("maxmemory", "maxmemory-policy"))
    try:
        redis_raw.config_set("maxmemory-policy", "noeviction")
        redis_raw.config_set("maxmemory", 1)
        assert _pub(writer, "cam", T0 + timedelta(seconds=1)) is False
    finally:
        redis_raw.config_set("maxmemory", old_limit)
        redis_raw.config_set("maxmemory-policy", old_policy)
    assert writer.drops("cam")["redis"] == 1


def test_capture_clock_jump_does_not_reorder_the_stream(
    redis_raw: Any, space: dict, make_client: Any
) -> None:
    writer = _writer(redis_raw, space)
    _pub(writer, "cam", T0)
    _pub(writer, "cam", T0 - timedelta(hours=1))  # the capture clock stepped back
    latest = make_client().latest("cam")
    assert latest is not None and latest["seq"] == 1  # newest written, whatever its capture time says
    assert latest["captured_at"] == T0 - timedelta(hours=1)


def test_live_returns_newest_then_waits_for_new_frames(redis_raw: Any, space: dict, make_client: Any) -> None:
    writer = _writer(redis_raw, space)
    _pub(writer, "a", T0)
    _pub(writer, "b", T0)
    client = make_client()
    first = client.live(["a", "b"])
    assert set(first) == {"a", "b"}
    last_ids = {cam: e["entry_id"] for cam, e in first.items()}
    started = time.monotonic()
    assert client.live(["a", "b"], last_ids, block_ms=300) == {}
    assert time.monotonic() - started >= 0.25
    for i in range(5):
        _pub(writer, "a", T0 + timedelta(seconds=i + 1))
    woke = client.live(["a", "b"], last_ids, block_ms=300)
    assert list(woke) == ["a"] and woke["a"]["seq"] == 5  # newest, not the backlog


def test_falls_back_to_the_legacy_stream_until_the_registry_appears(
    redis_raw: Any, space: dict, make_client: Any
) -> None:
    for cam in ("old1", "old2"):
        redis_raw.xadd(
            space["legacy"],
            encode_frame_message(  # type: ignore[arg-type]
                camera_id=cam,
                cam_type="color",
                output_type="video",
                frame=JPEG,
                shape=(4, 4, 3),
                capture_timestamp=T0.isoformat(),
            ),
        )
    client = make_client()
    latest = client.latest("old1")
    assert latest is not None and latest["v"] == 1 and latest["captured_at"] == T0
    assert sorted(client.list_camera_ids()) == ["old1", "old2"]
    assert client.get_frame_with_timestamp("old2")[0] == "old2"

    writer = _writer(redis_raw, space, legacy_stream=space["legacy"])
    _pub(writer, "new", T0 + timedelta(seconds=1))
    client._layout_checked_at = float("-inf")  # skip the 2 s layout cache
    assert client.list_camera_ids() == ["new"]
    entry = client.latest("new")
    assert entry is not None and entry["v"] == 2
    assert redis_raw.xlen(space["legacy"]) == 3  # dual write kept the old stream fed
