"""Codex Subagent MCP Server.

Exposes the local Codex CLI as stateful, high-precision subagents with:
- Structured context handoff (role, system instructions, extra context, files, images, JSON schema)
- Dynamic model & reasoning effort discovery and per-turn switching
- Full multi-turn conversation continuity (resume) and context branching (fork)
- Synchronous and parallel background execution (spawn/send/fork/review + poll/wait/cancel)
- Persistent subagent registry & native Codex session inspection
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import typing
import urllib.parse
import uuid
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import anyio
import anyio.lowlevel
import mcp.types as mcp_types
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx
from mcp.server.session import ServerSession
from mcp.shared.context import RequestContext
from mcp.shared.exceptions import McpError
from mcp.shared.session import RequestResponder
from pydantic import ValidationError

try:
    from mcp.shared.message import SessionMessage
except ImportError:  # MCP 1.2 transports carry bare JSONRPCMessage objects.
    SessionMessage = None

from codex_runner import (
    DEFAULT_EFFORT,
    DEFAULT_SANDBOX,
    DEFAULT_TIMEOUT,
    CodexEventAccumulator,
    CodexRunResult,
    build_handoff_prompt,
    classify_upstream_warnings,
    delete_codex_session,
    execute_codex,
    fetch_magpie_route,
    kill_process_tree,
    list_available_models,
    pick_failover_model,
    redact_secrets,
    resolve_model,
    resolve_effective_add_dirs,
    resolve_run_path,
    validate_run_options,
)
from contracts import apply_contract_defaults, build_short_view, enrich_run_payload
from git_ops import (
    cleanup_orphan_worktrees,
    git_diff_stat_files,
    inspect_workspace_git,
    read_file_diff,
    safe_merge_worktree,
)
from mcp_app_bridge import (
    APP_ONLY_META,
    MODEL_AND_APP_META,
    MONITOR_ENTRYPOINT_META,
    install_mcp_app_support,
)
from state_store import (
    ALLOW_NATIVE_SESSIONS,
    LOCAL_HOST,
    UUID_RE,
    SubagentRegistry,
    list_native_codex_sessions,
    read_native_session_messages,
    read_native_session_metadata,
    utc_now,
)

_SERVER_INSTRUCTIONS = (
    "Invoke local Codex CLI instances as stateful, high-precision subagents. "
    "Use `codex_list_models` to discover available models and reasoning efforts, "
    "`codex_spawn` to start a new subagent, `codex_send` to continue an existing subagent "
    "(retaining full conversation context while optionally switching model/effort), "
    "`codex_fork` to branch from an existing session, `codex_review` for code reviews, "
    "and `codex_wait`/`codex_poll`/`codex_cancel` when running subagents in parallel with `background=True`. "
    "When launching background, interactive, or plan-analysis Codex subagents from a conversation, "
    "pass the current conversation's goal/plan summary via `extra_context` and call `codex_open_monitor("
    "cwd=..., focus_subagent_id=<subagent_id or run_id>, conversation_brief=...)` so the Codex Subagents "
    "side pane automatically wakes up focused on that subagent and lets the user ask follow-up questions "
    "or send conclusions back to the main chat. "
    "On Windows, for work that needs access to system directories, COM, or global databases, use "
    '`sandbox="danger-full-access"` when deployment policy permits, or supply `add_dirs` for additional directories.'
)

mcp = FastMCP("codex-subagent", log_level="WARNING", instructions=_SERVER_INSTRUCTIONS)

registry = SubagentRegistry()
_OWNER_ID = uuid.uuid4().hex


@dataclass
class ActiveRun:
    run_id: str
    mode: str
    subagent_id: str | None
    ephemeral: bool = False
    details: dict[str, Any] = field(default_factory=dict)
    started_at: str = field(default_factory=utc_now)
    started_mono: float = field(default_factory=time.monotonic)
    status: str = "running"  # running | completed | failed | cancelled
    accumulator: CodexEventAccumulator | None = None
    process: asyncio.subprocess.Process | None = None
    task: asyncio.Task[dict[str, Any]] | None = None
    result_payload: dict[str, Any] | None = None
    finished_at: str | None = None
    session_id: str | None = None
    sequence: int = 0
    updated_at: str = field(default_factory=utc_now)
    progress_dirty: bool = False
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    watchdog: asyncio.Task | None = None
    cancel_requested: bool = False
    finalizing: bool = False

    @property
    def thread_id(self) -> str | None:
        if self.result_payload is not None:
            return self.result_payload.get("thread_id")
        thread_id = self.accumulator.thread_id if self.accumulator else None
        if self.mode == "fork" and thread_id and thread_id.lower() == (self.session_id or "").lower():
            return None
        return thread_id

    def summary(self) -> dict[str, Any]:
        elapsed = round(time.monotonic() - self.started_mono, 2)
        out: dict[str, Any] = {
            "run_id": self.run_id,
            "status": self.status,
            "mode": self.mode,
            "subagent_id": self.subagent_id,
            "thread_id": self.thread_id,
            "started_at": self.started_at,
            "owner_id": _OWNER_ID,
            "owner_host": LOCAL_HOST,
            "pid": os.getpid(),
            "updated_at": self.updated_at,
            "sequence": self.sequence,
            "finished_at": self.finished_at,
            "elapsed_seconds": elapsed,
        }
        if self.result_payload:
            for key in ("ok", "exit_code", "duration_seconds", "resumable"):
                if key in self.result_payload:
                    out[key] = self.result_payload[key]
        if self.ephemeral:
            out["ephemeral"] = True
        else:
            out.update(self.details)
            if self.accumulator is not None:
                out["progress"] = self.accumulator.snapshot()
                if self.mode == "fork":
                    out["progress"]["thread_id"] = self.thread_id
        return out


MAX_COMPLETED_RUNS = 100
_runs: dict[str, ActiveRun] = {}
_session_locks: WeakValueDictionary[tuple[str, str | None], asyncio.Lock] = WeakValueDictionary()


def _session_lock(thread_id: str | None, subagent_id: str | None) -> asyncio.Lock:
    key = ("thread", thread_id.lower()) if thread_id else ("subagent", subagent_id)
    return _session_locks.setdefault(key, asyncio.Lock())


def _resolve_locked_session(subagent_id: str | None, thread_id: str | None) -> dict[str, Any] | None:
    identifier = subagent_id or thread_id
    if identifier is None:
        raise ValueError("A subagent_id or thread_id is required")
    entry = registry.resolve(identifier)
    if subagent_id is not None and (entry is None or entry["subagent_id"] != subagent_id):
        raise ValueError(f"Managed subagent {subagent_id!r} was removed before this operation")
    if entry is not None and (entry.get("thread_id") or "").lower() != (thread_id or "").lower():
        raise ValueError(f"The recorded thread_id for {identifier!r} changed before this operation")
    return entry


_last_persistence_error = float("-inf")


def _log_persistence_error(run_id: str, exc: Exception) -> None:
    global _last_persistence_error
    now = time.monotonic()
    if now - _last_persistence_error >= 5:
        _last_persistence_error = now
        print(f"Registry I/O for {run_id}: {redact_secrets(str(exc))}", file=sys.stderr, flush=True)


async def _persist_run_snapshot(run: ActiveRun) -> None:
    run.sequence += 1
    run.updated_at = utc_now()
    try:
        await anyio.to_thread.run_sync(partial(registry.upsert_active_run, run.summary(), max_completed=MAX_COMPLETED_RUNS))
    except Exception as exc:
        run.progress_dirty = True
        _log_persistence_error(run.run_id, exc)


def _request_local_cancel(run: ActiveRun) -> None:
    if run.task and not run.task.done() and not run.cancel_requested and not run.finalizing:
        run.cancel_requested = True
        run.task.cancel()


async def _watch_run(run: ActiveRun) -> None:
    while run.status == "running":
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(run.wake.wait(), timeout=0.5)
        run.wake.clear()
        if run.status != "running":
            return
        if run.progress_dirty:
            run.progress_dirty = False
            await _persist_run_snapshot(run)
        try:
            if await anyio.to_thread.run_sync(registry.cancel_requested, run.run_id):
                _request_local_cancel(run)
        except Exception as exc:
            _log_persistence_error(run.run_id, exc)


async def _finish_run(run: ActiveRun, payload: dict[str, Any]) -> None:
    run.status = payload["status"]
    run.finished_at = utc_now()
    run.process = None
    if run.ephemeral:
        run.accumulator = None
        run.result_payload = {
            "run_id": run.run_id,
            "status": run.status,
            "ok": payload["ok"],
            "subagent_id": run.subagent_id,
            "thread_id": payload.get("thread_id"),
            "exit_code": payload.get("exit_code"),
            "duration_seconds": payload.get("duration_seconds"),
            "ephemeral": True,
        }
    else:
        run.result_payload = payload

    run.wake.set()
    if run.watchdog:
        await run.watchdog
        run.watchdog = None
    await _persist_run_snapshot(run)
    with suppress(Exception):
        await anyio.to_thread.run_sync(registry.release_workspace_locks, run.run_id)
    run.task = None

    # Move this entry to the end so completed runs are ordered by completion.
    _runs.pop(run.run_id, None)
    _runs[run.run_id] = run
    completed = [rid for rid, entry in _runs.items() if entry.finished_at is not None]
    for rid in completed[:-MAX_COMPLETED_RUNS]:
        del _runs[rid]


def _error_payload(run: ActiveRun, status: str, error: str) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "status": status,
        "ok": False,
        "subagent_id": run.subagent_id,
        "thread_id": run.thread_id,
        "errors": [error],
    }


def _is_allowed_native_session(identifier: str) -> bool:
    return ALLOW_NATIVE_SESSIONS and UUID_RE.fullmatch(identifier) is not None


def _preview(text: str | None, limit: int = 240) -> str:
    if not text:
        return ""
    s = " ".join(text.strip().split())
    return s if len(s) <= limit else s[:limit] + "..."


MAX_RECOVERY_ATTEMPTS = 3
MAX_RECOVERY_PROMPT_CHARS = 65536


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[...truncated {len(text) - limit} chars...]"


def _build_pending_recovery(
    *,
    prev_recovery: dict[str, Any] | None,
    prompt: str | None,
    result: CodexRunResult,
    status: str,
) -> dict[str, Any]:
    prev_attempts = []
    if isinstance(prev_recovery, dict) and isinstance(prev_recovery.get("attempts"), list):
        prev_attempts = [a for a in prev_recovery["attempts"] if isinstance(a, dict)]

    attempt: dict[str, Any] = {
        "timestamp": utc_now(),
        "status": status,
        "model": result.model,
        "reasoning_effort": result.reasoning_effort,
        "errors": [redact_secrets(str(e)) for e in result.errors[:5]],
    }
    if prompt:
        attempt["prompt"] = _truncate_text(redact_secrets(prompt), MAX_RECOVERY_PROMPT_CHARS)
    if result.messages:
        attempt["partial_messages"] = [_truncate_text(redact_secrets(m), 2000) for m in result.messages[-5:]]
    if result.commands:
        attempt["commands_run"] = [
            {
                "command": redact_secrets(str(c.get("command") or "")),
                "exit_code": c.get("exit_code"),
                "status": c.get("status"),
                "output_preview": _truncate_text(redact_secrets(str(c.get("output_preview") or "")), 800),
            }
            for c in result.commands[-10:]
        ]
    if result.file_changes:
        attempt["file_changes"] = json.loads(redact_secrets(json.dumps(result.file_changes[-10:], ensure_ascii=False)))

    attempts = prev_attempts + [attempt]
    if len(attempts) > MAX_RECOVERY_ATTEMPTS:
        # Always keep the earliest uncompleted attempt (the original interrupted task) + most recent attempts.
        attempts = [attempts[0], *attempts[-(MAX_RECOVERY_ATTEMPTS - 1):]]
    return {"attempts": attempts}


def _prepend_recovery_context(prompt: str, pending_recovery: dict[str, Any]) -> str:
    attempts = pending_recovery.get("attempts") if isinstance(pending_recovery, dict) else None
    if not isinstance(attempts, list) or not attempts:
        return prompt

    lines = [
        "<interrupted_turn_recovery>",
        "The immediately preceding turn(s) in this subagent were interrupted before completion, so Codex CLI may have rolled back uncommitted turn history. Preserve all context below and continue without redoing already-completed work unless needed:",
    ]
    for idx, att in enumerate(attempts, start=1):
        model_label = att.get("model") or "unknown"
        status_label = att.get("status") or "failed"
        err_summary = "; ".join(str(e) for e in (att.get("errors") or [])[:3]) or "interrupted"
        lines.append(f'<interrupted_attempt index="{idx}" model="{model_label}" status="{status_label}" reason="{err_summary}">')
        if att.get("prompt"):
            lines.append("<interrupted_prompt>")
            lines.append(str(att["prompt"]))
            lines.append("</interrupted_prompt>")
        if att.get("partial_messages"):
            lines.append("<partial_assistant_messages>")
            for msg in att["partial_messages"]:
                lines.append(str(msg))
            lines.append("</partial_assistant_messages>")
        if att.get("commands_run"):
            lines.append("<commands_already_run>")
            for cmd in att["commands_run"]:
                lines.append(
                    f"- cmd={cmd.get('command')!r} status={cmd.get('status')} exit_code={cmd.get('exit_code')}"
                )
                if cmd.get("output_preview"):
                    lines.append(f"  output: {cmd['output_preview']}")
            lines.append("</commands_already_run>")
        if att.get("file_changes"):
            lines.append("<file_changes_already_applied>")
            lines.append(json.dumps(att["file_changes"], ensure_ascii=False))
            lines.append("</file_changes_already_applied>")
        lines.append("</interrupted_attempt>")
    lines.append("</interrupted_turn_recovery>")
    return redact_secrets("\n".join(lines)) + "\n\n" + prompt


def _record_turn(
    *,
    result: CodexRunResult,
    mode: str,
    prompt: str | None,
    full_prompt_text: str,
    subagent_id: str | None,
    name: str | None,
    role: str | None,
    status: str | None = None,
    parent_subagent_id: str | None = None,
    parent_thread_id: str | None = None,
    ephemeral: bool = False,
    pending_recovery: Any = None,
    update_recovery: bool = False,
    add_dirs: list[str] | None = None,
    model_switches: list[dict[str, Any]] | None = None,
    magpie_route: dict[str, Any] | None = None,
    upstream_diagnostics: dict[str, Any] | None = None,
    parent_context: str | None = None,
) -> dict[str, Any]:
    turn_record = {
        "timestamp": utc_now(),
        "mode": mode,
        "ok": result.ok,
        "status": "cancelled" if status == "cancelled" else ("completed" if result.ok else "failed"),
        "exit_code": result.exit_code,
        "model": result.model,
        "reasoning_effort": result.reasoning_effort,
        "sandbox": result.sandbox,
        "cwd": result.cwd,
        "duration_seconds": round(result.duration_seconds, 2),
        "prompt_preview": _preview(prompt, 400),
        "prompt_text": _truncate_text(full_prompt_text, 16384),
        "intermediate_messages": [_truncate_text(m, 4000) for m in result.messages[:-1][-8:]],
        "reasoning": [_truncate_text(r, 2000) for r in result.reasoning[-5:]],
        "final_message": result.final_message,
        "structured_output": result.structured_output,
        "commands_run": result.commands,
        "file_changes": result.file_changes,
        "usage": result.usage,
        "warnings": [redact_secrets(str(w)) for w in (result.warnings or [])],
        "errors": [redact_secrets(str(e)) for e in (result.errors or [])],
        "stderr_tail": redact_secrets(result.stderr_tail) if result.stderr_tail else "",
        "model_switches": list(model_switches or []),
    }
    if parent_context and parent_context.strip():
        turn_record["parent_context"] = _truncate_text(redact_secrets(parent_context.strip()), 4000)
    if magpie_route:
        turn_record["magpie_route"] = magpie_route
    if upstream_diagnostics and (upstream_diagnostics.get("issues") or upstream_diagnostics.get("reconnect_count")):
        turn_record["upstream_diagnostics"] = upstream_diagnostics
    kwargs: dict[str, Any] = {}
    if update_recovery:
        kwargs["pending_recovery"] = pending_recovery
    if add_dirs is not None:
        kwargs["add_dirs"] = add_dirs
    entry = registry.create_or_update(
        subagent_id=subagent_id,
        thread_id=result.thread_id,
        name=name,
        role=role,
        model=result.model,
        reasoning_effort=result.reasoning_effort,
        sandbox=result.sandbox,
        cwd=result.cwd,
        parent_subagent_id=parent_subagent_id,
        parent_thread_id=parent_thread_id,
        ephemeral=ephemeral,
        turn_record=turn_record,
        new_thread=mode == "fork",
        **kwargs,
    )
    return entry


async def _launch_run(
    *,
    mode: str,
    prompt: str | None,
    raw_prompt_preview: str,
    subagent_id: str | None = None,
    resume_entry: dict[str, Any] | None = None,
    name: str | None = None,
    role: str | None = None,
    fork_role: str | None = None,
    parent_subagent_id: str | None = None,
    parent_thread_id: str | None = None,
    session_id: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    force: bool = False,
    add_dirs: list[str] | None = None,
    system_instructions: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    images: list[str] | None = None,
    profile: str | None = None,
    config_overrides: dict[str, Any] | None = None,
    ephemeral: bool = False,
    skip_git_repo_check: bool = True,
    output_schema: dict[str, Any] | None = None,
    contract: str | None = None,
    review_uncommitted: bool = False,
    review_base: str | None = None,
    review_commit: str | None = None,
    review_title: str | None = None,
    background: bool = False,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    try:
        contract_name, effective_output_schema, effective_instructions = apply_contract_defaults(
            contract, output_schema, system_instructions
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    def _prepare(entry: dict[str, Any] | None) -> tuple[dict[str, Any], str | None, list[str] | None]:
        inherited = entry or {}
        effective_sandbox = sandbox or inherited.get("sandbox") or DEFAULT_SANDBOX
        effective_cwd = cwd or inherited.get("cwd")
        validate_run_options(effective_sandbox, profile, config_overrides)
        base = resolve_run_path(effective_cwd or ".", Path.cwd(), "cwd")
        if not base.is_dir():
            raise ValueError(f"cwd {str(base)!r} does not exist or is not a directory.")
        inherited_add_dirs = inherited.get("add_dirs") if add_dirs is None else add_dirs
        caller_dirs = [resolve_run_path(path, base, "add_dirs") for path in inherited_add_dirs or []]
        effective_add_dirs = resolve_effective_add_dirs(effective_sandbox, inherited_add_dirs, base)
        effective_images = [str(resolve_run_path(path, base, "images")) for path in images or []]
        effective_cwd = str(base) if effective_cwd else None
        base_handoff = None
        effective_prompt = None
        if prompt is not None:
            base_handoff = build_handoff_prompt(
                prompt,
                role=role if mode == "exec" else fork_role,
                system_instructions=effective_instructions,
                extra_context=extra_context,
                context_files=context_files,
                inline_context_files=inline_context_files,
                cwd=effective_cwd,
                allowed_roots=[base, *caller_dirs],
            )
            effective_prompt = base_handoff
            if mode == "resume" and inherited.get("pending_recovery"):
                effective_prompt = _prepend_recovery_context(base_handoff, inherited["pending_recovery"])
        exec_options = {
            "prompt": effective_prompt,
            "model": resolve_model(model),
            "reasoning_effort": reasoning_effort or inherited.get("reasoning_effort") or (
                DEFAULT_EFFORT if mode == "resume" else None
            ),
            "sandbox": effective_sandbox,
            "cwd": effective_cwd,
            "add_dirs": effective_add_dirs,
            "images": effective_images,
        }
        caller_add_dirs = [str(path) for path in caller_dirs] if inherited_add_dirs is not None else None
        return exec_options, base_handoff, caller_add_dirs

    try:
        initial_options, initial_base_prompt, initial_caller_dirs = _prepare(resume_entry)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    if resume_entry is not None:
        subagent_id = resume_entry["subagent_id"]
    full_prompt_text = prompt if prompt is not None else raw_prompt_preview
    run_id = f"run_{uuid.uuid4().hex[:10]}"

    if (
        mode in ("exec", "fork")
        and initial_options["sandbox"] in ("workspace-write", "danger-full-access")
        and not worktree
        and not force
        and initial_options.get("cwd")
    ):
        writable_roots = [initial_options["cwd"], *(initial_options.get("add_dirs") or [])]
        acquired, conflict = await anyio.to_thread.run_sync(
            partial(
                registry.try_acquire_workspace_locks,
                run_id,
                writable_roots,
                pid=os.getpid(),
                owner_host=LOCAL_HOST,
                name=name,
                subagent_id=subagent_id,
            )
        )
        if not acquired and conflict is not None:
            return {
                "ok": False,
                "error": (
                    f"工作区路径 {conflict.get('requested_path') or initial_options['cwd']!r} 与运行中的写入子代理"
                    f"（{conflict.get('name') or conflict.get('run_id')}，占用 {conflict.get('root_path')!r}）存在目录重叠，已原子拦截并发写入。"
                    "请开启 worktree=True 隔离，或显式传 force=True 强制并行。"
                ),
                "conflict_run_id": conflict.get("run_id"),
                "conflict_subagent_id": conflict.get("subagent_id"),
                "conflict_root_path": conflict.get("root_path"),
                "suggested_fix": "worktree=True",
            }
    acc = CodexEventAccumulator()
    run = ActiveRun(
        run_id=run_id,
        mode=mode,
        subagent_id=subagent_id,
        ephemeral=ephemeral,
        accumulator=acc,
        session_id=session_id,
    )

    def _update_details(entry: dict[str, Any] | None, options: dict[str, Any]) -> None:
        if entry is not None:
            run.subagent_id = entry["subagent_id"]
        if not ephemeral:
            run.details = {
                "name": entry.get("name") if entry is not None else name,
                "role": entry.get("role") if entry is not None else role,
                "model": options["model"],
                "reasoning_effort": options["reasoning_effort"],
                "sandbox": options["sandbox"],
                "cwd": options["cwd"],
                "worktree": bool(worktree),
                "prompt_preview": raw_prompt_preview,
                "prompt_text": _truncate_text(full_prompt_text, 16384),
                **({"parent_context": _truncate_text(redact_secrets(extra_context.strip()), 4000)} if extra_context and extra_context.strip() else {}),
            }

    _update_details(resume_entry, initial_options)
    with anyio.CancelScope(shield=True):
        await _persist_run_snapshot(run)
    _runs[run_id] = run

    def _on_proc(proc: asyncio.subprocess.Process) -> None:
        run.process = proc
        if not ephemeral and type(proc.pid) is int:
            run.details["child_pid"] = proc.pid

    def _on_event(_accumulator: CodexEventAccumulator) -> None:
        run.progress_dirty = True
        if _accumulator.last_event_type == "thread.started":
            run.wake.set()

    async def _record_interrupted(
        *,
        status: str,
        error: str,
        entry: dict[str, Any] | None,
        options: dict[str, Any],
        base_prompt: str | None,
        caller_dirs: list[str] | None,
    ) -> dict[str, Any]:
        run.finalizing = True
        interrupted_thread = acc.thread_id or (session_id if mode == "resume" else None)
        if mode == "fork":
            interrupted_thread = None

        errors = list(acc.errors)
        if error and error not in errors:
            errors.append(error)

        interrupted_res = CodexRunResult(
            ok=False,
            exit_code=run.process.returncode if run.process is not None else None,
            thread_id=interrupted_thread,
            final_message=acc.final_message,
            messages=list(acc.messages),
            reasoning=list(acc.reasoning),
            commands=acc.commands,
            file_changes=list(acc.file_changes),
            mcp_calls=list(acc.mcp_calls),
            web_searches=list(acc.web_searches),
            warnings=list(acc.warnings),
            errors=errors,
            usage=dict(acc.usage),
            duration_seconds=time.monotonic() - run.started_mono,
            model=options.get("model"),
            reasoning_effort=options.get("reasoning_effort"),
            sandbox=options.get("sandbox"),
            cwd=options.get("cwd"),
        )

        recorded: dict[str, Any] = {}
        should_persist = (
            not ephemeral
            and mode != "fork"
            and (
                (mode == "resume" and entry is not None)
                or (mode != "resume" and bool(interrupted_thread))
            )
        )
        if should_persist:
            try:
                recovery = _build_pending_recovery(
                    prev_recovery=entry.get("pending_recovery") if entry is not None else None,
                    prompt=base_prompt,
                    result=interrupted_res,
                    status=status,
                )
                recorded = await anyio.to_thread.run_sync(partial(_record_turn,
                    result=interrupted_res,
                    mode=mode,
                    prompt=raw_prompt_preview,
                    full_prompt_text=full_prompt_text,
                    status=status,
                    subagent_id=run.subagent_id,
                    name=None if entry is not None else name,
                    role=entry.get("role") if entry is not None else role,
                    parent_subagent_id=parent_subagent_id,
                    parent_thread_id=parent_thread_id,
                    ephemeral=False,
                    pending_recovery=recovery,
                    update_recovery=True,
                    add_dirs=caller_dirs,
                ))
                run.subagent_id = recorded["subagent_id"]
            except Exception as rec_exc:
                _log_persistence_error(run_id, rec_exc)
                errors.append(f"Failed to persist interrupted checkpoint: {rec_exc}")

        resumable = bool(not ephemeral and run.subagent_id and interrupted_thread and mode != "fork")
        payload = {
            "run_id": run_id,
            "status": status,
            "subagent_id": run.subagent_id,
            "name": recorded.get("name") or (entry.get("name") if entry is not None else name),
            "role": recorded.get("role") or (entry.get("role") if entry is not None else role),
            "turn_count": recorded.get("turn_count"),
            "resumable": resumable,
            **interrupted_res.to_dict(include_command_outputs=False),
        }
        payload["short_view"] = build_short_view(payload, mode=mode)
        return payload

    async def _coro() -> dict[str, Any]:
        options = initial_options
        base_prompt = initial_base_prompt
        caller_dirs = initial_caller_dirs
        entry: dict[str, Any] | None = None
        try:
            lock = _session_lock(session_id, subagent_id) if mode == "resume" else nullcontext()
            async with lock:
                try:
                    if mode == "resume":
                        # Re-check a queued send after any earlier send or delete has finished.
                        entry = _resolve_locked_session(subagent_id, session_id)
                        if entry != resume_entry:
                            options, base_prompt, caller_dirs = _prepare(entry)
                            _update_details(entry, options)

                    effective_mode = mode
                    effective_session_id = session_id
                    model_switches: list[dict[str, Any]] = []
                    tried_models: set[str] = set()
                    if options.get("model"):
                        tried_models.add(str(options["model"]))
                    needs_action = False
                    current_acc = acc

                    while True:
                        res = await execute_codex(
                            mode=effective_mode,
                            worktree=worktree if effective_mode != "resume" else False,
                            profile=profile,
                            config_overrides=config_overrides,
                            ephemeral=ephemeral,
                            skip_git_repo_check=skip_git_repo_check,
                            output_schema=effective_output_schema,
                            session_id=effective_session_id,
                            review_uncommitted=review_uncommitted,
                            review_base=review_base,
                            review_commit=review_commit,
                            review_title=review_title,
                            timeout_seconds=timeout_seconds,
                            on_process_started=_on_proc,
                            accumulator=current_acc,
                            on_event=_on_event,
                            **options,
                        )
                        if res.ok or effective_mode not in ("exec", "resume") or not _is_rate_limit_error(res):
                            break
                        if len(model_switches) >= _MAX_AUTO_MODEL_SWITCHES:
                            needs_action = True
                            res.warnings.append(
                                f"触发 429 切 auto/ 兜底上限（{_MAX_AUTO_MODEL_SWITCHES} 次），多号轮换由本地 Magpie 接管，转入 needs_action 待人工检查配额。"
                            )
                            break
                        next_model = await anyio.to_thread.run_sync(pick_failover_model, options.get("model"), tried_models)
                        if not next_model:
                            needs_action = True
                            res.warnings.append("检测到 429/限流（当前已是 Magpie auto/ 路由或无可用 auto/ 兜底），转入 needs_action 待人工检查 Magpie 配额。")
                            break
                        prev_model = options.get("model")
                        model_switches.append(
                            {"from": prev_model, "to": next_model, "reason": "429/rate_limit", "at": utc_now()}
                        )
                        tried_models.add(next_model)
                        backoff = _auto_switch_backoff_seconds()
                        if backoff > 0:
                            await asyncio.sleep(backoff)
                        if res.thread_id and not ephemeral:
                            effective_mode = "resume"
                            effective_session_id = res.thread_id
                        options = dict(options, model=next_model)
                        _update_details(entry, options)
                        current_acc = CodexEventAccumulator()
                        run.accumulator = current_acc
                    if mode == "fork" and (
                        not res.thread_id or not res.thread_id.strip()
                        or res.thread_id.lower() == (session_id or "").lower()
                    ):
                        if res.ok or not res.errors:
                            res.errors.append("Codex fork did not report a distinct new thread_id")
                        res.ok = False
                        res.thread_id = None

                    upstream_diagnostics = classify_upstream_warnings(
                        res.warnings, res.errors, stderr_tail=res.stderr_tail, ok=res.ok
                    )
                    magpie_route: dict[str, Any] | None = None
                    if not ephemeral and res.thread_id:
                        magpie_route = await anyio.to_thread.run_sync(fetch_magpie_route, res.thread_id)

                    run.finalizing = True
                    recorded: dict[str, Any] = {}
                    unattached_resume = mode == "resume" and entry is None and not res.ok and not acc.thread_id
                    if (mode != "fork" or res.ok) and not unattached_resume:
                        if res.ok:
                            next_recovery = None
                            update_rec = not ephemeral
                        elif mode != "fork" and not ephemeral:
                            next_recovery = _build_pending_recovery(
                                prev_recovery=entry.get("pending_recovery") if entry is not None else None,
                                prompt=base_prompt,
                                result=res,
                                status="failed",
                            )
                            update_rec = True
                        else:
                            next_recovery = None
                            update_rec = False
                        recorded = await anyio.to_thread.run_sync(partial(_record_turn,
                            result=res,
                            mode=mode,
                            prompt=raw_prompt_preview,
                            full_prompt_text=full_prompt_text,
                            subagent_id=run.subagent_id,
                            name=None if entry is not None else name,
                            role=entry.get("role") if entry is not None else role,
                            parent_subagent_id=parent_subagent_id,
                            parent_thread_id=parent_thread_id,
                            ephemeral=ephemeral,
                            pending_recovery=next_recovery,
                            update_recovery=update_rec,
                            add_dirs=caller_dirs,
                            model_switches=model_switches,
                            magpie_route=magpie_route,
                            upstream_diagnostics=upstream_diagnostics,
                            parent_context=extra_context,
                        ))
                        run.subagent_id = recorded["subagent_id"]
                    resumable = bool(
                        not ephemeral
                        and run.subagent_id
                        and res.thread_id
                        and (mode != "fork" or res.ok)
                    )
                    payload = {
                        "run_id": run_id,
                        "status": "completed" if res.ok else ("needs_action" if needs_action else "failed"),
                        "needs_action": needs_action,
                        "subagent_id": run.subagent_id,
                        "name": recorded.get("name"),
                        "role": recorded.get("role"),
                        "turn_count": recorded.get("turn_count"),
                        "resumable": resumable,
                        "model_switches": model_switches,
                        "switch_count": len(model_switches),
                        **res.to_dict(include_command_outputs=False),
                    }
                    if magpie_route:
                        payload["magpie_route"] = magpie_route
                    if upstream_diagnostics.get("issues") or upstream_diagnostics.get("reconnect_count"):
                        payload["upstream_diagnostics"] = upstream_diagnostics
                    payload = enrich_run_payload(payload, contract=contract_name, mode=mode)
                except asyncio.CancelledError:
                    payload = await _record_interrupted(
                        status="cancelled",
                        error="Run cancelled",
                        entry=entry,
                        options=options,
                        base_prompt=base_prompt,
                        caller_dirs=caller_dirs,
                    )
                except Exception as exc:
                    payload = await _record_interrupted(
                        status="failed",
                        error=str(exc),
                        entry=entry,
                        options=options,
                        base_prompt=base_prompt,
                        caller_dirs=caller_dirs,
                    )
        except asyncio.CancelledError:
            payload = await _record_interrupted(
                status="cancelled",
                error="Run cancelled",
                entry=entry,
                options=options,
                base_prompt=base_prompt,
                caller_dirs=caller_dirs,
            )
        except Exception as exc:
            payload = await _record_interrupted(
                status="failed",
                error=str(exc),
                entry=entry,
                options=options,
                base_prompt=base_prompt,
                caller_dirs=caller_dirs,
            )

        await _finish_run(run, payload)
        return payload

    task = asyncio.create_task(_coro())
    run.task = task
    run.watchdog = asyncio.create_task(_watch_run(run))

    if background:
        # Yield briefly so the subprocess can spawn immediately
        await asyncio.sleep(0.05)
        cwd_arg = initial_options.get("cwd") or ""
        wake_step = (
            f"立即调用 codex_open_monitor(cwd={cwd_arg!r}, focus_subagent_id='{run_id}', "
            f"open_run_ids=['{run_id}'], conversation_brief=...) 唤醒侧边栏直播；"
            f"随后按需移交侧边栏自由聊，或分段调用 codex_wait(['{run_id}']) 接力等待。"
        )
        bg_out = {
            "run_id": run_id,
            "status": run.status,
            "background": True,
            "subagent_id": run.subagent_id,
            "model": initial_options["model"],
            "reasoning_effort": initial_options["reasoning_effort"],
            "sandbox": initial_options["sandbox"],
            "cwd": initial_options["cwd"],
            "hint": wake_step,
        }
        bg_out["short_view"] = build_short_view(bg_out, mode=mode, next_step=wake_step)
        return bg_out

    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await codex_cancel(run_id)
        raise


def _suggest_similar_models(requested: str | None) -> list[str]:
    """Return closest healthy model slugs when a caller passes a shorthand/unlisted model name."""
    raw = (requested or "").strip()
    if not raw:
        return []
    try:
        catalog = list_available_models()
    except Exception:
        return []
    models = catalog.get("models") or []
    if not models:
        return []
    raw_l = raw.lower()
    if any(str(m.get("slug") or "").lower() == raw_l for m in models):
        return []
    tokens = [t for t in re.split(r"[/\-_\s]+", raw_l) if t]
    scored: list[tuple[int, int, str]] = []
    for m in models:
        slug = str(m.get("slug") or "")
        slug_l = slug.lower()
        score = sum(2 for t in tokens if t in slug_l)
        if raw_l in slug_l:
            score += 5
        if score <= 0:
            continue
        route_bonus = 2 if slug_l.startswith("auto/") else (1 if slug_l.startswith("group/") else 0)
        q_status = str((m.get("quota") or {}).get("status") or "unknown").lower()
        q_bonus = 0 if q_status == "exhausted" else 1
        scored.append((-(score + route_bonus + q_bonus), len(slug), slug))
    scored.sort()
    return [slug for _, _, slug in scored[:5]]


@mcp.tool()
def codex_list_models(family: str = "", query: str | None = None) -> dict[str, Any]:
    """List available Codex/Magpie models with quota health, optional family filter (e.g. 'gpt'), and compact table.

    Args:
        family: Optional model family filter (e.g. "gpt", "claude", "deepseek"). When set, sorts `auto/` routes and healthy quotas first.
        query: Optional case-insensitive filter on slug, name or description.
    """
    return list_available_models(query=query, family=family or None)


@mcp.tool()
async def codex_spawn(
    prompt: str,
    role: str = "Codex Subagent",
    name: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    cwd: str | None = None,
    sandbox: str | None = None,
    worktree: bool = False,
    force: bool = False,
    add_dirs: list[str] | None = None,
    system_instructions: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    images: list[str] | None = None,
    output_schema: dict[str, Any] | None = None,
    contract: str | None = None,
    config_overrides: dict[str, Any] | None = None,
    profile: str | None = None,
    ephemeral: bool = False,
    background: bool = True,
) -> dict[str, Any]:
    """Launch a new Codex CLI subagent with structured context handoff (defaults to background=True for instant side-pane wake).

    Args:
        prompt: The task/instructions for the subagent.
        role: Short job-title description (e.g. "Codebase Researcher", "Backend Debugger").
        name: Optional human-readable alias to reference this subagent in later turns.
        model: Optional model slug. Omit to use the deployment or Codex default.
        reasoning_effort: Reasoning effort (e.g. "low", "medium", "high", "xhigh", "max", "ultra").
        cwd: Working directory for the subagent.
        sandbox: Sandbox policy: "read-only", "workspace-write", or "danger-full-access".
        worktree: If True, run in an isolated managed Git worktree.
        add_dirs: Additional writable directories alongside `cwd`.
        system_instructions: Role-specific behavioral constraints or output formatting rules.
        extra_context: Background facts, decisions, or summaries from the parent conversation.
        context_files: List of local file paths relevant to the task.
        inline_context_files: If True, embed file contents within the per-file and total byte limits. Otherwise pass file paths.
        images: Local image file paths to attach natively via `-i`.
        output_schema: Optional JSON Schema object enforcing a strictly structured JSON final response.
        contract: Optional built-in structured handoff contract ("worker_done" or "grill_me").
        config_overrides: Optional dict of Codex `-c key=value` overrides.
        profile: Optional Codex config profile name when unsafe overrides are enabled.
        ephemeral: Use an ephemeral Codex session and retain only redacted run status in the registry.
        background: Defaults to True so `run_id` returns immediately for instant `codex_open_monitor` wake; pass False only for blocking synchronous execution.
    """
    eff_effort = reasoning_effort or DEFAULT_EFFORT
    suggestions = _suggest_similar_models(model) if model else []

    if cwd:
        _remember_workspace_cwd(cwd)
    if extra_context and extra_context.strip() and not ephemeral:
        _save_conversation_brief(extra_context, cwd=cwd)
    result = await _launch_run(
        mode="exec",
        prompt=prompt,
        raw_prompt_preview=_preview(prompt, 400),
        name=name,
        role=role,
        model=model,
        reasoning_effort=eff_effort,
        sandbox=sandbox,
        cwd=cwd,
        worktree=worktree,
        force=force,
        add_dirs=add_dirs,
        system_instructions=system_instructions,
        extra_context=extra_context,
        context_files=context_files,
        inline_context_files=inline_context_files,
        images=images,
        profile=profile,
        config_overrides=config_overrides,
        ephemeral=ephemeral,
        output_schema=output_schema,
        contract=contract,
        background=background,
    )
    if suggestions and isinstance(result, dict):
        result["model_suggestions"] = suggestions
        result["model_note"] = (
            f"模型 {model!r} 未精确匹配当前目录，已原样透传；最接近的可用候选：{', '.join(suggestions)}。"
        )
    return result


@mcp.tool()
async def codex_send(
    subagent_id: str,
    prompt: str,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    images: list[str] | None = None,
    output_schema: dict[str, Any] | None = None,
    contract: str | None = None,
    config_overrides: dict[str, Any] | None = None,
    background: bool = False,
    add_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Continue an existing Codex subagent conversation, preserving full history context.

    Supports switching `model` or `reasoning_effort` mid-conversation. Accepts an unmanaged
    native `thread_id` (UUID) when native session access is enabled in the deployment.

    Args:
        subagent_id: Managed `subagent_id`, subagent `name`, or native Codex `thread_id`.
        prompt: Follow-up message or task.
        model: Optional model override for this turn. Omit to use the configured default.
        reasoning_effort: Optional reasoning effort override for this turn.
        sandbox: Optional sandbox override for this turn.
        cwd: Optional working directory override.
        extra_context: Additional context from parent session for this turn.
        context_files: Relevant file paths for this turn.
        inline_context_files: If True, embed file contents into this turn's prompt.
        images: Image paths to attach to this turn.
        output_schema: Optional JSON Schema object for structured output on this turn.
        contract: Optional built-in structured handoff contract ("worker_done" or "grill_me").
        config_overrides: Optional dict of Codex `-c key=value` overrides.
        background: If True, run asynchronously and return `run_id`.
        add_dirs: Additional writable directories. Omit to inherit or pass an empty list to clear them.
    """
    entry = registry.resolve(subagent_id)
    if entry:
        thread_id = entry.get("thread_id")
        if not thread_id:
            return {"ok": False, "error": f"Subagent {subagent_id!r} has no recorded thread_id."}
    elif _is_allowed_native_session(subagent_id):
        thread_id = subagent_id
    else:
        return {"ok": False, "error": f"No managed subagent found for {subagent_id!r}."}

    return await _launch_run(
        mode="resume",
        session_id=thread_id,
        prompt=prompt,
        raw_prompt_preview=_preview(prompt, 400),
        resume_entry=entry,
        role="Attached Native Codex Session",
        model=model,
        reasoning_effort=reasoning_effort,
        sandbox=sandbox,
        cwd=cwd,
        add_dirs=add_dirs,
        extra_context=extra_context,
        context_files=context_files,
        inline_context_files=inline_context_files,
        images=images,
        config_overrides=config_overrides,
        output_schema=output_schema,
        contract=contract,
        background=background,
    )


@mcp.tool()
async def codex_fork(
    source_id: str,
    prompt: str,
    role: str | None = None,
    name: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    images: list[str] | None = None,
    output_schema: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    background: bool = False,
    *,
    system_instructions: str | None = None,
    add_dirs: list[str] | None = None,
    contract: str | None = None,
) -> dict[str, Any]:
    """Fork a managed subagent or an enabled native session into an independent branch.

    The new branch inherits the full conversation history up to this point without mutating
    the original thread—ideal for comparing alternative approaches or different models.

    Args:
        source_id: Source `subagent_id`, `name`, or native Codex `thread_id`.
        prompt: Prompt to send on the newly forked branch.
        role: Optional role for the forked subagent.
        name: Optional alias for the forked subagent.
        model: Optional model for the forked branch.
        reasoning_effort: Optional reasoning effort override.
        sandbox: Optional sandbox policy override.
        cwd: Optional working directory override.
        worktree: If True, run the forked branch in a new Git worktree.
        images: Optional image attachments.
        output_schema: Optional JSON Schema object for structured output.
        config_overrides: Optional Codex `-c key=value` overrides.
        background: If True, run asynchronously and return `run_id`.
        system_instructions: Optional behavioral or output instructions for the new branch.
        add_dirs: Additional writable directories. Omit to inherit the source's directories or pass an empty list to clear them.
        contract: Optional built-in structured handoff contract ("worker_done" or "grill_me").
    """
    source = registry.resolve(source_id)
    if source:
        src_thread = source.get("thread_id")
        if not src_thread:
            return {"ok": False, "error": f"Source subagent {source_id!r} has no thread_id."}
        parent_sid = source["subagent_id"]
        eff_role = role or source.get("role") or "Forked Codex Subagent"
        eff_effort = reasoning_effort or source.get("reasoning_effort") or DEFAULT_EFFORT
        eff_sandbox = sandbox or source.get("sandbox")
        eff_cwd = cwd or source.get("cwd")
        if add_dirs is None:
            add_dirs = source.get("add_dirs")
    elif _is_allowed_native_session(source_id):
        src_thread = source_id
        parent_sid = None
        eff_role = role or "Forked Codex Subagent"
        eff_effort = reasoning_effort or DEFAULT_EFFORT
        eff_sandbox = sandbox
        eff_cwd = cwd
    else:
        return {"ok": False, "error": f"No managed source subagent found for {source_id!r}."}

    return await _launch_run(
        mode="fork",
        session_id=src_thread,
        prompt=prompt,
        raw_prompt_preview=_preview(prompt, 400),
        name=name,
        role=eff_role,
        fork_role=role,
        system_instructions=system_instructions,
        parent_subagent_id=parent_sid,
        parent_thread_id=src_thread,
        model=model,
        reasoning_effort=eff_effort,
        sandbox=eff_sandbox,
        cwd=eff_cwd,
        worktree=worktree,
        add_dirs=add_dirs,
        images=images,
        config_overrides=config_overrides,
        output_schema=output_schema,
        contract=contract,
        background=background,
    )


@mcp.tool()
async def codex_review(
    cwd: str,
    prompt: str | None = None,
    uncommitted: bool = False,
    base: str | None = None,
    commit: str | None = None,
    title: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    worktree: bool = False,
    output_schema: dict[str, Any] | None = None,
    contract: str | None = None,
    background: bool = False,
) -> dict[str, Any]:
    """Run Codex's built-in non-interactive code review against a Git repository.

    Args:
        cwd: Path to the Git repository to review.
        prompt: Optional custom review instructions.
        uncommitted: If True, review staged, unstaged, and untracked changes.
        base: Optional base branch to diff against.
        commit: Optional commit SHA to review.
        title: Optional commit title for the review summary.
        model: Model slug (defaults to MCP default).
        reasoning_effort: Reasoning effort override.
        worktree: The CLI requires reviews to use an existing worktree.
        output_schema: Optional JSON Schema object for structured findings.
        contract: Optional built-in structured handoff contract (typically "worker_done").
        background: If True, run asynchronously.
    """
    if sum((uncommitted, base is not None, commit is not None)) > 1:
        return {"ok": False, "error": "uncommitted, base, and commit are mutually exclusive."}
    if worktree:
        return {"ok": False, "error": "codex exec review does not support --worktree. Pass the existing worktree path as cwd."}
    _remember_workspace_cwd(cwd)
    eff_effort = reasoning_effort or DEFAULT_EFFORT
    return await _launch_run(
        mode="review",
        prompt=prompt,
        raw_prompt_preview=_preview(prompt or f"review(uncommitted={uncommitted}, base={base}, commit={commit})", 400),
        role="Code Reviewer",
        model=model,
        reasoning_effort=eff_effort,
        sandbox="read-only",
        cwd=cwd,
        worktree=worktree,
        output_schema=output_schema,
        contract=contract,
        review_uncommitted=uncommitted,
        review_base=base,
        review_commit=commit,
        review_title=title,
        background=background,
    )


_MAX_VERIFY_RETRIES = 2

_VERIFY_SECRET_ENV_RE = re.compile(
    r"(?:_API_KEY|_TOKEN|_SECRET|_PASSWORD|_CREDENTIAL|^OPENAI_|^ANTHROPIC_|^GEMINI_|^GH_TOKEN$|^GITHUB_TOKEN$|^AWS_SECRET|^GOOGLE_APPLICATION_CREDENTIALS$)",
    re.IGNORECASE,
)
_SHELL_META_RE = re.compile(r"[|&;<>`$\n\r]")


def _sanitize_verify_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip host secret/credential env vars before running local verify_cmd."""
    source = os.environ if base_env is None else base_env
    return {k: v for k, v in source.items() if not _VERIFY_SECRET_ENV_RE.search(k)}


def _try_parse_exec_argv(cmd: str) -> list[str] | None:
    """Parse simple commands for shell-free exec when executable resolves directly."""
    stripped = (cmd or "").strip()
    if not stripped or _SHELL_META_RE.search(stripped):
        return None
    try:
        tokens = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not tokens:
        return None
    if os.name == "nt":
        tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in tokens]
    exe = tokens[0]
    resolved = shutil.which(exe) if not Path(exe).is_file() else exe
    if not resolved:
        return None
    if os.name == "nt" and Path(resolved).suffix.lower() not in (".exe", ".com"):
        return None
    return [resolved, *tokens[1:]]


async def _run_verify_cmd(cmd: str, cwd: str, timeout: float = 180.0) -> dict[str, Any]:
    """Execute a local verification command in `cwd` with sanitized env and process-group isolation."""
    extra_kwargs: dict[str, Any] = {"env": _sanitize_verify_env()}
    if os.name == "nt":
        extra_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        extra_kwargs["start_new_session"] = True

    exec_argv = _try_parse_exec_argv(cmd)
    if exec_argv is not None:
        shell_mode = False
        proc = await asyncio.create_subprocess_exec(
            *exec_argv,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **extra_kwargs,
        )
    else:
        shell_mode = True
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **extra_kwargs,
        )
    timed_out = False
    try:
        raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        timed_out = True
        await asyncio.to_thread(kill_process_tree, proc.pid)
        with suppress(Exception):
            await proc.wait()
        raw_out = b""
    except asyncio.CancelledError:
        await asyncio.to_thread(kill_process_tree, proc.pid)
        with suppress(Exception):
            await proc.wait()
        raise

    decoded = redact_secrets((raw_out or b"").decode("utf-8", errors="replace"))
    lines = [line for line in decoded.splitlines() if line.strip()]
    tail = "\n".join(lines[-40:])
    if timed_out:
        tail = (tail + "\n" if tail else "") + f"[verify_cmd timed out after {int(timeout)}s]"
    rc = -1 if timed_out else (proc.returncode if proc.returncode is not None else -1)
    return {
        "command": cmd,
        "shell_mode": shell_mode,
        "ok": rc == 0 and not timed_out,
        "exit_code": rc,
        "timed_out": timed_out,
        "tail": tail[-6000:],
    }


def _pick_cross_family_reviewer(writer_model: str | None) -> str:
    slug = (writer_model or resolve_model() or "").lower()
    if "claude" in slug:
        return "auto/gpt-6.3-astra"
    return "auto/claude-opus-5-5"


@mcp.tool()
async def codex_write_review_loop(
    prompt: str,
    cwd: str,
    writer_model: str | None = None,
    reviewer_model: str | None = None,
    writer_effort: str = "high",
    reviewer_effort: str = "high",
    worktree: bool = False,
    verify_cmd: str = "",
    max_rework_rounds: int = 2,
    name: str | None = None,
    context_files: list[str] | None = None,
    extra_context: str | None = None,
) -> dict[str, Any]:
    """Fixed state machine for Write -> optional verify_cmd gate -> Cross-Family Review -> Rework loop.

    If `verify_cmd` is provided, runs it in `cwd` (or worktree) before triggering cross-family review:
    - Exit 0: proceeds to cross-family review.
    - Non-zero: skips expensive review and sends redacted last 40 lines back to the original writer
      (independent cap of 2 verify retries; exceeding cap stops in `status="needs_action"`).
    """
    _remember_workspace_cwd(cwd)
    eff_writer_model = writer_model or resolve_model() or "auto/gpt-6.3-astra"
    eff_reviewer_model = reviewer_model or _pick_cross_family_reviewer(eff_writer_model)
    rounds_cap = max(0, min(2, int(max_rework_rounds)))
    eff_verify_cmd = (verify_cmd or "").strip()
    verify_runs: list[dict[str, Any]] = []
    verify_retries = 0

    def _finish_loop(out: dict[str, Any], *, run_ref: str | None = None, loop_cwd: str | None = None) -> dict[str, Any]:
        eff_cwd = loop_cwd or cwd
        out["short_view"] = build_short_view(
            out,
            run_id=run_ref or out.get("run_id") or out.get("writer_subagent_id") or "",
            stage=out.get("stage"),
            cwd=eff_cwd,
        )
        return out

    writer_res = await codex_spawn(
        prompt=prompt,
        role="Loop Writer",
        name=name or "loop-writer",
        model=eff_writer_model,
        reasoning_effort=writer_effort,
        cwd=cwd,
        sandbox="workspace-write",
        worktree=worktree,
        context_files=context_files,
        extra_context=extra_context,
        contract="worker_done",
        background=False,
    )
    if not writer_res.get("ok"):
        return _finish_loop(
            {
                "ok": False,
                "run_id": writer_res.get("run_id"),
                "stage": "write",
                "status": writer_res.get("status") or "failed",
                "writer_subagent_id": writer_res.get("subagent_id"),
                "writer_model": eff_writer_model,
                "reviewer_model": eff_reviewer_model,
                "error": writer_res.get("error") or "; ".join(writer_res.get("errors") or []),
                "handoff_card": writer_res.get("handoff_card"),
                "verify_runs": verify_runs,
                "review_rounds": [],
            },
            run_ref=writer_res.get("run_id"),
        )

    writer_sid = writer_res.get("subagent_id")
    writer_run_id = writer_res.get("run_id")
    writer_cwd = writer_res.get("cwd") or cwd
    writer_card = writer_res.get("handoff_card") or {}
    if writer_card.get("status") in ("blocked", "needs_decision", "failed"):
        return _finish_loop(
            {
                "ok": False,
                "run_id": writer_run_id,
                "stage": "write",
                "status": writer_card.get("status"),
                "writer_subagent_id": writer_sid,
                "writer_model": eff_writer_model,
                "reviewer_model": eff_reviewer_model,
                "handoff_card": writer_card,
                "verify_runs": verify_runs,
                "review_rounds": [],
            },
            run_ref=writer_run_id,
            loop_cwd=writer_cwd,
        )

    async def _gate_verify(current_card: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        nonlocal verify_retries, writer_run_id
        if not eff_verify_cmd:
            return None, current_card
        card = current_card
        while True:
            check = await _run_verify_cmd(eff_verify_cmd, writer_cwd)
            verify_runs.append(
                {
                    "attempt": len(verify_runs) + 1,
                    "ok": check["ok"],
                    "exit_code": check["exit_code"],
                    "command": eff_verify_cmd,
                }
            )
            if check["ok"]:
                return None, card
            if verify_retries >= _MAX_VERIFY_RETRIES or not writer_sid:
                return (
                    _finish_loop(
                        {
                            "ok": False,
                            "run_id": writer_run_id,
                            "stage": "verify",
                            "status": "needs_action",
                            "needs_action": True,
                            "writer_subagent_id": writer_sid,
                            "writer_model": eff_writer_model,
                            "reviewer_model": eff_reviewer_model,
                            "verify_runs": verify_runs,
                            "verify_error_tail": check["tail"][-1200:],
                            "writer_handoff": card,
                            "review_rounds": [],
                            "error": f"verify_cmd 自检失败已达 {_MAX_VERIFY_RETRIES} 次重试上限（exit {check['exit_code']}），已跳过高价异构 Review，转入 needs_action。",
                        },
                        run_ref=writer_run_id,
                        loop_cwd=writer_cwd,
                    ),
                    card,
                )
            verify_retries += 1
            fix_prompt = (
                f"本地自检命令 `{eff_verify_cmd}` 执行失败（exit {check['exit_code']}，第 {verify_retries}/{_MAX_VERIFY_RETRIES} 次自检打回）。"
                "请先修复以下报错直到自检通过，再按 worker_done 契约汇报（未通过自检前不进入异构审查）：\n"
                f"```\n{check['tail']}\n```"
            )
            fix_res = await codex_send(
                subagent_id=writer_sid,
                prompt=fix_prompt,
                model=eff_writer_model,
                reasoning_effort=writer_effort,
                sandbox="workspace-write",
                contract="worker_done",
                background=False,
            )
            writer_run_id = fix_res.get("run_id") or writer_run_id
            card = fix_res.get("handoff_card") or card
            if not fix_res.get("ok"):
                return (
                    _finish_loop(
                        {
                            "ok": False,
                            "run_id": writer_run_id,
                            "stage": "verify_rework",
                            "status": fix_res.get("status") or "failed",
                            "writer_subagent_id": writer_sid,
                            "writer_model": eff_writer_model,
                            "reviewer_model": eff_reviewer_model,
                            "verify_runs": verify_runs,
                            "writer_handoff": card,
                            "review_rounds": [],
                            "error": fix_res.get("error") or "; ".join(fix_res.get("errors") or []),
                        },
                        run_ref=writer_run_id,
                        loop_cwd=writer_cwd,
                    ),
                    card,
                )

    verify_err, writer_card = await _gate_verify(writer_card)
    if verify_err is not None:
        return verify_err

    review_rounds: list[dict[str, Any]] = []
    reviewer_sid: str | None = None
    last_review_card: dict[str, Any] = {}

    for round_idx in range(1, rounds_cap + 2):
        changed_hint = ", ".join(writer_card.get("changed_files") or [])
        review_prompt = (
            "请以异构模型只读审查当前目录未提交的代码改动（git diff），"
            "严格按 worker_done 契约输出 review_findings（P0-阻断 / P1-高优 / P2-建议）。\n"
            f"原任务目标：{prompt}\n"
            + (f"写手报告变更文件：{changed_hint}\n" if changed_hint else "")
            + (f"写手摘要：{writer_card.get('summary') or ''}\n" if writer_card.get("summary") else "")
        )
        if reviewer_sid is None:
            review_res = await codex_spawn(
                prompt=review_prompt,
                role="Cross-Family Reviewer",
                name=f"{name or 'loop'}-reviewer",
                model=eff_reviewer_model,
                reasoning_effort=reviewer_effort,
                cwd=writer_cwd,
                sandbox="read-only",
                contract="worker_done",
                background=False,
            )
            reviewer_sid = review_res.get("subagent_id")
        else:
            review_res = await codex_send(
                subagent_id=reviewer_sid,
                prompt=f"写手已完成第 {round_idx - 1} 轮定点修复，请重新审查最新 git diff 并按 worker_done 契约输出剩余 P0/P1/P2 问题。",
                model=eff_reviewer_model,
                reasoning_effort=reviewer_effort,
                sandbox="read-only",
                contract="worker_done",
                background=False,
            )

        last_review_run_id = review_res.get("run_id") or writer_run_id
        last_review_card = review_res.get("handoff_card") or {}
        counts = last_review_card.get("severity_counts") or {"P0": 0, "P1": 0, "P2": 0}
        findings = last_review_card.get("review_findings") or []
        actionable = [f for f in findings if str(f.get("severity", "")).upper() in ("P0", "P1")]
        review_rounds.append(
            {
                "round": round_idx,
                "reviewer_subagent_id": reviewer_sid,
                "severity_counts": counts,
                "actionable_count": len(actionable),
                "ok": bool(review_res.get("ok")),
            }
        )

        if not review_res.get("ok"):
            return _finish_loop(
                {
                    "ok": False,
                    "run_id": last_review_run_id,
                    "stage": "review",
                    "status": review_res.get("status") or "failed",
                    "writer_subagent_id": writer_sid,
                    "reviewer_subagent_id": reviewer_sid,
                    "writer_model": eff_writer_model,
                    "reviewer_model": eff_reviewer_model,
                    "review_rounds": review_rounds,
                    "verify_runs": verify_runs,
                    "writer_handoff": writer_card,
                    "review_handoff": last_review_card,
                    "error": review_res.get("error") or "; ".join(review_res.get("errors") or []),
                },
                run_ref=last_review_run_id,
                loop_cwd=writer_cwd,
            )

        # Fail-Closed gate: only a valid, strict (non-fallback) worker_done review card may pass.
        review_valid = (
            isinstance(last_review_card, dict)
            and last_review_card.get("contract") == "worker_done"
            and not bool(last_review_card.get("fallback_parsed"))
            and last_review_card.get("status") in ("done", "needs_review")
            and isinstance(last_review_card.get("review_findings"), list)
            and bool(str(last_review_card.get("summary") or "").strip())
        )
        if not review_valid:
            review_rounds[-1]["review_incomplete"] = True
            return _finish_loop(
                {
                    "ok": False,
                    "run_id": last_review_run_id,
                    "stage": "review",
                    "status": "review_incomplete",
                    "needs_action": True,
                    "review_incomplete": True,
                    "writer_subagent_id": writer_sid,
                    "reviewer_subagent_id": reviewer_sid,
                    "writer_model": eff_writer_model,
                    "reviewer_model": eff_reviewer_model,
                    "review_rounds": review_rounds,
                    "verify_runs": verify_runs,
                    "writer_handoff": writer_card,
                    "review_handoff": last_review_card,
                    "error": "审查员未按严格 worker_done 契约输出有效结构化审查报告（Fail-Closed 已阻止误判通过）。",
                },
                run_ref=last_review_run_id,
                loop_cwd=writer_cwd,
            )

        if counts.get("P0", 0) == 0 and counts.get("P1", 0) == 0:
            p2_items = [f for f in findings if str(f.get("severity", "")).upper() == "P2"]
            return _finish_loop(
                {
                    "ok": True,
                    "run_id": last_review_run_id,
                    "stage": "completed",
                    "status": "done",
                    "writer_subagent_id": writer_sid,
                    "reviewer_subagent_id": reviewer_sid,
                    "writer_model": eff_writer_model,
                    "reviewer_model": eff_reviewer_model,
                    "review_rounds": review_rounds,
                    "verify_runs": verify_runs,
                    "writer_handoff": writer_card,
                    "review_handoff": last_review_card,
                    "p2_suggestions": p2_items,
                },
                run_ref=last_review_run_id,
                loop_cwd=writer_cwd,
            )

        if round_idx > rounds_cap or not writer_sid:
            return _finish_loop(
                {
                    "ok": False,
                    "run_id": last_review_run_id,
                    "stage": "circuit_breaker",
                    "status": "needs_decision",
                    "circuit_breaker_tripped": True,
                    "writer_subagent_id": writer_sid,
                    "reviewer_subagent_id": reviewer_sid,
                    "writer_model": eff_writer_model,
                    "reviewer_model": eff_reviewer_model,
                    "review_rounds": review_rounds,
                    "verify_runs": verify_runs,
                    "writer_handoff": writer_card,
                    "review_handoff": last_review_card,
                    "unresolved_findings": actionable,
                    "decision_question": f"异构写-审-修已达 {rounds_cap} 轮自动打回熔断上限，仍有 {len(actionable)} 条未解决的 P0/P1 分歧，请裁决：",
                    "decision_options": [
                        {"id": "A", "label": "接受当前改动并由我手动微调", "tradeoff": "最快落盘，人工确认剩余边界", "recommended": True},
                        {"id": "B", "label": "沿当前写手上下文再人工补一轮定点修复", "tradeoff": "继续让写手按指定意见修复", "recommended": False},
                        {"id": "C", "label": "撤销本轮改动或改用 Grill Me 重新对齐方案", "tradeoff": "零污染主工作区，适合存在架构分歧时", "recommended": False},
                    ],
                },
                run_ref=last_review_run_id,
                loop_cwd=writer_cwd,
            )

        lines = [
            f"{idx}. [{f.get('severity')}] {f.get('location') or ''}：{f.get('issue') or ''}"
            + (f"（建议：{f.get('suggestion')}）" if f.get("suggestion") else "")
            for idx, f in enumerate(actionable, start=1)
        ]
        rework_prompt = (
            f"异构审查（第 {round_idx} 轮）发现以下 P0/P1 问题，请定点修复并重新运行测试，按 worker_done 契约汇报：\n"
            + "\n".join(lines)
        )
        writer_res = await codex_send(
            subagent_id=writer_sid,
            prompt=rework_prompt,
            model=eff_writer_model,
            reasoning_effort=writer_effort,
            sandbox="workspace-write",
            contract="worker_done",
            background=False,
        )
        writer_run_id = writer_res.get("run_id") or writer_run_id
        writer_card = writer_res.get("handoff_card") or writer_card
        if not writer_res.get("ok"):
            return _finish_loop(
                {
                    "ok": False,
                    "run_id": writer_run_id,
                    "stage": "rework",
                    "status": writer_res.get("status") or "failed",
                    "writer_subagent_id": writer_sid,
                    "reviewer_subagent_id": reviewer_sid,
                    "writer_model": eff_writer_model,
                    "reviewer_model": eff_reviewer_model,
                    "review_rounds": review_rounds,
                    "verify_runs": verify_runs,
                    "writer_handoff": writer_card,
                    "review_handoff": last_review_card,
                    "error": writer_res.get("error") or "; ".join(writer_res.get("errors") or []),
                },
                run_ref=writer_run_id,
                loop_cwd=writer_cwd,
            )
        verify_err, writer_card = await _gate_verify(writer_card)
        if verify_err is not None:
            return verify_err

    return _finish_loop({"ok": False, "status": "failed", "error": "Unexpected loop exit."})


@mcp.tool()
def codex_poll(run_id: str) -> dict[str, Any]:
    """Inspect the live status and progress of a background Codex run without blocking.

    Args:
        run_id: Run identifier returned by a `background=True` call.
    """
    run = _runs.get(run_id)
    if not run:
        return {"ok": False, "error": f"Unknown run_id: {run_id}"}
    summary = run.summary()
    if run.result_payload is not None:
        summary["result"] = run.result_payload
        sv = run.result_payload.get("short_view")
        summary["short_view"] = sv if isinstance(sv, dict) else build_short_view(run.result_payload, run_id=run_id, mode=run.mode)
    else:
        summary["short_view"] = build_short_view(summary, run_id=run_id, mode=run.mode)
    return summary


async def _finished_task_result(run: ActiveRun, task: asyncio.Task[dict[str, Any]]) -> dict[str, Any]:
    try:
        return task.result()
    except asyncio.CancelledError:
        payload = _error_payload(run, "cancelled", "Run cancelled")
    except Exception as exc:
        payload = _error_payload(run, "failed", str(exc))
    if run.status == "running":
        await _finish_run(run, payload)
    return run.result_payload if run.result_payload is not None else payload


@mcp.tool()
async def codex_wait(
    run_ids: list[str],
    timeout_seconds: int = 90,
    timeout_sec: int | None = None,
    return_when: str = "all",
) -> dict[str, Any]:
    """Wait for one or more background Codex subagent runs in safe 90s segments.

    If the segment timeout expires while runs are still active, returns ok=True with live
    progress summaries and a `next_step` telling the coordinator to relay `codex_wait` again
    rather than failing.

    Args:
        run_ids: List of `run_id` values to wait for.
        timeout_seconds: Max seconds for this wait segment (default 90s to avoid client timeouts).
        timeout_sec: Optional alias for `timeout_seconds`.
        return_when: "all" (wait for every run) or "first" (return as soon as any run finishes).
    """
    eff_timeout = timeout_sec if timeout_sec is not None else timeout_seconds
    if return_when not in ("all", "first"):
        return {"ok": False, "error": "return_when must be 'all' or 'first'."}
    if eff_timeout <= 0:
        return {"ok": False, "error": "timeout_seconds must be greater than 0."}

    missing = [rid for rid in run_ids if rid not in _runs]
    pending_map: dict[asyncio.Task[dict[str, Any]], ActiveRun] = {}
    results: dict[str, Any] = {}

    for rid in run_ids:
        run = _runs.get(rid)
        if not run:
            continue
        if run.result_payload is not None:
            results[rid] = run.result_payload
        elif run.task is not None:
            if run.task.done():
                results[rid] = await _finished_task_result(run, run.task)
            else:
                pending_map[run.task] = run

    pending = set(pending_map)
    if pending and (return_when == "all" or not results):
        rw = asyncio.FIRST_COMPLETED if return_when == "first" else asyncio.ALL_COMPLETED
        done, pending = await asyncio.wait(
            pending,
            timeout=eff_timeout,
            return_when=rw,
        )
        for task in done:
            run = pending_map[task]
            results[run.run_id] = await _finished_task_result(run, task)

    still_summaries = [pending_map[task].summary() for task in pending]
    still_ids = [item["run_id"] for item in still_summaries]
    progress = [
        {
            "run_id": item["run_id"],
            "name": item.get("name"),
            "status": item.get("status"),
            "elapsed_seconds": item.get("elapsed_seconds"),
            "last_event": (item.get("progress") or {}).get("last_event_type"),
            "commands_count": (item.get("progress") or {}).get("commands_count", 0),
        }
        for item in still_summaries
    ]
    timed_out = len(still_summaries) > 0
    if timed_out:
        next_step = (
            f"分段等待（{eff_timeout}s）到期，仍有 {len(still_ids)} 个子代理运行中；"
            f"请继续调用 codex_wait({still_ids!r}) 接力等待，或在侧边栏实时查看进度。"
        )
    else:
        next_step = "所有等待的子代理已完成，请向用户汇报精简结论与变更文件。"

    return {
        "ok": True,
        "status": "running" if timed_out else "done",
        "timed_out": timed_out,
        "completed": results,
        "still_running": still_summaries,
        "progress": progress,
        "missing_run_ids": missing,
        "next_step": next_step,
    }


@mcp.tool()
async def codex_cancel(run_id: str) -> dict[str, Any]:
    """Cancel a running background Codex subagent task and terminate its subprocess.

    If the subagent had already started a Codex thread, its `subagent_id`, `thread_id`,
    and partial progress are persisted to the registry (when not `ephemeral`) so you can
    continue the same context via `codex_send` — including with a different model.

    Args:
        run_id: Run identifier to cancel.
    """
    run = _runs.get(run_id)
    if not run:
        read = partial(registry.get_active_run, run_id, orphan_status="cancelled")
        snapshot = await anyio.to_thread.run_sync(read)
        if snapshot is None:
            return {"ok": False, "error": f"Unknown run_id: {run_id}"}
        if snapshot["status"] == "running":
            await anyio.to_thread.run_sync(registry.request_cancel, run_id)
            deadline = time.monotonic() + 3
            while snapshot["status"] == "running" and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
                latest = await anyio.to_thread.run_sync(read)
                if latest is None:
                    return {"ok": False, "error": f"Run {run_id} was removed while awaiting cancellation."}
                snapshot = latest
        return {"ok": True, "run_id": run_id, "status": snapshot["status"],
                "subagent_id": snapshot.get("subagent_id"), "thread_id": snapshot.get("thread_id"),
                "resumable": bool(snapshot.get("resumable")), "cancel_requested": snapshot["status"] == "running"}
    if run.status != "running":
        resumable = bool(
            not run.ephemeral
            and run.subagent_id
            and run.thread_id
            and (run.mode != "fork" or run.status == "completed")
        )
        return {
            "ok": True,
            "run_id": run_id,
            "status": run.status,
            "subagent_id": run.subagent_id,
            "thread_id": run.thread_id,
            "resumable": resumable,
            "note": "Run already finished.",
        }

    task = run.task
    if task is not None:
        _request_local_cancel(run)
        try:
            await asyncio.shield(task)
        except (asyncio.CancelledError, Exception):
            if not task.done():
                raise
    if run.status == "running":
        await _finish_run(run, _error_payload(run, "cancelled", "Run cancelled"))

    resumable = bool(
        not run.ephemeral
        and run.subagent_id
        and run.thread_id
        and run.mode != "fork"
    )
    out: dict[str, Any] = {
        "ok": True,
        "run_id": run_id,
        "status": run.status,
        "subagent_id": run.subagent_id,
        "thread_id": run.thread_id,
        "resumable": resumable,
    }
    if not run.ephemeral and isinstance(run.result_payload, dict):
        for key in ("final_message", "intermediate_messages", "commands_run", "file_changes"):
            val = run.result_payload.get(key)
            if val:
                out[key] = val
    return out


@mcp.tool()
def codex_list_subagents(
    include_runs: bool = True,
    include_native_sessions: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    """List managed Codex subagents, recent runs, and optionally native Codex CLI sessions.

    Args:
        include_runs: Include active and recent runs from the current MCP server process.
        include_native_sessions: List native Codex sessions when enabled by the deployment.
        limit: Max entries per list.
    """
    out: dict[str, Any] = {
        "subagents": registry.list_all(limit=limit),
    }
    if include_runs:
        runs_sorted = sorted(_runs.values(), key=lambda r: r.started_at, reverse=True)
        out["runs"] = [r.summary() for r in runs_sorted[:limit]]
    if include_native_sessions:
        if ALLOW_NATIVE_SESSIONS:
            out["native_sessions"] = list_native_codex_sessions(limit=limit)
        else:
            out["native_sessions"] = []
            out["native_sessions_disabled"] = True
    return out


@mcp.tool()
def codex_get_subagent(
    subagent_id: str,
    include_turns: bool = True,
    max_turns: int = 10,
    include_command_outputs: bool = False,
) -> dict[str, Any]:
    """Inspect a managed subagent's full metadata and turn history, or read a native Codex session.

    Args:
        subagent_id: Managed `subagent_id`, `name`, or native Codex `thread_id`.
        include_turns: Include per-turn prompt/response/tool history.
        max_turns: Maximum number of recent turns to return.
        include_command_outputs: Include stdout/stderr previews for commands run in each turn.
    """
    entry = registry.resolve(subagent_id)
    if entry:
        data = _detail_metadata(entry)
        if include_turns:
            turns = entry.get("turns", [])[-max_turns:] if max_turns > 0 else []
            data["turns"] = _detail_turns(turns, include_command_outputs)
        return {"found": True, "source": "registry", "subagent": data}

    if _is_allowed_native_session(subagent_id):
        if include_turns and max_turns > 0:
            messages = read_native_session_messages(subagent_id, max_messages=max_turns * 2)
            if messages:
                return {
                    "found": True,
                    "source": "native_codex_session",
                    "thread_id": subagent_id,
                    "messages": messages,
                }
        metadata = read_native_session_metadata(subagent_id)
        if metadata is not None:
            if include_turns:
                metadata["messages"] = []
            return {"found": True, "source": "native_codex_session", **metadata}

    return {"found": False, "error": f"No managed subagent or native session found for {subagent_id!r}"}


def _detail_metadata(entry: dict) -> dict:
    return {**{k: v for k, v in entry.items() if k not in ("turns", "pending_recovery")},
            "has_pending_recovery": bool(entry.get("pending_recovery"))}


def _detail_turns(turns: list, outputs: bool) -> list:
    if outputs:
        return turns
    return [dict(turn, commands_run=[{k: c.get(k) for k in ("command", "exit_code", "status")}
                                     for c in turn.get("commands_run") or []]) for turn in turns]


@mcp.tool()
async def codex_delete_subagent(
    subagent_id: str,
    delete_codex_session_on_disk: bool = False,
) -> dict[str, Any]:
    """Remove a subagent from the MCP registry and optionally delete its underlying Codex session.

    Args:
        subagent_id: Managed `subagent_id`, `name`, or `thread_id`.
        delete_codex_session_on_disk: If True, also invokes `codex delete <thread_id>`.
    """
    entry = registry.resolve(subagent_id)
    if entry is None and not _is_allowed_native_session(subagent_id):
        return {"ok": False, "error": f"No managed subagent found for {subagent_id!r}."}
    sid = entry["subagent_id"] if entry is not None else None
    thread_id = entry.get("thread_id") if entry is not None else subagent_id
    async with _session_lock(thread_id, sid):
        try:
            entry = _resolve_locked_session(sid, thread_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        sid = entry["subagent_id"] if entry is not None else None

        disk_result = None
        if sid and await anyio.to_thread.run_sync(registry.has_running_subagent, sid):
            return {"ok": False, "error": "Cancel the active run before deleting this subagent.",
                    "removed_from_registry": False, "disk_delete": None, "subagent_id": sid, "thread_id": thread_id}
        if delete_codex_session_on_disk:
            if not thread_id:
                disk_result = {"ok": False, "error": f"Subagent {subagent_id!r} has no recorded thread_id."}
            else:
                try:
                    disk_result = await delete_codex_session(thread_id)
                except Exception as exc:
                    disk_result = {"ok": False, "error": str(exc)}

        ok = disk_result is None or disk_result["ok"]
        try:
            removed = await anyio.to_thread.run_sync(registry.delete, sid) if ok and sid is not None else None
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "removed_from_registry": False, "disk_delete": disk_result}
        if removed:
            for rid, run in list(_runs.items()):
                if run.subagent_id == sid and run.task is None:
                    del _runs[rid]
        return {
            "ok": ok,
            "removed_from_registry": removed is not None,
            "subagent_id": sid,
            "thread_id": thread_id,
            "disk_delete": disk_result,
        }


_HEAVY_PROGRESS_KEYS = frozenset(
    {"live_messages", "live_reasoning", "recent_commands", "recent_file_changes"}
)


def _compact_run_for_snapshot(
    run_snapshot: dict[str, Any], managed_ids: set[str]
) -> dict[str, Any]:
    if run_snapshot.get("status") == "running":
        return run_snapshot
    sid = run_snapshot.get("subagent_id")
    if not sid or sid not in managed_ids:
        return run_snapshot
    progress = run_snapshot.get("progress")
    has_heavy_progress = isinstance(progress, dict) and bool(
        _HEAVY_PROGRESS_KEYS.intersection(progress)
    )
    has_prompt_text = "prompt_text" in run_snapshot
    if not has_heavy_progress and not has_prompt_text:
        return run_snapshot
    slim = {k: v for k, v in run_snapshot.items() if k != "prompt_text"}
    if has_heavy_progress:
        slim["progress"] = {
            k: v for k, v in progress.items() if k not in _HEAVY_PROGRESS_KEYS
        }
    return slim


def _read_snapshot_disk_state(
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    catalog = list_available_models()
    db_runs = registry.list_active_runs(limit=limit)
    subagents = registry.list_all(limit=limit)
    return catalog, db_runs, subagents


_MAX_AUTO_MODEL_SWITCHES = 1


def _auto_switch_backoff_seconds() -> float:
    raw = os.environ.get("CODEX_SUBAGENT_FAILOVER_BACKOFF", "3.0")
    try:
        return max(0.0, min(30.0, float(raw)))
    except ValueError:
        return 3.0


def _is_rate_limit_error(res: CodexRunResult) -> bool:
    if res.ok:
        return False
    blob = " ".join([*(res.errors or []), *(res.warnings or []), res.final_message or ""]).lower()
    return any(
        needle in blob
        for needle in (
            "429",
            "rate limit",
            "rate_limit",
            "too many requests",
            "quota exceeded",
            "insufficient_quota",
            "overloaded",
            "gateway_key_held",
        )
    )


_active_workspace_cwd: str | None = None
_recent_workspace_cwds: list[str] = []
_workspace_cache_path: Path | None = None
_conversation_brief_cache: dict[str, Any] | None = None
_conversation_brief_path: Path | None = None


def _brief_state_file() -> Path:
    return registry.path.parent / "conversation_brief.json"


def _save_conversation_brief(
    brief: str | None,
    *,
    cwd: str | None = None,
    suggested_questions: list[str] | None = None,
) -> dict[str, Any] | None:
    global _conversation_brief_cache, _conversation_brief_path
    text = redact_secrets(str(brief or "")).strip()
    if not text:
        return None
    text = text[:2400]
    questions = [
        redact_secrets(str(q or "")).strip()[:160]
        for q in (suggested_questions or [])
        if str(q or "").strip()
    ][:4]
    record: dict[str, Any] = {
        "brief": text,
        "cwd": str(cwd or ""),
        "suggested_questions": questions,
        "updated_at": utc_now(),
    }
    path = _brief_state_file()
    _conversation_brief_cache = record
    _conversation_brief_path = path
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def _load_conversation_brief() -> dict[str, Any] | None:
    global _conversation_brief_cache, _conversation_brief_path
    path = _brief_state_file()
    if _conversation_brief_path == path and _conversation_brief_cache is not None:
        return dict(_conversation_brief_cache)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("brief"), str) and raw["brief"].strip():
            _conversation_brief_cache = raw
            _conversation_brief_path = path
            return dict(raw)
    except (OSError, ValueError):
        pass
    _conversation_brief_cache = None
    _conversation_brief_path = path
    return None


def _find_active_writer_conflict(target_cwd: str | None, *, exclude_run_id: str | None = None) -> dict[str, Any] | None:
    """Return an active non-worktree write run occupying the same cwd, if any."""
    if not target_cwd:
        return None
    target_key = os.path.normcase(str(Path(target_cwd).resolve()))
    candidates: list[dict[str, Any]] = []
    for run in _runs.values():
        if run.status != "running" or run.run_id == exclude_run_id:
            continue
        candidates.append(run.summary())
    try:
        for row in registry.list_active_runs(limit=100):
            if row.get("status") != "running" or row.get("run_id") == exclude_run_id:
                continue
            candidates.append(row)
    except Exception:
        pass
    for item in candidates:
        if item.get("sandbox") not in ("workspace-write", "danger-full-access"):
            continue
        if item.get("worktree"):
            continue
        cwd = item.get("cwd")
        if not cwd:
            continue
        try:
            if os.path.normcase(str(Path(cwd).resolve())) == target_key:
                return item
        except OSError:
            continue
    return None


def _workspace_state_file() -> Path:
    return Path(registry.path).parent / "workspace.json"


def _normalize_workspace_dir(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(text)
        path_part = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt":
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                path_part = f"//{parsed.netloc}{path_part}"
            elif len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
                path_part = path_part[1:]
        text = path_part
    try:
        resolved = Path(text).expanduser().resolve()
        if resolved.is_dir():
            return str(resolved)
    except OSError:
        return None
    return None


def _load_workspace_state() -> tuple[str | None, list[str]]:
    global _active_workspace_cwd, _recent_workspace_cwds, _workspace_cache_path
    path = _workspace_state_file()
    if _workspace_cache_path == path and (_active_workspace_cwd or _recent_workspace_cwds):
        return _active_workspace_cwd, list(_recent_workspace_cwds)
    _workspace_cache_path = path
    _active_workspace_cwd = None
    _recent_workspace_cwds = []
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                saved_active = _normalize_workspace_dir(data.get("active_cwd"))
                saved_recent = [
                    p for item in (data.get("recent_cwds") or [])
                    if (p := _normalize_workspace_dir(item))
                ]
                _active_workspace_cwd = saved_active
                _recent_workspace_cwds = saved_recent[:12]
    except (OSError, ValueError):
        pass
    return _active_workspace_cwd, list(_recent_workspace_cwds)


def _remember_workspace_cwd(raw: str | None) -> str | None:
    global _active_workspace_cwd, _recent_workspace_cwds, _workspace_cache_path
    normalized = _normalize_workspace_dir(raw)
    if not normalized:
        return None
    _, recent = _load_workspace_state()
    path = _workspace_state_file()
    key = os.path.normcase(normalized)
    next_recent = [normalized, *[p for p in recent if os.path.normcase(p) != key]][:12]
    _workspace_cache_path = path
    _active_workspace_cwd = normalized
    _recent_workspace_cwds = next_recent
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"active_cwd": normalized, "recent_cwds": next_recent}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    return normalized


async def _discover_client_roots() -> list[str]:
    """Query standard MCP roots/list when the host advertises roots support."""
    try:
        ctx = request_ctx.get()
    except LookupError:
        return []
    session = getattr(ctx, "session", None)
    client_params = getattr(session, "client_params", None)
    capabilities = getattr(client_params, "capabilities", None)
    if session is None or getattr(capabilities, "roots", None) is None:
        return []
    roots_out: list[str] = []
    try:
        with anyio.move_on_after(1.0):
            result = await session.list_roots()
            for root in getattr(result, "roots", None) or []:
                uri = str(getattr(root, "uri", "") or "")
                normalized = _normalize_workspace_dir(uri)
                if normalized and normalized not in roots_out:
                    roots_out.append(normalized)
    except Exception:
        return []
    if roots_out:
        _remember_workspace_cwd(roots_out[0])
    return roots_out


def _resolve_workspace_context(
    explicit_cwd: str | None,
    client_roots: list[str],
    subagents: list[dict[str, Any]],
) -> tuple[str | None, list[str]]:
    active_saved, recent_saved = _load_workspace_state()
    env_cwd = _normalize_workspace_dir(os.environ.get("CODEX_SUBAGENT_DEFAULT_CWD"))
    explicit_norm = _remember_workspace_cwd(explicit_cwd) if explicit_cwd else None
    subagent_cwds = [
        p for entry in subagents
        if (p := _normalize_workspace_dir(entry.get("cwd")))
    ]
    default_cwd = (
        explicit_norm
        or (client_roots[0] if client_roots else None)
        or active_saved
        or env_cwd
        or (subagent_cwds[0] if subagent_cwds else None)
    )
    roots: list[str] = []
    seen: set[str] = set()
    for candidate in (default_cwd, *client_roots, *recent_saved, env_cwd, *subagent_cwds):
        if not candidate:
            continue
        k = os.path.normcase(candidate)
        if k not in seen:
            seen.add(k)
            roots.append(candidate)
        if len(roots) >= 12:
            break
    return default_cwd, roots


def _assemble_ui_snapshot(
    limit: int,
    catalog: dict[str, Any],
    db_runs: list[dict[str, Any]],
    subagents: list[dict[str, Any]],
    in_memory_runs: list[tuple[str, dict[str, Any]]],
    *,
    explicit_cwd: str | None = None,
    client_roots: list[str] | None = None,
) -> dict[str, Any]:
    managed_ids = {
        entry["subagent_id"] for entry in subagents if entry.get("subagent_id")
    }
    runs = {snapshot["run_id"]: snapshot for snapshot in db_runs}
    # SQLite is authoritative for retained history, including deletion from another monitor.
    runs.update((rid, snap) for rid, snap in in_memory_runs if snap["status"] == "running" or rid in runs)
    merged_active_runs = sorted(
        runs.values(),
        key=lambda snapshot: (
            snapshot["status"] == "running",
            snapshot.get("updated_at") or snapshot.get("finished_at") or snapshot["started_at"],
        ),
        reverse=True,
    )[:limit]
    compact_runs = [
        _compact_run_for_snapshot(snapshot, managed_ids) for snapshot in merged_active_runs
    ]
    default_cwd, workspace_roots = _resolve_workspace_context(explicit_cwd, list(client_roots or []), subagents)
    brief_record = _load_conversation_brief()
    out: dict[str, Any] = {
        "ok": True,
        "server_time": utc_now(),
        "config": {
            "default_model": catalog["mcp_default_model"],
            "default_effort": DEFAULT_EFFORT,
            "default_sandbox": DEFAULT_SANDBOX,
            "max_sandbox": catalog["mcp_max_sandbox"],
            "supported_sandboxes": catalog["supported_sandboxes"],
            "default_add_dirs": catalog["mcp_default_add_dirs"],
            "default_cwd": default_cwd,
            "workspace_roots": workspace_roots,
        },
        "models": catalog["models"],
        "active_runs": compact_runs,
        "subagents": subagents,
    }
    if brief_record:
        out["conversation_brief"] = brief_record
    return out


def _build_ui_snapshot(limit: int = 100, *, explicit_cwd: str | None = None, client_roots: list[str] | None = None) -> dict[str, Any]:
    limit = max(0, limit)
    catalog, db_runs, subagents = _read_snapshot_disk_state(limit)
    in_memory_runs = [(run.run_id, run.summary()) for run in _runs.values()]
    return _assemble_ui_snapshot(
        limit, catalog, db_runs, subagents, in_memory_runs,
        explicit_cwd=explicit_cwd, client_roots=client_roots,
    )


async def _build_ui_snapshot_async(limit: int = 100, *, explicit_cwd: str | None = None) -> dict[str, Any]:
    limit = max(0, limit)
    client_roots = await _discover_client_roots()
    catalog, db_runs, subagents = await anyio.to_thread.run_sync(
        _read_snapshot_disk_state, limit
    )
    in_memory_runs = [(run.run_id, run.summary()) for run in _runs.values()]
    return _assemble_ui_snapshot(
        limit, catalog, db_runs, subagents, in_memory_runs,
        explicit_cwd=explicit_cwd, client_roots=client_roots,
    )


@mcp.tool()
async def codex_open_monitor(
    filter_status: str | None = None,
    focus_subagent_id: str | None = None,
    open_run_ids: list[str] | None = None,
    cwd: str | None = None,
    conversation_brief: str | None = None,
    suggested_questions: list[str] | None = None,
) -> dict[str, Any]:
    """Open or refresh the Codex Subagents monitor with a live snapshot.

    Args:
        filter_status: Optional initial status filter for the monitor.
        focus_subagent_id: Optional subagent_id or run_id to focus immediately in the monitor.
        open_run_ids: Optional list of run_ids or subagent_ids to auto-open as top tabs (e.g. parallel A/B runs).
        cwd: Optional active workspace directory to bind as the default project path in the monitor.
        conversation_brief: Optional concise summary of the current main-chat goal/plan to show in the pane.
        suggested_questions: Optional list of up to 4 quick follow-up prompts for the user to click in the pane.
    """
    if conversation_brief and conversation_brief.strip():
        _save_conversation_brief(conversation_brief, cwd=cwd, suggested_questions=suggested_questions)
    snapshot = await _build_ui_snapshot_async(limit=16, explicit_cwd=cwd)
    # The opening result is also stored in the host conversation. The app polls for live details.
    fields = ("run_id", "subagent_id", "thread_id", "name", "cwd", "model", "status", "mode", "turn_count", "updated_at")
    for key in ("active_runs", "subagents"):
        snapshot[key] = [{k: _clip_bytes(row[k], 384) if isinstance(row[k], str) else row[k]
                          for k in fields if k in row} for row in snapshot[key]]
    compact_models: list[dict[str, Any]] = []
    for row in snapshot.get("models") or []:
        if not isinstance(row, dict) or not row.get("slug"):
            continue
        compact_models.append(
            {
                "slug": _clip_bytes(str(row["slug"]), 160),
                "display_name": _clip_bytes(str(row.get("display_name") or row["slug"]), 160),
                "default_reasoning_effort": row.get("default_reasoning_effort"),
                "supported_reasoning_efforts": list(row.get("supported_reasoning_efforts") or [])[:12],
                "quota": row.get("quota") if isinstance(row.get("quota"), dict) else None,
            }
        )
        if len(compact_models) >= 200:
            break
    snapshot["models"] = compact_models
    config = snapshot["config"]
    config["default_add_dirs"] = [_clip_bytes(d, 384) for d in config["default_add_dirs"][:8]]
    config["workspace_roots"] = [_clip_bytes(d, 384) for d in (config.get("workspace_roots") or [])[:12]]
    for key, value in config.items():
        if isinstance(value, str):
            config[key] = _clip_bytes(value, 384)
    if filter_status is not None:
        snapshot["filter_status"] = _clip_bytes(filter_status, 120)
    if focus_subagent_id is not None:
        snapshot["focus_subagent_id"] = _clip_bytes(focus_subagent_id, 384)
    if open_run_ids:
        cleaned_ids = [_clip_bytes(str(rid).strip(), 128) for rid in open_run_ids if str(rid or "").strip()][:12]
        if cleaned_ids:
            snapshot["open_run_ids"] = cleaned_ids
    return snapshot


@mcp.tool()
async def codex_ui_snapshot(limit: int = 100) -> dict[str, Any]:
    """Return the monitor's current model catalog, runs, and managed subagents."""
    return await _build_ui_snapshot_async(limit=limit)


@mcp.tool()
async def codex_ui_subagent_detail(
    subagent_id: str,
    max_turns: int = 20,
    include_command_outputs: bool = True,
    before_turn: int | None = None,
) -> dict[str, Any]:
    """Read a chronological page ending before the given 1-based turn ordinal."""
    return await anyio.to_thread.run_sync(_read_detail_page, subagent_id, max_turns, include_command_outputs, before_turn)


_DETAIL_BYTES = 700 * 1024


def _clip_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    return text if len(raw) <= limit else raw[:limit - 3].decode("utf-8", "ignore") + "..."


def _wire_text_bytes(value: Any) -> int:
    # Budget both the JSON object and its escaped representation inside MCP TextContent.
    text = json.dumps(value, ensure_ascii=False)
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _trim_large_strings(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return _clip_bytes(value, limit)
    if isinstance(value, list):
        return [_trim_large_strings(item, limit) for item in value]
    if isinstance(value, dict):
        return {k: _trim_large_strings(v, limit) for k, v in value.items()}
    return value


def _read_detail_page(sid: str, count: int, outputs: bool, before: int | None) -> dict:
    if before is not None and before < 1:
        return {"found": False, "error": "before_turn must be a positive 1-based ordinal."}
    entry = registry.resolve(sid)
    if entry is None:
        if _is_allowed_native_session(sid):
            from state_store import read_native_session_page
            native = read_native_session_page(sid, max(0, count), before)
            if native is not None:
                return native
        return {"found": False, "error": f"No subagent found for {_clip_bytes(sid, 256)!r}."}
    total = len(entry["turns"])
    end = total if before is None else min(total, before - 1)
    turns = _detail_turns(entry["turns"][max(0, end - max(0, count)):end], outputs)
    meta = _detail_metadata(entry)

    def page() -> dict:
        pagination = {"total_turns": total, "oldest_turn_ordinal": end - len(turns) + 1 if turns else None,
                      "has_more_turns": end > len(turns)}
        return {"found": True, "source": "registry", **pagination, "subagent": {**meta, **pagination, "turns": turns}}

    excess = _wire_text_bytes(page()) - _DETAIL_BYTES
    if excess <= 0:
        return page()
    meta["content_truncated"] = True
    excess += 128  # Room for the truncation indicator and pagination digits.
    for turn in turns:
        for cmd in turn.get("commands_run") or []:
            preview = cmd.get("output_preview")
            if isinstance(preview, str):
                cmd["output_preview"] = _clip_bytes(preview, 192)
                excess -= _wire_text_bytes(preview) - _wire_text_bytes(cmd["output_preview"])
        if excess <= 0:
            return page()
    for i, turn in enumerate(turns):
        reduced = _trim_large_strings(turn, 8192)
        excess -= _wire_text_bytes(turn) - _wire_text_bytes(reduced)
        turns[i] = reduced
        if excess <= 0:
            return page()

    # Large arrays of short fields can exceed the limit even after individual strings fit.
    if _wire_text_bytes(meta) > 32 * 1024:
        meta = {k: _clip_bytes(v, 512) if isinstance(v, str) else v for k, v in meta.items()
                if isinstance(v, (str, int, float, bool)) or v is None}
    available = _DETAIL_BYTES - _wire_text_bytes(meta) - 1024
    kept = []
    for turn in reversed(turns):
        size = _wire_text_bytes(turn) + 4
        if size > available:
            if not kept:
                kept.append({k: v for k, v in turn.items() if k in ("timestamp", "mode", "status", "prompt_text", "final_message")
                             and isinstance(v, str)})
            break
        kept.append(turn)
        available -= size
    turns = list(reversed(kept))
    return page()


@mcp.tool()
def codex_ui_resolve_file(path: str, cwd: str | None = None, subagent_id: str | None = None) -> dict[str, Any]:
    """Resolve a regular file inside a run directory and the deployment's allowed roots."""
    entry = registry.resolve(subagent_id) if subagent_id else None
    if subagent_id and (entry is None or entry["subagent_id"] != subagent_id):
        return {"ok": False, "error": "Unknown subagent_id."}
    try:
        origin = Path((entry or {}).get("cwd") or Path.cwd()).expanduser().resolve(strict=True)
        base = (origin / Path(cwd).expanduser()).resolve(strict=True) if cwd else origin
        roots = [origin if entry else base, *((origin / d).resolve() for d in (entry or {}).get("add_dirs") or [])]
        if not base.is_dir() or not any(base.is_relative_to(root) for root in roots):
            raise ValueError("cwd is outside the subagent directories or is not a directory.")
        target = (base / Path(path).expanduser()).resolve(strict=True)
        resolve_run_path(target, base, "file")  # Deployment roots also apply to trusted add_dirs.
        if not target.is_file() or not any(root in target.parents for root in roots):
            raise ValueError("Expected a regular file inside the allowed directories.")
        return {"ok": True, "uri": target.as_uri(), "resolved_path": str(target)}
    except (OSError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def codex_ui_state(action: str = "get", state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Get or replace the monitor's persistent UI preferences."""
    if action not in ("get", "set") or (action == "set" and not isinstance(state, dict)):
        return {"ok": False, "error": "Use get, or set with a JSON object."}
    try:
        return {"ok": True, "state": registry.monitor_state(state if action == "set" else None)}
    except (TypeError, ValueError, RecursionError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def codex_ui_rename_subagent(subagent_id: str, name: str) -> dict[str, Any]:
    """Rename a managed subagent by its stable ID."""
    name = name.strip()
    if not 1 <= len(name) <= 120:
        return {"ok": False, "error": "Name must contain 1 to 120 characters."}
    if not registry.rename(subagent_id, name):
        return {"ok": False, "error": "Unknown subagent_id."}
    return {"ok": True, "subagent_id": subagent_id, "name": name}


@mcp.tool()
def codex_ui_file_diff(subagent_id: str, path: str) -> dict[str, Any]:
    """Return bounded unified diff for a changed file inside a managed subagent's working directory."""
    entry = registry.resolve(subagent_id)
    if entry is None:
        return {"ok": False, "error": f"Unknown subagent_id {subagent_id!r}."}
    base_cwd = entry.get("cwd")
    if not base_cwd:
        return {"ok": False, "error": "Subagent has no recorded cwd."}
    try:
        base = resolve_run_path(base_cwd, Path.cwd(), "cwd")
        resolve_run_path(path, base, "path")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return read_file_diff(base, path)


@mcp.tool()
def codex_ui_git_status(cwd: str) -> dict[str, Any]:
    """Inspect git dirty state, worktrees, and concurrent writer presence for a directory."""
    try:
        base = resolve_run_path(cwd, Path.cwd(), "cwd")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    info = inspect_workspace_git(base)
    conflict = _find_active_writer_conflict(str(base))
    return {
        "ok": True,
        **info,
        "has_active_writer": conflict is not None,
        "active_writer": (
            {"run_id": conflict.get("run_id"), "name": conflict.get("name"), "subagent_id": conflict.get("subagent_id")}
            if conflict
            else None
        ),
    }


@mcp.tool()
def codex_ui_worktree_merge(subagent_id: str, target_cwd: str | None = None) -> dict[str, Any]:
    """Safely preflight-merge a subagent's linked worktree into the main worktree (--no-commit --no-ff)."""
    entry = registry.resolve(subagent_id)
    if entry is None:
        return {"ok": False, "error": f"Unknown subagent_id {subagent_id!r}."}
    wt_cwd = entry.get("cwd")
    if not wt_cwd:
        return {"ok": False, "error": "Subagent has no recorded cwd."}
    try:
        resolve_run_path(wt_cwd, Path.cwd(), "cwd")
        if target_cwd:
            target_cwd = str(resolve_run_path(target_cwd, Path.cwd(), "target_cwd"))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return safe_merge_worktree(wt_cwd, target_cwd=target_cwd)


@mcp.tool()
def codex_ui_worktree_gc(cwd: str | None = None, max_age_days: int = 7, dry_run: bool = False) -> dict[str, Any]:
    """Clean up stale/orphan linked git worktrees while protecting active running subagents."""
    active_saved, _ = _load_workspace_state()
    target = cwd or active_saved
    if not target:
        return {"ok": True, "removed": [], "skipped": [], "note": "未指定工作目录。"}
    try:
        base = resolve_run_path(target, Path.cwd(), "cwd")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    protected: set[str] = set()
    for run in _runs.values():
        if run.status == "running" and run.details.get("cwd"):
            protected.add(str(run.details["cwd"]))
    return cleanup_orphan_worktrees(base, max_age_days=max_age_days, protected_cwds=protected, dry_run=dry_run)


install_mcp_app_support(
    mcp,
    tool_meta={
        "codex_open_monitor": MONITOR_ENTRYPOINT_META,
        "codex_ui_snapshot": APP_ONLY_META,
        "codex_ui_subagent_detail": APP_ONLY_META,
        "codex_ui_resolve_file": APP_ONLY_META,
        "codex_ui_state": APP_ONLY_META,
        "codex_ui_rename_subagent": APP_ONLY_META,
        "codex_ui_file_diff": APP_ONLY_META,
        "codex_ui_git_status": APP_ONLY_META,
        "codex_ui_worktree_merge": APP_ONLY_META,
        "codex_ui_worktree_gc": APP_ONLY_META,
        "codex_list_models": MODEL_AND_APP_META,
        "codex_spawn": MODEL_AND_APP_META,
        "codex_send": MODEL_AND_APP_META,
        "codex_fork": MODEL_AND_APP_META,
        "codex_review": MODEL_AND_APP_META,
        "codex_write_review_loop": MODEL_AND_APP_META,
        "codex_poll": MODEL_AND_APP_META,
        "codex_wait": MODEL_AND_APP_META,
        "codex_cancel": MODEL_AND_APP_META,
        "codex_list_subagents": MODEL_AND_APP_META,
        "codex_get_subagent": MODEL_AND_APP_META,
        "codex_delete_subagent": MODEL_AND_APP_META,
    },
)


def _known_client_request_methods() -> set[str]:
    methods: set[str] = set()
    root_field = mcp_types.ClientRequest.model_fields.get("root")
    if root_field is None:
        return methods
    for member in typing.get_args(root_field.annotation):
        method_field = getattr(member, "model_fields", {}).get("method")
        if method_field is not None:
            methods.update(
                val for val in typing.get_args(method_field.annotation) if isinstance(val, str)
            )
    return methods


_KNOWN_REQUEST_METHODS = _known_client_request_methods()


class _CancelRequest(Exception):
    """Ordered transport message that can also pass through the MCP 1.2 session."""


@asynccontextmanager
async def _resilient_stdio_server():
    """Stdio MCP transport that replies with JSON-RPC errors instead of crashing on unknown methods.

    Older `mcp` SDK releases (such as 1.2.x) raise an uncaught Pydantic ValidationError inside
    `BaseSession._receive_loop` when a host sends a newer or host-specific probe method (for
    example `server/discover`), leaving the stdio pipe hung until host timeout. Pre-validating
    requests here lets us return standard JSON-RPC `-32601 Method not found` / `-32602 Invalid
    params` responses and ignore unknown notifications so standard MCP initialization succeeds.
    """
    stdin = anyio.wrap_file(sys.stdin)
    stdout = anyio.wrap_file(sys.stdout)

    read_stream_writer, read_stream = anyio.create_memory_object_stream[
        mcp_types.JSONRPCMessage | Exception
    ](256)
    write_stream, write_stream_reader = anyio.create_memory_object_stream[
        mcp_types.JSONRPCMessage
    ](256)

    async def _send_error(request_id: Any, code: int, message: str) -> None:
        err_msg = mcp_types.JSONRPCMessage(
            mcp_types.JSONRPCError(
                jsonrpc="2.0",
                id=request_id,
                error=mcp_types.ErrorData(code=code, message=message),
            )
        )
        await write_stream.send(err_msg)

    async def stdin_reader() -> None:
        try:
            async with read_stream_writer:
                async for raw_line in stdin:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        raw_obj = json.loads(line)
                    except Exception:
                        continue

                    try:
                        message = mcp_types.JSONRPCMessage.model_validate(raw_obj)
                    except Exception:
                        if isinstance(raw_obj, dict) and "id" in raw_obj and raw_obj["id"] is not None:
                            await _send_error(
                                raw_obj["id"],
                                mcp_types.INVALID_REQUEST,
                                "Invalid JSON-RPC request",
                            )
                        continue

                    root = message.root
                    if isinstance(root, mcp_types.JSONRPCRequest):
                        payload = root.model_dump(by_alias=True, mode="json", exclude_none=True)
                        try:
                            mcp_types.ClientRequest.model_validate(payload)
                        except ValidationError:
                            if root.method not in _KNOWN_REQUEST_METHODS:
                                await _send_error(
                                    root.id,
                                    mcp_types.METHOD_NOT_FOUND,
                                    f"Method not found: {root.method}",
                                )
                            else:
                                await _send_error(
                                    root.id,
                                    mcp_types.INVALID_PARAMS,
                                    f"Invalid params for method: {root.method}",
                                )
                            continue
                    elif isinstance(root, mcp_types.JSONRPCNotification):
                        if root.method == "notifications/cancelled":
                            request_id = (root.params or {}).get("requestId")
                            if type(request_id) in (str, int):
                                await read_stream_writer.send(_CancelRequest(request_id))
                            continue
                        payload = root.model_dump(by_alias=True, mode="json", exclude_none=True)
                        try:
                            mcp_types.ClientNotification.model_validate(payload)
                        except ValidationError:
                            # Per JSON-RPC 2.0, unknown notifications are ignored without response.
                            continue

                    await read_stream_writer.send(SessionMessage(message) if SessionMessage else message)
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async def stdout_writer() -> None:
        try:
            async with write_stream_reader:
                async for message in write_stream_reader:
                    if SessionMessage and isinstance(message, SessionMessage):
                        message = message.message
                    response = message.root
                    if (
                        isinstance(response, mcp_types.JSONRPCResponse)
                        and "protocolVersion" in response.result
                        and "serverInfo" in response.result
                    ):
                        # MCP 1.2 omits instructions from its initialize response.
                        response.result.setdefault("instructions", _SERVER_INSTRUCTIONS)
                    serialized = message.model_dump_json(by_alias=True, exclude_none=True)
                    await stdout.write(serialized + "\n")
                    await stdout.flush()
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, BrokenPipeError):
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(stdin_reader)
        tg.start_soon(stdout_writer)
        try:
            yield read_stream, write_stream
        finally:
            await write_stream.aclose()


async def _run_concurrent_server(
    lowlevel_server: Any,
    read_stream: Any,
    write_stream: Any,
    initialization_options: Any,
    raise_exceptions: bool = False,
) -> None:
    """Dispatch incoming MCP requests concurrently instead of serially.

    `mcp 1.2.x`'s `Server.run()` awaits each request handler sequentially inside its
    `async for message in session.incoming_messages` loop. When any conversation is blocked
    in `codex_wait` or a synchronous `codex_spawn`/`codex_send`, that serial loop stalls
    `resources/read`, `codex_open_monitor`, `codex_ui_snapshot`, `codex_cancel`, and
    `codex_poll` for every open side pane and conversation until timeout.
    """

    in_flight: dict[str | int, anyio.CancelScope] = {}

    async def handle_request(session: ServerSession, message: RequestResponder, scope: anyio.CancelScope) -> None:
        req = message.request.root
        try:
            with message if hasattr(message, "__enter__") else nullcontext():
                with scope:
                    await anyio.lowlevel.checkpoint()
                    handler = lowlevel_server.request_handlers.get(type(req))
                    if handler is None:
                        response = mcp_types.ErrorData(code=mcp_types.METHOD_NOT_FOUND, message="Method not found")
                    else:
                        context = {"lifespan_context": None} if "lifespan_context" in RequestContext.__dataclass_fields__ else {}
                        token = request_ctx.set(RequestContext(message.request_id, message.request_meta, session, **context))
                        try:
                            response = await handler(req)
                        except McpError as err:
                            response = err.error
                        except Exception as err:
                            if raise_exceptions:
                                raise
                            response = mcp_types.ErrorData(code=0, message=str(err))
                        finally:
                            request_ctx.reset(token)
                if scope.cancel_called:
                    response = mcp_types.ErrorData(code=-32800, message="Request cancelled")
                await message.respond(response)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass
        finally:
            in_flight.pop(message.request_id, None)

    async with (
        ServerSession(read_stream, write_stream, initialization_options) as session,
        anyio.create_task_group() as tg,
    ):
        try:
            async for message in session.incoming_messages:
                if isinstance(message, _CancelRequest):
                    scope = in_flight.get(message.args[0])
                    if scope:
                        scope.cancel()
                elif isinstance(message, RequestResponder):
                    scope = in_flight[message.request_id] = anyio.CancelScope()
                    tg.start_soon(handle_request, session, message, scope)
                elif isinstance(message, mcp_types.ClientNotification):
                    handler = lowlevel_server.notification_handlers.get(type(message.root))
                    if handler:
                        tg.start_soon(handler, message.root)
                elif raise_exceptions and isinstance(message, Exception):
                    raise message
        finally:
            tg.cancel_scope.cancel()


async def _run_stdio_async() -> None:
    try:
        async with _resilient_stdio_server() as (read_stream, write_stream):
            await _run_concurrent_server(mcp._mcp_server, read_stream, write_stream,
                                         mcp._mcp_server.create_initialization_options())
    finally:
        with anyio.CancelScope(shield=True):
            active = [r for r in _runs.values() if r.task is not None]
            for run in active:
                _request_local_cancel(run)
            await asyncio.gather(*(codex_cancel(r.run_id) for r in active if r.status == "running"))
            await asyncio.gather(*(r.task for r in active if r.task is not None), return_exceptions=True)


def main() -> None:
    # Ensure LF-only UTF-8 stdio on Windows so strict JSON-RPC clients never hang on CRLF or buffering.
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", newline="\n", write_through=True)
        except Exception:
            pass
    anyio.run(_run_stdio_async)


if __name__ == "__main__":
    main()
