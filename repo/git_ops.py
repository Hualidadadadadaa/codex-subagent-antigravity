"""Safe Git and Worktree utilities for Codex Subagent MCP."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

_GIT_CANDIDATES_WIN = (
    r"D:\Git\cmd\git.exe",
    r"D:\Git\bin\git.exe",
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files\Git\bin\git.exe",
)


def find_git_binary() -> str | None:
    """Locate git executable across env override, PATH, and standard Windows install locations."""
    env_git = os.environ.get("CODEX_SUBAGENT_GIT_BINARY")
    if env_git:
        p = Path(env_git).expanduser()
        if p.is_file():
            return str(p.resolve())
    found = shutil.which("git")
    if found:
        return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        extra = [str(Path(local_app) / "Programs" / "Git" / "cmd" / "git.exe")] if local_app else []
        for candidate in (*_GIT_CANDIDATES_WIN, *extra):
            if Path(candidate).is_file():
                return candidate
    return None


def _run_git(cwd: str | Path, args: list[str], *, timeout: float = 10.0) -> tuple[int, str, str]:
    git_bin = find_git_binary()
    if not git_bin:
        return -1, "", "git executable not found"
    try:
        proc = subprocess.run(
            [git_bin, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)


def _parse_worktree_list(raw: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            if current.get("path"):
                entries.append(current)
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree "):].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):].strip()
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
        elif line.startswith("prunable"):
            current["prunable"] = True
    if current.get("path"):
        entries.append(current)
    return entries


def inspect_workspace_git(cwd: str | Path, *, max_age_days: int = 7) -> dict[str, Any]:
    """Inspect git status, dirty state, and extra/orphan worktrees for a directory."""
    path = Path(cwd).expanduser()
    git_bin = find_git_binary()
    if not git_bin or not path.is_dir():
        return {
            "git_available": bool(git_bin),
            "is_git_repo": False,
            "repo_root": None,
            "branch": None,
            "dirty": False,
            "dirty_count": 0,
            "dirty_preview": [],
            "is_linked_worktree": False,
            "main_worktree": None,
            "worktrees": [],
            "orphan_worktrees": [],
        }

    rc, top_out, _ = _run_git(path, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not top_out.strip():
        return {
            "git_available": True,
            "is_git_repo": False,
            "repo_root": None,
            "branch": None,
            "dirty": False,
            "dirty_count": 0,
            "dirty_preview": [],
            "is_linked_worktree": False,
            "main_worktree": None,
            "worktrees": [],
            "orphan_worktrees": [],
        }

    repo_root = str(Path(top_out.strip()).resolve())
    _, branch_out, _ = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_out.strip() or None

    _, status_out, _ = _run_git(repo_root, ["status", "--porcelain"])
    dirty_lines = [line for line in status_out.splitlines() if line.strip()]

    _, wt_out, _ = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    raw_wts = _parse_worktree_list(wt_out)
    main_wt = str(Path(raw_wts[0]["path"]).resolve()) if raw_wts else repo_root
    is_linked = os.path.normcase(repo_root) != os.path.normcase(main_wt)

    now = time.time()
    cutoff = now - max(1, max_age_days) * 86400
    worktrees: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []
    for idx, wt in enumerate(raw_wts):
        wt_path_obj = Path(wt["path"])
        exists = wt_path_obj.exists()
        try:
            resolved_wt = str(wt_path_obj.resolve()) if exists else wt["path"]
            mtime = wt_path_obj.stat().st_mtime if exists else 0.0
        except OSError:
            resolved_wt = wt["path"]
            mtime = 0.0
        age_days = round((now - mtime) / 86400, 1) if mtime > 0 else None
        is_main = idx == 0
        is_orphan = (not is_main) and (
            not exists
            or bool(wt.get("prunable"))
            or (mtime > 0 and mtime < cutoff)
            or (bool(wt.get("detached")) and age_days is not None and age_days >= 1.0)
        )
        info = {
            "path": resolved_wt,
            "branch": wt.get("branch"),
            "head": wt.get("head"),
            "detached": bool(wt.get("detached")),
            "prunable": bool(wt.get("prunable")),
            "exists": exists,
            "is_main": is_main,
            "age_days": age_days,
            "is_orphan": is_orphan,
        }
        worktrees.append(info)
        if is_orphan:
            orphans.append(info)

    return {
        "git_available": True,
        "is_git_repo": True,
        "repo_root": repo_root,
        "branch": branch,
        "dirty": len(dirty_lines) > 0,
        "dirty_count": len(dirty_lines),
        "dirty_preview": dirty_lines[:10],
        "is_linked_worktree": is_linked,
        "main_worktree": main_wt,
        "worktrees": worktrees,
        "orphan_worktrees": orphans,
    }


def git_diff_stat_files(cwd: str | Path) -> list[str]:
    """Return changed file paths (staged, unstaged, untracked) for fallback handoff cards."""
    if not find_git_binary():
        return []
    path = Path(cwd).expanduser()
    if not path.is_dir():
        return []
    rc, out, _ = _run_git(path, ["status", "--porcelain"])
    if rc != 0:
        return []
    files: list[str] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        item = line[3:].strip()
        if " -> " in item:
            item = item.split(" -> ", 1)[1].strip()
        if item and item not in files:
            files.append(item)
    return files[:50]


def git_numstat_files(cwd: str | Path, paths: list[str] | None = None, *, limit: int = 30) -> list[str]:
    """Return compact `'path (+add/-del)'` entries without any full diff text."""
    base = Path(cwd).expanduser() if cwd else None
    stats: dict[str, str] = {}
    if base and base.is_dir() and find_git_binary():
        rc, out, _ = _run_git(base, ["diff", "--numstat", "HEAD"], timeout=8.0)
        if rc != 0:
            rc, out, _ = _run_git(base, ["diff", "--numstat"], timeout=8.0)
        if rc == 0 and out:
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                added, deleted, rel = parts[0].strip(), parts[1].strip(), parts[2].strip().replace("\\", "/")
                if added == "-" and deleted == "-":
                    stats[rel] = "(binary)"
                else:
                    stats[rel] = f"(+{added}/-{deleted})"

    ordered: list[str] = []
    seen: set[str] = set()
    candidates = list(paths or [])
    if not candidates and base and base.is_dir():
        candidates = list(stats.keys()) or git_diff_stat_files(base)

    for raw in candidates:
        item = str(raw or "").strip()
        if not item:
            continue
        norm = item.replace("\\", "/")
        if base and base.is_dir():
            try:
                p = Path(item)
                if p.is_absolute():
                    norm = str(p.resolve().relative_to(base.resolve())).replace("\\", "/")
            except (OSError, ValueError):
                pass
        key = norm.lower()
        if key in seen:
            continue
        seen.add(key)
        badge = stats.get(norm)
        ordered.append(f"{norm} {badge}" if badge else norm)
        if len(ordered) >= limit:
            break
    return ordered


def read_file_diff(cwd: str | Path, rel_or_abs_path: str, *, max_bytes: int = 64 * 1024) -> dict[str, Any]:
    """Return bounded unified git diff for a single file (or untracked file preview as added lines)."""
    base = Path(cwd).expanduser().resolve()
    target = (base / Path(rel_or_abs_path).expanduser()).resolve()
    try:
        rel = str(target.relative_to(base)).replace("\\", "/")
    except ValueError:
        return {"ok": False, "error": "文件路径超出子代理工作目录。"}

    diff_text = ""
    if find_git_binary():
        # Prefer diff against HEAD (captures both staged & unstaged changes); fall back to plain diff.
        rc, out, _ = _run_git(base, ["diff", "HEAD", "--", rel], timeout=10.0)
        if rc != 0 or not out.strip():
            rc, out, _ = _run_git(base, ["diff", "--", rel], timeout=10.0)
        if rc == 0 and out.strip():
            diff_text = out

    if not diff_text and target.is_file():
        try:
            raw = target.read_bytes()[:max_bytes]
            if b"\x00" in raw:
                return {"ok": True, "path": rel, "diff": "", "note": "二进制文件，不支持文本 Diff。"}
            lines = raw.decode("utf-8", errors="replace").splitlines()
            body = "\n".join(f"+{line}" for line in lines[:400])
            diff_text = f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines[:400])} @@\n{body}\n"
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    raw_bytes = diff_text.encode("utf-8")
    truncated = len(raw_bytes) > max_bytes
    if truncated:
        diff_text = raw_bytes[:max_bytes].decode("utf-8", errors="ignore") + "\n... [diff truncated]\n"
    return {"ok": True, "path": rel, "diff": diff_text, "truncated": truncated}


def safe_merge_worktree(
    worktree_cwd: str | Path,
    target_cwd: str | None = None,
) -> dict[str, Any]:
    """Preflight merge a linked worktree into the main worktree using `--no-commit --no-ff`.

    Automatically runs `git merge --abort` on any conflict so the target working tree remains clean.
    """
    info = inspect_workspace_git(worktree_cwd)
    if not info["git_available"]:
        return {"ok": False, "error": "未找到 git 可执行文件，无法执行 Worktree 合并。"}
    if not info["is_git_repo"]:
        return {"ok": False, "error": f"{str(worktree_cwd)!r} 不是 Git 仓库。"}

    source_root = info["repo_root"]
    dest_root = str(Path(target_cwd).expanduser().resolve()) if target_cwd else info["main_worktree"]
    if not dest_root or not Path(dest_root).is_dir():
        return {"ok": False, "error": "未找到目标主工作区路径。"}
    if os.path.normcase(source_root) == os.path.normcase(dest_root):
        return {"ok": False, "error": "当前子代理位于主工作区本身，无需合并 Worktree。"}

    if not info["is_linked_worktree"]:
        return {
            "ok": False,
            "cross_repo": True,
            "error": "来源目录不是关联的 Git Worktree，已拒绝执行 Worktree 安全合并。",
        }

    def _git_common_dir(repo_dir: str) -> str | None:
        rc_c, out_c, _ = _run_git(repo_dir, ["rev-parse", "--git-common-dir"])
        if rc_c != 0 or not out_c.strip():
            return None
        p = Path(out_c.strip())
        if not p.is_absolute():
            p = Path(repo_dir) / p
        try:
            return os.path.normcase(str(p.resolve()))
        except OSError:
            return None

    src_common = _git_common_dir(source_root)
    dst_common = _git_common_dir(dest_root)
    if not src_common or not dst_common or src_common != dst_common:
        return {
            "ok": False,
            "cross_repo": True,
            "error": "来源 Worktree 与目标目录不属于同一个 Git 仓库（git-common-dir 不一致），已拦截跨仓库合并。",
        }

    if info["dirty"]:
        return {
            "ok": False,
            "dirty_source": True,
            "dirty_count": info["dirty_count"],
            "error": f"Worktree 内仍有 {info['dirty_count']} 处未提交改动，请先在 Worktree 中提交后再安全合并。",
        }

    dest_info = inspect_workspace_git(dest_root)
    if dest_info["dirty"]:
        return {
            "ok": False,
            "dirty_target": True,
            "dirty_count": dest_info["dirty_count"],
            "error": f"主工作区仍有 {dest_info['dirty_count']} 处未提交改动，为避免覆盖已中止合并；请先暂存或提交主工作区改动。",
        }

    rc, head_out, err = _run_git(source_root, ["rev-parse", "HEAD"])
    if rc != 0 or not head_out.strip():
        return {"ok": False, "error": f"读取 Worktree HEAD 失败：{err.strip()}"}
    source_head = head_out.strip()

    # Check if there is anything ahead of target HEAD
    rc, ahead_out, _ = _run_git(dest_root, ["rev-list", "--count", f"HEAD..{source_head}"])
    if rc == 0 and ahead_out.strip() == "0":
        return {"ok": True, "already_up_to_date": True, "summary": "主工作区已包含该 Worktree 的全部提交，无需合并。"}

    rc, merge_out, merge_err = _run_git(dest_root, ["merge", "--no-commit", "--no-ff", source_head], timeout=20.0)
    if rc != 0:
        _, conflict_out, _ = _run_git(dest_root, ["diff", "--name-only", "--diff-filter=U"])
        conflicting = [line.strip() for line in conflict_out.splitlines() if line.strip()]
        _run_git(dest_root, ["merge", "--abort"])
        return {
            "ok": False,
            "conflict": True,
            "aborted": True,
            "conflicting_files": conflicting,
            "error": "检测到合并冲突，已自动执行 `git merge --abort` 保持主工作区干净。",
            "hint": "请在编辑器中手动处理冲突，或派一个子代理按冲突文件列表协助解决。",
            "detail": (merge_err or merge_out).strip()[:600],
        }

    _, stat_out, _ = _run_git(dest_root, ["diff", "--cached", "--stat"])
    _, staged_out, _ = _run_git(dest_root, ["diff", "--cached", "--name-only"])
    staged_files = [line.strip() for line in staged_out.splitlines() if line.strip()]
    return {
        "ok": True,
        "conflict": False,
        "target_cwd": dest_root,
        "source_head": source_head,
        "staged_files": staged_files,
        "diff_stat": stat_out.strip(),
        "summary": f"已无冲突预合并 {len(staged_files)} 个文件到主工作区暂存区（--no-commit），审阅后即可提交。",
    }


def cleanup_orphan_worktrees(
    cwd: str | Path,
    *,
    max_age_days: int = 7,
    protected_cwds: set[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune stale/orphan linked worktrees while protecting main and currently active worktrees."""
    info = inspect_workspace_git(cwd, max_age_days=max_age_days)
    if not info["git_available"]:
        return {"ok": False, "error": "未找到 git 可执行文件。"}
    if not info["is_git_repo"]:
        return {"ok": True, "removed": [], "skipped": [], "pruned": False, "note": "当前目录不是 Git 仓库。"}

    protected = {os.path.normcase(str(Path(p).resolve())) for p in (protected_cwds or set()) if p}
    main_wt = info["main_worktree"] or info["repo_root"]
    removed: list[str] = []
    skipped: list[dict[str, str]] = []

    for wt in info["orphan_worktrees"]:
        wt_path = wt["path"]
        norm = os.path.normcase(wt_path)
        if norm in protected:
            skipped.append({"path": wt_path, "reason": "运行中的子代理正在使用"})
            continue
        if dry_run:
            removed.append(wt_path)
            continue
        if wt["exists"]:
            rc, _, err = _run_git(main_wt, ["worktree", "remove", "--force", wt_path], timeout=15.0)
            if rc == 0:
                removed.append(wt_path)
            else:
                skipped.append({"path": wt_path, "reason": err.strip() or "git worktree remove failed"})
        else:
            removed.append(wt_path)

    if not dry_run:
        _run_git(main_wt, ["worktree", "prune"])

    return {
        "ok": True,
        "dry_run": dry_run,
        "removed": removed,
        "skipped": skipped,
        "main_worktree": main_wt,
    }
