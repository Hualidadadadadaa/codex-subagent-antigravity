import { renderAnnotatableDiff } from "./diff-annotator.mjs";
import { button, copyButton, element, setText, syncChildren } from "./dom.mjs";
import { codeBar, renderMarkdown } from "./markdown.mjs";
import { elapsed, list, modelLabel, sandboxLabel, statusLabels } from "./model.mjs";

const number = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const dateTime = new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
const tokenFields = [["input_tokens", "输入"], ["cached_input_tokens", "缓存"], ["output_tokens", "输出"], ["reasoning_output_tokens", "推理"]];

export function formatTime(value, short = false) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? (short ? clock : dateTime).format(date) : "";
}

export const formatElapsed = (value) => Number.isFinite(value) ? `${number.format(value)} s` : "";
export const stopwatch = (run) => formatElapsed(Math.floor(elapsed(run) ?? 0));

export function updateTags(container, agent, models) {
  const values = [[modelLabel(agent.model, models), agent.model], [agent.effort, agent.effort], [sandboxLabel(agent.sandbox), agent.sandbox]];
  const signature = JSON.stringify(values);
  if (container.dataset.tags === signature) return;
  container.dataset.tags = signature;
  container.replaceChildren(...values.filter(([label]) => label).map(([label, title]) => {
    const tag = element("span", "chip", label);
    tag.title = title;
    return tag;
  }));
}

export function statusBadge(status) {
  const badge = element("span", "status-badge");
  badge.dataset.status = status;
  badge.append(element("span", "status-dot"), statusLabels[status] || status);
  return badge;
}

function messages(value) {
  return (Array.isArray(value) ? value : [value]).map((item) =>
    typeof item === "string" ? item : item?.text || item?.message || item?.summary).filter(Boolean);
}

const PROMPT_COLLAPSE_CHARS = 320;
const PROMPT_COLLAPSE_LINES = 6;

function collapsePromptPreview(text) {
  const chars = Array.from(text);
  const lines = text.split(/\r?\n/);
  if (chars.length <= PROMPT_COLLAPSE_CHARS && lines.length <= PROMPT_COLLAPSE_LINES) return null;
  let preview = lines.slice(0, PROMPT_COLLAPSE_LINES).join("\n");
  const previewChars = Array.from(preview);
  if (previewChars.length > PROMPT_COLLAPSE_CHARS) preview = previewChars.slice(0, PROMPT_COLLAPSE_CHARS).join("");
  return { preview: preview.replace(/\s+$/, "") + "…", totalChars: chars.length };
}

function promptBubble(text, options) {
  const bubble = element("section", "user-message");
  bubble.setAttribute("aria-label", "用户消息");
  const edit = button("编辑再发", () => options.editPrompt(text), "edit-prompt");
  const collapsed = collapsePromptPreview(text);
  if (!collapsed) { bubble.append(renderMarkdown(text, options), edit); return bubble; }
  let content = renderMarkdown(collapsed.preview, options);
  let expanded = false;
  const expandLabel = `展开全部（${collapsed.totalChars} 字）`;
  const toggle = button(expandLabel, () => {
    expanded = !expanded;
    const next = renderMarkdown(expanded ? text : collapsed.preview, options);
    content.replaceWith(next);
    content = next;
    toggle.textContent = expanded ? "收起" : expandLabel;
    toggle.setAttribute("aria-expanded", String(expanded));
  }, "prompt-toggle");
  toggle.setAttribute("aria-expanded", "false");
  bubble.append(content, toggle, edit);
  return bubble;
}

function disclosure(label, key, className = "") {
  const node = element("details", `activity ${className}`.trim());
  node.dataset.step = key;
  const summary = element("summary");
  summary.append(element("span", "activity-chevron"), label);
  node.append(summary);
  return node;
}

function commandOutput(command) {
  return command.aggregated_output || command.output || command.output_preview ||
    [command.stdout || command.stdout_preview, command.stderr || command.stderr_preview].filter(Boolean).join("\n");
}

function commandBlock(command, occurrence, options) {
  const invocation = typeof command === "string" ? command : command.command || "命令未记录";
  const exit = command.exit_code;
  const failed = ["failed", "declined"].includes(command.status) || (exit != null && Number(exit) !== 0);
  const running = !failed && exit == null && ["running", "in_progress", "started"].includes(command.status);
  const done = !failed && !running && (Number.isFinite(exit) || command.status === "completed");
  const label = element("span", "cmd-line");
  const mark = element("span", "cmd-mark", failed ? "✗" : running ? "●" : done ? "✓" : "–");
  mark.dataset.status = failed ? "failed" : running ? "running" : done ? "completed" : "idle";
  mark.setAttribute("aria-label", statusLabels[mark.dataset.status]);
  const cmd = element("code", "cmd-label", `$ ${invocation}`);
  cmd.title = invocation;
  label.append(mark, cmd);
  if (exit != null) label.append(element("span", "exit-code", `exit ${exit}`));
  const block = disclosure(label, `command:${command.id ?? `${occurrence}:${invocation}`}`, "command");
  const output = commandOutput(command);
  const terminal = element("div", "terminal");
  const bar = codeBar("终端", output ? "复制输出" : "复制命令", output || invocation, options.wrap);
  terminal.append(bar, element("pre", "terminal-command", `$ ${invocation}`),
    element("pre", "terminal-output", output || (running ? "等待命令输出…" : "无输出记录")));
  block.append(terminal);
  return block;
}

const fileKinds = new Map([
  ["add", "create"], ["added", "create"], ["create", "create"], ["created", "create"],
  ["modify", "update"], ["modified", "update"], ["update", "update"], ["edit", "update"],
  ["delete", "delete"], ["deleted", "delete"], ["remove", "delete"],
]);

const changedFiles = (changes) => list(changes).flatMap((item) => item?.changes ?? item?.files ?? item).filter(Boolean);
const filePath = (file) => typeof file === "string" ? file : file.path || file.file_path || "";

function fileBlock(changes, options) {
  const files = changedFiles(changes);
  const block = disclosure(`文件变更 · ${files.length}`, "files");
  const rows = element("ul", "file-list");
  for (const file of files) {
    const row = element("li", "file-item");
    const head = element("div", "file-row-head");
    const kind = file.kind || file.type || "";
    row.dataset.kind = fileKinds.get(kind) || "other";
    const path = filePath(file);
    const basename = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\")) + 1;
    const link = button("", () => options.openFile(path, link), "file-path");
    link.title = "在编辑器中打开";
    link.disabled = !path;
    link.append(element("span", "file-directory", path.slice(0, basename)), element("strong", "", path.slice(basename)));
    head.append(element("span", "file-kind", ({ create: "新增", update: "修改", delete: "删除" })[row.dataset.kind] || "变更"), link);

    const diffHost = element("div", "file-diff-box");
    diffHost.hidden = true;
    const inlinePatch = typeof file === "object" ? (file.diff || file.patch || "") : "";
    if (path && (inlinePatch || options.loadFileDiff)) {
      let loaded = false;
      const diffBtn = button("Diff", async () => {
        if (!diffHost.hidden) {
          diffHost.hidden = true;
          diffBtn.setAttribute("aria-expanded", "false");
          return;
        }
        diffHost.hidden = false;
        diffBtn.setAttribute("aria-expanded", "true");
        if (loaded) return;
        if (inlinePatch) {
          loaded = true;
          diffHost.replaceChildren(renderAnnotatableDiff(inlinePatch, path, options.annotations));
          return;
        }
        diffBtn.disabled = true;
        diffHost.replaceChildren(element("p", "diff-empty", "正在加载 Diff…"));
        try {
          const res = await options.loadFileDiff(path);
          if (!res?.ok) throw new Error(res?.error || "读取 Diff 失败");
          loaded = true;
          if (res.diff) {
            diffHost.replaceChildren(renderAnnotatableDiff(res.diff, res.path || path, options.annotations));
          } else {
            diffHost.replaceChildren(element("p", "diff-empty", res.note || "暂无未提交文本差异。"));
          }
        } catch (error) {
          diffHost.replaceChildren(element("p", "notice error", error.message));
        } finally {
          diffBtn.disabled = false;
        }
      }, "file-diff-btn");
      diffBtn.setAttribute("aria-expanded", "false");
      diffBtn.title = "展开行级 Diff 并添加批注";
      head.append(diffBtn);
    }

    row.append(head, diffHost);
    rows.append(row);
  }
  block.append(rows);
  return block;
}

// Live events often update a single command. Leave unchanged sections in place and
// carry open command/output disclosures through replacements of the changed section.
function changingSection(host, build) {
  let last;
  return (data) => {
    const signature = JSON.stringify(data);
    if (signature === last) return false;
    last = signature;
    const open = new Set([...host.querySelectorAll("details[open]")].map((node) => node.dataset.step));
    if (!host.querySelector('[data-step="commands"]') && [...open].some((key) => key.startsWith("command:"))) open.add("commands");
    const focus = document.activeElement;
    const focusKey = host.contains(focus) && focus.tagName === "SUMMARY" ? focus.parentElement.dataset.step : null;
    host.replaceChildren(...(data.length ? build(data) : []));
    for (const node of host.querySelectorAll("details")) {
      node.open = open.has(node.dataset.step) || (open.size === 0 && node.dataset.defaultOpen === "true");
      if (focusKey === node.dataset.step) node.firstElementChild.focus({ preventScroll: true });
    }
    return true;
  };
}

function activities(options) {
  const root = element("div", "activities");
  const reasoning = element("div");
  const commands = element("div");
  const files = element("div");
  root.append(reasoning, commands, files);
  const updateReasoning = changingSection(reasoning, (lines) => {
    const block = disclosure("思考过程", "reasoning");
    const body = element("div", "thinking-text");
    body.append(renderMarkdown(lines.join("\n\n"), options));
    block.append(body);
    return [block];
  });
  const updateCommands = changingSection(commands, (items) => {
    const occurrences = new Map();
    const blocks = items.map((item) => {
      const invocation = item.command ?? item;
      const count = occurrences.get(invocation) ?? 0;
      occurrences.set(invocation, count + 1);
      return commandBlock(item, count, options);
    });
    if (blocks.length === 1) return blocks;
    const group = disclosure(`执行了 ${blocks.length} 条命令`, "commands", "command-group");
    const body = element("div", "command-items");
    body.append(...blocks);
    group.append(body);
    return [group];
  });
  const updateFiles = changingSection(files, (items) => [fileBlock(items, options)]);
  return { root, update(thoughts, cmds, edits) {
    return [updateReasoning(messages(thoughts)), updateCommands(list(cmds)), updateFiles(list(edits))].some(Boolean);
  } };
}

function microMeta(model, effort, duration, models) {
  const line = element("span", "assistant-meta");
  const name = element("span", "model-name", modelLabel(model, models));
  name.title = model || "";
  for (const item of [model && name, effort, formatElapsed(duration)].filter(Boolean)) {
    if (line.hasChildNodes()) line.append(" · ");
    line.append(item);
  }
  return line;
}

const handoffStatusLabels = {
  done: "已完成",
  needs_review: "待审查",
  needs_decision: "待拍板",
  blocked: "已阻塞",
  failed: "失败",
};

const severityLabels = {
  P0: "P0-阻断",
  P1: "P1-高优",
  P2: "P2-建议",
};

export function parseStructuredCard(text) {
  if (typeof text !== "string" || !text.trim()) return null;
  const trimmed = text.trim();
  const candidates = [trimmed];
  const fenced = trimmed.match(/```(?:json)?\s*(\{[\s\S]*?\})\s*```/i);
  if (fenced) candidates.push(fenced[1].trim());
  for (const raw of candidates) {
    if (!raw.startsWith("{")) continue;
    try {
      const data = JSON.parse(raw);
      if (!data || typeof data !== "object" || Array.isArray(data)) continue;
      if (data.contract === "worker_done" || (
        !data.contract && typeof data.summary === "string" && Array.isArray(data.review_findings)
        && ["done", "blocked", "needs_review", "needs_decision", "failed"].includes(data.status)
      )) {
        return { kind: "worker_done", data };
      }
      if (data.contract === "grill_me" || (
        !data.contract && ["interviewing", "aligned"].includes(data.phase) && Array.isArray(data.resolved_decisions)
      )) {
        return { kind: "grill_me", data };
      }
    } catch {
      // Fall through to standard Markdown rendering.
    }
  }
  return null;
}

function rawJsonDisclosure(rawText, options) {
  const details = disclosure("查看原始 JSON", "raw-json", "contract-raw");
  const pre = element("pre", "contract-json", rawText);
  details.append(codeBar("JSON", "复制 JSON", rawText, options.wrap), pre);
  return details;
}

function renderHandoffCard(data, rawText, options) {
  const card = element("section", "contract-card handoff-card");
  const head = element("header", "contract-head");
  const tag = element("span", "contract-tag", "worker_done");
  const statusKey = data.status || "done";
  const status = element("span", "contract-pill", handoffStatusLabels[statusKey] || statusKey);
  status.dataset.tone = statusKey === "done" ? "good" : statusKey === "needs_review" ? "info" : (statusKey === "blocked" || statusKey === "needs_decision") ? "amber" : "bad";
  head.append(tag, status);
  if (data.fallback_parsed) {
    const fb = element("span", "contract-pill", "降级解析");
    fb.dataset.tone = "amber";
    head.append(fb);
  }

  const findings = list(data.review_findings);
  const counts = { P0: 0, P1: 0, P2: 0 };
  for (const item of findings) {
    const sev = String(item?.severity || "P2").toUpperCase();
    counts[sev in counts ? sev : "P2"]++;
  }
  if (findings.length) {
    const sevBar = element("span", "severity-bar");
    for (const sev of ["P0", "P1", "P2"]) {
      if (!counts[sev]) continue;
      const chip = element("span", "severity-chip", `${sev} ${counts[sev]}`);
      chip.dataset.severity = sev;
      sevBar.append(chip);
    }
    head.append(sevBar);
  }
  card.append(head);

  if (data.summary) {
    const summary = element("div", "contract-section");
    summary.append(renderMarkdown(String(data.summary), options));
    card.append(summary);
  }

  const files = list(data.changed_files).filter(Boolean);
  if (files.length) {
    const sec = element("div", "contract-section");
    sec.append(element("h4", "contract-subtitle", `变更文件（${files.length}）`));
    const chips = element("div", "contract-files");
    for (const path of files) {
      const link = button(String(path), () => options.openFile(String(path), link), "contract-file-chip");
      link.title = "在编辑器中打开";
      chips.append(link);
    }
    sec.append(chips);
    card.append(sec);
  }

  const tests = list(data.tests_run);
  if (tests.length) {
    const sec = element("div", "contract-section");
    sec.append(element("h4", "contract-subtitle", `测试验证（${tests.length}）`));
    const ul = element("ul", "contract-list");
    for (const item of tests) {
      const li = element("li", "contract-test-row");
      const mark = element("span", "contract-test-mark", item.passed ? "✓" : "✗");
      mark.dataset.passed = String(Boolean(item.passed));
      li.append(mark, element("code", "", String(item.command || "")));
      if (item.note) li.append(element("span", "contract-note", `— ${item.note}`));
      ul.append(li);
    }
    sec.append(ul);
    card.append(sec);
  }

  const risks = list(data.risks).filter(Boolean);
  if (risks.length) {
    const sec = element("div", "contract-section");
    sec.append(element("h4", "contract-subtitle", "风险与注意事项"));
    const ul = element("ul", "contract-list");
    for (const risk of risks) ul.append(element("li", "", String(risk)));
    sec.append(ul);
    card.append(sec);
  }

  if (findings.length) {
    const sec = element("div", "contract-section");
    sec.append(element("h4", "contract-subtitle", `审查发现（${findings.length}）`));
    const ul = element("ul", "findings-list");
    for (const item of findings) {
      const sev = String(item?.severity || "P2").toUpperCase();
      const li = element("li", "finding-item");
      li.dataset.severity = sev;
      const top = element("div", "finding-top");
      const badge = element("span", "severity-chip", severityLabels[sev] || sev);
      badge.dataset.severity = sev;
      top.append(badge);
      if (item.location) top.append(element("code", "finding-loc", String(item.location)));
      li.append(top);
      if (item.issue) li.append(element("p", "finding-issue", String(item.issue)));
      if (item.suggestion) li.append(element("p", "finding-suggestion", `建议：${item.suggestion}`));
      ul.append(li);
    }
    sec.append(ul);
    card.append(sec);
  }

  const decisionOptions = list(data.decision_options);
  if ((statusKey === "needs_decision" || data.decision_question || decisionOptions.length) && (data.decision_question || decisionOptions.length)) {
    const qBox = element("div", "grill-question");
    qBox.append(element("h4", "contract-subtitle", "决策门 · 待拍板"), renderMarkdown(String(data.decision_question || "请选择下一步方案："), options));
    card.append(qBox);
    if (decisionOptions.length) {
      const listWrap = element("div", "grill-options");
      for (const opt of decisionOptions) {
        const choice = element("button", "grill-option");
        choice.type = "button";
        choice.dataset.recommended = String(Boolean(opt.recommended));
        const top = element("div", "grill-option-top");
        top.append(element("span", "grill-option-id", String(opt.id || "")), element("strong", "grill-option-label", String(opt.label || "")));
        if (opt.recommended) top.append(element("span", "grill-rec", "推荐"));
        choice.append(top);
        if (opt.tradeoff) choice.append(element("span", "grill-tradeoff", String(opt.tradeoff)));
        choice.addEventListener("click", () => {
          if (!options.prepareReply) return;
          options.prepareReply({
            prompt: `我选择方案【${opt.id || ""}${opt.id ? ": " : ""}${opt.label || ""}】，请继续执行并按 worker_done 契约汇报结果。`,
            contract: "worker_done",
          });
        });
        listWrap.append(choice);
      }
      card.append(listWrap);
    }
  }

  const actionable = findings.filter((item) => ["P0", "P1"].includes(String(item?.severity || "").toUpperCase()));
  if (actionable.length && options.prepareReply) {
    const actions = element("div", "contract-actions");
    const fixBtn = button(`注入 ${actionable.length} 条 P0/P1 定点修复`, () => {
      const lines = actionable.map((item, idx) =>
        `${idx + 1}. [${String(item.severity).toUpperCase()}] ${item.location ? `${item.location}：` : ""}${item.issue}${item.suggestion ? `（建议：${item.suggestion}）` : ""}`
      );
      options.prepareReply({
        prompt: `请按以下审查问题定点修复，完成后重新运行测试并按 worker_done 契约汇报：\n${lines.join("\n")}`,
        sandbox: "workspace-write",
        contract: "worker_done",
      });
    }, "contract-action-btn");
    actions.append(fixBtn);
    card.append(actions);
  }

  card.append(rawJsonDisclosure(rawText, options));
  return card;
}

function renderGrillCard(data, rawText, options) {
  const card = element("section", "contract-card grill-card");
  const head = element("header", "contract-head");
  const tag = element("span", "contract-tag grill-tag", "Grill Me · 需求拷问");
  const aligned = data.phase === "aligned";
  const phase = element("span", "contract-pill", aligned ? "方案已对齐" : "追问对齐中");
  phase.dataset.tone = aligned ? "good" : "amber";
  head.append(tag, phase);
  if (data.topic) head.append(element("span", "contract-topic", String(data.topic)));
  card.append(head);

  const facts = list(data.verified_facts).filter(Boolean);
  if (facts.length) {
    const details = disclosure(`已从代码核实的事实（${facts.length}）`, "grill-facts");
    const ul = element("ul", "contract-list");
    for (const fact of facts) ul.append(element("li", "", String(fact)));
    details.append(ul);
    card.append(details);
  }

  const decisions = list(data.resolved_decisions);
  if (decisions.length) {
    const sec = element("div", "contract-section");
    sec.append(element("h4", "contract-subtitle", `已锁定决策（${decisions.length}）`));
    const ul = element("ul", "contract-list");
    for (const item of decisions) {
      const li = element("li", "");
      li.append(element("strong", "", `${item.decision || "决策"}：`), String(item.choice || ""));
      if (item.rationale) li.append(element("span", "contract-note", `（${item.rationale}）`));
      ul.append(li);
    }
    sec.append(ul);
    card.append(sec);
  }

  if (!aligned && data.question) {
    const qBox = element("div", "grill-question");
    qBox.append(element("h4", "contract-subtitle", "当前待拍板问题"), renderMarkdown(String(data.question), options));
    card.append(qBox);
  }

  const opts = list(data.options);
  if (!aligned && opts.length) {
    const listWrap = element("div", "grill-options");
    for (const opt of opts) {
      const choice = element("button", "grill-option");
      choice.type = "button";
      choice.dataset.recommended = String(Boolean(opt.recommended));
      const top = element("div", "grill-option-top");
      top.append(element("span", "grill-option-id", String(opt.id || "")), element("strong", "grill-option-label", String(opt.label || "")));
      if (opt.recommended) top.append(element("span", "grill-rec", "推荐"));
      choice.append(top);
      if (opt.tradeoff) choice.append(element("span", "grill-tradeoff", String(opt.tradeoff)));
      choice.addEventListener("click", () => {
        if (!options.prepareReply) return;
        options.prepareReply({
          prompt: `我选择【${opt.id || ""}${opt.id ? ": " : ""}${opt.label || ""}】，请锁定该决策并继续下一个关键问题（若已无关键分叉请输出 aligned 落地方案）。`,
          contract: "grill_me",
        });
      });
      listWrap.append(choice);
    }
    card.append(listWrap);
  }

  if (aligned && data.decision_spec) {
    const spec = element("div", "contract-section grill-spec");
    spec.append(element("h4", "contract-subtitle", "最终对齐落地方案（Decision Spec）"), renderMarkdown(String(data.decision_spec), options));
    card.append(spec);
    if (options.prepareReply) {
      const actions = element("div", "contract-actions");
      const goBtn = button("按此方案开始实施（切 workspace-write + worker_done）", () => {
        options.prepareReply({
          prompt: "已确认上述对齐方案（Decision Spec）。请严格按方案落盘实现、运行相关测试，并按 worker_done 契约汇报结果。",
          sandbox: "workspace-write",
          contract: "worker_done",
        });
      }, "contract-action-btn primary");
      actions.append(goBtn);
      card.append(actions);
    }
  }

  card.append(rawJsonDisclosure(rawText, options));
  return card;
}

function isStubContractCard(parsed) {
  if (!parsed || typeof parsed.data !== "object") return false;
  if (parsed.kind === "grill_me") {
    const d = parsed.data;
    const hasQ = Boolean(String(d.question || "").trim());
    const hasOpts = Array.isArray(d.options) && d.options.length > 0;
    const hasSpec = Boolean(String(d.decision_spec || "").trim());
    return d.phase !== "aligned" && !hasQ && !hasOpts && !hasSpec;
  }
  return false;
}

function renderStubProgressChip(data) {
  const chip = element("div", "contract-stub-progress");
  chip.append(
    element("span", "contract-stub-dot", "●"),
    element("span", "", String(data?.topic || "正在核实上下文与代码事实…")),
  );
  return chip;
}

function renderStructuredReply(text, options) {
  const parsed = parseStructuredCard(text);
  if (!parsed) return null;
  if (isStubContractCard(parsed)) return renderStubProgressChip(parsed.data);
  if (parsed.kind === "worker_done") return renderHandoffCard(parsed.data, text, options);
  return renderGrillCard(parsed.data, text, options);
}

function renderMessageContent(text, options) {
  return renderStructuredReply(text, options) || renderMarkdown(text, options);
}

function parentContextCard(text) {
  const details = disclosure("主对话交接背景", "parent-context", "parent-context-card");
  details.dataset.defaultOpen = "true";
  details.open = true;
  details.append(element("p", "parent-context-body", String(text).trim()));
  return details;
}

function turnElement(turn, ordinal, models, options) {
  const node = element("article", "turn");
  node.dataset.ordinal = ordinal;
  node.setAttribute("aria-label", `第 ${ordinal} 轮`);
  if (turn.parent_context) node.append(parentContextCard(turn.parent_context));
  const prompt = turn.prompt_text || turn.prompt_preview;
  if (prompt) node.append(promptBubble(prompt, options));
  const reply = element("section", "assistant-message");
  const header = element("header", "assistant-head");
  const when = element("span", "turn-number", `第 ${ordinal} 轮`);
  when.title = formatTime(turn.timestamp ?? turn.finished_at);
  header.append(element("strong", "assistant-name", "Codex"), microMeta(turn.model, turn.reasoning_effort, turn.duration_seconds ?? elapsed(turn), models));
  const state = turn.status || (turn.ok === true ? "completed" : turn.ok === false ? "failed" : "");
  if (state) header.append(statusBadge(state));
  header.append(when);
  const steps = activities(options);
  steps.update(turn.reasoning, turn.commands_run, turn.file_changes);
  reply.append(header, steps.root);
  const switches = list(turn.model_switches);
  if (switches.length) {
    const trace = switches.map((sw) => `${sw.from || "默认"} → ${sw.to}（${sw.reason || "自动切换"}）`).join(" ; ");
    reply.append(element("p", "notice warning", `自动换模型轨迹（${switches.length} 次）：${trace}`));
  }
  const route = turn.magpie_route;
  if (route && (route.trace || route.served || route.model)) {
    const routeLine = element("div", "route-trace-bar");
    routeLine.append(
      element("span", "route-trace-label", "Magpie 路由"),
      element("code", "route-trace-val", route.trace || route.model || route.served),
    );
    reply.append(routeLine);
  }
  for (const line of messages(turn.intermediate_messages)) {
    const comment = element("div", "intermediate");
    comment.append(renderMessageContent(line, options));
    reply.append(comment);
  }
  const footer = element("footer", "reply-foot");
  if (turn.final_message) {
    reply.append(renderMessageContent(turn.final_message, options));
    footer.append(copyButton("复制回复", turn.final_message));
    if (options.attachToChat) {
      const attachBtn = button("附给主对话", () => void options.attachToChat(turn.final_message, attachBtn), "copy-button chat-bridge-btn");
      attachBtn.title = "将本轮分析结论附加为 Antigravity 主对话下一条消息的上下文 Pill";
      footer.append(attachBtn);
    }
    if (options.sendToChat) {
      const sendBtn = button("发回主对话", () => void options.sendToChat(turn.final_message, sendBtn), "copy-button chat-bridge-btn primary");
      sendBtn.title = "直接把本轮分析结论发送回当前 Antigravity 主对话继续讨论";
      footer.append(sendBtn);
    }
  }
  const tokens = element("span", "tokens");
  for (const [key, label] of tokenFields) {
    if (Number.isFinite(turn.usage?.[key])) tokens.append(element("span", "", `${label} ${number.format(turn.usage[key])}`));
  }
  if (tokens.childElementCount) { tokens.prepend(element("span", "token-label", "Tokens")); footer.append(tokens); }
  if (footer.childElementCount) reply.append(footer);

  const diag = turn.upstream_diagnostics;
  const rawWarnings = messages(turn.warnings).filter(
    (line) => !(/unrecognized configuration setting/i.test(line) && /is ignoring/i.test(line)),
  );
  const reconnectWarnings = rawWarnings.filter((line) => /reconnecting\.\.\./i.test(line));
  const otherWarnings = rawWarnings.filter((line) => !/reconnecting\.\.\./i.test(line));

  if (turn.ok === true && reconnectWarnings.length) {
    const hit = route?.model || route?.served || "";
    const summaryText = `已自动重连 ${reconnectWarnings.length} 次后成功${hit ? ` · 命中 ${hit}` : ""}`;
    const details = disclosure(summaryText, "reconnect", "reconnect-disclosure");
    if (diag?.primary_hint) {
      details.append(element("p", "diag-hint", `诊断建议：${diag.primary_hint}`));
    }
    for (const line of reconnectWarnings) {
      details.append(element("p", "notice warning", `警告 · ${line}`));
    }
    reply.append(details);
  } else {
    for (const line of reconnectWarnings) {
      reply.append(element("p", "notice warning", `警告 · ${line}`));
    }
  }
  for (const line of otherWarnings) {
    reply.append(element("p", "notice warning", `警告 · ${line}`));
  }
  for (const line of messages(turn.errors)) {
    reply.append(element("p", "notice error", `错误 · ${line}`));
  }
  if (turn.ok !== true && diag?.primary_hint) {
    reply.append(element("p", "diag-hint", `诊断建议：${diag.primary_hint}`));
  }
  node.append(reply);
  return node;
}

function liveTurn(options) {
  const root = element("article", "turn live-turn");
  const prompt = element("div", "live-prompt");
  const card = element("section", "working");
  const head = element("header", "working-head");
  head.dataset.status = "running";
  const timer = element("time", "stopwatch");
  const event = element("code", "event-type");
  head.append(element("span", "status-dot"), element("strong", "", "正在工作"), timer, event);
  const steps = activities(options);
  const updates = element("div", "live-messages");
  card.append(head, steps.root, updates);
  root.append(prompt, card);
  const setPrompt = changingSection(prompt, ([ctx, text]) => [
    ...(ctx ? [parentContextCard(ctx)] : []),
    ...(text ? [promptBubble(text, options)] : []),
  ]);
  let previous = [];
  return { root, timer, update(run, sentPrompt = "") {
    const progress = run.progress ?? {};
    const ctxText = run.parent_context || "";
    const bodyText = run.prompt_text || sentPrompt || run.prompt_preview || "";
    const promptChanged = setPrompt(ctxText || bodyText ? [ctxText, bodyText] : []);
    setText(timer, stopwatch(run));
    const eventType = progress.last_event_type || run.last_event_type || "";
    setText(event, eventType);
    event.hidden = !eventType;
    const stepsChanged = steps.update(progress.live_reasoning ?? run.live_reasoning ?? run.reasoning,
      progress.recent_commands ?? run.recent_commands ?? run.commands_run,
      progress.recent_file_changes ?? run.recent_file_changes ?? run.file_changes);
    const lines = messages(progress.live_messages ?? run.live_messages);
    if (!lines.length) lines.push(...messages(progress.last_message_preview || run.final_message));
    const next = lines.map((text, index) => previous[index]?.text === text ? previous[index] : { text, node: renderMessageContent(text, options) });
    const changed = promptChanged || stepsChanged || next.length !== previous.length || next.some((item, i) => item !== previous[i]);
    syncChildren(updates, next.map((item) => item.node));
    previous = next;
    return changed;
  } };
}

export function createTranscript(options) {
  const root = element("div", "transcript");
  const history = element("div", "history");
  root.append(history);
  let previous = new Map();
  let live;
  let runId;
  return {
    root,
    history(subagent, models) {
      const turns = list(subagent?.turns);
      const first = subagent?.oldest_turn_ordinal ?? Math.max(1, (subagent?.turn_count ?? 0) - turns.length + 1);
      const next = new Map();
      turns.forEach((turn, index) => {
        const ordinal = first + index;
        const signature = JSON.stringify([turn, modelLabel(turn.model, models)]);
        const cached = previous.get(ordinal);
        next.set(ordinal, cached?.signature === signature ? cached : { signature, node: turnElement(turn, ordinal, models, options) });
      });
      syncChildren(history, [...next.values()].map((item) => item.node));
      const changed = next.size !== previous.size || [...next].some(([key, item]) => previous.get(key) !== item);
      previous = next;
      return changed;
    },
    live(run, state) {
      const changed = runId !== run?.run_id;
      if (changed) {
        live?.root.remove();
        runId = run?.run_id;
        live = run ? liveTurn(options) : null;
        if (live) root.append(live.root);
      }
      return (run && live.update(run, state)) || changed;
    },
    tick(run) { if (live && run) setText(live.timer, stopwatch(run)); },
  };
}

export function transcriptText(history, live, sentPrompt) {
  const turns = [...list(history?.turns)];
  if (live) {
    const p = live.progress ?? {};
    turns.push({ ...live, prompt_text: live.prompt_text || sentPrompt || live.prompt_preview,
      reasoning: p.live_reasoning ?? live.reasoning, commands_run: p.recent_commands ?? live.commands_run,
      file_changes: p.recent_file_changes ?? live.file_changes, intermediate_messages: p.live_messages ?? live.intermediate_messages ?? p.last_message_preview });
  }
  return turns.map((turn, i) => {
    const sections = [`第 ${(history?.oldest_turn_ordinal ?? 1) + i} 轮`];
    const append = (label, text) => { if (text) sections.push(`${label}\n${text}`); };
    append("用户", turn.prompt_text || turn.prompt_preview);
    append("思考过程", messages(turn.reasoning).join("\n"));
    for (const cmd of list(turn.commands_run)) append("终端", [`$ ${cmd.command ?? cmd}`, commandOutput(cmd)].filter(Boolean).join("\n"));
    append("文件变更", changedFiles(turn.file_changes).map((file) => [file.kind || file.type, filePath(file)].filter(Boolean).join(" ")).join("\n"));
    append("Codex", [...messages(turn.intermediate_messages), turn.final_message].filter(Boolean).join("\n\n"));
    append("警告", messages(turn.warnings).join("\n"));
    append("错误", messages(turn.errors).join("\n"));
    return sections.join("\n\n");
  }).join("\n\n────────\n\n");
}
