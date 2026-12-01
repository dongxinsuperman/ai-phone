"""Harmony native HDC uses the same device lock as the existing native channels."""
import asyncio
import errno
import io
import json
import shlex
import struct
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from PIL import Image
from websockets.exceptions import ConnectionClosedOK
from websockets.legacy.server import serve

from ai_phone.agent import hdc_host
from ai_phone.agent.hdc_host import _firmware_tunnel, forward, pinned_handshake
from ai_phone.ai_connect import api, connect_client, hdc, hdc_proxy, unified
from ai_phone.ai_connect.agent_channel import NativeAgentChannel
from ai_phone.ai_connect.client_bundle import client_bundle
from ai_phone.ai_connect.hdc_ports import FIRMWARE_REQUEST, MAX_FIRMWARE_BYTES, PortStreams, frame
from ai_phone.server.hub import Hub
from ai_phone.server.models import Device
from ai_phone.shared import protocol as P
from ai_phone.shared.mobile_frame import build_frame


def test_activity_ignores_fragmented_hdc_control_frames():
    def packet(channel, payload):
        header = bytes((8, channel, 16, 2, 24, 0, 32, 9))
        return struct.pack("!2s2sBHI", b"HW", b"\0\0", 1, len(header), len(payload)) + header + payload

    tracker = hdc.Activity()
    heartbeats = packet(0, b"payload") * 2
    assert not any(tracker.feed(bytes((byte,))) for byte in heartbeats)
    closed = packet(17, b"command")
    prefix = closed[:-len(b"command")]
    assert not tracker.feed(prefix[:12])
    assert tracker.feed(prefix[12:]) == hdc.ActivityKind.RENEW
    assert not tracker.feed(b"command" + heartbeats)
    assert tracker.feed(heartbeats + closed) == hdc.ActivityKind.RENEW


def test_native_hdc_host_handshake_pins_one_device():
    banner = b"OHOS HDC\0\0\0H"
    padded = b"OHOS HDC\0\0\0W" + bytes(32)
    wire = pinned_handshake(padded, "USB001", banner)
    assert wire[4:16] == banner
    assert wire[16:48] == b"USB001".ljust(32, b"\0")
    with pytest.raises(ValueError):
        pinned_handshake(padded[:12] + b"USB002".ljust(32, b"\0"), "USB001", banner)


def test_hdc_zipapp_contains_the_local_proxy_responder():
    with ZipFile(io.BytesIO(client_bundle())) as bundle:
        assert "hdc_proxy.py" in bundle.namelist()


async def test_hdc_proxy_retries_an_ephemeral_udp_port_conflict(monkeypatch):
    loop = asyncio.get_running_loop()
    bind_marker = loop.create_datagram_endpoint
    start_server = asyncio.start_server
    listeners = []

    async def start(*args, **kwargs):
        listener = await start_server(*args, **kwargs)
        listeners.append(listener)
        return listener

    async def bind(*args, **kwargs):
        if len(listeners) == 1:
            raise OSError(errno.EADDRINUSE, "UDP port already in use")
        return await bind_marker(*args, **kwargs)

    monkeypatch.setattr(asyncio, "start_server", start)
    monkeypatch.setattr(loop, "create_datagram_endpoint", bind)
    server, marker = await hdc_proxy.listen_hdc_proxy(lambda _reader, writer: writer.close())
    try:
        failed, active = listeners
        assert not failed.is_serving()
        assert active is server and active.is_serving()
    finally:
        marker.close()
        server.close()
        await server.wait_closed()


async def test_hdc_connector_marks_its_port_before_tconn_and_keeps_tcp_bytes_native(monkeypatch):
    listening = asyncio.get_running_loop().create_future()
    destination = []
    hdc_calls = []
    remote_packets = []
    other_tcp_connections = []
    reader = writer = None

    async def local_hdc(*args, **_):
        hdc_calls.append(args)
        if args[:2] == ("hdc", "tconn"):
            address = args[2]
            assert await asyncio.to_thread(hdc_proxy.forwarded_hdc_targets, {address}) == {address}
            if args[-1] == "-remove" and reader is not None:
                assert await asyncio.wait_for(reader.read(), 1) == b""
            if not destination:
                destination.append(address)

        async def communicate():
            return (destination[0].encode(), b"") if args == ("hdc", "list", "targets") else (b"", b"")

        return SimpleNamespace(returncode=0, communicate=communicate)

    def report(result, **kwargs):
        if not kwargs.get("file"):
            listening.set_result(json.loads(result)["hdc_serial"])

    async def upstream(ws):
        remote_packets.append(await ws.recv())
        await ws.send(b"HW-reply")
        await ws.wait_closed()

    async def ordinary_device(_reader, writer):
        other_tcp_connections.append(True)
        writer.close()

    monkeypatch.setattr(connect_client.asyncio, "create_subprocess_exec", local_hdc)
    monkeypatch.setattr(connect_client, "print", report, raising=False)
    async with (
        serve(upstream, "127.0.0.1", 0) as remote,
        await asyncio.start_server(ordinary_device, "127.0.0.1", 0) as ordinary,
    ):
        instance = f"http://127.0.0.1:{remote.sockets[0].getsockname()[1]}"
        ordinary_address = f"127.0.0.1:{ordinary.sockets[0].getsockname()[1]}"
        lease = {"serial": "harmony-vm:managed", "token": "test", "native": {
            "protocol": "hdc-connect", "url": "/ws/ai-connect/sessions/test/hdc",
        }}
        connector = asyncio.create_task(connect_client.attach(instance, lease))
        try:
            address = await asyncio.wait_for(listening, 2)
            marked = await asyncio.to_thread(hdc_proxy.forwarded_hdc_targets, {address, ordinary_address, "USB"})
            assert marked == {address}
            assert not remote_packets and not other_tcp_connections

            host, _, port = address.partition(":")
            reader, writer = await asyncio.open_connection(host, int(port))
            writer.write(b"HW-native")
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(8), 2) == b"HW-reply"
            assert remote_packets == [b"HW-native"]
        finally:
            connector.cancel()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(connector, 2)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()

    assert hdc_calls == [("hdc", "tconn", address), ("hdc", "list", "targets"), ("hdc", "tconn", address, "-remove")]
    assert await asyncio.to_thread(hdc_proxy.forwarded_hdc_targets, {address}) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "upstream", "reply", "event"), [
    (b"help verbose", b"help verbose", b"native response", "request"),
    (b"bugreport report.txt", b"bugreport", b"native response", "request"),
    (b"list targets -v", None, b"USB001\n", "renew"),
    (b"wait", None, b"Wait for connected target is USB001\n", "renew"),
    (b"shell cat /proc/net/unix", b"shell cat /proc/net/unix", b"native response", "renew"),
    (b"shell cat /proc/1234/cmdline /proc/1234/stat",
     b"shell cat /proc/1234/cmdline /proc/1234/stat", b"native response", "renew"),
    (b"shell cat /proc/1234/cmdline /proc/1234/stat && true",
     b"shell cat /proc/1234/cmdline /proc/1234/stat && true", b"native response", "request"),
    (b"shell uitest uiInput click 4 5", b"shell uitest uiInput click 4 5", b"native response", "request"),
    (b"shell cat /proc/net/unix; echo x", b"shell cat /proc/net/unix; echo x", b"native response", "request"),
    (b"discover", None, b"[Fail] This command requires access to the HDC host\n", None),
    (FIRMWARE_REQUEST + json.dumps([["update", ""], ".zip", MAX_FIRMWARE_BYTES + 1]).encode(),
     None, "[Fail] HDC 固件文件超过单文件 32 GiB 上限\n".encode(), None),
])
async def test_native_hdc_forwards_target_commands_and_keeps_host_operations_scoped(
    monkeypatch, command, upstream, reply, event,
):
    def frame(data):
        return struct.pack("!I", len(data)) + data

    hello = b"OHOS HDC\0\0\0H" + bytes(32)
    incoming = iter([frame(hello) + frame(command + b"\0")])
    outgoing = []
    received = asyncio.get_running_loop().create_future()

    async def recv():
        return next(incoming)

    async def send(data):
        outgoing.append(data)

    async def wait_closed():
        await asyncio.Future()

    async def host(reader, writer):
        writer.write(frame(hello))
        await writer.drain()
        if upstream is None:
            received.set_result(await reader.read())
        else:
            target = frame(hello[:12] + b"USB001".ljust(32, b"\0"))
            length = len(target) + len(frame(upstream + b"\0"))
            received.set_result(await reader.readexactly(length))
            writer.write(frame(reply))
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(host, "127.0.0.1", 0) as listener:
        monkeypatch.setenv("OHOS_HDC_SERVER_PORT", str(listener.sockets[0].getsockname()[1]))
        peer = SimpleNamespace(recv=recv, send=send, wait_closed=wait_closed)
        await asyncio.wait_for(forward(peer, "USB001", renew_activity=True), 2)
        actual = await asyncio.wait_for(received, 2)
    expected = frame(hello[:12] + b"USB001".ljust(32, b"\0")) + frame(upstream + b"\0") if upstream else b""
    assert actual == expected
    assert outgoing == [frame(hello), *([event] if event else []), frame(reply)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("renew_activity", "event"), [(True, "renew"), (False, "request")])
async def test_host_hdc_port_forwarding_renews_during_setup_and_data(monkeypatch, renew_activity, event):
    clock = SimpleNamespace(now=10)
    sent, commands = [], []

    class Stream:
        def __init__(self, _peer, *, destination, activity):
            assert destination > 0
            self.activity = activity

        async def run(self):
            clock.now += 6
            await self.activity()

        async def close(self):
            pass

    def hdc_run(*command, serial, timeout):
        assert serial == "USB001" and timeout > 0
        commands.append(command)
        return "Forwardport result:OK" if len(commands) == 1 else "success"

    async def send(message):
        sent.append(message)

    monkeypatch.setattr(hdc_host, "PortStreams", Stream)
    monkeypatch.setattr(hdc_host, "hdc_run", hdc_run)
    monkeypatch.setattr(hdc_host, "time", SimpleNamespace(monotonic=lambda: clock.now))
    await hdc_host._port_tunnel(SimpleNamespace(send=send), "USB001", b"fport tcp:9000 tcp:9001",
                                renew_activity=renew_activity)
    mapping = commands[0]
    assert mapping[:2] == ("-p", "fport") and mapping[-1] == "tcp:9001"
    assert commands[1] == ("-p", "fport", "rm", *mapping[2:])
    assert sent == [event, hdc_host.PORT_READY, event]


@pytest.mark.asyncio
async def test_hdc_port_mapping_transfers_multiple_streams_and_closes_them_together():
    class Peer:
        def __init__(self):
            self.queue = asyncio.Queue()

        async def send(self, data):
            await self.other.queue.put(data)

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.queue.get()

    async def echo(reader, writer):
        try:
            while data := await reader.read(4096):
                writer.write(data.upper())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    client, agent = Peer(), Peer()
    client.other, agent.other = agent, client
    async with await asyncio.start_server(echo, "127.0.0.1", 0) as service:
        outgoing = PortStreams(client)
        incoming = PortStreams(agent, destination=service.sockets[0].getsockname()[1])
        running = [asyncio.create_task(outgoing.run()), asyncio.create_task(incoming.run())]
        open_streams = []
        try:
            async with await asyncio.start_server(outgoing.accept, "127.0.0.1", 0) as mapping:
                port = mapping.sockets[0].getsockname()[1]
                for _ in range(2):
                    open_streams.append(await asyncio.open_connection("127.0.0.1", port))
                for index, (_, writer) in enumerate(open_streams):
                    writer.write(f"channel{index}".encode())
                    await writer.drain()
                for index, (reader, _) in enumerate(open_streams):
                    assert await asyncio.wait_for(reader.readexactly(8), 2) == f"CHANNEL{index}".encode()
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            for reader, writer in open_streams:
                try:
                    assert await asyncio.wait_for(reader.read(), 2) == b""
                finally:
                    writer.close()
                    await writer.wait_closed()


@pytest.mark.asyncio
async def test_hdc_firmware_uses_only_transferred_bytes_and_cleans_up_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(hdc_host.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(hdc_host.shutil, "disk_usage", lambda _: SimpleNamespace(free=hdc_host._FIRMWARE_MIN_FREE + 3))
    frames = []
    messages = []

    async def send(data):
        messages.append(data)

    async def client_frame(limit):
        assert limit == 3
        return b"ota"

    async def drain():
        pass

    async def download():
        path = Path(frames[0].removeprefix(b"handshake")[4:].decode().split()[1].rstrip("\0"))
        assert path.name == "upload.zip" and path.read_bytes() == b"ota"
        frames.append(path)

    peer = SimpleNamespace(send=send)
    writer = SimpleNamespace(write=frames.append, drain=drain)
    await _firmware_tunnel(peer, writer, b"handshake", client_frame, download,
                           json.dumps([["update", ""], ".zip", 3]).encode())
    assert len(messages) == 2 and set(messages) == {"request"}
    assert not frames[1].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk", [b"", b"more bytes than declared"])
async def test_invalid_hdc_firmware_payload_discards_partial_upload(tmp_path, monkeypatch, chunk):
    monkeypatch.setattr(hdc_host.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(hdc_host.shutil, "disk_usage", lambda _: SimpleNamespace(free=hdc_host._FIRMWARE_MIN_FREE + 5))
    chunks = iter((b"ab", chunk))

    async def read(_limit):
        return next(chunks)

    async def send(_message):
        pass

    with pytest.raises(ValueError, match="声明大小或提前结束"):
        await _firmware_tunnel(SimpleNamespace(send=send), None, b"", read, None,
                               json.dumps([["update", ""], ".zip", 5]).encode())
    assert not list(tmp_path.iterdir()) and hdc_host._firmware_bytes_pending == 0


@pytest.mark.asyncio
async def test_overlapping_hdc_firmware_uploads_reserve_space_until_disconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(hdc_host.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(hdc_host.shutil, "disk_usage", lambda _: SimpleNamespace(free=hdc_host._FIRMWARE_MIN_FREE + 10))
    manifest = json.dumps([["update", ""], ".zip", 6]).encode()
    entered = asyncio.Event()

    async def read(_limit):
        entered.set()
        await asyncio.Future()

    first = asyncio.create_task(_firmware_tunnel(None, None, b"", read, None, manifest))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(ValueError, match="暂存空间不足"):
            await asyncio.wait_for(_firmware_tunnel(None, None, b"", read, None, manifest), 1)
        assert hdc_host._firmware_bytes_pending == 6
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    assert not list(tmp_path.iterdir()) and hdc_host._firmware_bytes_pending == 0


@pytest.mark.asyncio
async def test_hdc_connector_delivers_staging_rejection_during_upload(tmp_path):
    package = tmp_path / "update.zip"
    package.write_bytes(b"firmware")
    rejection = frame("[Fail] Agent 暂存空间不足，无法接收 HDC 固件\n".encode())
    sent, written = [], []
    delivered = asyncio.Event()

    class Peer:
        async def send(self, data):
            sent.append(data)
            if len(sent) > 1:
                await delivered.wait()
                raise ConnectionClosedOK(None, None)

        async def __aiter__(self):
            yield rejection

    async def drain():
        delivered.set()

    writer = SimpleNamespace(write=written.append, drain=drain)
    await asyncio.wait_for(connect_client.hdc_firmware(Peer(), asyncio.StreamReader(), writer, b"hello",
                                                     f"update {shlex.quote(str(package))}".encode()), 1)
    assert sent[0] == frame(b"hello") + frame(FIRMWARE_REQUEST + json.dumps([["update", ""], ".zip", 8]).encode())
    assert written == [rejection]


@pytest.mark.asyncio
@pytest.mark.parametrize("dual", [False, True])
@pytest.mark.parametrize("simulator", [False, True])
async def test_harmony_claim_is_bound_to_one_device(client, app, session, dual, simulator):
    hub = app.state.hub = Hub()
    serial = "harmony-vm:local" if simulator else "USB-HARMONY-001"
    transport, boot = "a" * 64, "b" * 64
    messages = []
    tapped = []
    shot = io.BytesIO()
    Image.new("RGB", (60, 90), "white").save(shot, format="PNG")

    async def send_json(msg):
        messages.append(msg)
        if msg["type"] == P.MSG_AI_DIRECT_REQUEST:
            host.resolve({"id": msg["id"], "binding": boot, "action_types": ["observe", "tap"]})
            return
        assert msg["type"] == P.MSG_MOBILE_SIMULATOR_OPERATION
        assert msg["binding"] == boot and msg["platform"] == "harmony" and msg["serial"] == serial
        fields = {name: msg[name] for name in ("serial", "platform", "request_id", "binding")}
        if msg["action"] == "tap":
            tapped.append([msg["x"], msg["y"]])
        else:
            assert msg["action"] == "observe"
            name = "Destination" if tapped else "Open page"
            fields.update(build_frame([{"role": "button", "name": name, "actions": ["tap"], "bounds": [3, 6, 55, 36]}],
                                      platform="harmony", width=60, height=90, png=shot.getvalue(),
                                      display={"width": 60, "height": 90}, recognize_screen_text=False))
        unified.resolve(hub, "agent", {"ok": True, **fields})

    connection = await hub.register_agent("agent", "host", "Darwin", SimpleNamespace(send_json=send_json), host_id="host")
    host = connection.native_channel = NativeAgentChannel(connection.ws)
    host.update({"hdc_devices": {serial: transport, "other-usb": "c" * 64}})
    caps = [P.CAP_MOBILE_SIMULATOR_OPERATIONS]
    if dual:
        caps.append(P.CAP_HARMONY_OBSERVATION)
    hub.set_agent_capabilities("agent", caps)
    await hub.set_devices("agent", {serial, "other-usb"})
    for device in (serial, "other-usb"):
        session.add(Device(serial=device, agent_id="agent", platform="harmony", status="online"))
        hub.set_device_readiness(device, {"ready": True})
    if simulator:
        hub.set_device_extra(serial, {"device_kind": "virtual", "is_virtual": True,
                                      "vm_platform": "harmony", "vm_instance_id": "local"})
    await session.commit()

    catalog = (await client.get(api.BASE + "/devices")).json()
    assert {row["serial"]: row["device_kind"] for row in catalog} == {
        serial: "virtual" if simulator else "physical", "other-usb": "physical",
    }
    assert not messages
    claim = await client.post(api.BASE + "/sessions", json={"serial": serial})
    assert claim.status_code == 201
    lease = claim.json()
    assert lease["native"]["protocol"] == ("hdc-connect" if simulator else "hdc-server")
    assert [(m["serial"], m["transport"], m["hdc_bind"]) for m in messages] == [(serial, transport, True)]
    assert (await client.post(api.BASE + "/sessions", json={"serial": serial})).status_code == 409
    other = await client.post(api.BASE + "/sessions", json={"serial": "other-usb"})
    assert other.status_code == 201
    other_lease = other.json()
    assert other_lease["session_id"] != lease["session_id"]
    holders = {"Authorization": "Bearer " + lease["token"]}
    native = api.state(app).leases[lease["session_id"]]
    assert native.unified_target.binding == boot
    if dual:
        observe, act = (lease["api"][key] for key in ("observe", "act"))
        frame = (await client.get(observe, headers=holders)).json()
        target, = frame["targets"]
        assert frame["screenshot"]["annotated"] and frame["screen_texts"] == []
        tap = {"action": "tap", "frame_id": frame["frame_id"], "target": target["id"]}
        executed = (await client.post(act, headers=holders, json=tap)).json()
        updated = executed["observation"]
        assert executed["action_status"] == "executed" and tapped == [target["point"]]
        assert updated["frame_id"] != frame["frame_id"] and updated["targets"][0]["name"] == "Destination"
        await api.state(app).activity(native, app.state.lock_store, hub)
        tap.update(frame_id=updated["frame_id"], target=updated["targets"][0]["id"])
        assert (await client.post(act, headers=holders, json=tap)).status_code == 409
    else:
        assert lease["api"] == {}
    assert (await client.delete(lease["release"], headers=holders)).status_code == 204
    assert (await client.get(lease["session"], headers=holders)).status_code == 410
    other_headers = {"Authorization": "Bearer " + other_lease["token"]}
    assert (await client.get(other_lease["session"], headers=other_headers)).status_code == 200
    assert (await client.delete(other_lease["release"], headers=other_headers)).status_code == 204
    if dual:
        assert (await client.get(observe, headers=holders)).status_code == 410
