import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";
import { button, copyText, element, setText, syncChildren } from "./dom.mjs";
import { createTranscript, formatTime, transcriptText } from "./detail-view.mjs";
import { createAnnotationStore } from "./diff-annotator.mjs";
import { list, mergeAgents, mergeDetailPage, observeRun, readPayload, readRuns, readSnapshot, statusLabels } from "./model.mjs";
import { syncWrapButton } from "./markdown.mjs";
import { createOverview } from "./overview.mjs";
import { createResumePanel } from "./resume-panel.mjs";
import { pickCrossFamilyModel } from "./role-presets.mjs";
import { createSpawnDialog } from "./spawn-dialog.mjs";

const app = new App({ name: "Codex Subagents", version: "1.0.0" });
const byId = (id) => document.getElementById(id);
const workspace = byId("workspace");
const snapshotTool = workspace.dataset.snapshotTool;
const windows = byId("windows");
const tabBar = byId("tabs");
const tabItems = byId("agent-tabs");
const home = byId("home-tab");
const welcome = byId("welcome");
const connection = byId("connection");
const notice = byId("monitor-notice");
const refresh = byId("refresh");
const gcWorktreesBtn = byId("gc-worktrees");
const briefBanner = byId("brief-banner");
const briefPreview = byId("brief-preview");
const briefText = byId("brief-text");
const briefChips = byId("brief-chips");
const briefSpawnBtn = byId("brief-spawn");
const briefDismissBtn = byId("brief-dismiss");
let dismissedBriefAt = "";
let lastBriefAt = "";
const spawnDialog = createSpawnDialog(
  spawnAgent,
  (message) => tell(notice, message, "error"),
  (dir) => (hasTools() ? callTool("codex_ui_git_status", { cwd: dir }, 6000) : Promise.resolve(null)),
);
const overview = createOverview({ open: (view) => select(view, true), cancelRun, deleteAgent, cancelDelete,
  spawn: (project) => spawnDialog.open(snapshot, project, active?.agent.cwd || views[0]?.agent.cwd), changed: overviewChanged });
let snapshot = { models: [], config: {}, subagents: [], active_runs: [] };
let views = [];
let tabs = [];
let active = null;
let capabilities = {};
let connected = false;
let loaded = false;
let completeSnapshot = false;
let version = 0;
let snapshotPending = false;
let refreshAgain = false;
let syncFailures = 0;
let snapshotLimit = 100;
let pollTimer, clockTimer, deleteTimer;
let inFlight = 0;
const waiters = [];
const removedRuns = new Set();
const newRuns = new Map();
const hasTools = () => connected && Boolean(capabilities.serverTools);
const keepRun = (run) => !removedRuns.has(run.run_id);

function tell(node, message = "", tone = "", source = "") {
  setText(node, message);
  node.hidden = !message;
  node.dataset.tone = tone;
  node.dataset.source = source;
}

const urgentTools = new Set(["codex_cancel", "codex_send", "codex_spawn", "codex_wait"]);
async function hostRequest(priority, timeout, request) {
  if (inFlight >= 4) await new Promise((resolve) => {
    const index = waiters.findIndex((waiter) => waiter.priority > priority);
    waiters.splice(index < 0 ? waiters.length : index, 0, { priority, resolve });
  });
  else inFlight++;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error("宿主请求超时")), timeout);
  try {
    return await request({ signal: controller.signal, timeout });
  } finally {
    clearTimeout(timer);
    const next = waiters.shift();
    if (next) next.resolve(); else inFlight--;
  }
}

async function callTool(name, args, timeout = 30000) {
  const priority = urgentTools.has(name) ? 0 : name === snapshotTool || name === "codex_ui_state" ? 2 : 1;
  const result = await hostRequest(priority, timeout, (opts) => app.callServerTool({ name, arguments: args }, opts));
  const data = readPayload(result);
  if (result.isError || data?.ok === false) throw new Error(data?.error || result.content?.[0]?.text || "工具调用失败");
  if (!data) throw new Error("工具未返回可读取的 JSON 数据");
  return data;
}

const narrowCode = matchMedia("(width < 460px)");
let codeWrap, wrapEdited = false, overviewEdited = false, selectionMade = false;
let savedState, stateReady = false, stateAvailable = false, stateWriting = false, stateTimer, savedSignature, queuedSignature;
let explicitFilter, pendingFocus, inputFocus;
let pendingOpenIds = [];
const wrap = { get enabled() { return codeWrap ?? narrowCode.matches; }, toggle() {
  codeWrap = !wrap.enabled; wrapEdited = true; applyWrap(); queueState();
} };
function applyWrap() {
  workspace.dataset.codeWrap = String(wrap.enabled);
  for (const control of windows.querySelectorAll(".wrap-button")) syncWrapButton(control, wrap.enabled);
}
narrowCode.addEventListener("change", applyWrap);
applyWrap();

const viewId = (view) => view && !view.agent.ephemeral ? view.agent.id || view.agent.thread || view.agent.run?.run_id : null;
const findView = (id) => id && views.find(({ agent }) => agent.id === id || agent.thread === id || agent.runs.some((run) => run.run_id === id));
function currentState() {
  return { open_tabs: tabs.map(viewId).filter(Boolean), active_id: viewId(active), ...overview.preferences(), ...(codeWrap != null && { code_wrap: codeWrap }) };
}
function queueState() {
  if (!stateReady || !stateAvailable) return;
  const signature = JSON.stringify(currentState());
  if (stateTimer && signature === queuedSignature) return;
  clearTimeout(stateTimer);
  stateTimer = null;
  if (!stateWriting && signature !== savedSignature) { queuedSignature = signature; stateTimer = setTimeout(writeState, 600); }
}
async function writeState() {
  stateTimer = null;
  const state = currentState(), signature = JSON.stringify(state);
  if (signature === savedSignature || stateWriting) return;
  stateWriting = true;
  try { await callTool("codex_ui_state", { action: "set", state }, 5000); savedSignature = signature; }
  catch { /* Preferences are optional for older hosts. */ }
  finally { stateWriting = false; if (JSON.stringify(currentState()) !== signature) queueState(); }
}
function overviewChanged() { overviewEdited = true; queueState(); }
function applyNavigation() {
  if (savedState && completeSnapshot) {
    if (!overviewEdited) overview.restore({ ...savedState, filter: explicitFilter || savedState.filter });
    if (!wrapEdited && typeof savedState.code_wrap === "boolean") { codeWrap = savedState.code_wrap; applyWrap(); }
    for (const id of list(savedState.open_tabs)) {
      const view = findView(id);
      if (!selectionMade && view && !view.agent.ephemeral) openTab(view);
    }
    const target = findView(savedState.active_id);
    if (!selectionMade && !pendingFocus && !active && target && !target.agent.ephemeral) select(target, false, false);
    savedState = null;
    stateReady = true;
    syncTabs();
  }
  if (pendingOpenIds.length) {
    const remaining = [];
    for (const id of pendingOpenIds) {
      const view = findView(id);
      if (view && !view.agent.ephemeral) openTab(view);
      else if (!completeSnapshot) remaining.push(id);
    }
    pendingOpenIds = remaining;
    syncTabs();
  }
  const target = findView(pendingFocus);
  if (target) { pendingFocus = null; select(target, false, false); }
}
async function readState() {
  try {
    const { state } = await callTool("codex_ui_state", { action: "get" }, 5000);
    savedState = state ?? {}; stateAvailable = true;
    savedSignature = JSON.stringify(savedState);
  } catch { stateReady = true; }
  applyNavigation(); queueState();
}
function monitorOptions(args, input = false) {
  overview.options(args);
  if (args?.filter_status) explicitFilter = args.filter_status;
  if (Array.isArray(args?.open_run_ids) && args.open_run_ids.length) {
    pendingOpenIds = [...new Set(args.open_run_ids.map((id) => String(id || "").trim()).filter(Boolean))];
  }
  if (input) inputFocus = args?.focus_subagent_id;
  if (args?.focus_subagent_id && (input || args.focus_subagent_id !== inputFocus)) pendingFocus = args.focus_subagent_id;
  if (!input) inputFocus = null;
}

const hostResponse = { "~standard": { version: 1, vendor: "codex-subagents", validate: (value) => ({ value }) } };
function flash(view, message, tone = "") {
  const node = active === view && view.window ? view.window.feedback : notice;
  tell(node, message, tone, "transient");
  clearTimeout(node.feedbackTimer);
  node.feedbackTimer = setTimeout(() => { if (node.dataset.source === "transient") tell(node); }, 3000);
}
async function openFile(view, path, control) {
  let reason = "已复制路径（当前宿主不支持直接打开）";
  try {
    const { id, cwd } = view.agent;
    const file = await callTool("codex_ui_resolve_file", { path, cwd, subagent_id: id }, 6000);
    if (!/^file:\/\//i.test(file.uri ?? "")) throw new Error("文件不存在");
    const result = await hostRequest(1, 6000, (opts) => app.request({ method: "com.google.antigravity/toggle-aux-pane",
      params: { tabType: "fileView", uri: file.uri } }, hostResponse, opts));
    if (!result?.isError) return;
  } catch (error) {
    if (/文件不存在|文件未找到|找不到.*文件|file.*(?:not found|does not exist|missing)|no such file|not a (?:regular )?file|\[(?:WinError [23]|Errno 2)\]/i.test(error.message)) reason = "文件不存在，已复制路径";
  }
  const copied = await copyText(path, control);
  flash(view, copied ? reason : "路径已选中，按 Ctrl / ⌘ + C 复制");
}

function updateOverview() {
  overview.update({ views, selected: active, models: snapshot.models, tools: hasTools(), loaded, failed: connection.dataset.state === "error" });
}

function captureScroll(w) {
  if (!w.scroll.clientHeight || w.root.hidden) return;
  w.top = w.scroll.scrollTop;
  w.follow = w.scroll.scrollHeight - w.scroll.clientHeight - w.top <= 28;
  if (w.follow) { w.latest.hidden = true; w.seeking = false; }
}

function anchor(view, change, restore, prepend) {
  const w = view.window;
  const visible = view === active && !w.root.hidden;
  if (visible && !restore && !w.seeking) captureScroll(w);
  const row = visible && prepend && [...w.scroll.querySelectorAll("[data-ordinal]")].find((node) => node.getBoundingClientRect().bottom > w.scroll.getBoundingClientRect().top);
  const offset = row && row.getBoundingClientRect().top;
  const changed = change();
  if (!visible) return;
  if (row?.isConnected) { w.scroll.scrollTop += row.getBoundingClientRect().top - offset; captureScroll(w); }
  else if (w.follow && !w.seeking) w.scroll.scrollTop = w.scroll.scrollHeight;
  else {
    if (restore) w.scroll.scrollTop = w.top;
    if (changed && !prepend && !w.seeking) w.latest.hidden = false;
  }
}

function makeWindow(view) {
  const root = element("section", "conversation-window");
  root.hidden = true;
  const feedback = element("p", "notice conversation-notice");
  feedback.hidden = true;
  feedback.setAttribute("role", "status");
  const scroll = element("div", "conversation-scroll");
  scroll.tabIndex = 0;
  scroll.setAttribute("aria-label", "对话记录");
  const feed = element("div", "reading-column");
  const historyState = element("div", "history-state");
  const historyMessage = element("span");
  const retry = button("重试", () => { w.requested = null; loadDetail(view); });
  retry.hidden = true;
  historyState.append(historyMessage, retry);
  const earlier = button("加载更早对话", () => loadDetail(view, true), "load-earlier");
  earlier.hidden = true;
  const copyAll = button("复制整段", () => copyConversation(view), "copy-button copy-transcript");
  copyAll.hidden = true;
  const convTools = element("div", "conv-tools");
  const forkCompare = button("分叉双模型对比", () => void forkCrossModel(view), "conv-tool-btn");
  forkCompare.title = "基于当前会话断点，用异构模型（GPT 6.3 ⇄ Claude 5.5）分叉独立分支对比方案";
  const mergeWt = button("安全合并 Worktree", () => void mergeWorktree(view), "conv-tool-btn");
  mergeWt.title = "执行 git merge --no-commit --no-ff 预检合并；若冲突自动 abort 保持主工作区干净";
  convTools.append(forkCompare, mergeWt);
  const annotations = createAnnotationStore(async (promptText) => {
    const a = view.agent;
    if (!hasTools() || a.ephemeral || !a.canResume || view.busy) {
      feedback(view, "当前子代理不可续跑，无法发送行级批注。", "error");
      return false;
    }
    let ok = false;
    await send(view, {
      prompt: promptText,
      sandbox: a.sandbox === "danger-full-access" ? "danger-full-access" : "workspace-write",
      contract: "worker_done",
      onDispatched: () => { ok = true; },
    });
    return ok;
  });
  const transcript = createTranscript({ wrap, openFile: (path, control) => openFile(view, path, control),
    loadFileDiff: (path) => (hasTools() && view.agent.id ? callTool("codex_ui_file_diff", { subagent_id: view.agent.id, path }, 10000) : Promise.resolve({ ok: false, error: "当前会话无可用 Diff 查询" })),
    annotations,
    editPrompt: (text) => w.composer.edit(text), prepareReply: (opts) => w.composer.prepare(opts),
    get attachToChat() { return capabilities.updateModelContext ? (text, btn) => attachReplyToMainChat(view, text, btn) : null; },
    get sendToChat() { return capabilities.message ? (text, btn) => sendReplyToMainChat(view, text, btn) : null; },
    get openLink() { return capabilities.openLinks ? async (url) => {
    try {
      const result = await app.openLink({ url });
      if (result?.isError) throw new Error("宿主未能打开链接");
    } catch (error) { tell(feedback, error.message, "error"); }
  } : null; } });
  feed.append(earlier, historyState, convTools, transcript.root, copyAll);
  scroll.append(feed);
  const composer = createResumePanel((args) => void send(view, args), () => void cancelRun(view));
  const rail = element("div", "scroll-tools");
  const latest = button("↓ 回到最新", () => {
    w.seeking = true; latest.hidden = true;
    scroll.scrollTo({ top: scroll.scrollHeight, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  }, "jump-latest");
  latest.hidden = true;
  rail.append(latest);
  root.append(feedback, scroll, rail, annotations.bar, composer.element);
  windows.append(root);
  const tab = element("div", "agent-tab");
  const tabName = button("", () => select(view), "tab-name");
  const tabLabel = element("span");
  tabName.append(element("span", "status-dot"), tabLabel);
  const close = button("×", () => closeTab(view), "tab-close");
  const rename = button("✎", () => startRename(view), "tab-rename");
  rename.title = "重命名"; rename.setAttribute("aria-label", "重命名");
  tabName.addEventListener("dblclick", () => startRename(view));
  tab.append(tabName, rename, close);
  const w = { root, feedback, scroll, historyState, earlier, latest, copyAll, convTools, forkCompare, mergeWt,
    historyMessage, retry, transcript, composer, tab, tabName, tabLabel, rename, close, follow: true, top: 0 };
  scroll.addEventListener("scroll", () => {
    if (active === view && (!w.seeking || scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop <= 28)) captureScroll(w);
  }, { passive: true });
  for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) scroll.addEventListener(type, () => { w.seeking = false; }, { passive: true });
  scroll.addEventListener("scrollend", () => { w.seeking = false; if (active === view) captureScroll(w); });
  w.resize = new ResizeObserver(() => { if (active === view && w.follow && !w.seeking) scroll.scrollTop = scroll.scrollHeight; });
  w.resize.observe(scroll);
  return w;
}

function syncTabs() {
  workspace.dataset.view = active ? "conversation" : "overview";
  welcome.hidden = Boolean(active);
  tabBar.hidden = !tabs.length;
  home.setAttribute("aria-current", active ? "false" : "page");
  for (const view of tabs) {
    const w = view.window;
    w.root.hidden = active !== view;
    w.tab.dataset.active = String(active === view);
    w.tab.dataset.status = view.agent.status;
    w.tab.dataset.unread = String(Boolean(view.unread));
    w.rename.hidden = active !== view || !hasTools() || !view.agent.id || view.agent.ephemeral || Boolean(w.renameInput);
    w.tabName.setAttribute("aria-current", active === view ? "page" : "false");
    w.tabName.setAttribute("aria-description", `${statusLabels[view.agent.status] || view.agent.status}${view.unread ? " · 未读" : ""}`);
    setText(w.tabLabel, view.agent.name);
    w.tabName.title = view.agent.name;
    w.root.setAttribute("aria-label", view.agent.name);
    w.close.setAttribute("aria-label", `关闭 ${view.agent.name}`);
  }
  syncChildren(tabItems, tabs.map((view) => view.window.tab));
}

function openTab(view) {
  if (!view.window) { view.window = makeWindow(view); tabs.push(view); }
}

function select(view, moveFocus = false, user = true) {
  if (user) { selectionMade = true; pendingFocus = null; }
  clearDeleteConfirmation();
  const prior = active;
  if (prior) {
    captureScroll(prior.window);
    if (prior !== view) prior.window.root.hidden = true;
  }
  if (view) { openTab(view); view.unread = false; }
  active = view;
  syncTabs();
  updateOverview();
  if (view) {
    updateWindow(view, true);
    view.window.tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (moveFocus) view.window.scroll.focus({ preventScroll: true });
    loadDetail(view);
  } else if (moveFocus) {
    const control = prior?.row?.launch;
    (control?.checkVisibility() ? control : byId("project-search")).focus({ preventScroll: true });
  }
  queueState();
}

function dispose(view) {
  const w = view.window;
  if (!w) return;
  w.resize.disconnect();
  w.root.remove();
  w.tab.remove();
  view.window = null;
}

function closeTab(view) {
  const index = tabs.indexOf(view);
  if (index < 0) return;
  tabs.splice(index, 1);
  if (active === view) select(tabs[Math.min(index, tabs.length - 1)] ?? null, true);
  dispose(view);
  syncTabs();
  queueState();
}

function startRename(view) {
  const w = view.window;
  if (!hasTools() || !view.agent.id || view.agent.ephemeral || w.renameInput || view.renaming) return;
  const input = element("input", "tab-rename-input");
  input.value = view.agent.name; input.setAttribute("aria-label", "子代理名称");
  w.renameInput = input; w.tabName.hidden = true; w.rename.hidden = true; w.tab.prepend(input);
  input.focus(); input.select();
  function finish(focus) {
    if (w.renameInput !== input) return;
    w.renameInput = null; input.remove(); w.tabName.hidden = false; syncTabs();
    if (focus) w.tabName.focus({ preventScroll: true });
  }
  input.addEventListener("blur", () => finish(false));
  input.addEventListener("keydown", async (event) => {
    if (event.isComposing || !["Enter", "Escape"].includes(event.key)) return;
    event.preventDefault(); event.stopPropagation();
    const name = input.value.trim();
    finish(true);
    if (event.key === "Escape" || !name || name === view.agent.name) return;
    view.renaming = true;
    try {
      const result = await callTool("codex_ui_rename_subagent", { subagent_id: view.agent.id, name });
      const alias = result.name || name;
      if (view.agent.entry) view.agent.entry.name = alias;
      for (const run of view.agent.runs) run.name = alias;
      version++; reconcile(); void refreshSnapshot(true);
    } catch (error) { flash(view, `重命名失败 · ${error.message}`, "error"); }
    finally { view.renaming = false; }
  });
}

function updateWindow(view, restore = false, prepend = false) {
  const w = view.window;
  if (!w || active !== view) return;
  const a = view.agent;
  anchor(view, () => {
    w.root.dataset.canEdit = String(hasTools() && !a.ephemeral && (a.canResume || a.status === "running"));
    w.convTools.hidden = !hasTools() || a.ephemeral || !a.canResume;
    w.forkCompare.disabled = Boolean(view.busy) || !a.canResume;
    w.mergeWt.disabled = Boolean(view.busy) || !a.id || a.status === "running";
    w.composer.update({ agent: a, snapshot, busy: view.busy, available: hasTools() });
    if (restore) w.composer.resize();
    const live = a.status === "running" ? a.run : null;
    const liveChanged = w.transcript.live(live, live && view.sent?.runId === live.run_id ? view.sent.prompt : "");
    let history = w.detail;
    let historyChanged = false;
    // Some run-only records have no registry turn. Display only content the run actually supplied.
    if (!history && !a.entry && !live && a.run) {
      const r = a.run, progress = r.progress ?? {};
      const lines = list(progress.live_messages);
      const lastReply = r.final_message || lines.at(-1) || progress.last_message_preview;
      if (lastReply || r.prompt_text || r.prompt_preview || progress.recent_commands?.length || r.commands_run?.length || progress.recent_file_changes?.length || r.file_changes?.length) {
        history = { turns: [{ ...r, final_message: lastReply, intermediate_messages: r.intermediate_messages ?? lines.slice(0, -1),
          reasoning: r.reasoning ?? progress.live_reasoning, commands_run: r.commands_run ?? progress.recent_commands,
          file_changes: r.file_changes ?? progress.recent_file_changes }] };
      }
    }
    if (history !== w.renderedHistory || w.catalog !== modelNames) {
      historyChanged = w.transcript.history(history, snapshot.models);
      w.renderedHistory = history;
      w.catalog = modelNames;
    }
    const loading = w.pending && !history?.turns?.length && !live;
    const empty = !hasTools() && a.turns > 0 ? "当前宿主未提供历史轮次读取权限" : "暂无轮次记录";
    const message = w.error || (loading ? "正在读取对话…" : !history?.turns?.length && !live ? empty : "");
    setText(w.historyMessage, message);
    w.historyState.hidden = !message;
    w.historyState.dataset.error = String(Boolean(w.error));
    w.retry.hidden = !w.error || !hasTools();
    w.earlier.hidden = !hasTools() || !w.detail?.has_more_turns;
    w.earlier.disabled = Boolean(w.pending);
    setText(w.earlier, w.paging ? "正在加载…" : "加载更早对话");
    w.copyAll.hidden = !history?.turns?.length && !live;
    return liveChanged || historyChanged;
  }, restore, prepend);
}

const detailKey = (a) => JSON.stringify([a.id, Boolean(a.entry), a.turns, a.entry?.updated_at, a.run?.status === "running" ? null : a.run?.run_id]);

function detailPage(id, before, max = 20) {
  return callTool("codex_ui_subagent_detail", { subagent_id: id, max_turns: max, include_command_outputs: true,
    ...(before != null && { before_turn: before }) }, 20000);
}

async function loadDetail(view, earlier = false) {
  const w = view?.window, a = view?.agent;
  if (!w || active !== view || !hasTools() || document.hidden || !a.id || a.ephemeral || w.pending) return;
  const key = detailKey(a);
  const before = earlier ? w.detail?.oldest_turn_ordinal : undefined;
  if (earlier ? !w.detail?.has_more_turns || !before : w.requested === key) return;
  if (!earlier) w.requested = key;
  w.pending = true;
  w.paging = earlier;
  w.error = "";
  updateWindow(view);
  try {
    const data = await detailPage(a.id, before);
    if (view.window !== w || detailKey(view.agent) !== key) return;
    if (!data.found && view.agent.entry) throw new Error(data.error || "未找到托管记录");
    w.detail = mergeDetailPage(w.detail, data, before);
  } catch (error) {
    if (view.window === w && detailKey(view.agent) === key) w.error = `读取对话失败 · ${error.message}`;
  } finally {
    w.pending = false; w.paging = false;
    if (view.window === w) { updateWindow(view, false, earlier); if (w.requested !== detailKey(view.agent)) loadDetail(view); }
  }
}

async function copyConversation(view) {
  const w = view.window, a = view.agent;
  if (w.copyAll.disabled) return;
  w.copyAll.disabled = true;
  setText(w.copyAll, "正在复制…");
  try {
    let history = w.renderedHistory;
    const live = a.status === "running" ? a.run : null;
    const sentPrompt = live && view.sent?.runId === live.run_id ? view.sent.prompt : "";
    async function exportPage(before) {
      let limit = 20;
      let page = await detailPage(a.id, before, limit);
      while (page.subagent?.content_truncated && limit > 1) {
        limit = Math.max(1, Math.floor(limit / 2));
        page = await detailPage(a.id, before, limit);
      }
      return page;
    }
    if (a.entry && (!history || history.content_truncated) && hasTools()) history = mergeDetailPage(null, await exportPage(history?.turn_count ? history.turn_count + 1 : undefined));
    while (history?.has_more_turns) {
      const before = history.oldest_turn_ordinal;
      const data = await exportPage(before);
      history = mergeDetailPage(history, data, before);
      if (!history) throw new Error("读取更早对话失败");
    }
    // Older hosts only accept a turn limit. Fetch the remainder on explicit export.
    if (history?.oldest_turn_ordinal > 1) history = mergeDetailPage(null, await detailPage(a.id, undefined, history.turn_count));
    if (history?.oldest_turn_ordinal > 1 || (!history && a.turns > 0)) throw new Error("未能读取完整对话");
    const text = transcriptText(history, live, sentPrompt);
    if (!text) throw new Error("暂无可复制的对话");
    const copied = await copyText(text, w.copyAll);
    flash(view, copied ? (history?.content_truncated ? "已复制全部轮次，部分内容已由服务端截短" : "已复制整段对话") : "对话已选中，按 Ctrl / ⌘ + C 复制");
  } catch (error) { feedback(view, error.message, "error"); }
  finally { w.copyAll.disabled = false; setText(w.copyAll, "复制整段"); }
}

let modelNames = "";
function reconcile() {
  const previous = new Map(views.flatMap((view) => view.agent.keys.map((key) => [key, view])));
  const keep = new Set();
  views = mergeAgents(snapshot).map((agent) => {
    const matches = agent.keys.map((key) => previous.get(key)).filter((view) => view && !keep.has(view));
    const view = matches.find((item) => item === active) || matches.find((item) => item.window) || matches[0] || {};
    if (view.window && view !== active && view.agent?.status === "running" && ["completed", "failed", "recovery"].includes(agent.status)) view.unread = true;
    view.agent = agent;
    keep.add(view);
    return view;
  });
  for (const view of tabs) if (!keep.has(view)) dispose(view);
  tabs = tabs.filter((view) => keep.has(view));
  if (!keep.has(active)) active = null;
  modelNames = JSON.stringify(list(snapshot.models).map((item) => [item.slug, item.display_name]));
  applyNavigation();
  syncTabs();
  updateOverview();
  spawnDialog.sync(snapshot);
  renderBriefBanner();
  void checkOrphanWorktrees();
  if (active) { updateWindow(active); loadDetail(active); }
  syncClock();
  queueState();
}

function acceptSnapshot(data, complete = true) {
  const observedAt = Date.now();
  const previous = new Map(snapshot.active_runs.map((run) => [run.run_id, run]));
  const runs = data.active_runs.filter(keepRun).map((run) => {
    const local = newRuns.get(run.run_id);
    newRuns.delete(run.run_id);
    const observed = observeRun(run, previous.get(run.run_id), observedAt);
    return local ? { ...local, ...observed } : observed;
  });
  snapshot = { ...data, active_runs: [...runs, ...newRuns.values()] };
  loaded = true;
  completeSnapshot = complete;
  syncFailures = 0;
  connection.dataset.state = "synced";
  setText(connection, `已同步 ${formatTime(data.server_time || observedAt, true)}`);
  if (notice.dataset.source === "sync") tell(notice);
  reconcile();
}

function acceptRuns(updates) {
  const runs = new Map(snapshot.active_runs.map((run) => [run.run_id, run]));
  for (const update of updates) {
    if (!keepRun(update)) { runs.delete(update.run_id); continue; }
    const prior = runs.get(update.run_id);
    const run = observeRun({ ...prior, ...update }, prior);
    runs.set(update.run_id, run);
    if (newRuns.has(run.run_id)) newRuns.set(run.run_id, run);
  }
  snapshot.active_runs = [...runs.values()];
  version++;
  reconcile();
  schedule();
}

const running = () => views.some((view) => view.agent.status === "running");
function syncClock() {
  if (!document.hidden && running()) {
    clockTimer ??= setInterval(() => { overview.tick(); if (active) active.window.transcript.tick(active.agent.run); }, 1000);
  } else { clearInterval(clockTimer); clockTimer = undefined; }
}

function schedule() {
  clearTimeout(pollTimer);
  if (hasTools() && !document.hidden && !snapshotPending) pollTimer = setTimeout(() => void refreshSnapshot(), running() ? 1500 : 6000);
}

async function refreshSnapshot(afterCurrent = false) {
  if (!hasTools() || document.hidden) return;
  if (snapshotPending) { refreshAgain ||= afterCurrent; return; }
  clearTimeout(pollTimer);
  snapshotPending = true;
  refresh.disabled = true;
  const start = version;
  try {
    while (version === start && !document.hidden) {
      const data = readSnapshot(await callTool(snapshotTool, snapshotLimit === 100 ? {} : { limit: snapshotLimit }, 15000));
      if (!data) throw new Error("快照缺少运行列表或托管记录");
      if (start !== version) break;
      if (Math.max(data.subagents.length, data.active_runs.length) < snapshotLimit) { acceptSnapshot(data); break; }
      snapshotLimit *= 2;
    }
  } catch {
    if (version === start) {
      syncFailures++;
      if (!loaded || syncFailures >= 3) {
        connection.dataset.state = "waiting";
        setText(connection, loaded ? "等待同步…" : "正在同步…");
      }
      updateOverview();
    }
  } finally {
    snapshotPending = false;
    refresh.disabled = !hasTools();
    if (refreshAgain) { refreshAgain = false; void refreshSnapshot(); } else schedule();
  }
}

function feedback(view, text, tone) { tell(active === view && view.window ? view.window.feedback : notice, text, tone); }

async function perform(view, operation, work) {
  if (!connected || view.busy) return;
  view.busy = operation;
  feedback(view, "");
  updateOverview();
  updateWindow(view);
  try { await work(); } catch (error) { feedback(view, error.message, "error"); }
  finally { view.busy = null; updateOverview(); updateWindow(view); }
}

function cancelRun(view) {
  const run = view.agent.run;
  if (!hasTools() || run?.status !== "running") return;
  clearDeleteConfirmation();
  return perform(view, "cancel", async () => {
    const result = await callTool("codex_cancel", { run_id: run.run_id });
    acceptRuns([{ ...result, run_id: run.run_id }]);
    feedback(view, result.status === "cancelled" && result.resumable ? "已中止，断点已保留。" : statusLabels[result.status] || result.status, "success");
    void refreshSnapshot(true);
  });
}

function launched(result, fields) {
  if (!result.run_id) throw new Error("服务端未返回运行 ID");
  const run = { status: "running", started_at: new Date().toISOString(), ...fields, ...result };
  newRuns.set(run.run_id, run);
  acceptRuns([run]);
  return findView(run.run_id);
}

async function spawnAgent(args) {
  const result = await callTool("codex_spawn", args);
  const view = launched(result, { ...args, mode: "exec", prompt_text: args.prompt });
  view.sent = { runId: result.run_id, prompt: args.prompt };
  void refreshSnapshot(true);
  return () => select(view, true);
}

async function checkpoint(view, run) {
  const run_id = run.run_id;
  let result;
  try { result = await callTool("codex_cancel", { run_id }); }
  catch (error) {
    // A pushed terminal snapshot can beat the cancellation acknowledgement.
    const observed = view.agent.runs.find((item) => item.run_id === run_id);
    if (!observed || !["completed", "failed", "cancelled"].includes(observed.status)) throw error;
    result = observed;
  }
  if (result.status === "running" || !result.status) {
    const deadline = Date.now() + 18000;
    try {
      const wait = await callTool("codex_wait", { run_ids: [run_id], timeout_seconds: 5 }, 6500);
      result = wait.completed?.[run_id];
    } catch { result = null; }
    // A different MCP process can own the run. Its committed checkpoint is visible in snapshots.
    while ((!result || result.status === "running") && Date.now() < deadline) {
      await refreshSnapshot(true);
      result = view.agent.runs.find((item) => item.run_id === run_id);
      if (!result || result.status === "running") await new Promise((resolve) => setTimeout(resolve, 800));
    }
  }
  if (!result || !["completed", "cancelled", "failed", "recovery"].includes(result.status)) throw new Error("尚未确认当前轮结束，草稿已保留");
  acceptRuns([{ ...result, run_id }]);
  const id = result.subagent_id || view.agent.id;
  if (!id || (result.resumable === false && !(result.status === "completed" && view.agent.canResume))) throw new Error("当前轮没有可继续的断点，草稿已保留");
  return id;
}

function send(view, args) {
  const a = view.agent, w = view.window;
  const running = a.status === "running" && a.run;
  if (!hasTools() || a.ephemeral || (!running && !a.canResume) || !args.prompt) return;
  const { onDispatched, ...sendArgs } = args;
  return perform(view, running ? "stop-send" : "send", async () => {
    const id = running ? await checkpoint(view, running) : a.id;
    const result = await callTool("codex_send", { subagent_id: id, ...sendArgs, background: true });
    launched(result, { subagent_id: id, thread_id: view.agent.thread, mode: "resume", cwd: a.cwd,
      model: sendArgs.model, reasoning_effort: sendArgs.reasoning_effort, sandbox: sendArgs.sandbox, prompt_text: sendArgs.prompt });
    view.sent = { runId: result.run_id, prompt: sendArgs.prompt };
    w.composer.submitted(sendArgs.prompt);
    if (onDispatched) onDispatched(result);
    void refreshSnapshot(true);
  });
}

function clearDeleteConfirmation() {
  clearTimeout(deleteTimer);
  const pending = views.find((view) => view.confirmDelete);
  if (pending) pending.confirmDelete = false;
}

function cancelDelete() {
  clearDeleteConfirmation();
  updateOverview();
}

function deleteAgent(view) {
  const a = view.agent;
  if (!hasTools() || !a.entry || a.ephemeral || view.busy) return;
  const confirmed = view.confirmDelete;
  clearDeleteConfirmation();
  if (!confirmed) {
    view.confirmDelete = true;
    deleteTimer = setTimeout(cancelDelete, 5000);
    updateOverview();
    return;
  }
  return perform(view, "delete", async () => {
    await callTool("codex_delete_subagent", { subagent_id: a.id, delete_codex_session_on_disk: false });
    for (const run of view.agent.runs) { removedRuns.add(run.run_id); newRuns.delete(run.run_id); }
    snapshot.subagents = snapshot.subagents.filter((entry) => entry.subagent_id !== a.id);
    snapshot.active_runs = snapshot.active_runs.filter(keepRun);
    version++;
    closeTab(view);
    reconcile();
    tell(notice, `已删除 ${a.name} 的托管记录。`, "success");
    void refreshSnapshot(true);
  });
}

async function forkCrossModel(view) {
  const a = view.agent;
  if (!hasTools() || !a.canResume || view.busy) return;
  const targetModel = pickCrossFamilyModel(a.model || snapshot.config?.default_model || "", list(snapshot.models));
  return perform(view, "fork", async () => {
    const result = await callTool("codex_fork", {
      source_id: a.id,
      model: targetModel,
      sandbox: "read-only",
      name: `${a.name} · 异构对比`,
      prompt: "请基于当前上下文，从异构模型视角独立审视现有方案并给出对比改进建议（只读分析，不修改文件）。",
      contract: "worker_done",
      background: true,
    });
    const nextView = launched(result, {
      model: targetModel,
      sandbox: "read-only",
      cwd: a.cwd,
      mode: "fork",
      name: `${a.name} · 异构对比`,
    });
    feedback(view, `已用异构模型 ${targetModel} 分叉对比分支。`, "success");
    void refreshSnapshot(true);
    if (nextView) select(nextView, true);
  });
}

async function mergeWorktree(view) {
  const a = view.agent;
  if (!hasTools() || !a.id || view.busy) return;
  return perform(view, "merge", async () => {
    const res = await callTool("codex_ui_worktree_merge", { subagent_id: a.id }, 25000);
    feedback(view, res.summary || "Worktree 预检合并完成。", "success");
  });
}

let gcCheckedCwd = "";
async function checkOrphanWorktrees() {
  if (!gcWorktreesBtn || !hasTools()) return;
  const dir = snapshot.config?.default_cwd || views[0]?.agent.cwd || "";
  if (!dir || dir === gcCheckedCwd) return;
  gcCheckedCwd = dir;
  try {
    const res = await callTool("codex_ui_git_status", { cwd: dir }, 6000);
    const count = list(res?.orphan_worktrees).length;
    gcWorktreesBtn.hidden = count === 0;
    if (count > 0) setText(gcWorktreesBtn, `清理 Worktree (${count})`);
  } catch {
    gcWorktreesBtn.hidden = true;
  }
}

const DEFAULT_BRIEF_QUESTIONS = [
  { label: "分析当前方案风险", prompt: "请结合当前主对话的方案与项目真实代码，逐条指出最关键的设计风险、隐含假设和可能踩坑点（只读分析）。", contract: "worker_done" },
  { label: "对照代码查漏补缺", prompt: "请只读核对仓库现有实现，对照当前主对话讨论的方案列出遗漏的边界条件与更简洁的替代思路。", contract: "worker_done" },
  { label: "Grill Me 拷问此方案", prompt: "请先只读核实仓库相关代码，再针对当前主对话方案执行 Grill Me 深度拷问：每轮只提 1 个最关键的设计分叉并给推荐选项。", contract: "grill_me" },
];

function openBriefSpawn(questionText = "", contract = "worker_done") {
  const b = snapshot.conversation_brief;
  const contextHeader = b?.brief ? `【主对话当前方案与上下文】\n${b.brief}\n\n` : "";
  const taskBody = questionText || "请结合上述主对话方案，先只读核查项目代码再给出独立分析、风险清单与可执行建议。";
  spawnDialog.open(snapshot, b?.cwd || null, active?.agent.cwd || views[0]?.agent.cwd, {
    name: contract === "grill_me" ? "方案拷问" : "方案分析",
    sandbox: "read-only",
    contract,
    prompt: `${contextHeader}${taskBody}`,
  });
}

function renderBriefBanner() {
  if (!briefBanner) return;
  const b = snapshot.conversation_brief;
  if (!b?.brief || (dismissedBriefAt && dismissedBriefAt === b.updated_at)) {
    briefBanner.hidden = true;
    return;
  }
  const isNew = Boolean(b.updated_at && b.updated_at !== lastBriefAt);
  if (isNew) {
    lastBriefAt = b.updated_at;
    briefBanner.open = true;
  }
  briefBanner.hidden = false;
  const flat = String(b.brief).replace(/\s+/g, " ").trim();
  setText(briefPreview, flat.length > 52 ? `${flat.slice(0, 52)}…` : flat);
  setText(briefText, b.brief);

  const customQs = list(b.suggested_questions).filter(Boolean).map((q) => ({
    label: String(q).length > 22 ? `${String(q).slice(0, 22)}…` : String(q),
    prompt: String(q),
    contract: "",
  }));
  const items = customQs.length ? [...customQs, DEFAULT_BRIEF_QUESTIONS[2]] : DEFAULT_BRIEF_QUESTIONS;
  syncChildren(briefChips, items.map((item) => {
    const chip = button(item.label, () => {
      if (active?.window && active.agent.canResume && !active.agent.ephemeral) {
        active.window.composer.prepare({
          prompt: item.prompt,
          ...(item.contract ? { contract: item.contract } : {}),
        });
      } else {
        openBriefSpawn(item.prompt, item.contract || "worker_done");
      }
    }, "brief-chip");
    chip.title = item.prompt;
    return chip;
  }));
}

async function attachReplyToMainChat(view, text, btn) {
  if (!capabilities.updateModelContext) return;
  const clipped = String(text || "").trim().slice(0, 12000);
  if (!clipped) return;
  btn.disabled = true;
  try {
    const label = `Codex 分析 · ${view.agent.name || view.agent.id || "子代理"}`;
    await app.updateModelContext({
      content: [
        {
          type: "text",
          text: `【来自侧边栏 Codex 子代理（${view.agent.name || "Codex"}）的分析结论】\n\n${clipped}`,
          _meta: { "com.google.antigravity/ui": { label } },
        },
      ],
    });
    flash(view, "已附加到主对话输入框，下条消息发送时自动带上此分析。", "success");
  } catch (error) {
    flash(view, `附加到主对话失败 · ${error.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

async function sendReplyToMainChat(view, text, btn) {
  if (!capabilities.message) return;
  const clipped = String(text || "").trim().slice(0, 8000);
  if (!clipped) return;
  btn.disabled = true;
  try {
    const res = await app.sendMessage({
      role: "user",
      content: [
        {
          type: "text",
          text: `以下是侧边栏 Codex 子代理（${view.agent.name || "Codex"}）针对当前方案给出的分析结论，请结合它继续讨论或推进：\n\n${clipped}`,
        },
      ],
    });
    if (res?.isError) throw new Error("主对话暂未接收消息");
    flash(view, "已将分析结论发回主对话。", "success");
  } catch (error) {
    flash(view, `发回主对话失败 · ${error.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

if (briefSpawnBtn) {
  briefSpawnBtn.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    openBriefSpawn();
  });
}
if (briefDismissBtn) {
  briefDismissBtn.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    dismissedBriefAt = snapshot.conversation_brief?.updated_at || "dismissed";
    briefBanner.hidden = true;
  });
}

if (gcWorktreesBtn) {
  gcWorktreesBtn.addEventListener("click", async () => {
    if (!hasTools()) return;
    const dir = snapshot.config?.default_cwd || views[0]?.agent.cwd || "";
    gcWorktreesBtn.disabled = true;
    try {
      const res = await callTool("codex_ui_worktree_gc", dir ? { cwd: dir } : {}, 20000);
      const removed = list(res?.removed).length;
      const skipped = list(res?.skipped).length;
      tell(notice, removed ? `已清理 ${removed} 个过期/孤儿 Worktree${skipped ? `（跳过 ${skipped} 个）` : ""}。` : "没有需要清理的残留 Worktree。", "success");
      gcWorktreesBtn.hidden = true;
    } catch (error) {
      tell(notice, `清理 Worktree 失败 · ${error.message}`, "error");
    } finally {
      gcWorktreesBtn.disabled = false;
    }
  });
}

home.addEventListener("click", () => select(null, true));
refresh.addEventListener("click", () => { if (active?.window.error) { active.window.requested = null; loadDetail(active); } void refreshSnapshot(true); });
document.addEventListener("keydown", (event) => {
  if (event.isComposing || event.defaultPrevented) return;
  if (spawnDialog.dialog.open) {
    if (event.key === "Escape") { event.preventDefault(); spawnDialog.dialog.close(); }
    return;
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    if (!byId("overview").checkVisibility()) select(null);
    byId("project-search").focus(); byId("project-search").select();
  } else if (event.key === "Escape") {
    if (views.some((view) => view.confirmDelete)) { event.preventDefault(); cancelDelete(); }
    else if (active) { event.preventDefault(); select(null, true); }
  }
});
document.addEventListener("visibilitychange", () => {
  syncClock();
  if (document.hidden) clearTimeout(pollTimer);
  else { loadDetail(active); void refreshSnapshot(true); }
});

function applyContext(context) {
  if (context?.theme) applyDocumentTheme(context.theme);
  if (context?.styles?.variables) applyHostStyleVariables(context.styles.variables);
  const dimensions = context?.containerDimensions;
  if (dimensions) {
    const height = !Number.isFinite(dimensions.height) && Number.isFinite(dimensions.maxHeight) ? Math.min(800, dimensions.maxHeight) : 0;
    document.documentElement.style.setProperty("--inline-min-height", `${Math.max(0, height)}px`);
  }
}
app.ontoolinput = ({ arguments: args } = {}) => { monitorOptions(args, true); applyNavigation(); updateOverview(); };
app.ontoolresult = (result) => {
  const data = readPayload(result);
  const latest = readSnapshot(data);
  if (latest && !result.isError && latest.ok !== false) {
    version++;
    monitorOptions(latest);
    const limited = Math.max(latest.subagents.length, latest.active_runs.length) >= 100;
    if (!limited || !loaded || !hasTools()) acceptSnapshot(latest, !limited);
    if (limited) void refreshSnapshot(true);
    else schedule();
  } else {
    const updates = readRuns(data);
    if (updates.length) acceptRuns(updates);
    if (result.isError || data?.ok === false) tell(notice, data?.error || result.content?.[0]?.text || "宿主工具调用失败", "error");
  }
};
app.ontoolcancelled = ({ reason } = {}) => { tell(notice, reason || "宿主工具调用已取消"); schedule(); };
app.onhostcontextchanged = applyContext;

async function connect() {
  try {
    await app.connect();
    capabilities = app.getHostCapabilities() ?? {};
    applyContext(app.getHostContext());
    connected = true;
    if (hasTools()) void readState();
    refresh.hidden = !hasTools();
    refresh.disabled = !hasTools();
    if (!loaded) setText(connection, "已连接");
    reconcile();
    if (!loaded && hasTools()) {
      clearTimeout(pollTimer);
      pollTimer = setTimeout(() => { if (!loaded) void refreshSnapshot(); else schedule(); }, 150);
    } else {
      schedule();
    }
  } catch (error) {
    connection.dataset.state = "error";
    setText(connection, "连接失败");
    tell(notice, `无法连接 Antigravity · ${error.message}`, "error", "sync");
    updateOverview();
  }
}
void connect();
