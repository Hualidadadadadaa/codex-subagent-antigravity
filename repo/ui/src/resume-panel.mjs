import { button, element, setText } from "./dom.mjs";
import { list, sandboxLabel } from "./model.mjs";
import { CLI_DEFAULT, createModelPicker, recordRecentModel } from "./model-picker.mjs";
import { CONTRACTS, pickCrossFamilyModel } from "./role-presets.mjs";

const CUSTOM_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"];

function setOptions(select, options, preferred) {
  const signature = JSON.stringify(options);
  if (select.dataset.options !== signature) {
    select.dataset.options = signature;
    select.replaceChildren(...options.map(([value, label]) => {
      const option = element("option", "", label);
      option.value = value;
      option.title = value;
      return option;
    }));
  }
  const value = preferred.find((item) => options.some(([key]) => key === item)) ?? options[0]?.[0] ?? "";
  if (select.value !== value) select.value = value;
  select.title = `${select.getAttribute("aria-label")} · ${select.selectedOptions[0]?.textContent || "自定义"}`;
}

export function createRunOptions(changed, { placement = "up" } = {}) {
  const effort = element("select", "effort-select");
  const sandbox = element("select", "sandbox-select");
  const contract = element("select", "contract-select");
  for (const [control, label] of [
    [effort, "思考强度"],
    [sandbox, "沙箱模式"],
    [contract, "交付契约"],
  ]) control.setAttribute("aria-label", label);
  setOptions(contract, CONTRACTS, [""]);

  const custom = element("input", "custom-model");
  custom.type = "text";
  custom.placeholder = "provider/model";
  custom.setAttribute("aria-label", "自定义模型");
  custom.spellcheck = false;

  let agent = {};
  let snapshot = { models: [], config: {} };
  let baseline = CLI_DEFAULT;
  let desiredEffort;
  let desiredSandbox;
  let desiredContract = "";
  const edited = new Set();

  const picker = createModelPicker(null, {
    placement,
    value: CLI_DEFAULT,
    onChange(nextVal) {
      edited.add("model");
      edited.delete("effort");
      desiredEffort = undefined;
      sync();
      changed();
      if (!nextVal) custom.focus();
    },
  });
  picker.element.classList.add("model-select");

  function sync() {
    const config = snapshot?.config ?? {};
    const models = list(snapshot?.models).filter((item) => item.slug);
    const catalog = new Map(models.map((item) => [item.slug, item]));
    baseline = agent.model || config.default_model || CLI_DEFAULT;
    const requested = edited.has("model") ? picker.getValue() : baseline;
    const extra = [...new Set([baseline, requested].filter((slug) => slug && slug !== CLI_DEFAULT && !catalog.has(slug)))];
    picker.setModels(models, { extra, active: agent.model || "" });
    if (picker.getValue() !== requested) picker.setValue(requested);

    const pickerVal = picker.getValue();
    custom.hidden = Boolean(pickerVal);
    const slug = pickerVal || custom.value.trim();
    const spec = catalog.get(slug);
    const allowed = list(spec?.supported_reasoning_efforts);
    const levels = allowed.length ? allowed : [...new Set([...CUSTOM_EFFORTS, spec?.default_reasoning_effort,
      config.default_effort, agent.effort, desiredEffort].filter(Boolean))];
    setOptions(effort, levels.map((value) => [value, value]), [
      edited.has("effort") ? (desiredEffort ?? effort.value) : undefined,
      slug === (agent.model || CLI_DEFAULT) ? agent.effort : undefined,
      spec?.default_reasoning_effort,
      config.default_effort,
      "medium",
    ]);

    const allowedSandboxes = list(config.supported_sandboxes);
    const sandboxes = allowedSandboxes.length ? allowedSandboxes : [...new Set([agent.sandbox, config.default_sandbox, "read-only"].filter(Boolean))];
    setOptions(sandbox, sandboxes.map((value) => [value, sandboxLabel(value)]), [
      edited.has("sandbox") ? (desiredSandbox ?? sandbox.value) : undefined,
      agent.sandbox,
      config.default_sandbox,
    ]);

    setOptions(contract, CONTRACTS, [edited.has("contract") ? desiredContract : "", ""]);
  }

  effort.addEventListener("change", () => {
    edited.add("effort");
    desiredEffort = effort.value;
    sync();
    changed();
  });
  sandbox.addEventListener("change", () => {
    edited.add("sandbox");
    desiredSandbox = sandbox.value;
    sync();
    changed();
  });
  contract.addEventListener("change", () => {
    edited.add("contract");
    desiredContract = contract.value;
    sync();
    changed();
  });
  custom.addEventListener("input", () => {
    edited.add("custom");
    edited.delete("effort");
    desiredEffort = undefined;
    sync();
    changed();
  });

  return {
    model: picker.element,
    effort,
    sandbox,
    contract,
    custom,
    update(next, current = {}) {
      snapshot = next || { models: [], config: {} };
      agent = current || {};
      sync();
    },
    reset() {
      edited.clear();
      desiredEffort = undefined;
      desiredSandbox = undefined;
      desiredContract = "";
      custom.value = "";
      picker.close();
    },
    setModel(slug, { record = false } = {}) {
      const next = slug || CLI_DEFAULT;
      edited.add("model");
      edited.delete("effort");
      desiredEffort = undefined;
      picker.setValue(next, { recordRecent: record });
      if (next) custom.value = "";
      sync();
      changed();
    },
    applyPreset({ model: nextModel, effort: nextEffort, sandbox: nextSandbox, contract: nextContract } = {}) {
      if (nextModel !== undefined) {
        edited.add("model");
        const val = nextModel || CLI_DEFAULT;
        picker.setValue(val);
        if (val) custom.value = "";
      }
      if (nextEffort) {
        edited.add("effort");
        desiredEffort = nextEffort;
      } else if (nextModel !== undefined) {
        edited.delete("effort");
        desiredEffort = undefined;
      }
      if (nextSandbox) {
        edited.add("sandbox");
        desiredSandbox = nextSandbox;
      }
      if (nextContract !== undefined) {
        edited.add("contract");
        desiredContract = nextContract || "";
      }
      sync();
      changed();
    },
    currentModelSlug() {
      const val = picker.getValue();
      if (val === CLI_DEFAULT) return agent.model || snapshot?.config?.default_model || "";
      return val || custom.value.trim();
    },
    recordSelected() {
      const val = picker.getValue();
      const slug = val === CLI_DEFAULT ? "" : (val || custom.value.trim());
      if (slug) recordRecentModel(slug);
    },
    closePicker() {
      picker.close();
    },
    get valid() { return Boolean((picker.getValue() || custom.value.trim()) && effort.value && sandbox.value); },
    get switched() { return (picker.getValue() || custom.value.trim()) !== baseline; },
    values() {
      const val = picker.getValue();
      const slug = val || custom.value.trim();
      const activeContract = contract.value || "";
      return {
        ...(slug === CLI_DEFAULT ? {} : { model: slug }),
        reasoning_effort: effort.value,
        sandbox: sandbox.value,
        ...(activeContract ? { contract: activeContract } : {}),
      };
    },
  };
}

export function createResumePanel(submit, cancel) {
  const panel = element("footer", "composer-dock");
  const content = element("div", "dock-inner");
  const form = element("div", "composer");
  const draft = element("div", "composer-draft");
  const prompt = element("textarea", "composer-input");
  prompt.rows = 1;
  prompt.placeholder = "给子代理发消息…";
  prompt.setAttribute("aria-label", "消息草稿");
  const options = createRunOptions(updateSend, { placement: "up" });
  const { model, effort, sandbox, contract, custom } = options;
  const crossBtn = button("切异构", switchCrossFamily, "cross-model-btn");
  const send = button("发送", transmit, "send-button");
  send.title = "发送（Ctrl / ⌘ + Enter）";
  const stop = button("", () => prompt.value.trim() ? transmit() : cancel(), "composer-stop");
  const stopIcon = element("span", "stop-icon");
  stopIcon.setAttribute("aria-hidden", "true");
  const stopLabel = element("span", "", "中止");
  stop.append(stopIcon, stopLabel);
  stop.title = "中止当前运行并保留断点";
  const controls = element("div", "composer-controls");
  const selectors = element("div", "composer-selectors");
  const actions = element("div", "composer-actions");
  selectors.append(model, crossBtn, effort, sandbox, contract);
  actions.append(stop, send);
  controls.append(selectors, actions);
  draft.append(prompt, custom);
  form.append(draft, controls);
  content.append(form);
  panel.append(content);

  let context;

  function resize() {
    if (!prompt.clientWidth) return;
    prompt.style.height = "auto";
    prompt.style.height = `${prompt.scrollHeight}px`;
  }

  function nextCrossModel() {
    const current = options.currentModelSlug() || context?.agent?.model || context?.snapshot?.config?.default_model || "";
    return {
      current,
      target: pickCrossFamilyModel(current, list(context?.snapshot?.models)),
    };
  }

  function switchCrossFamily() {
    if (!context) return;
    const { target } = nextCrossModel();
    options.setModel(target, { record: true });
    updateSend();
  }

  function updateSend() {
    if (!context) return;
    const { agent, busy, available } = context;
    const followUp = Boolean(prompt.value.trim());
    const running = agent.status === "running" || busy === "stop-send";
    const { current, target } = nextCrossModel();
    crossBtn.disabled = Boolean(busy) || !available || agent.ephemeral;
    crossBtn.title = /claude/i.test(current)
      ? `当前 Claude 系列 → 一键切换异构模型 ${target}`
      : `当前 GPT/其他 → 一键切换异构模型 ${target}`;
    stop.hidden = !running;
    send.hidden = running;
    stop.disabled = Boolean(busy) || !available || (followUp && (!options.valid || agent.ephemeral));
    send.disabled = !available || !agent.canResume || Boolean(busy) || !followUp || !options.valid;
    setText(stopLabel, busy === "cancel" ? "中止中…" : busy === "stop-send" ? "接续中…" : followUp ? "停并发" : "中止");
    stop.title = followUp ? "中止当前轮并立即用所选模型/参数发送草稿（Ctrl / ⌘ + Enter）" : "中止当前运行并保留断点";
    setText(send, busy === "send" ? "发送中…" : agent.status === "recovery" || options.switched ? "换模型续跑" : "发送");
  }

  function onInput() { resize(); updateSend(); }

  function transmit() {
    if (panel.hidden || !prompt.value.trim() || (stop.hidden ? send.disabled : stop.disabled)) return;
    options.recordSelected();
    submit({ ...options.values(), prompt: prompt.value.trim() });
  }

  function sync() {
    const { agent, snapshot, available } = context;
    const isRunning = agent.status === "running";
    panel.hidden = !available || (!isRunning && !agent.canResume);
    if (panel.hidden) {
      options.closePicker();
      return;
    }
    form.dataset.running = String(isRunning);
    prompt.readOnly = agent.ephemeral;
    prompt.placeholder = agent.ephemeral ? "临时会话运行中" : isRunning
      ? "运行中 · 发送将中止当前轮并原地续跑（或等本轮完成后再追问）"
      : "给子代理发消息…";
    options.update(snapshot, agent);
    updateSend();
  }

  prompt.addEventListener("input", onInput);
  prompt.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      if (!event.repeat) transmit();
    }
  });
  return {
    element: panel,
    resize,
    edit(value) {
      if (panel.hidden || prompt.readOnly) return;
      prompt.value = value; onInput(); prompt.focus(); prompt.setSelectionRange(value.length, value.length);
    },
    prepare({ prompt: text, contract: nextContract, sandbox: nextSandbox, model: nextModel, effort: nextEffort } = {}) {
      if (panel.hidden || prompt.readOnly) return;
      if (nextContract !== undefined || nextSandbox !== undefined || nextModel !== undefined || nextEffort !== undefined) {
        options.applyPreset({ model: nextModel, effort: nextEffort, sandbox: nextSandbox, contract: nextContract });
      }
      if (typeof text === "string") {
        prompt.value = text;
        onInput();
        prompt.focus();
        prompt.setSelectionRange(text.length, text.length);
      }
    },
    update(next) { context = next; sync(); },
    submitted(value) {
      if (prompt.value.trim() === value) { prompt.value = ""; onInput(); }
    },
  };
}
