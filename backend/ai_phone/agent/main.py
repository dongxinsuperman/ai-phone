"""Agent 主进程：扫描本机设备、连 Server WS、响应派发的 run / 镜像。

运行方式：``python -m ai_phone agent --server <ws://...> --token <t> --name <n>``
"""
from __future__ import annotations

# 必须最早调用：macOS 上历史遗留的 numpy 启动 segfault 兜底补丁
#   - 起源：Apple 自带 Python 3.9 + numpy 1.x 在 agent 冷启动时偶发 segfault
#   - 现状：基线已升 Python 3.11，未再复现；补丁改动极小且幂等，稳妥起见保留
#   - 触发未复测前**不要摘**，摘除方案见 _numpy_macos_fix.py 顶部说明
from ai_phone.agent._numpy_macos_fix import ensure_patched_pre_import as _np_fix

_np_fix()

import asyncio
import base64
import os
import platform
import socket
import threading
import time
import uuid
import traceback
from typing import Any, Dict, List, Optional, Set, Tuple

# 少数历史/子进程路径仍可能从 os.environ 读配置。pydantic Settings 自己解析
# env_file 不会注入到 os.environ，所以这里按 Settings 同样顺序显式加载。
try:
    from ai_phone.config import ENV_FILES as _AI_PHONE_ENV_FILES
    from dotenv import load_dotenv as _load_dotenv

    for _env_file in _AI_PHONE_ENV_FILES:
        _load_dotenv(_env_file, override=False)
except Exception:  # noqa: BLE001
    pass

from loguru import logger

from ai_phone.agent.async_utils import run_blocking
from ai_phone.agent.app_install import handle_app_install_start
from ai_phone.agent.app_uninstall import handle_app_uninstall_start
from ai_phone.agent.drivers import (
    list_all_devices,
    open_driver as _open_driver_by_platform,
)
from ai_phone.agent.drivers.base import BaseDriver
from ai_phone.agent.drivers.ios_wda_lifecycle import (
    StableWdaUnavailable,
    get_ios_wda_lifecycle_policy,
)
from ai_phone.agent.mirror import (
    FMp4Streamer,
    extract_codec_string_from_moov,
    extract_resolution_from_moov,
    extract_sps_nal as _extract_sps_nal,
)
from ai_phone.agent.runner import build_runner
from ai_phone.agent.runner.events import log_event
from ai_phone.agent.runner.stability import (
    wait_page_stable_pixel,
    wait_page_stable_v2_compare,
)
from ai_phone.agent.reliable_reporter import ReliableReporter
from ai_phone.agent.runner_bridge import RunnerBridge
from ai_phone.agent.scrcpy_client import (
    EVENT_DISCONNECT as _SCRCPY_EVENT_DISCONNECT,
    EVENT_INIT as _SCRCPY_EVENT_INIT,
    EVENT_RAW_BYTES as _SCRCPY_EVENT_RAW_BYTES,
    Client as ScrcpyClient,
)
from ai_phone.agent.ws_client import AgentWSClient, normalize_server_address, stable_agent_id
from ai_phone.config import get_settings, has_runtime_override
from ai_phone.shared import protocol as P


# scrcpy mirror 参数：长边像素 / 帧率上限 / 比特率
# 全部支持环境变量覆盖（AI_PHONE_MIRROR_*），改完 agent 重启生效。
#
# MSE 直传方案：scrcpy → fmp4 (ffmpeg -c:v copy) → 浏览器 <video>，全程 H.264
# 不再二次编码成 JPEG。所以画质完全由 scrcpy 这一段的 MAX_WIDTH/BITRATE 决定，
# JPEG_QUALITY / 静止抑制等老参数已废弃（仍然能在 .env 里见到，是为了向后兼容）。

def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# Android scrcpy 镜像参数已迁入 Settings（mirror_max_width / mirror_max_fps /
# mirror_bitrate / mirror_frag_ms / mirror_gop_sec），改为运行时从 get_settings()
# 读，以便 Server 下发统一覆盖（见 _scrcpy_mirror_params）。
def _scrcpy_mirror_params() -> Dict[str, int]:
    s = get_settings()
    return {
        "max_width": int(s.mirror_max_width),
        "max_fps": int(s.mirror_max_fps),
        "bitrate": int(s.mirror_bitrate),
        "frag_ms": int(s.mirror_frag_ms),
        "gop_sec": int(s.mirror_gop_sec),
    }


# 进程内驱动缓存：同一设备的 VLM Run 和手动 input 共享一个 driver 实例，
# 避免反复构造连接，也让 ADBKeyBoard / WDA session 等缓存状态在 Run 内 / 间复用。
_driver_cache: Dict[str, BaseDriver] = {}
# 仅 Android 受管 VM 使用：缓存身份与当前快照分开保存，避免缺席扫描抹掉旧身份后漏判端口复用。
_android_vm_cache_identities: Dict[str, Tuple[str, int, object]] = {}
_android_vm_seen_identities: Dict[str, Tuple[str, int, object]] = {}
_android_vm_cache_lock = threading.Lock()


class _LatestMirrorPayloadSender:
    """Lossy latest-only sender for high-volume mirror frames.

    Reliable control/readiness/log messages still use the normal WS sender. This
    helper is only for independent mirror_jpeg frames where stale payloads are
    worse than dropped payloads.
    """

    def __init__(
        self,
        serial: str,
        ws_client: "AgentWSClient",
        loop: asyncio.AbstractEventLoop,
        label: str,
    ) -> None:
        self._serial = serial
        self._ws = ws_client
        self._loop = loop
        self._label = label
        self._lock = threading.Lock()
        self._sending = False
        self._closed = False
        self._pending: Optional[Dict[str, Any]] = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending = None

    def send_latest(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            if self._closed:
                return
            if self._sending:
                self._pending = payload
                return
            self._sending = True

        coro = self._drain(payload)
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
            fut.add_done_callback(self._on_done)
        except Exception as exc:  # noqa: BLE001
            coro.close()
            with self._lock:
                self._sending = False
            logger.debug(
                "调度 {} mirror_jpeg latest sender 失败 serial={}: {}",
                self._label, self._serial, exc,
            )

    async def _drain(self, first_payload: Dict[str, Any]) -> None:
        payload: Optional[Dict[str, Any]] = first_payload
        normal_exit = False
        try:
            while payload is not None:
                sent = await self._ws.send(payload)
                if not sent:
                    with self._lock:
                        self._pending = None
                        self._sending = False
                    normal_exit = True
                    return

                with self._lock:
                    if self._closed:
                        self._pending = None
                        self._sending = False
                        normal_exit = True
                        return
                    payload = self._pending
                    self._pending = None
                    if payload is None:
                        self._sending = False
                        normal_exit = True
                        return
        finally:
            if not normal_exit:
                with self._lock:
                    self._pending = None
                    self._sending = False

    def _on_done(self, fut) -> None:  # type: ignore[no-untyped-def]
        try:
            fut.result()
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "{} mirror_jpeg latest sender 结束异常 serial={}: {}",
                self._label, self._serial, exc,
            )


# serial → platform 映射。设备发现时填，open_driver / mirror 创建时按它路由。
# 没记录的 serial 默认按 Android 处理（adbutils），保留旧行为兼容。
_serial_platform: Dict[str, str] = {}
_serial_screen_size: Dict[str, Tuple[int, int]] = {}
_serial_product_type: Dict[str, str] = {}
_serial_vm_ids: Dict[str, str] = {}
_serial_lifecycle_epochs: Dict[str, int] = {}


# iOS 会先以 UIKit scale 渲染、再缩放到物理屏幕的机型。
# 典型表现：WDA/window 截图坐标是 1242x2208 或 1125x2436，
# 但 web 镜像/设备物理屏是 1080x1920 或 1080x2340。
_IOS_DOWNSAMPLED_PRODUCT_TYPES: Set[str] = {
    "iPhone7,1",   # iPhone 6 Plus
    "iPhone8,2",   # iPhone 6s Plus
    "iPhone9,2",   # iPhone 7 Plus
    "iPhone9,4",   # iPhone 7 Plus
    "iPhone10,2",  # iPhone 8 Plus
    "iPhone10,5",  # iPhone 8 Plus
    "iPhone13,1",  # iPhone 12 mini
    "iPhone14,4",  # iPhone 13 mini
}


def _remember_android_vm_identity(serial: str, vm_id: str) -> Tuple[str, int, object]:
    """调用方持缓存锁；只更新内存，不在扫描路径关闭或安装任何设备资源。"""
    previous = _android_vm_seen_identities.get(serial)
    epoch = _serial_lifecycle_epochs.get(serial, 0)
    if previous is None or previous[0] != vm_id or previous[1] != epoch:
        from .drivers.android import _STAY_AWAKE_DONE

        # 第一次取得受管身份时，先前无来源的 serial 缓存同样不能继承。
        _STAY_AWAKE_DONE.discard(serial)
        _driver_cache.pop(serial, None)
        _android_vm_cache_identities.pop(serial, None)
        _serial_screen_size.pop(serial, None)
        _serial_product_type.pop(serial, None)
        previous = (vm_id, epoch, object())
        _android_vm_seen_identities[serial] = previous
    return previous


def _record_serial_platform(infos: List[Any]) -> None:
    """把 device_provider 拿到的设备列表里的 serial → platform 记进缓存，
    给后续 ``_get_or_open_driver`` / mirror 路由复用。

    ``infos`` 已经过 iOS snapshot freshness 处理，是 Agent 对外上报给 Server 的
    最终快照；这里同步按它清理旧 serial，避免 readiness supervisor 继续探测
    已经不在本轮快照里的设备。
    """
    current_serials: Set[str] = set()
    for info in infos:
        # info 既可能是 DeviceInfo dataclass 也可能是 dict（device_provider 转过）
        try:
            serial = getattr(info, "serial", None) or info["serial"]
            platform = getattr(info, "platform", None) or info["platform"]
        except Exception:  # noqa: BLE001
            continue
        if serial and platform:
            serial_s = str(serial)
            current_serials.add(serial_s)
            extra = getattr(info, "extra", None) or (info.get("extra", {}) if isinstance(info, dict) else {})
            vm_id = str(extra.get("vm_instance_id") or "")
            with _android_vm_cache_lock:
                _serial_platform[serial_s] = str(platform)
                if vm_id:
                    _serial_vm_ids[serial_s] = vm_id
                    if platform == "android":
                        _remember_android_vm_identity(serial_s, vm_id)
                else:
                    _serial_vm_ids.pop(serial_s, None)
            try:
                product_type = getattr(info, "model", None) or info["model"]
            except Exception:  # noqa: BLE001
                product_type = ""
            if product_type:
                _serial_product_type[serial_s] = str(product_type)
            try:
                width = int(getattr(info, "screen_width", None) or info["screen_width"])
                height = int(getattr(info, "screen_height", None) or info["screen_height"])
            except Exception:  # noqa: BLE001
                width = height = 0
            if width > 0 and height > 0:
                _serial_screen_size[serial_s] = (width, height)
    stale_serials = set(_serial_platform) - current_serials
    for serial in stale_serials:
        with _android_vm_cache_lock:
            _serial_platform.pop(serial, None)
            _serial_vm_ids.pop(serial, None)
        _serial_screen_size.pop(serial, None)
        _serial_product_type.pop(serial, None)


def _current_android_cache_identity(serial: str) -> Optional[Tuple[str, int, object]]:
    """调用方持缓存锁；普通无 VM ID 的真机继续使用原 serial 缓存。"""
    vm_id = _serial_vm_ids.get(serial, "") if _serial_platform.get(serial, "android") == "android" else ""
    if vm_id:
        return _remember_android_vm_identity(serial, vm_id)
    if serial in _android_vm_seen_identities:
        raise RuntimeError(f"managed_android_vm_identity_unavailable:{serial}")
    return None


def _check_android_cache_identity(serial: str, expected: Optional[Tuple[str, int, object]]) -> None:
    """创建期间快照可能换代；旧构造结果不得返回给新 VM，也不能覆盖它的缓存。"""
    try:
        if _current_android_cache_identity(serial) == expected:
            return
    except RuntimeError:
        pass
    latest = _android_vm_seen_identities.get(serial)
    if latest != expected and (
        serial not in _driver_cache or _android_vm_cache_identities.get(serial) != latest
    ):
        # 旧构造可能在换代后的扫描之后才写回此幂等位；没有新缓存证明时撤掉它。
        from .drivers.android import _STAY_AWAKE_DONE

        _STAY_AWAKE_DONE.discard(serial)
    raise RuntimeError(f"managed_android_vm_identity_changed:{serial}")


def _get_or_open_android_driver(serial: str, on_status: Optional[Any]) -> BaseDriver:
    with _android_vm_cache_lock:
        identity = _current_android_cache_identity(serial)
        cached = _driver_cache.get(serial)
        if cached is not None and _android_vm_cache_identities.get(serial) != identity:
            _driver_cache.pop(serial, None)
            _android_vm_cache_identities.pop(serial, None)
            cached = None
    if cached is not None:
        if callable(on_status):
            try:
                on_status("ready", "设备就绪", "设备已建立连接，可直接使用。", 0)
            except Exception:  # noqa: BLE001
                pass
        with _android_vm_cache_lock:
            _check_android_cache_identity(serial, identity)
            return cached

    # 原生构造/初始化不能持扫描锁；完成后在同一把短锁内核对身份并发布缓存。
    try:
        # 构造不读取/写回共享 serial 保活位；旧构造的晚标记不能替代本 VM 的初始化。
        has_cover_display = bool(
            identity and _android_vm_manager is not None and _android_vm_manager.has_cover_display(identity[0], serial)
        )
        driver = _open_driver_by_platform(serial, "android", setup_power=False, has_cover_display=has_cover_display)
        with _android_vm_cache_lock:
            _check_android_cache_identity(serial, identity)
            current = _driver_cache.get(serial)
            if current is not None and _android_vm_cache_identities.get(serial) == identity:
                return current
        setup_power = bool(get_settings().android_setup_stay_awake)
        if setup_power:
            driver._setup_stay_awake()
    except Exception:
        with _android_vm_cache_lock:
            _check_android_cache_identity(serial, identity)
            if serial not in _driver_cache or _android_vm_cache_identities.get(serial) != identity:
                from .drivers.android import _STAY_AWAKE_DONE

                _STAY_AWAKE_DONE.discard(serial)
        raise
    with _android_vm_cache_lock:
        _check_android_cache_identity(serial, identity)
        if setup_power:
            from .drivers.android import _STAY_AWAKE_DONE

            _STAY_AWAKE_DONE.add(serial)
        current = _driver_cache.get(serial)
        if current is not None and _android_vm_cache_identities.get(serial) == identity:
            return current
        _driver_cache[serial] = driver
        if identity is not None:
            _android_vm_cache_identities[serial] = identity
        return driver


def _get_or_open_driver(
    serial: str,
    on_status: Optional[Any] = None,
) -> BaseDriver:
    """打开/取缓存的 driver。

    ``on_status``：仅首次打开 iOS 设备时有意义——会把 WDA 启动过程中的阶段
    （compiling / need_unlock / ready / error）主动推到 web 提示条。
    Android 会静默忽略。
    """
    with _android_vm_cache_lock:
        managed_android = (
            not serial.startswith("harmony-vm:")
            and _serial_platform.get(serial, "android") == "android"
            and (bool(_serial_vm_ids.get(serial)) or serial in _android_vm_seen_identities)
        )
    if managed_android:
        return _get_or_open_android_driver(serial, on_status)
    if serial.startswith("harmony-vm:"):
        from ai_phone.agent.harmony_vm.registry import resolve_harmony_serial

        current_hdc = resolve_harmony_serial(serial)
    else:
        current_hdc = ""
    cached = _driver_cache.get(serial)
    if cached is not None:
        if current_hdc and getattr(cached, "serial", None) != current_hdc:
            raise RuntimeError(f"managed_harmony_vm_driver_not_current:{serial}")
        # 已经开过；通知上层"已就绪"，让 web 提示条直接闭合
        if callable(on_status):
            try:
                on_status("ready", "设备就绪", "设备已建立连接，可直接使用。", 0)
            except Exception:  # noqa: BLE001
                pass
        if not serial.startswith("harmony-vm:") and _serial_platform.get(serial, "android") == "android":
            with _android_vm_cache_lock:
                _check_android_cache_identity(serial, None)
        return cached
    platform = _serial_platform.get(serial, "android")
    kwargs: Dict[str, Any] = {}
    # 真机与虚拟机都要：两条 iOS 链路的 open_driver 都会在 WDA 起来之前推进度，
    # 而这段等待正是用户盯着空白镜像的时间（虚拟机冷启动实测 8.8 秒）。
    if on_status is not None and platform in P.family_platforms("ios"):
        kwargs["on_status"] = on_status
    try:
        drv = _open_driver_by_platform(serial, platform, **kwargs)
    except Exception:
        if platform == "android" and not serial.startswith("harmony-vm:"):
            with _android_vm_cache_lock:
                _check_android_cache_identity(serial, None)
        raise
    if platform == "android" and not serial.startswith("harmony-vm:"):
        with _android_vm_cache_lock:
            _check_android_cache_identity(serial, None)
            _driver_cache[serial] = drv
    else:
        _driver_cache[serial] = drv
    return drv


def _prepare_harmony_before_open(
    serial: str,
    *,
    wake_policy: Optional[Dict[str, bool]] = None,
) -> None:
    """HarmonyOS Run 前纯 hdc 唤醒，必须能在 hmdriver2 初始化前执行。"""
    from ai_phone.agent.drivers.harmony import prepare_harmony_for_run  # noqa: PLC0415

    prepare_harmony_for_run(
        serial,
        screen_size=_serial_screen_size.get(serial),
        swipe=bool((wake_policy or {}).get("wake_swipe")),
    )


def _wake_harmony_on_enter(serial: str) -> None:
    """进入工作台/启动镜像前只点亮 HarmonyOS，手动上滑交给用户。"""
    from ai_phone.agent.drivers.harmony import prepare_harmony_for_run  # noqa: PLC0415

    prepare_harmony_for_run(
        serial,
        screen_size=_serial_screen_size.get(serial),
        force=True,
        swipe=False,
    )


def _check_ios_driver_health(serial: str) -> Tuple[bool, str]:
    """纯只读探活：判断缓存里 iOS driver 对应的 WDA 是否还活着。

    返回 ``(healthy, reason)``：
      * ``healthy=True``：要么缓存里就没这把 driver，要么 ``/status`` 通。
      * ``healthy=False``：driver 在 cache、但 WDA 不可达；``reason`` 解释原因。

    本函数**不做任何处置**——不 close、不摘 cache、不 spawn——只回答"健康不健
    康"。如何处置交给 ``_handle_ios_driver_unhealthy``，由 policy 决定是 auto
    的"close + 重建"还是 stable 的"留着 + 报错"。这样一来，stable 下"WDA /status
    抖动一下就被打断"的扰动彻底消失。详见 §7.3 / §7.0.1 #2。

    stable 模式下额外做有限重试：单次 /status 失败不立刻判 unhealthy，按
    300ms → 800ms 节拍补两次 probe，避免一次网络抖动直接报死。
    """
    drv = _driver_cache.get(serial)
    if drv is None or getattr(drv, "platform", None) != "ios":
        return True, "no_cache"
    try:
        from .drivers.ios import _WDA_CLIENT_MAP  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        return False, f"WDA client 全局 map 不可用：{exc}"
    cli = _WDA_CLIENT_MAP.get(serial)
    if cli is None:
        return False, "WdaClient 未登记在全局 map"

    policy = get_ios_wda_lifecycle_policy()
    # auto 路径维持单次 probe 语义，与本拆分引入前完全等价。
    # stable 路径做有限重试（§7.3）：300ms → 800ms，三次都失败才算 unhealthy。
    probe_intervals = (0.3, 0.8) if policy.is_stable else ()
    last_reason = ""
    for attempt in range(1 + len(probe_intervals)):
        try:
            st = cli.status() or {}
            if not st:
                last_reason = "WDA /status 返回空"
            else:
                return True, ""
        except Exception as exc:  # noqa: BLE001
            last_reason = f"WDA /status 异常：{exc}"
        if attempt < len(probe_intervals):
            time.sleep(probe_intervals[attempt])
    return False, last_reason or "WDA /status 不可达"


def _handle_ios_driver_unhealthy(serial: str, reason: str) -> bool:
    """处置探活已经判定为 unhealthy 的 iOS driver。

    auto: 老的 close + 摘 cache 语义——下一次 ``_get_or_open_driver`` 会重新
          拉起 xcodebuild + 建 session，调试期热拔插自愈不下降。
    stable: 不 close、不摘 cache、不重建，仅 warn 一行；返回 False 让调用方
          抛 ``StableWdaUnavailable`` 或显式 device_status 通知浏览器，告诉
          用户走"拔 USB → 人工准备 → 重插"那一套。

    返回值与历史 ``_invalidate_dead_ios_driver`` 对齐：True=真的清理了缓存
    （调用方知道下次是冷启动），False=未清理（stable 下不主动 close）。
    """
    policy = get_ios_wda_lifecycle_policy()
    drv = _driver_cache.get(serial)
    if drv is None or getattr(drv, "platform", None) != "ios":
        return False

    if not policy.allow_driver_invalidation_close():
        logger.warning(
            "iOS driver 缓存疑似失效 serial={} reason={} — lifecycle={} 跳过 close+重建，"
            "{}",
            serial, reason, policy.mode.value,
            policy.stable_unavailable_message(reason),
        )
        return False

    logger.warning(
        "iOS driver 缓存已失效 serial={} reason={} — 丢弃并在下次 open 时重建",
        serial, reason,
    )
    try:
        drv.close()
    except Exception:  # noqa: BLE001
        pass
    _driver_cache.pop(serial, None)
    return True


def _drop_ios_driver_cache_after_usb_disconnect(serial: str) -> None:
    """Forget cached iOS driver state after a trusted USB disconnect.

    Stable lifecycle intentionally keeps the driver cache when WDA drops while
    the device is still present: that is the "do not auto-restart" guard. A real
    USB removal is different. It defines a new insertion session, so any cached
    WDA client/forwarder/xcodebuild handle belongs to the old session and must
    not block the next workbench entry from spawning WDA again.
    """
    drv = _driver_cache.pop(serial, None)
    if drv is not None:
        try:
            drv.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("iOS USB 断开后关闭旧 driver 异常 serial={}: {}", serial, exc)
        logger.info("iOS USB 断开，已丢弃旧 driver/WDA 缓存 serial={}", serial)
        return

    # Defensive cleanup for partially-opened paths where WdaClient was registered
    # but the driver never made it into _driver_cache.
    try:
        from .drivers.ios import _PORT_ALLOC_LOCK, _WDA_CLIENT_MAP  # noqa: PLC0415

        with _PORT_ALLOC_LOCK:
            _WDA_CLIENT_MAP.pop(serial, None)
    except Exception as exc:  # noqa: BLE001
        logger.debug("iOS USB 断开后清理 WDA client map 异常 serial={}: {}", serial, exc)


def _invalidate_dead_ios_driver(serial: str) -> bool:
    """热拔插自愈：若缓存里的 iOS driver 对应的 WDA 已经不可达，
    就把它关掉 + 从 ``_driver_cache`` 摘掉，让下一次 ``_get_or_open_driver``
    重新拉起 xcodebuild + 建 session。

    背景：iOS 拔线时设备端的 WDA 会跟着死，但老 driver 实例还在 cache 里；
    此时走 mirror 重开会复用到这把"死 driver"，所有 WDA HTTP 立刻 502。

    返回 True 表示真的清理了缓存（调用方知道接下来是一次"冷启动"），False
    表示缓存健康或本来就没有缓存。

    **薄壳保留**（§7.0.1 #2 / §7.3）：本函数内部委托给"检测 + 处置"两段。
    auto 路径行为与拆分前完全一致；stable 路径下处置端会变为"不 close、不
    摘 cache，返回 False"——但 stable 下：
      * ``_maybe_preload_ios`` 已被 ``allow_preload()=False`` 短路，
        ``_preload_ios_worker`` 整体不会被进入，该调用路径天然消失；
      * ``_handle_start_mirror`` 必须自行 catch ``StableWdaUnavailable`` 或
        检查返回 False 后显式生成 device_status 推到浏览器，否则 dead driver
        会留在 cache 里继续被复用，比 auto 还糟（详见 §7.0.1 #2 说明）。
    """
    healthy, reason = _check_ios_driver_health(serial)
    if healthy:
        return False
    return _handle_ios_driver_unhealthy(serial, reason)


def _make_device_status_reporter(
    ws_client: "AgentWSClient",
    loop: asyncio.AbstractEventLoop,
    serial: str,
) -> Any:
    """返回一个线程安全的 callable(stage, title, hint, elapsed_ms)，
    把 WDA 启动进度等设备状态封装成 ``MSG_DEVICE_STATUS`` 发给 Server。

    因为 launcher 的 on_status 是在子线程（_drain_output / locked_watcher）里
    触发的，这里用 ``asyncio.run_coroutine_threadsafe`` 把 ``ws_client.send``
    转回 event loop 执行。发送失败只打 debug，不影响主路径。
    """
    def _reporter(stage: str, title: str, hint: str, elapsed_ms: int) -> None:
        msg = {
            "type": P.MSG_DEVICE_STATUS,
            "serial": serial,
            "stage": stage,
            "title": title or "",
            "hint": hint or "",
            "elapsed_ms": int(elapsed_ms or 0),
            "ts": time.time(),
        }
        try:
            asyncio.run_coroutine_threadsafe(ws_client.send(msg), loop)
        except Exception as exc:  # noqa: BLE001
            logger.debug("device_status 上报失败 serial={}: {}", serial, exc)
        if stage == "ready":
            try:
                asyncio.run_coroutine_threadsafe(
                    _send_ios_readiness_probe_once(ws_client, serial),
                    loop,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("device_readiness ready 补发调度失败 serial={}: {}", serial, exc)

    return _reporter


async def _send_ios_readiness_probe_once(ws_client: "AgentWSClient", serial: str) -> None:
    """After WDA reports ready, immediately publish the iOS readiness verdict.

    The periodic readiness supervisor also probes this, but it de-dupes state
    transitions and may race with WS reconnects. A one-shot probe on WDA-ready
    keeps the home page and scheduler aligned with the workbench path without
    changing the readiness criteria.
    """
    if _serial_platform.get(serial) != "ios":
        return
    try:
        from .health.probe import IosProbe  # noqa: PLC0415

        outcome = await IosProbe(
            serial,
            timeout_sec=float(get_settings().readiness_probe_timeout_sec),
        ).probe()
        sent = await ws_client.send(
            {
                "type": P.MSG_DEVICE_READINESS,
                "serial": serial,
                "platform": "ios",
                "ready": bool(outcome.ready),
                "not_ready_reason": outcome.not_ready_reason,
                "hint": outcome.hint,
                "fail_streak": 0 if outcome.ready else 1,
                "ts": time.time(),
            }
        )
        if not sent:
            logger.debug("iOS WDA ready 后补发 readiness 未发送成功 serial={}", serial)
            return
        logger.info(
            "iOS WDA ready 后补发 readiness serial={} ready={} reason={}",
            serial,
            outcome.ready,
            outcome.not_ready_reason,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("iOS WDA ready 后补发 readiness 失败 serial={}: {}", serial, exc)


from .device_activity import device_activity


class _RunSupervisor:
    """跟踪当前 Agent 正在跑的所有 run（run_id → task / bridge）。"""

    def __init__(self) -> None:
        self._runs: Dict[str, Dict[str, Any]] = {}
        # 进程级可靠上报队列（统一收发室），由 run() 创建后注入。bridge 与各旁路都
        # 用它发可靠上报；它跨 run 存活、run 结束不销毁，所以终态不丢。
        self.reporter: Optional[ReliableReporter] = None

    def is_busy(self, serial: str) -> bool:
        self._drop_done()
        return any(r["serial"] == serial for r in self._runs.values())

    def register(self, run_id: str, serial: str, task: asyncio.Task, bridge: RunnerBridge) -> None:
        device_activity.acquire(serial)
        self._runs[run_id] = {"serial": serial, "task": task, "bridge": bridge}

        def _cleanup(done: asyncio.Task) -> None:
            device_activity.release(serial)
            self._runs.pop(run_id, None)
            if done.cancelled():
                return
            try:
                exc = done.exception()
            except Exception:  # noqa: BLE001
                return
            if exc is not None:
                logger.error("runner task 提前异常 run_id={}: {}", run_id, exc)

        task.add_done_callback(_cleanup)

    def pop(self, run_id: str) -> Optional[Dict[str, Any]]:
        return self._runs.pop(run_id, None)

    def get(self, run_id: str) -> Optional[Dict[str, Any]]:
        self._drop_done()
        return self._runs.get(run_id)

    def all_tasks(self) -> List[asyncio.Task]:
        self._drop_done()
        return [r["task"] for r in self._runs.values()]

    def _drop_done(self) -> None:
        for run_id, entry in list(self._runs.items()):
            task = entry.get("task")
            if isinstance(task, asyncio.Task) and task.done():
                self._runs.pop(run_id, None)


# ------------------------------------------------------------------
# iOS 预热（即插即用模式）
# ------------------------------------------------------------------
# rescan 发现新的 online iOS 设备时，如果 AI_PHONE_IOS_WDA_PRELOAD=true，
# 就起一个 daemon 线程在后台把 WDA 拉起来，不等浏览器点"进入工作台"。
# 启动进度通过 MSG_DEVICE_STATUS 推回 server，首页/工作台都能看到。
#
# 这两个 ref 由 ``run()`` 在 ws 客户端就绪后注入；在它们被设置前所有 preload
# 操作都会 silently no-op，避免模块加载期触发。
_ws_client_ref: Optional["AgentWSClient"] = None
_event_loop_ref: Optional[asyncio.AbstractEventLoop] = None

# 记录当前 rescan 里看到的、已启过预热线程的 iOS serial 集合。
# 设备从 usbmux 列表消失（真拔线）时被摘掉；这样下次重插能再次触发一轮预热。
# 注意：**不**按 status 过滤——lockdown 抽风时设备会被误标 unauthorized，如果
# 摘掉会导致 "agent 重启 + 首次 rescan 碰上 lockdown 抽风 → 永远不 preload →
# WDA 永远起不来" 的死循环。preload worker 失败时会写 fail_ts 做 cooldown，
# 比按 status 过滤更稳。
_preloaded_ios_serials: Set[str] = set()
_preload_lock = threading.Lock()

# serial → 最近一次 preload 失败的 monotonic 时间。cooldown 内不再派发，避免
# 真未授权 / 未信任 的设备每 5s 起一次 xcodebuild。
_preload_fail_ts: Dict[str, float] = {}
_PRELOAD_RETRY_COOLDOWN_SEC = 45.0
_stable_preload_skip_logged = False

# §7.5.1.2 拔插会话语义：每次 rescan 用上一次的 iOS udid 集合对比当前集合，
# 不在新集合里的 udid 视为"USB 拔出"，喂给 ios_wda_lifecycle policy 清掉 spawn
# 标记，让下一次插入又算作一次新的"插入会话"。
#
# 判定离线必须用"udid 完全从 usbmux 列表消失"这一信号——不要用
# ``status != "online"`` 过滤（unauthorized / passcode_locked 仍属于"在场但需
# 人工解锁"，清状态会让用户解锁后又被允许 spawn 一次，不符合"我没拔啊"的预期）。
# auto 下 policy 内部不维护 _spawned_serials，本钩子等同 no-op，但**钩子本身永
# 远跑**，确保两种模式走相同的代码路径（§7.0.1 #4）。
_last_seen_ios_serials: Set[str] = set()


def _try_wake_ios(serial: str) -> None:
    """尝试把 iPhone 屏幕点亮。WDA 已就绪才有效。

    策略：先 ``unlock``（WDA 内部会判断锁屏状态，没锁就 no-op），失败降级
    ``press_button home``。两步都失败只打 warning，不抛——唤醒是锦上添花，
    不应该阻塞主流程。
    """
    try:
        from .drivers.ios import _WDA_CLIENT_MAP  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return
    cli = _WDA_CLIENT_MAP.get(serial)
    if cli is None:
        return
    try:
        cli.unlock()
        logger.info("iOS 唤醒屏幕成功 serial={} via wda.unlock", serial)
        return
    except Exception as exc:  # noqa: BLE001
        logger.debug("wda.unlock 失败 serial={} : {}，降级 press home", serial, exc)
    try:
        cli.press_button("home")
        logger.info("iOS 唤醒屏幕成功 serial={} via press home", serial)
    except Exception as exc:  # noqa: BLE001
        logger.warning("iOS 唤醒屏幕失败 serial={} : {}", serial, exc)


def _preload_ios_worker(serial: str) -> None:
    """后台线程：启动 WDA 并（可选）唤醒屏幕。"""
    settings = get_settings()
    reporter = None
    if _ws_client_ref is not None and _event_loop_ref is not None:
        try:
            reporter = _make_device_status_reporter(
                _ws_client_ref, _event_loop_ref, serial
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("构造 device_status reporter 失败 serial={}: {}", serial, exc)

    # 热拔插：上次的 driver 缓存可能对应已死的 WDA，先健康检查一次
    try:
        _invalidate_dead_ios_driver(serial)
    except Exception:  # noqa: BLE001
        pass

    try:
        if reporter is not None:
            try:
                reporter("initializing", "WDA 预热中",
                         "插入即启动：正在后台建立 WDA 会话，稍等…", 0)
            except Exception:  # noqa: BLE001
                pass
        _get_or_open_driver(serial, on_status=reporter)
        logger.info("iOS 预热成功 serial={}", serial)
        if settings.ios_wake_on_enter:
            _try_wake_ios(serial)
    except Exception as exc:  # noqa: BLE001
        logger.warning("iOS 预热失败 serial={} reason={}", serial, exc)
        with _preload_lock:
            _preloaded_ios_serials.discard(serial)
            _preload_fail_ts[serial] = time.monotonic()
        if reporter is not None:
            try:
                reporter(
                    "error",
                    "WDA 预热失败",
                    f"{int(_PRELOAD_RETRY_COOLDOWN_SEC)}s 后自动重试；"
                    f"若持续失败请看 agent 终端日志: {exc}",
                    0,
                )
            except Exception:  # noqa: BLE001
                pass


def _maybe_preload_ios(infos: List[Any]) -> None:
    """扫到任意 iOS 设备就起线程预热（受 cooldown 保护）。

    为什么不按 status 过滤：
      lockdown StartSession 在 iOS 18/26 + 锁屏 / session 老化时会 PasswordProtected，
      使得 ``list_ios_devices`` 只能把该设备标 unauthorized。如果只认 online 才 preload，
      就会陷入 "rescan 见 unauthorized → 不 preload → WDA 不起 → 下次还是 unauthorized"
      的死循环。正解是**只要 usbmux 还能看到这个 udid**（说明 USB 物理通路没问题），
      就派一次 preload 去拉 WDA——xcodebuild 走的是 instruments，不依赖 lockdown。
      失败则走 cooldown。

    stable 模式（``AI_PHONE_IOS_WDA_LIFECYCLE_MODE=stable``）会在顶部短路：
    部署期不允许 agent 主动拉 WDA，避免设备空闲时突然出现"WDA 编译中"。
    详见 docs/ios-setup（iOS接入指南）.md。
    auto 模式下 ``allow_preload()`` 恒为 True，与本短路引入前完全等价。
    """
    policy = get_ios_wda_lifecycle_policy()
    if not policy.allow_preload():
        global _stable_preload_skip_logged
        # 静默 no-op：stable 下 rescan 每次都过这里，info 级会被刷屏；debug 留一条便于追踪
        if not _stable_preload_skip_logged:
            _stable_preload_skip_logged = True
            logger.debug(
                "iOS WDA 生命周期 mode={}，跳过 preload（部署期不主动拉 WDA）",
                policy.mode.value,
            )
        return
    settings = get_settings()
    if not settings.ios_wda_preload:
        return
    if _ws_client_ref is None or _event_loop_ref is None:
        return
    present_ios: Set[str] = set()
    for info in infos:
        try:
            plat = getattr(info, "platform", None)
            status = getattr(info, "status", None)
            serial = getattr(info, "serial", None)
        except Exception:  # noqa: BLE001
            continue
        # offline 就别试了，usbmux 都连不上 xcodebuild 也没戏
        if plat == "ios" and serial and status != "offline":
            present_ios.add(str(serial))
    now = time.monotonic()
    with _preload_lock:
        stale = _preloaded_ios_serials - present_ios
        for s in stale:
            _preloaded_ios_serials.discard(s)
            _preload_fail_ts.pop(s, None)
            logger.debug("iOS 预热记录摘除 serial={}（设备已拔出）", s)
        new_serials = present_ios - _preloaded_ios_serials
        # 已有活 driver：标记一下就够，不用再起线程
        for s in list(new_serials):
            if s in _driver_cache:
                _preloaded_ios_serials.add(s)
                new_serials.discard(s)
        # cooldown 内的 serial 不再派发
        for s in list(new_serials):
            last_fail = _preload_fail_ts.get(s)
            if last_fail is not None and (now - last_fail) < _PRELOAD_RETRY_COOLDOWN_SEC:
                new_serials.discard(s)
        for s in new_serials:
            _preloaded_ios_serials.add(s)
            t = threading.Thread(
                target=_preload_ios_worker,
                args=(s,),
                name=f"ios-preload-{s[-6:]}",
                daemon=True,
            )
            t.start()
            logger.info("iOS 预热线程已派发 serial={}（AI_PHONE_IOS_WDA_PRELOAD=true）", s)


# 上一份"被认定可信"的 iOS DeviceInfo 列表快照。
#
# 修 Codex 三审 P2：仅靠 _emit_ios_disconnect_events 在 scan_ok=False 时跳过
# 还不够——下游 ws_client._rescan_loop 看到 _device_provider() 返回的 serial
# 集合少了 iOS，就会触发 MSG_HELLO；server 端 _upsert_devices 直接 DELETE 不
# 在场的设备，导致浏览器卡片闪烁、Hub/DB 短暂认为 iPhone 拔了。
#
# 修复策略：在 _device_provider 内做一层"iOS 快照保鲜"——
#   * was_last_ios_scan_ok() == True ：把本次 iOS 部分写入快照（覆盖式更新）
#   * was_last_ios_scan_ok() == False：把本次 iOS 部分撤掉，用快照补回去
# 这一层只处理 iOS，Android / Harmony 原样透传；Harmony 自身的 hdc
# 短暂漏扫防抖由紧随其后的 ``_apply_harmony_snapshot_debounce`` 独立处理。
# 修补后的 infos 再喂下游 _record_serial_platform /
# _emit_ios_disconnect_events / _maybe_preload_ios，保证"agent 内部状态"与
# "上报给 server 的真相"完全一致。
_last_good_ios_snapshot: List[Any] = []
# Harmony 的 hdc 全局扫描偶发返空时，不能立即把设备从 rehello
# 里删掉：Server 会连同 readiness 快照一起清空，下一轮重新扫到后
# 前端就会先显示“等待探活”。仅对 Harmony 做 serial 粒度的短防抖：
# 连续 3 轮（默认约 15s）都缺失才认为真拔线；期间 readiness 仍会
# 按 serial 定向探测，不会把不通的设备继续当成可派单。
_HARMONY_SCAN_MISS_THRESHOLD = 3
_last_harmony_snapshot: Dict[str, Any] = {}
_harmony_scan_misses: Dict[str, int] = {}
# 设备仍靠上次快照保留在 UI 里，但本轮 hdc 扫描已经没看到它。
# readiness 用这个集合区分「正常在线设备的偶发 probe 失败」与「缓存设备
# 的定向 probe 失败」：后者必须立即停止派单，不能再等三次失败阈值。
_stale_harmony_snapshot_serials: Set[str] = set()
_android_vm_manager: Optional[Any] = None
_harmony_vm_manager: Optional[Any] = None
_harmony_vm_mirror_supervisor: Optional[Any] = None
_ios_sim_manager: Optional[Any] = None


def _drop_harmony_vm_driver_cache(serial: str) -> None:
    """VM 回收前关闭并摘掉通用 Harmony driver，避免遗留 FPort/socket。"""
    if _harmony_vm_mirror_supervisor is not None:
        _harmony_vm_mirror_supervisor.stop(serial)
    drv = _driver_cache.pop(serial, None)
    if drv is None:
        return
    try:
        drv.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Harmony VM 回收时关闭 driver cache 失败 serial={}: {}", serial, exc)


def _drop_ios_sim_driver_cache(serial: str) -> None:
    """虚拟机停止/删除前关掉并摘掉缓存的 driver。

    停止时 manager 已经把 WDA 端点从登记表摘掉、端口也还回池子了，但
    ``_driver_cache`` 里那个 driver 还攥着旧的 ``WdaClient``。不清的话，虚拟机
    重启后再进工作台，``_get_or_open_driver`` 命中缓存直接返回，
    ``open_ios_simulator_driver`` **根本不会被调到**，端点也就永远补不回来，
    镜像启动时直接报「端点未登记」。

    语义对齐安卓：停止 = 彻底交还，下一次启动是全新一次，不留任何上一次的句柄。
    """
    drv = _driver_cache.pop(serial, None)
    if drv is None:
        return
    try:
        drv.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("iOS 虚拟机回收时关闭 driver cache 失败 serial={}: {}", serial, exc)


def _device_provider() -> List[Dict[str, Any]]:
    infos = list_all_devices()
    if _android_vm_manager is not None:
        try:
            infos = _android_vm_manager.decorate_devices(infos)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Android VM 设备标记失败（忽略，不影响普通设备扫描）：{}", exc)
    if _harmony_vm_manager is not None:
        try:
            infos = _harmony_vm_manager.decorate_devices(infos)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Harmony VM 设备标记失败（保留普通 Harmony 设备上报）：{}", exc)
    if _ios_sim_manager is not None:
        try:
            infos = _ios_sim_manager.decorate_devices(infos)
        except Exception as exc:  # noqa: BLE001
            logger.warning("iOS 虚拟机设备标记失败（忽略，不影响其他平台）：{}", exc)
    infos = _apply_ios_snapshot_freshness(infos)
    infos = _apply_harmony_snapshot_debounce(infos)
    if _harmony_vm_manager is not None:
        # Harmony scan debounce may retain a stopped A for a few ticks after
        # B takes the same HDC port. Keep only active managed VM identities.
        from ai_phone.agent.harmony_vm.registry import is_managed_vm_identity_active

        infos = [
            info for info in infos
            if not str(getattr(info, "serial", "")).startswith("harmony-vm:")
            or is_managed_vm_identity_active(str(info.serial))
        ]
    _record_serial_platform(infos)
    _emit_ios_disconnect_events(infos)
    _maybe_preload_ios(infos)
    return [d.to_dict() for d in infos]


def _apply_ios_snapshot_freshness(infos: List[Any]) -> List[Any]:
    """根据 ``was_last_ios_scan_ok()`` 决定保留还是替换本次的 iOS 部分。

    详见 ``_last_good_ios_snapshot`` 文档头。这是一道"对外可见的真相"保鲜
    层——如果当前 iOS 扫描结果可信，就更新快照、原样返回；如果不可信
    （usbmuxd 抖动 / 空列表 streak 未到阈值 / pmd3 未装），就把本次 iOS 段
    替换成上一份可信快照，保证 ws_client 上报给 server 的 serial 集合不
    抖动。
    """
    global _last_good_ios_snapshot
    try:
        from .drivers.ios import was_last_ios_scan_ok  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        # iOS 模块整体不可用（pmd3 未装）→ 没有 iOS 设备需要保鲜，原样返回
        return infos

    non_ios = [i for i in infos if getattr(i, "platform", None) != "ios"]
    cur_ios = [i for i in infos if getattr(i, "platform", None) == "ios"]
    if was_last_ios_scan_ok():
        # 可信扫描：覆盖式更新快照。即使本次 cur_ios=[]（真的没插 iOS 设备
        # 或者已经被 streak 状态机确认为真拔出）也要更新——快照本身就要
        # 反映"上一份可信扫描"的真实内容。
        _last_good_ios_snapshot = list(cur_ios)
        return infos
    # 不可信扫描：撤掉本次 iOS 段（通常是个空列表，但即使有部分残留也以快照
    # 为准，避免"半新半旧"造成的混合态），用快照补回去
    if cur_ios:
        logger.debug(
            "iOS 扫描不可信但本次仍带 {} 个 iOS 项，按快照覆盖以保持一致性",
            len(cur_ios),
        )
    logger.debug(
        "iOS 扫描不可信，沿用上一份可信快照（{} 个 iOS 设备）维持 rehello 稳定",
        len(_last_good_ios_snapshot),
    )
    return non_ios + list(_last_good_ios_snapshot)


def _reset_ios_snapshot_for_tests() -> None:
    """测试钩子：清空 iOS 快照状态。仅供单测使用。"""
    global _last_good_ios_snapshot
    _last_good_ios_snapshot = []


def _apply_harmony_snapshot_debounce(infos: List[Any]) -> List[Any]:
    """Harmony 设备单轮缺失防抖，避免 rehello 误删 readiness。

    不使用一整份“最后快照”覆盖当前结果，而是按 serial 独立计数：
    两台设备中只漏一台时，不会把另一台的新数据也回滚。真拔线
    连续达到阈值后仍会被正常摘除，这不是永久伪装 online 的兜底。
    """
    from ai_phone.ai_connect.hdc_proxy import forwarded_hdc_targets
    from .drivers import known_forwarded_hdc_targets, was_last_device_scan_ok

    non_harmony = [i for i in infos if getattr(i, "platform", None) != "harmony"]
    current = {
        str(getattr(info, "serial", "") or ""): info
        for info in infos
        if getattr(info, "platform", None) == "harmony"
        and str(getattr(info, "serial", "") or "")
    }

    # A stale alias may now belong to a newly attached local proxy.
    retained = _last_harmony_snapshot.keys() - current.keys()
    if not was_last_device_scan_ok("harmony"):
        retained.update(current)
    forwarded = known_forwarded_hdc_targets()
    unconfirmed = retained - forwarded
    if unconfirmed:
        forwarded.update(forwarded_hdc_targets(unconfirmed))
    for serial in forwarded:
        current.pop(serial, None)
        _last_harmony_snapshot.pop(serial, None)
        _harmony_scan_misses.pop(serial, None)
        _stale_harmony_snapshot_serials.discard(serial)

    for serial, info in current.items():
        _last_harmony_snapshot[serial] = info
        _harmony_scan_misses[serial] = 0
        _stale_harmony_snapshot_serials.discard(serial)

    for serial in list(_last_harmony_snapshot):
        if serial in current:
            continue
        misses = _harmony_scan_misses.get(serial, 0) + 1
        if misses >= _HARMONY_SCAN_MISS_THRESHOLD:
            _last_harmony_snapshot.pop(serial, None)
            _harmony_scan_misses.pop(serial, None)
            _stale_harmony_snapshot_serials.discard(serial)
            logger.info(
                "Harmony 设备连续 {} 轮扫描缺失，确认移出 serial={}",
                misses,
                serial,
            )
            continue
        _harmony_scan_misses[serial] = misses
        _stale_harmony_snapshot_serials.add(serial)
        logger.debug(
            "Harmony 设备本轮扫描缺失，暂保留快照 serial={} miss={}/{}",
            serial,
            misses,
            _HARMONY_SCAN_MISS_THRESHOLD,
        )

    return non_harmony + list(_last_harmony_snapshot.values())


def _is_harmony_snapshot_stale(serial: str) -> bool:
    """返回该设备是否只因扫描防抖而暂留在快照中。"""
    return str(serial or "") in _stale_harmony_snapshot_serials


def _reset_harmony_snapshot_for_tests() -> None:
    """测试钩子：清空 Harmony 扫描防抖状态。仅供单测使用。"""
    _last_harmony_snapshot.clear()
    _harmony_scan_misses.clear()
    _stale_harmony_snapshot_serials.clear()


def _emit_ios_disconnect_events(infos: List[Any]) -> None:
    """对比上一次 rescan 看到的 iOS udid 集合，把消失的喂给 lifecycle policy。

    详见 docs/ios-setup（iOS接入指南）.md。

    auto 模式下 policy 内部不维护 ``_spawned_serials``，``on_device_disconnected``
    直接 return，整段是 no-op；但**这段代码本身永远跑**，不带 mode 判断，让两
    种模式走相同的代码路径，避免后续 stable 路径出现"只在 stable 跑的状态机
    缺少更新"这类 bug（§7.0.1 #4）。

    **抖动保护**（修 P1 / Codex 审查）：本函数只有在 ``list_ios_devices`` 报告
    "本轮 USB 扫描可信"时才更新拔插会话状态。macOS 上 usbmuxd 偶发抖动会让
    ``usbmux.list_devices()`` 抛异常 / 返回空列表，几百毫秒后又恢复——如果直接
    用 ``current_ios_serials`` 跟 ``_last_seen_ios_serials`` 做差集，会把"全部
    在线 iOS"误判成"全部拔出"，下一次成功扫描时又被视为"新插入"，让 stable
    模式偷偷允许 agent 再 spawn 一次 WDA，打破方案 §6.1 "拔插=唯一重置入口"
    的核心承诺。
    """
    global _last_seen_ios_serials

    # 不可信扫描（usbmux 抖动 / pmd3 未装）→ 完全跳过本轮 disconnect 判定，
    # 也**不更新** _last_seen_ios_serials。下一轮扫描成功时再用上一次可信
    # 快照做差集，能避免抖动期被误判为拔线。
    try:
        from .drivers.ios import was_last_ios_scan_ok  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        # iOS 模块整体不可用（环境没装 pmd3）—— 没有 iOS 设备需要跟踪，安全 no-op
        return
    if not was_last_ios_scan_ok():
        logger.debug(
            "iOS USB 扫描结果不可信（usbmuxd 抖动或 iOS 平台禁用），"
            "本轮跳过拔插事件判定，保留上次快照（已记录 {} 个 udid）",
            len(_last_seen_ios_serials),
        )
        return

    current_ios_serials: Set[str] = set()
    for info in infos:
        try:
            plat = getattr(info, "platform", None)
            serial = getattr(info, "serial", None)
        except Exception:  # noqa: BLE001
            continue
        # 注意：**只看 udid 是否在 usbmux 列表里**，不参考 status。
        # unauthorized / passcode_locked 仍属于"在场但需人工解锁"，不应触发
        # disconnect——否则用户解锁后会被状态机误以为"新一次插入"又允许 spawn。
        if plat == "ios" and serial:
            current_ios_serials.add(str(serial))

    gone = _last_seen_ios_serials - current_ios_serials
    if gone:
        policy = get_ios_wda_lifecycle_policy()
        for serial in gone:
            try:
                policy.on_device_disconnected(serial)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "policy.on_device_disconnected 异常 serial={}: {}", serial, exc
                )
            _drop_ios_driver_cache_after_usb_disconnect(serial)
            # auto 下 policy 不维护集合，info 日志会刷屏；只在 stable 下打 info。
            # auto 下打 debug 留个观测点。
            if policy.is_stable:
                logger.info(
                    "iOS WDA 生命周期 — mode=stable，udid={} 已离线，"
                    "清空 stable spawn 标记和旧 driver 缓存（下次插入视为新一次插入会话）",
                    serial,
                )
            else:
                logger.debug(
                    "iOS rescan: udid={} 已离线（auto 模式无 spawn 标记需清）",
                    serial,
                )
    _last_seen_ios_serials = current_ios_serials


_V3_ARCHIVE_TASKS: "set[asyncio.Task[None]]" = set()


def _schedule_cache_archive(
    *,
    client: AgentWSClient,
    reporter: Any,
    driver: Any,
    run_id: str,
    serial: str,
    goal: str,
    attempt: int,
    recorder: Any,
    cache_mode: str,
    server_http_base: str,
) -> None:
    """首跑成功后**后台**归档成品（V2/V3）并回传（fire-and-forget）。

    严格不阻塞 case 完成：run_done 已由 runner emit、case 此刻即算结束；本调度只是
    把"整理 + 回传"丢到后台 task，整理→回传→Server 落库的几分钟时差可接受。
    """
    try:
        task = asyncio.create_task(
            _archive_and_report(
                client=client, reporter=reporter, driver=driver, run_id=run_id,
                serial=serial, goal=goal, attempt=attempt, recorder=recorder,
                cache_mode=cache_mode, server_http_base=server_http_base,
            ),
            name=f"cache-archive-{run_id}",
        )
    except RuntimeError as exc:
        logger.warning("缓存归档调度失败 run_id={}: {}", run_id, exc)
        return
    _V3_ARCHIVE_TASKS.add(task)
    task.add_done_callback(_V3_ARCHIVE_TASKS.discard)


async def _archive_and_report(
    *,
    client: AgentWSClient,
    reporter: Any,
    driver: Any,
    run_id: str,
    serial: str,
    goal: str,
    attempt: int,
    recorder: Any,
    cache_mode: str,
    server_http_base: str,
) -> None:
    """用首跑第一手数据整理成品（V2/V3），经 M3 可靠通道（reporter）回传 Server。"""
    try:
        from ai_phone.agent.trajectory_cache.archive import (  # noqa: PLC0415
            build_v1_archive,
            build_v2_archive,
            build_v3_archive,
        )

        # 屏幕尺寸用于把 normalized 坐标转绝对像素（doubao 系）；run 已结束、只读尺寸、安全。
        screen_size = (0, 0)
        try:
            w, h = await asyncio.to_thread(driver.window_size)
            screen_size = (int(w), int(h))
        except Exception:  # noqa: BLE001
            pass

        common: Dict[str, Any] = dict(
            goal=goal,
            device_serial=serial,
            source_run_id=run_id,
            source_vlm_backend=str(getattr(get_settings(), "vlm_backend", "") or ""),
            platform=_serial_platform.get(serial, ""),
            screen_size=screen_size,
            run_reason=recorder.finish_reason,
            completion_logs=recorder.completion_logs,
            steps=recorder.steps(),
        )
        async def _upload(data: bytes) -> str:
            return await _upload_cache_image(server_http_base, data)

        if cache_mode == "v3":
            archive = await build_v3_archive(**common, upload_image=_upload)
            has_actions = bool(archive.get("actions"))
        elif cache_mode == "v2":
            archive = await build_v2_archive(**common, upload_image=_upload)
            has_actions = bool((archive.get("trajectory_json") or {}).get("actions"))
        elif cache_mode == "v1":
            archive = await build_v1_archive(**common)
            has_actions = bool((archive.get("trajectory_json") or {}).get("actions"))
        else:
            return
        if not has_actions:
            logger.info(
                "缓存归档：首跑未整理出可回放动作，跳过回传 run_id={} mode={}", run_id, cache_mode
            )
            return
        archive_msg = {
            "type": P.MSG_CACHE_ARCHIVE,
            "run_id": run_id,
            "serial": serial,
            "attempt": attempt,
            "archive": archive,
        }
        if reporter is not None:
            await reporter.enqueue(archive_msg)
        else:
            await client.send(archive_msg)
        logger.info("成品缓存已整理回传 run_id={} mode={}", run_id, cache_mode)
    except Exception as exc:  # noqa: BLE001
        logger.warning("缓存归档回传失败 run_id={}: {}", run_id, exc)


async def _upload_cache_image(server_http_base: str, data: bytes) -> str:
    """上传 V2 landmark 证据图到 Server /files，返回 url（归档后台调；失败抛由调用方降级）。"""
    import httpx  # noqa: PLC0415

    async with httpx.AsyncClient(base_url=server_http_base, timeout=20.0) as http:
        resp = await http.post(
            "/api/files/upload",
            files={"file": ("landmark.jpg", data, "image/jpeg")},
            data={"content_type": "image/jpeg"},
        )
        resp.raise_for_status()
        return str(resp.json().get("url") or "")


async def _handle_start_run(
    client: AgentWSClient,
    supervisor: _RunSupervisor,
    msg: Dict[str, Any],
) -> None:
    run_id = str(msg.get("run_id") or "").strip()
    serial = str(msg.get("device_serial") or "").strip()
    goal = str(msg.get("goal") or "").strip()
    function_map_context = str(
        msg.get("function_map_context")
        or msg.get("functionMapContext")
        or ""
    ).strip()
    try:
        attempt = max(1, int(msg.get("attempt") or 1))
    except Exception:  # noqa: BLE001
        attempt = 1
    # 引擎选择：缺省 'vlm'（与历史行为完全等价）。'midscene' 等外接引擎走不同路径，
    # 比如不开 ai-phone driver、不走 vlm_loop。详见 `Midscene执行器接入方案.md`。
    engine = str(msg.get("engine") or "vlm").strip().lower() or "vlm"
    # M4 片1：命中缓存时 Server 随 start_run 下发回放快照。本片先记录、验证下发链路；
    # 实际本地回放在片2（V3 端到端）起接入。
    cache_snapshot = msg.get("cache_snapshot") or None
    # M4 片3b：本 run 的 effective_cache_mode（Server 下发）。首跑（未命中）且 ==v3 时，
    # 旁路收集第一手数据、成功后后台归档回传；命中回放看 cache_snapshot，不看本字段。
    cache_mode = str(msg.get("cache_mode") or "").strip().lower()
    if cache_snapshot:
        logger.info(
            "收到缓存命中快照 run_id={} mode={} actions={} landmarks={}（V1/V2/V3 本地回放）",
            run_id, cache_snapshot.get("cache_mode"),
            len(cache_snapshot.get("actions") or []),
            len(cache_snapshot.get("state_landmarks") or []),
        )
    raw_wake_policy = msg.get("wake_policy")
    wake_policy: Dict[str, bool] = (
        dict(raw_wake_policy) if isinstance(raw_wake_policy, dict) else {}
    )
    if not (run_id and serial and goal):
        logger.warning("start_run 参数不全 | run_id={} serial={} goal_len={}", run_id, serial, len(goal))
        return

    # 收尾熄屏由 Server 按本次入口已决：工作台 Run 不熄屏，队列 Run 按全局
    # AI_PHONE_SLEEP_AFTER_RUN 策略处理。字段缺失/类型错误必须显式暴露协议版本
    # 不一致，不能回退到 Agent 的本地配置或猜测任意默认值。
    should_sleep_after_run = msg.get("should_sleep_after_run")
    if type(should_sleep_after_run) is not bool:
        policy_error_done = {
            "type": P.MSG_RUN_DONE,
            "run_id": run_id,
            "serial": serial,
            "attempt": attempt,
            "result": "error",
            "message": "start_run_invalid_should_sleep_after_run: expected boolean",
            "steps": 0,
            "elapsed_ms": 0,
            "token_stats": {},
        }
        logger.error(
            "拒绝 start_run：缺少或非法 should_sleep_after_run | run_id={} serial={} value={!r}",
            run_id,
            serial,
            should_sleep_after_run,
        )
        if supervisor.reporter is not None:
            await supervisor.reporter.enqueue(policy_error_done)
        else:
            await client.send(policy_error_done)
        return

    if engine == "vlm" and not has_runtime_override():
        # 新版模型配置必须由 Server 下发并成功应用。没有 override 时只请求补发，
        # 本次 Run 直接失败，避免继续吃 Agent 本机旧式 VLM_* 残留。
        try:
            await client.send({"type": P.MSG_AGENT_CONFIG_REQUEST})
        except Exception:  # noqa: BLE001
            pass
        missing_config_done = {
            "type": P.MSG_RUN_DONE,
            "run_id": run_id,
            "serial": serial,
            "attempt": attempt,
            "result": "error",
            "message": "agent_config_not_applied: waiting for server PHONE_VLM config",
            "steps": 0,
            "elapsed_ms": 0,
            "token_stats": {},
        }
        if supervisor.reporter is not None:
            await supervisor.reporter.enqueue(missing_config_done)
        else:
            await client.send(missing_config_done)
        return

    if supervisor.is_busy(serial):
        # 设备忙、拒绝这次派发。bridge 还没建，但有进程级 reporter，这条终态同样
        # 走可靠队列（断线留存 / 重连补发），与其它终态一致地不丢。
        busy_done = {
            "type": P.MSG_RUN_DONE,
            "run_id": run_id,
            "serial": serial,
            "attempt": attempt,
            "result": "error",
            "message": "device busy on another run",
            "steps": 0,
            "elapsed_ms": 0,
            "token_stats": {},
        }
        if supervisor.reporter is not None:
            await supervisor.reporter.enqueue(busy_done)
        else:
            await client.send(busy_done)
        return

    # 终态前电源 hook 共享给 bridge 和 Run 主体：Runner 自己会 emit run_finish，
    # 旁路错误路径也会直接 send_run_done，所以必须由 bridge 统一调用且只调用一次。
    run_power: Dict[str, Any] = {"driver": None, "started": False}

    def _failure_progress() -> Dict[str, int]:
        restart = run_power.get("cache_restart")
        if restart is None:
            return {"steps": 0, "elapsed_ms": 0}
        return {
            "steps": int(run_power.get("restart_step") or restart.step_offset),
            "elapsed_ms": restart.elapsed_ms + int((time.monotonic() - run_power["restart_started_at"]) * 1000),
        }

    async def _sleep_after_run() -> None:
        if not bool(run_power["started"]):
            # 前置参数/driver 初始化失败不是一次真正开始的设备 Run，不额外碰设备。
            return

        driver = run_power["driver"]
        if driver is None:
            # 外接引擎不复用 ai-phone driver；但既然已实际执行且总开关明确打开，
            # 仍按相同平台 hook 打开一把 driver 执行熄屏。失败只显式记录，绝不改
            # 自动息屏时间或换用其他强制命令。
            try:
                driver = await run_blocking(_get_or_open_driver, serial)
                run_power["driver"] = driver
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Run 后熄屏跳过：无法打开设备 driver serial={}: {}", serial, exc
                )
                return

        logger.info(
            "Run 后统一熄屏策略执行 serial={} platform={}",
            serial,
            getattr(driver, "platform", "unknown"),
        )
        await run_blocking(driver.sleep_after_run)

    bridge = RunnerBridge(
        run_id=run_id,
        serial=serial,
        ws_send=client.send,
        server_http_base=client.server_http_base or get_settings().server_http_base,
        attempt=attempt,
        reporter=supervisor.reporter,
        # 工作台 Run 不挂收尾 hook，任务结束后保持屏幕；队列 Run 才在 run_done
        # 上报前执行。Agent 不再读取自己的全局 sleep_after_run 配置作判断。
        before_run_done=_sleep_after_run if should_sleep_after_run else None,
    )

    async def _run_task_body() -> None:
        nonlocal cache_mode
        # 外接引擎（如 midscene）不需要 ai-phone 自己的 driver 缓存：它们自带 ADB
        # 客户端，由 bridge 子进程操作设备。这里跳过 _get_or_open_driver 既省时间，
        # 也避免在不需要时把 iOS WDA / scrcpy 这类副作用带起来。
        driver = None
        if engine == "vlm":
            prepared_before_open = False
            settings = get_settings()
            platform_name = _serial_platform.get(serial, "android")
            if platform_name == "harmony" and settings.harmony_wake_before_run:
                bridge.emit(
                    log_event(
                        run_id,
                        1,
                        "设备电源",
                        "Run 前唤醒 HarmonyOS：power-shell wakeup"
                        + (" + 兜底上滑" if wake_policy.get("wake_swipe") else ""),
                    )
                )
                try:
                    await run_blocking(
                        _prepare_harmony_before_open,
                        serial,
                        wake_policy=wake_policy,
                    )
                    prepared_before_open = True
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Run 前唤醒 HarmonyOS 失败 serial={}", serial)
                    await bridge.send_run_done(
                        {
                            "type": P.MSG_RUN_DONE,
                            "run_id": run_id,
                            "serial": serial,
                            "attempt": attempt,
                            "result": "error",
                            "message": f"prepare_for_run_failed: {exc}",
                            "steps": 0,
                            "elapsed_ms": 0,
                            "token_stats": {},
                        }
                    )
                    return
            try:
                driver = await run_blocking(_get_or_open_driver, serial)
                run_power["driver"] = driver
            except Exception as exc:  # noqa: BLE001
                logger.exception("打开设备失败 serial={}", serial)
                await bridge.send_run_done(
                    {
                        "type": P.MSG_RUN_DONE,
                        "run_id": run_id,
                        "serial": serial,
                        "attempt": attempt,
                        "result": "error",
                        "message": f"open_driver_failed: {exc}",
                        "steps": 0,
                        "elapsed_ms": 0,
                        "token_stats": {},
                    }
                )
                return
            if (
                driver is not None
                and getattr(driver, "platform", "") == "android"
                and settings.android_wake_before_run
            ):
                bridge.emit(
                    log_event(
                        run_id,
                        1,
                        "设备电源",
                        "Run 前唤醒 Android：KEYCODE_WAKEUP + dismiss-keyguard",
                    )
                )
                await run_blocking(driver.prepare_for_run)
            elif (
                driver is not None
                and getattr(driver, "platform", "") == "harmony"
                and settings.harmony_wake_before_run
                and not prepared_before_open
            ):
                bridge.emit(
                    log_event(
                        run_id,
                        1,
                        "设备电源",
                        "Run 前唤醒 HarmonyOS：power-shell wakeup"
                        + (" + 兜底上滑" if wake_policy.get("wake_swipe") else ""),
                    )
                )
                await run_blocking(driver.prepare_for_run, wake_policy=wake_policy)
            elif (
                driver is not None
                and getattr(driver, "platform", "") == "ios"
                and getattr(settings, "ios_wake_before_run", False)
            ):
                bridge.emit(
                    log_event(
                        run_id,
                        1,
                        "设备电源",
                        "Run 前唤醒 iOS：wda.unlock",
                    )
                )
                await run_blocking(driver.prepare_for_run)

        # M4 片3a/4：命中缓存 → Agent 本地回放（替代 VLMRunner 首跑）。回放沿用上面
        # open 好的 driver + 唤醒；编排自己发 run_done 终态，清理由最外层 Run 生命周期
        # 边界统一完成；跑完直接 return，不再走下方首跑路径。
        cache_restart = None
        cache_takeover = None
        if engine == "vlm" and cache_snapshot:
            from ai_phone.agent.trajectory_cache.orchestrate import (  # noqa: PLC0415
                is_v1_cache_hit,
                is_v2_cache_hit,
                is_v3_cache_hit,
                run_v1_replay,
                run_v2_replay,
                run_v3_replay,
            )
            from ai_phone.agent.trajectory_cache.restart import V3RestartRequest, V3TakeoverRequest

            replay_coro = None
            if is_v3_cache_hit(cache_snapshot):
                replay_coro = run_v3_replay(
                    run_id=run_id,
                    serial=serial,
                    goal=goal,
                    attempt=attempt,
                    driver=driver,
                    bridge=bridge,
                    snapshot=cache_snapshot,
                    settings=get_settings(),
                    function_map_context=function_map_context,
                    server_http_base=client.server_http_base or get_settings().server_http_base,
                    restart_on_rescue_failure=True,
                )
            elif is_v2_cache_hit(cache_snapshot):
                replay_coro = run_v2_replay(
                    run_id=run_id,
                    serial=serial,
                    goal=goal,
                    attempt=attempt,
                    driver=driver,
                    bridge=bridge,
                    snapshot=cache_snapshot,
                    settings=get_settings(),
                    server_http_base=client.server_http_base or get_settings().server_http_base,
                )
            elif is_v1_cache_hit(cache_snapshot):
                replay_coro = run_v1_replay(
                    run_id=run_id,
                    serial=serial,
                    goal=goal,
                    attempt=attempt,
                    driver=driver,
                    bridge=bridge,
                    snapshot=cache_snapshot,
                    settings=get_settings(),
                )

            if replay_coro is not None:
                try:
                    run_power["started"] = True
                    cache_restart = await replay_coro
                except Exception as exc:  # noqa: BLE001
                    logger.exception("缓存回放异常 run_id={}", run_id)
                    await bridge.send_run_done(
                        {
                            "type": P.MSG_RUN_DONE,
                            "run_id": run_id,
                            "serial": serial,
                            "attempt": attempt,
                            "result": "error",
                            "message": f"trajectory_cache_orchestrate_crash: {exc}",
                            "steps": 0,
                            "elapsed_ms": 0,
                            "token_stats": {},
                        }
                    )
                    return
                if not isinstance(cache_restart, V3RestartRequest):
                    return
                cache_takeover = cache_restart if isinstance(cache_restart, V3TakeoverRequest) else None
                cache_mode = "v3"  # 旧 start_run 即使缺 cache_mode，也能从命中快照确认归档版本。
                run_power.update(cache_restart=cache_restart, restart_step=cache_restart.step_offset,
                                 restart_started_at=time.monotonic())
                # 同一次设备租约只切换一次，不递归返回缓存分支。
                if cache_takeover is not None:
                    bridge.emit(log_event(
                        run_id, 2, "V3长程救援 · 开始",
                        "保留当前页面，交接原始 Case、Map、子步骤与本轮执行记录；"
                        "不重新执行冷启动，不把接管后的半段轨迹归档成完整缓存。",
                    ))
                else:
                    bridge.emit(log_event(
                        run_id, 2, "V3完整首跑 · 开始",
                        "使用完整原始 Case 与 Map 重新开始；新执行器/记录器不继承旧缓存进度，"
                        "前置准备和断言沿用原首跑，新缓存仅来自新阶段成功轨迹。",
                    ))

        # M4 片3b/4c：首跑（未命中）且本 run 开了 V2/V3 缓存 → 旁路收集第一手执行数据，
        # run 成功后后台归档成品回传。只旁听已有事件流（bridge.emit + recorder.feed），
        # 不动 vlm_loop 核心。正常命中回放不到这里；V3 救援失败仅新首跑阶段到这里。
        from ai_phone.agent.trajectory_cache.restart import restart_report_event

        recorder = None
        run_emit = bridge.emit
        if engine == "vlm" and cache_mode in ("v1", "v2", "v3") and cache_takeover is None:
            from ai_phone.agent.trajectory_cache.recorder import (  # noqa: PLC0415
                TrajectoryRecorder,
            )

            recorder = TrajectoryRecorder(run_id)

            def run_emit(evt: Dict[str, Any], _b=bridge.emit, _r=recorder) -> None:
                # 只收新首跑事件；报告序号与 source_step 一致，action index 仍从1归档。
                output = restart_report_event(evt, cache_restart) if cache_restart is not None else evt
                if cache_restart is not None and type(output.get("step")) is int:
                    run_power["restart_step"] = max(run_power["restart_step"], output["step"])
                _b(output)
                _r.feed(output)
        elif cache_takeover is not None:
            def run_emit(evt: Dict[str, Any], _b=bridge.emit) -> None:
                output = restart_report_event(evt, cache_takeover)
                if type(output.get("step")) is int:
                    run_power["restart_step"] = max(run_power["restart_step"], output["step"])
                _b(output)

        try:
            if cache_takeover is not None:
                from ai_phone.agent.runner.long_rescue import LongRescueRunner

                runner = LongRescueRunner(
                    run_id=run_id, driver=driver, goal=goal,
                    function_map_context=function_map_context or None,
                    emit=run_emit, takeover=cache_takeover,
                )
            else:
                runner = build_runner(
                    engine=engine, run_id=run_id, serial=serial, driver=driver,
                    goal=goal, function_map_context=function_map_context or None,
                    emit=run_emit, settings=get_settings(),
                )
        except Exception as exc:  # noqa: BLE001
            await bridge.send_run_done(
                {
                    "type": P.MSG_RUN_DONE,
                    "run_id": run_id,
                    "serial": serial,
                    "attempt": attempt,
                    "result": "error",
                    "message": f"init_runner_failed: {exc}",
                    **_failure_progress(),
                    "token_stats": {},
                }
            )
            return

        try:
            run_power["started"] = True
            await runner.run()
            # M4 片3b：首跑成功 → 后台归档 V3 成品回传（fire-and-forget，绝不阻塞 case
            # 完成；run_done 已由 runner emit、case 此刻即算结束，归档/回传/落库慢慢来）。
            if recorder is not None and recorder.success:
                _schedule_cache_archive(
                    client=client,
                    reporter=supervisor.reporter,
                    driver=driver,
                    run_id=run_id,
                    serial=serial,
                    goal=goal,
                    attempt=attempt,
                    recorder=recorder,
                    cache_mode=cache_mode,
                    server_http_base=client.server_http_base or get_settings().server_http_base,
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Runner 异常 run_id={}", run_id)
            await bridge.send_run_done(
                {
                    "type": P.MSG_RUN_DONE,
                    "run_id": run_id,
                    "serial": serial,
                    "attempt": attempt,
                    "result": "error",
                    "message": f"runner_crash: {exc}",
                    **_failure_progress(),
                    "token_stats": {},
                }
            )

    async def _run_task() -> None:
        """覆盖 Run 从设备准备到正式执行的统一取消/清理边界。"""

        try:
            await _run_task_body()
        except asyncio.CancelledError:
            await bridge.send_run_done(
                {
                    "type": P.MSG_RUN_DONE,
                    "run_id": run_id,
                    "serial": serial,
                    "attempt": attempt,
                    "result": "cancelled",
                    "message": "stopped_by_server",
                    **_failure_progress(),
                    "token_stats": {},
                }
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Run 生命周期异常 run_id={}", run_id)
            await bridge.send_run_done(
                {
                    "type": P.MSG_RUN_DONE,
                    "run_id": run_id,
                    "serial": serial,
                    "attempt": attempt,
                    "result": "error",
                    "message": f"run_lifecycle_crash: {exc}",
                    **_failure_progress(),
                    "token_stats": {},
                }
            )
        finally:
            try:
                await bridge.aclose()
            finally:
                supervisor.pop(run_id)

    task = asyncio.create_task(_run_task(), name=f"runner-{run_id}")
    supervisor.register(run_id, serial, task, bridge)
    logger.info("run 已启动 | run_id={} serial={}", run_id, serial)


async def _handle_stop_run(
    client: AgentWSClient,
    supervisor: _RunSupervisor,
    msg: Dict[str, Any],
) -> None:
    run_id = str(msg.get("run_id") or "").strip()
    if not run_id:
        logger.warning("stop_run 缺少 run_id，忽略")
        return
    entry = supervisor.get(run_id)
    if entry is None:
        # Server 的 item TTL / 人工取消都依赖 stop_run 后的 run_done 才能真正
        # 收口。任务若早已结束、但原 run_done 丢失，此处保持沉默会让 Server
        # 永久停在 running。沿用既有 run_done(cancelled) 回一张明确的“不存在”
        # 回执；走同一个可靠 FIFO，若真实完成单仍在队列里，它天然先到、成功优先。
        missing_done: Dict[str, Any] = {
            "type": P.MSG_RUN_DONE,
            "run_id": run_id,
            "attempt": max(1, int(msg.get("attempt") or 1)),
            "result": "cancelled",
            "message": "stop_run_not_found",
            "steps": 0,
            "elapsed_ms": 0,
            "token_stats": {},
        }
        if supervisor.reporter is not None:
            await supervisor.reporter.enqueue(missing_done)
        else:
            # 仅测试/退化启动可能没有 reporter；生产路径始终走上面的可靠队列。
            await client.send(missing_done)
        logger.info("stop_run 未找到，已回终态 | run_id={}", run_id)
        return
    task: asyncio.Task = entry["task"]
    logger.info("收到 stop_run，取消任务 | run_id={}", run_id)
    task.cancel()


async def _handle_input(
    client: AgentWSClient,
    msg: Dict[str, Any],
    mirror_sup: Optional["_MirrorSupervisor"] = None,
) -> None:
    """浏览器 / 定时任务发来的手动输入，路由到合适的下行通道。

    协议：msg = {type:"input", serial, kind, params}
    kind ∈ {tap, swipe, long_press, type, press_home, press_back}

    路由策略（与 sonic 一致的双通道思路）：
    - **手动操作**（tap / swipe / long_press）：当该 serial 已经有活跃 scrcpy 镜
      像会话时，走 scrcpy 控制信道，端到端延迟 ~30ms（vs adb input 的 200ms+），
      "指哪打哪"的体验。
    - **type / press_home / press_back**：走 driver（adb），因为 type 还要靠
      ADBKeyBoard 处理中文，按键也是 adb keyevent 最稳。
    - 没有镜像会话（如 webhook / 定时任务直接打 input 但没人在看画面）：全部回
      退到 driver（adb），保证功能可用。

    注意 VLM run 自己**不**走这条；runner 直接拿 driver 调 click/swipe（adb），
    与 sonic 脚本行为完全一致。
    """
    serial = str(msg.get("serial") or "").strip()
    kind = str(msg.get("kind") or "").strip()
    params: Dict[str, Any] = msg.get("params") or {}
    frame = msg.get("frame")
    if not serial or not kind:
        logger.warning("input 参数不全 | serial={} kind={}", serial, kind)
        return
    try:
        platform_name = _serial_platform.get(serial, "android")
        if platform_name == "harmony" and get_settings().harmony_wake_on_enter:
            await asyncio.to_thread(_wake_harmony_on_enter, serial)
        driver = await asyncio.to_thread(_get_or_open_driver, serial)
    except Exception as exc:  # noqa: BLE001
        logger.warning("input 无法打开设备 {}: {}", serial, exc)
        return

    session = mirror_sup.get_session(serial) if mirror_sup is not None else None
    use_scrcpy = (
        kind in ("tap", "swipe", "long_press")
        and session is not None
        and session.is_alive
        and session.control is not None
    )
    if frame is not None and not use_scrcpy:
        return  # Frame coordinates cannot be sent directly to the Android input driver.
    logger.info(
        "input | serial={} kind={} params={} route={} (mirror={} alive={} ctrl={})",
        serial,
        kind,
        params,
        "scrcpy" if use_scrcpy else "adb",
        session is not None,
        bool(session and session.is_alive),
        bool(session and session.control),
    )

    try:
        if (
            platform_name == "ios"
            and kind in ("tap", "swipe", "long_press")
            and session is not None
            and session.is_alive
            and session.control is None
        ):
            params = _remap_ios_downsampled_manual_input(driver, session, kind, params)

        if use_scrcpy:
            # 在执行触控的线程内校验画面，涵盖请求排队期间发生的旋转。
            await asyncio.to_thread(_dispatch_input_via_scrcpy, driver, session, kind, params, frame=frame)
            return

        # adb fallback
        if kind == "tap":
            x = int(params.get("x", 0))
            y = int(params.get("y", 0))
            await asyncio.to_thread(driver.click, x, y)
        elif kind == "swipe":
            x1 = int(params.get("x1", 0))
            y1 = int(params.get("y1", 0))
            x2 = int(params.get("x2", 0))
            y2 = int(params.get("y2", 0))
            dur = int(params.get("duration_ms", 300))
            await asyncio.to_thread(driver.swipe, x1, y1, x2, y2, dur)
        elif kind == "long_press":
            x = int(params.get("x", 0))
            y = int(params.get("y", 0))
            dur = int(params.get("duration_ms", 1000))
            await asyncio.to_thread(driver.long_press, x, y, dur)
        elif kind == "type":
            text = str(params.get("text", ""))
            await asyncio.to_thread(driver.type_text, text)
        elif kind == "press_home":
            await asyncio.to_thread(driver.press_home)
        elif kind == "press_back":
            await asyncio.to_thread(driver.press_back)
        elif kind == "keycode":
            code = int(params.get("code", 0))
            if code <= 0:
                logger.warning("keycode 缺 code 参数 | serial={} params={}", serial, params)
                return
            # scrcpy fast-path：DOWN+UP 一对发出，延迟 ~30ms
            if (
                session is not None
                and session.is_alive
                and session.control is not None
            ):
                try:
                    from .scrcpy_client.const import ACTION_DOWN, ACTION_UP

                    def _send_kc() -> None:
                        session.control.keycode(code, ACTION_DOWN)
                        session.control.keycode(code, ACTION_UP)

                    await asyncio.to_thread(_send_kc)
                    return
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "scrcpy keycode 失败回退 adb | serial={} code={} err={}",
                        serial,
                        code,
                        exc,
                    )
            await asyncio.to_thread(driver.press_keycode, code)
        else:
            logger.warning("input 未知 kind={} serial={}", kind, serial)
    except Exception as exc:  # noqa: BLE001
        logger.exception("input 执行失败 serial={} kind={}: {}", serial, kind, exc)


def _ios_downsample_product_type(serial: str, driver: BaseDriver) -> str:
    product_type = _serial_product_type.get(serial, "")
    if product_type:
        return product_type
    try:
        info = driver.device_info()
        product_type = str(getattr(info, "model", "") or "")
    except Exception:  # noqa: BLE001
        product_type = ""
    if product_type:
        _serial_product_type[serial] = product_type
    return product_type


def _remap_ios_downsampled_manual_input(
    driver: BaseDriver,
    session: Any,
    kind: str,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """把 downsample iPhone 的 web 手动坐标换算到 WDA 坐标系。"""
    serial = str(getattr(session, "serial", "") or "")
    product_type = _ios_downsample_product_type(serial, driver)
    if product_type not in _IOS_DOWNSAMPLED_PRODUCT_TYPES:
        return params

    source = _serial_screen_size.get(serial) or getattr(session, "resolution", None)
    if not source or not source[0] or not source[1]:
        return params
    try:
        sw, sh = int(source[0]), int(source[1])
        dw, dh = session.get_device_size(driver)
        dw, dh = int(dw), int(dh)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "ios.input.remap 跳过 serial={} product_type={} params={} err={}",
            serial, product_type, params, exc,
        )
        return params
    if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0 or (sw == dw and sh == dh):
        return params

    # 前端 displaySize 会按当前画面横竖屏交换 W/H；这里也按 driver 方向对齐。
    if (sw > sh) != (dw > dh):
        sw, sh = sh, sw
    sx = dw / sw
    sy = dh / sh

    def _map(x: Any, y: Any) -> Tuple[int, int]:
        mx = max(0, min(dw - 1, round(int(x) * sx)))
        my = max(0, min(dh - 1, round(int(y) * sy)))
        return mx, my

    out = dict(params)
    try:
        if kind in ("tap", "long_press"):
            out["x"], out["y"] = _map(out.get("x", 0), out.get("y", 0))
        elif kind == "swipe":
            out["x1"], out["y1"] = _map(out.get("x1", 0), out.get("y1", 0))
            out["x2"], out["y2"] = _map(out.get("x2", 0), out.get("y2", 0))
        else:
            return params
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "ios.input.remap 失败 serial={} product_type={} kind={} params={} err={}",
            serial, product_type, kind, params, exc,
        )
        return params

    logger.info(
        "ios.input.remap | serial={} product_type={} kind={} source={}x{} driver={}x{} in={} out={}",
        serial, product_type, kind, sw, sh, dw, dh, params, out,
    )
    return out


def _dispatch_input_via_scrcpy(
    driver: BaseDriver,
    session: "_MirrorSession",
    kind: str,
    params: Dict[str, Any],
    *, frame: Optional[Dict[str, Any]] = None,
) -> None:
    """tap / swipe / long_press 经 scrcpy 控制信道下发。

    **坐标系坑**：scrcpy server 2.x 严格校验 touch event 携带的 (screen_w,
    screen_h) 必须等于它自己当前 surface 的尺寸（也就是编码后的 H.264 帧尺寸，
    例如 max_size=720 时是 328×720），不匹配就直接 ``Ignore touch event, it
    was generated for a different device size`` 丢弃，**完全没有反应**。

    所以上层传进来的"设备物理像素 (x, y)"（与 sonic / VLM / driver.click 一致
    的坐标系）这里要先按 ``frame / device`` 比例缩放到 frame 坐标系再发包；
    scrcpy server 拿到后自然能映射回真实物理坐标。
    """
    from .scrcpy_client.const import ACTION_DOWN, ACTION_UP

    ctrl = session.control
    if ctrl is None:
        return
    fres = session.resolution
    if frame is not None and (
        not session.stream_id
        or frame.get("stream_id") != session.stream_id
        or (frame.get("width"), frame.get("height")) != fres
        or ("display_rotation" in frame and frame["display_rotation"] != session.display_rotation)
    ):
        return  # A pointer event from the previous screen must never reach the new screen.
    if not fres or not fres[0] or not fres[1]:
        # 帧还没出来，回退 adb；不抛异常以免把外层 try 走漏
        raise RuntimeError("scrcpy frame resolution unknown, fallback to adb")
    fw, fh = fres
    dw, dh = fres if frame is not None else session.get_device_size(driver)
    if not dw or not dh:
        raise RuntimeError("device size unknown, fallback to adb")
    sx_scale = fw / dw
    sy_scale = fh / dh

    def _f(x: int, y: int) -> tuple:
        return (max(0, min(fw - 1, round(x * sx_scale))),
                max(0, min(fh - 1, round(y * sy_scale))))

    logger.info(
        "scrcpy.input | serial={} kind={} dev={}x{} frame={}x{} params={}",
        session.serial, kind, dw, dh, fw, fh, params,
    )

    def _do_tap(x: int, y: int) -> None:
        fx, fy = _f(x, y)
        ctrl.touch_at(fx, fy, fw, fh, action=ACTION_DOWN)
        # 极短的 down→up 间隔；不 sleep 太久避免被识别为长按
        time.sleep(0.02)
        ctrl.touch_at(fx, fy, fw, fh, action=ACTION_UP)

    def _do_long_press(x: int, y: int, dur_ms: int) -> None:
        fx, fy = _f(x, y)
        ctrl.touch_at(fx, fy, fw, fh, action=ACTION_DOWN)
        time.sleep(max(0.0, dur_ms / 1000.0))
        ctrl.touch_at(fx, fy, fw, fh, action=ACTION_UP)

    def _do_swipe(sx: int, sy: int, ex: int, ey: int, dur_ms: int) -> None:
        fsx, fsy = _f(sx, sy)
        fex, fey = _f(ex, ey)
        ctrl.swipe_at(fsx, fsy, fex, fey, fw, fh, duration_ms=dur_ms)

    if kind == "tap":
        x = int(params.get("x", 0))
        y = int(params.get("y", 0))
        _do_tap(x, y)
    elif kind == "long_press":
        x = int(params.get("x", 0))
        y = int(params.get("y", 0))
        dur = int(params.get("duration_ms", 800))
        _do_long_press(x, y, dur)
    elif kind == "swipe":
        x1 = int(params.get("x1", 0))
        y1 = int(params.get("y1", 0))
        x2 = int(params.get("x2", 0))
        y2 = int(params.get("y2", 0))
        dur = int(params.get("duration_ms", 300))
        _do_swipe(x1, y1, x2, y2, dur)


class _MirrorSession:
    """单设备 scrcpy → fmp4 → MSE 视频流会话。

    流水线：
      scrcpy 解码线程 ──recv socket──▶ raw H.264 annex-B
                                          │
                                          ▼
                                   FMp4Streamer (ffmpeg -c:v copy)
                                          │
                              ┌───────────┴───────────┐
                              ▼                       ▼
                         on_init(ftyp+moov)      on_segment(moof+mdat)
                              │                       │
                              ▼                       ▼
                       MSG_VIDEO_INIT          MSG_VIDEO_SEGMENT
                              │                       │
                              └─────────┬─────────────┘
                                        ▼
                            asyncio.run_coroutine_threadsafe
                                        │
                                        ▼
                                  ws.send(payload)

    与旧 JPEG 路径相比：
      - 不再 PyAV decode → PIL → JPEG 二次编码（CPU 减半，画质无损）
      - 不再静止帧抑制 / 限频 / 心跳（H.264 流自身在静止时码率自然下降）
      - 浏览器拿到的就是 H.264，渲染由硬件解码完成，无 <img> src 切换闪烁
    """

    def __init__(
        self,
        serial: str,
        ws_client: "AgentWSClient",
        loop: asyncio.AbstractEventLoop,
        *, stream_id: str = "",
    ) -> None:
        self.serial = serial
        self.stream_id = stream_id
        self.display_rotation: Optional[int] = None
        self._ws = ws_client
        self._loop = loop
        self._scrcpy: Optional[ScrcpyClient] = None
        self._stopped = False
        self._segment_count = 0

        # 设备物理像素尺寸，懒加载（首次手动 tap 时拉一次）。scrcpy 自身的
        # ``resolution`` 是缩放后的帧尺寸（如 328×720），不能拿来当 tap 坐标系。
        # 历史遗留字段，已不再用作缓存（每次 get_device_size 都直接读 driver）；
        # 保留只是为了不破坏 dataclass-like 的属性访问语义。
        self._device_size: Optional[Tuple[int, int]] = None

        # MSE 路径相关
        self._fmp4: Optional[FMp4Streamer] = None
        # mirror 帧分辨率（与 scrcpy 编码后输出一致，例如 720p 设备物理 1080p
        # 时这里是 328×720）。从 fmp4 init segment 的 avc1 box 提取，
        # 用于 tap 坐标系缩放。
        self._mirror_resolution: Optional[Tuple[int, int]] = None
        # 缓存最近一次 init segment payload，方便订阅方刷新页面时让上层重发
        self._last_init_payload: Optional[Dict[str, Any]] = None

    def start(self) -> None:
        mirror = _scrcpy_mirror_params()
        try:
            self._scrcpy = ScrcpyClient(
                device=self.serial,
                max_width=mirror["max_width"],
                max_fps=mirror["max_fps"],
                bitrate=mirror["bitrate"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("scrcpy 初始化失败 serial={}: {}", self.serial, exc)
            self._stopped = True
            return

        self._fmp4 = FMp4Streamer(
            on_init=self._on_fmp4_init,
            on_segment=self._on_fmp4_segment,
            framerate=mirror["max_fps"],
            frag_ms=mirror["frag_ms"],
            gop_sec=mirror["gop_sec"],
            log_tag=f"fmp4:{self.serial}",
        )

        self._scrcpy.add_listener(_SCRCPY_EVENT_INIT, self._on_init)
        self._scrcpy.add_listener(_SCRCPY_EVENT_RAW_BYTES, self._on_raw_bytes)
        self._scrcpy.add_listener(_SCRCPY_EVENT_DISCONNECT, self._on_disconnect)

        try:
            # daemon=True：进程退出时不会卡住
            self._scrcpy.start(threaded=True, daemon_threaded=True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("scrcpy 启动失败 serial={}: {}", self.serial, exc)
            self.stop()
            return

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._fmp4 is not None:
            try:
                self._fmp4.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("fmp4 stop 抛异常 serial={}: {}", self.serial, exc)
            self._fmp4 = None
        if self._scrcpy is not None:
            try:
                self._scrcpy.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("scrcpy stop 抛异常 serial={}: {}", self.serial, exc)
            self._scrcpy = None

    @property
    def control(self):
        """暴露 scrcpy 的控制信道，给手动 input fast-path 用。"""
        return self._scrcpy.control if self._scrcpy is not None else None

    @property
    def resolution(self) -> Optional[Tuple[int, int]]:
        """mirror 帧分辨率，用于手动 tap 坐标系缩放。"""
        if self._mirror_resolution is not None:
            return self._mirror_resolution
        # 兜底：scrcpy 自己 decode 出来的 frame 尺寸（仅在还有人订阅 EVENT_FRAME
        # 时才有值；MSE 路径下我们不订阅，所以基本走不到这条）
        return self._scrcpy.resolution if self._scrcpy is not None else None

    @property
    def is_alive(self) -> bool:
        """scrcpy 视频流是否还能用。stop() 之后或断流后为 False。"""
        return (
            not self._stopped
            and self._scrcpy is not None
            and self._scrcpy.alive
            and self._scrcpy.control_socket is not None
        )

    def get_device_size(self, driver: BaseDriver) -> Tuple[int, int]:
        """返回设备 ``(w, h)`` 逻辑尺寸（adbutils 会随旋转返回当前方向的宽高）。

        **每次都直接 driver.window_size()，不缓存**。
        曾经的实现是懒加载缓存一次，结果设备旋转后缓存值还是旧方向的，下游
        ``_dispatch_input_via_scrcpy`` 用 ``sx_scale = fw / dw_stale`` 算缩放，
        前端按 1080×2400 发坐标、agent 按错误的轴向缩放，手势直接打飞到屏幕
        另一半。adbutils 的 ``window_size`` 走一次 ``wm size``，<10ms，对手动
        tap 完全无感，VLM 几秒一次更不在意。简单粗暴最稳。"""
        try:
            return driver.window_size()
        except Exception as exc:  # noqa: BLE001
            logger.warning("拿不到设备 {} 尺寸：{}", self.serial, exc)
            return (0, 0)

    def invalidate_device_size(self) -> None:
        """保留以兼容外部调用；现在 ``get_device_size`` 已不缓存，此方法是 no-op。"""
        return

    # -------------------------------------------------------------- listeners
    def _on_init(self) -> None:
        logger.info(
            "scrcpy 已就绪 serial={} device_name={}",
            self.serial,
            getattr(self._scrcpy, "device_name", "?"),
        )

    def _on_disconnect(self) -> None:
        logger.info("scrcpy 视频流断开 serial={}", self.serial)
        self._stopped = True
        if self._fmp4 is not None:
            try:
                self._fmp4.stop()
            except Exception:  # noqa: BLE001
                pass
            self._fmp4 = None

    def _read_display_rotation(self) -> Optional[int]:
        if not self.stream_id or self._scrcpy is None:
            return None
        from .android_vm.manager import _read_display_geometry

        device = self._scrcpy.device
        try:
            geometry = _read_display_geometry(lambda _shell, *args: device.shell(list(args), timeout=2.0))
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取 AVD 镜像方向失败 serial={}: {}", self.serial, exc)
            return None
        return geometry[1] if geometry is not None else None

    def _on_raw_bytes(self, raw: bytes) -> None:
        """scrcpy 解码线程拿到 socket 数据 → 喂给 ffmpeg fmp4。"""
        if self._stopped or self._fmp4 is None:
            return
        # 设备旋转检测：SPS 里编码了分辨率，旋转后 SPS 字节会变。
        # 一旦检测到新 SPS：重启 ffmpeg（mp4 muxer + libx264 都不支持中途
        # 改分辨率），新的 ffmpeg 会自然产出新的 init segment（含新 moov），
        # 浏览器看到带新 width/height 的 init 后会重建 MediaSource。
        sps = _extract_sps_nal(raw)
        if sps is not None:
            prev = getattr(self, "_last_sps_bytes", None)
            rotation = self._read_display_rotation()
            # scrcpy also emits an SPS after a 180° turn, with the same frame dimensions.
            if prev is not None and (sps != prev or rotation != self.display_rotation):
                logger.info(
                    "scrcpy 检测到新 SPS（设备旋转/分辨率变更），重启 ffmpeg serial={}",
                    self.serial,
                )
                try:
                    self._fmp4.restart()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("fmp4 restart 失败 serial={}: {}", self.serial, exc)
                # 重要：device_size 也要让下一次 input 重新读，否则手动 tap 会按
                # 旋转前的 (w, h) 缩放，整个手势打到屏幕另一半
                self.invalidate_device_size()
            self.display_rotation = rotation
            self._last_sps_bytes = sps
        self._fmp4.feed(raw)
        # 首次喂数据 / 每 100KB 累计：
        # - 没有 raw_bytes 进来 → scrcpy 端断流
        # - 有 raw_bytes 进来但 ffmpeg 不出 init → muxer 配置问题
        self._raw_bytes_total = getattr(self, "_raw_bytes_total", 0) + len(raw)
        prev_bucket = getattr(self, "_raw_bytes_bucket", -1)
        cur_bucket = self._raw_bytes_total // (200 * 1024)  # 每 200KB 报一次
        if cur_bucket != prev_bucket:
            self._raw_bytes_bucket = cur_bucket
            logger.info(
                "scrcpy raw_bytes 累计 serial={} total={}KB",
                self.serial,
                self._raw_bytes_total // 1024,
            )

    def _on_fmp4_init(self, init: bytes) -> None:
        """ffmpeg 产出的 init segment（ftyp + moov）。整段送一次，浏览器据此构 SourceBuffer。"""
        if self._stopped:
            return
        res = extract_resolution_from_moov(init)
        codec = extract_codec_string_from_moov(init) or "avc1.42E01E"
        if res:
            self._mirror_resolution = res
        w, h = res or (0, 0)
        payload: Dict[str, Any] = {
            "type": P.MSG_VIDEO_INIT,
            "serial": self.serial,
            "data": base64.b64encode(init).decode("ascii"),
            "mime": f'video/mp4; codecs="{codec}"',
            "width": w,
            "height": h,
            "ts": time.time(),
        }
        if self.stream_id:
            # Mirror the unlocked frame and report its orientation, including
            # rotation changes that leave the frame dimensions the same.
            payload["stream_id"] = self.stream_id
            payload["display_rotation"] = self.display_rotation
        self._last_init_payload = payload
        logger.info(
            "MSE init segment 就绪 serial={} mime={} size={}x{} bytes={}",
            self.serial,
            payload["mime"],
            w,
            h,
            len(init),
        )
        self._dispatch(payload)

    def replay_init(self) -> None:
        """重发上一次缓存的 init segment。

        触发场景：浏览器刷新 / 第二个 tab 订阅同一台设备 → 服务端再次给 agent
        发 ``MSG_START_MIRROR``。会话已经在跑，但新订阅者错过了之前那条 init
        消息，<video> 永远拿不到 codec，只能丢后续的 media segment。
        这里把缓存的 init payload 再扔一次，新订阅者就能正常构 SourceBuffer。
        """
        if self._stopped:
            return
        payload = self._last_init_payload
        if payload is None:
            return
        # 时间戳更新一下，避免下游按 ts 去重
        payload = dict(payload)
        payload["ts"] = time.time()
        logger.info("MSE init segment 重广播 serial={}", self.serial)
        self._dispatch(payload)

    def _on_fmp4_segment(self, seg: bytes) -> None:
        """ffmpeg 产出的一个 media segment（moof + mdat）。"""
        if self._stopped:
            return
        self._segment_count += 1
        payload = {
            "type": P.MSG_VIDEO_SEGMENT,
            "serial": self.serial,
            "data": base64.b64encode(seg).decode("ascii"),
            "ts": time.time(),
            **({"stream_id": self.stream_id} if self.stream_id else {}),
        }
        self._dispatch(payload)
        # 每 30 段（≈3s @ 10fps 或 ≈1s @ 30fps）打一条节流日志，方便诊断"画面
        # 不动"时是 ffmpeg 没出货 还是 链路下游断了
        if self._segment_count == 1 or self._segment_count % 30 == 0:
            logger.info(
                "MSE segment 累计 serial={} count={} 本段bytes={}",
                self.serial,
                self._segment_count,
                len(seg),
            )

    def _dispatch(self, payload: Dict[str, Any]) -> None:
        """把要发送的 WS 消息从 ffmpeg 读线程调度回 asyncio 主循环。"""
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(payload), self._loop)
        except Exception as exc:  # noqa: BLE001
            logger.debug("调度 mirror payload 失败 serial={}: {}", self.serial, exc)


class _IosMirrorSession:
    """单设备 iOS 镜像会话：pmd3 截图轮询 → ffmpeg image2pipe → fmp4 → MSE。

    与 Android 的 ``_MirrorSession`` 接口对齐（``start`` / ``stop`` /
    ``replay_init`` / ``is_alive`` / ``control`` / ``resolution`` /
    ``get_device_size``），让 ``_MirrorSupervisor`` 不感知平台、让
    ``_handle_input`` 的 fast-path 判定（``session.control is not None``）
    自然走 fallback（iOS 没有 scrcpy 控制信道，所有 input 走 driver→WDA）。
    """

    def __init__(
        self,
        serial: str,
        ws_client: "AgentWSClient",
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.serial = serial
        self._ws = ws_client
        self._loop = loop
        self._stopped = False
        self._segment_count = 0

        self._streamer = None  # type: ignore[assignment]
        self._mirror_resolution: Optional[Tuple[int, int]] = None
        self._last_init_payload: Optional[Dict[str, Any]] = None
        self._jpeg_sender = _LatestMirrorPayloadSender(self.serial, self._ws, self._loop, "iOS")

    def start(self) -> None:
        # iOS mirror 后端按 settings.ios_mirror_backend 三选一：
        # - mjpeg_passthrough（默认）：WDA mjpeg server → JPEG 直推浏览器
        #   每帧独立，旋转/分辨率天然自适应；浏览器走 <img>/canvas 不用 MSE
        # - wda_mjpeg：WDA mjpeg → ffmpeg H.264 → fmp4 → MSE（保留做兜底）
        # - dvt_screenshot（最老）：pmd3 DVT 截图轮询 → fmp4 → MSE
        try:
            from .mirror import build_ios_streamer  # noqa: PLC0415
            from ai_phone.config import get_settings as _get_s  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.error("iOS mirror 启动失败 serial={}: build_ios_streamer 导入失败 {}", self.serial, exc)
            self._stopped = True
            return

        backend = (_get_s().ios_mirror_backend or "mjpeg_passthrough").strip().lower()

        # mjpeg_passthrough / wda_mjpeg 两种 WDA mjpeg 后端都必须先把 driver 起来：
        # - WDA xcodebuild test 已在跑 → 有 server listen 9100
        # - driver 初始化会 ``create_session`` → WDA mjpeg server 才能 screenshot
        #   否则 `XCUIScreen.mainScreen` 拿不到 active app，mjpeg 直接返 HTTP 502
        # - driver 创建后会把 WdaClient 放入 _WDA_CLIENT_MAP，供 streamer 复用
        #   （绝对不能让 streamer 自己 new WdaClient 建新 session，会顶掉这把）
        if backend in ("wda_mjpeg", "mjpeg_passthrough"):
            # 把 WDA 启动进度（compiling / need_unlock / preflight_deadlock /
            # ready / error）通过 WS 推给浏览器，让用户不用看 agent 终端。
            status_reporter = _make_device_status_reporter(self._ws, self._loop, self.serial)
            # 拔线重插场景：缓存里的 driver 对应的 WDA 很可能已经跟着设备死了，
            # 先做一次健康检查，不通就丢弃缓存，避免后面 mjpeg 全 502。
            #
            # stable 模式（§7.0.1 #2 / §7.3）：_handle_ios_driver_unhealthy 不会
            # close + 摘 cache，dead driver 会继续留在 _driver_cache 里，下一行
            # _get_or_open_driver 直接复用导致全 502。因此这里显式两段：
            #   * auto 下 _check_ios_driver_health 单次 probe，unhealthy → 处置
            #     端 close + 摘 cache，与本拆分前完全等价。
            #   * stable 下 _check_ios_driver_health 做 3 次有限重试，仍 unhealthy
            #     就拒绝起 mirror、发 device_status(stage=error) 告诉用户拔插重做
            #     人工准备，绝不复用 dead driver。
            healthy, health_reason = _check_ios_driver_health(self.serial)
            if not healthy:
                policy = get_ios_wda_lifecycle_policy()
                if policy.allow_driver_invalidation_close():
                    _handle_ios_driver_unhealthy(self.serial, health_reason)
                else:
                    logger.warning(
                        "iOS mirror 启动 serial={} 检测到 WDA 不可达（{}）但 lifecycle={}，"
                        "拒绝起 mirror，请拔出 USB 重新插入设备",
                        self.serial, health_reason, policy.mode.value,
                    )
                    try:
                        # stage 用 error（DeviceStage Literal 内已定义、前端有
                        # 红色卡片样式）。runtime_drop 是 launcher 内部约定，
                        # 协议层从未声明、前端没匹配，stable failure 走 error
                        # 才能保证浏览器真正显示出"未自动重启，请人工拔插"。
                        status_reporter(
                            "error",
                            "WDA 不可达，未自动重启",
                            policy.stable_unavailable_message(health_reason),
                            0,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    self._stopped = True
                    return
            try:
                _get_or_open_driver(self.serial, on_status=status_reporter)
            except StableWdaUnavailable as exc:
                # stable + 本次插入会话已 spawn 过 + attach 又失败的情形：
                # open_ios_driver 抛 StableWdaUnavailable，这里转成 device_status
                # 让浏览器明确显示"未自动重启，请人工拔插"。
                logger.warning(
                    "iOS mjpeg mirror 启动 serial={} 被 stable policy 拒绝：{}",
                    self.serial, exc,
                )
                try:
                    # 同上：stage 用 error，确保前端能显示这条 stable failure
                    status_reporter("error", "WDA 不可达，未自动重启", str(exc), 0)
                except Exception:  # noqa: BLE001
                    pass
                self._stopped = True
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "iOS mjpeg mirror 启动前 open_driver 失败 serial={}: {} "
                    "（WDA 没起来 mjpeg 就会 502；建议检查 .env 的 AI_PHONE_WDA_PROJECT_DIR / Xcode 是否起好）",
                    self.serial, exc,
                )
            else:
                # 进入工作台自动唤醒屏幕：Face ID 机型长时间不操作会息屏，
                # 再走 lockdown / mjpeg 都会很别扭；亮一下比让用户手动按电源键省心
                try:
                    if _get_s().ios_wake_on_enter:
                        _try_wake_ios(self.serial)
                except Exception:  # noqa: BLE001
                    pass

        # 拿 WDA 本地端口，用于给 streamer 推 appium settings
        wda_local_port: Optional[int] = None
        try:
            from .drivers.ios import _PORT_ALLOC_MAP  # noqa: PLC0415
            wda_local_port = _PORT_ALLOC_MAP.get(self.serial)
        except Exception:  # noqa: BLE001
            pass

        mirror = _scrcpy_mirror_params()
        try:
            self._streamer = build_ios_streamer(
                serial=self.serial,
                on_init=self._on_fmp4_init,
                on_segment=self._on_fmp4_segment,
                on_jpeg=self._on_mirror_jpeg,
                # dvt_screenshot 路径：iOS DVT 单帧 ~350ms，5fps 是 target 上限
                # （再高 ffmpeg 按虚假帧率标 PTS → MSE 延迟堆积）
                # wda_mjpeg / mjpeg_passthrough 路径：build_ios_streamer 会改用
                # settings.wda_mjpeg_fps
                target_fps=min(mirror["max_fps"], 5),
                frag_ms=mirror["frag_ms"],
                gop_sec=mirror["gop_sec"],
                log_tag=f"ios-fmp4:{self.serial}",
                wda_local_port=wda_local_port,
            )
            self._streamer.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "iOS mirror streamer 启动失败 serial={}：{} "
                "（dvt_screenshot 后端需要 tunneld + DDI；"
                "wda_mjpeg / mjpeg_passthrough 后端需要 WDA 已就绪）",
                self.serial, exc,
            )
            self._stopped = True
            self._streamer = None
            return

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._jpeg_sender.close()
        if self._streamer is not None:
            try:
                self._streamer.stop()
            except Exception:  # noqa: BLE001
                pass
            self._streamer = None

    @property
    def control(self):
        # iOS 没有 scrcpy 控制信道；返回 None 让 _handle_input 走 driver fallback
        return None

    @property
    def resolution(self) -> Optional[Tuple[int, int]]:
        return self._mirror_resolution

    @property
    def is_alive(self) -> bool:
        return (
            not self._stopped
            and self._streamer is not None
            and self._streamer.is_alive
        )

    def get_device_size(self, driver: BaseDriver) -> Tuple[int, int]:
        try:
            return driver.window_size()
        except Exception as exc:  # noqa: BLE001
            logger.warning("拿不到 iOS 设备 {} 尺寸：{}", self.serial, exc)
            return (0, 0)

    def _on_fmp4_init(self, init: bytes) -> None:
        if self._stopped:
            return
        res = extract_resolution_from_moov(init)
        codec = extract_codec_string_from_moov(init) or "avc1.42E01E"
        if res:
            self._mirror_resolution = res
        w, h = res or (0, 0)
        payload: Dict[str, Any] = {
            "type": P.MSG_VIDEO_INIT,
            "serial": self.serial,
            "data": base64.b64encode(init).decode("ascii"),
            "mime": f'video/mp4; codecs="{codec}"',
            "width": w,
            "height": h,
            "ts": time.time(),
        }
        self._last_init_payload = payload
        logger.info(
            "iOS MSE init segment 就绪 serial={} mime={} size={}x{} bytes={}",
            self.serial, payload["mime"], w, h, len(init),
        )
        self._dispatch(payload)

    def _on_fmp4_segment(self, seg: bytes) -> None:
        if self._stopped:
            return
        self._segment_count += 1
        payload = {
            "type": P.MSG_VIDEO_SEGMENT,
            "serial": self.serial,
            "data": base64.b64encode(seg).decode("ascii"),
            "ts": time.time(),
        }
        self._dispatch(payload)
        if self._segment_count == 1 or self._segment_count % 30 == 0:
            logger.info(
                "iOS MSE segment 累计 serial={} count={} 本段bytes={}",
                self.serial, self._segment_count, len(seg),
            )

    def _on_mirror_jpeg(self, jpeg: bytes, w: int, h: int) -> None:
        """mjpeg_passthrough 后端的单帧回调。把 JPEG base64 后走 MSG_MIRROR_JPEG
        广播给浏览器。浏览器 ``<img>`` 每帧独立绘制，方向/分辨率天然自适应。

        尺寸信息（w/h）非严格必要，前端 ``<img>`` 的 ``naturalWidth/Height``
        会在 load 后自己刷新；这里传一份是为了让 server 也能看到日志里画面
        分辨率，方便排障。
        """
        if self._stopped:
            return
        self._segment_count += 1
        if (w, h) != (0, 0):
            # 只在尺寸变化时记 _mirror_resolution，避免每帧都写
            if self._mirror_resolution != (w, h):
                self._mirror_resolution = (w, h)
        payload = {
            "type": P.MSG_MIRROR_JPEG,
            "serial": self.serial,
            "data": base64.b64encode(jpeg).decode("ascii"),
            "width": int(w),
            "height": int(h),
            "ts": time.time(),
        }
        self._jpeg_sender.send_latest(payload)
        if self._segment_count == 1 or self._segment_count % 60 == 0:
            logger.info(
                "iOS mjpeg passthrough 累计 serial={} count={} "
                "最近一帧 {}×{} bytes={}",
                self.serial, self._segment_count, w, h, len(jpeg),
            )

    def replay_init(self) -> None:
        if self._stopped:
            return
        payload = self._last_init_payload
        if payload is None:
            return
        payload = dict(payload)
        payload["ts"] = time.time()
        logger.info("iOS MSE init segment 重广播 serial={}", self.serial)
        self._dispatch(payload)

    def _dispatch(self, payload: Dict[str, Any]) -> None:
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(payload), self._loop)
        except Exception as exc:  # noqa: BLE001
            logger.debug("调度 iOS mirror payload 失败 serial={}: {}", self.serial, exc)


class _HarmonyMirrorSession:
    """单设备 HarmonyOS 镜像会话：hmdriver2 截图轮询 → JPEG 直推浏览器。

    架构上和 ``_IosMirrorSession`` 的 ``mjpeg_passthrough`` 分支**完全同形**：
    - 走 ``MSG_MIRROR_JPEG`` 协议，前端 ``useJpegMirror`` 组件复用
    - ``replay_init`` no-op（JPEG 没有 MSE init segment 概念）
    - ``control`` 永远 None → ``_handle_input`` 走 driver.click / swipe fallback
      （鸿蒙上 driver 就是 hmdriver2，HmClient socket 本身就是低延时控制通道）

    与 iOS 的差别：
    - 不涉及 WDA / xcodebuild，无预热阶段；driver 首次创建会下发 uitest agent
      hap（秒级），但不需要 GUI 干预，不用像 iOS 那样推 WDA 启动进度条
    - 无 ``_on_fmp4_*`` 回调（没有 H.264 路径，P3-A 阶段）
    """

    def __init__(
        self,
        serial: str,
        ws_client: "AgentWSClient",
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.serial = serial
        self._ws = ws_client
        self._loop = loop
        self._stopped = False
        self._frame_count = 0

        self._streamer = None  # type: ignore[assignment]
        self._mirror_resolution: Optional[Tuple[int, int]] = None
        self._jpeg_sender = _LatestMirrorPayloadSender(self.serial, self._ws, self._loop, "harmony")

    def start(self) -> None:
        try:
            from .mirror import build_harmony_streamer  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "harmony mirror 启动失败 serial={}: build_harmony_streamer 导入失败 {} "
                "（通常是没装 harmony extras：pip install -e \"backend[harmony]\"）",
                self.serial, exc,
            )
            self._stopped = True
            return

        try:
            if get_settings().harmony_wake_on_enter:
                _wake_harmony_on_enter(self.serial)
        except Exception as exc:  # noqa: BLE001
            logger.warning("harmony mirror 启动前 wake 失败 serial={}: {}", self.serial, exc)

        # 和 iOS 一样，先确保 driver 就绪——streamer 会复用同一个 hmdriver2.Driver
        # singleton，避免双方抢 hdc 端口转发。driver 创建失败（设备未授权 / uitest
        # 起不来）直接放弃镜像，让浏览器看到 device_status=error 而不是黑屏卡死。
        try:
            driver = _get_or_open_driver(self.serial)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "harmony mirror 启动前 open_driver 失败 serial={}: {}（"
                "请 hdc list targets 看设备是否 Connected；"
                "必要时 hdc kill-server && hdc start-server 重启 hdc daemon）",
                self.serial, exc,
            )
            self._stopped = True
            return

        try:
            self._streamer = build_harmony_streamer(
                serial=self.serial,
                driver=driver,
                on_jpeg=self._on_mirror_jpeg,
                log_tag=f"hm-mirror:{self.serial}",
            )
            self._streamer.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "harmony mirror streamer 启动失败 serial={}: {}",
                self.serial, exc,
            )
            self._stopped = True
            self._streamer = None
            return

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._jpeg_sender.close()
        if self._streamer is not None:
            try:
                self._streamer.stop()
            except Exception:  # noqa: BLE001
                pass
            self._streamer = None

    @property
    def control(self):
        # 鸿蒙没有独立的 scrcpy 控制信道；所有 input 走 driver（hmdriver2）fallback
        return None

    @property
    def resolution(self) -> Optional[Tuple[int, int]]:
        return self._mirror_resolution

    @property
    def is_alive(self) -> bool:
        return (
            not self._stopped
            and self._streamer is not None
            and self._streamer.is_alive
        )

    def get_device_size(self, driver: BaseDriver) -> Tuple[int, int]:
        try:
            return driver.window_size()
        except Exception as exc:  # noqa: BLE001
            logger.warning("拿不到 harmony 设备 {} 尺寸：{}", self.serial, exc)
            return (0, 0)

    def _on_mirror_jpeg(self, jpeg: bytes, w: int, h: int) -> None:
        """JPEG passthrough 单帧回调。格式和 iOS ``_IosMirrorSession._on_mirror_jpeg``
        完全相同，前端 ``useJpegMirror`` 不用区分平台。
        """
        if self._stopped:
            return
        self._frame_count += 1
        if (w, h) != (0, 0) and self._mirror_resolution != (w, h):
            self._mirror_resolution = (w, h)
        payload = {
            "type": P.MSG_MIRROR_JPEG,
            "serial": self.serial,
            "data": base64.b64encode(jpeg).decode("ascii"),
            "width": int(w),
            "height": int(h),
            "ts": time.time(),
        }
        self._jpeg_sender.send_latest(payload)
        if self._frame_count == 1 or self._frame_count % 60 == 0:
            logger.info(
                "harmony mjpeg 累计 serial={} count={} 最近一帧 {}×{} bytes={}",
                self.serial, self._frame_count, w, h, len(jpeg),
            )

    def replay_init(self) -> None:
        """JPEG 路径无 init segment；每帧独立。本方法是 _MirrorSupervisor 幂等
        start 的一部分，保留空实现和 iOS / Android 会话签名一致。
        """
        return

    def capture_pose_frame(self) -> None:
        """Hypium may leave a static screen silent after a native rotation."""
        import io

        from PIL import Image

        driver = _get_or_open_driver(self.serial)
        settings = get_settings()
        jpeg = driver.screenshot_jpeg(
            quality=settings.harmony_mirror_jpeg_quality,
            max_side=settings.harmony_mirror_long_edge or None,
        )
        with Image.open(io.BytesIO(jpeg)) as frame:
            self._on_mirror_jpeg(jpeg, *frame.size)

    def _dispatch(self, payload: Dict[str, Any]) -> None:
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(payload), self._loop)
        except Exception as exc:  # noqa: BLE001
            logger.debug("调度 harmony mirror payload 失败 serial={}: {}", self.serial, exc)


class _IosSimMirrorSession:
    """单台 iOS 虚拟机的镜像会话：WDA MJPEG → JPEG 直推浏览器。

    与真机 ``_IosMirrorSession`` 走**同一条 MJPEG 直通路线**（方案 §1.10），协议、
    前端组件、帧格式完全一致；但**刻意不复用那个类**，因为它有一半篇幅在处理虚拟机
    根本不存在的真机问题：

    - ``get_ios_wda_lifecycle_policy()`` 的 stable/auto 拔插状态机
      （虚拟机没有 USB，不存在「拔插会话」这个概念）
    - ``_check_ios_driver_health`` / ``_handle_ios_driver_unhealthy``
      （建立在真机 ``_WDA_CLIENT_MAP`` 上，虚拟机有独立登记表）
    - ``StableWdaUnavailable`` 的「请人工拔插设备」提示（对虚拟机是错的引导）
    - Face ID 机型息屏唤醒

    把虚拟机接进那个类，等价于让真机的拔插策略开始管理虚拟机；反过来为虚拟机改那个
    类，就是在动真机链路。因此按鸿蒙 ``_HarmonyMirrorSession`` 的先例独立一个会话
    类——这也是本方案「高冗余、低耦合」的一贯做法。

    接口与另三个会话类严格同形（``start`` / ``stop`` / ``replay_init`` /
    ``is_alive`` / ``control`` / ``resolution`` / ``get_device_size``），
    ``_MirrorSupervisor`` 因此不需要感知平台差异。
    """

    def __init__(
        self,
        serial: str,
        ws_client: "AgentWSClient",
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.serial = serial
        self._ws = ws_client
        self._loop = loop
        self._stopped = False
        self._frame_count = 0

        self._streamer = None  # type: ignore[assignment]
        self._mirror_resolution: Optional[Tuple[int, int]] = None
        self._jpeg_sender = _LatestMirrorPayloadSender(
            self.serial, self._ws, self._loop, "ios_sim"
        )

    def start(self) -> None:
        try:
            from .mirror import build_ios_sim_streamer  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "iOS 虚拟机 mirror 启动失败 serial={}: build_ios_sim_streamer 导入失败 {}",
                self.serial, exc,
            )
            self._stopped = True
            return

        # 必须先把 driver 起来，两个原因：
        # 1. WDA 的 mjpeg server 需要一个 active session，否则 XCUIScreen 拿不到
        #    前台应用，每帧直接返 502（真机上踩过）
        # 2. driver 就绪时才会登记 MJPEG / WDA 端口，streamer 靠登记表取端口
        #
        # 首次会编译 WDA（约 25 秒），所以把进度通过 device_status 推给浏览器，
        # 与真机同一套提示条机制。
        status_reporter = _make_device_status_reporter(self._ws, self._loop, self.serial)
        try:
            _get_or_open_driver(self.serial, on_status=status_reporter)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "iOS 虚拟机 mirror 启动前 open_driver 失败 serial={}: {}",
                self.serial, exc,
            )
            try:
                status_reporter("error", "虚拟机 WDA 启动失败", str(exc)[:300], 0)
            except Exception:  # noqa: BLE001
                pass
            self._stopped = True
            return

        try:
            self._streamer = build_ios_sim_streamer(
                serial=self.serial,
                on_jpeg=self._on_mirror_jpeg,
                log_tag=f"ios-sim-mirror:{self.serial}",
            )
            self._streamer.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "iOS 虚拟机 mirror streamer 启动失败 serial={}: {}",
                self.serial, exc,
            )
            self._stopped = True
            self._streamer = None
            return

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._jpeg_sender.close()
        if self._streamer is not None:
            try:
                self._streamer.stop()
            except Exception:  # noqa: BLE001
                pass
            self._streamer = None

    @property
    def control(self):
        # 虚拟机没有 scrcpy 控制信道；所有 input 走 driver → WDA，与真机一致。
        return None

    @property
    def resolution(self) -> Optional[Tuple[int, int]]:
        return self._mirror_resolution

    @property
    def is_alive(self) -> bool:
        return (
            not self._stopped
            and self._streamer is not None
            and self._streamer.is_alive
        )

    def get_device_size(self, driver: BaseDriver) -> Tuple[int, int]:
        try:
            return driver.window_size()
        except Exception as exc:  # noqa: BLE001
            logger.warning("拿不到 iOS 虚拟机 {} 尺寸：{}", self.serial, exc)
            return (0, 0)

    def _on_mirror_jpeg(self, jpeg: bytes, w: int, h: int) -> None:
        if self._stopped:
            return
        self._frame_count += 1
        if (w, h) != (0, 0) and self._mirror_resolution != (w, h):
            self._mirror_resolution = (w, h)
        payload = {
            "type": P.MSG_MIRROR_JPEG,
            "serial": self.serial,
            "data": base64.b64encode(jpeg).decode("ascii"),
            "width": int(w),
            "height": int(h),
            "ts": time.time(),
        }
        self._jpeg_sender.send_latest(payload)
        if self._frame_count == 1 or self._frame_count % 60 == 0:
            logger.info(
                "iOS 虚拟机 mjpeg 累计 serial={} count={} 最近一帧 {}×{} bytes={}",
                self.serial, self._frame_count, w, h, len(jpeg),
            )

    def replay_init(self) -> None:
        """JPEG 路径无 init segment；保留空实现与另三个会话类签名一致。"""
        return


class _MirrorSupervisor:
    """管理每个 serial 的 mirror 会话；同一 serial 只允许一个会话。

    ``start_mirror`` 幂等；重复 start 会复用现有会话。``stop_mirror`` 立刻关。
    按 ``_serial_platform`` 决定创建 Android 还是 iOS 会话。
    """

    def __init__(self, ws_client: "AgentWSClient") -> None:
        self._ws = ws_client
        self._sessions: Dict[str, Any] = {}  # _MirrorSession | _IosMirrorSession
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def ensure_loop(self) -> asyncio.AbstractEventLoop:
        """在 event loop 线程上调一次，绑定主循环；之后 ``_get_loop`` 在任何
        线程里都能安全返回。必须在 ``start()`` 走到线程池前调用。
        """
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return self._loop

    def _get_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            # 退化路径：只有在没人先调 ensure_loop 时才走，会 raise 如果不在
            # event loop 线程里——属于编程错误，尽早暴露
            self._loop = asyncio.get_running_loop()
        return self._loop

    def start(self, serial: str, *, refresh_stream_id: str = "") -> None:
        if not serial:
            return
        existing = self._sessions.get(serial)
        if refresh_stream_id and existing is not None:
            self.stop(serial)
            existing = None
        if existing is not None and not getattr(existing, "_stopped", False):
            platform = _serial_platform.get(serial, "android")
            # 死会话替换：streamer 连续失败退出后 is_alive=False，但 _stopped 仍是
            # False（它没被主动 stop 过）。此时绝不能 replay_init 复用——那会一直盯着
            # 已死的流，表现为持续黑屏（鸿蒙控制通道换端口后尤其常见）。丢弃它，
            # 落到下面的新建分支重开一个会话。严格只作用于 Harmony：Android
            # scrcpy / iOS WDA 都有异步启动窗口，不能用瞬时 is_alive=False 判死。
            if platform != "harmony" or getattr(existing, "is_alive", True):
                if platform == "harmony" and get_settings().harmony_wake_on_enter:
                    try:
                        _wake_harmony_on_enter(serial)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "harmony mirror 复用前 wake 失败 serial={}: {}",
                            serial,
                            exc,
                        )
                # 幂等：会话还在跑，把缓存的 init segment 重广播一次即可。
                existing.replay_init()
                return
            logger.warning(
                "mirror 会话已死（is_alive=False）但未标记停止，替换重建 serial={}",
                serial,
            )
            try:
                existing.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "替换死 mirror 会话 stop 异常（忽略）serial={}: {}", serial, exc
                )
            self._sessions.pop(serial, None)
        platform = _serial_platform.get(serial, "android")
        if platform == "ios":
            session: Any = _IosMirrorSession(serial, self._ws, self._get_loop())
        elif platform == "ios_sim":
            # 必须显式分支：落到 else 会拿 scrcpy 去连虚拟机 udid，永远起不来。
            session = _IosSimMirrorSession(serial, self._ws, self._get_loop())
        elif platform == "harmony":
            session = _HarmonyMirrorSession(serial, self._ws, self._get_loop())
        else:
            stream_id = (refresh_stream_id or uuid.uuid4().hex) if _serial_vm_ids.get(serial) else ""
            session = _MirrorSession(serial, self._ws, self._get_loop(), stream_id=stream_id)
        session.start()
        # 启动失败的 session 直接丢弃，下次 start 会重试，不在 _sessions 里留坏会话
        if getattr(session, "_stopped", False):
            logger.warning(
                "mirror 会话启动失败 serial={} platform={}（详见上文 warning）",
                serial, platform,
            )
            return
        self._sessions[serial] = session
        logger.info("mirror 会话已建立 serial={} platform={}", serial, platform)

    def stop(self, serial: str) -> None:
        session = self._sessions.pop(serial, None)
        if session is not None:
            session.stop()
            logger.info("mirror 会话已关闭 serial={}", serial)

    def stop_all(self) -> None:
        for serial, session in list(self._sessions.items()):
            session.stop()
        self._sessions.clear()

    def get_session(self, serial: str):  # noqa: ANN201
        """供手动 input fast-path 拿 ``session.control`` 用。

        返回类型可以是 ``_MirrorSession``（Android）或 ``_IosMirrorSession``（iOS），
        二者都暴露 ``is_alive`` / ``control`` / ``resolution`` / ``get_device_size``
        四个 API。iOS 的 ``control`` 永远是 None，自然让 ``_handle_input`` 回退到
        driver 路径（IosDriver → WDA HTTP）。
        """
        return self._sessions.get(serial)


async def _handle_start_mirror(
    supervisor: _MirrorSupervisor, msg: Dict[str, Any]
) -> None:
    serial = str(msg.get("serial") or "").strip()
    if not serial:
        return
    # 绑定主 loop 后再 to_thread，防止 session.start 里用 asyncio.get_running_loop
    # 时因为在线程池中而 raise。
    supervisor.ensure_loop()
    # **关键**：iOS 场景下 session.start 里 _get_or_open_driver 会同步等 WDA
    # 就绪（可能 1-3 分钟，甚至 preflight 死锁 + 2 次 respawn 共 ~5 分钟）。
    # 必须放线程池，否则主 event loop 被阻塞 → rescan/heartbeat/其他设备的
    # start_mirror/input 全卡住 → 前端看起来"Android 设备也消失了"。
    refresh_stream_id = str(msg.get("refresh_stream_id") or "")
    if refresh_stream_id:
        if (_serial_platform.get(serial) != "android" or _serial_vm_ids.get(serial) != msg.get("vm_id")
                or supervisor.get_session(serial) is None):
            return
        await asyncio.to_thread(supervisor.start, serial, refresh_stream_id=refresh_stream_id)
    else:
        await asyncio.to_thread(supervisor.start, serial)


async def _handle_stop_mirror(
    supervisor: _MirrorSupervisor, msg: Dict[str, Any]
) -> None:
    serial = str(msg.get("serial") or "").strip()
    if serial:
        # stop 也可能阻塞（stop_streamer → ffmpeg wait），一并扔线程池
        await asyncio.to_thread(supervisor.stop, serial)


def _normalize_agent_token(raw: Optional[str]) -> str:
    """清理 CLI/env token 两端常见复制粘贴字符。"""

    return str(raw or "").strip().strip("'\"‘’“”")


def run(
    server_ws: Optional[str] = None,
    token: Optional[str] = None,
    name: Optional[str] = None,
) -> None:
    settings = get_settings()
    effective_ws, derived_http_base = normalize_server_address(server_ws or settings.server_ws_url)
    default_http_base = "http://127.0.0.1:8000"
    if server_ws is not None:
        effective_http_base = derived_http_base
    elif settings.server_http_base.rstrip("/") == default_http_base:
        effective_http_base = derived_http_base
    else:
        effective_http_base = settings.server_http_base.rstrip("/")
    effective_token = _normalize_agent_token(token or settings.agent_token)
    effective_name = name or settings.agent_name or socket.gethostname()
    agent_id = stable_agent_id(effective_name)

    logger.info(
        "ai-phone agent starting | name={} id={} ws={} http={} os={}",
        effective_name,
        agent_id,
        effective_ws,
        effective_http_base,
        platform.platform(),
    )

    # 简单探测一次 iOS 支持是否就绪，便于用户快速判断"为什么扫不到 iPhone"
    try:
        import pymobiledevice3 as _pmd3  # noqa: F401, PLC0415

        logger.info("iOS 支持已就绪（pymobiledevice3 已安装）")
    except Exception:  # noqa: BLE001
        logger.info(
            "iOS 支持未启用：pymobiledevice3 未安装。需要 iPhone 请 "
            "`pip install -e \".[ios]\"` 后重启 agent。"
        )

    supervisor = _RunSupervisor()
    from .android_vm import AndroidVmManager  # noqa: PLC0415
    from .harmony_vm import HarmonyVmManager  # noqa: PLC0415
    from .harmony_vm.fport import install_harmony_fport_patch  # noqa: PLC0415
    from .ios_sim import IosSimVmManager  # noqa: PLC0415

    global _android_vm_manager, _harmony_vm_manager, _ios_sim_manager
    # 必须早于第一次 list_all_devices：Harmony 扫描本身会构造 hmdriver2.Driver，
    # 如果晚装补丁，第一条随机 FPort 映射已经产生。
    fport_ok, fport_reason = install_harmony_fport_patch()
    if fport_ok:
        logger.info("Harmony hmdriver2 FPort 已固定到独立端口池 16556..20000")
    else:
        logger.warning(
            "Harmony VM 能力将显式不可用（普通 Harmony 真机扫描不拦截）：{}",
            fport_reason,
        )
    _android_vm_manager = AndroidVmManager()
    _harmony_vm_manager = HarmonyVmManager(
        drop_driver_cache=_drop_harmony_vm_driver_cache
    )
    # iOS 虚拟机无需任何前置补丁（不像鸿蒙要先装 fport patch）：WDA 端口由
    # SIMCTL_CHILD_USE_PORT 直接指定，没有第三方库会抢端口。
    _ios_sim_manager = IosSimVmManager(
        drop_driver_cache=_drop_ios_sim_driver_cache
    )
    from .identity import load_host_identity

    client = AgentWSClient(
        ws_url=effective_ws,
        token=effective_token,
        agent_id=agent_id,
        agent_name=effective_name,
        host_id=load_host_identity(settings.storage_dir),
        server_http_base=effective_http_base,
        device_provider=_device_provider,
    )
    mirror_sup = _MirrorSupervisor(client)
    global _harmony_vm_mirror_supervisor
    _harmony_vm_mirror_supervisor = mirror_sup

    # M3 可靠上报：进程级"统一收发室"。所有 run 的日志 / 步骤 / 终态都经它串行发送，
    # 断线留存、重连补发、跨 run 存活（run 结束也不丢终态）。出口绑定 client.send。
    reporter = ReliableReporter(client.send)
    supervisor.reporter = reporter

    async def _start_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        serial = str(msg.get("device_serial") or "")
        with device_activity.hold(serial) as acquired:
            if not acquired:
                await reporter.enqueue({"type": P.MSG_RUN_DONE, "run_id": msg.get("run_id"),
                    "serial": serial, "attempt": msg.get("attempt", 1), "result": "error",
                    "message": "device_under_maintenance", "steps": 0, "elapsed_ms": 0, "token_stats": {}})
                return
            await _handle_start_run(c, supervisor, msg)

    async def _stop_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        await _handle_stop_run(c, supervisor, msg)

    async def _input_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        with device_activity.hold(str(msg.get("serial") or "")) as acquired:
            if acquired:
                await _handle_input(c, msg, mirror_sup)

    async def _lifecycle(c, msg, manager, action, platform):
        vm_id = str(msg.get("vm_id") or "")
        runtime = manager._runtimes.get(vm_id)
        if platform == "harmony":
            serial = f"harmony-vm:{vm_id}"
        elif platform == "ios_sim":
            serial = str(getattr(runtime, "udid", "") or msg.get("udid") or f"ios-vm:{vm_id}")
        else:
            serial = str(getattr(runtime, "adb_serial", "") or msg.get("adb_serial") or f"android-vm:{vm_id}")
        with device_activity.hold(serial, maintenance=True) as acquired:
            if not acquired or supervisor.is_busy(serial) or mirror_sup.get_session(serial) is not None:
                await c.send(manager._status_payload(msg, state="error", ok=False,
                    reason="device_busy", error="设备正在使用，请结束任务、安装或工作台会话后重试",
                    details={"cleanup_confirmed": False}))
                return
            _serial_lifecycle_epochs[serial] = _serial_lifecycle_epochs.get(serial, 0) + 1
            try:
                await getattr(manager, f"handle_{action}")(c, msg)
            finally:
                _serial_lifecycle_epochs[serial] = _serial_lifecycle_epochs.get(serial, 0) + 1
        readiness.mark_all_dirty()

    async def _vm_capability_probe_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _android_vm_manager is not None
        await _android_vm_manager.handle_capability_probe(c, msg)

    async def _vm_start_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _android_vm_manager is not None
        await _lifecycle(c, msg, _android_vm_manager, "start", "android")

    async def _vm_display_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        serial = str(msg.get("serial") or "")
        platform = str(msg.get("platform") or "android")
        manager = {
            "android": _android_vm_manager,
            "harmony": _harmony_vm_manager,
            "ios_sim": _ios_sim_manager,
        }.get(platform)
        changing = any(msg.get(key) is not None for key in ("orientation", "fold_state", "rotation", "rotation_locked"))
        response = {
            "type": P.MSG_VM_DISPLAY_RESULT, "request_id": msg.get("request_id"),
            "serial": serial, "vm_id": msg.get("vm_id"),
        }
        with device_activity.hold(serial, maintenance=changing) as acquired:
            if not acquired:
                response.update(ok=False, reason="device_busy", error="请先结束设备上的任务再切换屏幕")
            elif manager is None:
                response.update(ok=False, reason="display_unsupported", error="当前 Agent 不支持此虚拟机屏幕控制")
            else:
                try:
                    display = await asyncio.to_thread(manager.display_sync, msg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("{} 屏幕操作失败 serial={}: {}", platform, serial, exc)
                    response.update(ok=False, reason="display_failed", error=str(exc))
                else:
                    if changing and platform != "android":
                        # Simulator MJPEG can still contain UIKit's intermediate rotation frame.
                        display["frame_after"] = time.time() + (0.5 if platform == "ios_sim" else 0.0)
                        mirror = mirror_sup.get_session(serial)
                        if isinstance(mirror, _HarmonyMirrorSession):
                            try:
                                await asyncio.wait_for(asyncio.to_thread(mirror.capture_pose_frame), timeout=3)
                            except Exception as exc:  # noqa: BLE001
                                logger.warning("切换姿态后读取鸿蒙画面失败 serial={}: {}", serial, exc)
                    response.update(ok=True, display=display)
        await c.send(response)

    async def _vm_stop_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _android_vm_manager is not None
        await _lifecycle(c, msg, _android_vm_manager, "stop", "android")

    async def _vm_delete_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _android_vm_manager is not None
        await _lifecycle(c, msg, _android_vm_manager, "delete", "android")

    async def _harmony_vm_capability_probe_handler(
        c: AgentWSClient, msg: Dict[str, Any]
    ) -> None:
        assert _harmony_vm_manager is not None
        await _harmony_vm_manager.handle_capability_probe(c, msg)

    async def _harmony_vm_start_handler(
        c: AgentWSClient, msg: Dict[str, Any]
    ) -> None:
        assert _harmony_vm_manager is not None
        await _lifecycle(c, msg, _harmony_vm_manager, "start", "harmony")

    async def _harmony_vm_stop_handler(
        c: AgentWSClient, msg: Dict[str, Any]
    ) -> None:
        assert _harmony_vm_manager is not None
        await _lifecycle(c, msg, _harmony_vm_manager, "stop", "harmony")

    async def _harmony_vm_delete_handler(
        c: AgentWSClient, msg: Dict[str, Any]
    ) -> None:
        assert _harmony_vm_manager is not None
        await _lifecycle(c, msg, _harmony_vm_manager, "delete", "harmony")

    async def _ios_sim_capability_probe_handler(
        c: AgentWSClient, msg: Dict[str, Any]
    ) -> None:
        assert _ios_sim_manager is not None
        await _ios_sim_manager.handle_capability_probe(c, msg)

    async def _ios_sim_start_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _ios_sim_manager is not None
        await _lifecycle(c, msg, _ios_sim_manager, "start", "ios_sim")

    async def _ios_sim_stop_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _ios_sim_manager is not None
        await _lifecycle(c, msg, _ios_sim_manager, "stop", "ios_sim")

    async def _ios_sim_delete_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        assert _ios_sim_manager is not None
        await _lifecycle(c, msg, _ios_sim_manager, "delete", "ios_sim")

    async def _start_mirror_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        serial = str(msg.get("serial") or "")
        with device_activity.hold(serial) as acquired:
            if acquired:
                await _handle_start_mirror(mirror_sup, msg)

    async def _stop_mirror_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        await _handle_stop_mirror(mirror_sup, msg)

    async def _agent_config_handler(c: AgentWSClient, msg: Dict[str, Any]) -> None:
        # Distributed Agent Brain：收到 Server 下发的执行配置 → 覆盖本机 Settings。
        # 仅覆盖下发集字段（连接/签名/本机路径不受影响）；后续 get_settings() 全程
        # 返回覆盖版。配置变更靠 Server 重启 → Agent 重连重新下发。
        from ai_phone.config import set_runtime_override  # noqa: PLC0415

        config = msg.get("config") or {}
        try:
            eff = set_runtime_override(config)
            logger.info(
                "已应用 Server 下发配置 | 字段数={} vlm_backend={} run_max_steps={}",
                len(config), eff.vlm_backend, eff.run_max_steps,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "应用 Server 下发配置失败（VLM Run 将拒绝执行，等待下次补发）：{}",
                exc,
            )

    client.on(P.MSG_START_RUN, _start_handler)
    client.on(P.MSG_STOP_RUN, _stop_handler)
    client.on(P.MSG_INPUT, _input_handler)
    client.on(P.MSG_VM_CAPABILITY_PROBE, _vm_capability_probe_handler)
    client.on(P.MSG_VM_START, _vm_start_handler)
    client.on(P.MSG_VM_DISPLAY, _vm_display_handler)
    client.on(P.MSG_VM_STOP, _vm_stop_handler)
    client.on(P.MSG_VM_DELETE, _vm_delete_handler)
    client.on(P.MSG_HARMONY_VM_CAPABILITY_PROBE, _harmony_vm_capability_probe_handler)
    client.on(P.MSG_HARMONY_VM_START, _harmony_vm_start_handler)
    client.on(P.MSG_HARMONY_VM_STOP, _harmony_vm_stop_handler)
    client.on(P.MSG_HARMONY_VM_DELETE, _harmony_vm_delete_handler)
    client.on(P.MSG_IOS_SIM_VM_CAPABILITY_PROBE, _ios_sim_capability_probe_handler)
    client.on(P.MSG_IOS_SIM_VM_START, _ios_sim_start_handler)
    client.on(P.MSG_IOS_SIM_VM_STOP, _ios_sim_stop_handler)
    client.on(P.MSG_IOS_SIM_VM_DELETE, _ios_sim_delete_handler)
    client.on(P.MSG_START_MIRROR, _start_mirror_handler)
    client.on(P.MSG_STOP_MIRROR, _stop_mirror_handler)
    client.on(P.MSG_APP_INSTALL_START, handle_app_install_start)
    client.on(P.MSG_APP_UNINSTALL_START, handle_app_uninstall_start)
    client.on(P.MSG_AGENT_CONFIG, _agent_config_handler)

    from .mobile_sim_operations import handle as handle_mobile_sim_operation
    from .native_direct import NativeDeviceAccess
    from .unified_operations import handle as handle_unified_operation

    client.on(P.MSG_UNIFIED_OPERATION, handle_unified_operation)
    client.on(P.MSG_MOBILE_SIMULATOR_OPERATION, handle_mobile_sim_operation)
    client.on(P.MSG_IOS_USB_OPERATION, handle_mobile_sim_operation)
    NativeDeviceAccess(client)

    # 暴露给 _maybe_preload_ios 使用：必须在 ws loop 起来前绑定 ref；
    # event loop 则在 run_forever 里取（在此之前还没创建）
    global _ws_client_ref, _event_loop_ref
    _ws_client_ref = client

    # Readiness Gate（v1 第 1 梯队）：旁路 probe 轮询，上报"online 是否真的可派单"。
    # 纯新增模块，不触碰三端执行流程；关闭开关请置 AI_PHONE_READINESS_ENABLED=false。
    from .health import ReadinessSupervisor  # noqa: PLC0415

    def _readiness_device_lister():
        # _serial_platform 在每次 rescan/hello 之后被 _record_serial_platform 刷新，
        # 直接当作权威快照即可。拷贝一下，避免迭代时被其他线程改。
        return list(_serial_platform.items())

    def _readiness_scan_stale(serial: str, platform: str) -> bool:
        # 仅 Harmony 有这层快照防抖。快照可以保住设备卡片，但不能
        # 保住派单资格；若稍后定向 probe 成功，readiness 会正常恢复。
        return platform == "harmony" and _is_harmony_snapshot_stale(serial)

    async def _readiness_send(msg):
        return await client.send(msg)

    def _readiness_self_heal(serial: str, platform: str) -> bool:
        """iOS 虚拟机卡死自愈：重启它的 WDA。返回是否真的动手了。

        **只对 iOS 虚拟机生效。** 安卓、鸿蒙、iOS 真机一概跳过——真机尤其不能碰，
        stable 策略明确要求「WDA 掉线不自动重启，等人工拔插」。

        **只在这台设备空闲时动手。** 重启 WDA 会掐掉当前 session，正在跑的任务会
        直接失败。设备被占用有两种形态，都要排除：
          - 有 run 在跑（``supervisor.is_busy``）
          - 有人在工作台看（``mirror_sup`` 里有会话）
        两者都没有 = 没人会被打断，重启的代价是零。

        背景：WDA 的 HTTP 服务是单队列的，一旦内部卡住（实测见过一次卡满 10 分钟
        才自己缓过来），期间所有请求排队不动。设备虽然会被判未就绪而不再接新活，
        但要白白等上几分钟；虚拟机重启 WDA 只要几秒，没有理由干等。
        """
        if platform != "ios_sim":
            return False
        if _ios_sim_manager is None:
            return False
        try:
            with device_activity.hold(serial, maintenance=True) as acquired:
                # Check users only after reserving maintenance: a mirror may
                # otherwise finish opening between the check and this lock.
                if not acquired:
                    return False
                if supervisor.is_busy(serial):
                    return False
                if mirror_sup.get_session(serial) is not None:
                    return False
                logger.warning("[self-heal] iOS 虚拟机 {} 长时间探不通且空闲，重启其 WDA", serial)
                return bool(_ios_sim_manager.restart_wda_sync(serial))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[self-heal] 重启 {} 的 WDA 失败：{}", serial, exc)
            return False

    readiness = ReadinessSupervisor(
        device_lister=_readiness_device_lister,
        send_message=_readiness_send,
        self_heal=_readiness_self_heal,
        scan_stale=_readiness_scan_stale,
        device_identity=lambda serial, platform: _serial_vm_ids.get(serial, ""),
        device_generation=lambda serial, platform: str(_serial_lifecycle_epochs.get(serial, 0)),
    )

    async def _readiness_on_connect(_client: AgentWSClient) -> None:
        readiness.mark_all_dirty()

    client.on_connect(_readiness_on_connect)

    async def _vm_reclaim_before_hello(_client: AgentWSClient) -> None:
        assert _android_vm_manager is not None
        try:
            reclaimed = await asyncio.to_thread(_android_vm_manager.reconcile_running_vms_sync)
            if reclaimed:
                logger.info("hello 前已认领 Android VM {} 台", len(reclaimed))
        except Exception as exc:  # noqa: BLE001
            logger.warning("hello 前认领 Android VM 失败（忽略）：{}", exc)

    client.on_pre_hello(_vm_reclaim_before_hello)

    async def _harmony_vm_reclaim_before_hello(
        _client: AgentWSClient,
    ) -> None:
        assert _harmony_vm_manager is not None
        try:
            reclaimed = await asyncio.to_thread(
                _harmony_vm_manager.reconcile_running_vms_sync
            )
            if reclaimed:
                logger.info("hello 前已认领 Harmony VM {} 台", len(reclaimed))
        except Exception as exc:  # noqa: BLE001
            logger.warning("hello 前认领 Harmony VM 失败（不猜测认领）：{}", exc)

    client.on_pre_hello(_harmony_vm_reclaim_before_hello)

    async def _ios_sim_reclaim_before_hello(_client: AgentWSClient) -> None:
        # 必须在 hello 之前：认领会把仍在运行的受管虚拟机登记进纳管表，
        # 而 list_ios_simulators 只上报纳管表里的 UDID。晚一步，首次 hello
        # 的设备列表就会漏掉这些实例，前端卡片会闪一下才出现。
        if _ios_sim_manager is None:
            return
        try:
            reclaimed = await asyncio.to_thread(
                _ios_sim_manager.reconcile_running_vms_sync
            )
            if reclaimed:
                logger.info("hello 前已认领 iOS 虚拟机 {} 台", len(reclaimed))
        except Exception as exc:  # noqa: BLE001
            logger.warning("hello 前认领 iOS 虚拟机失败（忽略）：{}", exc)

    client.on_pre_hello(_ios_sim_reclaim_before_hello)

    async def _vm_reclaim_on_connect(c: AgentWSClient) -> None:
        assert _android_vm_manager is not None
        try:
            reclaimed = await _android_vm_manager.report_reclaimed_vms(c, rescan=False)
            if reclaimed:
                logger.info("已认领恢复 Android VM {} 台", reclaimed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("认领恢复 Android VM 失败（忽略）：{}", exc)

    client.on_connect(_vm_reclaim_on_connect)

    async def _harmony_vm_reclaim_on_connect(c: AgentWSClient) -> None:
        assert _harmony_vm_manager is not None
        try:
            reclaimed = await _harmony_vm_manager.report_reclaimed_vms(
                c, rescan=False
            )
            if reclaimed:
                logger.info("已认领恢复 Harmony VM {} 台", reclaimed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("上报 Harmony VM 恢复状态失败：{}", exc)

    client.on_connect(_harmony_vm_reclaim_on_connect)

    async def _vm_orphan_reconcile_on_connect(c: AgentWSClient) -> None:
        assert _android_vm_manager is not None
        try:
            await _android_vm_manager.report_orphan_reconcile(c)
        except Exception as exc:  # noqa: BLE001
            logger.warning("上报 Android VM 孤儿对账失败（忽略）：{}", exc)

    client.on_connect(_vm_orphan_reconcile_on_connect)

    async def _harmony_vm_orphan_reconcile_on_connect(
        c: AgentWSClient,
    ) -> None:
        assert _harmony_vm_manager is not None
        try:
            await _harmony_vm_manager.report_orphan_reconcile(c)
        except Exception as exc:  # noqa: BLE001
            logger.warning("上报 Harmony VM 孤儿对账失败：{}", exc)

    client.on_connect(_harmony_vm_orphan_reconcile_on_connect)

    async def _ios_sim_reclaim_on_connect(c: AgentWSClient) -> None:
        if _ios_sim_manager is None:
            return
        try:
            # rescan=False：上一步 on_pre_hello 刚扫过，不必再扫一遍
            reclaimed = await _ios_sim_manager.report_reclaimed_vms(c, rescan=False)
            if reclaimed:
                logger.info("已认领恢复 iOS 虚拟机 {} 台", reclaimed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("上报 iOS 虚拟机恢复状态失败：{}", exc)

    client.on_connect(_ios_sim_reclaim_on_connect)

    async def _ios_sim_orphan_reconcile_on_connect(c: AgentWSClient) -> None:
        if _ios_sim_manager is None:
            return
        try:
            await _ios_sim_manager.report_orphan_reconcile(c)
        except Exception as exc:  # noqa: BLE001
            logger.warning("上报 iOS 虚拟机孤儿对账失败：{}", exc)

    client.on_connect(_ios_sim_orphan_reconcile_on_connect)

    async def _vm_warm_capability_on_connect(_client: AgentWSClient) -> None:
        assert _android_vm_manager is not None
        try:
            # 预热镜像缓存，避免"第一次探查因 sdkmanager 冷扫描慢而超时显示不可用"
            await asyncio.to_thread(_android_vm_manager.warm_capability_cache)
        except Exception as exc:  # noqa: BLE001
            logger.debug("预热 VM 能力缓存失败（忽略）：{}", exc)

    # Static SDK cache warming runs once beside the connection, not ahead of recv.

    async def _vm_liveness_sweep_on_rescan(c: AgentWSClient, present_serials: set) -> None:
        # 蹭 5s rescan 节拍：在跑的 VM 若 serial 消失（崩溃/外部关闭）→ 上报 stopped
        if _android_vm_manager is None:
            return
        try:
            await _android_vm_manager.sweep_vanished_vms(c, present_serials)
        except Exception as exc:  # noqa: BLE001
            logger.debug("VM 存活巡检失败（忽略）：{}", exc)

    client.on_rescan(_vm_liveness_sweep_on_rescan)

    async def _harmony_vm_liveness_sweep_on_rescan(
        c: AgentWSClient, present_serials: set
    ) -> None:
        if _harmony_vm_manager is None:
            return
        try:
            await _harmony_vm_manager.sweep_vanished_vms(c, present_serials)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Harmony VM 存活巡检失败：{}", exc)

    client.on_rescan(_harmony_vm_liveness_sweep_on_rescan)

    async def _ios_sim_liveness_sweep_on_rescan(
        c: AgentWSClient, present_serials: set
    ) -> None:
        if _ios_sim_manager is None:
            return
        try:
            await _ios_sim_manager.sweep_vanished_vms(c, present_serials)
        except Exception as exc:  # noqa: BLE001
            logger.debug("iOS 虚拟机存活巡检失败（忽略）：{}", exc)

    client.on_rescan(_ios_sim_liveness_sweep_on_rescan)

    async def _reporter_on_connect(_client: AgentWSClient) -> None:
        # M3 可靠上报：WS（重）连成功后，确保 drain worker 已启动，并唤醒它立即从
        # 队头续发断线期间积压的上报（保序、Server 按 event_id 去重）。
        reporter.start()
        reporter.notify_connected()

    client.on_connect(_reporter_on_connect)

    async def _bootstrap() -> None:
        global _event_loop_ref
        _event_loop_ref = asyncio.get_running_loop()
        if get_settings().ios_wda_preload:
            logger.info(
                "iOS 即插即用模式已开启 (AI_PHONE_IOS_WDA_PRELOAD=true)：插上 iPhone 就会后台拉 WDA"
            )
        readiness.start(_event_loop_ref)
        warm_task = asyncio.create_task(_vm_warm_capability_on_connect(client), name="vm-capability-warm")
        try:
            await client.run_forever()
        finally:
            warm_task.cancel()
            await asyncio.gather(warm_task, return_exceptions=True)
            await readiness.stop()

    try:
        asyncio.run(_bootstrap())
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，退出")
    finally:
        mirror_sup.stop_all()
