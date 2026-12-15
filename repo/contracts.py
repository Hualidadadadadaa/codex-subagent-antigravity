"""Structured handoff contracts (`worker_done` and `grill_me`) with two-layer fallback parsing."""

from __future__ import annotations

import json
import re
from typing import Any

from git_ops import git_diff_stat_files, git_numstat_files

SUPPORTED_CONTRACTS = ("worker_done", "grill_me")

_DECISION_OPTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "label", "tradeoff", "recommended"],
    "properties": {
        "id": {"type": "string"},
        "label": {"type": "string"},
        "tradeoff": {"type": "string"},
        "recommended": {"type": "boolean"},
    },
}

WORKER_DONE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "contract",
        "status",
        "summary",
        "changed_files",
        "tests_run",
        "risks",
        "review_findings",
        "decision_question",
        "decision_options",
    ],
    "properties": {
        "contract": {"type": "string", "enum": ["worker_done"]},
        "status": {
            "type": "string",
            "enum": ["done", "blocked", "needs_review", "needs_decision", "failed"],
        },
        "summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
        "tests_run": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["command", "passed", "note"],
                "properties": {
                    "command": {"type": "string"},
                    "passed": {"type": "boolean"},
                    "note": {"type": "string"},
                },
            },
        },
        "risks": {"type": "array", "items": {"type": "string"}},
        "review_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "location", "issue", "suggestion"],
                "properties": {
                    "severity": {"type": "string", "enum": ["P0", "P1", "P2"]},
                    "location": {"type": "string"},
                    "issue": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
            },
        },
        "decision_question": {"type": "string"},
        "decision_options": {"type": "array", "items": _DECISION_OPTION_SCHEMA},
    },
}

GRILL_ME_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "contract",
        "phase",
        "topic",
        "verified_facts",
        "question",
        "options",
        "resolved_decisions",
        "decision_spec",
    ],
    "properties": {
        "contract": {"type": "string", "enum": ["grill_me"]},
        "phase": {"type": "string", "enum": ["interviewing", "aligned"]},
        "topic": {"type": "string"},
        "verified_facts": {"type": "array", "items": {"type": "string"}},
        "question": {"type": "string"},
        "options": {"type": "array", "items": _DECISION_OPTION_SCHEMA},
        "resolved_decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["decision", "choice", "rationale"],
                "properties": {
                    "decision": {"type": "string"},
                    "choice": {"type": "string"},
                    "rationale": {"type": "string"},
                },
            },
        },
        "decision_spec": {"type": "string"},
    },
}

WORKER_DONE_INSTRUCTIONS = (
    "【结构化交付契约 worker_done】\n"
    "完成后必须严格输出符合 JSON Schema 的单个 JSON 对象（contract 固定为 \"worker_done\"）：\n"
    "- status: done（已完成）/ needs_review（已改动待审查）/ needs_decision（遇关键分叉需人工拍板，正常结束本轮释放进程）/ blocked（阻塞）/ failed（失败）；\n"
    "- summary: 2~4 句高度凝练的核心结论；\n"
    "- changed_files: 实际修改或新增的文件相对路径列表（只读任务为空数组）；\n"
    "- tests_run: 实际执行过的验证命令及结果（未运行则为空数组）；\n"
    "- risks: 残留风险、边界假设或注意事项；\n"
    "- review_findings: 代码审查或自检发现的问题列表，severity 严格使用 P0（阻断）/ P1（高优）/ P2（建议）；\n"
    "- decision_question / decision_options: 仅当 status 为 needs_decision 时填写待决策问题和 2~4 个推荐选项，否则分别填 \"\" 与 []。"
)

GRILL_ME_INSTRUCTIONS = (
    "【Grill Me 深度需求拷问与设计对齐契约 grill_me】\n"
    "你的目标是像资深架构师一样对用户的需求/计划做步步紧逼的设计拷问，消除一切歧义后再动手写代码：\n"
    "1. 凡是能通过只读查看项目代码、配置或文档自行核实的事实，先自己查清楚并填入 verified_facts，绝不要浪费时间问用户；\n"
    "2. 沿着设计决策树，每轮只提出 1 个最关键、影响面最大的未决分叉问题（phase = \"interviewing\"），给出 2~4 个互斥清晰的选项（options），标明唯一推荐项（recommended = true）及各自权衡（tradeoff）；\n"
    "3. 每轮把用户已经拍板的决策累积记录到 resolved_decisions，不要重复询问已确定的问题；\n"
    "4. 当所有核心边界、数据流、异常处理与验收标准都已明确时，将 phase 设为 \"aligned\"，question 与 options 置空，并在 decision_spec 中输出一份清晰可执行的设计落地规格（Markdown）。\n"
    "5. 最终回复必须严格输出符合 JSON Schema 的单个 JSON 对象（contract 固定为 \"grill_me\"）。\n"
    "6. 在查文件、执行命令或思考过程中，严禁提前输出空的或未完成的中间草稿 JSON；仅在完成本轮核实后输出唯一一个最终 JSON 对象。"
)

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_TEST_CMD_RE = re.compile(r"\b(pytest|unittest|test_mcp|npm\s+test|vitest|jest|cargo\s+test|go\s+test|check-build)\b", re.IGNORECASE)


def normalize_contract(contract: str | None) -> str | None:
    if contract is None:
        return None
    name = contract.strip().lower()
    if not name:
        return None
    if name not in SUPPORTED_CONTRACTS:
        raise ValueError(f"Unsupported contract {contract!r}. Use one of: {', '.join(SUPPORTED_CONTRACTS)}.")
    return name


def apply_contract_defaults(
    contract: str | None,
    output_schema: dict[str, Any] | None,
    system_instructions: str | None,
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Resolve contract name into built-in output_schema and system_instructions."""
    name = normalize_contract(contract)
    if name is None:
        return None, output_schema, system_instructions
    if name == "worker_done":
        schema = output_schema if output_schema is not None else WORKER_DONE_SCHEMA
        guide = WORKER_DONE_INSTRUCTIONS
    else:
        schema = output_schema if output_schema is not None else GRILL_ME_SCHEMA
        guide = GRILL_ME_INSTRUCTIONS
    merged_instructions = (
        f"{system_instructions.strip()}\n\n{guide}" if system_instructions and system_instructions.strip() else guide
    )
    return name, schema, merged_instructions


def _parse_json_object(text: str | None) -> dict[str, Any] | None:
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    candidates = [stripped]
    match = _JSON_FENCE_RE.search(stripped)
    if match:
        candidates.append(match.group(1).strip())
    for raw in candidates:
        if not raw.startswith("{"):
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _normalize_options(items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items or [], start=1):
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "id": str(item.get("id") or f"O{idx}"),
                "label": str(item.get("label") or ""),
                "tradeoff": str(item.get("tradeoff") or ""),
                "recommended": bool(item.get("recommended")),
            }
        )
    return out


def extract_contract_card(final_message: str | None) -> tuple[str, dict[str, Any]] | None:
    """Layer-1 parser: parse strict structured `worker_done` or `grill_me` JSON."""
    data = _parse_json_object(final_message)
    if not data:
        return None

    kind = data.get("contract")
    if kind == "worker_done" or (
        kind is None
        and isinstance(data.get("summary"), str)
        and isinstance(data.get("review_findings"), list)
        and data.get("status") in {"done", "blocked", "needs_review", "needs_decision", "failed"}
    ):
        findings: list[dict[str, str]] = []
        counts = {"P0": 0, "P1": 0, "P2": 0}
        for item in data.get("review_findings") or []:
            if not isinstance(item, dict):
                continue
            sev = str(item.get("severity") or "P2").upper()
            if sev not in counts:
                sev = "P2"
            counts[sev] += 1
            findings.append(
                {
                    "severity": sev,
                    "location": str(item.get("location") or ""),
                    "issue": str(item.get("issue") or ""),
                    "suggestion": str(item.get("suggestion") or ""),
                }
            )
        tests_run: list[dict[str, Any]] = []
        for item in data.get("tests_run") or []:
            if not isinstance(item, dict):
                continue
            tests_run.append(
                {
                    "command": str(item.get("command") or ""),
                    "passed": bool(item.get("passed")),
                    "note": str(item.get("note") or ""),
                }
            )
        status = str(data.get("status") or "done")
        decision_options = _normalize_options(data.get("decision_options"))
        card = {
            "contract": "worker_done",
            "status": status,
            "summary": str(data.get("summary") or ""),
            "changed_files": [str(f) for f in (data.get("changed_files") or []) if f],
            "tests_run": tests_run,
            "risks": [str(r) for r in (data.get("risks") or []) if r],
            "review_findings": findings,
            "severity_counts": counts,
            "needs_rework": bool(counts["P0"] > 0 or counts["P1"] > 0 or status in {"blocked", "failed"}),
            "needs_decision": status == "needs_decision",
            "decision_question": str(data.get("decision_question") or ""),
            "decision_options": decision_options,
            "fallback_parsed": False,
        }
        return "worker_done", card

    if kind == "grill_me" or (
        kind is None
        and data.get("phase") in {"interviewing", "aligned"}
        and isinstance(data.get("resolved_decisions"), list)
    ):
        phase = str(data.get("phase") or "interviewing")
        decisions: list[dict[str, str]] = []
        for item in data.get("resolved_decisions") or []:
            if not isinstance(item, dict):
                continue
            decisions.append(
                {
                    "decision": str(item.get("decision") or ""),
                    "choice": str(item.get("choice") or ""),
                    "rationale": str(item.get("rationale") or ""),
                }
            )
        card = {
            "contract": "grill_me",
            "phase": phase,
            "waiting_for_user": phase == "interviewing",
            "topic": str(data.get("topic") or ""),
            "verified_facts": [str(f) for f in (data.get("verified_facts") or []) if f],
            "question": str(data.get("question") or ""),
            "options": _normalize_options(data.get("options")),
            "resolved_decisions": decisions,
            "decision_spec": str(data.get("decision_spec") or ""),
        }
        return "grill_me", card

    return None


def _build_fallback_worker_done(payload: dict[str, Any]) -> dict[str, Any]:
    """Layer-2 fallback parser when a `worker_done` run returns non-JSON or interrupted text."""
    changed: list[str] = []
    for item in payload.get("file_changes") or []:
        nested = item.get("changes") or item.get("files") if isinstance(item, dict) else [item]
        for entry in (nested if isinstance(nested, list) else [nested]):
            path = entry if isinstance(entry, str) else (entry.get("path") or entry.get("file_path") if isinstance(entry, dict) else "")
            if path and path not in changed:
                changed.append(str(path))
    if not changed and payload.get("cwd"):
        changed = git_diff_stat_files(payload["cwd"])

    raw_msg = str(payload.get("final_message") or "").strip()
    lines = [line for line in raw_msg.splitlines() if line.strip()]
    tail = "\n".join(lines[-15:]) if lines else ""
    if len(tail) > 2000:
        tail = tail[-2000:]
    if not tail:
        errs = [str(e) for e in (payload.get("errors") or []) if e]
        tail = f"任务未输出最终文本（错误：{'; '.join(errs[:3])}）" if errs else "任务结束，未产生结构化摘要。"

    tests_run: list[dict[str, Any]] = []
    for cmd in payload.get("commands_run") or []:
        if not isinstance(cmd, dict):
            continue
        inv = str(cmd.get("command") or "")
        if _TEST_CMD_RE.search(inv):
            exit_code = cmd.get("exit_code")
            tests_run.append(
                {
                    "command": inv[:240],
                    "passed": exit_code == 0,
                    "note": f"exit={exit_code}" if exit_code is not None else str(cmd.get("status") or ""),
                }
            )

    ok = bool(payload.get("ok"))
    status = "done" if ok else ("blocked" if payload.get("status") == "cancelled" else "failed")
    risks = ["子代理输出不符合标准 JSON，已由降级解析器自动提炼末尾 15 行摘要与变更文件。"]
    for err in (payload.get("errors") or [])[:3]:
        if err:
            risks.append(str(err))

    return {
        "contract": "worker_done",
        "status": status,
        "summary": tail,
        "changed_files": changed,
        "tests_run": tests_run,
        "risks": risks,
        "review_findings": [],
        "severity_counts": {"P0": 0, "P1": 0, "P2": 0},
        "needs_rework": not ok,
        "needs_decision": False,
        "decision_question": "",
        "decision_options": [],
        "fallback_parsed": True,
    }


def _compact_summary_text(text: str | None, *, max_sentences: int = 3, max_chars: int = 360) -> str:
    """Trim free-form text to 1~3 concise sentences without code fences or raw diffs."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned_lines: list[str] = []
    in_fence = False
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if s.startswith(("diff --git ", "@@ ", "+++ ", "--- ")):
            continue
        if s:
            cleaned_lines.append(s)
    joined = " ".join(cleaned_lines)
    if not joined:
        joined = " ".join(raw.split())
    sentences = [seg.strip() for seg in re.split(r"(?<=[。！？.!?])\s+", joined) if seg.strip()]
    picked = " ".join(sentences[:max_sentences]) if sentences else joined
    if len(picked) > max_chars:
        picked = picked[: max_chars - 1].rstrip() + "…"
    return picked


def _normalize_short_status(
    raw_status: str | None,
    *,
    mode: str | None = None,
    stage: str | None = None,
    ok: bool | None = None,
    needs_action: bool = False,
    card: dict[str, Any] | None = None,
) -> str:
    st = str(raw_status or "").strip().lower()
    st_stage = str(stage or "").strip().lower()
    st_mode = str(mode or "").strip().lower()
    if st == "reviewing" or (st == "running" and (st_mode == "review" or st_stage == "review")):
        return "reviewing"
    if st == "running":
        return "running"
    if (
        needs_action
        or st in ("needs_action", "needs_decision", "blocked", "review_incomplete")
        or (isinstance(card, dict) and card.get("status") in ("needs_decision", "blocked"))
        or (isinstance(card, dict) and card.get("contract") == "grill_me" and card.get("waiting_for_user"))
    ):
        return "needs_action"
    if st in ("completed", "done") or (ok is True and st not in ("failed", "cancelled", "error")):
        return "done"
    return "failed"


def _extract_changed_paths(payload: dict[str, Any], card: dict[str, Any] | None = None) -> list[str]:
    paths: list[str] = []
    if isinstance(card, dict):
        for p in card.get("changed_files") or []:
            s = str(p or "").strip()
            if s and s not in paths:
                paths.append(s)
    for item in payload.get("file_changes") or []:
        nested = item.get("changes") or item.get("files") if isinstance(item, dict) else [item]
        for entry in (nested if isinstance(nested, list) else [nested]):
            path = (
                entry
                if isinstance(entry, str)
                else (entry.get("path") or entry.get("file_path") if isinstance(entry, dict) else "")
            )
            s = str(path or "").strip()
            if s and s not in paths:
                paths.append(s)
    return paths


def build_short_view(
    payload: dict[str, Any],
    *,
    run_id: str | None = None,
    status: str | None = None,
    mode: str | None = None,
    stage: str | None = None,
    cwd: str | None = None,
    summary: str | None = None,
    changed_files: list[str] | None = None,
    next_step: str | None = None,
) -> dict[str, Any]:
    """Build an Orca-style minimalist 4-element Short View telegram receipt."""
    card = payload.get("handoff_card") or payload.get("grill_me") or payload.get("writer_handoff")
    if not isinstance(card, dict):
        card = None

    eff_run_id = str(run_id or payload.get("run_id") or payload.get("writer_subagent_id") or "")
    eff_sid = str(payload.get("subagent_id") or payload.get("writer_subagent_id") or "")
    eff_mode = mode or payload.get("mode")
    eff_stage = stage or payload.get("stage")
    eff_needs_action = bool(payload.get("needs_action") or payload.get("circuit_breaker_tripped"))
    norm_status = _normalize_short_status(
        status or payload.get("status"),
        mode=eff_mode,
        stage=eff_stage,
        ok=payload.get("ok"),
        needs_action=eff_needs_action,
        card=card,
    )

    eff_summary = _compact_summary_text(summary)
    if not eff_summary and isinstance(card, dict):
        if card.get("contract") == "grill_me":
            eff_summary = _compact_summary_text(
                card.get("question") or card.get("topic") or ("设计已对齐，已输出 decision_spec。" if card.get("phase") == "aligned" else "")
            )
        else:
            eff_summary = _compact_summary_text(card.get("summary"))
    if not eff_summary:
        if payload.get("error"):
            eff_summary = _compact_summary_text(payload.get("error"))
        elif payload.get("errors"):
            eff_summary = _compact_summary_text("; ".join(str(e) for e in (payload.get("errors") or [])[:2]))
        elif payload.get("final_message"):
            eff_summary = _compact_summary_text(payload.get("final_message"))
        elif norm_status in ("running", "reviewing"):
            progress = payload.get("progress") if isinstance(payload.get("progress"), dict) else {}
            phase = progress.get("phase") or eff_mode or "working"
            eff_summary = f"子代理正在后台执行（阶段：{phase}）。"
        else:
            eff_summary = "任务已结束，详情请在右侧 Codex Subagents 面板查看。"

    diag = payload.get("upstream_diagnostics") if isinstance(payload.get("upstream_diagnostics"), dict) else {}
    route = payload.get("magpie_route") if isinstance(payload.get("magpie_route"), dict) else {}
    route_trace = str(route.get("trace") or "").strip()
    if route_trace and (norm_status in ("failed", "needs_action") or diag.get("reconnect_count")):
        note = f"（路由：{route_trace}）"
        if len(eff_summary) + len(note) <= 360:
            eff_summary = f"{eff_summary}{note}"

    eff_cwd = cwd or payload.get("cwd")
    raw_paths = list(changed_files) if changed_files is not None else _extract_changed_paths(payload, card)
    if eff_cwd and raw_paths:
        eff_files = git_numstat_files(eff_cwd, raw_paths)
    elif raw_paths:
        eff_files = [str(p) for p in raw_paths[:30]]
    else:
        eff_files = []

    eff_next = next_step
    if not eff_next:
        primary_hint = str(diag.get("primary_hint") or "").strip()
        if norm_status in ("running", "reviewing"):
            eff_next = (
                f"调用 codex_poll('{eff_run_id}') 查看进度，或 codex_wait(['{eff_run_id}']) 等待完成。"
                if eff_run_id
                else "调用 codex_poll 或 codex_wait 等待子代理完成。"
            )
        elif norm_status == "needs_action":
            if isinstance(card, dict) and card.get("contract") == "grill_me" and card.get("waiting_for_user"):
                eff_next = f"请向用户呈现本轮分叉问题，确认后调用 codex_send('{eff_sid}', ...) 继续下一轮对齐。"
            elif payload.get("circuit_breaker_tripped"):
                eff_next = "异构写-审-修已达熔断上限，请向用户呈报未解决的 P0/P1 分歧并由用户裁决。"
            elif str(payload.get("status") or "").lower() == "review_incomplete":
                eff_next = "审查员未返回符合严格 worker_done 契约的有效审查报告（Fail-Closed 已阻止误判通过），请在右侧面板查看原始输出或重新派发审查。"
            elif eff_stage == "verify":
                eff_next = f"本地 verify_cmd 自检连续失败，请检查报错摘要后决定人工介入或续跑 codex_send('{eff_sid}', ...)。"
            elif isinstance(card, dict) and card.get("needs_decision"):
                eff_next = f"子代理需要人工决策，请把 decision_question/options 呈现给用户后调用 codex_send('{eff_sid}', ...) 续跑。"
            elif primary_hint:
                eff_next = primary_hint
            else:
                eff_next = "请检查 Magpie 路由/配额或报错摘要，必要时在右侧面板换模型续跑。"
        elif norm_status == "done":
            if eff_stage == "completed":
                eff_next = "写-审-修闭环已通过，直接向用户汇报结论与变更文件（如有 P2 建议可附在末尾）。"
            elif eff_files and payload.get("sandbox") in ("workspace-write", "danger-full-access"):
                eff_next = "代码已修改完成，按规范触发异构只读审查，或在右侧面板审阅 Diff。"
            else:
                eff_next = "任务已完成，向用户汇报核心结论；完整日志可在右侧 Codex Subagents 面板查看。"
        else:
            if primary_hint:
                eff_next = primary_hint
            else:
                eff_next = (
                    f"检查错误摘要并在右侧面板查看详情，必要时调用 codex_send('{eff_sid}', ...) 续跑修复。"
                    if eff_sid
                    else "检查错误摘要并在右侧 Codex Subagents 面板查看详细日志。"
                )

    return {
        "run_id": eff_run_id,
        "status": norm_status,
        "summary": eff_summary,
        "changed_files": eff_files,
        "next_step": eff_next,
    }


def enrich_run_payload(
    payload: dict[str, Any],
    *,
    contract: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Attach parsed structured cards, slim bulky trace fields, and emit Orca Short View."""
    extracted = extract_contract_card(payload.get("final_message"))
    if extracted is None and contract == "worker_done":
        extracted = ("worker_done", _build_fallback_worker_done(payload))

    enriched = dict(payload)
    if extracted is not None:
        kind, card = extracted
        enriched["contract"] = kind
        if kind == "worker_done":
            enriched["handoff_card"] = card
        else:
            enriched["grill_me"] = card

    enriched["short_view"] = build_short_view(enriched, mode=mode)

    if contract is not None:
        enriched["commands_summary"] = {
            "count": len(enriched.get("commands_run") or []),
            "failed": sum(
                1
                for cmd in (enriched.get("commands_run") or [])
                if isinstance(cmd, dict) and cmd.get("exit_code") not in (None, 0)
            ),
        }
        for bulky_key in ("reasoning", "messages", "intermediate_messages", "commands_run", "stderr_tail"):
            enriched.pop(bulky_key, None)
        if enriched.get("file_changes"):
            enriched["file_changes"] = [{"path": p} for p in _extract_changed_paths(enriched, enriched.get("handoff_card"))]
        enriched["detail_hint"] = "完整思考过程、终端输出与 Diff 已保留在右侧 Codex Subagents 面板。"
    return enriched
