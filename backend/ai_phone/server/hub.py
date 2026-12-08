"""WebSocket Hub：Agent 与 Browser 的内存路由表。

职责：
- 维护当前在线 Agent 连接，以及每个 Agent 管辖的设备 serial
- 维护 Browser 订阅：``serial -> set[browser_ws]``
- 提供「按 serial 找到 agent」「按 run_id 找到 agent」两种派发口
- 广播 Agent 上行事件到订阅该 serial 的所有浏览器

并发模型：
- 单进程单 asyncio loop，设备归属变更与对应 DB 事务串行提交
- 下行写入由每条 Agent 连接自己的锁串行化
- 真要做多 Server 副本，应该换 Redis pub/sub，届时 locking 由后端存储保证
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Set

from fastapi import WebSocket
from loguru import logger

if TYPE_CHECKING:
    from ai_phone.ai_connect.agent_channel import NativeAgentChannel
    from .lockstore import DeviceLockStore

AgentPayload = Dict[str, Any] | Callable[[], Dict[str, Any]]
_CONFLICT_LOG_INTERVAL = 60.0


@dataclass
class AgentConn:
    agent_id: str
    agent_name: str
    host_os: str
    ws: WebSocket
    connected_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    serials: Set[str] = field(default_factory=set)
    run_ids: Set[str] = field(default_factory=set)
    capabilities: Set[str] = field(default_factory=set)
    host_id: str = ""
    native_channel: NativeAgentChannel | None = None
    generation: object = field(default_factory=object, init=False, repr=False)
    inventory_ready: bool = field(default=False, init=False)
    last_sent_at: float | None = field(default=None, init=False)
    _send_gate: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _disconnected: bool = field(default=False, init=False, repr=False)

    async def send_json(self, payload: AgentPayload) -> None:
        async with self._send_gate:
            if self._disconnected:
                raise RuntimeError("Agent 连接已断开")
            await self.ws.send_json(payload() if callable(payload) else payload)
            self.last_sent_at = time.monotonic()

    def disconnect(self) -> None:
        self._disconnected = True
        if self.native_channel is not None:
            self.native_channel.disconnect()


@dataclass(frozen=True)
class DeviceOwner:
    agent_id: str
    host_id: str
    identity: str | None

    def matches(self, conn: AgentConn) -> bool:
        # A restored Run or a legacy Agent may only have an Agent ID.
        return self.host_id == conn.host_id if self.host_id else self.agent_id == conn.agent_id


class Hub:
    def __init__(self) -> None:
        self._agents: Dict[str, AgentConn] = {}
        self._serial_to_agent: Dict[str, str] = {}
        self.device_inventory_lock = asyncio.Lock()
        self._device_owners: dict[str, DeviceOwner] = {}
        self._device_conflicts: dict[tuple[str, str], tuple[float, int]] = {}
        self._run_to_agent: Dict[str, str] = {}
        self._run_devices: dict[str, tuple[str, str | None]] = {}
        self.vm_lock_store: DeviceLockStore | None = None
        self._subs: Dict[str, Set[WebSocket]] = {}
        # serial -> agent 上报的非持久化元信息（如 unauthorized 原因）。
        # 不落库（避免加 schema migration），下次 hello 来全量刷新。
        self._device_extra: Dict[str, Dict[str, Any]] = {}
        # serial -> WDA 启动阶段（由 MSG_DEVICE_STATUS 单独维护，避免 rescan
        # 全量覆盖 extra 时把 stage 冲掉）。``get_device_extra`` 会合并输出。
        self._device_stage: Dict[str, Dict[str, Any]] = {}
        # serial -> readiness 快照（由 MSG_DEVICE_READINESS 单独维护）。结构约定：
        # ``{"ready": bool, "not_ready_reason": Optional[str], "hint": str,``
        # `` "fail_streak": int, "ts": float, "platform": str}``
        # ready=True 的设备在这里保留最新一条（便于前端判断"曾经 ready 过"），
        # 也可用于 API 层直接渲染"空闲/未就绪"。
        self._device_readiness: Dict[str, Dict[str, Any]] = {}
        self._readiness_received_at: Dict[str, float] = {}
        self._vm_maintenance: Dict[str, str] = {}

    def set_device_extra(self, serial: str, extra: Optional[Dict[str, Any]]) -> None:
        """覆盖设备的 rescan 元信息；空 dict / None 会清空该 serial 的条目。

        不影响 ``_device_stage``——rescan 和 MSG_DEVICE_STATUS 两条通路互不覆盖。
        """
        if not extra:
            self._device_extra.pop(serial, None)
        else:
            self._device_extra[serial] = dict(extra)

    def set_device_stage(self, serial: str, stage: Optional[Dict[str, Any]]) -> None:
        """写入设备的 WDA 启动阶段（由 MSG_DEVICE_STATUS 触发）。

        ``stage`` 结构（约定）：
        ``{"stage": "compiling", "title": "...", "hint": "...",``
        `` "elapsed_ms": 1234, "ts": 1700000000.0}``

        ``stage == "ready"`` 会直接清除（既然就绪了就别再在 UI 上提示了）。
        """
        if not stage:
            self._device_stage.pop(serial, None)
            return
        if str(stage.get("stage") or "") == "ready":
            self._device_stage.pop(serial, None)
            return
        self._device_stage[serial] = dict(stage)

    def set_device_readiness(self, serial: str, payload: Optional[Dict[str, Any]]) -> None:
        """写入 readiness 快照；``payload`` 为空视作清除。

        Agent 的 ``ReadinessSupervisor`` 在状态跳变时才发一次 WS 消息；Hub 只
        要每收一次就覆盖存储。拔线时由 ``clear_device_extra`` 一起清掉。
        """
        if not payload:
            self._device_readiness.pop(serial, None)
            self._readiness_received_at.pop(serial, None)
            return
        self._device_readiness[serial] = dict(payload)
        self._readiness_received_at[serial] = time.monotonic()

    def set_vm_maintenance(self, serial: str, vm_id: Optional[str]) -> None:
        """Prevent a late probe from admitting work during lifecycle changes."""
        if not serial:
            return
        if vm_id:
            self._vm_maintenance[serial] = vm_id
        else:
            self._vm_maintenance.pop(serial, None)
        # A newly started/released instance must earn a fresh readiness probe.
        self.set_device_readiness(serial, None)

    def agent_host_id(self, agent_id: str) -> str:
        conn = self._agents.get(agent_id)
        return conn.host_id if conn else ""

    def agent_connection(self, agent_id: str) -> AgentConn | None:
        return self._agents.get(agent_id)

    def owns_device(self, conn: AgentConn, serial: str) -> bool:
        return self._agents.get(conn.agent_id) is conn and self.agent_id_for_serial(serial) == conn.agent_id

    def agent_native_channel(self, agent_id: str | None) -> NativeAgentChannel | None:
        conn = self._agents.get(agent_id) if agent_id else None
        return conn.native_channel if conn else None

    def is_current_agent_socket(self, agent_id: str, ws: WebSocket) -> bool:
        conn = self._agents.get(agent_id)
        return conn is not None and conn.ws is ws

    def get_device_extra(self, serial: str) -> Dict[str, Any]:
        """合并 rescan 元信息 + WDA 启动阶段 + readiness 后返回。

        输出形如 ``{"reason": "...", "wda_stage": {...}, "readiness": {...}}``；
        三路都没东西就返回 ``{}``。API 层把整块塞进 device dict 的 ``extra`` 字段。
        """
        out = dict(self._device_extra.get(serial) or {})
        stage = self._device_stage.get(serial)
        if stage:
            out["wda_stage"] = dict(stage)
        readiness = self._device_readiness.get(serial)
        if readiness:
            out["readiness"] = dict(readiness)
            from ai_phone.config import get_settings

            # Use receive time, not the Agent wall clock (hosts may disagree).
            max_age = max(90.0, float(get_settings().readiness_poll_sec) * 3)
            age = time.monotonic() - self._readiness_received_at.get(serial, 0.0)
            if age > max_age:
                out["readiness"].update(ready=False, not_ready_reason="probe_stale", hint="设备健康状态已过期，等待重新确认")
        if serial in self._vm_maintenance:
            out["readiness"] = {"ready": False, "not_ready_reason": "vm_maintenance", "hint": "虚拟机生命周期操作尚未完成"}
        return out

    def clear_device_extra(self, serials: Set[str]) -> None:
        """拔线 / 删除设备时调用：rescan 元信息和 stage / readiness 一起摘掉。"""
        for s in serials:
            self._device_extra.pop(s, None)
            self._device_stage.pop(s, None)
            self._device_readiness.pop(s, None)
            self._readiness_received_at.pop(s, None)

    # ------------------------------------------------------------------
    # Agent 注册 / 注销
    # ------------------------------------------------------------------
    async def register_agent(
        self, agent_id: str, agent_name: str, host_os: str, ws: WebSocket, *, host_id: str = ""
    ) -> AgentConn:
        conn = AgentConn(agent_id=agent_id, agent_name=agent_name, host_os=host_os, ws=ws, host_id=host_id)
        async with self.device_inventory_lock:
            old = self._agents.get(agent_id)
            if old is not None:
                old.disconnect()
                if old.host_id == host_id:
                    # Reserve the admitted serials until this socket's hello commits.
                    conn.serials = set(old.serials)
                    self.clear_device_extra(conn.serials)
                else:
                    for serial in old.serials:
                        self._drop_device_route(old, serial)
            conn.run_ids = {r for r, aid in self._run_to_agent.items() if aid == agent_id}
            # Publish the new connection before awaiting a potentially slow close.
            self._agents[agent_id] = conn
        if old is not None:
            logger.warning("Agent {} 重复注册，旧连接将被替换", agent_id)
            try:
                await old.ws.close(code=4000, reason="replaced by new connection")
            except Exception:  # noqa: BLE001
                pass

        logger.info("Agent 上线 | id={} name={} host_os={}", agent_id, agent_name, host_os)
        return conn

    async def unregister_agent(
        self, agent_id: str, ws: Optional[WebSocket] = None
    ) -> Optional[AgentConn]:
        """注销某 Agent 连接，清掉它的设备 / run 路由。

        连接身份校验：传入 ``ws`` 时，只有「当前登记的就是这条正在断开的连接」才注销。
        这样同 agent_id 快速重连（网络抖动、同进程，agent_id 同进程稳定）时，**被替换
        的旧连接** 的 finally 不会误把刚注册进来的新连接 pop 掉、清掉它的设备 / run 路由。
        ``ws=None`` 退化为按 agent_id 注销（兼容旧调用，如单测）。
        """
        async with self.device_inventory_lock:
            conn = self._agents.get(agent_id)
            if conn is None or (ws is not None and conn.ws is not ws):
                return None
            self._agents.pop(agent_id)
            conn.disconnect()
            for serial in conn.serials:
                self._drop_device_route(conn, serial)
            for r in conn.run_ids:
                self._run_to_agent.pop(r, None)
        logger.info("Agent 下线 | id={} serials={}", agent_id, sorted(conn.serials))
        return conn

    async def attach_device(self, agent_id: str, serial: str) -> None:
        async with self.device_inventory_lock:
            if conn := self._agents.get(agent_id):
                if serial in self.admit_device_claims(conn, {serial: None}):
                    self._publish_device_owner(conn, serial, None)
                    conn.inventory_ready = True

    async def detach_device(self, agent_id: str, serial: str) -> None:
        conn = self._agents.get(agent_id)
        async with self.device_inventory_lock:
            if conn is not None and self._agents.get(agent_id) is conn:
                conn.serials.discard(serial)
                self._drop_device_route(conn, serial)

    def _drop_device_route(self, conn: AgentConn, serial: str) -> None:
        if self._serial_to_agent.get(serial) == conn.agent_id:
            self._serial_to_agent.pop(serial, None)
            owner = self._device_owners.get(serial)
            if not owner or not self._device_occupied(serial, owner.identity):
                self._device_owners.pop(serial, None)
            if self.vm_lock_store is not None:
                self.vm_lock_store.clear_device_identity(serial)
            self.clear_device_extra({serial})

    def _device_occupied(self, serial: str, identity: str | None) -> bool:
        store = self.vm_lock_store
        if store is not None and (store.peek_serial(serial) or store.peek_identity(identity)):
            return True
        return any(serial == device or (identity is not None and identity == physical)
                   for device, physical in self._run_devices.values())

    def admit_device_claims(self, conn: AgentConn, reported: dict[str, str | None]) -> dict[str, str | None]:
        """Decide claims under the inventory lock, before persisting the snapshot."""
        if self._agents.get(conn.agent_id) is not conn:
            return {}
        now = time.monotonic()
        for serial, owner in list(self._device_owners.items()):
            if serial not in self._serial_to_agent and not self._device_occupied(serial, owner.identity):
                del self._device_owners[serial]
        for key, (logged_at, _) in list(self._device_conflicts.items()):
            if now - logged_at >= 2 * _CONFLICT_LOG_INTERVAL:
                del self._device_conflicts[key]

        accepted = {}
        warnings = []
        reporter = conn.host_id or conn.agent_id
        for serial, identity in reported.items():
            owner = self._device_owners.get(serial)
            route = self._serial_to_agent.get(serial)
            if route is not None and route != conn.agent_id:
                reason = "owned"
            elif owner and not owner.matches(conn) and self._device_occupied(
                serial, owner.identity if identity is None or owner.identity == identity else None,
            ):
                reason = "occupied"
            else:
                accepted[serial] = identity
                self._device_conflicts.pop((serial, reporter), None)
                continue

            key = (serial, reporter)
            logged_at, count = self._device_conflicts.get(key, (float("-inf"), 0))
            count += 1
            if now - logged_at >= _CONFLICT_LOG_INTERVAL:
                warnings.append({"serial": serial, "owner": route or owner.agent_id, "reason": reason, "count": count})
                logged_at, count = now, 0
            self._device_conflicts[key] = (logged_at, count)
        if warnings:
            logger.warning("Agent 设备归属冲突 | reporter={} host={} conflicts={}", conn.agent_id, reporter, warnings)
        return accepted

    def _publish_device_owner(self, conn: AgentConn, serial: str, identity: str | None) -> None:
        previous = self._device_owners.get(serial)
        if identity and previous and previous.identity and identity != previous.identity:
            self.clear_device_extra({serial})
        known_identity = identity or (previous.identity if previous and previous.matches(conn) else None)
        self._device_owners[serial] = DeviceOwner(conn.agent_id, conn.host_id, known_identity)
        self._serial_to_agent[serial] = conn.agent_id
        conn.serials.add(serial)
        if self.vm_lock_store is not None:
            if identity:
                self.vm_lock_store.set_device_identity(serial, identity)
            else:
                self.vm_lock_store.clear_device_identity(serial)

    def publish_device_claims(self, conn: AgentConn, accepted: dict[str, str | None]) -> None:
        """Publish the admitted set immediately after the DB transaction commits."""
        for serial in conn.serials - accepted.keys():
            self._drop_device_route(conn, serial)
        conn.serials = set()
        for serial, identity in accepted.items():
            self._publish_device_owner(conn, serial, identity)
        conn.inventory_ready = True
        conn.last_seen_at = time.time()

    async def set_devices(self, agent_id: str, serials: Set[str]) -> None:
        """Update routes for callers with no persisted device snapshot."""
        async with self.device_inventory_lock:
            if conn := self._agents.get(agent_id):
                accepted = self.admit_device_claims(conn, dict.fromkeys(serials))
                self.publish_device_claims(conn, accepted)

    def touch_agent(self, agent_id: str) -> None:
        conn = self._agents.get(agent_id)
        if conn is not None:
            conn.last_seen_at = time.time()

    def has_agent(self, agent_id: str) -> bool:
        """该 agent_id 当前是否有活跃连接。

        用于断连回收：宽限期后若同一 agent_id 又出现在连接表里，说明是网络抖动
        后同进程重连（agent_id 同进程稳定），其名下 Run 仍在本地执行，不应回收。
        """
        return agent_id in self._agents

    def set_agent_capabilities(self, agent_id: str, capabilities: Any) -> None:
        conn = self._agents.get(agent_id)
        if conn is not None:
            conn.capabilities = {
                item for item in capabilities if isinstance(item, str)
            } if isinstance(capabilities, list) else set()

    def agent_supports(self, agent_id: str, capability: str) -> bool:
        conn = self._agents.get(agent_id)
        return conn is not None and capability in conn.capabilities

    # ------------------------------------------------------------------
    # Run 路由
    # ------------------------------------------------------------------
    async def bind_run(self, run_id: str, agent_id: str, *, serial: str | None = None) -> None:
        self._run_to_agent[run_id] = agent_id
        conn = self._agents.get(agent_id)
        if conn is not None:
            conn.run_ids.add(run_id)
        if serial:
            owner = self._device_owners.setdefault(serial, DeviceOwner(agent_id, conn.host_id if conn else "", None))
            self._run_devices[run_id] = (serial, owner.identity)

    async def unbind_run(self, run_id: str) -> None:
        self._run_devices.pop(run_id, None)
        agent_id = self._run_to_agent.pop(run_id, None)
        if agent_id is None:
            return
        conn = self._agents.get(agent_id)
        if conn is not None:
            conn.run_ids.discard(run_id)

    def agent_id_for_serial(self, serial: str) -> Optional[str]:
        agent_id = self._serial_to_agent.get(serial)
        conn = self._agents.get(agent_id) if agent_id else None
        return agent_id if conn and conn.inventory_ready else None

    def serials_for_agent(self, agent_id: str) -> Set[str]:
        """Return a snapshot of this Agent's current device routes."""
        conn = self._agents.get(agent_id)
        return set(conn.serials) if conn is not None else set()

    def agent_id_for_run(self, run_id: str) -> Optional[str]:
        return self._run_to_agent.get(run_id)

    # ------------------------------------------------------------------
    # 消息发送
    # ------------------------------------------------------------------
    async def send_to_agent(self, agent_id: str, payload: AgentPayload) -> bool:
        conn = self._agents.get(agent_id)
        if conn is None:
            return False
        try:
            await conn.send_json(payload)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("发送到 Agent {} 失败：{}", agent_id, exc)
            return False

    async def send_to_serial(self, serial: str, payload: Dict[str, Any]) -> bool:
        aid = self.agent_id_for_serial(serial)
        if aid is None:
            return False
        return await self.send_to_agent(aid, payload)

    def agent_for_serial(self, serial: str) -> Optional[str]:
        """返回当前持有该 serial 的 agent_id（不在线返回 None）。

        next/server-brain 的 RemoteDriver 在构造时需要把 agent_id 快照进
        ``runs.agent_id_at_start``；这是给那条路用的薄 accessor，避免外部直
        接读 ``_serial_to_agent`` 私有字典。
        """
        return self.agent_id_for_serial(serial)

    async def send_to_run(self, run_id: str, payload: Dict[str, Any]) -> bool:
        aid = self._run_to_agent.get(run_id)
        if aid is None:
            return False
        return await self.send_to_agent(aid, payload)

    # ------------------------------------------------------------------
    # 浏览器订阅
    # ------------------------------------------------------------------
    async def subscribe(self, serial: str, ws: WebSocket) -> int:
        """订阅后返回当前订阅人数。调用方可据此判断是否需要触发 mirror 启停。"""
        subs = self._subs.setdefault(serial, set())
        subs.add(ws)
        n = len(subs)
        logger.debug("浏览器订阅 serial={} 订阅数={}", serial, n)
        return n

    async def unsubscribe(self, serial: str, ws: WebSocket) -> int:
        """取消订阅后返回剩余订阅人数（0 表示该 serial 已没人在看）。"""
        subs = self._subs.get(serial)
        if subs is None:
            return 0
        subs.discard(ws)
        n = len(subs)
        if n == 0:
            self._subs.pop(serial, None)
        return n

    def subscriber_count(self, serial: str) -> int:
        return len(self._subs.get(serial, ()))

    async def broadcast_to_serial(self, serial: str, payload: Dict[str, Any]) -> int:
        """推送给所有订阅该 serial 的浏览器，返回成功条数。"""
        subs = list(self._subs.get(serial, ()))
        if not subs:
            return 0

        async def _send(ws: WebSocket) -> bool:
            try:
                await ws.send_json(payload)
                return True
            except Exception:  # noqa: BLE001
                return False

        results = await asyncio.gather(*[_send(w) for w in subs], return_exceptions=False)
        return sum(1 for r in results if r)

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        return {
            "agents": [
                {
                    "agent_id": c.agent_id,
                    "agent_name": c.agent_name,
                    "host_os": c.host_os,
                    "host_id": c.host_id,
                    "connected_at": c.connected_at,
                    "last_seen_at": c.last_seen_at,
                    "serials": sorted(c.serials),
                    "run_ids": sorted(c.run_ids),
                }
                for c in self._agents.values()
            ],
            "subscribers": {s: len(subs) for s, subs in self._subs.items()},
        }
