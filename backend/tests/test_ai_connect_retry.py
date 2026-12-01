"""The local connector shares cooldown among native client sockets."""
import asyncio
import json
from contextlib import asynccontextmanager
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from websockets.legacy.server import serve

from ai_phone.ai_connect import api, connect_client


@pytest.mark.parametrize("first_failure", ["1013", "handshake"])
async def test_connector_suppresses_retry_bursts_and_recovers(monkeypatch, first_failure):
    clock = SimpleNamespace(now=30.0)
    monkeypatch.setattr(connect_client, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(connect_client.random, "uniform", lambda *_: 0)
    listening = asyncio.get_running_loop().create_future()
    probe_started, release_probe = asyncio.Event(), asyncio.Event()
    attempts = []

    def report(result, **kwargs):
        if not kwargs.get("file"):
            listening.set_result(json.loads(result)["web_inspector"])

    monkeypatch.setattr(connect_client, "print", report, raising=False)

    async def handshake(_path, _headers):
        attempts.append(1)
        if len(attempts) == 1 and first_failure == "handshake":
            return HTTPStatus.SERVICE_UNAVAILABLE, [], b"temporary failure"
        return None

    async def upstream(ws):
        attempt = len(attempts)
        if attempt in (1, 3):
            await ws.close(code=1013, reason="host temporarily unavailable")
        elif attempt == 2:
            probe_started.set()
            await release_probe.wait()
            assert await ws.recv() == b"probe"
            await ws.send(b"connected")
            await ws.wait_closed()
        else:
            await ws.close(code=1008, reason="lease ended")

    async with serve(upstream, "127.0.0.1", 0, process_request=handshake) as remote:
        base = f"http://127.0.0.1:{remote.sockets[0].getsockname()[1]}"
        lease = {"serial": "test", "token": "test", "native": {
            "web_inspector": {"url": "/ws/ai-connect/sessions/test/webkit"},
        }}
        connector = asyncio.create_task(connect_client.attach(base, lease, web_inspector=True))
        try:
            host, _, port = (await asyncio.wait_for(listening, 2)).partition(":")

            @asynccontextmanager
            async def dial(payload=b""):
                reader, writer = await asyncio.open_connection(host, int(port))
                try:
                    if payload:
                        writer.write(payload)
                        await writer.drain()
                    yield reader
                finally:
                    writer.close()
                    await writer.wait_closed()

            async def closed():
                async with dial() as reader:
                    assert await asyncio.wait_for(reader.read(), 2) == b""

            await closed()
            await asyncio.gather(*(closed() for _ in range(8)))
            assert len(attempts) == 1

            clock.now += .25
            async with dial(b"probe") as recovering:
                await asyncio.wait_for(probe_started.wait(), 2)
                await asyncio.gather(*(closed() for _ in range(8)))
                assert len(attempts) == 2  # HTTP upgrade hasn't established the device connection yet.
                release_probe.set()
                assert await asyncio.wait_for(recovering.readexactly(9), 2) == b"connected"
                await closed()  # A new outage after the probe succeeded.
                assert len(attempts) == 3
                clock.now += .25  # The failure count reset to the first delay.
                await closed()
                assert len(attempts) == 4
                await asyncio.wait_for(connector, 2)  # 1008 still terminates the lease connector.
        finally:
            release_probe.set()
            connector.cancel()
            await asyncio.gather(connector, return_exceptions=True)


def test_retry_backoff_is_bounded_and_ignores_an_already_counted_failure(monkeypatch):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(connect_client, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(connect_client.random, "uniform", lambda *_: .1)
    retry = connect_client._TunnelRetry()
    for base in (.25, .5, 1, 2, 2):
        generation = retry.begin()
        assert generation is not None
        retry.failed(generation)
        next_probe = retry.retry_at
        retry.failed(generation)
        assert retry.retry_at == next_probe == pytest.approx(clock.now + .9 * base)
        assert retry.begin() is None
        clock.now = next_probe


async def test_unavailable_routes_aggregate_1013_without_changing_the_close(app, monkeypatch):
    direct = api.state(app)
    records = []
    reported = asyncio.Event()

    def log(entry):
        records.append(entry.record["extra"])
        reported.set()

    def unavailable(*_):
        raise HTTPException(503)

    monkeypatch.setattr(direct, "lookup", lambda *_: object())
    for check in ("check_device", "check_hdc_device", "check_wda_device"):
        monkeypatch.setattr(direct, check, unavailable)
    monkeypatch.setattr(api, "_UNAVAILABLE_LOG_INTERVAL", .01)

    class Socket:
        def __init__(self):
            self.app = app
            self.accepted = False

        async def accept(self):
            self.accepted = True

        async def close(self, code, reason):
            assert self.accepted and code == 1013 and "temporarily unavailable" in reason

    sink = api.logger.add(log, filter=lambda rec: rec["extra"].get("close_code") == 1013)
    try:
        for route, count in ((api.native_socket, 20), (api.native_hdc_socket, 4), (api.native_webkit_socket, 2)):
            for _ in range(count):
                await route("test", Socket())
        await asyncio.wait_for(reported.wait(), 1)
    finally:
        api.logger.remove(sink)
    assert records == [{"close_code": 1013, "counts": {"adb": 20, "hdc": 4, "webkit": 2}}]
