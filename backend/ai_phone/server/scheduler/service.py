"""SubmissionScheduler：v1 第 2 梯队内部排队 + 调度核心。

本文件保留 v1 队列 / 锁 / 终态语义；Run 派发统一改走 ``RunDispatchService``，
Distributed Agent Brain 下所有 Run 都派发给 Agent 本地执行（发送 WS `start_run`
协议：``run_id / device_serial / goal``），Server 不再在进程内运行 VLMRunner。

Scheduler 只做三件事：

1. 把 ``SubmissionItem`` 按 ``platform`` 分池排队；
2. 从"可调度池"选一对 ``(item, device)``——device 需满足 **online + ready +
   无锁**，platform 一致；
3. 复用统一 Run 创建 + 派发路径：建 Run 行 → ``RunDispatchService`` 派发；
   Run 终态由 Agent 上报 ``MSG_RUN_DONE`` → ``agent_ws`` → ``on_run_done()`` 钩回来。

超时 & 取消：

- 每条 item 按 ``AI_PHONE_ITEM_TTL_SEC`` 设硬上限；已 running 的先标记
  ``run_timeout`` 再发 MSG_STOP_RUN，由 Agent 的停止/不存在终态完成收口
- 每 submission 3h 硬上限，到点把仍 queued 的 item 全部踢出（走
  submission_timeout），已 running 的交给 item 超时处理
- ``cancel_item`` / ``cancel_submission`` 只对 ``queued`` 生效；``running`` 的
  item 走 MSG_STOP_RUN → run_done(cancelled) 链路
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, TypeAlias

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ai_phone.config import get_settings
from ai_phone.server.retry import (
    normalize_requested_retry_max,
    resolve_effective_retry_max,
    total_attempts_for_retry_max,
)
from ai_phone.shared import protocol as P

from ..hub import Hub
from ..lockstore import DeviceLockStore, LockConflict
from ..function_map_context import (
    FunctionMapContextValidationError,
    normalize_function_map_context_text,
)
from ..models import Device, DeviceAlias, Run, RunLog, Submission, SubmissionItem
from ..runner.dispatch import RunDispatchService
from ..trajectory_cache.mode import normalize_requested_cache_mode, resolve_effective_cache_mode
from ..trajectory_cache import (
    delete_trajectory_cache_v1_for_run,
    delete_trajectory_cache_v2_for_run,
    delete_trajectory_cache_v3_for_run,
)
from ..submissions import (
    ResultPublisher,
    StdoutPublisher,
    WebhookPublisher,
    build_item_report_html,
    build_submission_summary_html,
    build_submission_terminal_event,
    build_terminal_event,
)
from ..submissions.paths import absolute_report_url

# v1 硬边界（项目内部冻结约定）
# 模块加载时一次性从 settings 拍下；运维改 .env 后重启 server 生效。
# 保留模块级常量名是为向后兼容（外部测试 / monkeypatch 直接拿这些名字用）。
_settings = get_settings()
DEFAULT_SUBMISSION_TTL_SEC = _settings.submission_ttl_sec  # 默认 3h，env: AI_PHONE_SUBMISSION_TTL_SEC
DEFAULT_ITEM_TTL_SEC = _settings.item_ttl_sec              # 默认 1h，env: AI_PHONE_ITEM_TTL_SEC
# scheduler 背景 tick 周期：兜底，确保就算没有人"踢一脚"，队列也会被扫。
# 事件驱动路径（on_run_done / on_readiness_change / submit）都会 kick 一下，真正
# 决定延迟的是 kick 队列；这里只是防漏网。env: AI_PHONE_SCHEDULER_TICK_SEC
SCHEDULER_TICK_SEC = _settings.scheduler_tick_sec
# 对外取消保持原接口，但 running 必须等 Agent 回终态后才算 stoppedRunning。
# 正常 task.cancel 路径应在毫秒~秒级完成；上限只用于避免 HTTP 请求永久挂住。
CANCEL_STOP_WAIT_SEC = 10.0

# 外部提交请求的公网访问根地址；存在既有 raw_body JSON 里避免加表字段。
_PUBLIC_BASE_URL_KEY = "_aiPhonePublicBaseUrl"

_WebhookJob: TypeAlias = Tuple[str, Dict[str, Any]]


# ---------------------------------------------------------------------------
# Admission / Draft 类型
# ---------------------------------------------------------------------------


ALLOWED_PLATFORMS = ("android", "ios", "harmony")


def device_platforms_for(platform: str) -> Tuple[str, ...]:
    """提交里的平台 → 该平台在设备表里的取值集合。

    映射本身定义在 :mod:`ai_phone.shared.protocol`——它是设备的固有属性
    （``platform_family`` 的反向），不是调度器的私有知识。这里只是转发，保证
    「界面上看到这台设备属于 iOS」和「派单时它能被 iOS 任务选中」永远是同一份真相。
    """
    return P.family_platforms(platform)


# v1 statusReason 枚举（11 项，项目内部 P1 冻结）。
# 放这里方便其他模块（测试 / 文档生成）统一引用，避免字符串散落。
#
# ─── 为什么不是 12 项？ ──────────────────────────────────────────────────
# 早期草案里还有一项 ``platform_pool_unavailable``：语义是"该平台所有设备
# offline 时，把 queued 里属该平台的 item 逐条快踢掉"。后来讨论确认这个
# 行为太激进——agent 抖动/USB 瞬断随时发生，"平台瞬时全灭"是常态而不是
# 异常，真要按这个枚举踢，一次抖动能把整张队列打飞。
#
# 最终策略：**不主动快踢**。该平台没 ready 设备时 queued 继续等；要么设备
# 自己回来正常派发，要么等不到、直到 submission 3h 硬上限，由 ``_scan_timeouts``
# 用 ``submission_timeout`` 统一收口。也就是：这种场景下**消费方永远只会
# 收到 ``submission_timeout``**，不会看到 ``platform_pool_unavailable``。
# 因此把它从枚举里摘掉，避免"登记了但没人用"的死字面量误导后人。
STATUS_REASONS: Tuple[str, ...] = (
    "completed",
    "assert_failed",
    "run_timeout",
    "queue_timeout",
    "submission_timeout",
    "cancelled_by_request",
    "stuck_detected",
    "vlm_unavailable",
    "device_unavailable",
    "executor_resource_lost",
    "executor_error",
)


def _classify_error_reason(message: str) -> str:
    """按 run_done 的 ``message`` 文本做最大努力分类到 v1 枚举。

    约束：只读 ``message`` 字段，**不改动** agent 端产生消息的代码。不匹配时
    全部兜底到 ``executor_error``，由 HTML 报告承载细节。
    """
    if not message:
        return "executor_error"
    m = message.lower()
    # 截图连续失败 / 设备断链：跟 "执行中资源丢失" 语义更贴
    if "screenshot_failed" in m or "device offline" in m or "disconnected" in m:
        return "executor_resource_lost"
    if "device busy" in m:
        return "device_unavailable"
    # VLM 相关：runner vlm_loop 里的 f"vlm_error: {exc}"；注意 bridge 会把
    # "vlm_error:" 这个前缀吞掉，所以线上消息多为裸异常文本，尽量宽松匹配但
    # 也别太贪心（比如别用裸 "5" 匹配 5xx 状态码，会误伤一堆正常消息）
    if (
        "vlm" in m or "openai" in m or "dashscope" in m or "qwen" in m
        or " 401" in m or " 429" in m
        or "502" in m or "503" in m or "504" in m
        or ("api" in m and "timeout" in m)
    ):
        return "vlm_unavailable"
    if "stuck" in m or "连续" in message:
        return "stuck_detected"
    # open_driver_failed / init_runner_failed / runner_crash / 其它
    return "executor_error"


class AdmissionError(ValueError):
    """准入失败的领域错误。``index`` 指向请求体里第几条 item 出错；``reason`` 是
    v1 冻结的 rejectReason 枚举。``detail`` 给人看。"""

    def __init__(self, reason: str, detail: str, *, index: Optional[int] = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.index = index


@dataclass
class ItemDraft:
    """准入通过后的单条 item 草稿，准备落库。

    ``device_alias_pool``：可被消费的别名候选集（可空）：

    - ``None`` / ``[]`` —— 该端全池任挑（任意 ready 设备）
    - ``["A1"]`` —— 锁单台（等价于过去的 deviceAlias）
    - ``["A1","B1",...]`` —— 子集池，调度器在派发瞬间动态选 ready 的一台
    """

    case_id: str
    platform: str
    run_content: str
    device_alias_pool: Optional[List[str]] = None
    # 外部传 caseName 时透传；缺省由调用方回填（一般 = case_id）。
    case_name: Optional[str] = None
    cache_mode: str = "off"
    function_map_context: str = ""


def parse_and_validate(
    raw_body: Any,
    *,
    function_map_context_max_chars: Optional[int] = None,
) -> Tuple[str, Optional[str], Optional[int], List[ItemDraft]]:
    """把外部 JSON 解析为 ``(submission_name, callback_url, retry_max, drafts)``。

    **唯一受理格式（v1.7）**——wrapper 对象 + 池语义单条 item：

    .. code-block:: json

        {
          "submissionName": "v3.4-回归",
          "functionMapContext": "可选：批次级功能地图上下文 / 执行参考",
          "items": [
            {
              "caseId": "C-1",
              "caseName": "登录用例",          // 可选
              "runContent": "打开 App ...",
              "platforms": ["android", "ios"],
              "functionMapContext": "可选：本 raw item 的功能地图上下文 / 执行参考",
              "deviceAliasPools": {              // 可选
                "android": ["A1", "B1"],
                "ios": ["I1"]
              }
            }
          ]
        }

    一条 raw item 会按 ``platforms`` 被展开成 ``len(platforms)`` 条
    :class:`ItemDraft`，每条带上 ``deviceAliasPools[<platform>]`` 作为 pool。
    落库后每条占一行 ``SubmissionItem``，调度、广播、WS 协议、唯一键
    ``(submission_id, case_id, platform)`` 都不受影响。

    池语义说明：

    - ``deviceAliasPools`` 字段缺省 → 所有端都全池任挑
    - 某 platform 的 key 缺失 → 该端全池任挑
    - ``deviceAliasPools[p]`` 为 ``[]`` / ``null`` → 该端全池任挑
    - ``deviceAliasPools[p] = ["A1"]`` → 该端锁单台
    - ``deviceAliasPools[p] = ["A1","B1",...]`` → 该端在子集池里动态消费

    校验规则（v1.7 最小契约）：

    - 顶层必须是 wrapper 对象 ``{submissionName, items}``，items 非空 list，
      每项必须是 object（``invalid_body``）
    - ``caseId`` / ``runContent`` 必填非空（``missing_field``）
    - ``platforms`` 必填，非空数组，元素 ∈ ``ALLOWED_PLATFORMS``，**不可重复**
      （非法值 → ``invalid_platform``；重复 → ``invalid_body``）
    - ``deviceAliasPools`` 可选；为对象时：
        * key 必须 ∈ ``ALLOWED_PLATFORMS`` 且必须在本条 ``platforms`` 里
          （否则 ``pool_alias_not_in_platforms``）
        * value 必须是数组（或 null）；数组元素必须是非空字符串
        * 单端池内部去重 + 排序（避免 [A1, A1] 误用）
    - 其它自定义字段静默忽略
    """
    if not isinstance(raw_body, dict):
        raise AdmissionError(
            "invalid_body",
            '请求体必须是 wrapper 对象 {"submissionName": "...", "items": [...]}',
        )

    name_raw = raw_body.get("submissionName")
    submission_name = str(name_raw).strip() if name_raw else ""

    callback_url: Optional[str] = None
    cb_raw = raw_body.get("callbackUrl")
    if cb_raw is not None and cb_raw != "":
        if not isinstance(cb_raw, str):
            raise AdmissionError("invalid_body", "callbackUrl 必须是字符串")
        cb_str = cb_raw.strip()
        if not (cb_str.startswith("http://") or cb_str.startswith("https://")):
            raise AdmissionError(
                "invalid_body",
                "callbackUrl 必须以 http:// 或 https:// 开头",
            )
        if len(cb_str) > 1024:
            raise AdmissionError(
                "invalid_body",
                f"callbackUrl 长度不能超过 1024（当前 {len(cb_str)}）",
            )
        callback_url = cb_str

    default_cache_mode = normalize_requested_cache_mode(raw_body.get("cacheMode"))
    requested_retry_max = normalize_requested_retry_max(raw_body.get("retryMax"))

    items_list = raw_body.get("items")
    if not isinstance(items_list, list):
        raise AdmissionError(
            "invalid_body",
            "items 必须是数组",
        )
    if not items_list:
        raise AdmissionError("invalid_body", "items 为空")

    out: List[ItemDraft] = []
    for i, raw in enumerate(items_list):
        if not isinstance(raw, dict):
            raise AdmissionError(
                "invalid_body",
                f"第 {i} 条不是 object",
                index=i,
            )
        case_id = str(raw.get("caseId") or "").strip()
        case_name_raw = raw.get("caseName")
        case_name = str(case_name_raw).strip() if case_name_raw else ""
        run_content = str(raw.get("runContent") or "").strip()
        item_cache_mode = normalize_requested_cache_mode(raw.get("cacheMode") or default_cache_mode)
        item_function_map_context = parse_function_map_context_value(
            _extract_function_map_context_value(raw),
            max_chars=function_map_context_max_chars,
            index=i,
        )

        if not case_id:
            raise AdmissionError("missing_field", "caseId 必填", index=i)
        if not run_content:
            raise AdmissionError("missing_field", "runContent 必填且不能为空", index=i)

        # ---- 规范化平台列表 ------------------------------------------------
        raw_platforms = raw.get("platforms")
        if raw_platforms is None:
            raise AdmissionError(
                "missing_field",
                "platforms 必填（非空数组）",
                index=i,
            )
        if not isinstance(raw_platforms, list) or not raw_platforms:
            raise AdmissionError(
                "invalid_body",
                "platforms 必须是非空数组",
                index=i,
            )
        platforms: List[str] = []
        for p_raw in raw_platforms:
            p = str(p_raw or "").strip().lower()
            if p not in ALLOWED_PLATFORMS:
                raise AdmissionError(
                    "invalid_platform",
                    f"platforms 中包含非法值 {p_raw!r}，"
                    f"允许：{' / '.join(ALLOWED_PLATFORMS)}",
                    index=i,
                )
            platforms.append(p)
        if len(set(platforms)) != len(platforms):
            raise AdmissionError(
                "invalid_body",
                f"platforms 不允许重复：{raw_platforms!r}",
                index=i,
            )

        # ---- 规范化别名池映射 ----------------------------------------------
        # pool_map: platform(lower) -> 已 dedup+sorted 的 alias 列表（可空 list 表示该端"全池任挑"）
        pool_map: Dict[str, List[str]] = {}
        raw_pools = raw.get("deviceAliasPools")
        if raw_pools is not None:
            if not isinstance(raw_pools, dict):
                raise AdmissionError(
                    "invalid_body",
                    "deviceAliasPools 必须是对象（{platform: [aliases]}）",
                    index=i,
                )
            for k, v in raw_pools.items():
                k_norm = str(k or "").strip().lower()
                if k_norm not in ALLOWED_PLATFORMS:
                    raise AdmissionError(
                        "invalid_platform",
                        f"deviceAliasPools 的键 {k!r} 不是合法平台",
                        index=i,
                    )
                if k_norm not in platforms:
                    raise AdmissionError(
                        "pool_alias_not_in_platforms",
                        f"deviceAliasPools 的键 {k_norm!r} 不在 platforms={platforms} 里",
                        index=i,
                    )
                # null / 空数组 = 该端走全池任挑（与 key 不存在等价，但显式接受）
                if v is None:
                    pool_map[k_norm] = []
                    continue
                if not isinstance(v, list):
                    raise AdmissionError(
                        "invalid_body",
                        f"deviceAliasPools[{k_norm!r}] 必须是数组或 null",
                        index=i,
                    )
                cleaned: List[str] = []
                for a in v:
                    a_norm = str(a or "").strip()
                    if not a_norm:
                        raise AdmissionError(
                            "invalid_body",
                            f"deviceAliasPools[{k_norm!r}] 含空别名",
                            index=i,
                        )
                    cleaned.append(a_norm)
                # dedup + sorted：让序无关，避免 ["A1","A1"] 这种隐性 bug
                pool_map[k_norm] = sorted(set(cleaned))

        # ---- 展开：一条 raw item → len(platforms) 条 ItemDraft -------------
        for p in platforms:
            pool = pool_map.get(p)
            # pool 为 None（未配置）或空 list（显式 null/空数组）都规整成 None，
            # 落库后 device_alias_pool=None 表示该端全池任挑。
            normalized_pool: Optional[List[str]] = list(pool) if pool else None
            out.append(ItemDraft(
                case_id=case_id,
                platform=p,
                run_content=run_content,
                device_alias_pool=normalized_pool,
                case_name=case_name or None,
                cache_mode=item_cache_mode,
                function_map_context=item_function_map_context,
            ))
    return submission_name, callback_url, requested_retry_max, out


def _extract_function_map_context_value(raw_body: Dict[str, Any]) -> Any:
    raw_value = raw_body.get("functionMapContext")
    if raw_value is None and "function_map_context" in raw_body:
        raw_value = raw_body.get("function_map_context")
    return raw_value


def _function_map_context_limit(max_chars: Optional[int]) -> int:
    if max_chars is None:
        return int(get_settings().function_map_context_max_chars or 0)
    return int(max_chars)


def parse_function_map_context_value(
    raw_value: Any,
    *,
    max_chars: Optional[int] = None,
    index: Optional[int] = None,
) -> str:
    limit = _function_map_context_limit(max_chars)
    try:
        return normalize_function_map_context_text(raw_value, max_chars=limit)
    except FunctionMapContextValidationError as exc:
        raise AdmissionError(exc.reason, exc.detail, index=index) from exc


def parse_function_map_context(
    raw_body: Any,
    *,
    max_chars: Optional[int] = None,
) -> str:
    """Parse top-level ``functionMapContext`` from a submission payload."""
    if not isinstance(raw_body, dict):
        return ""
    return parse_function_map_context_value(
        _extract_function_map_context_value(raw_body),
        max_chars=max_chars,
    )


def merge_function_map_context(
    batch_text: Optional[str],
    item_text: Optional[str],
) -> str:
    parts = [
        (batch_text or "").strip(),
        (item_text or "").strip(),
    ]
    return "\n\n".join(p for p in parts if p)




# ---------------------------------------------------------------------------
# 内存中的调度上下文
# ---------------------------------------------------------------------------


@dataclass
class _RunTrack:
    """调度器派发出去的 Run 的"反查入口"。

    run_done / cancel 回来时要知道要回落哪条 item、释放哪把锁。DB 里也有这些
    信息（SubmissionItem.run_id / device_serial），但内存表能省一次 DB 往返。
    """
    item_id: str
    submission_id: str
    platform: str
    serial: str
    lock_token: str
    started_at_mono: float


class SubmissionScheduler:
    """单进程 asyncio 调度器。实例化后记得 ``await start()``。"""

    def __init__(
        self,
        *,
        hub: Hub,
        lock_store: DeviceLockStore,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: Optional[ResultPublisher] = None,
        dispatch_service: Optional[RunDispatchService] = None,
    ) -> None:
        self._hub = hub
        self._lock_store = lock_store
        self._session_factory = session_factory
        self._settings = get_settings()
        self._dispatch_service = dispatch_service or RunDispatchService(hub=hub)
        # 广播 publisher：默认 stdout（v1 broker 未到位），scheduler 在 item
        # 进入终态（on_run_done / cancel queued / submission_timeout）时调一次。
        # 广播失败永远不影响主流程——publisher 内部吞异常。
        self._publisher: ResultPublisher = publisher or StdoutPublisher()

        # 每平台一个 FIFO，存 SubmissionItem.id；真相始终以 DB 为准，这里只是
        # 调度器本轮的待派发队列。重启时会从 DB reload（见 start()）。
        self._queues: Dict[str, List[str]] = {p: [] for p in ALLOWED_PLATFORMS}

        # run_id → _RunTrack
        self._runs: Dict[str, _RunTrack] = {}
        # cancel 请求等待 run_done 的短期 waiter。只存在内存中，不改变对外协议；
        # on_run_done 在 item 落终态并释放设备锁后统一唤醒。
        self._run_done_waiters: Dict[str, set[asyncio.Future[None]]] = {}

        # submission_id 集合：进程内"已经发过 submission.terminal + 生成汇总报告"
        # 的去重表。避免 cancel_submission 一口气把 N 条 queued 都打 cancelled
        # 时、每条 _finalize_and_publish 都重复触发一次汇总广播。
        # server 重启后清空——重启后的"延迟回流 item"最坏情况就是再发一条
        # submission.terminal（汇总 HTML 生成幂等覆盖，不会损坏数据）。
        self._finalized_submissions: set[str] = set()

        # 终态通知是副作用，不能反向阻塞 item 落库、submission 收口、设备释放、
        # 继续调度。Kafka 与 webhook 分成两条独立 FIFO：任一侧卡住都不影响另一侧。
        self._publisher_queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        self._webhook_queue: asyncio.Queue[_WebhookJob] = asyncio.Queue()
        self._publisher_task: Optional[asyncio.Task[None]] = None
        self._webhook_task: Optional[asyncio.Task[None]] = None

        self._kick = asyncio.Event()
        self._loop_task: Optional[asyncio.Task[None]] = None
        self._timeout_task: Optional[asyncio.Task[None]] = None
        self._running = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._start_notification_workers()
        await self._reload_queues_from_db()
        await self._recover_running_from_db()
        self._loop_task = asyncio.create_task(self._drain_loop(), name="scheduler-drain")
        self._timeout_task = asyncio.create_task(self._timeout_loop(), name="scheduler-timeout")
        logger.info(
            "[scheduler] started | queues={}",
            {p: len(q) for p, q in self._queues.items()},
        )

    async def stop(self) -> None:
        self._running = False
        self._kick.set()
        for task in (self._loop_task, self._timeout_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._loop_task = None
        self._timeout_task = None
        await self._stop_notification_workers()
        logger.info("[scheduler] stopped")

    def kick(self) -> None:
        """事件驱动入口：有新 item / 有 run 结束 / 有设备变 ready / 锁释放时调一下。
        非阻塞、可重复调用，drain_loop 会自己归并。"""
        self._kick.set()

    def _start_notification_workers(self) -> None:
        if self._publisher_task is None or self._publisher_task.done():
            self._publisher_task = asyncio.create_task(
                self._publisher_worker(),
                name="scheduler-publisher-notify",
            )
        if self._webhook_task is None or self._webhook_task.done():
            self._webhook_task = asyncio.create_task(
                self._webhook_worker(),
                name="scheduler-webhook-notify",
            )

    async def _stop_notification_workers(self) -> None:
        # best-effort：关停时给队列一个短窗口；外部通知不能拖慢 Server shutdown。
        for q, name in (
            (self._publisher_queue, "publisher"),
            (self._webhook_queue, "webhook"),
        ):
            try:
                await asyncio.wait_for(q.join(), timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "[scheduler] {} 通知队列关停前未完全发送 pending={}",
                    name,
                    q.qsize(),
                )

        for task in (self._publisher_task, self._webhook_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[scheduler] 通知 worker 关闭异常（忽略）：{}", exc)
        self._publisher_task = None
        self._webhook_task = None

    def _enqueue_publisher_event(self, event: Dict[str, Any]) -> None:
        try:
            self._publisher_queue.put_nowait(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] 入队 publisher 终态通知失败 event={} err={}",
                event.get("event"),
                exc,
            )

    def _enqueue_webhook_event(
        self,
        submission: Optional[Submission],
        event: Dict[str, Any],
    ) -> None:
        callback_url = getattr(submission, "callback_url", None) if submission else None
        if not callback_url:
            return
        try:
            self._webhook_queue.put_nowait((str(callback_url), event))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] 入队 webhook 终态通知失败 submission={} event={} err={}",
                getattr(submission, "id", None),
                event.get("event"),
                exc,
            )

    async def _publisher_worker(self) -> None:
        while True:
            event = await self._publisher_queue.get()
            try:
                await self._publisher.publish_terminal(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[scheduler] publisher 终态通知异常（吞）event={} submission={} err={}",
                    event.get("event"),
                    event.get("submissionId"),
                    exc,
                )
            finally:
                self._publisher_queue.task_done()

    async def _webhook_worker(self) -> None:
        while True:
            callback_url, event = await self._webhook_queue.get()
            try:
                webhook = WebhookPublisher(url=callback_url)
                await webhook.publish_terminal(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[scheduler] webhook 终态通知异常（吞）url={} event={} submission={} err={}",
                    callback_url,
                    event.get("event"),
                    event.get("submissionId"),
                    exc,
                )
            finally:
                self._webhook_queue.task_done()

    async def _reload_queues_from_db(self) -> None:
        """Server 重启时从 DB 把所有 state=queued 的 item 捞回内存 FIFO。

        顺序用 enqueued_at 升序，等价于"先到先排"；同一 submission 内的
        原始下标通过 enqueued_at 精度（微秒级）天然保序，实在担心可以再加
        一个 seq 字段。
        """
        async with self._session_factory() as session:
            res = await session.execute(
                select(SubmissionItem)
                .where(SubmissionItem.state == "queued")
                .order_by(SubmissionItem.enqueued_at.asc())
            )
            items = list(res.scalars().all())
        for it in items:
            if it.platform in self._queues:
                self._queues[it.platform].append(it.id)
        if items:
            logger.info("[scheduler] reloaded {} queued items from DB", len(items))

    async def _recover_running_from_db(self) -> None:
        """Server 重启恢复：对 DB 里仍 ``running`` 的 item 做对账，重建「设备占用 + track +
        下行路由」，或收口已终态的脏数据。

        背景：设备锁、``self._runs``、run→agent 路由都是进程内内存，Server 重启即清零；
        而 ``_reload_queues_from_db`` 只捞 ``queued``，不管 ``running``。若不恢复，重启后
        调度器会以为这些设备空闲，把后续 queued item 误派到「其实正被旧 Run 占用」的设备
        上，被 Agent 的 is_busy 守卫弹回 → 后续队列被一串「device busy」误判失败。

        对每条 running item 按其关联 Run 的真实状态分两类处理：

        1) Run 已终态（success/failed/stopped 且 finished_at 非空），但 item 还停在
           running —— 这是「崩在 ``_finalize_run`` 与 ``on_run_done`` 之间」的半提交脏数据。
           这条 case 实际已结束，**直接按 Run 终态把 item 收尸**（落终态 + 生成报告 + 收口
           批次），**不**重新上锁/建 track、**也不重跑**（已死的 case 无需再走 retry 等更深
           逻辑；走 retry 反而会无锁重派、把设备误判空闲，引发队列连锁失败）。

        2) Run 仍非终态（pending/running）—— 真正还在跑：
           - 设备重新上锁（holder=``sched-<item_id>``，与正常派发同一约定，带 TTL）；
           - 重建 ``_runs`` track，``started_at_mono`` 按 ``item.started_at`` 还原已跑时长，
             不让 1h item TTL 因重启被刷新；
           - 重建 run→agent 下行路由（``bind_run`` 到 Run 启动时的 agent_id），使重启后
             cancel / 超时的 ``stop_run`` 仍能投到 Agent；
           - 旧 Run 跑完回 ``run_done`` 时，``on_run_done`` 按既有逻辑解锁、收口、推进队列；
           - 万一旧 Run 再也不回（极端：Agent 同期也挂了），锁 TTL 到点自动释放、设备不会
             被永久占用，残留 running 由人工 / 其它兜底处理（本最小修不自动判死）。
        """
        # 先在一个 session 内分类 + 就地收口「Run 已终态」的脏数据；把「仍在跑」的需要
        # 上锁/建 track 的信息收集出来，session 外再做锁与路由（锁/hub 非 DB）。
        to_recover: List[Tuple[str, str, str, str, str, Optional[str], Optional[datetime]]] = []
        reconciled = 0
        async with self._session_factory() as session:
            res = await session.execute(
                select(SubmissionItem).where(SubmissionItem.state == "running")
            )
            items = list(res.scalars().all())
            for it in items:
                run_id = it.run_id
                if not run_id:
                    continue
                run = await session.get(Run, run_id)
                run_terminal = (
                    run is not None
                    and run.finished_at is not None
                    and run.status in ("success", "failed", "stopped")
                )
                if run_terminal:
                    # 半提交脏数据（崩在 _finalize_run 与 on_run_done 之间）：这条 Run 已经
                    # 终态、case 实际已结束。直接按 Run 终态把 item 收尸即可——**不重新上锁、
                    # 不建 track、也不重跑**（已死的 case 无需再走 retry 等更深逻辑）。这样既清掉
                    # 幽灵 item、让批次能收口，又不会因「无锁重派」把设备误判空闲、引发队列连锁
                    # 失败（不走 on_run_done 的 retry 分支正是为了避免这点）。
                    if run.status == "success":
                        it.state = "success"
                        it.status_reason = it.status_reason or "completed"
                    elif run.status == "stopped":
                        it.state = "cancelled"
                        it.status_reason = it.status_reason or "cancelled_by_request"
                    else:
                        it.state = "failed"
                        it.status_reason = it.status_reason or "executor_error"
                    it.finished_at = run.finished_at or datetime.now(timezone.utc)
                    await session.commit()
                    try:
                        await self._finalize_and_publish(session, it, run=run)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[scheduler] 重启对账收口脏数据失败（吞）item={} err={}",
                            it.id, exc,
                        )
                    reconciled += 1
                    continue
                if not it.device_serial:
                    continue
                to_recover.append(
                    (
                        it.device_serial,
                        run_id,
                        it.id,
                        it.submission_id,
                        it.platform,
                        run.agent_id if run is not None else None,
                        it.started_at,
                    )
                )

        if reconciled:
            logger.info(
                "[scheduler] 重启对账：{} 条 item 关联 Run 已终态，直接收尸收口（不占设备/不重跑）",
                reconciled,
            )

        recovered = 0
        for serial, run_id, item_id, submission_id, platform, agent_id, started_at in to_recover:
            try:
                info = await self._lock_store.acquire(
                    serial,
                    holder=f"sched-{item_id}",
                    holder_type="auto",
                    ttl_seconds=DEFAULT_ITEM_TTL_SEC + 60,
                    meta={
                        "submission_id": submission_id,
                        "item_id": item_id,
                    },
                )
            except LockConflict:
                logger.warning(
                    "[scheduler] 恢复 running 设备占用冲突，跳过 serial={} item={}",
                    serial, item_id,
                )
                continue
            # 恢复下行路由：bind 到 Run 启动时的 agent_id（Agent 在线场景下同进程重连
            # agent_id 不变 → stop_run 可达；agent 真没了则 send_to_run 返回 False，无害）。
            if agent_id:
                await self._hub.bind_run(run_id, agent_id, serial=serial)
            # 还原已跑时长，保持 1h item TTL 的绝对截止不被重启刷新。
            started_mono = time.monotonic()
            if started_at is not None:
                try:
                    elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
                    if elapsed > 0:
                        started_mono = time.monotonic() - elapsed
                except Exception:  # noqa: BLE001
                    pass
            self._runs[run_id] = _RunTrack(
                item_id=item_id,
                submission_id=submission_id,
                platform=platform,
                serial=serial,
                lock_token=info.token,
                started_at_mono=started_mono,
            )
            recovered += 1
        if recovered:
            logger.info(
                "[scheduler] 重启恢复 {} 条 running 的设备占用 + track（防误派/防误判失败）",
                recovered,
            )

    # ------------------------------------------------------------------
    # 准入：submit
    # ------------------------------------------------------------------
    async def submit(
        self,
        raw_body: Any,
        *,
        origin: str = "internal",
        public_base_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """落库 + 入队。抛 :class:`AdmissionError` 则整批拒绝，未写库。

        ``raw_body`` 支持两种格式（详见 :func:`parse_and_validate`）：

        - 老：``[{}, {}]``
        - 新：``{"submissionName": "...", "items": [{}, {}]}``
        """
        function_map_context_max_chars = int(self._settings.function_map_context_max_chars or 0)
        submission_name, callback_url, requested_retry_max, drafts = parse_and_validate(
            raw_body,
            function_map_context_max_chars=function_map_context_max_chars,
        )
        function_map_context = parse_function_map_context(
            raw_body,
            max_chars=function_map_context_max_chars,
        )
        effective_retry_max = resolve_effective_retry_max(
            env_retry_enabled=bool(self._settings.run_retry_enabled),
            env_retry_max=int(self._settings.run_retry_max or 0),
            payload_retry_max=requested_retry_max,
        )

        # "每个端必须至少有一台 online 设备"才准入；这里不要求 ready，以避免
        # 一台临时锁屏就整批打回（排队等就行）。
        online_platforms = await self._online_platforms()
        for i, d in enumerate(drafts):
            if d.platform not in online_platforms:
                raise AdmissionError(
                    "no_device_on_platform",
                    f"平台 {d.platform} 当前没有任何 online 设备，本批无法受理",
                    index=i,
                )

        # 别名严格校验：任何一条 item 的 ``device_alias_pool`` 非空时，**池里
        # 每一个别名都要**：
        #   1. 命中 ``device_aliases`` 表（否则整批 400 ``unknown_device_alias``）
        #   2. 反查到的 serial 若已在 ``devices`` 表里有 platform 记录，必须与
        #      item.platform 一致（否则整批 400 ``device_alias_platform_mismatch``）
        # 池为 None / 空的 item 维持"池子里任挑"不受影响。
        # "先绑后现"容忍：别名指向的 serial 暂未上线（``devices`` 表无记录）时
        # platform 未知，不做 mismatch 判定，放过；等 serial 真上线后走自然分流。
        # 把池展平成 (alias, platform, draft_index) 三元组方便定位首个出错下标。
        pool_checks: List[Tuple[str, str, int]] = []
        for i, d in enumerate(drafts):
            for alias in (d.device_alias_pool or []):
                pool_checks.append((alias, d.platform, i))
        if pool_checks:
            from ..aliases import (
                AliasPlatformMismatchError,
                UnknownAliasError,
                validate_aliases,
            )
            async with self._session_factory() as session:
                try:
                    await validate_aliases(
                        session,
                        ((alias, platform) for alias, platform, _ in pool_checks),
                    )
                except UnknownAliasError as exc:
                    first_bad_index = next(
                        (i for alias, _, i in pool_checks if alias in str(exc)),
                        pool_checks[0][2],
                    )
                    raise AdmissionError(
                        "unknown_device_alias",
                        str(exc),
                        index=first_bad_index,
                    ) from exc
                except AliasPlatformMismatchError as exc:
                    first_bad_index = next(
                        (i for alias, _, i in pool_checks if alias in str(exc)),
                        pool_checks[0][2],
                    )
                    raise AdmissionError(
                        "device_alias_platform_mismatch",
                        str(exc),
                        index=first_bad_index,
                    ) from exc

        # 落库
        now = datetime.now(timezone.utc)
        from datetime import timedelta
        expire_at = now + timedelta(seconds=DEFAULT_SUBMISSION_TTL_SEC)

        # raw_body 落盘：list（老）保持原样；dict（新 wrapper）浅拷贝后
        # 额外记录 Server 自己观测到的公网根地址，供异步终态补全报告 URL。
        if isinstance(raw_body, dict):
            raw_body_to_store: Any = dict(raw_body)
            # 保留字段只允许 Server 从真实请求写入，不信任调用方同名字段。
            raw_body_to_store.pop(_PUBLIC_BASE_URL_KEY, None)
            normalized_base_url = str(public_base_url or "").strip().rstrip("/")
            if normalized_base_url:
                raw_body_to_store[_PUBLIC_BASE_URL_KEY] = normalized_base_url
        elif isinstance(raw_body, list):
            raw_body_to_store = raw_body
        else:
            raw_body_to_store = []

        sub = Submission(
            origin=origin,
            submission_name=submission_name,
            state="accepted",
            raw_body=raw_body_to_store,
            accepted_at=now,
            expire_at=expire_at,
            callback_url=callback_url,
            function_map_context=function_map_context or None,
            requested_retry_max=requested_retry_max,
            effective_retry_max=effective_retry_max,
        )
        items: List[SubmissionItem] = []
        for d in drafts:
            items.append(
                SubmissionItem(
                    submission_id="",  # 下面 session 里 flush 之后补
                    case_id=d.case_id,
                    case_name=(d.case_name or d.case_id),
                    platform=d.platform,
                    run_content=d.run_content,
                    device_alias_pool=list(d.device_alias_pool) if d.device_alias_pool else None,
                    cache_mode=d.cache_mode,
                    function_map_context=d.function_map_context or None,
                    requested_retry_max=requested_retry_max,
                    effective_retry_max=effective_retry_max,
                    state="queued",
                    enqueued_at=now,
                )
            )

        async with self._session_factory() as session:
            session.add(sub)
            await session.flush()  # 拿到 sub.id
            for it in items:
                it.submission_id = sub.id
                session.add(it)
            await session.commit()
            for it in items:
                await session.refresh(it)
            await session.refresh(sub)

        for it in items:
            self._queues[it.platform].append(it.id)

        logger.info(
            "[scheduler] 受理 submission={} items={} origin={}",
            sub.id, len(items), origin,
        )
        self.kick()

        return {
            "submissionId": sub.id,
            "submissionName": sub.submission_name or sub.id,
            "requestedRetryMax": requested_retry_max,
            "effectiveRetryMax": effective_retry_max,
            "acceptedAt": sub.accepted_at.isoformat(),
            "expireAt": sub.expire_at.isoformat(),
            "items": [
                {
                    "itemId": it.id,
                    "caseId": it.case_id,
                    "caseName": it.case_name or it.case_id,
                    "platform": it.platform,
                    "deviceAliasPool": list(it.device_alias_pool or []) or None,
                    "state": it.state,
                    "requestedCacheMode": it.cache_mode or "off",
                    "retryMax": it.effective_retry_max or 0,
                    "attempts": it.attempts or 0,
                }
                for it in items
            ],
        }

    async def _online_platforms(self) -> set[str]:
        """有哪些**对外平台**存在 online 设备。准入期严格按 online 判定。

        必须折算成对外平台再比：设备表里存的是内部通道（iOS 虚拟机记
        ``ios_sim``），而提交里写的是 ``ios``。直接拿原始值比，会出现「设备明明
        在线，提交却被拒收，说这个平台一台设备都没有」。
        """
        async with self._session_factory() as session:
            res = await session.execute(
                select(Device.platform).where(Device.status == "online").distinct()
            )
            return {P.platform_family(str(r)) for r in res.scalars().all()}

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    async def _drain_loop(self) -> None:
        while self._running:
            try:
                await asyncio.wait_for(self._kick.wait(), timeout=SCHEDULER_TICK_SEC)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()
            try:
                await self._drain_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("[scheduler] drain_once 异常: {}", exc)

    async def _drain_once(self) -> None:
        """对每个平台队列做一趟派发。

        语义就一句话：**一条 item 只在『它要的设备（指定池 / 全平台池）当前都被
        占用』时才继续排队**；只要还能给它找到一台可用设备就立刻派出去，一条派不
        出去绝不阻塞它后面的 item。这修掉了 ``device_alias_pool`` 粒度下的队头阻塞。

        单趟扫描：先冻结一份「本轮开始时已空闲」的设备快照，每条 item
        本轮**最多试一次**。能派的派出（移出队列），派不出去的
        ——无论是『设备忙』还是『已选到设备但发 Agent 失败回滚』——一律保持排队、
        等下一次 tick/kick 重试，本轮不再重抓。理由：

        - ``on_run_done`` / readiness 变化可以与 drain 并发发生。快照让本轮看不到
          扫描途中才释放或才变 ready 的设备；这些设备由已有 ``kick`` 触发的
          下一轮从队首重新分配，避免扫描指针已越过早到 item 后被队尾拿走；
        - 而对『发 Agent 失败』那条，本轮重抓只会重复建 ``dispatch_failed`` 的失败
          Run、重复给 Agent 发，纯有害。等下一次 tick 重试才对。

        整段短路：item 的指定池必然是该平台设备的子集，该平台一台可用设备都没有
        时池/非池的 item 全都派不出去，直接跳过本平台、省掉逐条试探（设备稍后变
        ready 会重新 kick，不会漏派）。
        """
        for platform in ALLOWED_PLATFORMS:
            if not self._queues[platform]:
                continue
            available_serials = await self._available_device_serials(platform)
            if not available_serials:
                continue
            consumed: set[str] = set()
            # 快照遍历：派发过程有 await，并发的 submit/cancel/timeout 可能动 queue，
            # 我们只按本趟结果记下「已消费」的 id，循环结束后再按它从 live 列表剔除。
            for item_id in list(self._queues[platform]):
                result = await self._try_dispatch(
                    platform,
                    item_id,
                    available_serials=available_serials,
                )
                if result is True or result is None:
                    # True=已派发；None=已不是 queued（取消/超时）——都移出队列
                    consumed.add(item_id)
                # False=本轮没派成（设备忙 / 发 Agent 失败）：保持排队，不重抓
                if not available_serials:
                    break
            if consumed:
                # 读当前 live 列表（已含并发期间新入队的 item、也已反映并发取消/超时
                # 的删改），过滤掉 consumed 后整体替换。其间无 await，对 asyncio 原子。
                self._queues[platform] = [
                    i for i in self._queues[platform] if i not in consumed
                ]

    async def _try_dispatch(
        self,
        platform: str,
        item_id: str,
        *,
        available_serials: Optional[set[str]] = None,
    ) -> Optional[bool]:
        """尝试派发单条 item。

        返回：
        - ``True`` = 成功派发，item 已 running
        - ``False`` = 本轮没派成，保持 queued、等下一次 tick 重试。两种来源：
          ① 设备暂时不可用（没挑到 / 抢锁瞬间被抢）；② 已选到设备并建了 Run，
          但 ``dispatch`` 给 Agent 发失败，已回滚 item 回 queued + 把该 Run 落
          ``dispatch_failed``。两者对调度器都是「这条这轮先放着」，故合并为 False。
        - ``None``  = 这条 item 已经不是 queued（被取消/超时），从队列里剔除
        """
        async with self._session_factory() as session:
            item = await session.get(SubmissionItem, item_id)
            if item is None:
                return None
            if item.state != "queued":
                return None
            submission = await session.get(Submission, item.submission_id)
            batch_function_map_context = (
                str(submission.function_map_context or "")
                if submission is not None
                else ""
            )
            function_map_context = merge_function_map_context(
                batch_function_map_context,
                str(item.function_map_context or ""),
            )

            # 1) 找候选设备：platform 匹配 + online + ready + 无锁
            candidate = await self._pick_device(
                session,
                item,
                available_serials=available_serials,
            )
            if candidate is None:
                return False
            serial, agent_id = candidate

            # 2) 抢锁（auto 类型）。TTL 设成 item 超时 + 一点余量，TTL 天然兜底。
            lock_ttl = DEFAULT_ITEM_TTL_SEC + 60
            try:
                info = await self._lock_store.acquire(
                    serial,
                    holder=f"sched-{item.id}",
                    holder_type="auto",
                    ttl_seconds=lock_ttl,
                    meta={
                        "submission_id": item.submission_id,
                        "item_id": item.id,
                        "case_id": item.case_id,
                    },
                )
            except LockConflict:
                # 极罕见：上面刚看着没锁，下一步就被别人抢了。放回下一轮再说。
                return False

            # 3) 落 Run（沿用既有表结构 & agent 协议不变）
            run = Run(
                device_serial=serial,
                agent_id=agent_id,
                case_id=None,
                goal=item.run_content,
                function_map_context=function_map_context or None,
                status="pending",
                requested_cache_mode=item.cache_mode,
                effective_cache_mode=resolve_effective_cache_mode(
                    env_cache_enabled=bool(self._settings.trajectory_cache_enabled),
                    requested_cache_mode=item.cache_mode,
                ),
                requested_retry_max=item.requested_retry_max,
                effective_retry_max=item.effective_retry_max or 0,
                attempts=1,
                last_attempt=1,
            )
            session.add(run)

            item.state = "running"
            item.run_id = ""  # 先占位，提交后再补
            item.device_serial = serial
            item.attempts = 1
            item.started_at = datetime.now(timezone.utc)
            await session.flush()
            item.run_id = run.id
            if run.effective_retry_max:
                session.add(
                    RunLog(
                        run_id=run.id,
                        attempt=1,
                        level=1,
                        title="重跑",
                        content=(
                            "━━ attempt 1/"
                            f"{total_attempts_for_retry_max(run.effective_retry_max)} 开始 ━━"
                        ),
                    )
                )
            await session.commit()
            await session.refresh(run)
            await session.refresh(item)

        self._runs[run.id] = _RunTrack(
            item_id=item.id,
            submission_id=item.submission_id,
            platform=platform,
            serial=serial,
            lock_token=info.token,
            started_at_mono=time.monotonic(),
        )

        # 4) 派发 Run。agent_brain / server_brain 都从这里走，保证 API 与
        # scheduler 的执行入口一致；出错回滚状态 + 释放锁。
        await self._dispatch_service.wait_until_not_running(run.id)
        result = await self._dispatch_service.dispatch(
            run_id=run.id,
            serial=serial,
            agent_id=agent_id,
            goal=item.run_content,
            function_map_context=function_map_context or None,
            engine="vlm",
            dispatch_source="scheduler",
            platform=platform,
            attempt=1,
        )
        ok = bool(result.get("dispatched"))
        if not ok:
            logger.warning(
                "[scheduler] dispatch 失败，回滚 item={} run={} mode={}",
                item.id, run.id,
                result.get("execution_mode"),
            )
            await self._hub.unbind_run(run.id)
            try:
                await self._lock_store.release(serial, info.token, force=True)
            except Exception:  # noqa: BLE001
                pass
            self._runs.pop(run.id, None)
            async with self._session_factory() as session:
                it2 = await session.get(SubmissionItem, item.id)
                if it2 is not None:
                    it2.state = "queued"
                    it2.run_id = None
                    it2.device_serial = None
                    it2.started_at = None
                run2 = await session.get(Run, run.id)
                if run2 is not None:
                    run2.status = "failed"
                    run2.reason = "dispatch_failed"
                    run2.execution_mode = str(result.get("execution_mode") or "agent_brain")
                    run2.dispatch_source = "scheduler"
                    run2.agent_id_at_start = agent_id
                    run2.finished_at = datetime.now(timezone.utc)
                await session.commit()
            return False

        execution_mode = str(result.get("execution_mode") or "agent_brain")
        # Distributed Agent Brain：dispatch 恒走 Agent 本地执行，回填执行快照字段。
        async with self._session_factory() as session:
            run2 = await session.get(Run, run.id)
            if run2 is not None:
                run2.execution_mode = execution_mode
                run2.dispatch_source = "scheduler"
                run2.agent_id_at_start = agent_id
                await session.commit()

        logger.info(
            "[scheduler] dispatch submission={} item={} platform={} serial={} run={} mode={}",
            item.submission_id, item.id, platform, serial, run.id, execution_mode,
        )
        return True

    async def _pick_device(
        self,
        session: AsyncSession,
        item: SubmissionItem,
        *,
        available_serials: Optional[set[str]] = None,
    ) -> Optional[Tuple[str, str]]:
        """选一台 (serial, agent_id) 给这条 item 用；找不到返回 None。

        规则：platform 一致 + status=online + readiness.ready=True + 当前没被锁。

        ``item.device_alias_pool`` 语义：

        - ``None`` / 空 list → 全平台池任挑（候选 = 该端所有 online 设备）
        - 长度 1（如 ["A1"]）→ 锁单台（候选 = 1 台）
        - 长度 N（如 ["A1","B1"]）→ 子集池：候选 = 池中能反查到 serial 的那 N 台。
          **每轮开始时才挑哪台**——哪台先 ready 就进入本轮快照，自然形成
          "快机多跑、慢机少跑、坏机不跑"的负载分担。

        ``available_serials`` 是 ``_drain_once`` 在本轮开始时冻结的可用集合。
        选中或发现快照设备已变为不可用时都会从集合移除，不让它在同一轮
        稍后重新可用时被更靠后的 item 拿走。传 ``None`` 仅保留给直接调用方的
        旧式「实时挑选」语义；正常 drain 路径始终传快照。

        准入阶段 :meth:`submit` 已经把池里别名都校验过；真走到"别名表里有、
        可是对应 serial 当下没 online / 没 ready"是合法临时态——返回 None 等下
        一轮 tick 重试即可。
        """
        if available_serials is not None and not available_serials:
            return None

        pool = list(item.device_alias_pool or [])
        if pool:
            # 子集池：把池里所有 alias 反查 serial，serial.in_(...) 一次查所有候选。
            from ..aliases import get_serial_by_alias
            pool_serials: List[str] = []
            for alias in pool:
                a = (alias or "").strip()
                if not a:
                    continue
                serial = await get_serial_by_alias(session, a)
                if serial:
                    pool_serials.append(serial)
            if not pool_serials:
                # 池里别名全被运维中途删了或还没绑 serial：等兜底超时
                return None
            if available_serials is not None:
                pool_serials = [s for s in pool_serials if s in available_serials]
                if not pool_serials:
                    return None
            res = await session.execute(
                select(Device).where(
                    Device.serial.in_(pool_serials),
                    Device.platform.in_(device_platforms_for(item.platform)),
                    Device.status == "online",
                )
            )
        else:
            query = select(Device).where(
                Device.platform.in_(device_platforms_for(item.platform)),
                Device.status == "online",
            )
            if available_serials is not None:
                query = query.where(Device.serial.in_(available_serials))
            res = await session.execute(query)
        candidates: List[Device] = list(res.scalars().all())

        for dev in candidates:
            # 快照创建后可能有手动锁 / readiness / Agent 变化。实时复核
            # 失败就把该 serial 从本轮剔除；即使它稍后又恢复，也等下一轮。
            extra = self._hub.get_device_extra(dev.serial)
            readiness = extra.get("readiness") or {}
            # readiness 未上报的设备视作"不确定"——v1 策略：不挑它，等 probe
            # 先盖章。这与第 1 梯队的约定一致（readiness_enabled 默认开）。
            if not readiness.get("ready"):
                if available_serials is not None:
                    available_serials.discard(dev.serial)
                continue
            if self._lock_store.peek(dev.serial) is not None:
                if available_serials is not None:
                    available_serials.discard(dev.serial)
                continue
            agent_id = self._hub.agent_id_for_serial(dev.serial)
            if agent_id is None:
                if available_serials is not None:
                    available_serials.discard(dev.serial)
                continue
            if available_serials is not None:
                # 本轮的设备名额在尝试抢锁前就消费；后续抢锁 / 发 Agent
                # 失败也不交给队尾重试，统一留到下一轮。
                available_serials.discard(dev.serial)
            return dev.serial, agent_id
        return None

    async def _available_device_serials(self, platform: str) -> set[str]:
        """冻结该平台本轮可使用的设备 serial 快照。

        本轮只能消费这个集合里的设备。扫描途中新释放 / 新 ready 的设备
        不动态加入，由变化事件的 ``kick`` 在下一轮从队首重新分配。
        """
        async with self._session_factory() as session:
            res = await session.execute(
                select(Device.serial).where(
                    Device.platform.in_(device_platforms_for(platform)),
                    Device.status == "online",
                )
            )
            serials = [str(s) for s in res.scalars().all()]
        available: set[str] = set()
        for serial in serials:
            extra = self._hub.get_device_extra(serial)
            if not (extra.get("readiness") or {}).get("ready"):
                continue
            if self._lock_store.peek(serial) is not None:
                continue
            if self._hub.agent_id_for_serial(serial) is None:
                continue
            available.add(serial)
        return available

    async def _has_available_device(self, platform: str) -> bool:
        """兼容旧调用：该平台快照里是否存在至少一台可用设备。"""

        return bool(await self._available_device_serials(platform))

    # ------------------------------------------------------------------
    # 终态统一广播路径（给 on_run_done / cancel / submission_timeout 三处复用）
    # ------------------------------------------------------------------
    _TERMINAL_ITEM_STATES = ("success", "failed", "cancelled")

    async def _finalize_and_publish(
        self,
        session: AsyncSession,
        item: SubmissionItem,
        *,
        submission: Optional[Submission] = None,
        run: Optional[Run] = None,
    ) -> None:
        """item 已在同一 session 内落成终态之后调用。

        会做三件事：
          1. 若 ``item.run_id`` 存在则同步生成 HTML 报告（失败 → reportUrl=None）
          2. 组 event dict 并调 publisher.publish_terminal（item 级）
          3. 检查 submission 是否所有 item 都终态，是则收口：
             - submission.state accepted → done（cancelled / expired 保留不动）
             - 补 finished_at
             - 生成批次汇总 HTML + 广播一条 submission.terminal 事件

        所有副作用异常都吞掉，绝不回滚 item 状态。
        """
        report_url: Optional[str] = None
        try:
            if item.run_id:
                report_url = await build_item_report_html(session, item, run=run)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] 生成 HTML 报告失败 submission={} item={} err={}",
                item.submission_id, item.id, exc,
            )

        try:
            sub = submission
            if sub is None:
                sub = await session.get(Submission, item.submission_id)
            public_base_url = ""
            if sub is not None and isinstance(sub.raw_body, dict):
                public_base_url = str(sub.raw_body.get(_PUBLIC_BASE_URL_KEY) or "")
            device_alias: Optional[str] = None
            if item.device_serial:
                try:
                    alias_row = await session.get(DeviceAlias, item.device_serial)
                    if alias_row is not None:
                        device_alias = alias_row.alias or None
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[scheduler] 读取设备别名失败，按 null 广播 "
                        "submission={} item={} serial={} err={}",
                        item.submission_id,
                        item.id,
                        item.device_serial,
                        exc,
                    )
            event = build_terminal_event(
                item=item,
                submission=sub,
                run=run,
                device_alias=device_alias,
                report_url=absolute_report_url(public_base_url, report_url),
            )
            self._enqueue_publisher_event(event)
            self._enqueue_webhook_event(sub, event)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] 终态通知入队失败（吞异常）submission={} item={} err={}",
                item.submission_id, item.id, exc,
            )

        # 收口检查：拉本批所有 item，如果全部终态就生成汇总 + 广播 submission.terminal
        try:
            await self._maybe_finalize_submission(session, item.submission_id, sub)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] submission 收口失败（吞异常）submission={} err={}",
                item.submission_id, exc,
            )

    async def _maybe_finalize_submission(
        self,
        session: AsyncSession,
        submission_id: str,
        submission: Optional[Submission] = None,
    ) -> None:
        """若 submission 所有 item 都终态，则生成汇总报告 + 广播 submission.terminal。

        幂等保证：只在"本次调用让 submission 第一次进入终态"时广播。判定方式
        = submission.finished_at 之前没设过；commit 之后即使有并发也不会重发。
        cancelled / expired 这两种 state 由各自路径自己设过 finished_at，进到
        这里只会触发一次"汇总报告补刷 + 广播"，不会改 state 标签。
        """
        sub = submission
        if sub is None:
            sub = await session.get(Submission, submission_id)
        if sub is None:
            return

        res = await session.execute(
            select(SubmissionItem)
            .where(SubmissionItem.submission_id == submission_id)
            .order_by(SubmissionItem.enqueued_at.asc())
        )
        items = list(res.scalars().all())
        if not items:
            return

        if any(it.state not in self._TERMINAL_ITEM_STATES for it in items):
            return  # 还有 queued / running，等下一次

        # 进程内去重：cancel_submission 这种"一次把 N 条 queued 全打 cancelled"
        # 的路径会让本方法被调用 N 次，每次都看到"全部终态"。我们只在第一次
        # 真正跑汇总 + 广播，后续直接跳过。
        if submission_id in self._finalized_submissions:
            return
        self._finalized_submissions.add(submission_id)

        # accepted → done；cancelled / expired 已经由各自路径设过 state 和
        # finished_at，保留语义不动。但 finished_at 仍要兜底（防止 accepted
        # 但 finished_at 漏设的情况）。
        if sub.state == "accepted":
            sub.state = "done"
        if sub.finished_at is None:
            sub.finished_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(sub)

        summary_url: Optional[str] = None
        try:
            summary_url = await build_submission_summary_html(session, sub, items=items)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] 汇总 HTML 生成失败 submission={} err={}",
                submission_id, exc,
            )

        try:
            event = build_submission_terminal_event(
                submission=sub,
                items=items,
                summary_report_url=absolute_report_url(
                    str(sub.raw_body.get(_PUBLIC_BASE_URL_KEY) or "")
                    if isinstance(sub.raw_body, dict)
                    else "",
                    summary_url,
                ),
            )
            self._enqueue_publisher_event(event)
            self._enqueue_webhook_event(sub, event)
            logger.info(
                "[scheduler] submission 终态收口 submission={} state={} items={} summary={}",
                submission_id, sub.state, len(items), summary_url or "<failed>",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[scheduler] submission.terminal 通知入队失败 submission={} err={}",
                submission_id, exc,
            )

    # ------------------------------------------------------------------
    # Run 终态回落
    # ------------------------------------------------------------------
    @staticmethod
    def _run_result_is_success(result: str) -> bool:
        return result in ("finished", "pass")

    @staticmethod
    def _run_result_is_cancelled(result: str) -> bool:
        return result == "cancelled"

    @staticmethod
    def _attempt_from_done_msg(
        msg: Dict[str, Any],
        *,
        run: Optional[Run],
        item: Optional[SubmissionItem],
    ) -> int:
        for raw in (
            msg.get("attempt"),
            getattr(run, "last_attempt", None),
            getattr(item, "attempts", None),
            getattr(run, "attempts", None),
        ):
            try:
                if raw is not None:
                    return max(1, int(raw))
            except Exception:  # noqa: BLE001
                continue
        return 1

    async def _emit_retry_log(
        self,
        *,
        run_id: str,
        serial: Optional[str],
        attempt: int,
        level: int,
        title: str,
        content: str,
    ) -> None:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            session.add(
                RunLog(
                    run_id=run_id,
                    attempt=max(1, int(attempt or 1)),
                    level=level,
                    title=title[:255],
                    content=content,
                    ts=now,
                )
            )
            await session.commit()
        if serial:
            await self._hub.broadcast_to_serial(
                serial,
                {
                    "type": P.MSG_LOG,
                    "run_id": run_id,
                    "serial": serial,
                    "attempt": max(1, int(attempt or 1)),
                    "level": level,
                    "step": None,
                    "ts": now.timestamp() * 1000,
                    "title": title,
                    "content": content,
                },
            )

    async def _clear_retry_cache(
        self,
        *,
        run_id: str,
        serial: Optional[str],
        attempt: int,
        cache_mode: str,
    ) -> None:
        mode = str(cache_mode or "off").lower()
        if not bool(self._settings.run_retry_clear_cache) or mode == "off":
            return
        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=attempt,
            level=1,
            title="重跑准备",
            content=f"删除当前 mode cache: {mode}",
        )
        try:
            if mode == "v1":
                await delete_trajectory_cache_v1_for_run(self._session_factory, run_id)
            elif mode == "v2":
                await delete_trajectory_cache_v2_for_run(self._session_factory, run_id)
            elif mode == "v3":
                await delete_trajectory_cache_v3_for_run(self._session_factory, run_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[scheduler] retry 清缓存失败 run_id={} mode={}: {}", run_id, mode, exc)

    async def _finalize_retry_failure(
        self,
        *,
        run_id: str,
        item_id: str,
        track: _RunTrack,
        status_reason: str,
        message: str,
        item_state: str = "failed",
        run_status: str = "failed",
    ) -> None:
        async with self._session_factory() as session:
            item = await session.get(SubmissionItem, item_id)
            run_obj = await session.get(Run, run_id)
            if item is None:
                return
            item.state = item_state
            item.status_reason = status_reason
            item.finished_at = datetime.now(timezone.utc)
            if run_obj is not None:
                run_obj.status = run_status
                run_obj.reason = message
                run_obj.finished_at = datetime.now(timezone.utc)
            await session.commit()
            await self._finalize_and_publish(session, item, run=run_obj)

        await self._release_track_lock(track)
        self.kick()

    async def _release_track_lock(self, track: _RunTrack) -> None:
        try:
            if track.lock_token:
                await self._lock_store.release(track.serial, track.lock_token, force=True)
            else:
                existing = self._lock_store.peek(track.serial)
                if existing is not None and existing.holder == f"sched-{track.item_id}":
                    await self._lock_store.release(track.serial, existing.token, force=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[scheduler] 释放锁失败 serial={} err={}", track.serial, exc)

    async def _start_retry_attempt(
        self,
        *,
        run_id: str,
        item: SubmissionItem,
        track: _RunTrack,
        failed_attempt: int,
        raw_message: str,
    ) -> bool:
        retry_max = int(item.effective_retry_max or 0)
        total = total_attempts_for_retry_max(retry_max)
        next_attempt = failed_attempt + 1
        serial = track.serial or item.device_serial
        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            level=2,
            title="重跑",
            content=f"━━ attempt {failed_attempt}/{total} FAILED ━━",
        )
        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            level=2,
            title="失败原因",
            content=raw_message or "unknown failure",
        )
        cache_mode = "off"
        async with self._session_factory() as session:
            run_obj = await session.get(Run, run_id)
            if run_obj is not None:
                cache_mode = str(run_obj.effective_cache_mode or "off")
        await self._clear_retry_cache(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            cache_mode=cache_mode,
        )

        cooldown = float(self._settings.run_retry_cooldown_sec or 0)
        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            level=1,
            title="重跑准备",
            content=f"将重新执行原始 goal，冷却 {cooldown:g}s 后开始下一次",
        )
        if cooldown > 0:
            await asyncio.sleep(cooldown)

        async with self._session_factory() as session:
            item2 = await session.get(SubmissionItem, item.id)
            run2 = await session.get(Run, run_id)
            if item2 is None or run2 is None:
                return False
            if item2.status_reason == "cancelled_by_request" or run2.status == "stopped":
                await session.commit()
                await self._finalize_retry_failure(
                    run_id=run_id,
                    item_id=item.id,
                    track=track,
                    status_reason="cancelled_by_request",
                    message="retry_cancelled_by_request",
                    item_state="cancelled",
                    run_status="stopped",
                )
                return False
            if item2.state != "running":
                return False
            agent_id = self._hub.agent_id_for_serial(serial or "") or run2.agent_id
            if not serial or not agent_id:
                await session.commit()
                await self._finalize_retry_failure(
                    run_id=run_id,
                    item_id=item.id,
                    track=track,
                    status_reason="executor_resource_lost",
                    message="retry_dispatch_no_agent",
                )
                return False
            run2.status = "pending"
            run2.reason = ""
            run2.finished_at = None
            run2.steps = 0
            run2.last_attempt = next_attempt
            run2.attempts = max(int(run2.attempts or 1), next_attempt)
            function_map_context = str(run2.function_map_context or "")
            item2.attempts = max(int(item2.attempts or 0), next_attempt)
            item2.finished_at = None
            session.add(
                RunLog(
                    run_id=run_id,
                    attempt=next_attempt,
                    level=1,
                    title="重跑",
                    content=f"━━ attempt {next_attempt}/{total} 开始 ━━",
                )
            )
            await session.commit()

        self._runs[run_id] = _RunTrack(
            item_id=track.item_id,
            submission_id=track.submission_id,
            platform=track.platform,
            serial=str(serial),
            lock_token=track.lock_token,
            started_at_mono=track.started_at_mono,
        )
        if not await self._dispatch_service.wait_until_not_running(run_id):
            self._runs.pop(run_id, None)
            await self._finalize_retry_failure(
                run_id=run_id,
                item_id=item.id,
                track=track,
                status_reason="executor_resource_lost",
                message="retry_previous_attempt_still_running",
            )
            return False
        result = await self._dispatch_service.dispatch(
            run_id=run_id,
            serial=str(serial),
            agent_id=agent_id,
            goal=item.run_content,
            function_map_context=function_map_context or None,
            engine="vlm",
            dispatch_source="scheduler",
            platform=item.platform,
            attempt=next_attempt,
        )
        if bool(result.get("dispatched")):
            return True

        self._runs.pop(run_id, None)
        await self._finalize_retry_failure(
            run_id=run_id,
            item_id=item.id,
            track=track,
            status_reason="executor_resource_lost",
            message="retry_dispatch_failed",
        )
        return False

    async def _start_api_retry_attempt(
        self,
        *,
        run_id: str,
        failed_attempt: int,
        raw_message: str,
    ) -> bool:
        async with self._session_factory() as session:
            run = await session.get(Run, run_id)
            if run is None:
                return False
            retry_max = int(run.effective_retry_max or 0)
            total = total_attempts_for_retry_max(retry_max)
            serial = run.device_serial
            cache_mode = str(run.effective_cache_mode or "off")
            goal = run.goal
            engine = run.engine or "vlm"
            dispatch_source = run.dispatch_source or "api"
            dev = await session.get(Device, serial)
            platform = str(getattr(dev, "platform", "") or "android")

        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            level=2,
            title="重跑",
            content=f"━━ attempt {failed_attempt}/{total} FAILED ━━",
        )
        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            level=2,
            title="失败原因",
            content=raw_message or "unknown failure",
        )
        await self._clear_retry_cache(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            cache_mode=cache_mode,
        )
        cooldown = float(self._settings.run_retry_cooldown_sec or 0)
        await self._emit_retry_log(
            run_id=run_id,
            serial=serial,
            attempt=failed_attempt,
            level=1,
            title="重跑准备",
            content=f"将重新执行原始 goal，冷却 {cooldown:g}s 后开始下一次",
        )
        if cooldown > 0:
            await asyncio.sleep(cooldown)

        next_attempt = failed_attempt + 1
        function_map_context = ""
        async with self._session_factory() as session:
            run = await session.get(Run, run_id)
            if run is None or run.status == "stopped":
                return False
            agent_id = self._hub.agent_id_for_serial(serial) or run.agent_id
            if not agent_id:
                run.status = "failed"
                run.reason = "retry_dispatch_no_agent"
                run.finished_at = datetime.now(timezone.utc)
                await session.commit()
                await self._release_api_auto_lock(run_id, serial)
                return False
            run.status = "pending"
            run.reason = ""
            run.finished_at = None
            run.steps = 0
            run.last_attempt = next_attempt
            run.attempts = max(int(run.attempts or 1), next_attempt)
            function_map_context = str(run.function_map_context or "")
            session.add(
                RunLog(
                    run_id=run_id,
                    attempt=next_attempt,
                    level=1,
                    title="重跑",
                    content=f"━━ attempt {next_attempt}/{total} 开始 ━━",
                )
            )
            await session.commit()

        if not await self._dispatch_service.wait_until_not_running(run_id):
            async with self._session_factory() as session:
                run = await session.get(Run, run_id)
                if run is not None:
                    run.status = "failed"
                    run.reason = "retry_previous_attempt_still_running"
                    run.finished_at = datetime.now(timezone.utc)
                    await session.commit()
            await self._release_api_auto_lock(run_id, serial)
            return False

        result = await self._dispatch_service.dispatch(
            run_id=run_id,
            serial=serial,
            agent_id=agent_id,
            goal=goal,
            function_map_context=function_map_context or None,
            engine=engine,
            dispatch_source=dispatch_source,
            platform=platform,
            attempt=next_attempt,
        )
        if bool(result.get("dispatched")):
            return True

        async with self._session_factory() as session:
            run = await session.get(Run, run_id)
            if run is not None:
                run.status = "failed"
                run.reason = "retry_dispatch_failed"
                run.finished_at = datetime.now(timezone.utc)
                await session.commit()
        await self._release_api_auto_lock(run_id, serial)
        return False

    async def _release_api_auto_lock(self, run_id: str, serial: str) -> None:
        lock = self._lock_store.peek(serial)
        if lock is not None and lock.holder == run_id and lock.meta.get("auto_acquired"):
            try:
                await self._lock_store.release(serial, lock.token, force=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[scheduler] 释放 api retry 自动锁失败 serial={} err={}", serial, exc)

    async def on_run_done(self, run_id: str, msg: Dict[str, Any]) -> None:
        """Server 侧 agent_ws 在 _finalize_run 之后调进来。

        - 查 item（优先用内存反查，兜底用 DB.run_id 反查）
        - 按 msg.result 映射 item.state / status_reason
        - 释放锁
        - kick 下一轮
        """
        track = self._runs.pop(run_id, None)
        item_id = track.item_id if track else None
        serial = track.serial if track else None
        lock_token = track.lock_token if track else None
        retry_payload: Optional[Tuple[SubmissionItem, _RunTrack, int, str]] = None
        api_retry_payload: Optional[Tuple[int, str]] = None

        async with self._session_factory() as session:
            item: Optional[SubmissionItem] = None
            if item_id:
                item = await session.get(SubmissionItem, item_id)
            if item is None:
                # 可能是 server 重启后丢了内存映射——用 run_id 反查
                res = await session.execute(
                    select(SubmissionItem).where(SubmissionItem.run_id == run_id)
                )
                item = res.scalars().first()
            if item is None:
                run_obj = await session.get(Run, run_id)
                result = str(msg.get("result") or "error").lower()
                raw_message = str(msg.get("message") or "")
                attempt = self._attempt_from_done_msg(msg, run=run_obj, item=None)
                if run_obj is not None:
                    run_obj.last_attempt = max(int(run_obj.last_attempt or 1), attempt)
                    run_obj.attempts = max(int(run_obj.attempts or 1), attempt)
                    await session.commit()
                if (
                    run_obj is not None
                    and (run_obj.dispatch_source or "api") == "api"
                    and not self._run_result_is_success(result)
                    and not self._run_result_is_cancelled(result)
                    and attempt <= int(run_obj.effective_retry_max or 0)
                ):
                    api_retry_payload = (attempt, raw_message)
                else:
                    # Agent Brain：API 直起 / 无 submission item 的 Run 终态时，
                    # 释放其 auto_acquired 自动锁。原先这步在 ServerRunEmitter
                    # ._finalize_run 内做（server_brain）；执行脑下沉后 emitter
                    # 删除，这里接管，避免设备锁泄漏（M1 附录 A 缺口）。
                    release_serial = serial or (
                        run_obj.device_serial if run_obj is not None else None
                    )
                    if release_serial:
                        await self._release_api_auto_lock(run_id, release_serial)
                    return
            else:
                item_id = item.id
                result = str(msg.get("result") or "error").lower()
                raw_message = str(msg.get("message") or "")
                run_obj = await session.get(Run, item.run_id) if item.run_id else None
                attempt = self._attempt_from_done_msg(msg, run=run_obj, item=item)
                item.attempts = max(int(item.attempts or 0), attempt)
                cancel_requested = item.status_reason == "cancelled_by_request"
                timeout_requested = item.status_reason == "run_timeout"
                result_is_success = self._run_result_is_success(result)
                if run_obj is not None:
                    run_obj.last_attempt = max(int(run_obj.last_attempt or 1), attempt)
                    run_obj.attempts = max(int(run_obj.attempts or 1), attempt)
                    if cancel_requested:
                        # 取消拥有最高优先级：即使 Agent 因时序返回 error / success，
                        # 也不能把已取消的 Case 改回失败、成功或重新触发 retry。
                        run_obj.status = "stopped"
                        run_obj.reason = "cancelled_by_request"
                        run_obj.finished_at = datetime.now(timezone.utc)
                    elif timeout_requested and not result_is_success:
                        # item TTL 是硬终态：Agent 的“不存在”回执、取消回执甚至未来
                        # 新增的结果字符串都不得重新触发 retry。真实 success 若已先到
                        # 仍保留成功，避免超时扫描与完成消息并发时误覆盖。
                        run_obj.status = "stopped"
                        run_obj.reason = "run_timeout"
                        run_obj.finished_at = datetime.now(timezone.utc)
                if (
                    not cancel_requested
                    and not timeout_requested
                    and not result_is_success
                    and not self._run_result_is_cancelled(result)
                    and attempt <= int(item.effective_retry_max or 0)
                ):
                    item.state = "running"
                    item.status_reason = ""
                    item.finished_at = None
                    serial = serial or item.device_serial
                    retry_track = track or _RunTrack(
                        item_id=item.id,
                        submission_id=item.submission_id,
                        platform=item.platform,
                        serial=str(serial or ""),
                        lock_token=lock_token or "",
                        started_at_mono=time.monotonic(),
                    )
                    await session.commit()
                    retry_payload = (item, retry_track, attempt, raw_message)
                else:
                    retry_max = int(item.effective_retry_max or 0)
                    if result_is_success and attempt > 1:
                        total = total_attempts_for_retry_max(retry_max)
                        session.add(
                            RunLog(
                                run_id=run_id,
                                attempt=attempt,
                                level=1,
                                title="重跑成功",
                                content=(
                                    f"attempt {attempt}/{total} PASS"
                                    f"（前 {attempt - 1} 次失败）"
                                ),
                            )
                        )
                    elif not timeout_requested and not result_is_success and retry_max:
                        total = total_attempts_for_retry_max(retry_max)
                        session.add(
                            RunLog(
                                run_id=run_id,
                                attempt=attempt,
                                level=3,
                                title="重跑用尽",
                                content=f"共尝试 {attempt}/{total} 次全部失败，最终 FAIL",
                            )
                        )
                    # "pass" 是缓存通道（trajectory cache replay）断言 PASS 时 emitter
                    # 上报的 result 值。语义等同 "finished"，必须映射成 success。
                    if cancel_requested:
                        item.state = "cancelled"
                        item.status_reason = "cancelled_by_request"
                    elif result_is_success:
                        item.state = "success"
                        item.status_reason = "completed"
                    elif timeout_requested:
                        # 和 cancel_requested 对等的显式终态分支：不依赖 Agent
                        # result 必须精确拼成 "cancelled" 才能挡住重试。
                        item.state = "cancelled"
                        item.status_reason = "run_timeout"
                    elif result == "assert_fail":
                        item.state = "failed"
                        item.status_reason = "assert_failed"
                    elif result == "cancelled":
                        item.state = "cancelled"
                        if not item.status_reason:
                            item.status_reason = "cancelled_by_request"
                    else:
                        item.state = "failed"
                        if not item.status_reason:
                            item.status_reason = _classify_error_reason(raw_message)
                    item.finished_at = datetime.now(timezone.utc)
                    serial = serial or item.device_serial
                    await session.commit()
                # 同 session 内读一次 Run，传给 _finalize_and_publish 避免再发一次查询。
                # 报告生成 + 广播放在 commit 之后——就算副作用挂了，item 状态已落盘。
                    run_obj = await session.get(Run, item.run_id) if item.run_id else None
                    await self._finalize_and_publish(session, item, run=run_obj)

        if api_retry_payload is not None:
            failed_attempt, retry_raw_message = api_retry_payload
            asyncio.create_task(self._start_api_retry_attempt(
                run_id=run_id,
                failed_attempt=failed_attempt,
                raw_message=retry_raw_message,
            ))
            return
        if retry_payload is not None:
            retry_item, retry_track, failed_attempt, retry_raw_message = retry_payload
            asyncio.create_task(self._start_retry_attempt(
                run_id=run_id,
                item=retry_item,
                track=retry_track,
                failed_attempt=failed_attempt,
                raw_message=retry_raw_message,
            ))
            return

        # 释放锁：有 token 就按 token，没 token（重启场景）就 force 释放当前锁
        if serial:
            try:
                if lock_token:
                    await self._lock_store.release(serial, lock_token, force=True)
                else:
                    existing = self._lock_store.peek(serial)
                    if existing is not None and existing.holder == f"sched-{item_id}":
                        await self._lock_store.release(serial, existing.token, force=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[scheduler] 释放锁失败 serial={} err={}", serial, exc)

        self._resolve_run_done_waiters(run_id)
        self.kick()

    # ------------------------------------------------------------------
    # 取消
    # ------------------------------------------------------------------
    async def cancel_submission(self, submission_id: str) -> Dict[str, Any]:
        """把 submission 里所有仍 queued 的 item 踢出；running 的发 stop_run。"""
        cancelled_queued: List[str] = []
        running_to_stop: List[str] = []

        async with self._session_factory() as session:
            sub = await session.get(Submission, submission_id)
            if sub is None:
                raise LookupError(f"submission {submission_id} 不存在")
            res = await session.execute(
                select(SubmissionItem).where(SubmissionItem.submission_id == submission_id)
            )
            items = list(res.scalars().all())
            now = datetime.now(timezone.utc)
            cancelled_items: List[SubmissionItem] = []
            for it in items:
                if it.state == "queued":
                    it.state = "cancelled"
                    it.status_reason = "cancelled_by_request"
                    it.finished_at = now
                    cancelled_queued.append(it.id)
                    cancelled_items.append(it)
                elif it.state == "running" and it.run_id:
                    it.status_reason = "cancelled_by_request"
                    running_to_stop.append(it.run_id)
            sub.state = "cancelled"
            sub.finished_at = now
            await session.commit()

            # queued → cancelled 路径：item 没有 Run，广播一条 reportUrl=null 的终态事件。
            # running 的在 on_run_done(cancelled) 里广播，这里不重复。
            for it in cancelled_items:
                await self._finalize_and_publish(session, it, submission=sub)

        # 从内存队列里摘掉被 cancel 的 queued
        for pid, q in self._queues.items():
            self._queues[pid] = [i for i in q if i not in cancelled_queued]

        # 对 running 的 run 发 stop_run；真正落位在 on_run_done(cancelled)
        stop_results = await asyncio.gather(
            *(self._stop_run_and_wait(run_id) for run_id in running_to_stop)
        )
        stopped_running = [
            run_id for run_id, stopped in zip(running_to_stop, stop_results) if stopped
        ]

        return {
            "submissionId": submission_id,
            "cancelledQueued": cancelled_queued,
            "stoppedRunning": stopped_running,
        }

    async def cancel_item(
        self,
        submission_id: str,
        case_id: str,
        platform: str,
    ) -> Dict[str, Any]:
        platform = platform.lower()
        async with self._session_factory() as session:
            res = await session.execute(
                select(SubmissionItem).where(
                    SubmissionItem.submission_id == submission_id,
                    SubmissionItem.case_id == case_id,
                    SubmissionItem.platform == platform,
                )
            )
            item = res.scalars().first()
            if item is None:
                raise LookupError(
                    f"item (submission={submission_id}, case={case_id}, platform={platform}) 不存在"
                )
            now = datetime.now(timezone.utc)
            was_queued = item.state == "queued"
            if item.state == "queued":
                item.state = "cancelled"
                item.status_reason = "cancelled_by_request"
                item.finished_at = now
                run_id_to_stop = None
            elif item.state == "running":
                item.status_reason = "cancelled_by_request"
                run_id_to_stop = item.run_id
            else:
                # 已终态，幂等返回当前状态
                run_id_to_stop = None
            item_state = item.state
            item_id = item.id
            await session.commit()

            # queued 直接转 cancelled 的路径广播一条终态；running 走 on_run_done
            if was_queued:
                await self._finalize_and_publish(session, item)

        if item_state == "cancelled":
            for pid, q in self._queues.items():
                self._queues[pid] = [i for i in q if i != item_id]

        stopped_run_id: Optional[str] = None
        if run_id_to_stop and await self._stop_run_and_wait(run_id_to_stop):
            stopped_run_id = run_id_to_stop
            async with self._session_factory() as session:
                refreshed = await session.get(SubmissionItem, item_id)
                if refreshed is not None:
                    item_state = refreshed.state

        return {
            "submissionId": submission_id,
            "caseId": case_id,
            "platform": platform,
            "state": item_state,
            "stoppedRunId": stopped_run_id,
        }

    # ------------------------------------------------------------------
    # 超时守护
    # ------------------------------------------------------------------
    async def _timeout_loop(self) -> None:
        """每 30s 扫一次：
        - submission 过期：仍 queued 的 item → submission_timeout
        - item running 超 1h：发 stop_run；on_run_done 来了才真正落位
        """
        while self._running:
            try:
                await asyncio.sleep(30.0)
                await self._scan_timeouts()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.exception("[scheduler] timeout_loop 异常: {}", exc)

    async def _scan_timeouts(self) -> None:
        now = datetime.now(timezone.utc)
        now_mono = time.monotonic()

        async with self._session_factory() as session:
            # 1) submission 级过期
            res = await session.execute(
                select(Submission).where(
                    Submission.expire_at <= now,
                    Submission.state == "accepted",
                )
            )
            expired_subs = list(res.scalars().all())
            dropped_ids: List[str] = []
            dropped_items: List[SubmissionItem] = []
            for sub in expired_subs:
                items_res = await session.execute(
                    select(SubmissionItem).where(
                        SubmissionItem.submission_id == sub.id,
                        SubmissionItem.state == "queued",
                    )
                )
                for it in items_res.scalars().all():
                    it.state = "failed"
                    it.status_reason = "submission_timeout"
                    it.finished_at = now
                    dropped_ids.append(it.id)
                    dropped_items.append(it)
                sub.state = "expired"
                sub.finished_at = now
            await session.commit()

            # 超时踢出的 item 没 Run，广播 reportUrl=null 的终态事件，让外部
            # 调用方也能通过 Kafka 收到"submission 整批超时了"的信号。
            for it in dropped_items:
                await self._finalize_and_publish(session, it)

        if dropped_ids:
            for pid, q in self._queues.items():
                self._queues[pid] = [i for i in q if i not in dropped_ids]
            logger.warning("[scheduler] {} items 被 submission_timeout 踢出", len(dropped_ids))

        # 2) item running 级过期：先落 run_timeout，再给 agent 发 stop_run；
        # 终态由 on_run_done 落位。先落原因是为了让快速回流的“不存在”回执也
        # 稳定进入超时终态分支、绝不触发 retry。
        to_stop: List[str] = []
        for run_id, track in list(self._runs.items()):
            if (now_mono - track.started_at_mono) > DEFAULT_ITEM_TTL_SEC:
                to_stop.append(run_id)
        for run_id in to_stop:
            logger.warning(
                "[scheduler] run={} 超过 item_ttl_sec={}，发送 stop_run",
                run_id,
                DEFAULT_ITEM_TTL_SEC,
            )
            track = self._runs.get(run_id)
            if track is None:
                continue
            safe_to_stop = False
            try:
                async with self._session_factory() as session:
                    it = await session.get(SubmissionItem, track.item_id)
                    if it is None:
                        logger.error(
                            "[scheduler] 超时 item 不存在，拒绝发送 stop_run "
                            "run={} item={}",
                            run_id,
                            track.item_id,
                        )
                    elif not it.status_reason:
                        it.status_reason = "run_timeout"
                        await session.commit()
                        safe_to_stop = True
                    elif it.status_reason in ("run_timeout", "cancelled_by_request"):
                        # 重复扫描，或用户取消与超时并发：两者都有显式禁止重试分支。
                        safe_to_stop = True
                    else:
                        logger.error(
                            "[scheduler] 超时 item 已有未知原因，拒绝发送 stop_run "
                            "run={} item={} reason={}",
                            run_id,
                            track.item_id,
                            it.status_reason,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[scheduler] 预写 run_timeout 失败: {}", exc)
                # 没有终态标记就不能安全发送 stop：否则 Agent 快速回 error
                # 可能走普通失败重试，让一个可能已成功的 case 再执行一次。
                continue
            if not safe_to_stop:
                continue
            await self._stop_run(run_id)

    async def _stop_run(self, run_id: str) -> bool:
        """停止调度器派发的 run；路由丢失时按 Run.agent_id 补投。"""
        if await self._dispatch_service.stop(run_id):
            return True

        # Agent 断连会清掉 Hub 的 run→agent 内存路由；同 Agent 重连后 Run 行仍
        # 保存当前 agent_id。这里只由 scheduler 调用，故补投仍严格限定在批次任务，
        # 不扫描/触碰工作台 API Run，也不处理它们的浏览器锁。
        agent_id: Optional[str] = None
        try:
            async with self._session_factory() as session:
                run = await session.get(Run, run_id)
                if run is not None:
                    agent_id = str(run.agent_id or "").strip() or None
        except Exception as exc:  # noqa: BLE001
            logger.warning("[scheduler] 查询 stop_run 兜底 Agent 失败 run={} err={}", run_id, exc)
            return False
        if agent_id is None:
            return False
        sent = await self._hub.send_to_agent(
            agent_id,
            {"type": P.MSG_STOP_RUN, "run_id": run_id},
        )
        if sent:
            logger.info(
                "[scheduler] run 路由缺失，已按 Run.agent_id 补投 stop_run run={} agent={}",
                run_id,
                agent_id,
            )
        return sent

    async def _stop_run_and_wait(self, run_id: str) -> bool:
        """下发停止并等到 item 终态、设备锁释放；返回是否确认完成。"""

        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._run_done_waiters.setdefault(run_id, set()).add(waiter)
        try:
            sent = await self._stop_run(run_id)
            if not sent and not waiter.done():
                logger.warning("[scheduler] cancel stop_run 未投达 run={}", run_id)
                return False
            try:
                await asyncio.wait_for(waiter, timeout=CANCEL_STOP_WAIT_SEC)
                return True
            except asyncio.TimeoutError:
                logger.warning(
                    "[scheduler] cancel 等待停止确认超时 run={} timeout={}s",
                    run_id,
                    CANCEL_STOP_WAIT_SEC,
                )
                return False
        finally:
            waiters = self._run_done_waiters.get(run_id)
            if waiters is not None:
                waiters.discard(waiter)
                if not waiters:
                    self._run_done_waiters.pop(run_id, None)

    def _resolve_run_done_waiters(self, run_id: str) -> None:
        """在状态落库、设备释放完成后唤醒所有同 Run 的取消调用。"""

        for waiter in self._run_done_waiters.pop(run_id, set()):
            if not waiter.done():
                waiter.set_result(None)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        return {
            "queues": {p: list(q) for p, q in self._queues.items()},
            "running": {
                run_id: {
                    "item_id": t.item_id,
                    "submission_id": t.submission_id,
                    "platform": t.platform,
                    "serial": t.serial,
                    "elapsed_sec": round(time.monotonic() - t.started_at_mono, 1),
                }
                for run_id, t in self._runs.items()
            },
        }


# ---------------------------------------------------------------------------
# 全局注册（给 FastAPI Depends 用，避免把 scheduler 塞进 request.app.state 之外
# 的地方）
# ---------------------------------------------------------------------------


_GLOBAL_SCHEDULER: Optional[SubmissionScheduler] = None


def set_scheduler(scheduler: Optional[SubmissionScheduler]) -> None:
    global _GLOBAL_SCHEDULER
    _GLOBAL_SCHEDULER = scheduler


def get_scheduler() -> Optional[SubmissionScheduler]:
    return _GLOBAL_SCHEDULER
