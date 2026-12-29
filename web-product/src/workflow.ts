export type Comparison = {
  id: string; version: number; runId: string; criteria: string[];
  options: { id: string; title: string; summary: string; eligible: boolean; reason: string; tradeoffs: string[] }[];
  recommendedOptionId: string | null; sourceIds: string[];
};
export type Understanding = { id: string; runId: string; findings: string[]; assumptions: string[]; unknowns: string[]; sourceIds: string[] };
export type WorkflowState = {
  workflowVersion: 2; revision: number;
  phase: "preparation" | "plan_accepted" | "understanding_running" | "understanding_ready" | "options_running" | "awaiting_selection" | "awaiting_clarifications" | "result_running" | "result_ready" | "additional_running" | "additional_ready" | "blocked";
  nextAction: "accept_plan" | "start_work" | "wait" | "choose_option" | "confirm_clarifications" | "review_result" | "retry";
  analysisId: string | null; planVersion: string | null; preparationRunId: string | null;
  optionsVersion: number; selectedOptionId: string | null; clarificationVersion: number; activeRunId: string | null;
  understanding: Understanding | null; comparison: Comparison | null;
  selection: { id: string; optionsVersion: number; optionId: string } | null;
  clarifications: { id: string; version: number; optionsVersion: number; optionId: string; text: string; withoutAdditional: boolean } | null;
  history: Record<string, unknown>[];
  nextStageId?: string | null;
  activeStage?: { id: string; title: string; goal: string } | null;
  additionalResults?: { stageId: string; runId: string; artifactId: string; sourceSha256: string; markdown: string; sourceIds: string[] }[];
};
export type WorkflowAction =
  | { type: "accept_plan"; analysisId: string; preparationRunId: string; planVersion: string }
  | { type: "start_work"; planVersion: string }
  | { type: "choose_option"; optionsVersion: number; optionId: string }
  | { type: "discuss_options"; optionsVersion: number; message: string }
  | { type: "confirm_clarifications"; optionsVersion: number; optionId: string; text: string }
  | { type: "confirm_without_clarifications"; optionsVersion: number; optionId: string }
  | { type: "revise_requirements"; optionsVersion: number; text: string }
  | { type: "revise_result"; artifactId: string; version: number; text: string };
export type WorkflowOperation = { id: string; body: WorkflowAction & { expectedRevision: number } };
const obj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === "string" && Boolean(v.trim()) && v.length <= 4000 && !v.includes("CORETEAMS_");
const nullableId = (v: unknown): v is string | null => v === null || text(v);
const count = (v: unknown): v is number => Number.isSafeInteger(v) && Number(v) >= 0;
const texts = (v: unknown, min = 0, max = 64): v is string[] => Array.isArray(v) && v.length >= min && v.length <= max && v.every(text) && new Set(v).size === v.length;
export function parseWorkflow(value: unknown): WorkflowState {
  if (!obj(value) || value.workflowVersion !== 2 || !count(value.revision) ||
    !["preparation", "plan_accepted", "understanding_running", "understanding_ready", "options_running", "awaiting_selection", "awaiting_clarifications", "result_running", "result_ready", "additional_running", "additional_ready", "blocked"].includes(String(value.phase)) ||
    !["accept_plan", "start_work", "wait", "choose_option", "confirm_clarifications", "review_result", "retry"].includes(String(value.nextAction)) ||
    !["analysisId", "planVersion", "preparationRunId", "selectedOptionId", "activeRunId"].every(key => nullableId(value[key])) ||
    !count(value.optionsVersion) || !count(value.clarificationVersion) || !Array.isArray(value.history) || !value.history.every(obj))
    throw Error("Несовместимое состояние работы над задачей");
  if (value.planVersion !== null && !/^[0-9a-f]{64}$/.test(String(value.planVersion))) throw Error("Некорректная версия плана");
  let understanding: Understanding | null = null, comparison: Comparison | null = null;
  if (value.understanding !== null) {
    const u = value.understanding;
    if (!obj(u) || !text(u.id) || !text(u.runId) || !texts(u.findings, 1, 32) || !texts(u.assumptions, 0, 32) || !texts(u.unknowns, 0, 32) || !texts(u.sourceIds))
      throw Error("Некорректный разбор задачи");
    understanding = { id: u.id, runId: u.runId, findings: u.findings, assumptions: u.assumptions, unknowns: u.unknowns, sourceIds: u.sourceIds };
  }
  if (value.comparison !== null) {
    const c = value.comparison;
    if (!obj(c) || !text(c.id) || !text(c.runId) || !count(c.version) || c.version < 1 || c.version !== value.optionsVersion ||
      !texts(c.criteria, 1, 32) || !texts(c.sourceIds) || !nullableId(c.recommendedOptionId) || !Array.isArray(c.options) || c.options.length < 1 || c.options.length > 12 ||
      c.options.some(o => !obj(o) || !text(o.id) || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(o.id) || !text(o.title) || !text(o.summary) || typeof o.eligible !== "boolean" || !text(o.reason) || !texts(o.tradeoffs, 0, 32)) ||
      new Set(c.options.map(o => o.id)).size !== c.options.length || (c.recommendedOptionId === null
        ? c.options.some(o => o.eligible) : !c.options.some(o => o.id === c.recommendedOptionId && o.eligible)))
      throw Error("Некорректное сравнение вариантов");
    comparison = { id: c.id, version: c.version, runId: c.runId, criteria: c.criteria, sourceIds: c.sourceIds,
      options: c.options.map(o => ({ id: o.id, title: o.title, summary: o.summary, eligible: o.eligible, reason: o.reason, tradeoffs: o.tradeoffs })), recommendedOptionId: c.recommendedOptionId };
  }
  const selection = value.selection;
  if (selection !== null && (!obj(selection) || !text(selection.id) || selection.optionsVersion !== value.optionsVersion || selection.optionId !== value.selectedOptionId ||
    !comparison?.options.some(o => o.id === selection.optionId && o.eligible))) throw Error("Выбор не соответствует версии вариантов");
  if (value.selectedOptionId !== null && selection === null) throw Error("Нет подтверждения выбранного варианта");
  const clarifications = value.clarifications;
  if (clarifications !== null && (!obj(clarifications) || !text(clarifications.id) || !count(clarifications.version) || clarifications.version !== value.clarificationVersion || clarifications.optionsVersion !== value.optionsVersion ||
    clarifications.optionId !== value.selectedOptionId || !selection || typeof clarifications.withoutAdditional !== "boolean" ||
    typeof clarifications.text !== "string" || clarifications.text.length > 4000 || (!clarifications.withoutAdditional && !text(clarifications.text))))
    throw Error("Уточнения не соответствуют выбранному варианту");
  if (value.nextStageId !== undefined && !nullableId(value.nextStageId)) throw Error("Некорректный следующий этап");
  const activeStage = value.activeStage;
  if (activeStage !== undefined && activeStage !== null && (!obj(activeStage) || !text(activeStage.id) || !text(activeStage.title) || !text(activeStage.goal)))
    throw Error("Некорректный текущий этап");
  const additionalResults = value.additionalResults;
  if (additionalResults !== undefined && (!Array.isArray(additionalResults) || additionalResults.some(item => !obj(item) ||
    !text(item.stageId) || !text(item.runId) || !text(item.artifactId) || !/^[0-9a-f]{64}$/.test(String(item.sourceSha256)) ||
    typeof item.markdown !== "string" || !item.markdown.trim() || item.markdown.length > 48000 || item.markdown.includes("CORETEAMS_") || !texts(item.sourceIds))))
    throw Error("Некорректный результат дополнительного этапа");
  return { workflowVersion: 2, revision: value.revision, phase: value.phase as WorkflowState["phase"], nextAction: value.nextAction as WorkflowState["nextAction"],
    ...(value.nextStageId !== undefined ? { nextStageId: value.nextStageId as WorkflowState["nextStageId"] } : {}),
    ...(activeStage !== undefined ? { activeStage: activeStage as WorkflowState["activeStage"] } : {}),
    ...(additionalResults !== undefined ? { additionalResults: additionalResults as WorkflowState["additionalResults"] } : {}),
    analysisId: value.analysisId as string | null, planVersion: value.planVersion as string | null, preparationRunId: value.preparationRunId as string | null,
    optionsVersion: value.optionsVersion, selectedOptionId: value.selectedOptionId as string | null, clarificationVersion: value.clarificationVersion,
    activeRunId: value.activeRunId as string | null, understanding, comparison,
    selection: selection as WorkflowState["selection"], clarifications: clarifications as WorkflowState["clarifications"], history: value.history as Record<string, unknown>[] };
}
export function mergeWorkflow(previous: WorkflowState | undefined, incoming: WorkflowState): WorkflowState {
  if (previous && incoming.revision < previous.revision) return previous;
  // Preparation metadata and blocked projections may change without a state write.
  const projected = incoming.revision === 0 || (incoming.phase === "blocked" && incoming.activeRunId === previous?.activeRunId);
  if (previous && !projected && incoming.revision === previous.revision && JSON.stringify(previous) !== JSON.stringify(incoming))
    throw Error("Изменилась сохранённая версия состояния задачи");
  return incoming;
}
export function workflowActionBody(state: WorkflowState, action: WorkflowAction): WorkflowOperation["body"] {
  if (action.type === "accept_plan" && (state.nextAction !== "accept_plan" || action.analysisId !== state.analysisId || action.preparationRunId !== state.preparationRunId || action.planVersion !== state.planVersion))
    throw Error("План изменился. Обновите состояние");
  if (action.type === "start_work" && (state.nextAction !== "start_work" || action.planVersion !== state.planVersion)) throw Error("Работа пока не готова к запуску");
  if ("optionsVersion" in action && (!state.comparison || action.optionsVersion !== state.optionsVersion)) throw Error("Варианты изменились. Обновите состояние");
  if (action.type === "choose_option" && (state.nextAction !== "choose_option" || !state.comparison?.options.some(o => o.id === action.optionId && o.eligible)))
    throw Error("Этот вариант недоступен для выбора");
  if ((action.type === "confirm_clarifications" || action.type === "confirm_without_clarifications") &&
    (state.nextAction !== "confirm_clarifications" || action.optionId !== state.selectedOptionId)) throw Error("Сначала явно выберите вариант");
  if (action.type === "revise_result" && (state.phase !== "result_ready" || !text(action.artifactId) || !count(action.version) || action.version < 1))
    throw Error("Сначала дождитесь сохранённого итогового результата");
  if (("text" in action && !text(action.text)) || ("message" in action && !text(action.message))) throw Error("Добавьте содержательное уточнение");
  return parseWorkflowOperation({ id: "validate", body: { ...action, expectedRevision: state.revision } }).body;
}
export function parseWorkflowOperation(value: unknown): WorkflowOperation {
  if (!obj(value) || !text(value.id) || !obj(value.body) || !count(value.body.expectedRevision)) throw Error("Некорректный сохранённый запрос состояния");
  const b = value.body;
  const fields: Record<string, string[]> = {
    accept_plan: ["analysisId", "preparationRunId", "planVersion"], start_work: ["planVersion"], choose_option: ["optionsVersion", "optionId"],
    discuss_options: ["optionsVersion", "message"], confirm_clarifications: ["optionsVersion", "optionId", "text"],
    confirm_without_clarifications: ["optionsVersion", "optionId"], revise_requirements: ["optionsVersion", "text"], revise_result: ["artifactId", "version", "text"],
  };
  if (typeof b.type !== "string" || !Object.hasOwn(fields, b.type)) throw Error("Неизвестный сохранённый запрос");
  const required = fields[b.type];
  if (Object.keys(b).some(key => !["type", "expectedRevision", ...required].includes(key)) || required.some(key =>
    ["optionsVersion", "version"].includes(key) ? !count(b[key]) || Number(b[key]) < 1 : !text(b[key])) ||
    (b.planVersion !== undefined && !/^[0-9a-f]{64}$/.test(String(b.planVersion))) ||
    [b.text, b.message].some(v => typeof v === "string" && v.length > 3000)) throw Error("Некорректный сохранённый запрос состояния");
  return value as WorkflowOperation;
}
export const workflowPhaseLabel: Record<WorkflowState["phase"], string> = {
  preparation: "Первичный разбор и план", plan_accepted: "План принят", understanding_running: "Разбираем задачу",
  understanding_ready: "Разбор задачи готов", options_running: "Сравниваем варианты", awaiting_selection: "Выберите вариант",
  additional_running: "Выполняем дополнительный этап", additional_ready: "Этап готов — продолжите принятый план",
  awaiting_clarifications: "Подтвердите уточнения", result_running: "Готовим итоговый результат", result_ready: "Документ сформирован", blocked: "Этап не завершён",
};

// A completed run can still leave the user with a decision to make.
export function workflowStatus(state: WorkflowState, runStatus?: string): string {
  if (state.phase === "preparation") {
    if (runStatus === "waiting_for_input" || runStatus === "clarification") return "Нужен ваш ответ";
    if (runStatus === "failed") return "Ошибка подготовки";
    if (runStatus === "completed" && state.planVersion) return "Согласуйте план";
  }
  if (state.phase === "awaiting_selection" && state.comparison?.recommendedOptionId === null)
    return "Нет подходящих вариантов";
  return workflowPhaseLabel[state.phase];
}

export function decisionLabel(item: Record<string, unknown>, comparison: Comparison | null): string {
  switch (item.type) {
    case "plan_accepted": return "План принят";
    case "work_started": return "Этап запущен";
    case "phase_completed": return "Этап завершён";
    case "option_chosen":
    case "option_selected": {
      const selected = obj(item.selection) ? item.selection : item;
      if (!text(selected.optionId)) return "Вариант выбран";
      // The same option ID may belong to a different solution after a revision.
      const option = comparison?.version === selected.optionsVersion
        ? comparison?.options.find(o => o.id === selected.optionId) : undefined;
      return option ? `Выбран вариант «${option.title}»` : `Выбран вариант ${selected.optionId}`;
    }
    case "clarifications_confirmed":
      if (!obj(item.clarifications)) return "Уточнения подтверждены";
      return item.clarifications.withoutAdditional === true ? "Продолжили без уточнений"
        : text(item.clarifications.text) ? `Уточнения · ${item.clarifications.text}` : "Уточнения подтверждены";
    case "discussion":
    case "options_discussed": return text(item.message) ? `Обсуждение · ${item.message}` : "Варианты обсуждены";
    case "requirements_changed":
    case "requirements_revised": {
      const updated = item.text ?? item.requirements;
      return text(updated) ? `Новые требования · ${updated}` : "Требования изменены";
    }
    case "result_revision_requested": return text(item.text) ? `Запрошена доработка · ${item.text}` : "Запрошена доработка";
    case "result_review": return "Проверка результата сохранена";
    default: return text(item.message) ? item.message : "Сохранено действие";
  }
}
