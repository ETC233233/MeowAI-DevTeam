"""Honest client entrypoint capability matrix and strict no-silent-fallback validation.

Guarantees:
1. Separates `chatgpt_desktop_session` (current ChatGPT/Codex desktop conversation)
   from `codex_cli_exec` (local `codex.exe exec` subprocess), and separates
   `deepseek_harness_webhook` (`dsh --profile wake`) from `deepseek_harness_headless`
   (`dsh --profile headless`).
2. Explicitly marks which capabilities are live-verified vs CLI/source-confirmed vs
   pending vs unsupported.
3. Rejects unsupported operations or model/effort combinations cleanly with machine
   error codes — NEVER silently switches entrypoint or silently drops/changes effort.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from .profiles import ASTRA_ID

OPENAI_CLIENT_MODELS = ("gpt-6.2-sol", ASTRA_ID, "gpt-6-luna")

CAPABILITY_KEYS = (
    "active_wake",
    "resume_session",
    "new_session",
    "select_model",
    "select_effort",
    "messaging",
    "status_read",
    "param_evidence",
)

CLIENT_ENTRYPOINTS: dict[str, dict[str, Any]] = {
    "antigravity_agentapi": {
        "entrypoint_id": "antigravity_agentapi",
        "client_app": "antigravity",
        "label": "Antigravity (agentapi)",
        "execution_mode": "interactive_session",
        "can_background_spawn": False,
        "needs_active_session": True,
        "badge_label": "💬 会话接单",
        "supported_models": ("gemini-neon", "gemini-hydrogen", "gemini-carbon"),
        "capabilities": {
            "active_wake": {"supported": True, "verification": "verified_live", "note": "agentapi send-message / new-conversation 已实机验证"},
            "resume_session": {"supported": True, "verification": "verified_live", "note": "按 conversation_id 续发已实机验证"},
            "new_session": {"supported": True, "verification": "verified_live", "note": "agentapi new-conversation --model=... 已实机验证"},
            "select_model": {"supported": True, "verification": "verified_live", "note": "精确模型 ID（如 gemini-4-neon-high / gemini-4-hydrogen-medium）实机已验"},
            "select_effort": {"supported": True, "verification": "verified_live", "note": "通过精确模型 ID 携带档位，偏差按实记录"},
            "messaging": {"supported": True, "verification": "verified_live", "note": "agentapi send-message（无对方回执，诚实标 SENT）"},
            "status_read": {"supported": True, "verification": "verified_live", "note": "只读 transcript.jsonl（零 raw thinking）"},
            "param_evidence": {"supported": True, "verification": "verified_live", "note": "按精确 dispatch_id 锚点核对 transcript.jsonl model 字段"},
        },
    },
    "chatgpt_desktop_session": {
        "entrypoint_id": "chatgpt_desktop_session",
        "client_app": "chatgpt",
        "label": "当前 ChatGPT/Codex 桌面主会话",
        "execution_mode": "interactive_session",
        "can_background_spawn": False,
        "needs_active_session": True,
        "badge_label": "💬 会话接单",
        "supported_models": OPENAI_CLIENT_MODELS,
        "capabilities": {
            "active_wake": {
                "supported": False,
                "verification": "pending",
                "note": "当前桌面主会话无已验证外部自动唤醒入口；绝不将 MCP 入箱、轮询或新起 codex exec 进程冒充为当前会话唤醒",
            },
            "resume_session": {"supported": False, "verification": "unsupported", "note": "桌面主会话不支持外部接续控制"},
            "new_session": {"supported": False, "verification": "unsupported", "note": "桌面主会话不支持外部新建会话（禁止静默切至 codex_cli_exec）"},
            "select_model": {"supported": False, "verification": "unsupported", "note": "桌面主会话不支持外部切换模型（禁止静默改入口）"},
            "select_effort": {"supported": False, "verification": "unsupported", "note": "桌面主会话不支持外部切换档位（禁止静默降档）"},
            "messaging": {"supported": True, "verification": "verified_live", "note": "MCP poll/ack/reply-to-source 真机往返已验收"},
            "status_read": {"supported": True, "verification": "verified_live", "note": "CodexTranscriptReader 只读选定 rollout-*.jsonl"},
            "param_evidence": {"supported": True, "verification": "verified_live", "note": "rollout-*.jsonl turn_context.model / effort（零 encrypted_content）"},
        },
    },
    "codex_cli_exec": {
        "entrypoint_id": "codex_cli_exec",
        "client_app": "chatgpt",
        "label": "本地 Codex CLI (codex.exe exec)",
        "execution_mode": "background_headless",
        "can_background_spawn": True,
        "needs_active_session": False,
        "badge_label": "⚡ 后台直跑",
        "supported_models": OPENAI_CLIENT_MODELS,
        "model_efforts": {
            "gpt-6.2-sol": ("low", "medium", "high", "xhigh", "max", "ultra"),
            ASTRA_ID: ("low", "medium", "high", "xhigh", "max", "ultra"),
            "gpt-6-luna": ("low", "medium", "high", "xhigh", "max"),
        },
        "capabilities": {
            "active_wake": {"supported": True, "verification": "cli_confirmed", "note": "codex.exe exec 非交互拉起，与桌面主会话严格区分"},
            "resume_session": {"supported": True, "verification": "cli_confirmed", "note": "codex.exe exec resume <session_id>"},
            "new_session": {"supported": True, "verification": "cli_confirmed", "note": "codex.exe exec（非 ephemeral 模式落盘 rollout-*.jsonl）"},
            "select_model": {"supported": True, "verification": "cli_confirmed", "note": "codex exec -m <model>"},
            "select_effort": {"supported": True, "verification": "cli_confirmed", "note": "codex exec -c model_reasoning_effort=<effort>"},
            "messaging": {"supported": True, "verification": "cli_confirmed", "note": "通过 Mcp-MeowAI.py claim_task / submit_report"},
            "status_read": {"supported": True, "verification": "cli_confirmed", "note": "--json 事件流 + rollout-*.jsonl 只读"},
            "param_evidence": {"supported": True, "verification": "cli_confirmed", "note": "rollout-*.jsonl turn_context.model / effort；无法核实时记 UNKNOWN"},
        },
    },
    "deepseek_harness_webhook": {
        "entrypoint_id": "deepseek_harness_webhook",
        "client_app": "deepseek_harness",
        "label": "DeepSeek Harness (Webhook / dsh --profile wake)",
        "execution_mode": "background_webhook",
        "can_background_spawn": True,
        "needs_active_session": False,
        "badge_label": "⚡ 后台触发",
        "supported_models": ("deepseek-v4.1-flash-1017",),
        "capabilities": {
            "active_wake": {"supported": True, "verification": "source_confirmed", "note": "@deepseek-ai/dsh-webhook webhookRuntime.dispatch"},
            "resume_session": {"supported": False, "verification": "unsupported", "note": "dsh-webhook 源码仅新建 webhook-<uuid> 根会话，不支持接续旧会话"},
            "new_session": {"supported": True, "verification": "source_confirmed", "note": "createWebhookSession 新建根会话"},
            "select_model": {"supported": True, "verification": "source_confirmed", "note": "WebhookModelSelection {provider, model, maxTokens?}"},
            "select_effort": {"supported": False, "verification": "unsupported", "note": "WebhookModelSelection 不支持单次 reasoningEffort（禁止静默丢弃档位，需改用 headless 或明确请示）"},
            "messaging": {"supported": True, "verification": "source_confirmed", "note": "MCP claim_task / submit_report"},
            "status_read": {"supported": True, "verification": "verified_live", "note": "DeepSeekZstdTranscriptReader 只读增量解析（零 raw reasoning）"},
            "param_evidence": {"supported": True, "verification": "verified_live", "note": "session.v4.jsonl.zstd model/selection"},
        },
    },
    "deepseek_harness_desktop": {
        "entrypoint_id": "deepseek_harness_desktop",
        "client_app": "deepseek_harness",
        "label": "DeepSeek Harness (桌面客户端原生融合)",
        "execution_mode": "desktop_fused",
        "can_background_spawn": True,
        "needs_active_session": False,
        "badge_label": "🖥️ 桌面原生融合",
        "supported_models": ("deepseek-v4.1-flash-1017",),
        "model_efforts": {
            "deepseek-v4.1-flash-1017": ("low", "medium", "high"),
        },
        "capabilities": {
            "active_wake": {"supported": True, "verification": "source_confirmed", "note": "Cordis 桌面插件直连 8770 队列，直接在运行中的 DeepSeek Harness 桌面端新建会话并复用桌面账号"},
            "resume_session": {"supported": True, "verification": "source_confirmed", "note": "sessionController.resolveAgent + prompt 续跑指定桌面会话"},
            "new_session": {"supported": True, "verification": "source_confirmed", "note": "sessionController.create({cwd: worktree}) + rename，桌面侧边栏实时可见"},
            "select_model": {"supported": True, "verification": "source_confirmed", "note": "sessionController.selectModel 精确切换 provider / model"},
            "select_effort": {"supported": True, "verification": "source_confirmed", "note": "sessionController.selectModel 精确设置 reasoningEffort（low/medium/high）"},
            "messaging": {"supported": True, "verification": "source_confirmed", "note": "sessionController.prompt + wait 回传结构化公开正文 + MCP 绑定"},
            "status_read": {"supported": True, "verification": "verified_live", "note": "DeepSeekZstdTranscriptReader 只读增量解析（零 raw reasoning）"},
            "param_evidence": {"supported": True, "verification": "verified_live", "note": "session.v4.jsonl.zstd model/selection（provider/model/reasoningEffort）；无法核实时记 UNKNOWN"},
        },
    },
    "deepseek_harness_headless": {
        "entrypoint_id": "deepseek_harness_headless",
        "client_app": "deepseek_harness",
        "label": "DeepSeek Harness (Headless CLI / dsh --profile headless)",
        "execution_mode": "background_headless",
        "can_background_spawn": True,
        "needs_active_session": False,
        "badge_label": "⚡ 后台直跑",
        "supported_models": ("deepseek-v4.1-flash-1017",),
        "model_efforts": {
            "deepseek-v4.1-flash-1017": ("low", "medium", "high"),
        },
        "capabilities": {
            "active_wake": {"supported": True, "verification": "cli_confirmed", "note": "dsh --profile headless --json --permission-mode <preset> --approval-policy never"},
            "resume_session": {"supported": True, "verification": "cli_confirmed", "note": "dsh --profile headless --session-id <id>"},
            "new_session": {"supported": True, "verification": "cli_confirmed", "note": "dsh --profile headless 新建持久化会话"},
            "select_model": {"supported": True, "verification": "cli_confirmed", "note": "--patch 覆盖 agent-default-model.provider / model"},
            "select_effort": {"supported": True, "verification": "cli_confirmed", "note": "--patch 覆盖 agent-default-model.reasoningEffort（low/medium/high）"},
            "messaging": {"supported": True, "verification": "cli_confirmed", "note": "MCP claim_task / submit_report + --json 事件流"},
            "status_read": {"supported": True, "verification": "verified_live", "note": "DeepSeekZstdTranscriptReader 只读增量解析（零 raw reasoning）"},
            "param_evidence": {"supported": True, "verification": "verified_live", "note": "session.v4.jsonl.zstd model/selection（provider/model/reasoningEffort）；无法核实时记 UNKNOWN"},
        },
    },
}


def list_client_capabilities() -> dict[str, Any]:
    """Return the full read-only client capability matrix for API/UI rendering."""
    entrypoints = []
    for entry in CLIENT_ENTRYPOINTS.values():
        item = deepcopy(entry)
        item["supported_models"] = list(entry["supported_models"])
        if "model_efforts" in entry:
            item["model_efforts"] = {k: list(v) for k, v in entry["model_efforts"].items()}
        entrypoints.append(item)
    return {
        "schema_version": "1",
        "no_silent_fallback": True,
        "entrypoints": entrypoints,
    }


def validate_client_entrypoint(
    entrypoint_id: str,
    *,
    required_capabilities: tuple[str, ...] = (),
    model_id: str | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    """Validate entrypoint capabilities and model/effort strictly without silent fallback.

    Raises ValueError formatted as `<CODE>:<detail>` on any violation.
    """
    eid = (entrypoint_id or "").strip()
    entry = CLIENT_ENTRYPOINTS.get(eid)
    if entry is None:
        raise ValueError(f"ENTRYPOINT_UNKNOWN:未知客户端入口 {eid}")

    caps = entry["capabilities"]
    for cap in required_capabilities:
        info = caps.get(cap)
        if not info or not info.get("supported"):
            note = (info or {}).get("note") or f"{eid} 不支持能力 {cap}"
            raise ValueError(
                f"CAPABILITY_UNSUPPORTED:客户端入口 {eid} 不支持 {cap}（禁止静默切换其他入口或降档）：{note}"
            )

    if model_id:
        norm_model = model_id.strip().lower()
        if norm_model not in entry["supported_models"]:
            raise ValueError(
                f"UNSUPPORTED_MODEL_FOR_ENTRYPOINT:客户端入口 {eid} 不支持模型 {norm_model}（禁止静默切换入口）"
            )
        if effort is not None and effort.strip():
            norm_effort = effort.strip().lower()
            if not caps.get("select_effort", {}).get("supported"):
                note = caps.get("select_effort", {}).get("note") or ""
                raise ValueError(
                    f"CAPABILITY_UNSUPPORTED:客户端入口 {eid} 不支持指定档位 {norm_effort}（禁止静默丢弃或降档）：{note}"
                )
            model_efforts = entry.get("model_efforts")
            if isinstance(model_efforts, dict) and norm_model in model_efforts:
                if norm_effort not in model_efforts[norm_model]:
                    raise ValueError(
                        f"UNSUPPORTED_EFFORT_FOR_ENTRYPOINT:客户端入口 {eid} 的模型 {norm_model} 不支持档位 {norm_effort}"
                    )

    return deepcopy(entry)
