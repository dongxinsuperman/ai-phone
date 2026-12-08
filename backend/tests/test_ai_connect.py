"""Regression boundaries where direct access meets the shared device lock."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_phone.ai_connect import api
from ai_phone.ai_connect.agent_channel import NativeAgentChannel
from ai_phone.ai_connect.android import allowed_service, hardware_serial
from ai_phone.agent import native_direct
from ai_phone.agent.ws_client import AgentWSClient
from ai_phone.server.db import get_session_factory
from ai_phone.server.hub import Hub
from ai_phone.server.lockstore import LockConflict
from ai_phone.server.models import Device
from ai_phone.server.ws.agent_ws import _apply_device_snapshot, _dispatch, _on_disconnect
from ai_phone.shared import protocol as P


class ObservingAgent:
    def __init__(self, hub, agent_id="agent"):
        self.hub = hub
        self.agent_id = agent_id

    async def send_json(self, message):
        assert message["action"] == "bind"
        api.unified.resolve(self.hub, self.agent_id, {**message, "ok": True, "android_observation": 1,
                                                     "transport": {"A": 1, "B": 2}[message["serial"]]})


@pytest.mark.asyncio
async def test_direct_claim_is_scoped_and_revoked(client, app, session):
    direct = api.state(app)
    hub = app.state.hub = Hub()
    conn = await hub.register_agent("agent", "mac", "Darwin", ObservingAgent(hub), host_id="usb-host")
    hub.set_agent_capabilities("agent", [P.CAP_UNIFIED_OPERATIONS])
    await hub.set_devices("agent", {"A", "B"})
    for serial in ("A", "B"):
        session.add(Device(serial=serial, agent_id="agent", platform="android", status="online"))
        hub.set_device_readiness(serial, {"ready": True})
    await session.commit()
    host = conn.native_channel = NativeAgentChannel(conn.ws)
    host.devices["A"] = 1
    devices = (await client.get(api.BASE + "/devices")).json()
    assert [(row["serial"], row["status"]) for row in devices] == [("A", "available")]
    assert not direct.leases and app.state.lock_store.peek("A") is None
    claim = api.BASE + "/sessions"
    assert (await client.post(claim, json={"serial": "B"})).status_code == 409
    lock = await app.state.lock_store.acquire("A", "feature", "job")
    assert (await client.post(claim, json={"serial": "A"})).status_code == 409
    assert not direct.leases
    await app.state.lock_store.release("A", lock.token)
    response = await client.post(claim, json={"serial": "A"})
    assert response.status_code == 201
    body = response.json()
    held = {"Authorization": "Bearer " + body["token"]}
    assert body["session"] == f"{api.BASE}/sessions/{body['session_id']}"
    assert (await client.get(body["session"])).status_code == 403
    assert (await client.delete(body["release"], headers={"Authorization": "Bearer " + body["session_id"]})).status_code == 403
    assert (await client.post(claim, headers=held, json={"serial": "B"})).status_code == 409
    assert app.state.lock_store.peek("A").token != body["token"]
    screenshot = body["session"] + "/screenshot"  # Legacy raw USB route
    native = body["session"] + "/adb"  # Previously distributed prototype clients.
    assert (await client.get(screenshot)).status_code == 403
    assert (await client.post(native, headers=held, json={"service": "host:devices"})).status_code == 400
    conn.native_channel = None
    assert (await client.get(screenshot, headers=held)).status_code == 503
    temporarily_offline = SimpleNamespace(app=app, headers={"authorization": "Bearer " + body["token"]},
                                          accept=AsyncMock(), close=AsyncMock())
    await api.native_socket(body["session"].split("/")[-1], temporarily_offline)
    assert temporarily_offline.close.await_args.kwargs["code"] == 1013
    conn.native_channel = host
    assert body["expires_in"] == 1800 and body["native"]["protocol"] == "adb-connect"
    assert (await client.get(body["session"], headers=held)).status_code == 200
    started = asyncio.Event()
    ended = asyncio.Event()

    async def call(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    host.call = call
    active = asyncio.create_task(client.post(native, headers=held, json={"service": "shell:id"}))
    await asyncio.wait_for(started.wait(), 2)
    assert (await client.delete(body["release"], headers=held)).status_code == 204
    assert ended.is_set() and (await active).status_code == 410
    assert app.state.lock_store.peek("A") is None
    assert (await client.get(screenshot, headers=held)).status_code == 410
    assert (await client.post(native, headers=held, json={"service": "shell:id"})).status_code == 410

    # An old direct session must never operate on a replacement USB connection
    # or release a lock subsequently acquired by the existing scheduler.
    rebound = (await client.post(claim, json={"serial": "A"})).json()
    access = {"Authorization": "Bearer " + rebound["token"]}
    assert rebound["session_id"] != body["session_id"] and rebound["token"] != body["token"]
    assert (await client.delete(body["release"], headers=held)).status_code == 410
    assert (await client.get(rebound["session"], headers=held)).status_code == 403
    assert (await client.get(rebound["session"], headers=access)).status_code == 200
    changed_lease = direct.leases[rebound["session_id"]]
    host.devices["A"] = 2
    assert (await client.get(rebound["session"] + "/screenshot", headers=access)).status_code == 409
    await changed_lease.return_task
    store = app.state.lock_store
    assert store.peek("A") is None
    replacement = await store.acquire("A", "feature", "job")
    assert (await client.get(rebound["session"] + "/screenshot", headers=access)).status_code == 410
    assert (await client.delete(rebound["release"], headers=access)).status_code == 410
    assert store.peek("A").token == replacement.token


@pytest.mark.asyncio
async def test_clean_client_can_read_guide_and_discover_without_occupying(client, app):
    guide = await client.get(api.BASE + "/guide")
    assert guide.status_code == 200
    intro = guide.text.split("查看与领取", 1)[0]
    assert "只粘贴接入说明或发来本指南链接" in intro
    assert "先实际查询 GET /api/ai-connect/devices" in intro
    assert "想用哪台设备" in intro
    assert "Web 顶部打开「虚拟机」（/virtual-machines）" in intro
    assert "也可以使用独立的 AI Phone CLI 创建模拟器" in intro
    assert "https://github.com/dongxinsuperman/aiphone-cli" in intro
    assert "aiphone vm" not in intro and "AIPHONE_BASE_URL" not in intro
    assert 'webkit-connect.pyz "$INSTANCE" lease.json --web-inspector' in guide.text
    assert "hdc fport、rport、reconnect" in guide.text
    assert "sideload、update、flash" in guide.text and "32 GiB" in guide.text
    catalog = await client.get(api.BASE + "/devices")
    assert catalog.status_code == 200 and catalog.json() == []
    assert (await client.post(api.BASE + "/sessions", json={"serial": "unknown"})).status_code == 409
    assert not api.state(app).leases
    for path in ("/pair", "/access", "/access/instance-key"):
        assert (await client.post(api.BASE + path)).status_code == 410


def test_only_device_shell_services():
    assert allowed_service("shell,v2,raw:am start -a android.settings.SETTINGS")
    assert allowed_service("exec:screencap -p")
    for name in ["host:kill", "host:tport:serial:B", "tcp:5037", "shell,v2,pty:ls", "shell:", "shell:ls\0host:kill"]:
        assert not allowed_service(name)


@pytest.mark.asyncio
async def test_android_catalog_reports_device_kind_and_requires_network_identity(client, app, session):
    hub = app.state.hub = Hub()
    conn = await hub.register_agent("agent", "mac", "Darwin", SimpleNamespace(), host_id="host")
    host = conn.native_channel = NativeAgentChannel(conn)
    host.devices = {"usb": 1, "emulator-5554": 2, "192.0.2.1:5555": 3, "192.0.2.2:5555": 4,
                    "192.0.2.3:5555": 5}
    await hub.set_devices("agent", set(host.devices))
    for serial in host.devices:
        hub.set_device_readiness(serial, {"ready": True})
        session.add(Device(serial=serial, agent_id="agent", platform="android", status="online"))
    hub.set_device_extra("192.0.2.1:5555", {"adb_hardware_serial": "hardware-serial"})
    hub.set_device_extra("192.0.2.2:5555", {"adb_hardware_serial": "0123456789ABCDEF"})
    await session.commit()

    rows = (await client.get(api.BASE + "/devices")).json()
    assert {row["serial"]: row["device_kind"] for row in rows} == {
        "usb": "physical", "emulator-5554": "virtual", "192.0.2.1:5555": "physical",
    }
    assert hardware_serial("0123456789ABcdef") is None
    assert hardware_serial("1234567890") is None
    assert hardware_serial("hardware-serial") == "hardware-serial"


@pytest.mark.asyncio
async def test_openapi_advertises_current_native_endpoints(app):
    paths = app.openapi()["paths"]
    assert api.BASE + "/sessions/{ident}/screen" in paths
    assert api.BASE + "/adb-connect.pyz" in paths
    for retired_path in ("/sessions/{ident}/adb", "/sessions/{ident}/screenshot", "/adb-client.py"):
        assert api.BASE + retired_path not in paths
    wda_operations = paths[api.BASE + "/sessions/{ident}/wda/{command}"]
    assert set(wda_operations) == {"get", "head", "post", "put", "patch", "delete", "options", "trace"}
    assert len({operation["operationId"] for operation in wda_operations.values()}) == len(wda_operations)


@pytest.mark.asyncio
async def test_device_inventory_removes_stale_android_alias_without_releasing_feature_lock(app):
    hub = Hub()
    store = hub.vm_lock_store = app.state.lock_store
    address = "192.0.2.1:5555"
    original = await hub.register_agent("agent", "mac", "Darwin", SimpleNamespace(), host_id="mac-host")

    async def report(devices):
        return await _apply_device_snapshot(hub, original, devices)

    def android(serial, identity, status="online"):
        return {"serial": serial, "platform": "android", "status": status,
                "extra": {"adb_hardware_serial": identity}}

    usb = android("usb", "device-a")
    network = android(address, "device-a")
    await report([usb, network])
    feature = await store.acquire("usb", "feature", "job")
    assert store.peek(address) is feature

    await report([usb, android(address, "device-a", status="offline")])
    assert store.peek(address) is None
    await report([usb, network])
    assert store.peek(address) is feature
    await report([usb])
    assert store.peek(address) is None
    await report([usb, android(address, None)])
    assert store.peek(address) is None
    await report([usb, network])
    assert store.peek(address) is feature

    contender = await hub.register_agent("other", "windows", "Windows", SimpleNamespace(), host_id="win-host")
    replacement = android(address, "device-b")
    assert await _apply_device_snapshot(hub, contender, [replacement]) == set()
    assert not contender.serials and hub.agent_id_for_serial(address) == original.agent_id
    async with get_session_factory()() as session:
        assert (await session.get(Device, address)).agent_id == original.agent_id
    assert hub.get_device_extra(address)["adb_hardware_serial"] == "device-a"
    assert store.peek(address) is feature

    await report([usb])
    assert store.peek(address) is None
    assert await _apply_device_snapshot(hub, contender, [network]) == set()
    assert await _apply_device_snapshot(hub, contender, [replacement]) == {address}
    other = await store.acquire(address, "direct", "session")
    await _on_disconnect(hub, store, original.agent_id, ws=original.ws)
    assert hub.agent_id_for_serial(address) == "other"
    assert await store.heartbeat("usb", feature.token) is feature
    store.set_device_identity("usb-b", "android:device-b")
    assert store.peek("usb-b") is other
    await store.release(address, other.token)
    feature_b = await store.acquire("usb-b", "feature-b", "job")
    assert store.peek(address) is feature_b
    await hub.unregister_agent("other")
    assert store.peek(address) is None
    assert await store.release("usb", feature.token)


@pytest.mark.parametrize("serial", ["192.0.2.10:5555", "emulator-5554", "127.0.0.1:7555"])
async def test_device_telemetry_and_mirror_only_follow_the_admitted_agent(app, serial):
    hub = Hub()
    store = hub.vm_lock_store = app.state.lock_store
    a = await hub.register_agent("a", "a", "test", SimpleNamespace(send_json=AsyncMock()), host_id="mac-a")
    b = await hub.register_agent("b", "b", "test", SimpleNamespace(send_json=AsyncMock()), host_id="mac-b")
    browser = AsyncMock()
    await hub.subscribe(serial, browser)

    def report(model):
        return {"type": P.MSG_HELLO, "devices": [{"serial": serial, "platform": "android", "model": model}]}

    await _dispatch(hub, store, "a", report("A"))
    a.ws.send_json.assert_awaited_once_with({"type": P.MSG_START_MIRROR, "serial": serial})
    await _dispatch(hub, store, "a", {"type": P.MSG_DEVICE_READINESS, "serial": serial, "ready": True})
    browser.send_json.reset_mock()

    await _dispatch(hub, store, "b", report("B"))
    for kind in (P.MSG_DEVICE_UPDATE, P.MSG_DEVICE_READINESS, P.MSG_DEVICE_STATUS, P.MSG_FRAME,
                 P.MSG_MIRROR_JPEG, P.MSG_VIDEO_INIT, P.MSG_VIDEO_SEGMENT):
        await _dispatch(hub, store, "b", {"type": kind, "serial": serial, "status": "offline", "ready": False})
    browser.send_json.assert_not_awaited()
    b.ws.send_json.assert_not_awaited()
    await _on_disconnect(hub, store, "b", ws=b.ws)
    assert not b.serials and hub.owns_device(a, serial)
    assert hub.get_device_extra(serial)["readiness"]["ready"]
    async with get_session_factory()() as session:
        device = await session.get(Device, serial)
        assert (device.agent_id, device.model, device.status) == ("a", "A", "online")


@pytest.mark.parametrize("held_by", ["run", "direct"])
async def test_lost_route_stays_with_original_host_until_occupation_ends(app, held_by):
    hub = Hub()
    store = hub.vm_lock_store = app.state.lock_store
    serial = "192.0.2.10:5555"
    report = [{"serial": serial, "platform": "android", "extra": {"adb_hardware_serial": "phone-a"}}]
    a = await hub.register_agent("a", "a", "test", object(), host_id="host-a")
    b = await hub.register_agent("b", "b", "test", object(), host_id="host-b")
    assert await _apply_device_snapshot(hub, a, report) == {serial}
    if held_by == "run":
        await hub.bind_run("run", "a", serial=serial)
        assert store.peek(serial) is None  # an active Run can outlive a browser lock
    else:
        held = await store.acquire(serial, "direct", "session")
    await hub.unregister_agent("a")

    assert await _apply_device_snapshot(hub, b, report) == set()
    assert hub.agent_id_for_serial(serial) is None
    if held_by == "run":
        await hub.unbind_run("run")
    else:
        assert store.peek(serial) is held
        await store.release(serial, held.token)
    assert await _apply_device_snapshot(hub, b, report) == {serial}
    assert hub.owns_device(b, serial)
    async with get_session_factory()() as session:
        assert (await session.get(Device, serial)).agent_id == "b"


async def test_concurrent_agent_reconnect_preserves_the_newest_committed_inventory(app):
    hub = Hub()
    store = hub.vm_lock_store = app.state.lock_store
    initial_close, finish_close = asyncio.Event(), asyncio.Event()

    async def close_initial(**_):
        initial_close.set()
        await finish_close.wait()

    a = await hub.register_agent("a", "a", "test", SimpleNamespace(close=close_initial), host_id="host-a")
    b = await hub.register_agent("b", "b", "test", object(), host_id="host-b")
    serial = "192.0.2.10:5555"

    def report(model):
        return [{"serial": serial, "platform": "android", "model": model, "extra": {"reason": model}}]

    await _apply_device_snapshot(hub, a, report("first"))
    second = asyncio.create_task(hub.register_agent(
        "a", "a", "test", SimpleNamespace(close=AsyncMock()), host_id="host-a",
    ))
    try:
        await asyncio.wait_for(initial_close.wait(), 1)
        assert hub.agent_id_for_serial(serial) is None  # reserved until a fresh hello commits
        assert await _apply_device_snapshot(hub, b, report("contender")) == set()
        latest = await hub.register_agent("a", "a", "test", object(), host_id="host-a")
        assert await _apply_device_snapshot(hub, latest, report("latest")) == {serial}
    finally:
        finish_close.set()
        middle = await second

    await _dispatch(hub, store, "a", {"type": P.MSG_HELLO, "devices": report("late snapshot")}, conn=middle)
    await _dispatch(hub, store, "a", {"type": P.MSG_DEVICE_UPDATE, "serial": serial, "status": "offline"}, conn=a)
    await _on_disconnect(hub, store, "a", ws=a.ws)
    await _on_disconnect(hub, store, "a", ws=middle.ws)
    assert hub.owns_device(latest, serial) and hub.get_device_extra(serial)["reason"] == "latest"
    async with get_session_factory()() as session:
        device = await session.get(Device, serial)
        assert (device.agent_id, device.model, device.status) == ("a", "latest", "online")


async def test_usb_and_network_routes_share_the_physical_lock_across_agents(client, app):
    hub = app.state.hub = Hub()
    store = hub.vm_lock_store = app.state.lock_store
    usb = "usb-serial"
    network = "192.0.2.10:5555"
    for agent_id, serial in (("usb-agent", usb), ("net-agent", network)):
        conn = await hub.register_agent(agent_id, agent_id, "test", object(), host_id=agent_id)
        conn.native_channel = NativeAgentChannel(conn)
        await _apply_device_snapshot(hub, conn, [{"serial": serial, "platform": "android",
                                                 "extra": {"adb_hardware_serial": "same-phone"}}])
        await _dispatch(hub, store, agent_id, {"type": P.MSG_AI_DIRECT_INVENTORY, "devices": {serial: 1}})
        await _dispatch(hub, store, agent_id, {"type": P.MSG_DEVICE_READINESS, "serial": serial, "ready": True})

    feature = await store.acquire(usb, "feature", "job")
    claim_url = api.BASE + "/sessions"
    resp = await client.post(claim_url, json={"serial": network})
    assert resp.status_code == 409 and "使用中" in resp.json()["detail"]
    await store.release(usb, feature.token)
    resp = await client.post(claim_url, json={"serial": network})
    assert resp.status_code == 201
    with pytest.raises(LockConflict):
        await store.acquire(usb, "feature", "job")
    session = resp.json()
    assert (await client.delete(session["release"], headers={"Authorization": "Bearer " + session["token"]})).status_code == 204
    assert store.peek(usb) is None and store.peek(network) is None


async def test_fresh_snapshot_and_readiness_restore_availability_after_usb_moves(client, app):
    hub = app.state.hub = Hub()
    store = hub.vm_lock_store = app.state.lock_store
    serial = "usb-serial"
    snapshot = {"type": P.MSG_HELLO, "devices": [{"serial": serial, "platform": "android"}]}
    ready = {"type": P.MSG_DEVICE_READINESS, "serial": serial, "ready": True}
    for agent_id in ("a", "b"):
        conn = await hub.register_agent(agent_id, agent_id, "test", object(), host_id=agent_id)
        conn.native_channel = NativeAgentChannel(conn)
        await _dispatch(hub, store, agent_id, snapshot)
        await _dispatch(hub, store, agent_id, {"type": P.MSG_AI_DIRECT_INVENTORY, "devices": {serial: 1}})
        await _dispatch(hub, store, agent_id, ready)
    assert hub.agent_id_for_serial(serial) == "a"

    await _dispatch(hub, store, "a", {"type": P.MSG_HELLO, "devices": []})
    assert (await client.get("/api/devices/available")).json() == []
    await _dispatch(hub, store, "b", snapshot)
    assert hub.agent_id_for_serial(serial) == "b"
    assert (await client.get("/api/devices/available")).json() == []
    assert (await client.get(api.BASE + "/devices")).json() == []
    await _dispatch(hub, store, "b", ready)
    assert [row["serial"] for row in (await client.get("/api/devices/available")).json()] == [serial]
    assert (await client.post(api.BASE + "/sessions", json={"serial": serial})).status_code == 201


@pytest.mark.asyncio
async def test_agent_advertises_native_transports_from_its_online_device_snapshot(monkeypatch):
    client = AgentWSClient("ws://localhost/ws/agent", "test", "agent", "mac")
    client._last_devices = [
        {"serial": "emulator-5554", "platform": "android", "status": "online"},
        {"serial": "offline-android", "platform": "android", "status": "offline"},
        {"serial": "iphone", "platform": "ios", "status": "online"},
        {"serial": "simulator", "platform": "ios_sim", "status": "online"},
    ]
    native = native_direct.NativeDeviceAccess(client)
    sent = []

    async def android(serials):
        assert serials == {"emulator-5554"}
        return {"emulator-5554": 7}

    async def usb(serials):
        assert serials == {"iphone"}
        return {"iphone": SimpleNamespace(devid=8)}

    async def simulators(serials):
        assert serials == {"simulator"}
        return {"simulator": (8370, "a" * 64)}

    async def send(payload):
        sent.append(payload)
        return True

    monkeypatch.setattr(native, "android_inventory", android)
    monkeypatch.setattr(native, "usb_inventory", usb)
    monkeypatch.setattr(native, "simulator_inventory", simulators)
    monkeypatch.setattr(client, "send", send)
    await native.refresh_inventory(client)
    await native.inventory_task
    await native.refresh_inventory(client, {"emulator-5554", "iphone", "simulator"})
    await native.inventory_task
    assert sent == [{"type": P.MSG_AI_DIRECT_INVENTORY, "devices": {"emulator-5554": 7},
                     "wda_devices": {"iphone": 8}, "wda_simulators": {"simulator": "a" * 64},
                     "hdc_devices": {}}]


@pytest.mark.asyncio
async def test_agent_inventory_retries_new_snapshot_and_isolates_hdc_errors(monkeypatch):
    client = AgentWSClient("ws://localhost/ws/agent", "test", "agent", "mac")
    native = native_direct.NativeDeviceAccess(client)
    started = asyncio.Event()
    proceed = asyncio.Event()
    sent = []

    def device(serial):
        return {"serial": serial, "platform": "android", "status": "online"}

    async def android(serials):
        if serials == {"first"}:
            started.set()
            await proceed.wait()
        return {serial: 1 for serial in serials}

    def hdc(_serials):
        raise RuntimeError("HDC inventory unavailable")

    async def send(payload):
        sent.append(payload)
        return True

    monkeypatch.setattr(native, "android_inventory", android)
    monkeypatch.setattr(native_direct.harmony_native, "inventory", hdc)
    monkeypatch.setattr(client, "send", send)
    client._last_devices = [device("first"), {"serial": "hdc", "platform": "harmony", "status": "online"}]
    await native.refresh_inventory(client)
    try:
        await asyncio.wait_for(started.wait(), 1)
        client._last_devices.append(device("second"))
        await native.refresh_inventory(client)
        proceed.set()
        await asyncio.wait_for(native.inventory_task, 1)
        assert [packet["devices"] for packet in sent] == [{"first": 1}, {"first": 1, "second": 1}]
        assert all(packet["hdc_devices"] == {} for packet in sent)
    finally:
        await native.disconnected(client)


@pytest.mark.asyncio
async def test_native_and_feature_writes_share_agent_socket_and_waiters_cannot_cross_reconnect():
    hub = Hub()
    entered = asyncio.Event()
    resume = asyncio.Event()
    sent = []

    async def send_json(payload):
        sent.append(payload["type"])
        if payload["type"] == "feature":
            entered.set()
            await resume.wait()

    async def close(**_):
        pass

    conn = await hub.register_agent("agent", "mac", "Darwin", SimpleNamespace(send_json=send_json, close=close))
    direct = conn.native_channel = NativeAgentChannel(conn)

    async def queue_writes():
        entered.clear()
        resume.clear()
        feature = asyncio.create_task(hub.send_to_agent("agent", {"type": "feature"}))
        await asyncio.wait_for(entered.wait(), 1)
        native = asyncio.create_task(direct.send(id="native"))
        await asyncio.sleep(0)
        return feature, native

    feature, native = await queue_writes()
    try:
        assert sent == ["feature"]
    finally:
        resume.set()
        assert await feature
        await native
    assert sent == ["feature", P.MSG_AI_DIRECT_REQUEST]

    feature, native = await queue_writes()
    try:
        await hub.register_agent("agent", "mac", "Darwin", SimpleNamespace(send_json=send_json))
    finally:
        resume.set()
        await feature
        with pytest.raises(RuntimeError, match="已断开"):
            await native
    assert await hub.send_to_agent("agent", {"type": "new"})
    assert sent == ["feature", P.MSG_AI_DIRECT_REQUEST, "feature", "new"]


@pytest.mark.asyncio
async def test_native_tunnels_route_to_two_agents_and_revoke_one_phone(client, app, session):
    from ai_phone.server.api._deps import lock_store

    class Socket:
        def __init__(self, headers=None):
            self.app = app
            self.headers = headers or {}
            self.incoming = asyncio.Queue()
            self.sent = asyncio.Queue()
            self.closed = asyncio.Event()

        async def accept(self):
            pass

        async def close(self, **kwargs):
            self.closed.set()

        async def receive(self):
            return await self.incoming.get()

        async def send_bytes(self, data):
            await self.sent.put(data)

    direct = api.state(app)
    hub = app.state.hub = Hub()
    store = app.state.lock_store
    peers = {}
    peer_tasks = []

    class NativeSocket(ObservingAgent):
        async def send_json(self, msg):
            if msg["type"] != P.MSG_AI_DIRECT_REQUEST:
                return await super().send_json(msg)
            if msg.get("cancel"):
                await _dispatch(hub, store, self.agent_id, {
                    "type": P.MSG_AI_DIRECT_RESULT, "id": msg["id"], "closed": True,
                })
                return
            assert msg["serial"] == self.agent_id
            ticket = msg["native_ticket"]
            peer = Socket({"authorization": "Bearer " + ticket})
            peers[self.agent_id] = peer
            peer_tasks.append(asyncio.create_task(api.agent_pipe(peer)))
            await asyncio.sleep(0)
            assert ticket not in direct.tickets

    for serial, transport in (("A", 1), ("B", 2)):
        socket = NativeSocket(hub, serial)
        conn = await hub.register_agent(serial, serial, "Darwin", socket, host_id="host-" + serial)
        conn.native_channel = NativeAgentChannel(socket)
        hub.set_agent_capabilities(serial, [P.CAP_AI_DIRECT_NATIVE])
        await hub.set_devices(serial, {serial})
        hub.set_device_readiness(serial, {"ready": True})
        session.add(Device(serial=serial, agent_id=serial, platform="android", status="online"))
        await _dispatch(hub, store, serial, {"type": P.MSG_AI_DIRECT_INVENTORY, "devices": {serial: transport}})
    await session.commit()
    leases, owners, clients, tasks = {}, {}, {}, []
    for serial in ("A", "B"):
        body = (await client.post(api.BASE + "/sessions", json={"serial": serial})).json()
        assert body["api"] == {}
        ident = body["session"].split("/")[-1]
        leases[serial] = direct.leases[ident]
        owners[serial] = {"authorization": "Bearer " + body["token"]}
        sock = clients[serial] = Socket(owners[serial])
        tasks.append(asyncio.create_task(api.native_socket(ident, sock)))
        await sock.incoming.put({"type": "websocket.receive", "bytes": b"device stream"})
        while serial not in peers:
            await asyncio.sleep(0)
        assert await asyncio.wait_for(peers[serial].sent.get(), 1) == b"device stream"

    lease_a, lease_b = leases["A"], leases["B"]
    stamp_b = lease_b.expires
    path_a = api.BASE + "/sessions/" + next(k for k, v in direct.leases.items() if v is lease_a)
    # Status and an idle connected socket never renew. A device request on either
    # entry renews the same canonical lock, independently of the other phone.
    before = lease_a.expires
    assert (await client.get(path_a, headers=owners["A"])).status_code == 200
    assert lease_a.expires == before
    wrong_phone = Socket(owners["B"])
    await api.native_socket(path_a.split("/")[-1], wrong_phone)
    assert wrong_phone.closed.is_set() and lease_a.expires == before
    await peers["A"].incoming.put({"type": "websocket.receive", "text": "request"})
    await peers["A"].incoming.put({"type": "websocket.receive", "bytes": b"ok"})
    assert await asyncio.wait_for(clients["A"].sent.get(), 1) == b"ok"
    assert lease_a.expires > before and lease_b.expires == stamp_b
    before = lease_a.expires
    async def screenshot(*args):
        return b"\x89PNG\r\n\x1a\nIEND\xaeB\x60\x82"
    hub.agent_native_channel("A").call = screenshot
    assert (await client.get(path_a + "/screenshot", headers=owners["A"])).status_code == 200
    assert lease_a.expires > before
    assert (await client.delete(path_a, headers=owners["A"])).status_code == 204
    assert peers["A"].closed.is_set() and clients["A"].closed.is_set()
    denied = Socket(owners["A"])
    await api.native_socket(path_a.split("/")[-1], denied)
    assert denied.closed.is_set()
    assert (await client.get(path_a + "/screenshot", headers=owners["A"])).status_code == 410

    await clients["B"].incoming.put({"type": "websocket.receive", "bytes": b"still connected"})
    assert await asyncio.wait_for(peers["B"].sent.get(), 1) == b"still connected"
    assert not clients["B"].closed.is_set() and lease_b.expires == stamp_b
    lock_store(clients["B"]).peek("B").last_heartbeat_at -= api.LEASE_SECONDS + 1
    lease_b.expires -= api.LEASE_SECONDS + 1
    await asyncio.wait_for(clients["B"].closed.wait(), 2)
    assert peers["B"].closed.is_set() and not app.state.lock_store.peek("B")
    ident_b = next(k for k, v in direct.leases.items() if v is lease_b)
    assert (await client.get(f"{api.BASE}/sessions/{ident_b}/screenshot", headers=owners["B"])).status_code == 410
    assert (await client.post(api.BASE + "/sessions", json={"serial": "B"})).status_code == 201
    await asyncio.gather(*tasks, *peer_tasks)
    assert not direct.tickets


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "device_code"), [(0x01000000, ""), (0x01000001, "emu64a")])
async def test_adb_connect_marks_the_proxy_in_its_device_banner(monkeypatch, version, device_code):
    from ai_phone.ai_connect import native

    props = {"transport_id": "3", "product": "aosp", "model": "Test_Phone"}
    if device_code:
        props["device"] = device_code

    async def local_inventory(serials):
        assert serials == {"A"}
        return {"A": props}

    reply = asyncio.StreamReader()
    reply.feed_data(b"OKAY" + native.adb_string(b"shell_v2,delayed_ack,cmd"))
    requests, sent = [], []

    async def drain():
        pass

    @asynccontextmanager
    async def adb_connection():
        yield reply, SimpleNamespace(write=requests.append, drain=drain)

    async def handshake_packet():
        payload = b"host::\0"
        magic = int.from_bytes(b"CNXN", "little") ^ 0xffffffff
        yield native.HEADER.pack(b"CNXN", version, 131072, len(payload), sum(payload), magic) + payload

    async def record_sent(data):
        sent.append(data)

    class Wire:
        __aiter__ = staticmethod(handshake_packet)
        send = staticmethod(record_sent)

    monkeypatch.setattr(native, "local_inventory", local_inventory)
    monkeypatch.setattr(native, "adb_connection", adb_connection)
    await native.DeviceTransport(Wire(), "A", 3).run()

    assert requests == [native.adb_string(b"host-serial:A:features")]
    packet, = sent
    banner = packet[native.HEADER.size:]
    checksum = sum(banner) if version == 0x01000000 else 0
    magic = int.from_bytes(b"CNXN", "little") ^ 0xffffffff
    assert native.HEADER.unpack_from(packet) == (b"CNXN", version, native.CHUNK, len(banner), checksum, magic)
    assert banner == (
        "device::ro.product.name=aosp;ro.product.model=Test_Phone;"
        f"ro.product.device=ai_phone_adb_proxy_{device_code};features=shell_v2,cmd;\0"
    ).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(("service", "renew_activity", "event"), [
    (b"localabstract:webview_devtools_remote_1234", True, "renew"),
    (b"shell,v2,raw:cat /proc/net/unix", True, "renew"),
    (b"shell,v2,raw:cat /proc/1234/cmdline /proc/1234/stat", True, "renew"),
    (b"shell,v2,raw:cat /proc/1234/cmdline /system/build.prop", True, "request"),
    (b"localabstract:webview_devtools_remote_1234", False, "request"),
    (b"shell,v2,pty:", True, "request"),
    (b"shell,v2,raw:input tap 4 5", True, "request"),
    (b"shell:input text sensitive-text", True, "request"),
    (b"unknown-sensitive-prefix:sensitive-parameter", True, "request"),
    (b"shell:am start -n com.example/.Main", True, "request"),
    (b"shell:pm clear com.example", True, "request"),
    (b"shell:echo ok", True, "request"),
    (b"shell:dumpsys power | grep Display", True, "request"),
    (b"shell:cat /proc/net/unix; input tap 4 5", True, "request"),
    (b"shell:cat /proc/net/unix > /data/local/tmp/output", True, "request"),
])
async def test_adb_stream_activity_follows_the_device_service(monkeypatch, service, renew_activity, event):
    from ai_phone.ai_connect import native

    received, sent = asyncio.Queue(), asyncio.Queue()

    class Wire:
        async def __aiter__(self):
            while (chunk := await received.get()) is not None:
                yield chunk

        async def send(self, data):
            await sent.put(data)

    reader = asyncio.StreamReader()
    reader.feed_data(b"OKAY")
    writes = []
    log_types = []

    def log_activity(_message, service_type):
        log_types.append(service_type)

    async def drain():
        pass

    @asynccontextmanager
    async def selected(serial, transport):
        assert (serial, transport) == ("A", 3)
        yield reader, SimpleNamespace(write=writes.append, drain=drain)

    def packet(name, remote, local, data=b""):
        magic = int.from_bytes(name, "little") ^ 0xffffffff
        return native.HEADER.pack(name, remote, local, len(data), 0, magic) + data

    monkeypatch.setattr(native, "device_connection", selected)
    monkeypatch.setattr(native.logger, "info", log_activity)
    device = native.DeviceTransport(Wire(), "A", 3, renew_activity=renew_activity)
    device.version = 0x01000001
    task = asyncio.create_task(device.run())
    try:
        opening = packet(b"OPEN", 7, 0, service + b"\0")
        await received.put(opening[:10])
        await received.put(opening[10:])
        assert await asyncio.wait_for(sent.get(), 1) == event
        _, local, remote, *_ = native.HEADER.unpack(await sent.get())
        assert remote == 7
        await received.put(packet(b"OKAY", 7, local))
        await received.put(packet(b"WRTE", 7, local, b"test input\n"))
        assert await asyncio.wait_for(sent.get(), 1) == event
        assert (await sent.get())[:4] == b"OKAY" and sent.empty()
        assert writes[-1] == b"test input\n"
        reader.feed_data(b"device reply")
        assert await asyncio.wait_for(sent.get(), 1) == event
        assert (await asyncio.wait_for(sent.get(), 1))[native.HEADER.size:] == b"device reply"
        await received.put(packet(b"OKAY", 7, local))
        service_type = service.decode().partition(":")[0].partition(",")[0]
        if service_type == "unknown-sensitive-prefix":
            service_type = "other"
        assert log_types == ([service_type] if event == "request" else [])
    finally:
        await received.put(None)
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_adb_stream_backpressure_does_not_stall_other_streams(monkeypatch):
    from ai_phone.ai_connect import native

    received, sent = asyncio.Queue(), asyncio.Queue()
    blocked, canceled, aborted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    readers = [asyncio.StreamReader(), asyncio.StreamReader()]

    class Wire:
        async def __aiter__(self):
            while (chunk := await received.get()) is not None:
                yield chunk

        send = sent.put

    class Writer:
        def __init__(self):
            self.data = b""
            self.transport = SimpleNamespace(abort=aborted.set)

        def write(self, data):
            self.data = data

        async def drain(self):
            if self.data == b"slow input":
                blocked.set()
                try:
                    await asyncio.Future()
                finally:
                    canceled.set()

    connections = iter(readers)

    @asynccontextmanager
    async def selected(_serial, _transport):
        reader = next(connections)
        reader.feed_data(b"OKAY")
        yield reader, Writer()

    async def packet(name, remote, local, data=b""):
        magic = int.from_bytes(name, "little") ^ 0xffffffff
        await received.put(native.HEADER.pack(name, remote, local, len(data), 0, magic) + data)

    async def expect(name):
        data = await asyncio.wait_for(sent.get(), 1)
        assert data[:4] == name
        return native.HEADER.unpack_from(data)[1:3], data[native.HEADER.size:]

    monkeypatch.setattr(native, "device_connection", selected)
    device = native.DeviceTransport(Wire(), "A", 3)
    device.version = 0x01000001
    task = asyncio.create_task(device.run())
    try:
        for remote in (7, 8):
            await packet(b"OPEN", remote, 0, b"shell,v2,pty:\0")
            assert await asyncio.wait_for(sent.get(), 1) == "request"
            assert await expect(b"OKAY") == ((remote - 6, remote), b"")
        await packet(b"WRTE", 7, 1, b"slow input")
        await asyncio.wait_for(blocked.wait(), 1)
        assert await asyncio.wait_for(sent.get(), 1) == "request"
        readers[1].feed_data(b"fast output")
        readers[1].feed_eof()
        assert await asyncio.wait_for(sent.get(), 1) == "request"
        assert await expect(b"WRTE") == ((2, 8), b"fast output")
        await packet(b"OKAY", 8, 2)
        assert await expect(b"CLSE") == ((2, 8), b"")
        assert not canceled.is_set()
    finally:
        await received.put(None)
        await asyncio.wait_for(task, 1)
    assert canceled.is_set() and aborted.is_set() and not device.streams


@pytest.mark.asyncio
async def test_dynamic_adb_reverse_registers_and_removes_actual_ports(monkeypatch):
    from ai_phone.ai_connect import native

    candidates = iter((0, 1, 2))
    monkeypatch.setattr(native, "randbelow", lambda _: next(candidates))
    device = native.DeviceTransport(None, "A", 3)
    commands = []

    async def reverse_rpc(command):
        commands.append(command)
        if command.startswith(b"forward:norebind:tcp:49152;"):
            raise ValueError("cannot bind listener: Address already in use")
        return b""

    monkeypatch.setattr(device, "reverse_rpc", reverse_rpc)
    try:
        assert await device.reverse(b"forward:tcp:0;tcp:7001") == b"OKAY000549153"
        assert await device.reverse(b"forward:tcp:0;tcp:7002") == b"OKAY000549154"
        assert [command.split(b";", 1)[0] for command in commands] == [
            b"forward:norebind:tcp:49152",
            b"forward:norebind:tcp:49153",
            b"forward:norebind:tcp:49154",
        ]
        assert await device.reverse(b"list-forward") == native.adb_string(
            b"A tcp:49153 tcp:7001\nA tcp:49154 tcp:7002\n"
        )
        assert await device.reverse(b"killforward:tcp:49153") == b"OKAY"
        assert commands[-1] == b"killforward:tcp:49153"
        assert list(device.reverse_rules) == [b"tcp:49154"]
    finally:
        await device.reverse(b"killforward-all")
    assert commands[-1] == b"killforward:tcp:49154"
    assert not device.reverse_rules
