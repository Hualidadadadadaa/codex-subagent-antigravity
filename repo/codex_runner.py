"""Codex CLI runner, model catalog discovery, prompt handoff, and JSONL event parsing."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import repeat
from pathlib import Path
from typing import Any, Callable

import anyio

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

DEFAULT_EFFORT = os.environ.get("CODEX_SUBAGENT_DEFAULT_EFFORT", "medium")
DEFAULT_SANDBOX = os.environ.get("CODEX_SUBAGENT_DEFAULT_SANDBOX", "read-only")
DEFAULT_TIMEOUT = int(os.environ.get("CODEX_SUBAGENT_DEFAULT_TIMEOUT", "0"))
DEFAULT_IDLE_TIMEOUT = int(os.environ.get("CODEX_SUBAGENT_IDLE_TIMEOUT", "0"))
MAX_SANDBOX = os.environ.get("CODEX_SUBAGENT_MAX_SANDBOX", "workspace-write")
DEFAULT_ADD_DIRS: tuple[Path, ...] = tuple(
    Path(directory.strip()).expanduser().resolve()
    for directory in os.environ.get("CODEX_SUBAGENT_DEFAULT_ADD_DIRS", "").split(os.pathsep)
    if directory.strip()
)
ALLOW_UNSAFE_OVERRIDES = os.environ.get("CODEX_SUBAGENT_ALLOW_UNSAFE_OVERRIDES", "0") == "1"
MAX_INLINE_FILE_BYTES = int(os.environ.get("CODEX_SUBAGENT_MAX_INLINE_BYTES", "32768"))
MAX_TOTAL_INLINE_BYTES = int(os.environ.get("CODEX_SUBAGENT_MAX_TOTAL_INLINE_BYTES", "131072"))

_allowed_roots_env = os.environ.get("CODEX_SUBAGENT_ALLOWED_ROOTS")
ALLOWED_ROOTS = (
    tuple(Path(root).expanduser().resolve() for root in _allowed_roots_env.split(os.pathsep) if root.strip())
    if _allowed_roots_env is not None
    else None
)
_SANDBOX_LEVELS = {"read-only": 0, "workspace-write": 1, "danger-full-access": 2}
_UNSAFE_CONFIG_PREFIXES = (
    "sandbox", "approval", "shell_environment_policy", "mcp_servers", "model_provider",
    "openai_base_url", "notify", "model_catalog_json", "profile", "permissions",
    "default_permissions", "windows", "features", "projects", "project_root_markers",
    "history", "model_instructions_file", "experimental_", "otel", "log_dir",
    "dangerously_bypass_approvals_and_sandbox",
)
_TOML_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_CONFIG_KEY = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_PIPE_CHUNK_SIZE = 64 * 1024
_MAX_JSONL_LINE_BYTES = 16 * 1024 * 1024
_STDERR_TAIL_BYTES = 64 * 1024
_EVENT_CALLBACK_TYPES = frozenset({
    "thread.started", "turn.started", "item.started", "item.completed",
    "turn.completed", "turn.failed", "error",
})


def _validate_sandbox(sandbox: str) -> None:
    if MAX_SANDBOX not in _SANDBOX_LEVELS:
        raise ValueError(f"Invalid CODEX_SUBAGENT_MAX_SANDBOX: {MAX_SANDBOX!r}.")
    if sandbox not in _SANDBOX_LEVELS:
        raise ValueError(f"Invalid sandbox mode: {sandbox!r}.")
    if _SANDBOX_LEVELS[sandbox] > _SANDBOX_LEVELS[MAX_SANDBOX]:
        raise ValueError(f"Sandbox {sandbox!r} exceeds CODEX_SUBAGENT_MAX_SANDBOX={MAX_SANDBOX!r}.")


def validate_run_options(
    sandbox: str,
    profile: str | None,
    config_overrides: dict[str, Any] | None,
) -> None:
    """Enforce deployment limits before preparing a Codex run."""
    _validate_sandbox(sandbox)
    if profile and not ALLOW_UNSAFE_OVERRIDES:
        raise ValueError("profile requires CODEX_SUBAGENT_ALLOW_UNSAFE_OVERRIDES=1.")
    for key, value in (config_overrides or {}).items():
        if not _CONFIG_KEY.fullmatch(key):
            raise ValueError(f"Invalid config_overrides key {key!r}. Use a bare TOML dotted key.")
        if not ALLOW_UNSAFE_OVERRIDES and key.startswith(_UNSAFE_CONFIG_PREFIXES):
            raise ValueError(f"config_overrides key {key!r} requires CODEX_SUBAGENT_ALLOW_UNSAFE_OVERRIDES=1.")
        if key.startswith("sandbox_mode."):
            raise ValueError("config_overrides sandbox_mode must be a sandbox mode string.")
        literal = _format_toml_value(value)
        if key == "sandbox_mode":
            mode = tomllib.loads(f"value = {literal}")["value"]
            if not isinstance(mode, str):
                raise ValueError("config_overrides sandbox_mode must be a sandbox mode string.")
            _validate_sandbox(mode)


def resolve_run_path(path: str | Path, base: Path, parameter: str) -> Path:
    """Resolve a caller-supplied path against the run directory and deployment roots."""
    resolved = (base / Path(path).expanduser()).resolve()
    if ALLOWED_ROOTS is not None and not any(resolved.is_relative_to(root) for root in ALLOWED_ROOTS):
        raise ValueError(f"{parameter} path {str(resolved)!r} is outside CODEX_SUBAGENT_ALLOWED_ROOTS.")
    return resolved


def resolve_effective_add_dirs(sandbox: str, caller_add_dirs: list[str] | None, base: Path) -> list[str]:
    """Resolve caller directories and append trusted deployment roots for workspace-write."""
    paths = [resolve_run_path(path, base, "add_dirs") for path in caller_add_dirs or []]
    if sandbox == "workspace-write":
        paths.extend(path for path in DEFAULT_ADD_DIRS if path.is_dir())

    unique: dict[str, str] = {}
    for path in paths:
        directory = str(path)
        unique.setdefault(os.path.normcase(directory), directory)
    return list(unique.values())


def get_codex_home() -> Path:
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def find_codex_binary() -> str:
    """Locate the native codex executable to avoid PowerShell wrapper quoting issues."""
    def executable(path: Path) -> bool:
        return path.is_file() and (os.name == "nt" or os.access(path, os.X_OK))

    env_bin = os.environ.get("CODEX_BINARY")
    if env_bin:
        path = Path(env_bin).expanduser()
        if executable(path):
            return str(path.resolve())
        raise FileNotFoundError(f"CODEX_BINARY is not an executable file: {path}")

    # 1. Check npm global @openai/codex platform package directly on Windows
    appdata = os.environ.get("APPDATA")
    if os.name == "nt" and appdata:
        candidates = [
            Path(appdata)
            / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe",
            Path(appdata)
            / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-arm64/vendor/aarch64-pc-windows-msvc/bin/codex.exe",
            Path(appdata)
            / "npm/node_modules/@openai/codex/vendor/x86_64-pc-windows-msvc/bin/codex.exe",
        ]
        for candidate in candidates:
            if executable(candidate):
                return str(candidate)

    # 2. Check config.toml CODEX_CLI_PATH if present
    cfg = load_codex_config()
    cli_path = (
        cfg.get("mcp_servers", {})
        .get("node_repl", {})
        .get("env", {})
        .get("CODEX_CLI_PATH")
    )
    if cli_path and executable(Path(cli_path)):
        return str(cli_path)

    # 3. Fallback to PATH
    for name in (("codex.exe", "codex.cmd", "codex") if os.name == "nt" else ("codex",)):
        found = shutil.which(name)
        if found:
            return found

    raise FileNotFoundError(
        "Could not locate the `codex` binary. Set CODEX_BINARY or install @openai/codex."
    )


def file_signature(path: Path) -> tuple[Path, int, int]:
    try:
        stat = path.stat()
        return path, stat.st_mtime_ns, stat.st_size
    except OSError:
        return path, -1, -1


@lru_cache(maxsize=8)
def _read_config(signature: tuple[Path, int, int]) -> dict[str, Any]:
    try:
        with signature[0].open("rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError):
        return {}


def load_codex_config() -> dict[str, Any]:
    return _read_config(file_signature(get_codex_home() / "config.toml"))


def resolve_model(model: str | None = None) -> str | None:
    for value in (model, os.environ.get("CODEX_SUBAGENT_DEFAULT_MODEL")):
        if value and value.strip():
            return value.strip()
    value = load_codex_config().get("model")
    return (value.strip() or None) if isinstance(value, str) else None


DEFAULT_MODEL = resolve_model()


@lru_cache(maxsize=8)
def _catalog_models(config_signature: tuple[Path, int, int], catalog_signature: tuple[Path, int, int] | None) -> list[dict[str, Any]]:
    models_raw: list[dict[str, Any]] = []
    if catalog_signature:
        try:
            data = json.loads(catalog_signature[0].read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), list):
                models_raw = data["models"]
            elif isinstance(data, list):
                models_raw = data
        except (OSError, ValueError):
            pass

    models: list[dict[str, Any]] = []
    for m in models_raw:
        if not isinstance(m, dict):
            continue
        slug = str(m.get("slug", ""))
        display_name = str(m.get("display_name", slug))
        description = str(m.get("description", ""))
        levels: list[str] = []
        for item in m.get("supported_reasoning_levels", []) or []:
            if isinstance(item, str):
                levels.append(item)
            elif isinstance(item, dict) and item.get("effort"):
                levels.append(str(item["effort"]))
        models.append(
            {
                "slug": slug,
                "display_name": display_name,
                "description": description,
                "default_reasoning_effort": m.get("default_reasoning_level"),
                "supported_reasoning_efforts": levels,
                "context_window": m.get("context_window"),
            }
        )

    return models


_LIVE_GATEWAY_CACHE: tuple[str, float, list[dict[str, Any]]] | None = None
_LIVE_GATEWAY_TTL_SECONDS = 15.0
_LIVE_QUOTAS_CACHE: tuple[str, float, dict[str, dict[str, Any]]] | None = None
_LIVE_QUOTAS_TTL_SECONDS = 30.0


def _local_gateway_base_url(cfg: dict[str, Any]) -> str | None:
    providers = cfg.get("model_providers")
    if not isinstance(providers, dict):
        return None
    active = cfg.get("model_provider")
    candidates = [active] if isinstance(active, str) and active in providers else []
    candidates.extend(name for name in providers if name not in candidates)
    for name in candidates:
        entry = providers.get(name)
        if not isinstance(entry, dict):
            continue
        base_url = entry.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            continue
        parsed = urllib.parse.urlparse(base_url.strip())
        if parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
            return base_url.strip().rstrip("/")
    return None


def _local_gateway_models_url(cfg: dict[str, Any]) -> str | None:
    base = _local_gateway_base_url(cfg)
    return f"{base}/models" if base else None


def _local_magpie_quotas(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Fetch per-provider quota health from local Magpie (`GET /v1/magpie/quotas?kept=1`), cached 30s."""
    global _LIVE_QUOTAS_CACHE
    base = _local_gateway_base_url(cfg)
    if not base:
        return {}
    url = f"{base}/magpie/quotas?kept=1"
    now = time.monotonic()
    if _LIVE_QUOTAS_CACHE and _LIVE_QUOTAS_CACHE[0] == url and (now - _LIVE_QUOTAS_CACHE[1]) < _LIVE_QUOTAS_TTL_SECONDS:
        return _LIVE_QUOTAS_CACHE[2]

    provider_health: dict[str, dict[str, Any]] = {}
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        entries = payload.get("data", []) if isinstance(payload, dict) else []
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            prov = str(item.get("provider") or "").strip().lower()
            if prov:
                grouped.setdefault(prov, []).append(item)
        for prov, accounts in grouped.items():
            best_rank = -1  # 3=ok, 2=low, 1=unknown, 0=exhausted
            best_info: dict[str, Any] = {"status": "unknown", "remaining": None, "label": ""}
            for acc in accounts:
                if acc.get("error"):
                    cand_rank, cand_info = 1, {"status": "unknown", "remaining": None, "label": "额度未知"}
                else:
                    windows = [w for w in (acc.get("windows") or []) if isinstance(w, dict)]
                    numeric = [
                        int(round(float(w["remaining"])))
                        for w in windows
                        if not w.get("unlimited") and not w.get("text") and not w.get("balance")
                        and isinstance(w.get("remaining"), (int, float))
                    ]
                    if any(w.get("unlimited") for w in windows) and not numeric:
                        cand_rank, cand_info = 3, {"status": "ok", "remaining": 100, "label": "不限量"}
                    elif numeric:
                        rem = min(numeric)
                        if rem <= 0:
                            cand_rank, cand_info = 0, {"status": "exhausted", "remaining": 0, "label": "已用尽 0%"}
                        elif rem <= 15:
                            cand_rank, cand_info = 2, {"status": "low", "remaining": rem, "label": f"剩余 {rem}%"}
                        else:
                            cand_rank, cand_info = 3, {"status": "ok", "remaining": rem, "label": f"剩余 {rem}%"}
                    else:
                        bal = str(acc.get("balance") or "").strip()
                        cand_rank, cand_info = 3, {"status": "ok", "remaining": None, "label": bal or "可用"}
                if cand_rank > best_rank or (
                    cand_rank == best_rank
                    and (cand_info.get("remaining") or -1) > (best_info.get("remaining") or -1)
                ):
                    best_rank, best_info = cand_rank, cand_info
            provider_health[prov] = best_info
    except Exception:
        provider_health = _LIVE_QUOTAS_CACHE[2] if (_LIVE_QUOTAS_CACHE and _LIVE_QUOTAS_CACHE[0] == url) else {}

    _LIVE_QUOTAS_CACHE = (url, now, provider_health)
    return provider_health


def _is_magpie_route_group(slug: str | None) -> bool:
    s = (slug or "").strip().lower()
    return s.startswith("auto/") or s.startswith("group/")


def _quota_for_slug(slug: str, quotas: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not quotas or not slug:
        return {"status": "unknown", "remaining": None, "label": ""}
    if _is_magpie_route_group(slug):
        if quotas and all(v.get("status") == "exhausted" for v in quotas.values()):
            return {"status": "exhausted", "remaining": 0, "label": "全部渠道用尽"}
        return {"status": "ok", "remaining": None, "label": "自动路由"}
    prefix = slug.split("/", 1)[0].lower() if "/" in slug else "codex"
    return dict(quotas.get(prefix) or {"status": "unknown", "remaining": None, "label": ""})


def _model_family(slug: str | None) -> str:
    s = (slug or "").lower()
    if "claude" in s:
        return "claude"
    if "gpt" in s or re.search(r"\bo[134]-", s):
        return "gpt"
    if "deepseek" in s:
        return "deepseek"
    if "qwen" in s:
        return "qwen"
    return "other"


def pick_failover_model(failed_model: str | None, tried_models: set[str]) -> str | None:
    """Delegate multi-account/channel rotation to Magpie `auto/` & `group/` routing groups.

    - If the failed model is already a Magpie routing group (`auto/` or `group/`), return
      `None` so we don't duplicate Magpie's native rotation or oscillate across private channels.
    - If a pinned channel model (e.g. `apcasa/gpt-6.3-astra`) hits 429, fall back at most
      once to the matching healthy `auto/` routing group (exact name first, then same family).
    """
    effective_failed = (failed_model or resolve_model() or "").strip()
    if _is_magpie_route_group(effective_failed):
        return None

    catalog = list_available_models()
    models = catalog.get("models") or []
    tried_norm = {m.lower() for m in tried_models if m}
    if effective_failed:
        tried_norm.add(effective_failed.lower())
    target_family = _model_family(effective_failed)
    tail_name = (
        effective_failed.split("/", 1)[1].lower()
        if "/" in effective_failed
        else effective_failed.lower()
    )

    def _eligible_auto(m: dict[str, Any]) -> bool:
        slug = str(m.get("slug") or "")
        if not slug or not slug.lower().startswith("auto/") or slug.lower() in tried_norm:
            return False
        q = m.get("quota") or {}
        return q.get("status") != "exhausted"

    auto_pool = [m for m in models if _eligible_auto(m)]
    # 1. Exact matching Magpie auto/ routing group (e.g. auto/gpt-6.3-astra)
    for m in auto_pool:
        s = m["slug"]
        if tail_name and s.lower().endswith("/" + tail_name):
            return s
    # 2. Same-family Magpie auto/ routing group
    for m in auto_pool:
        s = m["slug"]
        if _model_family(s) == target_family:
            return s
    return None


def fetch_magpie_route(session_id: str | None, *, timeout: float = 1.5) -> dict[str, Any] | None:
    """Best-effort query of local Magpie `GET /v1/magpie/route?session=<id>` for route observability."""
    sid = (session_id or "").strip()
    if not sid:
        return None
    try:
        base = _local_gateway_base_url(load_codex_config())
    except Exception:
        return None
    if not base:
        return None
    url = f"{base}/magpie/route?session={urllib.parse.quote(sid, safe='')}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    route = payload.get("route") if isinstance(payload, dict) else None
    if not isinstance(route, dict):
        return None

    tries_out: list[dict[str, Any]] = []
    trace_parts: list[str] = []
    for item in route.get("tries") or []:
        if not isinstance(item, dict):
            continue
        m_id = str(item.get("model") or "").strip()
        prov = m_id.split("/", 1)[0] if "/" in m_id else m_id
        st = item.get("status")
        fail = redact_secrets(str(item.get("fail") or "")).strip()[:160]
        tries_out.append({"model": m_id, "status": st, "fail": fail})
        if prov:
            tag = str(st) if st is not None else ("fail" if fail else "ok")
            trace_parts.append(f"{prov}({tag})")

    final_model = str(route.get("model") or "").strip()
    if not trace_parts and final_model:
        prov = final_model.split("/", 1)[0] if "/" in final_model else final_model
        st = route.get("status")
        trace_parts.append(f"{prov}({st})" if st is not None else prov)

    return {
        "asked": str(route.get("asked") or ""),
        "group": str(route.get("group") or ""),
        "model": final_model,
        "served": str(route.get("served") or ""),
        "status": route.get("status"),
        "done": bool(route.get("done")),
        "tries": tries_out[-10:],
        "trace": " → ".join(trace_parts),
    }


_RECONNECT_RE = re.compile(r"reconnecting\.\.\.", re.IGNORECASE)
_PROXY_ERR_RE = re.compile(r"(proxyconnect|actively refused|connection refused|proxy error)", re.IGNORECASE)
_EXEC_REJECT_RE = re.compile(
    r"(仅支持最新官方交互式编程客户端|仅支持.*交互式.*客户端|interactive\s+coding\s+client|upgrade.*client)",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"(429|rate[ _-]?limit|too many requests|quota exceeded|insufficient_quota|overloaded|gateway_key_held)",
    re.IGNORECASE,
)


def classify_upstream_warnings(
    warnings: list[str] | None,
    errors: list[str] | None = None,
    *,
    stderr_tail: str = "",
    ok: bool = False,
) -> dict[str, Any]:
    """Classify Codex/Magpie upstream warnings into actionable Chinese diagnostics."""
    warn_list = [str(w) for w in (warnings or []) if w]
    err_list = [str(e) for e in (errors or []) if e]
    reconnect_count = sum(1 for w in warn_list if _RECONNECT_RE.search(w))
    blob = "\n".join([*warn_list, *err_list, stderr_tail or ""])

    issues: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(code: str, label: str, hint: str) -> None:
        if code not in seen:
            seen.add(code)
            issues.append({"code": code, "label": label, "hint": hint})

    if _EXEC_REJECT_RE.search(blob):
        _add(
            "exec_client_rejected",
            "中转渠道拒绝非交互 codex exec",
            "检测到中转站拒绝非交互式 codex exec 调用，建议在 Magpie 新建子代理专用 group/ 路由组（仅保留 codex/、apcasa/ 等兼容渠道）。",
        )
    if _PROXY_ERR_RE.search(blob):
        _add(
            "proxy_refused",
            "本地代理连接被拒绝",
            "检测到上游请求走本地代理（如 127.0.0.1:7890）连接被拒绝，请确认代理软件已启动或检查 Magpie 对应渠道的代理配置。",
        )
    if _RATE_LIMIT_RE.search(blob):
        _add(
            "rate_limit",
            "上游限流或配额不足",
            "检测到 429/限流或配额不足，请检查 Magpie 渠道剩余额度或切换可用路由组。",
        )

    return {
        "reconnect_count": reconnect_count,
        "recovered": bool(ok and reconnect_count > 0),
        "issues": issues,
        "primary_hint": issues[0]["hint"] if issues else "",
    }


def _ensure_loopback_no_proxy(env: dict[str, str]) -> dict[str, str]:
    """Ensure local gateway addresses bypass system HTTP(S)_PROXY inside child Codex processes."""
    required = ("127.0.0.1", "localhost", "::1")
    for key in ("NO_PROXY", "no_proxy"):
        existing = [item.strip() for item in env.get(key, "").split(",") if item.strip()]
        seen = {item.lower() for item in existing}
        for host in required:
            if host not in seen:
                existing.append(host)
                seen.add(host)
        env[key] = ",".join(existing)
    return env


def _live_gateway_models(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch live model IDs from a local OpenAI-compatible gateway (e.g. Magpie), cached briefly."""
    global _LIVE_GATEWAY_CACHE
    url = _local_gateway_models_url(cfg)
    if not url:
        return []
    now = time.monotonic()
    if _LIVE_GATEWAY_CACHE and _LIVE_GATEWAY_CACHE[0] == url and (now - _LIVE_GATEWAY_CACHE[1]) < _LIVE_GATEWAY_TTL_SECONDS:
        return _LIVE_GATEWAY_CACHE[2]

    rows: list[dict[str, Any]] = []
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        items = payload.get("data", []) if isinstance(payload, dict) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("id") or "").strip()
            if not slug:
                continue
            display_name = str(item.get("display_name") or slug)
            owned_by = str(item.get("owned_by") or "")
            levels = [str(lvl) for lvl in (item.get("reasoning_levels") or []) if isinstance(lvl, str) and lvl]
            rows.append(
                {
                    "slug": slug,
                    "display_name": display_name,
                    "description": f"{display_name} · {owned_by} via local gateway".strip(" ·"),
                    "default_reasoning_effort": levels[-1] if levels else None,
                    "supported_reasoning_efforts": levels,
                    "context_window": item.get("context_window"),
                }
            )
    except Exception:
        rows = _LIVE_GATEWAY_CACHE[2] if (_LIVE_GATEWAY_CACHE and _LIVE_GATEWAY_CACHE[0] == url) else []

    _LIVE_GATEWAY_CACHE = (url, now, rows)
    return rows


def _quota_health_rank(quota: dict[str, Any] | None) -> tuple[int, int]:
    if not isinstance(quota, dict):
        return (1, -1)
    st = str(quota.get("status") or "unknown").lower()
    rank = {"ok": 3, "low": 2, "unknown": 1, "exhausted": 0}.get(st, 1)
    rem = quota.get("remaining")
    rem_val = int(rem) if isinstance(rem, (int, float)) else -1
    return (rank, rem_val)


def _quota_lamp(quota: dict[str, Any] | None) -> str:
    if not isinstance(quota, dict):
        return "⚪ 未知"
    st = str(quota.get("status") or "unknown").lower()
    lamp = {"ok": "🟢", "low": "🟡", "exhausted": "🔴"}.get(st, "⚪")
    label = str(quota.get("label") or "").strip()
    if not label:
        label = {"ok": "可用", "low": "余量低", "exhausted": "已用尽"}.get(st, "未知")
    return f"{lamp} {label}"


def list_available_models(query: str | None = None, family: str | None = None) -> dict[str, Any]:
    """List configured models, merging live local gateway models (e.g. Magpie) when reachable.

    Supports optional `family` filtering (e.g. `"gpt"`, `"claude"`) and sorts Magpie `auto/`
    routing groups + healthy quotas first, returning a compact Markdown table for chat display.
    """
    home = get_codex_home()
    config_signature = file_signature(home / "config.toml")
    cfg = _read_config(config_signature)
    catalog = cfg.get("model_catalog_json")
    catalog_path = home / Path(catalog).expanduser() if isinstance(catalog, str) and catalog else None
    rows = list(_catalog_models(config_signature, file_signature(catalog_path) if catalog_path else None))
    seen = {row["slug"] for row in rows if row.get("slug")}
    for live_row in _live_gateway_models(cfg):
        if live_row["slug"] not in seen:
            rows.append(live_row)
            seen.add(live_row["slug"])
    quotas = _local_magpie_quotas(cfg)
    q = (query or "").strip().lower()
    fam = (family or "").strip().lower()
    indexed_models: list[tuple[int, dict[str, Any]]] = []
    for idx, row in enumerate(rows):
        slug = str(row.get("slug") or "")
        if fam and _model_family(slug) != fam:
            continue
        if q and q not in f"{slug} {row.get('display_name', '')} {row.get('description', '')}".lower():
            continue
        indexed_models.append(
            (
                idx,
                dict(
                    row,
                    supported_reasoning_efforts=list(row["supported_reasoning_efforts"]),
                    quota=_quota_for_slug(slug, quotas),
                ),
            )
        )

    def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int]:
        idx, m = pair
        slug_l = str(m.get("slug") or "").lower()
        route_tier = 0 if slug_l.startswith("auto/") else (1 if slug_l.startswith("group/") else 2)
        q_rank, q_rem = _quota_health_rank(m.get("quota"))
        return (route_tier, -q_rank, -q_rem, idx)

    if fam:
        indexed_models.sort(key=_sort_key)
    models = [m for _, m in indexed_models]

    table_lines = ["| 模型 ID | 配额状态 |", "| :--- | :--- |"]
    for m in models[:40]:
        table_lines.append(f"| `{m['slug']}` | {_quota_lamp(m.get('quota'))} |")
    compact_table = "\n".join(table_lines)

    return {
        "mcp_default_model": resolve_model(),
        "mcp_default_reasoning_effort": DEFAULT_EFFORT,
        "mcp_default_sandbox": DEFAULT_SANDBOX,
        "mcp_max_sandbox": MAX_SANDBOX,
        "supported_sandboxes": [
            name for name, lvl in _SANDBOX_LEVELS.items() if lvl <= _SANDBOX_LEVELS.get(MAX_SANDBOX, 1)
        ],
        "mcp_default_add_dirs": [str(path) for path in DEFAULT_ADD_DIRS],
        "codex_config_model": cfg.get("model"),
        "codex_config_reasoning_effort": cfg.get("model_reasoning_effort"),
        "catalog_path": str(catalog_path) if catalog_path else None,
        "family": fam or None,
        "total_matched": len(models),
        "compact_table": compact_table,
        "models": models,
    }


def _truncate(text: str, limit: int = 2000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


_HEADER_SECRET = re.compile(r"(?i)\b((?:authorization[ \t]*:[ \t]*bearer[ \t]+|bearer[ \t]+|x-api-key[ \t]*:[ \t]*))[\w.+/=_~-]+")
_ENV_KEY_SECRET = re.compile(r"(?i)\b([A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|SECRET_KEY|CLIENT_SECRET)\s*=\s*)(?:\"[^\"]+\"|'[^']+'|[^\s,;]+)")
_TOKEN_SECRET = re.compile(r"(?<![\w-])(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,})\b")
_URI_CREDENTIALS = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://)[^\s/@:'\"<>]+:[^\s/@'\"<>]+@")


def redact_secrets(text: str) -> str:
    text = _HEADER_SECRET.sub(r"\1[REDACTED]", text)
    text = _ENV_KEY_SECRET.sub(r"\1[REDACTED]", text)
    text = _URI_CREDENTIALS.sub(r"\1[REDACTED]@", text)
    return _TOKEN_SECRET.sub("[REDACTED]", text)


def build_handoff_prompt(
    prompt: str,
    *,
    role: str | None = None,
    system_instructions: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    cwd: str | None = None,
    allowed_roots: list[Path] | None = None,
) -> str:
    """Assemble structured handoff context for high-precision delegation."""
    sections: list[str] = []

    if role or system_instructions:
        lines = ["<subagent_brief>"]
        if role:
            lines.append(f"Role: {role}")
        if system_instructions:
            lines.append("Instructions:")
            lines.append(system_instructions.strip())
        lines.append("</subagent_brief>")
        sections.append("\n".join(lines))

    if extra_context:
        sections.append(f"<parent_context>\n{extra_context.strip()}\n</parent_context>")

    if context_files:
        base = Path.cwd()
        if cwd is not None:
            base = resolve_run_path(cwd, base, "cwd")
        if allowed_roots is None and cwd is not None:
            allowed_roots = [base]
        elif allowed_roots is not None:
            allowed_roots = [(base / root.expanduser()).resolve() for root in allowed_roots]

        paths = [resolve_run_path(path, base, "context_files") for path in context_files]
        if allowed_roots is not None:
            for path in paths:
                if not any(path.is_relative_to(root) for root in allowed_roots):
                    raise ValueError(f"context_files path {str(path)!r} is outside the handoff roots.")

        file_lines = ["<context_files>"]
        remaining = MAX_TOTAL_INLINE_BYTES
        for p in paths:
            if inline_context_files and p.is_file():
                limit = min(MAX_INLINE_FILE_BYTES, remaining)
                if limit <= 0:
                    file_lines.append(f'<file path="{p}">\n[...file skipped: inline byte budget exhausted...]\n</file>')
                    continue
                try:
                    with p.open("rb", buffering=0) as f:
                        raw = f.read(limit + 1)
                    suffix = ""
                    if len(raw) > limit:
                        suffix = "\n[...file truncated...]"
                        if limit == remaining:
                            suffix = "\n[...file truncated: total inline byte budget exhausted...]"
                    body = raw[:limit]
                    remaining -= len(body)
                    text = body.decode("utf-8", errors="replace")
                    file_lines.append(f'<file path="{p}">\n{text}{suffix}\n</file>')
                except OSError as exc:
                    file_lines.append(f'<file path="{p}" error="{exc}" />')
            else:
                exists_attr = "true" if p.exists() else "false"
                file_lines.append(f'<file path="{p}" exists="{exists_attr}" />')
        file_lines.append("</context_files>")
        sections.append("\n".join(file_lines))

    if not sections:
        return prompt

    sections.append(f"<task>\n{prompt.strip()}\n</task>")
    return "\n\n".join(sections)


def _quote_toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def _format_toml_value(value: Any, *, allow_literal: bool = True) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        if allow_literal and (
            (stripped.startswith('"') and stripped.endswith('"'))
            or (stripped.startswith("[") and stripped.endswith("]"))
        ):
            try:
                parsed = tomllib.loads(f"value = {stripped}")
            except tomllib.TOMLDecodeError:
                pass
            else:
                if parsed.keys() == {"value"} and isinstance(parsed["value"], (str, list)):
                    return stripped
        return _quote_toml_string(value)
    if isinstance(value, list):
        items = ", ".join(_format_toml_value(item, allow_literal=False) for item in value)
        return f"[{items}]"
    if isinstance(value, dict):
        fields = []
        for key, item in value.items():
            toml_key = key if _TOML_BARE_KEY.fullmatch(key) else _quote_toml_string(key)
            fields.append(f"{toml_key} = {_format_toml_value(item, allow_literal=False)}")
        return "{ " + ", ".join(fields) + " }" if fields else "{}"
    raise ValueError(f"Unsupported TOML value type: {type(value).__name__}.")


_JSON_TYPES = {"array": list, "boolean": bool, "null": type(None), "object": dict, "string": str}
_SCHEMA_KEYWORDS = frozenset({
    "type", "required", "properties", "additionalProperties", "enum", "items", "anyOf", "oneOf",
    "$schema", "$id", "$comment", "$defs", "definitions", "title", "description", "default", "examples",
    "readOnly", "writeOnly", "deprecated",
})


def _matches_json_type(value: Any, kind: str) -> bool:
    if kind == "number":
        return type(value) in (int, float)
    if kind == "integer":
        return type(value) is int or (type(value) is float and value.is_integer())
    if not isinstance(kind, str) or kind not in _JSON_TYPES:
        raise ValueError(f"Unknown JSON Schema type {kind!r}")
    return type(value) is _JSON_TYPES[kind]


def _json_equal(value: Any, candidate: Any) -> bool:
    if isinstance(value, bool) or isinstance(candidate, bool):
        return value is candidate
    if isinstance(value, list) and isinstance(candidate, list):
        return len(value) == len(candidate) and all(_json_equal(a, b) for a, b in zip(value, candidate))
    if isinstance(value, dict) and isinstance(candidate, dict):
        return value.keys() == candidate.keys() and all(_json_equal(value[key], candidate[key]) for key in value)
    return value == candidate


def _fallback_schema_error(value: Any, schema: Any, path: str = "$") -> str | None:
    if isinstance(schema, bool):
        return None if schema else f"{path}: rejected by a false schema"
    if not isinstance(schema, dict):
        raise ValueError("A JSON Schema must be an object or boolean")
    unsupported = sorted(schema.keys() - _SCHEMA_KEYWORDS)
    if unsupported:
        raise ValueError(f"Install jsonschema to validate these keywords: {', '.join(unsupported)}")

    if "type" in schema:
        expected = schema["type"]
        types = expected if isinstance(expected, list) else [expected]
        if not any(_matches_json_type(value, kind) for kind in types):
            return f"{path}: expected type {expected!r}"
    if "enum" in schema:
        choices = schema["enum"]
        if not isinstance(choices, list) or not choices:
            raise ValueError("enum must be a nonempty array")
        if not any(_json_equal(value, choice) for choice in choices):
            return f"{path}: value is outside enum"

    if isinstance(value, dict):
        required = schema.get("required", [])
        if not isinstance(required, list) or any(not isinstance(key, str) for key in required):
            raise ValueError("required must be an array of property names")
        for key in required:
            if key not in value:
                return f"{path}: missing required property {key!r}"
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise ValueError("properties must be an object")
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            error = _fallback_schema_error(item, properties.get(key, additional), f"{path}[{key!r}]")
            if error is not None:
                return error

    if isinstance(value, list) and "items" in schema:
        items = schema["items"]
        item_schemas = items if isinstance(items, list) else repeat(items)
        for index, (item, item_schema) in enumerate(zip(value, item_schemas)):
            error = _fallback_schema_error(item, item_schema, f"{path}[{index}]")
            if error is not None:
                return error

    for keyword in ("anyOf", "oneOf"):
        if keyword in schema:
            alternatives = schema[keyword]
            if not isinstance(alternatives, list) or not alternatives:
                raise ValueError(f"{keyword} must be a nonempty array of schemas")
            matched = sum(_fallback_schema_error(value, option, path) is None for option in alternatives)
            if matched == 0 or (keyword == "oneOf" and matched != 1):
                return f"{path}: {keyword} matched {matched} of {len(alternatives)} schemas"
    return None


def _json_schema_error(value: Any, schema: dict[str, Any]) -> str | None:
    try:
        from jsonschema.validators import validator_for
        from referencing import Registry
    except ImportError:
        return _fallback_schema_error(value, schema)

    validator_class = validator_for(schema)
    validator_class.check_schema(schema)
    # A local registry permits internal references without fetching arbitrary URLs or files.
    validator = validator_class(schema, registry=Registry())
    error = next(validator.iter_errors(value), None)
    return f"{error.json_path}: {error.message}" if error is not None else None


def _reject_json_constant(constant: str) -> None:
    raise ValueError(f"{constant} is not a JSON value")


@dataclass
class CodexRunResult:
    ok: bool
    exit_code: int | None
    thread_id: str | None = None
    final_message: str = ""
    structured_output: Any = None
    messages: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)
    file_changes: list[dict[str, Any]] = field(default_factory=list)
    mcp_calls: list[dict[str, Any]] = field(default_factory=list)
    web_searches: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    stderr_tail: str = ""
    duration_seconds: float = 0.0
    model: str | None = None
    reasoning_effort: str | None = None
    sandbox: str | None = None
    cwd: str | None = None
    command_argv: list[str] = field(default_factory=list)

    def to_dict(self, include_command_outputs: bool = True) -> dict[str, Any]:
        commands = self.commands
        if not include_command_outputs:
            commands = [
                {
                    "command": c.get("command"),
                    "exit_code": c.get("exit_code"),
                    "status": c.get("status"),
                }
                for c in self.commands
            ]
        out: dict[str, Any] = {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "thread_id": self.thread_id,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "sandbox": self.sandbox,
            "cwd": self.cwd,
            "duration_seconds": round(self.duration_seconds, 2),
            "final_message": self.final_message,
            "usage": self.usage,
            "commands_run": commands,
            "file_changes": self.file_changes,
        }
        if self.structured_output is not None:
            out["structured_output"] = self.structured_output
        if len(self.messages) > 1:
            out["intermediate_messages"] = self.messages[:-1]
        if self.reasoning:
            out["reasoning"] = self.reasoning
        if self.mcp_calls:
            out["mcp_calls"] = self.mcp_calls
        if self.web_searches:
            out["web_searches"] = self.web_searches
        if self.warnings:
            out["warnings"] = self.warnings
        if self.errors:
            out["errors"] = self.errors
        if self.stderr_tail and (not self.ok or self.errors):
            out["stderr_tail"] = self.stderr_tail
        return out


def _is_ignorable_cli_config_warning(msg: str) -> bool:
    lower = msg.strip().lower()
    return "unrecognized configuration setting" in lower and "is ignoring" in lower


def _is_nonfatal_codex_notice(msg: str) -> bool:
    lower = msg.strip().lower()
    if "this session was recorded with model" in lower and "resuming with" in lower:
        return True
    if lower.startswith("reconnecting...") or "falling back from websockets to https" in lower:
        return True
    return False


class CodexEventAccumulator:
    """Incrementally parses JSONL events emitted by `codex exec --json`."""

    def __init__(self) -> None:
        self.thread_id: str | None = None
        self.messages: list[str] = []
        self.reasoning: list[str] = []
        self.commands_by_id: dict[str, dict[str, Any]] = {}
        self.command_order: list[str] = []
        self.file_changes: list[dict[str, Any]] = []
        self.mcp_calls: list[dict[str, Any]] = []
        self.web_searches: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self._warning_set: set[str] = set()
        self.errors: list[str] = []
        self.usage: dict[str, Any] = {}
        self.turn_completed: bool = False
        self.last_event_type: str | None = None
        self.event_count: int = 0

    def feed_line(self, line: str) -> dict[str, Any] | None:
        raw = line.strip()
        if not raw or not raw.startswith("{"):
            return None
        try:
            evt = json.loads(raw)
        except json.JSONDecodeError:
            return None

        self.event_count += 1
        etype = str(evt.get("type", ""))
        self.last_event_type = etype

        if etype == "thread.started":
            tid = evt.get("thread_id")
            if tid:
                self.thread_id = str(tid)
        elif etype in ("item.started", "item.updated", "item.completed"):
            item = evt.get("item") or {}
            self._handle_item(etype, item)
        elif etype == "turn.completed":
            self.turn_completed = True
            usage = evt.get("usage")
            if isinstance(usage, dict):
                self.usage = usage
        elif etype == "turn.failed":
            err = evt.get("error") or evt.get("message") or evt
            self.errors.append(str(err))
        elif etype == "error":
            err = str(evt.get("error") or evt.get("message") or evt)
            if _is_ignorable_cli_config_warning(err):
                return evt
            if _is_nonfatal_codex_notice(err):
                if err not in self._warning_set:
                    self._warning_set.add(err)
                    self.warnings.append(err)
            else:
                self.errors.append(err)

        return evt

    def _handle_item(self, etype: str, item: dict[str, Any]) -> None:
        itype = str(item.get("type", ""))
        item_id = str(item.get("id", f"anon_{self.event_count}"))

        if itype == "agent_message" and etype == "item.completed":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                self.messages.append(text)
        elif itype == "reasoning" and etype == "item.completed":
            text = item.get("text") or item.get("summary")
            if text:
                self.reasoning.append(str(text))
        elif itype == "command_execution":
            if item_id not in self.commands_by_id:
                self.command_order.append(item_id)
            output_text = item.get("aggregated_output") or ""
            self.commands_by_id[item_id] = {
                "id": item_id,
                "command": redact_secrets(str(item.get("command") or "")),
                "exit_code": item.get("exit_code"),
                "status": item.get("status", "in_progress"),
                "output_preview": _truncate(redact_secrets(str(output_text)), 1500),
            }
        elif itype == "file_change" and etype == "item.completed":
            self.file_changes.append(
                {
                    "id": item_id,
                    "status": item.get("status"),
                    "changes": item.get("changes") or item.get("files") or item,
                }
            )
        elif itype == "mcp_tool_call" and etype == "item.completed":
            self.mcp_calls.append(
                {
                    "id": item_id,
                    "server": item.get("server"),
                    "tool": item.get("tool"),
                    "status": item.get("status"),
                }
            )
        elif itype == "web_search" and etype == "item.completed":
            self.web_searches.append(
                {
                    "id": item_id,
                    "query": item.get("query"),
                }
            )
        elif itype == "error":
            msg = str(item.get("message") or item)
            if _is_ignorable_cli_config_warning(msg):
                return
            if _is_nonfatal_codex_notice(msg):
                if msg not in self._warning_set:
                    self._warning_set.add(msg)
                    self.warnings.append(msg)
            else:
                self.errors.append(msg)

    @property
    def commands(self) -> list[dict[str, Any]]:
        return [self.commands_by_id[k] for k in self.command_order]

    @property
    def final_message(self) -> str:
        return self.messages[-1] if self.messages else ""

    def snapshot(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "last_event_type": self.last_event_type,
            "event_count": self.event_count,
            "messages_count": len(self.messages),
            "last_message_preview": _truncate(self.final_message, 400) if self.messages else "",
            "live_messages": [_truncate(m, 3000) for m in self.messages[-6:]],
            "live_reasoning": [_truncate(r, 1500) for r in self.reasoning[-3:]],
            "commands_count": len(self.command_order),
            "recent_commands": [
                {
                    "command": c.get("command"),
                    "status": c.get("status"),
                    "exit_code": c.get("exit_code"),
                    "output_preview": _truncate(str(c.get("output_preview") or ""), 600),
                }
                for c in self.commands[-5:]
            ],
            "file_changes_count": len(self.file_changes),
            "recent_file_changes": self.file_changes[-8:],
            "warnings_count": len(self.warnings),
            "errors_count": len(self.errors),
        }


def build_codex_argv(
    *,
    mode: str,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    add_dirs: list[str] | None = None,
    images: list[str] | None = None,
    profile: str | None = None,
    config_overrides: dict[str, Any] | None = None,
    ephemeral: bool = False,
    skip_git_repo_check: bool = True,
    output_schema_path: str | None = None,
    session_id: str | None = None,
    review_uncommitted: bool = False,
    review_base: str | None = None,
    review_commit: str | None = None,
    review_title: str | None = None,
    has_prompt: bool = True,
) -> list[str]:
    """Construct the exact CLI argument list for codex exec / resume / fork / review."""
    binary = find_codex_binary()
    argv: list[str] = [binary, "exec"]

    if mode in ("resume", "fork", "review"):
        argv.append(mode)

    if model and model.strip():
        argv.extend(["-m", model.strip()])

    if reasoning_effort:
        argv.extend(["-c", f'model_reasoning_effort={_format_toml_value(reasoning_effort)}'])

    if sandbox:
        if mode == "exec":
            argv.extend(["-s", sandbox])
        else:
            argv.extend(["-c", f'sandbox_mode={_format_toml_value(sandbox)}'])

    if cwd and mode == "exec":
        argv.extend(["-C", cwd])

    if profile and mode == "exec":
        argv.extend(["-p", profile])

    if add_dirs and mode == "exec":
        for d in add_dirs:
            argv.extend(["--add-dir", d])

    if worktree:
        argv.append("--worktree")

    if images and mode in ("exec", "resume", "fork"):
        for img in images:
            argv.extend(["-i", img])

    if config_overrides:
        for k, v in config_overrides.items():
            argv.extend(["-c", f"{k}={_format_toml_value(v)}"])

    if mode in ("resume", "fork") and sandbox == "workspace-write" and add_dirs:
        overrides = config_overrides or {}
        key = "sandbox_workspace_write.writable_roots"
        workspace_config = overrides.get("sandbox_workspace_write")
        if key not in overrides and not (isinstance(workspace_config, dict) and "writable_roots" in workspace_config):
            argv.extend(["-c", f"{key}={_format_toml_value(add_dirs)}"])

    if skip_git_repo_check:
        argv.append("--skip-git-repo-check")

    if ephemeral:
        argv.append("--ephemeral")

    if output_schema_path:
        argv.extend(["--output-schema", output_schema_path])

    if mode == "review":
        if review_uncommitted:
            argv.append("--uncommitted")
        if review_base:
            argv.extend(["--base", review_base])
        if review_commit:
            argv.extend(["--commit", review_commit])
        if review_title:
            argv.extend(["--title", review_title])

    argv.append("--json")

    if mode in ("resume", "fork"):
        if not session_id:
            raise ValueError(f"session_id is required for mode={mode}")
        argv.append(session_id)

    if has_prompt:
        argv.append("-")

    return argv


async def _wait_for_stdin_close(stdin: asyncio.StreamWriter) -> None:
    with suppress(BrokenPipeError, ConnectionResetError):
        await stdin.wait_closed()


async def _exchange_with_codex(
    proc: asyncio.subprocess.Process,
    prompt: str | None,
    acc: CodexEventAccumulator,
    stderr_tail: bytearray,
    *,
    on_event: Callable[[CodexEventAccumulator], None] | None = None,
    idle_timeout: float | None = None,
) -> None:
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    last_callback = time.monotonic()
    last_activity = last_callback

    def touch() -> None:
        nonlocal last_activity
        last_activity = time.monotonic()

    def feed_stdout(line: bytearray) -> None:
        nonlocal last_callback
        event = acc.feed_line(line.decode("utf-8", errors="replace"))
        if event is None or on_event is None:
            return
        now = time.monotonic()
        if acc.last_event_type in _EVENT_CALLBACK_TYPES or now - last_callback > 0.5:
            last_callback = now
            try:
                on_event(acc)
            except Exception:
                pass

    async def write_prompt() -> None:
        try:
            if prompt is not None:
                stdin.write(prompt.encode("utf-8"))
                await stdin.drain()
                touch()
        except (BrokenPipeError, ConnectionResetError) as exc:
            acc.errors.append(f"Could not write the Codex prompt: {exc}")
        finally:
            stdin.close()
        # Cancelling wait_closed directly would cancel the protocol's own close future.
        await asyncio.shield(_wait_for_stdin_close(stdin))

    async def read_stdout() -> None:
        line = bytearray()
        while chunk := await stdout.read(_PIPE_CHUNK_SIZE):
            touch()
            start = 0
            while start < len(chunk):
                newline = chunk.find(b"\n", start)
                end = len(chunk) if newline == -1 else newline
                if len(line) + end - start > _MAX_JSONL_LINE_BYTES:
                    raise ValueError(f"Codex JSONL line exceeds {_MAX_JSONL_LINE_BYTES} bytes")
                line.extend(chunk[start:end])
                if newline == -1:
                    break
                feed_stdout(line)
                line.clear()
                start = end + 1
        if line:
            feed_stdout(line)

    async def read_stderr() -> None:
        while chunk := await stderr.read(_PIPE_CHUNK_SIZE):
            touch()
            stderr_tail.extend(chunk)
            del stderr_tail[:-_STDERR_TAIL_BYTES]

    io_tasks = [asyncio.create_task(coro) for coro in (write_prompt(), read_stdout(), read_stderr(), proc.wait())]
    watcher: asyncio.Task[None] | None = None
    if idle_timeout is not None and idle_timeout > 0:
        async def watch_idle() -> None:
            while True:
                remaining = idle_timeout - (time.monotonic() - last_activity)
                if remaining <= 0:
                    label = int(idle_timeout) if float(idle_timeout).is_integer() else round(idle_timeout, 1)
                    raise TimeoutError(f"Codex subagent had no output for {label}s")
                await asyncio.sleep(min(remaining, 1.0))

        watcher = asyncio.create_task(watch_idle())

    io_group = asyncio.gather(*io_tasks)
    try:
        if watcher is None:
            await io_group
        else:
            done, _pending = await asyncio.wait({io_group, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                watcher.result()
            await io_group
    finally:
        if watcher is not None and not watcher.done():
            watcher.cancel()
        if not io_group.done():
            io_group.cancel()
        for task in io_tasks:
            if not task.done():
                task.cancel()
        if watcher is not None:
            await asyncio.gather(watcher, return_exceptions=True)
        await asyncio.gather(io_group, *io_tasks, return_exceptions=True)


def kill_process_tree(pid: int | None) -> None:
    """Best-effort cascading termination of a subprocess tree (Windows taskkill /T /F or POSIX killpg)."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                [str(taskkill), "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5,
            )
    else:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGTERM)


async def _close_process(proc: asyncio.subprocess.Process, interrupted: bool) -> None:
    try:
        if os.name == "posix" and (interrupted or proc.returncode is None):
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
                await asyncio.sleep(0.25)
                os.killpg(proc.pid, signal.SIGKILL)
        elif os.name == "nt" and (interrupted or proc.returncode is None):
            await asyncio.to_thread(kill_process_tree, proc.pid)
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        if proc.stdin is not None:
            proc.stdin.transport.abort()
        # Process has no public API for closing its stdout and stderr transports.
        proc._transport.close()
        await proc.wait()
        if proc.stdin is not None:
            await _wait_for_stdin_close(proc.stdin)


async def _reap_process(proc: asyncio.subprocess.Process, interrupted: bool = False) -> None:
    cleanup = asyncio.create_task(_close_process(proc, interrupted))
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


async def _start_process(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
    # Cancellation can arrive after OS process creation but before asyncio hands us its PID.
    extra_kwargs = dict(kwargs)
    if os.name == "nt":
        flags = int(extra_kwargs.get("creationflags", 0))
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        extra_kwargs["creationflags"] = flags
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(*argv, start_new_session=os.name == "posix", **extra_kwargs)
    )
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await _reap_process(await spawn, interrupted=True)
        raise


async def execute_codex(
    *,
    mode: str,
    prompt: str | None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    add_dirs: list[str] | None = None,
    images: list[str] | None = None,
    profile: str | None = None,
    config_overrides: dict[str, Any] | None = None,
    ephemeral: bool = False,
    skip_git_repo_check: bool = True,
    output_schema: dict[str, Any] | None = None,
    session_id: str | None = None,
    review_uncommitted: bool = False,
    review_base: str | None = None,
    review_commit: str | None = None,
    review_title: str | None = None,
    timeout_seconds: int | None = None,
    on_process_started: Callable[[asyncio.subprocess.Process], None] | None = None,
    accumulator: CodexEventAccumulator | None = None,
    on_event: Callable[[CodexEventAccumulator], None] | None = None,
) -> CodexRunResult:
    """Execute Codex CLI asynchronously, piping prompt via stdin and parsing JSONL output."""
    acc = accumulator or CodexEventAccumulator()
    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None and timeout_seconds > 0
        else (DEFAULT_TIMEOUT if DEFAULT_TIMEOUT > 0 else None)
    )
    started = time.monotonic()

    schema_file: str | None = None
    stderr_tail = bytearray()
    try:
        if output_schema is not None:
            fd, schema_file = tempfile.mkstemp(prefix="codex_schema_", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(output_schema, f, ensure_ascii=False, indent=2)

        has_prompt = bool(prompt and prompt.strip())
        argv = build_codex_argv(
            mode=mode,
            model=model,
            reasoning_effort=reasoning_effort,
            sandbox=sandbox,
            cwd=cwd,
            worktree=worktree,
            add_dirs=add_dirs,
            images=images,
            profile=profile,
            config_overrides=config_overrides,
            ephemeral=ephemeral,
            skip_git_repo_check=skip_git_repo_check,
            output_schema_path=schema_file,
            session_id=session_id,
            review_uncommitted=review_uncommitted,
            review_base=review_base,
            review_commit=review_commit,
            review_title=review_title,
            has_prompt=has_prompt,
        )

        env = _ensure_loopback_no_proxy(os.environ.copy())
        env.setdefault("PYTHONIOENCODING", "utf-8")
        proc = await _start_process(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=_PIPE_CHUNK_SIZE,
        )
        interrupted = True
        effective_idle = (
            float(DEFAULT_IDLE_TIMEOUT)
            if DEFAULT_IDLE_TIMEOUT > 0 and (effective_timeout is None or DEFAULT_IDLE_TIMEOUT < effective_timeout)
            else None
        )
        try:
            if on_process_started:
                on_process_started(proc)
            exchange = _exchange_with_codex(
                proc,
                prompt if has_prompt else None,
                acc,
                stderr_tail,
                on_event=on_event,
                idle_timeout=effective_idle,
            )
            if effective_timeout is None:
                await exchange
            else:
                await asyncio.wait_for(exchange, timeout=effective_timeout)
            interrupted = False
        except (asyncio.TimeoutError, TimeoutError) as exc:
            msg = str(exc).strip() or f"Codex subagent timed out after {effective_timeout}s"
            acc.errors.append(msg)
        except ValueError as exc:
            acc.errors.append(str(exc))
        except asyncio.CancelledError:
            acc.errors.append("Codex subagent run was cancelled")
            raise
        finally:
            await _reap_process(proc, interrupted)
    finally:
        if schema_file is not None:
            with suppress(OSError):
                Path(schema_file).unlink(missing_ok=True)

    stderr_text = redact_secrets(stderr_tail.decode("utf-8", errors="replace")).strip()[-2500:]
    exit_code = proc.returncode
    if exit_code not in (None, 0) and stderr_text and not acc.turn_completed:
        acc.errors.append(f"Codex CLI (exit {exit_code}): {stderr_text[:800]}")
    if not acc.turn_completed and not acc.errors:
        acc.errors.append("Codex did not emit a turn.completed event")

    thread_id = acc.thread_id
    if mode == "fork":
        if not thread_id or not thread_id.strip():
            acc.errors.append("Codex fork did not report a new thread_id")
            thread_id = None
        elif thread_id.lower() == (session_id or "").lower():
            acc.errors.append("Codex fork reported the source thread_id instead of a new one")
            thread_id = None
    else:
        thread_id = thread_id or session_id

    structured_output: Any = None
    if output_schema is not None and (acc.final_message.strip() or (exit_code == 0 and not acc.errors)):
        try:
            value = json.loads(acc.final_message, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError) as exc:
            acc.errors.append(f"Final message is not valid JSON: {exc}")
        else:
            try:
                error = _json_schema_error(value, output_schema)
            except Exception as exc:
                acc.errors.append(f"Could not validate output_schema: {exc}")
            else:
                if error is None:
                    structured_output = value
                else:
                    acc.errors.append(f"Final message does not match output_schema: {error}")

    return CodexRunResult(
        ok=exit_code == 0 and acc.turn_completed and not acc.errors,
        exit_code=exit_code,
        thread_id=thread_id,
        final_message=acc.final_message,
        structured_output=structured_output,
        messages=acc.messages,
        reasoning=acc.reasoning,
        commands=acc.commands,
        file_changes=acc.file_changes,
        mcp_calls=acc.mcp_calls,
        web_searches=acc.web_searches,
        warnings=acc.warnings,
        errors=acc.errors,
        usage=acc.usage,
        stderr_tail=stderr_text,
        duration_seconds=time.monotonic() - started,
        model=model,
        reasoning_effort=reasoning_effort,
        sandbox=sandbox,
        cwd=cwd,
        command_argv=argv,
    )


async def delete_codex_session(session_id: str) -> dict[str, Any]:
    """Delete a persisted Codex session using `codex delete --force`."""
    binary = find_codex_binary()
    proc = await _start_process(
        binary,
        "delete",
        "--force",
        session_id,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    interrupted = True
    delete_timeout = DEFAULT_TIMEOUT if DEFAULT_TIMEOUT > 0 else 60
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=delete_timeout)
        interrupted = False
    except asyncio.TimeoutError as exc:
        raise TimeoutError(f"Codex session deletion timed out after {delete_timeout}s") from exc
    finally:
        await _reap_process(proc, interrupted)
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": redact_secrets(out.decode("utf-8", errors="replace").strip()),
        "stderr": redact_secrets(err.decode("utf-8", errors="replace").strip()),
    }
