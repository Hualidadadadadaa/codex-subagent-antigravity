import { button, element } from "./dom.mjs";
import { list, projectInfo } from "./model.mjs";
import { createRunOptions } from "./resume-panel.mjs";
import { isPresetPrompt, ROLE_PRESETS } from "./role-presets.mjs";

const PROJECT_DEFAULTS_KEY = "codex_project_defaults";
const memoryProjectDefaults = new Map();

function normalizeProjectKey(cwd) {
  return String(cwd ?? "").trim().replace(/[\\/]+$/, "").toLowerCase();
}

function readProjectDefaults(cwd) {
  const key = normalizeProjectKey(cwd);
  if (!key) return null;
  try {
    const raw = localStorage.getItem(PROJECT_DEFAULTS_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    if (parsed && typeof parsed === "object" && parsed[key]) return parsed[key];
  } catch {
    // Fallback to in-memory map on opaque host origins.
  }
  return memoryProjectDefaults.get(key) || null;
}

function writeProjectDefaults(cwd, prefs) {
  const key = normalizeProjectKey(cwd);
  if (!key || !prefs) return;
  const entry = {
    model: prefs.model || "",
    effort: prefs.reasoning_effort || "",
    sandbox: prefs.sandbox || "",
    contract: prefs.contract || "",
  };
  memoryProjectDefaults.set(key, entry);
  try {
    const raw = localStorage.getItem(PROJECT_DEFAULTS_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    const next = parsed && typeof parsed === "object" ? parsed : {};
    next[key] = entry;
    localStorage.setItem(PROJECT_DEFAULTS_KEY, JSON.stringify(next));
  } catch {
    // Keep in-memory fallback when localStorage is unavailable.
  }
}

export function createSpawnDialog(launch, report, inspectGit = null) {
  const dialog = document.getElementById("spawn-dialog");
  const form = dialog.querySelector("form");
  const { cwd, name, prompt, worktree } = form.elements;
  const cwdList = document.getElementById("spawn-cwd-list");
  const cwdBadge = document.getElementById("spawn-cwd-badge");
  const cwdReset = document.getElementById("spawn-cwd-reset");
  const gitNotice = document.getElementById("spawn-git-notice");
  const message = form.querySelector("[role=status]:not(#spawn-git-notice)");
  const submit = form.querySelector('[type="submit"]');
  const options = createRunOptions(() => { updateGitHint(); validate(); }, { placement: "down" });

  // Insert one-click role presets bar right below the dialog header.
  const presetBar = element("div", "preset-bar");
  presetBar.setAttribute("role", "group");
  presetBar.setAttribute("aria-label", "角色预设模板");
  let activePresetId = "";
  let currentWorkspaceCwd = "";
  const presetButtons = new Map();

  function updateNamePlaceholder() {
    const folder = cwd.value.trim() ? projectInfo(cwd.value).name : "";
    const preset = ROLE_PRESETS.find((item) => item.id === activePresetId);
    const parts = [folder, preset?.label].filter(Boolean);
    name.placeholder = parts.length ? `留空自动命名 · 如 ${parts.join(" · ")}` : "留空自动命名";
  }

  function updateCwdStatus() {
    const currentKey = normalizeProjectKey(cwd.value);
    const workspaceKey = normalizeProjectKey(currentWorkspaceCwd);
    const synced = Boolean(workspaceKey && currentKey === workspaceKey);
    if (cwdBadge) cwdBadge.hidden = !synced;
    if (cwdReset) {
      cwdReset.hidden = !workspaceKey || synced;
      cwdReset.title = currentWorkspaceCwd ? `恢复为当前聊天窗口目录：${currentWorkspaceCwd}` : "";
    }
    updateNamePlaceholder();
  }

  function refreshCwdOptions(snapshot) {
    currentWorkspaceCwd = String(snapshot?.config?.default_cwd || "").trim();
    if (!cwdList) return;
    const candidates = [
      currentWorkspaceCwd,
      ...list(snapshot?.config?.workspace_roots),
      ...list(snapshot?.subagents).map((item) => item?.cwd),
      ...list(snapshot?.active_runs).map((item) => item?.cwd),
    ];
    const seen = new Set();
    const nodes = [];
    for (const raw of candidates) {
      const value = String(raw || "").trim();
      const key = normalizeProjectKey(value);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      const option = document.createElement("option");
      option.value = value;
      nodes.push(option);
    }
    cwdList.replaceChildren(...nodes);
  }

  function setActivePreset(id) {
    activePresetId = id;
    for (const [presetId, chip] of presetButtons) {
      chip.setAttribute("aria-pressed", String(presetId === activePresetId));
    }
    updateNamePlaceholder();
  }

  for (const preset of ROLE_PRESETS) {
    const chip = button(preset.label, () => {
      setActivePreset(preset.id);
      options.applyPreset({
        model: preset.model,
        effort: preset.effort,
        sandbox: preset.sandbox,
        contract: preset.contract ?? "",
      });
      if (isPresetPrompt(prompt.value)) {
        prompt.value = preset.prompt;
        prompt.focus();
        prompt.setSelectionRange(prompt.value.length, prompt.value.length);
      }
      validate();
    }, "preset-chip");
    chip.title = `${preset.model} · ${preset.effort} · ${preset.sandbox}${preset.contract ? ` · ${preset.contract}` : ""}`;
    chip.setAttribute("aria-pressed", "false");
    presetButtons.set(preset.id, chip);
    presetBar.append(chip);
  }
  form.querySelector("header").after(presetBar);

  const optionContainers = [...form.querySelectorAll(".spawn-options > *")];
  [options.model, options.effort, options.sandbox, options.contract].forEach((node, index) => optionContainers[index]?.append(node));
  form.querySelector(".spawn-options").after(options.custom);

  let pending = false;
  let lastCwd = "";
  let gitInfo = null;
  let gitProbeTimer = null;
  let gitProbeSeq = 0;
  let worktreeEdited = false;
  try { lastCwd = sessionStorage.getItem("codex-subagents.last-cwd") || ""; } catch { /* Opaque host origins. */ }

  function updateGitHint() {
    if (!gitNotice) return;
    const isWrite = options.sandbox.value === "workspace-write" || options.sandbox.value === "danger-full-access";
    if (gitInfo?.has_active_writer && isWrite && !worktreeEdited && worktree && !worktree.checked) {
      worktree.checked = true;
    }
    const notices = [];
    if (gitInfo?.has_active_writer && isWrite) {
      const who = gitInfo.active_writer?.name || gitInfo.active_writer?.run_id || "其他子代理";
      notices.push(
        worktree?.checked
          ? `检测到该目录已有运行中的写入子代理（${who}），已启用 Worktree 隔离防止并发冲突。`
          : `⚠️ 该目录已有运行中的写入子代理（${who}），关闭 Worktree 可能导致并发写被拦截或冲突。`
      );
    }
    if (worktree?.checked && gitInfo) {
      if (!gitInfo.git_available) {
        notices.push("⚠️ 未检测到 git 可执行文件，Worktree 隔离可能无法创建。");
      } else if (!gitInfo.is_git_repo) {
        notices.push("⚠️ 当前目录不是 Git 仓库，无法开启 Worktree 隔离。");
      } else if (gitInfo.dirty) {
        notices.push(`⚠️ 主工作区有 ${gitInfo.dirty_count} 处未提交改动（Worktree 基于 HEAD 创建，看不到未提交改动；建议先 commit 或关闭 Worktree）。`);
      }
    }
    gitNotice.textContent = notices.join("\n");
    gitNotice.hidden = notices.length === 0;
  }

  function probeGitStatus(immediate = false) {
    if (!inspectGit) return;
    clearTimeout(gitProbeTimer);
    const target = cwd.value.trim() || currentWorkspaceCwd;
    if (!target) { gitInfo = null; updateGitHint(); return; }
    const runProbe = async () => {
      const seq = ++gitProbeSeq;
      try {
        const res = await inspectGit(target);
        if (seq !== gitProbeSeq) return;
        gitInfo = res?.ok ? res : null;
      } catch {
        if (seq !== gitProbeSeq) return;
        gitInfo = null;
      }
      updateGitHint();
    };
    if (immediate) void runProbe();
    else gitProbeTimer = setTimeout(runProbe, 220);
  }

  function validate() { submit.disabled = pending || !prompt.value.trim() || !options.valid; }
  function closeDialog() { options.closePicker(); clearTimeout(gitProbeTimer); dialog.close(); }

  for (const btn of form.querySelectorAll(".dialog-close, .dialog-cancel")) btn.addEventListener("click", closeDialog);
  dialog.addEventListener("close", () => { options.closePicker(); clearTimeout(gitProbeTimer); });
  cwd.addEventListener("input", () => { updateCwdStatus(); probeGitStatus(false); });
  if (worktree) {
    worktree.addEventListener("change", () => {
      worktreeEdited = true;
      updateGitHint();
    });
  }
  if (cwdReset) {
    cwdReset.addEventListener("click", () => {
      if (!currentWorkspaceCwd) return;
      cwd.value = currentWorkspaceCwd;
      updateCwdStatus();
      const saved = readProjectDefaults(cwd.value);
      if (saved) options.applyPreset(saved);
      probeGitStatus(true);
    });
  }
  prompt.addEventListener("input", validate);
  dialog.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    const controls = [...form.querySelectorAll("button, input, textarea, select")].filter((node) => !node.disabled && node.checkVisibility());
    const first = controls[0], last = controls.at(-1);
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const dir = cwd.value.trim() || currentWorkspaceCwd;
    const alias = name.value.trim();
    const runValues = options.values();
    const args = {
      ...runValues,
      ...(dir && { cwd: dir }),
      ...(alias && { name: alias }),
      ...(worktree?.checked ? { worktree: true } : {}),
      prompt: prompt.value.trim(),
      background: true,
    };
    options.recordSelected();
    if (dir) writeProjectDefaults(dir, runValues);
    pending = true;
    validate();
    submit.textContent = "创建中…";
    message.hidden = true;
    try {
      const open = await launch(args);
      lastCwd = dir;
      try { sessionStorage.setItem("codex-subagents.last-cwd", dir); } catch { /* Optional convenience. */ }
      if (dialog.open) closeDialog();
      form.reset();
      setActivePreset("");
      open();
    } catch (error) {
      if (dialog.open) { message.textContent = error.message; message.dataset.tone = "error"; message.hidden = false; }
      else report(error.message);
    } finally { pending = false; submit.textContent = "创建并运行"; validate(); }
  });

  return {
    dialog,
    sync(snapshot) {
      refreshCwdOptions(snapshot);
      if (dialog.open) {
        if (!cwd.value.trim() && currentWorkspaceCwd) cwd.value = currentWorkspaceCwd;
        updateCwdStatus();
        options.update(snapshot);
      }
    },
    open(snapshot, project, fallback, draft = null) {
      if (dialog.open) return;
      if (!pending) {
        refreshCwdOptions(snapshot);
        cwd.value = project ?? (currentWorkspaceCwd || lastCwd || fallback || "");
        setActivePreset("");
        worktreeEdited = false;
        if (worktree) worktree.checked = false;
        gitInfo = null;
        options.reset();
        options.update(snapshot);
        const saved = readProjectDefaults(cwd.value);
        if (saved) options.applyPreset(saved);
        if (draft && typeof draft === "object") {
          if (draft.name) name.value = String(draft.name);
          if (draft.prompt) prompt.value = String(draft.prompt);
          if (draft.sandbox || draft.contract || draft.model || draft.effort) {
            options.applyPreset({
              ...(draft.model ? { model: draft.model } : {}),
              ...(draft.effort ? { effort: draft.effort } : {}),
              ...(draft.sandbox ? { sandbox: draft.sandbox } : {}),
              ...(draft.contract !== undefined ? { contract: draft.contract } : {}),
            });
          }
        }
        updateCwdStatus();
        updateGitHint();
        probeGitStatus(true);
        message.hidden = true;
        validate();
      }
      dialog.showModal();
      (cwd.value ? prompt : cwd).focus();
    },
  };
}
