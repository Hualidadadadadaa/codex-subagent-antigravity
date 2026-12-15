import { element } from "./dom.mjs";

export const CLI_DEFAULT = "__cli_default__";
const RECENT_KEY = "codex_recent_models";
const MAX_RECENT = 3;

const GROUP_RULES = [
  { name: "Magpie 路由组", test: (id) => id.startsWith("auto/") || id.startsWith("group/") },
  { name: "GPT 系列", test: (id) => /(gpt|o[134]-)/i.test(id) },
  { name: "Claude 系列", test: (id) => /claude/i.test(id) },
  { name: "Gemini / 其他", test: () => true },
];

let memoryRecent = [];

function readRecent() {
  try {
    const raw = localStorage.getItem(RECENT_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    if (Array.isArray(parsed)) {
      memoryRecent = parsed.filter((id) => typeof id === "string" && id && id !== CLI_DEFAULT).slice(0, MAX_RECENT);
    }
  } catch {
    // Opaque host origins may disallow localStorage.
  }
  return memoryRecent;
}

export function recordRecentModel(slug) {
  const id = String(slug ?? "").trim();
  if (!id || id === CLI_DEFAULT) return;
  const next = [id, ...readRecent().filter((item) => item !== id)].slice(0, MAX_RECENT);
  memoryRecent = next;
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(next));
  } catch {
    // Keep in-memory fallback when localStorage is unavailable.
  }
}

function normalizeModel(item) {
  if (typeof item === "string") return { slug: item, label: item, quota: null };
  const slug = String(item?.slug ?? "").trim();
  const quota = item?.quota && typeof item.quota === "object" ? item.quota : null;
  return { slug, label: String(item?.display_name || slug), quota };
}

function quotaSortRank(quota) {
  const s = quota?.status;
  if (s === "exhausted") return 2;
  if (s === "low") return 1;
  return 0;
}

export function groupModels(models, query = "", recent = readRecent()) {
  const q = String(query ?? "").trim().toLowerCase();
  const normalized = [];
  const seen = new Set();
  for (const raw of models || []) {
    const item = normalizeModel(raw);
    if (!item.slug || seen.has(item.slug)) continue;
    seen.add(item.slug);
    normalized.push(item);
  }

  const groups = [];
  if (!q && recent.length) {
    const bySlug = new Map(normalized.map((item) => [item.slug, item]));
    const recentItems = recent.map((slug) => bySlug.get(slug) || { slug, label: slug });
    if (recentItems.length) groups.push(["最近使用", recentItems]);
  }

  const buckets = new Map(GROUP_RULES.map((rule) => [rule.name, []]));
  for (const item of normalized) {
    const rule = GROUP_RULES.find((entry) => entry.test(item.slug));
    const haystack = `${item.slug} ${item.label} ${rule.name}`.toLowerCase();
    if (!q || haystack.includes(q)) buckets.get(rule.name).push(item);
  }

  for (const [name, items] of buckets) {
    if (items.length) {
      items.sort((a, b) => quotaSortRank(a.quota) - quotaSortRank(b.quota));
      groups.push([name, items]);
    }
  }
  return groups;
}

export function createModelPicker(container, { models = [], value = CLI_DEFAULT, placement = "down", onChange } = {}) {
  const wrapper = element("div", "mp-wrapper");
  wrapper.dataset.placement = placement;

  const trigger = element("button", "mp-trigger");
  trigger.type = "button";
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");
  trigger.setAttribute("aria-label", "模型");

  const triggerText = element("span", "mp-trigger-text");
  const triggerCaret = element("span", "mp-caret");
  triggerCaret.setAttribute("aria-hidden", "true");
  trigger.append(triggerText, triggerCaret);

  const dropdown = element("div", "mp-dropdown");
  dropdown.hidden = true;

  const search = element("input", "mp-search");
  search.type = "search";
  search.placeholder = "搜索模型 ID 或分组…";
  search.autocomplete = "off";
  search.spellcheck = false;
  search.setAttribute("aria-label", "搜索模型");

  const listBox = element("div", "mp-list");
  listBox.setAttribute("role", "listbox");

  dropdown.append(search, listBox);
  wrapper.append(trigger, dropdown);
  if (container) container.append(wrapper);

  let catalog = [];
  let currentValue = value;
  let activeSlug = "";
  let extraSlugs = [];
  let isOpen = false;
  let flatItems = [];
  let highlightIndex = -1;

  function labelFor(val) {
    if (val === CLI_DEFAULT) return "跟随 CLI 默认";
    if (!val) return "自定义模型…";
    const found = catalog.find((item) => item.slug === val);
    return found?.label || val;
  }

  function updateTrigger() {
    const text = labelFor(currentValue);
    triggerText.textContent = text;
    trigger.title = `模型 · ${text}${currentValue && currentValue !== CLI_DEFAULT ? ` (${currentValue})` : ""}`;
  }

  function positionDropdown() {
    if (!isOpen) return;
    const rect = trigger.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const width = Math.min(Math.max(rect.width, 270), vw - 16);
    const left = Math.max(8, Math.min(rect.left, vw - width - 8));
    const spaceBelow = vh - rect.bottom - 10;
    const spaceAbove = rect.top - 10;
    const openUp = placement === "up" ? (spaceAbove >= 180 || spaceAbove > spaceBelow) : (spaceBelow < 180 && spaceAbove > spaceBelow);
    const maxHeight = Math.max(140, Math.min(320, (openUp ? spaceAbove : spaceBelow) - 4));

    dropdown.style.width = `${Math.round(width)}px`;
    dropdown.style.left = `${Math.round(left)}px`;
    dropdown.style.maxHeight = `${Math.round(maxHeight)}px`;
    if (openUp) {
      dropdown.style.top = "auto";
      dropdown.style.bottom = `${Math.round(vh - rect.top + 4)}px`;
    } else {
      dropdown.style.bottom = "auto";
      dropdown.style.top = `${Math.round(rect.bottom + 4)}px`;
    }
  }

  function syncHighlight(scroll = false) {
    flatItems.forEach((entry, index) => {
      const active = index === highlightIndex;
      entry.node.dataset.highlighted = String(active);
      if (active && scroll) entry.node.scrollIntoView({ block: "nearest" });
    });
  }

  function selectValue(next, { emit = true, record = false } = {}) {
    currentValue = next;
    if (record) recordRecentModel(next);
    updateTrigger();
    close();
    if (emit && onChange) onChange(next);
  }

  function renderList() {
    const q = search.value.trim().toLowerCase();
    const combined = [...catalog];
    const seen = new Set(combined.map((item) => item.slug));
    for (const slug of extraSlugs) {
      if (slug && slug !== CLI_DEFAULT && !seen.has(slug)) {
        combined.push({ slug, label: slug });
        seen.add(slug);
      }
    }

    const fragment = document.createDocumentFragment();
    flatItems = [];

    function appendOption(val, label, slugHint = "", quota = null) {
      const item = element("button", "mp-item");
      item.type = "button";
      item.setAttribute("role", "option");
      const selected = val === currentValue;
      item.setAttribute("aria-selected", String(selected));
      item.dataset.selected = String(selected);
      const qStatus = quota?.status && quota.status !== "unknown" ? quota.status : "";
      const qLabel = quota?.label || "";
      if (qStatus) item.dataset.quota = qStatus;
      item.title = [slugHint ? `${label} (${slugHint})` : label, qLabel].filter(Boolean).join(" · ");

      if (qStatus) {
        const dot = element("span", "quota-dot");
        dot.dataset.status = qStatus;
        dot.title = qLabel || qStatus;
        item.append(dot);
      }

      const main = element("span", "mp-item-main");
      const title = element("span", "mp-item-label", label);
      main.append(title);
      if (slugHint && slugHint !== label) {
        main.append(element("span", "mp-item-slug", slugHint));
      }
      item.append(main);

      if (qLabel && qStatus !== "ok") {
        const qTag = element("span", "mp-quota-tag", qLabel);
        qTag.dataset.status = qStatus;
        item.append(qTag);
      } else if (qStatus === "ok" && typeof quota?.remaining === "number") {
        const qTag = element("span", "mp-quota-tag", `${quota.remaining}%`);
        qTag.dataset.status = "ok";
        item.append(qTag);
      }

      if (activeSlug && val === activeSlug) {
        item.append(element("span", "mp-item-badge", "当前"));
      }

      const idx = flatItems.length;
      item.addEventListener("mouseenter", () => {
        highlightIndex = idx;
        syncHighlight(false);
      });
      item.addEventListener("mousedown", (event) => {
        event.preventDefault();
      });
      item.addEventListener("click", () => {
        selectValue(val, { emit: true, record: Boolean(val && val !== CLI_DEFAULT) });
      });

      flatItems.push({ value: val, node: item });
      fragment.append(item);
    }

    if (!q || "跟随 cli 默认 default".includes(q)) {
      appendOption(CLI_DEFAULT, "跟随 CLI 默认");
    }

    const grouped = groupModels(combined, q);
    for (const [groupName, items] of grouped) {
      const heading = element("div", "mp-group-title");
      heading.append(element("span", "", groupName), element("span", "mp-group-count", String(items.length)));
      fragment.append(heading);
      for (const item of items) {
        appendOption(item.slug, item.label, item.slug, item.quota);
      }
    }

    if (!q || "自定义模型 custom".includes(q)) {
      const divider = element("div", "mp-group-title", "其他");
      fragment.append(divider);
      appendOption("", "自定义模型…");
    }

    if (!flatItems.length) {
      fragment.append(element("div", "mp-empty", "未找到匹配模型，可选择自定义模型"));
      appendOption("", `使用自定义模型…`);
    }

    listBox.replaceChildren(fragment);
    const selectedIdx = flatItems.findIndex((entry) => entry.value === currentValue);
    highlightIndex = selectedIdx >= 0 ? selectedIdx : (flatItems.length ? 0 : -1);
    syncHighlight(false);
  }

  function open() {
    if (isOpen) return;
    isOpen = true;
    dropdown.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    search.value = "";
    renderList();
    positionDropdown();
    search.focus();
    const selectedIdx = flatItems.findIndex((entry) => entry.value === currentValue);
    if (selectedIdx >= 0) {
      highlightIndex = selectedIdx;
      syncHighlight(true);
    }
  }

  function close({ restoreFocus = false } = {}) {
    if (!isOpen) return;
    isOpen = false;
    dropdown.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    if (restoreFocus) trigger.focus();
  }

  trigger.addEventListener("click", () => (isOpen ? close() : open()));
  search.addEventListener("input", () => {
    renderList();
    positionDropdown();
  });

  function onKeydown(event) {
    if (!isOpen) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        open();
      }
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (flatItems.length) {
        highlightIndex = (highlightIndex + 1) % flatItems.length;
        syncHighlight(true);
      }
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (flatItems.length) {
        highlightIndex = (highlightIndex - 1 + flatItems.length) % flatItems.length;
        syncHighlight(true);
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      const target = flatItems[highlightIndex];
      if (target) selectValue(target.value, { emit: true, record: Boolean(target.value && target.value !== CLI_DEFAULT) });
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close({ restoreFocus: true });
    }
  }

  wrapper.addEventListener("keydown", onKeydown);

  document.addEventListener("pointerdown", (event) => {
    if (isOpen && !wrapper.contains(event.target)) close();
  }, true);
  window.addEventListener("resize", positionDropdown);
  window.addEventListener("scroll", positionDropdown, true);

  catalog = (models || []).map(normalizeModel).filter((item) => item.slug);
  updateTrigger();

  return {
    element: wrapper,
    trigger,
    get isOpen() { return isOpen; },
    getValue() { return currentValue; },
    setValue(next, { recordRecent = false } = {}) {
      currentValue = next ?? CLI_DEFAULT;
      if (recordRecent) recordRecentModel(currentValue);
      updateTrigger();
      if (isOpen) renderList();
    },
    setModels(nextModels, { extra = [], active = "" } = {}) {
      catalog = (nextModels || []).map(normalizeModel).filter((item) => item.slug);
      extraSlugs = extra.filter((slug) => typeof slug === "string" && slug && slug !== CLI_DEFAULT);
      activeSlug = active || "";
      updateTrigger();
      if (isOpen) renderList();
    },
    recordRecent(slug = currentValue) {
      recordRecentModel(slug);
    },
    open,
    close,
  };
}
