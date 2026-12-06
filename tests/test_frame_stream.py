"""Unit tests of the wire-format-2 codec, key helpers, FrameStreamWriter and the frame config (no Redis)."""

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from shared.core.camera_stream import (
    FRAME_STREAM_VERSION,
    UnknownFrameVersion,
    alive_key,
    alive_ttl_ms,
    buffer_length,
    decode_frame_entry,
    decode_registry_record,
    encode_frame_entry,
    encode_registry_record,
    frames_key,
    registry_key,
    validate_name,
)
from shared.core.config_loader import ConfigError, ConfigLoader
from shared.core.frame_stream import FrameStreamWriter

pytestmark = pytest.mark.unit


class TestKeys:
    def test_names(self) -> None:
        assert frames_key("cam1", "video") == "frames:cam1:video"
        assert frames_key("cam1", "video", "lineA") == "lineA:frames:cam1:video"
        assert registry_key() == "cameras"
        assert alive_key("cam1", "p") == "p:camera:cam1:alive"

    @pytest.mark.parametrize("bad", ["", "a:b", "a b", "cam/1"])
    def test_bad_names_are_refused(self, bad: str) -> None:
        with pytest.raises(ValueError):
            validate_name(bad)

    def test_buffer_length(self) -> None:
        assert buffer_length(5, 5) == 25
        assert buffer_length(5, 0.1) == 2  # never fewer than 2 entries
        assert buffer_length(5, 0) == 2

    def test_alive_ttl(self) -> None:
        assert alive_ttl_ms(30) == 2000
        assert alive_ttl_ms(0.5) == 6000
        assert alive_ttl_ms(0) == 2000


class TestCodec:
    def _entry(self, **kw: Any) -> dict:
        args: dict = dict(
            camera_id="cam1",
            cam_type="color",
            output_type="video",
            frame=b"\xff\xd8jpeg",
            shape=(480, 640, 3),
            capture_timestamp="2026-12-06T10:00:00+00:00",
            capture_source="device",
            seq=7,
            boot_id="b1",
        )
        args.update(kw)
        return encode_frame_entry(**args)

    def test_round_trip(self) -> None:
        entry = decode_frame_entry(b"1-0", self._entry())
        assert entry["v"] == FRAME_STREAM_VERSION
        assert entry["entry_id"] == "1-0"
        assert entry["camera_id"] == "cam1"
        assert entry["seq"] == 7
        assert entry["shape"] == (480, 640, 3)
        assert entry["size"] == len(b"\xff\xd8jpeg")
        assert entry["captured_at"] is not None and entry["captured_at"].tzinfo is not None

    def test_other_version_is_refused(self) -> None:
        data = self._entry()
        data["v"] = b"3"
        with pytest.raises(UnknownFrameVersion):
            decode_frame_entry("1-0", data)

    def test_unknown_fields_are_ignored(self) -> None:
        data = self._entry()
        data["future_field"] = b"x"
        assert decode_frame_entry("1-0", data)["camera_id"] == "cam1"

    def test_bad_capture_source(self) -> None:
        with pytest.raises(ValueError):
            self._entry(capture_source="guess")

    def test_registry_record(self) -> None:
        raw = encode_registry_record(
            camera_id="cam1",
            cam_type="color",
            outputs=["video"],
            fps={"video": 5.0},
            buffer_seconds=5.0,
            boot_id="b1",
            last_capture_timestamp="t",
            last_seq={"video": 3},
            drops={"queue": 0, "redis": 1, "oversize": 0},
        )
        record = decode_registry_record(raw)
        assert record is not None and record["drops"]["redis"] == 1
        assert decode_registry_record(b"not json") is None
        assert decode_registry_record(b'{"v": 99}') is None


def _writer(**kw: Any) -> tuple[FrameStreamWriter, MagicMock]:
    redis_client = MagicMock()
    return FrameStreamWriter(redis_client, boot_id="b1", **kw), redis_client


def _publish(writer: FrameStreamWriter, frame: bytes = b"jpeg", **kw: Any) -> bool:
    args: dict = dict(
        camera_id="cam1",
        cam_type="color",
        output_type="video",
        frame=frame,
        shape=(4, 4, 3),
        fps=5.0,
        outputs=["video"],
    )
    args.update(kw)
    return writer.publish(**args)


class TestWriter:
    def test_one_pipeline_per_frame(self) -> None:
        writer, client = _writer()
        assert _publish(writer, capture_timestamp="2026-12-06T10:00:00+00:00")
        pipe = client.pipeline.return_value
        client.pipeline.assert_called_once_with(transaction=False)
        key, fields = pipe.xadd.call_args.args
        assert key == "frames:cam1:video"
        assert pipe.xadd.call_args.kwargs == {"maxlen": 25, "approximate": True}
        assert fields["capture_source"] == b"device"
        pipe.hset.assert_called_once()
        assert pipe.set.call_args.kwargs == {"px": 2000}
        pipe.execute.assert_called_once()

    def test_no_capture_time_is_marked_broker(self) -> None:
        writer, client = _writer()
        _publish(writer)
        fields = client.pipeline.return_value.xadd.call_args.args[1]
        assert fields["capture_source"] == b"broker"

    def test_per_camera_buffer_override(self) -> None:
        writer, client = _writer(camera_buffer_seconds={"cam1": 10})
        _publish(writer)
        assert client.pipeline.return_value.xadd.call_args.kwargs["maxlen"] == 50

    def test_legacy_dual_write(self) -> None:
        writer, client = _writer(legacy_stream="camera_frames")
        _publish(writer)
        assert [c.args[0] for c in client.pipeline.return_value.xadd.call_args_list] == [
            "frames:cam1:video",
            "camera_frames",
        ]

    def test_redis_failure_is_a_counted_drop(self) -> None:
        writer, client = _writer()
        client.pipeline.return_value.execute.side_effect = ConnectionError("down")
        assert _publish(writer) is False
        assert writer.drops("cam1")["redis"] == 1

    def test_oversize_frame_is_refused(self) -> None:
        writer, client = _writer(max_frame_bytes=3)
        assert _publish(writer, frame=b"toolong") is False
        assert writer.drops("cam1")["oversize"] == 1
        client.pipeline.assert_not_called()

    def test_seq_counts_queue_drops(self) -> None:
        writer, client = _writer()
        _publish(writer)
        writer.count_queue_drop("cam1", "video")
        _publish(writer)
        fields = client.pipeline.return_value.xadd.call_args.args[1]
        assert fields["seq"] == b"2"  # 0 written, 1 dropped by the queue, 2 written
        assert writer.drops("cam1")["queue"] == 1

    def test_bad_camera_id_raises(self) -> None:
        writer, _client = _writer()
        with pytest.raises(ValueError):
            _publish(writer, camera_id="a:b")


class TestFrameConfig:
    def _loader(self, tmp_path: Path, yaml: str) -> ConfigLoader:
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "redis.yaml").write_text(yaml, encoding="utf-8")
        return ConfigLoader(config_dir=str(config_dir))

    def test_defaults(self, tmp_path: Path) -> None:
        cfg = self._loader(tmp_path, "redis:\n  host: localhost\n").get_frame_stream_config()
        assert cfg == {
            "prefix": "",
            "buffer_seconds": 5.0,
            "max_frame_bytes": 8 * 1024 * 1024,
            "legacy_stream": True,
            "camera_buffer_seconds": {},
        }

    def test_values_and_overrides(self, tmp_path: Path) -> None:
        cfg = self._loader(
            tmp_path,
            "redis:\n  frames:\n    prefix: lineA\n    buffer_seconds: 3\n    legacy_stream: false\n"
            "    cameras:\n      cam1:\n        buffer_seconds: 10\n",
        ).get_frame_stream_config()
        assert cfg["prefix"] == "lineA"
        assert cfg["buffer_seconds"] == 3.0
        assert cfg["legacy_stream"] is False
        assert cfg["camera_buffer_seconds"] == {"cam1": 10.0}

    @pytest.mark.parametrize(
        "frames",
        [
            "    buffer_seconds: 0\n",
            "    prefix: 'bad prefix'\n",
            "    cameras:\n      c:\n        buffer_seconds: -1\n",
        ],
    )
    def test_bad_values_raise(self, tmp_path: Path, frames: str) -> None:
        with pytest.raises(ConfigError):
            self._loader(tmp_path, "redis:\n  frames:\n" + frames).get_frame_stream_config()
