"""M2 配置集中分发的单测（Distributed Agent Brain）。

覆盖：
- 下发集 = 全部字段 − 本机保留 − Server 专属；敏感字段绝不下发。
- Agent 应用下发覆盖后 get_settings() 生效；本机字段不被覆盖（双保险）。
- Server 调阈值下发后，VLMRunner 的 import 期固化常量刷新生效。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_phone.config import (
    AGENT_LOCAL_FIELDS,
    SERVER_ONLY_FIELDS,
    Settings,
    build_downlink_config,
    clear_runtime_override,
    downlink_field_names,
    get_settings,
    set_runtime_override,
)


@pytest.fixture(autouse=True)
def _isolate_aiphone_env(monkeypatch):
    """清掉 os.environ 里的 ``AI_PHONE_`` 前缀变量，保证本文件用例不受运行顺序影响。

    背景：其他测试 ``import ai_phone.agent.main`` 时其顶部 ``load_dotenv()`` 会把
    ``.env.defaults`` / ``.env`` / ``.env.local`` 里的 ``AI_PHONE_*`` **永久**注入
    ``os.environ``。本文件多处用 ``Settings(_env_file=None, ...)`` 合成“缺配置 /
    本机残留”场景，但 pydantic 仍会读 os.environ，导致合成 Settings 意外带上
    phone_vlm 配置。清掉前缀变量即可保证断言只受本用例输入影响。"""
    import os

    for _key in list(os.environ):
        if _key.startswith("AI_PHONE_"):
            monkeypatch.delenv(_key, raising=False)


@pytest.fixture(autouse=True)
def _reset_override():
    """每个用例前后清掉运行时覆盖，避免串扰。"""
    clear_runtime_override()
    yield
    clear_runtime_override()


def _new_doubao_settings(**overrides) -> Settings:
    values = {
        "phone_vlm_provider": "doubao",
        "phone_vlm_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "phone_vlm_api_key": "server-phone-key",
        "phone_vlm_model": "doubao-seed-evolving",
        "aux_provider": "doubao",
        "aux_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "aux_api_key": "server-aux-key",
        "aux_model": "doubao-seed-2-1-turbo-260628",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _derived_doubao_settings(**overrides) -> Settings:
    import ai_phone.config as cfg

    return cfg._derive_new_model_config(_new_doubao_settings(**overrides))


def test_downlink_excludes_local_and_server_only():
    dl = downlink_field_names()
    # 本机保留 / Server 专属都不在下发集
    assert dl.isdisjoint(AGENT_LOCAL_FIELDS)
    assert dl.isdisjoint(SERVER_ONLY_FIELDS)
    # 下发集 + 本机 + server专属 = 全部字段（反向定义完整覆盖）
    assert dl | AGENT_LOCAL_FIELDS | SERVER_ONLY_FIELDS == set(Settings.model_fields)


def test_sensitive_fields_never_distributed():
    dl = downlink_field_names()
    for sensitive in (
        "db_url",
        "kafka_sasl_password",
        "submission_internal_token",
        "agent_token",
        "wda_team_id",
        "storage_dir",
    ):
        assert sensitive not in dl, f"{sensitive} 不应出现在下发集"
    # 下发包里也不含这些
    snap = build_downlink_config(settings=_derived_doubao_settings())
    for sensitive in ("db_url", "agent_token", "kafka_sasl_password"):
        assert sensitive not in snap


def test_context_switch_and_rounds_are_server_distributed(monkeypatch):
    """Server snapshot wins over Agent local defaults; factory sees that snapshot."""
    import ai_phone.config as cfg
    from ai_phone.shared.llm import create_main_vlm
    from ai_phone.shared.llm.main.doubao_chat_window import DoubaoChatWindowClient

    local = _derived_doubao_settings(vlm_context_mode="session", vlm_history_window_rounds=5)
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)
    server = _derived_doubao_settings(vlm_context_mode="sliding_window", vlm_history_window_rounds=3)
    snapshot = build_downlink_config(settings=server)
    assert snapshot["vlm_context_mode"] == "sliding_window"
    assert snapshot["vlm_history_window_rounds"] == 3
    assert {"vlm_context_mode", "vlm_history_window_rounds"} <= downlink_field_names()
    effective = set_runtime_override(snapshot)
    assert get_settings() is effective
    assert effective.vlm_backend == "doubao_responses"
    assert effective.trajectory_cache_recovery_vlm_backend == "doubao_responses"
    assert effective.trajectory_cache_recovery_vlm_api_url.endswith("/responses")
    assert effective.assistant_backend == "doubao_chat"
    client = create_main_vlm("case-system")
    assert isinstance(client, DoubaoChatWindowClient)
    assert client.window_rounds == 3
    # Reconfiguration affects newly created Runs only, not this client's state.
    set_runtime_override(build_downlink_config(settings=local))
    assert get_settings().vlm_context_mode == "session"
    assert client.window_rounds == 3


def test_older_server_without_context_fields_uses_new_agent_window_default(monkeypatch):
    import ai_phone.config as cfg

    local = _derived_doubao_settings()
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)
    snapshot = build_downlink_config(settings=local)
    snapshot.pop("vlm_context_mode")
    snapshot.pop("vlm_history_window_rounds")
    effective = set_runtime_override(snapshot)
    assert effective.vlm_context_mode == "sliding_window"
    assert effective.vlm_history_window_rounds == 5


def test_older_agent_filters_new_context_fields(monkeypatch):
    import ai_phone.config as cfg

    snapshot = build_downlink_config(settings=_derived_doubao_settings(vlm_context_mode="sliding_window", vlm_history_window_rounds=3))
    assert snapshot["vlm_context_mode"] == "sliding_window"
    original_allowed = downlink_field_names()
    monkeypatch.setattr(cfg, "downlink_field_names", lambda: original_allowed - {"vlm_context_mode", "vlm_history_window_rounds"})
    # An actual older Agent has the legacy default; don't substitute the new
    # Settings default when simulating its unknown-field filtering.
    local = _derived_doubao_settings(vlm_context_mode="session")
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)
    effective = set_runtime_override(snapshot)
    assert effective.vlm_context_mode == "session"
    assert effective.vlm_history_window_rounds == 5


def test_default_window_five_is_downlinked_and_explicit_session_can_override(monkeypatch):
    import ai_phone.config as cfg
    from ai_phone.shared.llm import create_main_vlm
    from ai_phone.shared.llm.main.doubao_chat_window import DoubaoChatWindowClient
    from ai_phone.shared.vlm import VLMClient

    server = _derived_doubao_settings()
    assert server.vlm_context_mode == "sliding_window"
    assert server.vlm_history_window_rounds == 5
    local = _derived_doubao_settings(vlm_context_mode="session", vlm_history_window_rounds=9)
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)
    effective = set_runtime_override(build_downlink_config(settings=server))
    assert effective.vlm_context_mode == "sliding_window"
    assert effective.vlm_history_window_rounds == 5
    client = create_main_vlm("case-system")
    assert isinstance(client, DoubaoChatWindowClient)
    assert client.window_rounds == 5

    legacy = _derived_doubao_settings(vlm_context_mode="session")
    set_runtime_override(build_downlink_config(settings=legacy))
    assert isinstance(create_main_vlm("case-system"), VLMClient)
    assert isinstance(client, DoubaoChatWindowClient) and client.window_rounds == 5


def test_settings_loads_env_defaults_before_env_and_env_local(monkeypatch, tmp_path):
    """配置文件优先级：.env.defaults < .env < .env.local < 系统环境变量。"""
    (tmp_path / ".env.defaults").write_text(
        "\n".join([
            "AI_PHONE_FUNCTION_MAP_CONTEXT_MAX_CHARS=8000",
            "AI_PHONE_RUN_MAX_STEPS=77",
            "AI_PHONE_AUDIT_ALLOW_LIMIT=11",
        ]),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "\n".join([
            "AI_PHONE_RUN_MAX_STEPS=88",
            "AI_PHONE_AUDIT_ALLOW_LIMIT=22",
        ]),
        encoding="utf-8",
    )
    (tmp_path / ".env.local").write_text(
        "AI_PHONE_RUN_MAX_STEPS=99\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AI_PHONE_AUDIT_ALLOW_LIMIT", "33")

    s = Settings()

    assert s.function_map_context_max_chars == 8000
    assert s.run_max_steps == 99
    assert s.audit_allow_limit == 33


def test_env_defaults_contains_only_public_runtime_defaults():
    """进 git 的 .env.defaults 只能放公开默认策略，不能放密钥/真实部署值。"""
    path = Path(__file__).resolve().parents[1] / ".env.defaults"
    active: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        active[name.strip()] = value.strip()

    forbidden = {
        "AI_PHONE_DB_URL",
        "AI_PHONE_AGENT_TOKEN",
        "AI_PHONE_SUBMISSION_INTERNAL_TOKEN",
        "AI_PHONE_PHONE_VLM_PROVIDER",
        "AI_PHONE_PHONE_VLM_MODEL",
        "AI_PHONE_PHONE_VLM_API_KEY",
        "AI_PHONE_PHONE_VLM_BASE_URL",
        "AI_PHONE_AUX_PROVIDER",
        "AI_PHONE_AUX_MODEL",
        "AI_PHONE_AUX_API_KEY",
        "AI_PHONE_AUX_BASE_URL",
        "AI_PHONE_WDA_PROJECT_DIR",
        "AI_PHONE_WDA_BUNDLE_ID",
        "AI_PHONE_WDA_TEAM_ID",
        "AI_PHONE_KAFKA_BROKERS",
        "AI_PHONE_KAFKA_SASL_USERNAME",
        "AI_PHONE_KAFKA_SASL_PASSWORD",
        "AI_PHONE_SERVER_WS_URL",
        "AI_PHONE_SERVER_HTTP_BASE",
        "AI_PHONE_MIDSCENE_BRIDGE_DIR",
    }

    assert forbidden.isdisjoint(active)
    assert active["AI_PHONE_FUNCTION_MAP_CONTEXT_MAX_CHARS"] == "0"
    assert active["AI_PHONE_VLM_CONTEXT_MODE"] == "sliding_window"
    assert active["AI_PHONE_VLM_HISTORY_WINDOW_ROUNDS"] == "5"
    assert active["AI_PHONE_IOS_WDA_PRELOAD"] == "true"
    assert active["AI_PHONE_RUN_RETRY_ENABLED"] == "true"
    assert active["AI_PHONE_SCROLL_STUCK_THRESHOLD"] == "8"
    assert active["AI_PHONE_VLM_TRAJECTORY_CACHE_REPLAY_ENABLED"] == "true"
    assert active["AI_PHONE_TRAJECTORY_CACHE_ENABLED"] == "true"
    assert active["AI_PHONE_TRAJECTORY_CACHE_ALIGNMENT_ENABLED"] == "true"
    assert active["AI_PHONE_TRAJECTORY_CACHE_RECOVERY_VLM_ENABLED"] == "true"
    assert active["AI_PHONE_TRAJECTORY_CACHE_EPHEMERAL_ACTION_ENABLED"] == "true"
    assert active["AI_PHONE_ASSERTION_TIMEOUT_SEC"] == "300"
    assert active["AI_PHONE_TRAJECTORY_CACHE_V3_RESCUE_MAX_CALLS_PER_REPLAY"] == "5"
    assert active["AI_PHONE_STRUCT_STRICTNESS_HARD_SCORE"] == "10"
    assert active["AI_PHONE_STRUCT_STRICTNESS_AUDIT_SCORE"] == "10"
    assert active["AI_PHONE_SLEEP_AFTER_RUN"] == "true"


def test_code_defaults_match_project_runtime_policy():
    """代码兜底也要跟 .env.defaults 的项目默认策略一致。"""
    s = Settings(_env_file=None)

    assert s.function_map_context_max_chars == 0
    assert s.struct_strictness_hard_score == 10
    assert s.struct_strictness_audit_score == 10
    assert s.assertion_timeout_sec == 300
    assert s.trajectory_cache_v3_rescue_max_calls_per_replay == 5
    assert s.sleep_after_run is True


def test_execution_fields_are_distributed():
    dl = downlink_field_names()
    for exe in (
        "vlm_backend",
        "vlm_model",
        "vlm_api_key",
        "run_max_steps",
        "audit_allow_limit",
        "assertion_timeout_sec",
        "mirror_max_width",
        "transient_ui_enabled",
        "sleep_after_run",
    ):
        assert exe in dl, f"{exe} 应在下发集"


def test_periodic_audit_field_is_retained_only_for_legacy_agent_downlink():
    """新版 Runner 不消费周期字段，但 Server 要继续把历史默认值发给旧 Agent。"""
    import ai_phone.agent.runner.vlm_loop as vl

    assert "audit_periodic_interval" in downlink_field_names()
    snapshot = build_downlink_config(settings=_derived_doubao_settings())
    assert snapshot["audit_periodic_interval"] == 30
    assert "audit_periodic_interval" not in vl._RUN_TUNING_CONST_TO_FIELD.values()


def test_sleep_after_run_is_server_downlink_execution_policy():
    """统一收尾电源策略既非 Agent 本机字段，也非 Server-only 字段。"""
    assert "sleep_after_run" not in AGENT_LOCAL_FIELDS
    assert "sleep_after_run" not in SERVER_ONLY_FIELDS

    snapshot = build_downlink_config(
        settings=_derived_doubao_settings(sleep_after_run=False)
    )
    assert snapshot["sleep_after_run"] is False
    assert set_runtime_override(snapshot).sleep_after_run is False


def test_new_model_env_fields_are_distributed_with_explicit_aux_config():
    """新版模型 ENV 明确属于下发集；AUX 必须显式下发，不能空串跟随主模型。"""
    dl = downlink_field_names()
    new_model_fields = {
        "phone_vlm_provider",
        "phone_vlm_base_url",
        "phone_vlm_api_key",
        "phone_vlm_model",
        "aux_provider",
        "aux_base_url",
        "aux_api_key",
        "aux_model",
    }

    assert new_model_fields <= dl
    assert new_model_fields.isdisjoint(AGENT_LOCAL_FIELDS)
    assert new_model_fields.isdisjoint(SERVER_ONLY_FIELDS)

    snap = build_downlink_config(settings=_derived_doubao_settings())

    for name in new_model_fields:
        assert name in snap, f"{name} 应显式出现在下发包里"
    assert snap["phone_vlm_provider"] == "doubao"
    assert snap["phone_vlm_api_key"] == "server-phone-key"
    assert snap["aux_provider"] == "doubao"
    assert snap["aux_base_url"] == "https://ark.cn-beijing.volces.com/api/v3"
    assert snap["aux_api_key"] == "server-aux-key"
    assert snap["aux_model"] == "doubao-seed-2-1-turbo-260628"


def test_downlink_rejects_missing_phone_vlm_config():
    """Server 没配新版 PHONE_VLM 时，不再生成旧式 legacy 下发包。"""
    with pytest.raises(RuntimeError, match="AI_PHONE_PHONE_VLM_API_KEY"):
        build_downlink_config(settings=_new_doubao_settings(phone_vlm_api_key=""))


def test_aux_reasoning_effort_is_distributed_without_changing_model_identity():
    settings = _derived_doubao_settings(aux_reasoning_effort="low")
    snapshot = build_downlink_config(settings=settings)
    assert snapshot["aux_reasoning_effort"] == "low"
    applied = set_runtime_override(snapshot)
    assert applied.aux_reasoning_effort == "low"
    assert applied.aux_model == settings.aux_model
    assert applied.phone_vlm_model == settings.phone_vlm_model


def test_new_agent_accepts_previous_server_without_aux_effort(monkeypatch):
    import ai_phone.config as current

    snapshot = build_downlink_config(settings=_derived_doubao_settings())
    snapshot.pop("aux_reasoning_effort")  # 旧 Server 的下发包没有这个可选字段。
    assert "aux_reasoning_effort" not in snapshot
    monkeypatch.setattr(current, "_base_settings", lambda: _new_doubao_settings())
    applied = current.set_runtime_override(snapshot)
    assert applied.aux_reasoning_effort == "high"
    assert applied.phone_vlm_model == snapshot["phone_vlm_model"]
    assert applied.aux_model == snapshot["aux_model"]


def test_agent_filters_unknown_optional_fields_from_newer_server():
    snapshot = build_downlink_config(settings=_derived_doubao_settings(aux_reasoning_effort="high"))
    snapshot["future_optional_aux_setting"] = "high"
    applied = set_runtime_override(snapshot)
    assert not hasattr(applied, "future_optional_aux_setting")
    assert applied.phone_vlm_model == snapshot["phone_vlm_model"]
    assert applied.aux_model == snapshot["aux_model"]


def test_downlink_rejects_missing_aux_config():
    """Server 没配新版 AUX 时，不允许辅助模型偷偷跟随 PHONE_VLM。"""
    with pytest.raises(RuntimeError, match="AI_PHONE_AUX_API_KEY"):
        build_downlink_config(settings=_new_doubao_settings(aux_api_key=""))


def test_runtime_override_new_phone_config_overrides_local_legacy_residue(monkeypatch):
    """Server 新块齐全时，Agent 本机旧式 VLM_* 残留不会参与兜底。"""
    import ai_phone.config as cfg

    local = Settings(
        _env_file=None,
        vlm_backend="claude_cu",
        vlm_api_url="local-legacy-url",
        vlm_api_key="local-legacy-key",
        vlm_model="local-legacy-model",
        assistant_api_key="local-assist",
    )
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)

    eff = cfg.set_runtime_override({
        "phone_vlm_provider": "doubao",
        "phone_vlm_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "phone_vlm_api_key": "server-phone-key",
        "phone_vlm_model": "server-phone-model",
        "aux_provider": "doubao",
        "aux_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "aux_api_key": "server-aux-key",
        "aux_model": "server-aux-model",
        "vlm_api_key": "",
        "assistant_api_key": "",
        "run_max_steps": 99,
    })
    assert eff.vlm_backend == "doubao_responses"
    assert eff.trajectory_cache_recovery_vlm_backend == "doubao_responses"
    assert eff.trajectory_cache_recovery_vlm_api_url.endswith("/responses")
    assert eff.vlm_api_key == "server-phone-key"
    assert eff.vlm_model == "server-phone-model"
    assert eff.assistant_api_key == "server-aux-key"
    assert eff.assistant_model == "server-aux-model"
    assert eff.run_max_steps == 99


def test_new_model_config_derives_claude_chain():
    """新版 PHONE_VLM/AUX 填 Claude 时，只改配置映射，不改 Claude 执行链路。"""
    import ai_phone.config as cfg

    s = Settings(
        _env_file=None,
        phone_vlm_provider="claude",
        phone_vlm_base_url="https://api.anthropic.com/v1/messages",
        phone_vlm_api_key="sk-ant-phone",
        phone_vlm_model="claude-sonnet-4-5",
        aux_provider="claude",
        aux_base_url="https://api.anthropic.com/v1/messages",
        aux_api_key="sk-ant-aux",
        aux_model="claude-haiku",
    )
    eff = cfg._derive_new_model_config(s)

    assert eff.vlm_backend == "claude_cu"
    assert eff.vlm_api_url == "https://api.anthropic.com/v1/messages"
    assert eff.vlm_api_key == "sk-ant-phone"
    assert eff.vlm_model == "claude-sonnet-4-5"
    assert eff.trajectory_cache_recovery_vlm_backend == "claude_messages"
    assert eff.trajectory_cache_recovery_vlm_api_url == "https://api.anthropic.com/v1/messages"
    assert eff.trajectory_cache_recovery_vlm_api_key == "sk-ant-phone"
    assert eff.trajectory_cache_recovery_vlm_model == "claude-sonnet-4-5"
    assert eff.trajectory_cache_v3_coord_use_recovery_vlm_config is True
    assert eff.trajectory_cache_v3_rescue_use_recovery_vlm_config is True
    assert eff.trajectory_cache_ephemeral_gate_use_recovery_vlm_config is True
    assert eff.assistant_backend == "claude"
    assert eff.assistant_api_url == "https://api.anthropic.com/v1/messages"
    assert eff.assistant_api_key == "sk-ant-aux"
    assert eff.assistant_model == "claude-haiku"
    assert eff.trajectory_cache_ephemeral_classifier_backend == "claude_messages"


@pytest.mark.parametrize(
    ("raw_base", "expected_url"),
    [
        ("https://api.anthropic.com", "https://api.anthropic.com/v1/messages"),
        ("https://api.anthropic.com/v1", "https://api.anthropic.com/v1/messages"),
        ("https://api.anthropic.com/v1/messages", "https://api.anthropic.com/v1/messages"),
    ],
)
def test_new_model_config_normalizes_claude_phone_base_url(raw_base, expected_url):
    import ai_phone.config as cfg

    eff = cfg._derive_new_model_config(Settings(
        _env_file=None,
        phone_vlm_provider="anthropic",
        phone_vlm_base_url=raw_base,
        phone_vlm_api_key="sk-ant-phone",
        phone_vlm_model="claude-sonnet-4-5",
        aux_provider="claude",
        aux_base_url=raw_base,
        aux_api_key="sk-ant-aux",
        aux_model="claude-haiku",
    ))

    assert eff.vlm_backend == "claude_cu"
    assert eff.vlm_api_url == expected_url
    assert eff.vlm_chat_api_url == expected_url
    assert eff.trajectory_cache_recovery_vlm_backend == "claude_messages"
    assert eff.trajectory_cache_recovery_vlm_api_url == expected_url
    assert eff.assistant_backend == "claude"
    assert eff.assistant_api_url == expected_url
    assert eff.assistant_api_key == "sk-ant-aux"
    assert eff.assistant_model == "claude-haiku"


def test_runtime_override_can_switch_local_doubao_to_server_claude(monkeypatch):
    """Server 下发新版 Claude 块时，Agent 本机残留豆包块不能把海外链路派生回豆包。"""
    import ai_phone.config as cfg

    local = cfg._derive_new_model_config(Settings(
        _env_file=None,
        phone_vlm_provider="doubao",
        phone_vlm_base_url="https://ark.cn-beijing.volces.com/api/v3",
        phone_vlm_api_key="local-doubao",
        phone_vlm_model="doubao-seed-evolving",
        aux_provider="doubao",
        aux_base_url="https://ark.cn-beijing.volces.com/api/v3",
        aux_api_key="local-doubao",
        aux_model="doubao-seed-2-1-turbo-260628",
    ))
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)

    eff = cfg.set_runtime_override({
        "phone_vlm_provider": "claude",
        "phone_vlm_base_url": "https://api.anthropic.com",
        "phone_vlm_api_key": "server-claude",
        "phone_vlm_model": "claude-sonnet-4-5",
        "aux_provider": "claude",
        "aux_base_url": "https://api.anthropic.com/v1/messages",
        "aux_api_key": "server-claude-aux",
        "aux_model": "claude-haiku",
    })

    assert eff.vlm_backend == "claude_cu"
    assert eff.vlm_api_url == "https://api.anthropic.com/v1/messages"
    assert eff.vlm_api_key == "server-claude"
    assert eff.assistant_backend == "claude"
    assert eff.assistant_api_key == "server-claude-aux"


def test_new_model_config_derives_openai_gpt_chain():
    """新版 PHONE_VLM/AUX 填 OpenAI 时，主链路派到 gpt_cu，单次手机层派到 openai_responses。"""
    import ai_phone.config as cfg

    s = Settings(
        _env_file=None,
        phone_vlm_provider="gpt",
        phone_vlm_base_url="https://api.openai.com/v1",
        phone_vlm_api_key="sk-openai-phone",
        phone_vlm_model="computer-use-preview",
        aux_provider="openai",
        aux_base_url="https://api.openai.com/v1",
        aux_api_key="sk-openai-aux",
        aux_model="gpt-4o-mini",
    )
    eff = cfg._derive_new_model_config(s)

    assert eff.vlm_backend == "gpt_cu"
    assert eff.vlm_api_url == "https://api.openai.com/v1/responses"
    assert eff.vlm_chat_api_url == "https://api.openai.com/v1/chat/completions"
    assert eff.vlm_api_key == "sk-openai-phone"
    assert eff.vlm_model == "computer-use-preview"
    assert eff.trajectory_cache_recovery_vlm_backend == "openai_responses"
    assert eff.trajectory_cache_recovery_vlm_api_url == "https://api.openai.com/v1/responses"
    assert eff.trajectory_cache_recovery_vlm_api_key == "sk-openai-phone"
    assert eff.trajectory_cache_recovery_vlm_model == "computer-use-preview"
    assert eff.assistant_backend == "openai"
    assert eff.assistant_api_url == "https://api.openai.com/v1/chat/completions"
    assert eff.assistant_api_key == "sk-openai-aux"
    assert eff.assistant_model == "gpt-4o-mini"
    assert eff.trajectory_cache_ephemeral_classifier_backend == "openai_compatible"


@pytest.mark.parametrize(
    ("raw_base", "expected_responses", "expected_chat"),
    [
        (
            "https://api.openai.com/v1",
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/v1/chat/completions",
        ),
        (
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/v1/chat/completions",
        ),
        (
            "https://api.openai.com/v1/chat/completions",
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/v1/chat/completions",
        ),
    ],
)
def test_new_model_config_normalizes_openai_phone_base_url(raw_base, expected_responses, expected_chat):
    import ai_phone.config as cfg

    eff = cfg._derive_new_model_config(Settings(
        _env_file=None,
        phone_vlm_provider="openai",
        phone_vlm_base_url=raw_base,
        phone_vlm_api_key="sk-openai-phone",
        phone_vlm_model="computer-use-preview",
        aux_provider="openai",
        aux_base_url=raw_base,
        aux_api_key="sk-openai-aux",
        aux_model="gpt-4o-mini",
    ))

    assert eff.vlm_backend == "gpt_cu"
    assert eff.vlm_api_url == expected_responses
    assert eff.vlm_chat_api_url == expected_chat
    assert eff.trajectory_cache_recovery_vlm_backend == "openai_responses"
    assert eff.trajectory_cache_recovery_vlm_api_url == expected_responses
    assert eff.assistant_backend == "openai"
    assert eff.assistant_api_url == expected_chat
    assert eff.assistant_api_key == "sk-openai-aux"
    assert eff.assistant_model == "gpt-4o-mini"


def test_runtime_override_can_switch_local_claude_to_server_openai(monkeypatch):
    """Server 改成 GPT 新块时，Agent 本机残留 Claude 块不能把链路派回 Claude。"""
    import ai_phone.config as cfg

    local = cfg._derive_new_model_config(Settings(
        _env_file=None,
        phone_vlm_provider="claude",
        phone_vlm_base_url="https://api.anthropic.com/v1/messages",
        phone_vlm_api_key="local-claude",
        phone_vlm_model="claude-sonnet-4-5",
        aux_provider="claude",
        aux_base_url="https://api.anthropic.com/v1/messages",
        aux_api_key="local-claude",
        aux_model="claude-haiku",
    ))
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)

    eff = cfg.set_runtime_override({
        "phone_vlm_provider": "openai",
        "phone_vlm_base_url": "https://api.openai.com/v1/responses",
        "phone_vlm_api_key": "server-openai",
        "phone_vlm_model": "computer-use-preview",
        "aux_provider": "openai",
        "aux_base_url": "https://api.openai.com/v1",
        "aux_api_key": "server-openai-aux",
        "aux_model": "gpt-4o-mini",
    })

    assert eff.vlm_backend == "gpt_cu"
    assert eff.vlm_api_url == "https://api.openai.com/v1/responses"
    assert eff.trajectory_cache_recovery_vlm_backend == "openai_responses"
    assert eff.assistant_backend == "openai"
    assert eff.assistant_api_key == "server-openai-aux"


def test_runtime_override_rejects_empty_aux_instead_of_following_phone(monkeypatch):
    """Server AUX 留空时直接拒绝，不能跟随 PHONE 或被 Agent 本机残留截胡。"""
    import ai_phone.config as cfg

    local = cfg._derive_new_model_config(Settings(
        _env_file=None,
        phone_vlm_provider="doubao",
        phone_vlm_base_url="https://ark.cn-beijing.volces.com/api/v3",
        phone_vlm_api_key="local-doubao-phone",
        phone_vlm_model="doubao-vision",
        aux_provider="doubao",
        aux_base_url="https://ark.cn-beijing.volces.com/api/v3",
        aux_api_key="local-doubao-aux",
        aux_model="doubao-aux",
    ))
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)

    snap = {
        "phone_vlm_provider": "claude",
        "phone_vlm_base_url": "https://api.anthropic.com",
        "phone_vlm_api_key": "server-claude-phone",
        "phone_vlm_model": "claude-sonnet-4-5",
        "aux_provider": "",
        "aux_base_url": "",
        "aux_api_key": "",
        "aux_model": "",
    }

    with pytest.raises(RuntimeError, match="AI_PHONE_AUX_PROVIDER"):
        cfg.set_runtime_override(snap)

    assert cfg.has_runtime_override() is False


def test_runtime_override_rejects_empty_phone_block_instead_of_using_local(monkeypatch):
    """Server 下发缺 PHONE_VLM 时，即使 Agent 本机有新块残留也不能兜底。"""
    import ai_phone.config as cfg

    local = cfg._derive_new_model_config(Settings(
        _env_file=None,
        phone_vlm_provider="doubao",
        phone_vlm_base_url="https://ark.cn-beijing.volces.com/api/v3",
        phone_vlm_api_key="local-doubao-phone",
        phone_vlm_model="doubao-vision",
        aux_provider="doubao",
        aux_base_url="https://ark.cn-beijing.volces.com/api/v3",
        aux_api_key="local-doubao-aux",
        aux_model="doubao-aux",
    ))
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)

    with pytest.raises(RuntimeError, match="AI_PHONE_PHONE_VLM_PROVIDER"):
        cfg.set_runtime_override({
            "vlm_backend": "claude_cu",
            "vlm_api_url": "https://api.anthropic.com/v1/messages",
            "vlm_api_key": "server-legacy-claude",
            "vlm_model": "claude-sonnet-4-5",
            "phone_vlm_provider": "",
            "phone_vlm_base_url": "",
            "phone_vlm_api_key": "",
            "phone_vlm_model": "",
        })

    assert cfg.has_runtime_override() is False


def test_incomplete_new_model_config_rejects_legacy_fallback():
    """PHONE_VLM 不齐时直接报错，不再沿用旧式海外 legacy 连接字段。"""
    import ai_phone.config as cfg

    s = Settings(
        _env_file=None,
        phone_vlm_provider="claude",
        phone_vlm_base_url="https://api.anthropic.com/v1/messages",
        phone_vlm_api_key="",
        phone_vlm_model="claude-sonnet-4-5",
        vlm_backend="claude_cu",
        vlm_api_url="legacy-url",
        vlm_api_key="legacy-key",
        vlm_model="legacy-model",
        assistant_backend="doubao_chat",
        assistant_api_url="legacy-assistant-url",
    )
    with pytest.raises(RuntimeError, match="AI_PHONE_PHONE_VLM_API_KEY"):
        cfg._derive_new_model_config(s)


def test_new_model_config_rejects_missing_provider():
    import ai_phone.config as cfg

    with pytest.raises(RuntimeError, match="AI_PHONE_PHONE_VLM_PROVIDER"):
        cfg._derive_new_model_config(Settings(
            _env_file=None,
            phone_vlm_provider="",
            phone_vlm_base_url="https://ark.cn-beijing.volces.com/api/v3",
            phone_vlm_api_key="key",
            phone_vlm_model="model",
        ))


def test_new_model_config_rejects_missing_aux_config():
    import ai_phone.config as cfg

    with pytest.raises(RuntimeError, match="AI_PHONE_AUX_PROVIDER"):
        cfg._derive_new_model_config(Settings(
            _env_file=None,
            phone_vlm_provider="doubao",
            phone_vlm_base_url="https://ark.cn-beijing.volces.com/api/v3",
            phone_vlm_api_key="key",
            phone_vlm_model="model",
        ))


def test_new_model_config_rejects_unknown_provider():
    import ai_phone.config as cfg

    with pytest.raises(RuntimeError, match="AI_PHONE_PHONE_VLM_PROVIDER"):
        cfg._derive_new_model_config(Settings(
            _env_file=None,
            phone_vlm_provider="unknown-vendor",
            phone_vlm_base_url="https://example.test",
            phone_vlm_api_key="key",
            phone_vlm_model="model",
            aux_provider="doubao",
            aux_base_url="https://ark.cn-beijing.volces.com/api/v3",
            aux_api_key="aux-key",
            aux_model="aux-model",
        ))


def test_apply_override_takes_effect_and_protects_local_fields():
    base_steps = 100
    snap = build_downlink_config(settings=_derived_doubao_settings(run_max_steps=base_steps))
    # 调一个执行字段 + 故意混入本机/敏感字段，验证只覆盖下发集
    snap = dict(snap)
    snap["run_max_steps"] = base_steps + 7
    snap["agent_token"] = "HACKED"
    snap["db_url"] = "HACKED"

    eff = set_runtime_override(snap)
    # 执行字段生效
    assert eff.run_max_steps == base_steps + 7
    assert get_settings().run_max_steps == base_steps + 7
    # 本机 / 敏感字段不被覆盖
    assert eff.agent_token != "HACKED"
    assert "HACKED" not in eff.db_url


def test_clear_override_reverts_to_local(monkeypatch):
    import ai_phone.config as cfg

    local = _derived_doubao_settings(run_max_steps=100)
    monkeypatch.setattr(cfg, "_base_settings", lambda: local)
    snap = dict(build_downlink_config(settings=_derived_doubao_settings(run_max_steps=100)))
    snap["run_max_steps"] = 3
    set_runtime_override(snap)
    assert get_settings().run_max_steps == 3
    clear_runtime_override()
    assert get_settings().run_max_steps != 3  # 回退本机基线


def test_get_settings_cache_clear_still_callable():
    # 历史调用点依赖 get_settings.cache_clear()，覆盖机制不能破坏它
    get_settings.cache_clear()


def test_vlm_loop_thresholds_refresh_on_override():
    """Server 下发的阈值，刷新后在 vlm_loop 模块常量生效；清除后回退。

    本测试会改写 vlm_loop 模块级常量，结束时恢复，避免污染同进程其它用例。
    """
    import ai_phone.agent.runner.vlm_loop as vl

    saved = {
        name: getattr(vl, name)
        for name in (
            "SAFETY_MAX_STEPS",
            "CLICK_STUCK_THRESHOLD",
            "ASSERTION_SYSTEM_TIMEOUT_SECONDS",
        )
    }
    try:
        # 无 override 时刷新应不改动（保持本机/monkeypatch 值）
        clear_runtime_override()
        vl._refresh_run_tuning_from_settings()
        base_steps = vl.SAFETY_MAX_STEPS

        snap = dict(build_downlink_config(settings=_derived_doubao_settings(run_max_steps=base_steps)))
        snap["run_max_steps"] = base_steps + 5
        snap["click_stuck_threshold"] = 9
        snap["assertion_timeout_sec"] = 123
        set_runtime_override(snap)
        vl._refresh_run_tuning_from_settings()
        assert vl.SAFETY_MAX_STEPS == base_steps + 5
        assert vl.CLICK_STUCK_THRESHOLD == 9
        assert vl.ASSERTION_SYSTEM_TIMEOUT_SECONDS == 123

        # 清除 override 后刷新守卫不再改动（直接 return）
        clear_runtime_override()
        vl._refresh_run_tuning_from_settings()
    finally:
        for name, value in saved.items():
            setattr(vl, name, value)


@pytest.mark.asyncio
async def test_agent_config_request_triggers_resend(monkeypatch):
    """M5 P1：Agent 发 MSG_AGENT_CONFIG_REQUEST（下发漏达补偿）→ Server 补发 MSG_AGENT_CONFIG。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ai_phone.server.hub import Hub
    from ai_phone.server.ws.agent_ws import _dispatch
    from ai_phone.shared import protocol as P
    import ai_phone.config as cfg

    monkeypatch.setattr(
        cfg,
        "build_downlink_config",
        lambda: {"phone_vlm_provider": "doubao", "run_max_steps": 100},
    )

    hub = Hub()
    socket = SimpleNamespace(send_json=AsyncMock())
    await hub.register_agent("agent-1", "test", "test", socket)
    await _dispatch(hub, None, "agent-1", {"type": P.MSG_AGENT_CONFIG_REQUEST})
    socket.send_json.assert_awaited_once()
    (msg,) = socket.send_json.await_args.args
    assert msg["type"] == P.MSG_AGENT_CONFIG
    assert isinstance(msg.get("config"), dict)  # 补发的是可下发配置快照
