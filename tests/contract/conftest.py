"""Real-Redis contract tests (docs/CAMERA_STREAM_SPEC.md section 14).

CI sets ``REDIS_URL`` and starts a Redis service container, so there they run against a real Redis. Without
``REDIS_URL`` (a laptop with no Redis) they run against ``fakeredis`` instead, and the tests marked
``real_redis`` (server behavior fakeredis doesn't model, such as ``maxmemory``) are skipped; that is a
convenience, not conformance. Each test uses its own key prefix and legacy stream name and deletes its keys
afterwards, so they never touch other data.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Generator
from typing import Any
from urllib.parse import urlparse

import pytest

redis = pytest.importorskip("redis")

REDIS_URL = os.environ.get("REDIS_URL", "")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "real_redis: needs a real Redis server (REDIS_URL), not fakeredis")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if REDIS_URL:
        return
    skip = pytest.mark.skip(reason="REDIS_URL not set: this check needs a real Redis")
    for item in items:
        if item.get_closest_marker("real_redis"):
            item.add_marker(skip)


@pytest.fixture()
def fake_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Without REDIS_URL: one fakeredis server that every ``redis.Redis`` in the test connects to."""
    if REDIS_URL:
        return None
    fakeredis = pytest.importorskip("fakeredis")
    server = fakeredis.FakeServer()

    def _fake(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("port") == 1:  # the "Redis is down" tests point at a closed port
            server_down = fakeredis.FakeServer()
            server_down.connected = False
            return fakeredis.FakeRedis(server=server_down)
        return fakeredis.FakeRedis(server=server)

    monkeypatch.setattr("shared.camera_service.redis.Redis", _fake)
    return server


@pytest.fixture()
def redis_raw(fake_server: Any) -> Generator[Any, None, None]:
    if fake_server is not None:
        import fakeredis

        client = fakeredis.FakeRedis(server=fake_server)
    else:
        client = redis.Redis.from_url(REDIS_URL, decode_responses=False, socket_timeout=5)
    yield client
    client.close()


@pytest.fixture()
def space(redis_raw: Any) -> Generator[dict, None, None]:
    """A private key prefix and legacy stream name; every key under them is deleted afterwards."""
    tag = uuid.uuid4().hex[:10]
    ns = {"prefix": f"t{tag}", "legacy": f"t{tag}:camera_frames"}
    yield ns
    keys = list(redis_raw.scan_iter(match=f"t{tag}*", count=1000))
    if keys:
        redis_raw.delete(*keys)


@pytest.fixture()
def make_client(space: dict, fake_server: Any) -> Generator[Any, None, None]:
    from shared.camera_service import CameraServiceClient

    url = urlparse(REDIS_URL or "redis://localhost:6379/0")
    made: list = []

    def _make(**kw: Any) -> Any:
        args: dict = dict(
            redis_host=url.hostname or "localhost",
            redis_port=url.port or 6379,
            redis_db=int((url.path or "/0").lstrip("/") or 0),
            redis_password=url.password,
            stream_name=space["legacy"],
            frames_prefix=space["prefix"],
        )
        args.update(kw)
        client = CameraServiceClient(**args)
        made.append(client)
        return client

    yield _make
    for client in made:
        client.close()
