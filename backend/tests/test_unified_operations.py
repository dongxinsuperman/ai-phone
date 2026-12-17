"""Exercise the HTTP and Agent operation contracts without native ADB direct access."""
import asyncio
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from adbutils import AdbDeviceInfo
from fastapi import HTTPException
from PIL import Image

from ai_phone.agent import (
    harmony_sim_observation, ios_sim_observation, ios_usb_observation, mobile_sim_operations,
    operation_deadline, unified_operations,
)
from ai_phone.agent.ws_client import AgentWSClient
from ai_phone.ai_connect import api, unified
from ai_phone.ai_connect.agent_channel import NativeAgentChannel
from ai_phone.server.hub import Hub
from ai_phone.server.models import Device
from ai_phone.server.ws.agent_ws import _dispatch
from ai_phone.shared import protocol as P


async def test_unserializable_reply_fails_one_operation_without_retrying_the_action(monkeypatch):
    client = AgentWSClient("ws://unused", "test", "agent", "test")
    client._ensure_events()
    client._hello_sent = True
    client._ws = ws = AsyncMock()
    execute = Mock(side_effect=[{"targets": [object()]}, {}, {}])
    monkeypatch.setattr(unified_operations, "execute", execute)

    first = {"request_id": "one", "serial": "phone-1"}
    await unified_operations._run(client, first)
    ws.send.assert_awaited_once()
    result = json.loads(ws.send.await_args.args[0])
    assert result == {**first, "type": P.MSG_UNIFIED_OPERATION_RESULT, "ok": False,
                      "status": 502, "error": "设备操作回执序列化失败，执行结果未知"}
    execute.assert_called_once_with(first)
    await unified_operations._run(client, {"request_id": "two", "serial": "phone-2"})
    assert json.loads(ws.send.await_args.args[0])["ok"] is True
    assert not client._send_failed.is_set()
    ws.close.assert_not_awaited()

    client.send = AsyncMock(wraps=client.send)
    ws.send.side_effect = BrokenPipeError()
    await unified_operations._run(client, {"request_id": "three", "serial": "phone-2"})
    client.send.assert_awaited_once()
    assert ws.send.await_count == 3 and client._send_failed.is_set()
    ws.close.assert_awaited_once()


@pytest.mark.parametrize("queue_time", [2, 6])
async def test_android_timeout_starts_on_receipt_and_ignores_wall_clock(monkeypatch, queue_time):
    clock = SimpleNamespace(mono=50.0, wall=100_000.0)
    monkeypatch.setattr(operation_deadline, "time", SimpleNamespace(
        monotonic=lambda: clock.mono, time=lambda: clock.wall,
    ))
    monkeypatch.setattr(unified_operations, "device_transport", lambda _serial: 7)
    timeouts = []

    def shell2(command, *, timeout, v2):
        assert command == ["input", "keyevent", "KEYCODE_HOME"] and v2
        timeouts.append(timeout)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(unified_operations.adb, "device", lambda **_: SimpleNamespace(shell2=shell2))
    reply = asyncio.get_running_loop().create_future()

    async def send(message):
        reply.set_result(message)

    await unified_operations.handle(SimpleNamespace(send=send), {
        "serial": "phone", "request_id": "test", "action": "home", "transport": 7,
        "deadline": 200.0, "timeout_sec": 5.0,
    })
    clock.mono += queue_time
    clock.wall -= 200_000
    result = await asyncio.wait_for(reply, 2)
    if queue_time < 5:
        assert result["ok"] is True and timeouts == [3.0]
    else:
        assert result["ok"] is False and result["status"] == 409 and not timeouts


@pytest.mark.parametrize("wall_skew", [-18.0, 12.0])
async def test_calibrated_android_deadline_rejects_a_late_action_before_adb(monkeypatch, wall_skew):
    server_offset = 1000.0
    clock = SimpleNamespace(mono=50.2)
    monkeypatch.setattr(operation_deadline, "time", SimpleNamespace(
        monotonic=lambda: clock.mono, time=lambda: clock.mono + server_offset + wall_skew,
    ))
    # The Server timestamps the pong immediately: 0 ms outbound, 900 ms inbound.
    sent_at = 40.0
    clock_sample = operation_deadline.ServerClockSample.from_pong(server_offset + sent_at, sent_at, sent_at + .9)
    assert clock_sample is not None
    transport = Mock(return_value=7)
    shell = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(unified_operations, "device_transport", transport)
    monkeypatch.setattr(unified_operations.adb, "device", lambda **_: SimpleNamespace(shell2=shell))
    replies = asyncio.Queue()
    client = SimpleNamespace(server_clock=clock_sample, send=replies.put)
    operation = {
        "serial": "phone", "action": "home", "transport": 7,
        "deadline": 1060.0, "timeout_sec": 10.0,
    }

    await unified_operations.handle(client, {**operation, "request_id": "on-time"})
    assert (await asyncio.wait_for(replies.get(), 2))["ok"]
    shell.assert_called_once_with(["input", "keyevent", "KEYCODE_HOME"], timeout=pytest.approx(9.8), v2=True)
    transport.assert_called_once_with("phone")

    clock.mono = 60.001
    await unified_operations.handle(client, {**operation, "request_id": "late"})
    result = await asyncio.wait_for(replies.get(), 2)
    assert result["ok"] is False and result["status"] == 409 and "过期" in result["error"]
    transport.assert_called_once_with("phone")
    assert shell.call_count == 1


def test_unified_timeout_clamps_new_values_and_accepts_legacy_wall_deadlines(monkeypatch):
    clock = SimpleNamespace(mono=10.0, wall=1000.0)
    monkeypatch.setattr(operation_deadline, "time", SimpleNamespace(
        monotonic=lambda: clock.mono, time=lambda: clock.wall,
    ))
    for invalid in (None, 0, -1, True, "5", float("nan"), float("inf")):
        legacy = operation_deadline.received_deadline({"timeout_sec": invalid, "deadline": 1005.0})
        assert legacy.remaining() == 5
    assert operation_deadline.received_deadline({"timeout_sec": 3600}).remaining() == 20
    assert operation_deadline.received_deadline({"timeout_sec": .0000001}).remaining() == pytest.approx(.001)
    assert operation_deadline.received_deadline(
        {"deadline": 1005.0}, server_clock=operation_deadline.ServerClockSample(offset=2000, rtt=0, sampled_at=10),
    ).remaining() == 5
    monkeypatch.setattr(unified_operations, "device_transport", lambda _serial: 7)
    assert unified_operations.execute({"serial": "phone", "action": "bind", "deadline": 1005})["transport"] == 7
    with pytest.raises(unified_operations.OperationError, match="过期"):
        unified_operations.execute({"serial": "phone", "action": "bind", "deadline": 999})


@pytest.mark.parametrize("channel", ["ios_sim", "ios_usb", "harmony"])
@pytest.mark.parametrize("late", [False, True])
async def test_mobile_transports_share_the_receive_time_budget(monkeypatch, channel, late):
    clock = SimpleNamespace(mono=50.0, wall=100_000.0)
    monkeypatch.setattr(operation_deadline, "time", SimpleNamespace(
        monotonic=lambda: clock.mono, time=lambda: clock.wall,
    ))
    reply = asyncio.get_running_loop().create_future()
    serial = "a" * 40
    message = {
        "type": P.MSG_MOBILE_SIMULATOR_OPERATION, "serial": serial, "request_id": "test", "action": "observe",
        "platform": "harmony" if channel == "harmony" else "ios", "binding": "test",
        "deadline": 200.0, "timeout_sec": 5.0,
    }

    async def send(result):
        reply.set_result(result)

    device_calls = []

    def device_operation(message):
        device_calls.append("operation")
        adapter = harmony_sim_observation if channel == "harmony" else ios_sim_observation
        return {"remaining": adapter._remaining(message["deadline"])}

    if channel == "ios_usb":
        message.update(type=P.MSG_IOS_USB_OPERATION, transport=7)

        async def usb_devices(serials):
            device_calls.append("usb_lookup")
            assert serials == {serial}
            return {serial: SimpleNamespace(devid=7)}

        monkeypatch.setattr(ios_usb_observation.ios_wda, "usb_devices", usb_devices)
        monkeypatch.setattr(ios_usb_observation, "run", lambda message, _client: device_operation(message))
    else:
        monkeypatch.setattr(mobile_sim_operations, "_adapter", lambda _platform: SimpleNamespace(
            execute=device_operation,
        ))
    client = SimpleNamespace(send=send)
    if late:
        client.server_clock = operation_deadline.ServerClockSample(offset=151.0, rtt=.2, sampled_at=49)
    await mobile_sim_operations.handle(client, message)
    clock.mono += 2
    clock.wall += 200_000
    result = await asyncio.wait_for(reply, 2)
    if late:
        assert result["ok"] is False and result["status"] == (504 if channel == "ios_usb" else 409)
        assert not device_calls
    else:
        assert result["ok"] and result["remaining"] == 3.0


@pytest.mark.parametrize("expires_in_queue", [False, True])
async def test_server_subtracts_send_queue_time_from_operation_budget(monkeypatch, expires_in_queue):
    hub = Hub()
    frames = []

    async def send_json(payload):
        frames.append(payload)
        unified.resolve(hub, "agent", {**payload, "ok": True})

    conn = await hub.register_agent("agent", "host", "Darwin", SimpleNamespace(send_json=send_json))
    hub.set_agent_capabilities("agent", [P.CAP_UNIFIED_OPERATIONS])
    await hub.set_devices("agent", {"phone"})
    if expires_in_queue:
        monkeypatch.setattr(unified, "COMMAND_TIMEOUT", .01)
    before = time.time()
    async with conn._send_gate:
        operation = asyncio.create_task(unified.request(hub, "agent", "phone", "bind"))
        await asyncio.sleep(.025)
        assert not frames
    if expires_in_queue:
        with pytest.raises(HTTPException) as error:
            await operation
        assert error.value.status_code == 504 and not frames
    else:
        assert (await operation)["ok"]
        frame, = frames
        assert frame["deadline"] >= before + unified.COMMAND_TIMEOUT
        assert 0 < frame["timeout_sec"] < unified.COMMAND_TIMEOUT - .01


def test_android_emulator_uses_its_current_local_transport(monkeypatch):
    rows = [
        AdbDeviceInfo("usb-vivo", "device", {"usb": "1", "transport_id": "19"}),
        AdbDeviceInfo("emulator-5554", "device", {"transport_id": "21"}),
        AdbDeviceInfo("127.0.0.1:5555", "device", {"transport_id": "22"}),
        AdbDeviceInfo("emulator-5556", "offline", {"transport_id": "23"}),
        AdbDeviceInfo("127.0.0.1:5557", "device", {"transport_id": "invalid"}),
        AdbDeviceInfo("unclassified", "device", {"transport_id": "24"}),
    ]
    monkeypatch.setattr(unified_operations.adb, "list", lambda *, extended: rows)
    assert unified_operations.device_transport("emulator-5554") == 21
    assert unified_operations.device_transport("usb-vivo") == 19
    assert unified_operations.device_transport("127.0.0.1:5555") == 22
    for serial in ("emulator-5556", "127.0.0.1:5557", "unclassified", "absent"):
        with pytest.raises(unified_operations.OperationError):
            unified_operations.device_transport(serial)


async def test_unified_operations_use_the_agent_independently_of_the_native_connection(client, app, session, monkeypatch):
    serial = "usb-vivo"
    hub = app.state.hub = Hub()
    store = app.state.lock_store
    commands = []
    taps = []
    rotation = 0
    transport = 7
    tap_result = 0
    png = io.BytesIO()
    Image.new("RGB", (10, 20), color="blue").save(png, format="PNG")

    def shell(argv, *, encoding, timeout):
        assert argv == "screencap -p 2>/dev/null" and encoding is None and timeout > 0
        return png.getvalue()

    def shell2(argv, *, timeout, v2):
        assert argv[:2] == ["input", "tap"] and timeout > 0 and v2
        taps.append(tuple(map(int, argv[2:])))
        return SimpleNamespace(returncode=tap_result)

    def adb_device(*, transport_id):
        assert transport_id == transport
        return SimpleNamespace(
            rotation=lambda: rotation,
            window_size=lambda *, landscape: SimpleNamespace(width=100, height=200),
            shell=shell,
            shell2=shell2,
        )

    monkeypatch.setattr(unified_operations.adb, "device", adb_device)
    monkeypatch.setattr(
        unified_operations.adb, "list",
        lambda *, extended: [AdbDeviceInfo(serial, "device", {"usb": "1", "transport_id": str(transport)})],
    )

    class Agent:
        async def send(self, payload):
            await _dispatch(hub, store, "agent", payload)

    class Socket:
        async def send_json(self, payload):
            assert payload["type"] == P.MSG_UNIFIED_OPERATION
            commands.append(payload["action"])
            await unified_operations.handle(Agent(), payload)

    conn = await hub.register_agent("agent", "mac", "Darwin", Socket(), host_id="usb-host")
    hub.set_agent_capabilities("agent", [P.CAP_UNIFIED_OPERATIONS, P.CAP_ANDROID_OBSERVATION])
    await hub.set_devices("agent", {serial})
    hub.set_device_readiness(serial, {"ready": True})
    session.add(Device(serial=serial, agent_id="agent", platform="android", status="online"))
    await session.commit()

    assert (await client.get(api.BASE + "/devices")).json() == []
    assert (await client.post(api.BASE + "/sessions", json={"serial": serial})).status_code == 409
    assert store.peek(serial) is None
    conn.native_channel = NativeAgentChannel(conn.ws)
    conn.native_channel.devices[serial] = transport
    catalog = await client.get(api.BASE + "/devices")
    assert catalog.json()[0]["status"] == "available"
    response = await client.post(api.BASE + "/sessions", json={"serial": serial})
    assert response.status_code == 201, response.text
    lease = response.json()
    assert lease["native"]["protocol"] == "adb-connect"
    held = {"Authorization": "Bearer " + lease["token"]}
    lock = await client.post(f"/api/devices/{serial}/lock", json={"holder": "feature", "holder_type": "job"})
    assert lock.status_code == 409

    screen = await client.get(lease["api"]["screenshot"], headers=held)
    assert screen.status_code == 200 and screen.content == png.getvalue()
    assert screen.headers["x-ai-phone-width"] == "10" and screen.headers["x-ai-phone-height"] == "20"
    body = {"frame_id": screen.headers["x-ai-phone-frame-id"], "x": 4, "y": 12}
    tap_url = lease["api"]["tap"]
    assert (await client.post(tap_url, json=body)).status_code == 403
    assert (await client.post(tap_url, headers=held, json={**body, "x": 10})).status_code == 422
    assert commands == ["screenshot"]

    result = await client.post(tap_url, headers=held, json=body)
    assert result.json() == {"status": "executed", **body, "device_x": 40, "device_y": 120}
    assert taps == [(40, 120)]
    sent = commands.copy()
    assert (await client.post(tap_url, headers=held, json=body)).status_code == 409
    assert commands == sent

    async def fresh_body():
        latest = await client.get(lease["api"]["screenshot"], headers=held)
        assert latest.status_code == 200
        return {**body, "frame_id": latest.headers["x-ai-phone-frame-id"]}

    rotation_frame = await fresh_body()
    rotation = 1
    assert (await client.post(tap_url, headers=held, json=rotation_frame)).status_code == 409
    assert len(taps) == 1
    rotation = 0
    tap_result = 1
    assert (await client.post(tap_url, headers=held, json=await fresh_body())).status_code == 502
    transport_frame = await fresh_body()
    transport = 8
    assert (await client.post(tap_url, headers=held, json=transport_frame)).status_code == 409
    assert len(taps) == 2

    assert (await client.delete(lease["release"], headers=held)).status_code == 204
    assert (await client.get(lease["api"]["screenshot"], headers=held)).status_code == 410
    assert (await client.post(tap_url, headers=held, json=body)).status_code == 410
    assert store.peek(serial) is None
