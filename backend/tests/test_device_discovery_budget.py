"""Discovery fault injection: no real transport or simulator is accessed."""
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from adbutils import AdbDeviceInfo

from ai_phone.agent import drivers, harmony_native, main as agent_main
from ai_phone.agent.drivers import android, harmony, hdc
from ai_phone.agent.drivers.base import DeviceInfo
from ai_phone.agent.harmony_vm import registry
from ai_phone.agent.harmony_vm.manager import HarmonyVmManager, HarmonyVmRuntime
from ai_phone.agent.health import supervisor as readiness
from ai_phone.agent.health.probe import ProbeOutcome
from ai_phone.agent.native_direct import NativeDeviceAccess
from ai_phone.agent.ws_client import AgentWSClient
from ai_phone.ai_connect import hdc_proxy
from ai_phone.config import Settings
from ai_phone.shared import protocol as P


@pytest.fixture(autouse=True)
def isolated_scanners(monkeypatch):
    monkeypatch.setattr(drivers, "_SCAN_PENDING", {})
    monkeypatch.setattr(drivers, "_SCAN_LAST", {})
    monkeypatch.setattr(drivers, "_SCAN_OK", {})
    monkeypatch.setattr(harmony, "_KNOWN_FORWARDED_HDC", {})
    for name in (
        "list_android_devices", "list_ios_devices", "list_harmony_devices", "list_ios_simulators"
    ):
        monkeypatch.setattr(drivers, name, lambda **_: [])


def test_platform_scans_run_independently_but_keep_output_order(monkeypatch):
    together = threading.Barrier(4)

    def scan(platform):
        def inner(**_):
            together.wait(timeout=1)
            return [DeviceInfo(serial=platform, platform=platform)]
        return inner

    for platform, name in (
        ("android", "list_android_devices"), ("ios", "list_ios_devices"),
        ("harmony", "list_harmony_devices"), ("ios_sim", "list_ios_simulators"),
    ):
        monkeypatch.setattr(drivers, name, scan(platform))
    assert [d.platform for d in drivers.list_all_devices()] == ["android", "ios", "harmony", "ios_sim"]


@pytest.mark.parametrize("configured_value", [None, "false", "true"])
async def test_agent_android_discovery_excludes_proxies(monkeypatch, configured_value):
    env_name = "AI_PHONE_ANDROID_IGNORE_NETWORK_ADB"
    if configured_value is None:
        monkeypatch.delenv(env_name, raising=False)
    else:
        monkeypatch.setenv(env_name, configured_value)
    settings = Settings(_env_file=None, android_setup_stay_awake=False)
    ignore_network = configured_value != "false"
    assert settings.android_ignore_network_adb == ignore_network
    monkeypatch.setattr(drivers, "get_settings", lambda: settings)
    monkeypatch.setattr(android, "get_settings", lambda: settings)
    monkeypatch.setattr(drivers, "list_android_devices", android.list_android_devices)

    local_devices = [
        AdbDeviceInfo("usb-phone", "device", tags={"usb": "1-2"}),
        AdbDeviceInfo("usb-without-tag", "device"),
        AdbDeviceInfo("emulator-5554", "device"),
        AdbDeviceInfo("usb-offline", "offline", tags={"usb": "1-3"}),
    ]
    loopback_devices = [
        AdbDeviceInfo("127.0.0.1:7555", "device", tags={"device": "mumu"}),
        AdbDeviceInfo("localhost:56322", "device"),
        AdbDeviceInfo("[::1]:56323", "device"),
    ]
    network_devices = [
        AdbDeviceInfo("10.0.0.10:5555", "device", tags={"device": "vivo"}),
        AdbDeviceInfo("[fd00::10]:5555", "device"),
        AdbDeviceInfo("adb-wifi._adb-tls-connect._tcp", "device"),
        AdbDeviceInfo("emulator-proxy.local:5555", "offline"),
    ]
    proxies = [
        AdbDeviceInfo("127.0.0.1:56321", "device", tags={"device": "ai_phone_adb_proxy_emu64a"}),
        AdbDeviceInfo("10.0.0.20:56324", "device", tags={"device": "ai_phone_adb_proxy_vivo"}),
        AdbDeviceInfo("[::1]:56325", "device", tags={"device": "ai_phone_adb_proxy_"}),
    ]
    adb_list = Mock(return_value=proxies + local_devices + loopback_devices + network_devices)
    adb_device = Mock(side_effect=lambda serial: serial)
    monkeypatch.setattr(android.adb, "list", adb_list)
    monkeypatch.setattr(android.adb, "device", adb_device)

    def make_driver(serial, *, setup_power):
        return SimpleNamespace(
            window_size=lambda: (1080, 2400),
            _read_device_identity=lambda: (DeviceInfo(serial=serial, platform="android"), True),
        )

    monkeypatch.setattr(android, "AndroidDriver", make_driver)
    devices = drivers.list_all_devices(include_offline=True)
    expected = local_devices + loopback_devices
    if not ignore_network:
        expected += network_devices

    assert [d.serial for d in devices] == [d.serial for d in expected]
    assert sorted(args.kwargs["serial"] for args in adb_device.call_args_list) == sorted(
        d.serial for d in expected if d.state == "device"
    )
    adb_list.assert_called_once_with(extended=True)

    # The same discovery snapshot feeds the server's hello, native inventory and readiness.
    serials = {d.serial for d in expected if d.state == "device"}
    monkeypatch.setattr(agent_main, "_serial_platform", {proxies[0].serial: "android"})
    for name in ("_serial_screen_size", "_serial_product_type", "_serial_vm_ids"):
        monkeypatch.setattr(agent_main, name, {})
    monkeypatch.setattr(agent_main, "_last_good_ios_snapshot", [])
    monkeypatch.setattr(agent_main, "_last_harmony_snapshot", {})
    client = AgentWSClient("ws://unused", "unused", "agent", "test", device_provider=agent_main._device_provider)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(client, "send", send)
    await client._on_connected()
    hello = send.await_args.args[0]
    assert hello["type"] == P.MSG_HELLO
    assert {d["serial"] for d in hello["devices"]} == serials
    assert client.online_device_serials("android") == serials
    assert agent_main._serial_platform == dict.fromkeys(serials, "android")

    probe = AsyncMock(return_value=ProbeOutcome(ready=True))
    build_probe = Mock(return_value=SimpleNamespace(probe=probe, in_flight=False))
    monkeypatch.setattr(readiness, "build_probe_for", build_probe)
    supervisor = readiness.ReadinessSupervisor(
        device_lister=lambda: list(agent_main._serial_platform.items()), send_message=send,
    )
    await supervisor._tick_once()
    assert {request.args[1] for request in build_probe.call_args_list} == serials
    assert probe.await_count == len(serials)


async def test_agent_harmony_discovery_excludes_only_marked_proxy(monkeypatch, tmp_path):
    usb, managed, manual, network, proxy = (
        "USB-HARMONY", "127.0.0.1:10008", "127.0.0.1:5555", "10.0.0.10:5555", "127.0.0.1:56409",
    )
    monkeypatch.setattr(drivers, "list_harmony_devices", harmony.list_harmony_devices)
    monkeypatch.setattr(harmony, "hdc_available", lambda: True)
    monkeypatch.setattr(harmony, "_HMDRIVER2_AVAILABLE", True)
    targets = "\n".join(f"{serial} {kind} Connected" for serial, kind in (
        (usb, "USB"), (managed, "TCP"), (manual, "TCP"), (network, "TCP"), (proxy, "TCP"),
    ))
    monkeypatch.setattr(hdc, "hdc_run", lambda *_, **__: targets)
    monkeypatch.setattr(harmony, "get_settings", lambda: SimpleNamespace(harmony_setup_stay_awake=True))

    discovery_probe = Mock(side_effect=[{proxy}, set()])
    snapshot_probe = Mock(return_value=set())
    native_probe = Mock(return_value=set())
    monkeypatch.setattr(harmony, "forwarded_hdc_targets", discovery_probe)
    monkeypatch.setattr(hdc_proxy, "forwarded_hdc_targets", snapshot_probe)
    monkeypatch.setattr(harmony_native, "forwarded_hdc_targets", native_probe)

    driver = Mock(side_effect=lambda serial, **_: SimpleNamespace(
        device_info=lambda: DeviceInfo(serial, "harmony"),
    ))
    monkeypatch.setattr(harmony, "HarmonyDriver", driver)
    for name in ("_VM_CONNECTIONS", "_HDC_OWNERS", "_FOLDED_SCREEN_WIDTHS"):
        monkeypatch.setattr(registry, name, {})
    registry.register_managed_vm("managed", managed, "vm-lease")
    manager = HarmonyVmManager(runtime_dir=tmp_path)
    manager._runtimes["managed"] = HarmonyVmRuntime(
        vm_id="managed", name="Managed", instance_name="managed", instance_path=str(tmp_path), image_root="",
        hdc_port=10008, hdc_serial=managed, lease_token="vm-lease", ready=True,
    )
    monkeypatch.setattr(agent_main, "_harmony_vm_manager", manager)
    for name in ("_android_vm_manager", "_ios_sim_manager"):
        monkeypatch.setattr(agent_main, name, None)
    for name in ("_serial_platform", "_serial_screen_size", "_serial_product_type", "_serial_vm_ids",
                 "_harmony_scan_misses"):
        monkeypatch.setattr(agent_main, name, {})
    monkeypatch.setattr(agent_main, "_stale_harmony_snapshot_serials", set())
    monkeypatch.setattr(agent_main, "_last_good_ios_snapshot", [])
    # An earlier ordinary device may have left a cached row for the same address.
    monkeypatch.setattr(agent_main, "_last_harmony_snapshot", {proxy: DeviceInfo(proxy, "harmony")})

    assert {d.serial for d in drivers.list_all_devices()} == {usb, managed, manual, network}
    driver.reset_mock()

    sent = AsyncMock(return_value=True)
    client = AgentWSClient("ws://unused", "unused", "agent", "test", device_provider=agent_main._device_provider)
    monkeypatch.setattr(client, "send", sent)
    native = NativeDeviceAccess(client)
    await client._on_connected()
    await native.publish(client)

    assert [call.args[0] for call in driver.call_args_list] == [usb, managed, manual, network]
    assert all(call.kwargs == {"setup_power": True} for call in driver.call_args_list)
    hello, inventory = [call.args[0] for call in sent.await_args_list]
    expected = {usb, "harmony-vm:managed", manual, network}
    assert hello["type"] == P.MSG_HELLO and {d["serial"] for d in hello["devices"]} == expected
    assert agent_main._serial_platform == dict.fromkeys(expected, "harmony")
    assert proxy not in agent_main._last_harmony_snapshot
    assert inventory["type"] == P.MSG_AI_DIRECT_INVENTORY and set(inventory["hdc_devices"]) == expected
    assert harmony_native.inventory(expected | {proxy}) == inventory["hdc_devices"]
    assert discovery_probe.call_count == 2
    snapshot_probe.assert_not_called()
    native_probe.assert_called_with(expected)


@pytest.mark.parametrize("disconnect", ["[Empty]", "127.0.0.1:56409 TCP Offline"], ids=["absent", "offline"])
def test_agent_harmony_keeps_a_proxy_filtered_until_disconnected(monkeypatch, disconnect):
    proxy = "127.0.0.1:56409"
    connected = f"{proxy} TCP Connected"
    hdc_run = Mock(side_effect=[connected, "Connect server failed", connected, disconnect, connected])
    probe = Mock(side_effect=[{proxy}, set(), set(), set()])
    driver = Mock(return_value=SimpleNamespace(device_info=lambda: DeviceInfo(proxy, "harmony", model="DevEco")))

    monkeypatch.setattr(drivers, "list_harmony_devices", harmony.list_harmony_devices)
    monkeypatch.setattr(harmony, "hdc_available", lambda: True)
    monkeypatch.setattr(harmony, "_HMDRIVER2_AVAILABLE", True)
    monkeypatch.setattr(hdc, "hdc_run", hdc_run)
    monkeypatch.setattr(harmony, "forwarded_hdc_targets", probe)
    monkeypatch.setattr(harmony, "HarmonyDriver", driver)

    def scan():
        return drivers.list_all_devices(include_offline=True)

    assert scan() == []  # Initial confirmation.
    assert scan() == []  # A failed HDC query must not clear the confirmation.
    assert probe.call_count == 1
    assert scan() == []  # The connected proxy missed one reply after the failed query.
    assert scan() == []  # The disconnecting proxy stays filtered through its final scan.
    driver.assert_not_called()

    assert scan() == [DeviceInfo(proxy, "harmony", model="DevEco")]
    driver.assert_called_once()
    assert driver.call_args.args == (proxy,)


def test_agent_harmony_recovers_a_reused_connected_port_after_two_misses(monkeypatch):
    proxy = "127.0.0.1:56409"
    targets = f"{proxy} TCP Connected"
    new_device = DeviceInfo(proxy, "harmony", model="DevEco")
    probe = Mock(side_effect=[{proxy}, set(), {proxy}, set(), set()])
    driver = Mock(return_value=SimpleNamespace(device_info=lambda: new_device))
    monkeypatch.setattr(drivers, "list_harmony_devices", harmony.list_harmony_devices)
    monkeypatch.setattr(harmony, "hdc_available", lambda: True)
    monkeypatch.setattr(harmony, "_HMDRIVER2_AVAILABLE", True)
    monkeypatch.setattr(hdc, "hdc_run", lambda *_, **__: targets)
    monkeypatch.setattr(harmony, "forwarded_hdc_targets", probe)
    monkeypatch.setattr(harmony, "HarmonyDriver", driver)

    assert drivers.list_all_devices() == []  # Confirm the proxy.
    assert drivers.list_all_devices() == []  # Tolerate one missed reply.
    assert drivers.list_all_devices() == []  # A fresh reply resets the miss count.
    assert drivers.list_all_devices() == []  # The port now belongs to DevEco, with no observed disconnect.
    driver.assert_not_called()
    assert harmony.known_forwarded_hdc_targets() == {proxy}

    assert drivers.list_all_devices() == [new_device]
    driver.assert_called_once()
    assert harmony.known_forwarded_hdc_targets() == set()


def test_android_discovery_caches_only_current_online_transports(monkeypatch):
    rows = [AdbDeviceInfo("phone", "device", {"transport_id": "1"})]
    reads, power_setups = [], []
    settings = SimpleNamespace(android_setup_stay_awake=False)
    monkeypatch.setattr(android, "_DISCOVERY_INFO", {})
    monkeypatch.setattr(android, "_STAY_AWAKE_DONE", set())
    monkeypatch.setattr(android, "get_settings", lambda: settings)
    adb_list = Mock(side_effect=lambda **_: list(rows))
    monkeypatch.setattr(android.adb, "list", adb_list)
    monkeypatch.setattr(android.adb, "device", lambda serial: (serial, None))
    monkeypatch.setattr(android, "AdbDevice", lambda client, *, serial, transport_id: (serial, transport_id))

    class Driver:
        def __init__(self, device, setup_power):
            self.device = device
            if setup_power and device[0] not in android._STAY_AWAKE_DONE:
                power_setups.append(device)
                android._STAY_AWAKE_DONE.add(device[0])

        def window_size(self):
            return 1080, 2400

        def _read_device_identity(self):
            reads.append(self.device)
            return DeviceInfo(self.device[0], "android", model=f"scan-{len(reads)}", extra={"serial": "hw"}), True

    monkeypatch.setattr(android, "AndroidDriver", Driver)
    scan = android.list_android_devices
    first, = scan()
    first.extra["decorated"] = True
    again, = scan()
    assert again.model == first.model and again.extra == {"serial": "hw"}
    assert reads == [("phone", 1)]

    settings.android_setup_stay_awake = True
    scan()
    scan()
    assert reads == [("phone", 1)] and power_setups == [("phone", 1)]

    rows[:] = [AdbDeviceInfo("phone", "device", {"transport_id": "2"})]
    assert scan()[0].model == "scan-2"
    assert set(android._DISCOVERY_INFO) == {("phone", 2)}
    rows[:] = [AdbDeviceInfo("phone", "offline", {"transport_id": "2"})]
    assert scan(include_offline=True)[0].status == "offline"
    assert not android._DISCOVERY_INFO
    rows[:] = [AdbDeviceInfo("phone", "device", {"transport_id": "2"})]
    assert scan()[0].model == "scan-3"
    rows.clear()
    assert scan() == [] and not android._DISCOVERY_INFO
    rows[:] = [AdbDeviceInfo("phone", "device")]
    assert scan()[0].model == "scan-4" and scan()[0].model == "scan-5"
    assert reads == [("phone", 1), ("phone", 2), ("phone", 2), ("phone", None), ("phone", None)]
    assert all(args.kwargs == {"extended": True} for args in adb_list.call_args_list)


def test_android_discovery_reads_cold_and_cached_transports_concurrently(monkeypatch):
    barrier = threading.Barrier(2)
    size_reads = Mock()
    rows = [AdbDeviceInfo(f"phone-{i}", "device", {"transport_id": str(i)}) for i in range(1, 5)]
    monkeypatch.setattr(android, "_DISCOVERY_INFO", {})
    monkeypatch.setattr(android, "_DISCOVERY_WORKERS", 2)
    monkeypatch.setattr(android.adb, "list", lambda *, extended: rows)
    monkeypatch.setattr(android, "AdbDevice", lambda client, *, serial, transport_id: serial)

    def driver(serial, **_):
        def read_size():
            barrier.wait(1)
            size_reads(serial)
            return 1080, 2400
        return SimpleNamespace(
            window_size=read_size, _read_device_identity=lambda: (DeviceInfo(serial, "android"), True),
        )

    monkeypatch.setattr(android, "AndroidDriver", driver)
    for _ in range(2):
        assert [(info.serial, info.status) for info in android.list_android_devices()] == [
            (row.serial, "online") for row in rows
        ]
    assert size_reads.call_count == 8


async def test_android_discovery_publishes_folded_size_change_on_same_transport(monkeypatch):
    rows = [AdbDeviceInfo("foldable", "device", {"transport_id": "7"})]
    device = SimpleNamespace(
        serial="foldable",
        getprop=Mock(return_value="static"),
        window_size=Mock(side_effect=[
            SimpleNamespace(width=1080, height=2400),
            SimpleNamespace(width=1768, height=2208),
            OSError("size probe failed"),
            SimpleNamespace(width=2208, height=1768),
        ]),
    )
    open_transport = Mock(return_value=device)
    monkeypatch.setattr(android, "_DISCOVERY_INFO", {})
    monkeypatch.setattr(android, "get_settings", lambda: SimpleNamespace(android_setup_stay_awake=False))
    monkeypatch.setattr(android.adb, "list", lambda *, extended: rows)
    monkeypatch.setattr(android, "AdbDevice", open_transport)

    client = AgentWSClient(
        "ws://unused", "unused", "agent", "test",
        device_provider=lambda: [info.to_dict() for info in android.list_android_devices()],
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(client, "send", send)
    await client._on_connected()
    initial, = send.await_args.args[0]["devices"]
    assert (initial["screen_width"], initial["screen_height"]) == (1080, 2400)
    initial_property_reads = device.getprop.call_args_list.copy()
    assert initial_property_reads

    assert await client._refresh_snapshot(force=False)
    changed, = send.await_args.args[0]["devices"]
    assert (changed["screen_width"], changed["screen_height"]) == (1768, 2208)
    assert changed["serial"] == initial["serial"]

    assert not await client._refresh_snapshot(force=False)  # Size probe fell back without going offline.
    assert client._last_devices == [changed]
    assert send.await_count == 2

    assert await client._refresh_snapshot(force=False)
    recovered, = send.await_args.args[0]["devices"]
    assert (recovered["screen_width"], recovered["screen_height"]) == (2208, 1768)
    assert device.getprop.call_args_list == initial_property_reads
    assert device.window_size.call_count == 4
    assert [call.kwargs["transport_id"] for call in open_transport.call_args_list] == [7] * 4


def test_android_discovery_retries_a_partial_metadata_read(monkeypatch):
    reads = Mock(side_effect=[OSError("getprop failed"), "hardware-serial"])

    def getprop(name):
        return reads() if name == "ro.serialno" else "metadata"

    device = SimpleNamespace(serial="phone", getprop=getprop, window_size=lambda: SimpleNamespace(width=10, height=20))
    rows = [AdbDeviceInfo("phone", "device", {"transport_id": "3"})]
    monkeypatch.setattr(android, "_DISCOVERY_INFO", {})
    monkeypatch.setattr(android, "get_settings", lambda: SimpleNamespace(android_setup_stay_awake=False))
    monkeypatch.setattr(android.adb, "list", lambda *, extended: rows)
    monkeypatch.setattr(android, "AdbDevice", lambda *_, **__: device)

    first, = android.list_android_devices()
    assert first.status == "online" and not first.extra["adb_hardware_serial"]
    assert not android._DISCOVERY_INFO
    for _ in range(2):
        recovered, = android.list_android_devices()
        assert recovered.extra["adb_hardware_serial"] == "hardware-serial"
    assert reads.call_count == 2


def test_timed_out_platform_retains_snapshot_without_repeated_threads(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    android_calls = []
    ios_calls = []
    wait_sizes = []
    original_wait = drivers.wait

    def wait_for_new_work(futures, **kwargs):
        wait_sizes.append(len(futures))
        return original_wait(futures, **kwargs)

    monkeypatch.setattr(drivers, "wait", wait_for_new_work)
    cached = DeviceInfo(serial="A1", platform="android")
    drivers._SCAN_LAST[("android", False)] = [cached]

    def android(**_):
        android_calls.append(True)
        entered.set()
        assert release.wait(2)
        return [DeviceInfo(serial="A2", platform="android")]

    def ios(**_):
        ios_calls.append(True)
        return [DeviceInfo(serial="I1", platform="ios")]

    monkeypatch.setattr(drivers, "list_android_devices", android)
    monkeypatch.setattr(drivers, "list_ios_devices", ios)
    monkeypatch.setattr(drivers, "_SCAN_BUDGET_SEC", 0.01)
    try:
        for _ in range(5):
            devices = drivers.list_all_devices()
            assert [d.serial for d in devices] == ["A1", "I1"]
            assert drivers.was_last_device_scan_ok("android") is False
            assert drivers.was_last_device_scan_ok("ios") is True
        assert entered.is_set()
        assert len(android_calls) == 1
        assert len(ios_calls) == 5
        assert wait_sizes == [4, 3, 3, 3, 3]
    finally:
        release.set()
        drivers._SCAN_PENDING["android"][1].result(timeout=1)
    assert [d.serial for d in drivers.list_all_devices()] == ["A2", "I1"]
    assert drivers.was_last_device_scan_ok("android") is True


def test_failed_scan_is_unknown_not_an_empty_success(monkeypatch):
    drivers._SCAN_LAST[("harmony", False)] = [DeviceInfo(serial="H1", platform="harmony")]

    def failed(**_):
        raise OSError("transport unavailable")

    monkeypatch.setattr(drivers, "list_harmony_devices", failed)
    assert [d.serial for d in drivers.list_all_devices()] == ["H1"]
    assert drivers.was_last_device_scan_ok("harmony") is False


def test_alternate_scan_options_do_not_duplicate_a_hung_platform(monkeypatch):
    release = threading.Event()
    calls = []

    def android(**kwargs):
        calls.append(kwargs)
        assert release.wait(2)
        return [DeviceInfo(serial="A1", platform="android")]

    monkeypatch.setattr(drivers, "list_android_devices", android)
    monkeypatch.setattr(drivers, "_SCAN_BUDGET_SEC", 0.01)
    try:
        drivers.list_all_devices()
        assert drivers.list_all_devices(include_offline=True) == []
        assert len(calls) == 1
    finally:
        release.set()
        drivers._SCAN_PENDING["android"][1].result(timeout=1)
