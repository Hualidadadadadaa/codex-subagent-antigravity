export const CONTRACTS = [
  ["", "普通文本"],
  ["worker_done", "worker_done 交付"],
  ["grill_me", "Grill Me 拷问"],
];

export const ROLE_PRESETS = [
  {
    id: "grill-me",
    label: "Grill Me 需求拷问",
    model: "auto/gpt-6.3-astra",
    effort: "high",
    sandbox: "read-only",
    contract: "grill_me",
    prompt: "请先只读查看项目相关代码以核实背景事实，再对我接下来的需求/方案执行 Grill Me 深度拷问：每轮只聚焦 1 个最关键的设计分叉问题并给出推荐选项与权衡，直到所有边界与验收标准对齐：\n",
  },
  {
    id: "backend-core",
    label: "后端 / 算法排错",
    model: "auto/gpt-6.3-astra",
    effort: "high",
    sandbox: "workspace-write",
    contract: "worker_done",
    prompt: "请定位并修复以下问题，修改后运行相关测试验证，按 worker_done 契约汇报核心根因、改动文件与验证结果：\n",
  },
  {
    id: "frontend-ui",
    label: "前端 / 交互改造",
    model: "auto/claude-opus-5-5",
    effort: "medium",
    sandbox: "workspace-write",
    contract: "worker_done",
    prompt: "请按以下需求修改前端组件与样式，保持现有零框架 ESM 结构与风格一致，完成后按 worker_done 契约交付：\n",
  },
  {
    id: "arch-explore",
    label: "只读架构梳理",
    model: "auto/gpt-6.2-astra",
    effort: "medium",
    sandbox: "read-only",
    contract: "",
    prompt: "请只读梳理该项目的入口、核心调用链与关键状态流转，输出精简结构说明：\n",
  },
  {
    id: "unit-tests",
    label: "批量补单测",
    model: "auto/gpt-6.2-sol",
    effort: "low",
    sandbox: "workspace-write",
    contract: "worker_done",
    prompt: "请为以下模块补齐核心路径与边界条件单元测试，确保离线测试全部通过，并按 worker_done 契约汇报：\n",
  },
  {
    id: "cross-review",
    label: "Git Diff 审查",
    model: "auto/claude-opus-5-5",
    effort: "high",
    sandbox: "read-only",
    contract: "worker_done",
    prompt: "请只读审查当前仓库未提交的 git diff，按 worker_done 契约输出 review_findings（严格标注 P0 / P1 / P2 级别、位置、问题与修复建议）。",
  },
];

export function isPresetPrompt(text) {
  const trimmed = String(text ?? "").trim();
  if (!trimmed) return true;
  return ROLE_PRESETS.some((preset) => preset.prompt.trim() === trimmed);
}

export function pickCrossFamilyModel(currentSlug, models = []) {
  const slug = String(currentSlug ?? "");
  const isClaude = /claude/i.test(slug);
  const preferred = isClaude ? "auto/gpt-6.3-astra" : "auto/claude-opus-5-5";
  const slugs = models.map((item) => (typeof item === "string" ? item : item?.slug)).filter(Boolean);
  if (!slugs.length || slugs.includes(preferred)) return preferred;
  const fallback = slugs.find((id) => (isClaude ? /(gpt|o[134]-)/i.test(id) : /claude/i.test(id)));
  return fallback || preferred;
}
