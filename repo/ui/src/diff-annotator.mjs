import { button, element, setText } from "./dom.mjs";

const HUNK_RE = /^@@\s+-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@/;

export function parseUnifiedDiff(diffText, fallbackFile = "") {
  const lines = String(diffText ?? "").replace(/\r\n/g, "\n").split("\n");
  if (lines.length && lines.at(-1) === "") lines.pop();
  const rows = [];
  let currentFile = fallbackFile || "diff";
  let oldLine = 0;
  let newLine = 0;
  let inHunk = false;

  for (const raw of lines) {
    if (raw.startsWith("diff --git ")) {
      const m = raw.match(/ b\/(.+)$/);
      if (m) currentFile = m[1].trim();
      inHunk = false;
      rows.push({ kind: "meta", file: currentFile, line: null, text: raw });
      continue;
    }
    if (raw.startsWith("+++ ")) {
      const path = raw.slice(4).trim().replace(/^b\//, "");
      if (path && path !== "/dev/null") currentFile = path;
      rows.push({ kind: "meta", file: currentFile, line: null, text: raw });
      continue;
    }
    if (raw.startsWith("--- ") || raw.startsWith("index ") || raw.startsWith("new file") || raw.startsWith("deleted file")) {
      rows.push({ kind: "meta", file: currentFile, line: null, text: raw });
      continue;
    }
    const hunk = raw.match(HUNK_RE);
    if (hunk) {
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[2]);
      inHunk = true;
      rows.push({ kind: "hunk", file: currentFile, line: null, text: raw });
      continue;
    }
    if (raw.startsWith("+")) {
      const lineNo = inHunk ? newLine++ : (rows.length + 1);
      rows.push({ kind: "add", file: currentFile, line: lineNo, text: raw });
    } else if (raw.startsWith("-")) {
      const lineNo = inHunk ? oldLine++ : (rows.length + 1);
      rows.push({ kind: "del", file: currentFile, line: lineNo, text: raw });
    } else {
      const lineNo = inHunk ? newLine++ : (rows.length + 1);
      if (inHunk) oldLine++;
      rows.push({ kind: "ctx", file: currentFile, line: lineNo, text: raw });
    }
  }
  return rows;
}

export function formatAnnotationsPrompt(items) {
  const lines = items.map((item, idx) =>
    `${idx + 1}. ${item.file}:${item.line} -> ${item.comment}`
  );
  return `请根据以下行级 Diff 批注定点修复对应代码，完成后运行相关验证并按 worker_done 契约汇报：\n${lines.join("\n")}`;
}

export function createAnnotationStore(onSendFix) {
  const items = new Map();
  const listeners = new Set();
  let sending = false;

  const keyOf = (file, line) => `${file}:${line}`;
  const notify = () => { for (const fn of listeners) fn(); };

  const bar = element("div", "diff-review-bar");
  bar.hidden = true;
  const sendBtn = button("", () => void submit(), "diff-send-btn");
  const clearBtn = button("清空", () => clear(), "diff-clear-btn");
  bar.append(sendBtn, clearBtn);

  function syncBar() {
    const count = items.size;
    bar.hidden = count === 0;
    sendBtn.disabled = sending || count === 0;
    clearBtn.disabled = sending || count === 0;
    setText(sendBtn, sending ? "发送修复中…" : `已批注 ${count} 处 · 一键发回修复`);
  }

  function clear() {
    if (!items.size) return;
    items.clear();
    syncBar();
    notify();
  }

  async function submit() {
    if (sending || !items.size || !onSendFix) return;
    const listItems = [...items.values()];
    sending = true;
    syncBar();
    try {
      const ok = await onSendFix(formatAnnotationsPrompt(listItems));
      if (ok !== false) {
        items.clear();
        notify();
      }
    } finally {
      sending = false;
      syncBar();
    }
  }

  return {
    bar,
    get size() { return items.size; },
    list() { return [...items.values()]; },
    get(file, line) { return items.get(keyOf(file, line)) || null; },
    upsert(file, line, comment, codePreview = "") {
      const clean = String(comment ?? "").trim();
      const key = keyOf(file, line);
      if (!clean) {
        items.delete(key);
      } else {
        items.set(key, { key, file, line, comment: clean, codePreview });
      }
      syncBar();
      notify();
    },
    remove(file, line) {
      if (items.delete(keyOf(file, line))) {
        syncBar();
        notify();
      }
    },
    clear,
    subscribe(fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
  };
}

export function renderAnnotatableDiff(diffText, fallbackFile, store) {
  const container = element("div", "diff-view");
  const rows = parseUnifiedDiff(diffText, fallbackFile);
  if (!rows.length) {
    container.append(element("p", "diff-empty", "无可展示的文本 Diff。"));
    return container;
  }

  const slotRegistry = [];

  for (const row of rows) {
    const lineWrap = element("div", `diff-line diff-kind-${row.kind}`);
    const gutter = element("div", "diff-gutter");

    if (row.line != null && store) {
      const numBtn = button(String(row.line), () => openEditor(row, slot), "diff-line-num");
      numBtn.title = `批注 ${row.file}:${row.line}`;
      const addBtn = button("+", () => openEditor(row, slot), "diff-add-note");
      addBtn.title = `添加行级批注 (${row.file}:${row.line})`;
      addBtn.setAttribute("aria-label", `批注第 ${row.line} 行`);
      gutter.append(numBtn, addBtn);
    } else {
      gutter.append(element("span", "diff-line-num", row.line != null ? String(row.line) : ""));
    }

    const code = element("code", "diff-line-code", row.text || " ");
    lineWrap.append(gutter, code);
    container.append(lineWrap);

    const slot = element("div", "diff-note-slot");
    slot.hidden = true;
    container.append(slot);
    if (row.line != null && store) {
      slotRegistry.push({ row, slot, lineWrap });
    }
  }

  function renderSlot(row, slot, lineWrap) {
    if (slot.dataset.editing === "true") return;
    const existing = store.get(row.file, row.line);
    lineWrap.dataset.annotated = String(Boolean(existing));
    if (!existing) {
      slot.hidden = true;
      slot.replaceChildren();
      return;
    }
    slot.hidden = false;
    const card = element("div", "diff-note-card");
    const loc = element("span", "diff-note-loc", `${existing.file}:${existing.line}`);
    const body = element("p", "diff-note-text", existing.comment);
    const actions = element("div", "diff-note-actions");
    const editBtn = button("编辑", () => openEditor(row, slot, existing.comment), "diff-note-btn");
    const delBtn = button("删除", () => store.remove(row.file, row.line), "diff-note-btn danger");
    actions.append(editBtn, delBtn);
    const head = element("div", "diff-note-head");
    head.append(loc, actions);
    card.append(head, body);
    slot.replaceChildren(card);
  }

  function openEditor(row, slot, initialText = "") {
    const existing = store.get(row.file, row.line);
    const current = initialText || existing?.comment || "";
    slot.dataset.editing = "true";
    slot.hidden = false;
    const box = element("div", "diff-note-editor");
    const label = element("div", "diff-note-loc", `批注 ${row.file}:${row.line}`);
    const input = element("textarea", "diff-note-input");
    input.rows = 2;
    input.placeholder = "输入修改意见（Ctrl/⌘ + Enter 保存，Esc 取消）…";
    input.value = current;
    const actions = element("div", "diff-note-actions");
    const save = () => {
      const text = input.value.trim();
      delete slot.dataset.editing;
      if (text) store.upsert(row.file, row.line, text, row.text);
      else store.remove(row.file, row.line);
      syncAll();
    };
    const cancel = () => {
      delete slot.dataset.editing;
      syncAll();
    };
    const saveBtn = button("保存批注", save, "diff-note-btn primary");
    const cancelBtn = button("取消", cancel, "diff-note-btn");
    actions.append(cancelBtn, saveBtn);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); cancel(); }
      else if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) { event.preventDefault(); save(); }
    });
    box.append(label, input, actions);
    slot.replaceChildren(box);
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  function syncAll() {
    for (const entry of slotRegistry) renderSlot(entry.row, entry.slot, entry.lineWrap);
  }

  if (store) {
    store.subscribe(syncAll);
    syncAll();
  }
  return container;
}
