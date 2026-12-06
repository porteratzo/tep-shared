# Camera frame stream contract (wire format 2)

Status: approved 2026-12-06 (plan decisions Q3, Q-S1 A, Q-S2 B, Q-S3 A, Q-S4 A). This document is the
contract between the camera broker (`mydepthai`, the only writer) and every reader. `shared.camera_service`
and `shared.core.camera_stream` implement it; the contract test suite in `tests/contract/` checks it against
a real Redis. A change to anything here follows **Versioning** below.

## 1. Purpose and guarantees

The frame layer gives every reader the newest frame of every live camera, plus a few seconds of recent
frames, with low latency. It is real-time only: it never holds history beyond the buffer, and nothing in it
survives a Redis restart. Persistent history is a separate service that may read the streams (section 8).

A reader can rely on:

1. **The newest frame of a live camera is always available**, whatever the other cameras publish. Each
   camera output has its own stream, so a fast camera can never push a slow camera's frames out.
2. **A camera's state is explicit.** A camera is *live* while its heartbeat key exists; when it is gone the
   camera is *down*. Readers never have to guess from frame age alone.
3. **Every frame carries its capture time** (`capture_timestamp`), so freshness and pairing across cameras
   are judged on when the frame was taken, not when it was published or read.
4. **Drops and restarts are visible**: a gap in `seq` means frames were dropped; a new `boot_id` means the
   broker restarted.
5. **Only real frames are in the streams.** No placeholder or synthetic frame is ever written (Q-S1 A).

The layer does not guarantee every frame is delivered: real-time means the newest frame wins, and the
broker drops the oldest queued frame rather than fall behind.

## 2. One Redis, configured for frames

Each project runs its own Redis for the frame layer and nothing else (Q-S3 A). Required settings:

| Setting | Value | Why |
| --- | --- | --- |
| `save ""`, `appendonly no` | no persistence | frames are worthless after a restart; disk writes only cost |
| `maxmemory` | about 2 x the sum of all buffers (section 5) | a hard ceiling |
| `maxmemory-policy` | `noeviction` | a full Redis refuses new frames (counted as drops) instead of evicting a camera's stream or the registry |
| ACL | a writer user for the broker, a read-only user for readers | readers can't corrupt the streams |
| `bind` | the host interface the services use | not exposed beyond the station network |

Any future Redis data that must survive a restart gets its own instance, never this one. Redis 6.0 or later
(ACL users; Ubuntu 22.04 ships 6.0).

## 3. Keys

`<p>` is an optional key prefix from config, empty by default (each project runs its own Redis, so it is
rarely needed). With a prefix `p`, every key below starts with `p:`.

| Key | Type | Writer | Content |
| --- | --- | --- | --- |
| `<p>frames:<camera_id>:<output_type>` | Stream | broker, every frame | one entry per frame (section 4); capped with `MAXLEN ~ N` |
| `<p>cameras` | Hash | broker, every frame | one field per camera id; value = registry record (section 6) |
| `<p>camera:<camera_id>:alive` | String with TTL | broker, every frame | heartbeat; value = `boot_id` |

`camera_id` is the broker config key (for example `camera_1`), not the device id. `camera_id` and
`output_type` contain only `[A-Za-z0-9_.-]`; the broker refuses other names at startup.

Entry ids are assigned by Redis (`XADD key MAXLEN ~ N * ...`). Readers must not read meaning into them
beyond order of arrival; time is in the `capture_timestamp` field.

## 4. Frame entry fields (wire format 2)

All values are bytes, as Redis returns them.

| Field | Type | Always sent | Meaning |
| --- | --- | --- | --- |
| `v` | ASCII int | yes | wire format version, `2` |
| `camera_id` | UTF-8 | yes | as in the key |
| `cam_type` | UTF-8 | yes | `color`, `left`, `right` |
| `output_type` | UTF-8 | yes | as in the key |
| `capture_timestamp` | UTC ISO-8601 | yes | when the device captured the frame, on the host clock; if the device gave none, the broker's receive time with `capture_source` = `broker` |
| `capture_source` | `device` or `broker` | yes | where `capture_timestamp` came from |
| `timestamp` | UTC ISO-8601 | yes | when the broker published the entry |
| `seq` | ASCII int | yes | per camera output, starts at 0 when the broker starts, +1 per frame the broker received from the device (dropped frames still use up a number) |
| `boot_id` | UTF-8 | yes | random id chosen at broker start |
| `encoding` | UTF-8 | yes | `jpeg` |
| `shape` | `h,w,c` | yes | of the source frame before encoding |
| `size` | ASCII int | yes | `len(frame)` in bytes |
| `frame` | bytes | yes | the encoded image |

A reader refuses an entry whose `v` it doesn't know (logged once per stream) rather than guess. A reader
ignores fields it doesn't know.

## 5. Buffer length

Each stream keeps `N = max(2, ceil(buffer_seconds x fps))` entries (approximate trimming, so Redis may keep a
few more). `buffer_seconds` defaults to 5 (Q-S2 B) and can be set per camera. `fps` is the camera output's
configured rate. Memory budget: `sum over outputs of N x average frame size`; set `maxmemory` to about twice
that. Example: 8 cameras, 5 fps, 5 s, 100 KB frames = about 20 MB, so `maxmemory 64mb` is ample.

The broker refuses a frame larger than `max_frame_bytes` (config, default 8 MB) and counts it as dropped.

## 6. Registry and heartbeat

On every frame, in one pipeline with the `XADD`, the broker writes:

- `HSET <p>cameras <camera_id> <json>` where the JSON record is:

  ```json
  {"v": 2, "camera_id": "camera_1", "cam_type": "color", "outputs": ["preview"],
   "fps": {"preview": 5}, "buffer_seconds": 5, "boot_id": "4f1c...",
   "last_capture_timestamp": "2026-12-06T20:10:00.123+00:00", "last_seq": {"preview": 812},
   "drops": {"queue": 0, "redis": 0, "oversize": 0}}
  ```

- `SET <p>camera:<camera_id>:alive <boot_id> PX <ttl_ms>` with `ttl_ms = max(2000, 3 x frame interval)`.

A camera is **live** when its alive key exists, and **down** otherwise. The registry field outlives a dead
camera, so it still tells readers what the camera was; the broker deletes the field, the alive key and the
camera's streams when the camera is removed from its config.

## 7. Writer rules (broker)

1. Capture never waits on Redis. Each camera output has a local queue of 2 frames; when it is full the
   oldest is dropped and counted (`drops.queue`). A publisher thread drains the queues.
2. Redis calls use short socket timeouts (default 1 s). On a Redis error the publisher counts the frame as
   dropped (`drops.redis`) and reconnects with capped exponential backoff; capture continues.
3. `XADD`, `HSET` and `SET` for one frame go in one non-transactional pipeline.
4. No placeholder frames are written. When a camera stops delivering, the broker stops writing it and its
   heartbeat lapses.
5. The broker writes keys only through `shared.core.camera_stream` helpers, never its own key strings.

## 8. Reader rules

Readers use `shared.camera_service.CameraServiceClient`; no other code builds these keys. Operations:

| Operation | Redis | Notes |
| --- | --- | --- |
| `cameras()` | `HGETALL cameras` + pipelined `EXISTS` on alive keys | records with a `live` flag |
| `latest(camera_id, output_type=None)` | `XREVRANGE key + - COUNT 1` | `output_type` defaults to the camera's first output |
| `latest_many(camera_ids)` | the above, pipelined | one round trip for a station |
| `recent(camera_id, k)` | `XREVRANGE key + - COUNT k` | `k` is capped at the buffer length |
| `near(camera_id, t, tolerance)` | `XREVRANGE` in pages of 4, newest first | stops once `capture_timestamp < t - tolerance`; returns the entry closest to `t` within tolerance, else none |
| `live(camera_ids, last_ids, block_ms)` | `XREAD BLOCK` | for viewers |

Every read has a `COUNT` bound and a socket timeout, and fails fast while Redis is down: the client makes one
immediate retry (for a pooled connection a Redis restart left stale), never a backoff loop, and raises
`FrameStoreError`. The older `get_frame*` / `list_camera_ids` methods return empty values instead, as before. Readers judge freshness on `capture_timestamp`
(`now - capture_timestamp <= max_age`), never on read time. Real-time readers never use consumer groups; a
history service may create its own group on the streams, and must keep up or accept that trimmed entries are
gone.

## 9. Failure behavior

| Event | What the writer does | What a reader sees |
| --- | --- | --- |
| Redis down | counts drops, reconnects with backoff, capture continues | calls fail fast with a connection error; `cameras()` empty |
| Redis restarted | next pipeline recreates streams, registry, heartbeats | a few seconds with no data, then normal |
| Redis full | `XADD` refused, counted in `drops.redis` | latest frame ages; health shows drops |
| One camera down | stops writing it | alive key expires within its TTL; `latest()` still returns its last frame, old by `capture_timestamp` |
| Broker restart | new `boot_id`, `seq` restarts at 0 | `boot_id` change; streams continue |
| Capture clock jumps | entry ids are unaffected (Redis assigns them) | `capture_timestamp` jumps; freshness checks may reject frames until clocks agree |
| Frame too large | not written, `drops.oversize` | `seq` gap |

## 10. Time

Capture times are on the host clock (the OAK SDK maps device time to the host's monotonic clock). Every host
that runs the broker or a reader must keep its clock synced (chrony or another NTP client); the installer
checks it. Pairing frames across several broker hosts is only as good as their clock sync.

## 11. Configuration

Under `redis:` in the project config (read by `ConfigLoader.get_frame_stream_config()`):

```yaml
redis:
  host: localhost
  port: 6379
  frames:
    prefix: ""              # optional key prefix
    buffer_seconds: 5       # Q-S2 B
    max_frame_bytes: 8388608
    legacy_stream: true     # also write/read the old camera_frames stream (transition only)
    cameras:                # optional per-camera overrides
      camera_1:
        buffer_seconds: 10
```

## 12. Migration from wire format 1

Wire format 1 is the single `camera_frames` stream shared by all cameras. During the transition the broker
writes both layouts (`legacy_stream: true`). The client uses the new layout when the `cameras` registry
exists and falls back to `camera_frames` otherwise, so readers and the broker can be upgraded in either
order. Once every deployed reader is on the new client, `legacy_stream` is turned off and a later release
removes the fallback.

## 13. Versioning

- Compatible (no version bump): adding an optional entry field or registry key; readers ignore unknown ones.
- Incompatible (bump `v`): removing or renaming a field or key, changing a type or meaning. Release the
  writer and readers together, and record it in the changelog below.

Changelog:

- **2** (2026-12-06): per-camera streams, registry, heartbeat; adds `v`, `seq`, `boot_id`, `size`,
  `capture_source`; `capture_timestamp` always sent; no placeholder frames.
- **1**: single `camera_frames` stream (see `shared/core/camera_stream.py`).

## 14. Conformance

`tests/contract/` in tep-shared runs against a real Redis (`REDIS_URL`, a CI service container) and covers:
the newest frame of a 1 fps camera beside a 30 fps one, `near()` by capture time, heartbeat expiry, a broker
restart, Redis down and back, a full Redis, a capture clock jump, `live()`, and fallback to wire format 1.
Without `REDIS_URL` the same tests run against fakeredis for local convenience (the `real_redis` ones are
skipped); only the real-Redis run counts as conformance. Every
repository that reads or writes frames (tep-shared, mydepthai, full_tep, pipeline_editor; Q-S4 A) runs it in
CI. A new reader adds it.
