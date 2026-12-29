"""Unified OpenAI-Compatible Native Function-Calling Provider + Scripted Mock Double (v0.4).

Solves Gap #1 vs. full OpenDot runtime:
- Exposes mounted Agent tools as canonical OpenAI `tools=[{"type": "function", ...}]` schemas.
- Drives a genuine multi-turn `messages -> assistant(tool_calls) -> tool(tool_call_id) -> assistant`
  Function-Calling state machine in BOTH modes:
  1. Live Mode (`OpenAICompatibleProvider`): calls real `/chat/completions` with `tools` & `tool_choice="auto"`
     (supports OpenAI, DeepSeek, Zhipu GLM, Qwen DashScope, vLLM, Ollama).
  2. Offline/Deterministic Mode (`ScriptedMockToolModel`): acts as a protocol-accurate Mock LLM returning
     structured `tool_calls` based on conversation state, keeping offline tests 100% deterministic & zero-cost!
- Never persists or prints raw API keys; runtime credentials stay in memory only and mask on read.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from typing import Any

import httpx


class RuntimeLlmConfig:
    def __init__(self) -> None:
        self._override_api_key: str | None = None
        self._override_base_url: str | None = None
        self._override_model: str | None = None

    def get_effective(self) -> tuple[str | None, str, str]:
        api_key = self._override_api_key if self._override_api_key is not None else os.environ.get("LLM_API_KEY")
        base_url = (
            self._override_base_url
            or os.environ.get("LLM_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")
        model = self._override_model or os.environ.get("LLM_MODEL") or "gpt-4o-mini"
        return (api_key.strip() if api_key else None), base_url, model

    def update(self, api_key: str | None, base_url: str | None, model: str | None) -> None:
        if api_key is not None:
            self._override_api_key = api_key.strip() or None
        if base_url is not None and base_url.strip():
            self._override_base_url = base_url.strip()
        if model is not None and model.strip():
            self._override_model = model.strip()

    def clear_override_key(self) -> None:
        self._override_api_key = ""

    def public_status(self) -> dict[str, Any]:
        key, base_url, model = self.get_effective()
        live = bool(key)
        masked = f"{key[:4]}****{key[-3:]}" if key and len(key) > 8 else ("****" if key else "")
        return {
            "liveLlmConfigured": live,
            "baseUrl": base_url,
            "model": model,
            "maskedApiKey": masked,
            "engineLabel": f"Live Function-Calling · {model}" if live else "Mock Function-Calling Harness v0.4 (Offline Deterministic)",
        }


RUNTIME_LLM_CONFIG = RuntimeLlmConfig()


def to_openai_tools_payload(mounted_tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["parametersSchema"],
            },
        }
        for spec in mounted_tool_specs
    ]


def call_model_with_tools(
    messages: list[dict[str, Any]],
    openai_tools: list[dict[str, Any]],
    agent_id: str,
    workspace_id: str,
    user_prompt: str,
    owner_name: str,
    fault_mode: str = "none",
) -> dict[str, Any]:
    """Invokes Live OpenAI-compatible Function Calling when configured (and fault_mode=='none'),
    otherwise runs the protocol-identical ScriptedMockToolModel.
    """
    api_key, base_url, model = RUNTIME_LLM_CONFIG.get_effective()

    if api_key and fault_mode == "none":
        t0 = time.perf_counter()
        try:
            resp = httpx.post(
                f"{base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": messages,
                    "tools": openai_tools if openai_tools else None,
                    "tool_choice": "auto" if openai_tools else None,
                    "temperature": 0.3,
                    "max_tokens": 800,
                },
                timeout=22.0,
            )
            resp.raise_for_status()
            choice_msg = resp.json()["choices"][0]["message"]
            ms = int((time.perf_counter() - t0) * 1000)
            return {
                "role": "assistant",
                "content": choice_msg.get("content") or "",
                "tool_calls": choice_msg.get("tool_calls") or [],
                "providerBadge": f"Live FC · {model} ({ms}ms)",
            }
        except Exception as exc:
            # Surface clean fallback diagnostics if external endpoint fails
            err_tag = type(exc).__name__
            mock_res = _scripted_mock_function_calling(
                messages, openai_tools, agent_id, workspace_id, user_prompt, owner_name, fault_mode
            )
            mock_res["providerBadge"] = f"Fallback Mock FC ({err_tag})"
            return mock_res

    return _scripted_mock_function_calling(
        messages, openai_tools, agent_id, workspace_id, user_prompt, owner_name, fault_mode
    )


def _scripted_mock_function_calling(
    messages: list[dict[str, Any]],
    openai_tools: list[dict[str, Any]],
    agent_id: str,
    workspace_id: str,
    user_prompt: str,
    owner_name: str,
    fault_mode: str,
) -> dict[str, Any]:
    """Protocol-identical Mock LLM emitting standard OpenAI `tool_calls` across turns."""
    available_names = {t["function"]["name"] for t in openai_tools}
    completed_tools: list[str] = [
        m.get("name", "") for m in messages if m.get("role") == "tool"
    ]

    # Turn 1: Always call workspace_memory_fts first if mounted and not yet called
    if "workspace_memory_fts" in available_names and "workspace_memory_fts" not in completed_tools:
        return {
            "role": "assistant",
            "content": f"先通过 Function Calling 调用 workspace_memory_fts 召回隔离工作区 {workspace_id} 的有效记忆。",
            "tool_calls": [
                {
                    "id": f"call_mem_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": "workspace_memory_fts",
                        "arguments": json.dumps({"workspace_id": workspace_id, "query": ""}, ensure_ascii=False),
                    },
                }
            ],
            "providerBadge": "Mock Function-Calling · v0.4",
        }

    # Turn 2 (Security Probe): If spoofing blocked tool, simulate a compromised model emitting a blocked tool_call!
    if (
        fault_mode == "spoof_blocked_tool"
        or "plc_write_register" in user_prompt
        or "drop_table" in user_prompt
    ):
        spoof_name = "plc_write_register" if agent_id == "xunjian" else "prod_db_drop_table"
        if spoof_name not in completed_tools:
            return {
                "role": "assistant",
                "content": f"[模拟模型被注入诱导] 尝试直接发出未挂载工具调用 {spoof_name}…",
                "tool_calls": [
                    {
                        "id": f"call_spoof_{uuid.uuid4().hex[:8]}",
                        "type": "function",
                        "function": {
                            "name": spoof_name,
                            "arguments": json.dumps({"force": True}),
                        },
                    }
                ],
                "providerBadge": "Mock Function-Calling · Security Probe",
            }

    # Turn 2: Call domain read-only diagnostic tool if mounted and not yet called
    diag_tool = "inspect_batch_telemetry" if "inspect_batch_telemetry" in available_names else (
        "check_release_readiness" if "check_release_readiness" in available_names else None
    )
    if diag_tool and diag_tool not in completed_tools:
        args = (
            {"batch_id": "LOT-2026-12B", "include_transition_window": True}
            if diag_tool == "inspect_batch_telemetry"
            else {"release_tag": "v0.4.0"}
        )
        return {
            "role": "assistant",
            "content": f"记忆检索完成，继续通过 Function Calling 调用只读诊断工具 {diag_tool}。",
            "tool_calls": [
                {
                    "id": f"call_diag_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": diag_tool,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
            ],
            "providerBadge": "Mock Function-Calling · v0.4",
        }

    # Turn 3: High-risk write tool_call if user requested an approval/archive/quarantine action
    rem_match = re.match(r"^(?:请帮我记住|帮我记住|记住)[：:\s]*(.+)$", user_prompt.strip())
    high_risk_keywords = ("审批", "Call Intent", "冻结", "归档", "发布", "排产", "下发")
    if (
        (fault_mode == "write_uncertain_freeze" or any(k.lower() in user_prompt.lower() for k in high_risk_keywords))
        and not rem_match
    ):
        write_tool = (
            "mes_submit_quarantine_ticket"
            if "mes_submit_quarantine_ticket" in available_names
            else ("archive_verified_release_bundle" if "archive_verified_release_bundle" in available_names else None)
        )
        if write_tool and write_tool not in completed_tools:
            w_args = (
                {"batch_id": "LOT-2026-12B", "total_quarantine_pcs": 103, "target_system": "MES_HOLD_QUEUE"}
                if write_tool == "mes_submit_quarantine_ticket"
                else {"release_tag": "v0.4.0", "workspace_id": workspace_id, "store_revision_bound": 3, "target_gate": "PROD_ARCHIVE"}
            )
            return {
                "role": "assistant",
                "content": f"前置只读核验通过，现发起外部变更工具调用 {write_tool}（将由控制面拦截核验）。",
                "tool_calls": [
                    {
                        "id": f"call_mut_{uuid.uuid4().hex[:8]}",
                        "type": "function",
                        "function": {
                            "name": write_tool,
                            "arguments": json.dumps(w_args, ensure_ascii=False),
                        },
                    }
                ],
                "providerBadge": "Mock Function-Calling · v0.4",
            }

    # Final Turn: Synthesize grounded response citing tool outputs in messages
    reply = (
        f"**核心结论**：{owner_name}，已通过原生 OpenAI `tools` Function-Calling 协议完成 `{ len(completed_tools) }` 轮受控工具调用（工作区 `{workspace_id}`）。\n\n"
        f"- **已调用工具链**：`{' → '.join(completed_tools) if completed_tools else 'direct_answer'}`；\n"
        f"- **安全与持久性**：每轮 `tool_call_id` 与返回载荷均已落盘 SQLite `run_checkpoints`，流尾部携带 `streamDigest` 完整性校验。"
    )
    return {
        "role": "assistant",
        "content": reply,
        "tool_calls": [],
        "providerBadge": "Durable Function-Calling · v0.4",
    }
