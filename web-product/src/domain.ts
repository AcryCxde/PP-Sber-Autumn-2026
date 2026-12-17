import { parseTeam, type Team, type TeamOperation } from "./team.ts";
import { parseWorkflow, parseWorkflowOperation, mergeWorkflow, type WorkflowState, type WorkflowOperation } from "./workflow.ts";
import { parsePreliminaryAnalysis, parseResearch, validatePreparationChange, type PreliminaryAnalysis, type Research } from "./preparation.ts";
export const IDENTITY =
  "Рабочее пространство с AI-командой для сложных задач вне одной экспертизы";
export const KEY = "coreteams-product-workspace:v2";
export const IMPLEMENTER_ROLE = "implementer";
export type Role = {
  id: string;
  name: string;
  purpose: string;
  output: string;
};
export const ROLES: Role[] = [
  {
    id: "researcher",
    name: "Исследователь",
    purpose: "Найти источники и проверить, что известно",
    output: "Источники, свидетельства и открытые вопросы",
  },
  {
    id: "analyst",
    name: "Аналитик",
    purpose: "Сопоставить варианты и ограничения",
    output: "Сравнение вариантов с основаниями",
  },
  {
    id: "specialist",
    name: "Предметный специалист",
    purpose: "Проверить решение с другой точки зрения",
    output: "Замечания к рискам и допущениям",
  },
  {
    id: "editor",
    name: "Редактор",
    purpose: "Собрать выводы в понятный результат",
    output: "Документ для следующего шага",
  },
  {
    id: IMPLEMENTER_ROLE,
    name: "Ответственный за реализацию",
    purpose: "Проверить технические требования, ограничения и неизвестное",
    output: "Минимальный следующий тест с основаниями",
  },
];
export const QUESTIONS = [
  "Какое решение вы хотите принять или что получить?",
  "Для кого нужен результат и что уже известно?",
  "Какие ограничения и критерии успеха важны?",
];
export type OutputFormat = "md" | "docx";
export type Stage = { id: string; title: string; goal: string; purpose?: "understand" | "options" | "result" | "additional" };
export const FACILITATION_STAGE = "facilitation";
export type FacilitatorPlan = { summary: string; unknowns: string[]; stages: Stage[] };
export type InputFile = {
  id: string;
  name: string;
  size: number;
  type: string;
  sha256: string;
  uploadedId?: string;
};
export type Message = {
  id: string;
  role: "user" | "facilitator" | "system";
  text: string;
  at: string;
};
export type ArtifactExport = {
  id: string;
  requestedFormat: OutputFormat;
  detectedFormat?: OutputFormat;
  formatVerified: boolean;
  status: "pending" | "ready" | "failed";
  errorCode?: string;
  file?: ArtifactFile & { sha256: string };
};
export type Artifact = {
  id: string;
  documentId: string;
  stageId: string;
  version: number;
  title: string;
  content: string;
  saved: boolean;
  savedAt?: string;
  approved?: boolean;
  /** Original file kept by the server (object storage); absent when it can't be downloaded whole. */
  file?: ArtifactFile;
  exports?: ArtifactExport[];
  review?: { projectId: string; producingRunId: string; artifactId: string; version: number; sourceSha256: string;
    state: "ready" | "needs_revision" | "research_blocked"; reasons: string[]; missing: string[]; sourceIds: string[]; reviewerAssignmentId?: string };
};
export type ArtifactFile = { name: string; sizeBytes: number | null; contentType: string; downloadUrl: string };
export type Usage = {
  inputTokens?: number;
  outputTokens?: number;
  requests?: number;
  computeSeconds?: number;
  cost?: number;
  currency?: string;
};
export type Run = {
  id: string;
  revision: number;
  errorCode?: string;
  retryAttemptId?: string;
  retryCount?: number;
  status: "queued" | "running" | "clarification" | "waiting_for_input" | "review" | "completed" | "failed" | "outcome_unknown";
  stageId: string;
  outputFormat: OutputFormat;
  question?: QuestionGroup;
  progress?: { stage: "interrupted" | "recovering" | "working"; attempt?: number; context_restored?: boolean };
  parentRunId?: string;
  sourceArtifactId?: string;
  facilitation?: true;
  facilitatorPlan?: FacilitatorPlan;
  workflowVersion?: 2;
  preliminaryAnalysis?: PreliminaryAnalysis;
  analysisId?: string | null;
  research?: Research;
  messages: Message[];
  artifacts: Artifact[];
  roleEvents?: RoleEvent[];
  usage?: Usage;
};
export type RoleEvent = { id: string; roleId: string; type: "role.started" | "role.completed" | "role.finished" | "role.failed"; at: string };
const PUBLIC_ROLE_NAMES: Record<string, string> = {
  architect: "Архитектор",
  cto: "Технический директор",
  dev: "Разработчик",
  facilitator: "Фасилитатор",
  keeper: "Хранитель знаний",
  test: "Тестировщик",
};
export function roleName(roleId: string): string {
  return Object.hasOwn(PUBLIC_ROLE_NAMES, roleId) ? PUBLIC_ROLE_NAMES[roleId] : ROLES.find(role => role.id === roleId)?.name || roleId;
}
export function roleEventLabel(type: RoleEvent["type"]): string {
  return {
    "role.started": "работа начата",
    "role.completed": "работа завершена",
    "role.failed": "ошибка при выполнении",
    "role.finished": "Работа роли завершилась · исход не сообщён",
  }[type];
}
export function latestRoleEvents(run?: Run): RoleEvent[] {
  // The snapshot's event order is authoritative; timestamps need not be monotonic.
  return [...new Map((run?.roleEvents || []).map(event => [event.roleId, event])).values()];
}
export type QuestionGroup = { id: string; questions: {
  text: string; header: string | null;
  options: { label: string; description: string | null }[];
  multi_select: boolean; allow_custom: boolean;
}[] };
export type AnswerValue = { selected: string[]; custom: string };
export type Approval = { receiptId: string; artifactId: string; version: number; approved: true; approvedAt: string; exportId?: string; outputFormat?: OutputFormat; sha256?: string };
export type Pending = {
  action: "start" | "answer" | "message" | "rework" | "approve" | "retry";
  id: string;
  body: Record<string, unknown>;
  targetId?: string;
  runId?: string;
  legacy?: boolean;
  rejected?: boolean;
};
export type Project = {
  id: string;
  title: string;
  goal: string;
  context: string;
  scenario: string;
  answers: string[];
  team: string[];
  teamNote: string;
  outputFormat: OutputFormat;
  stages: Stage[];
  files: InputFile[];
  createdAt: string;
  updatedAt: string;
  step: number;
  serverId?: string;
  workflow?: "facilitated";
  workflowVersion?: 2;
  persona?: "decision_owner" | "implementer";
  sourcePolicy?: "public_allowed" | "materials_only";
  workflowState?: WorkflowState;
  registeredTeam?: Team;
  teamPending?: TeamOperation;
  competenceDraft?: string;
  workflowPending?: WorkflowOperation;
  workflowDraft?: { optionsVersion: number; text: string };
  acceptedFacilitationRunId?: string;
  /** Original stage wording is frozen for the server's brief comparison. */
  preparationStages?: Stage[];
  run?: Run;
  runs?: Run[];
  approvals?: Record<string, Approval>;
  pending?: Pending;
  draftMessage: string;
  answerDraft?: { questionId: string; text?: string; answers?: Record<string, AnswerValue> };
};
const DEFAULT_DECISION_STAGES: Stage[] = [
  { id: "understand", title: "Разбор задачи", goal: "Факты, ограничения и открытые вопросы" },
  { id: "options", title: "Варианты решения", goal: "Варианты, источники и основания выбора" },
  { id: "result", title: "Итоговый результат", goal: "Решение, ограничения и следующий шаг" },
];
const DEFAULT_IMPLEMENTER_STAGES: Stage[] = [
  { id: "result", title: "Проверка технического решения", goal: "Подтверждённые условия, неизвестные и минимальный следующий тест" },
];
const copyStages = (stages: Stage[]) => stages.map(stage => ({ ...stage }));
export function projectPerspective(p: Project, implementer: boolean): Pick<Project, "team" | "stages"> {
  const defaultStages = implementer ? DEFAULT_DECISION_STAGES : DEFAULT_IMPLEMENTER_STAGES;
  const stagesUnedited = p.stages.length === defaultStages.length && p.stages.every(
    (stage, i) => stage.id === defaultStages[i].id && stage.title === defaultStages[i].title && stage.goal === defaultStages[i].goal,
  );
  const team = p.team.filter(role => role !== IMPLEMENTER_ROLE);
  if (implementer) team.push(IMPLEMENTER_ROLE);
  return {
    team,
    stages: stagesUnedited ? copyStages(implementer ? DEFAULT_IMPLEMENTER_STAGES : DEFAULT_DECISION_STAGES) : p.stages,
  };
}
export function newProject(): Project {
  const now = new Date().toISOString();
  return {
    id: crypto.randomUUID(),
    title: "",
    goal: "",
    context: "",
    scenario: "other",
    answers: ["", "", ""],
    team: ["researcher", "analyst", "editor"],
    teamNote: "",
    outputFormat: "md",
    stages: copyStages(DEFAULT_DECISION_STAGES),
    files: [],
    createdAt: now,
    updatedAt: now,
    step: 0,
    draftMessage: "",
  };
}
const obj = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): v is string => typeof v === "string";
const nonempty = (v: unknown): v is string => str(v) && v.trim().length > 0;
const outputFormat = (v: unknown): v is OutputFormat => v === "md" || v === "docx";
const count = (v: unknown) =>
  typeof v === "number" && Number.isFinite(v) && v >= 0;
// Only a same-origin backend download path may become a link.
const validFile = (f: unknown) =>
  obj(f) && nonempty(f.name) && str(f.contentType) &&
  (f.sizeBytes === null || count(f.sizeBytes)) &&
  str(f.downloadUrl) && /^\/api\/runs\/[\w-]+\/events\/\d+\/file$/.test(f.downloadUrl);
const validExportFile = (f: unknown) =>
  obj(f) && nonempty(f.name) && str(f.contentType) && count(f.sizeBytes) &&
  /^[0-9a-f]{64}$/.test(String(f.sha256)) && str(f.downloadUrl) &&
  /^\/api\/v2\/projects\/[\w-]+\/runs\/[\w-]+\/artifacts\/a\d+\/exports\/[\w-]+\/file$/.test(f.downloadUrl);
export const isWaiting = (run?: Run) => run?.status === "clarification" || run?.status === "waiting_for_input";
export const confirmationPending = (run?: Run) => run?.status === "outcome_unknown" && run.errorCode === "artifact_confirmation_pending";
export const shouldPollRun = (run?: Run) => Boolean(run && (confirmationPending(run) || (!isTerminal(run) && run.status !== "review")));
export const isTerminal = (run?: Run) => Boolean(run && ["completed", "failed", "outcome_unknown"].includes(run.status));
export const canRework = (run?: Run) => run?.status === "completed";
export function parseQuestion(v: unknown): QuestionGroup {
  if (!obj(v) || !nonempty(v.id) || !Array.isArray(v.questions) || !v.questions.length)
    throw new Error("Нет структурированных вопросов фасилитатора");
  for (const q of v.questions) {
    if (!obj(q) || !nonempty(q.text) || !(q.header === null || str(q.header)) ||
        typeof q.multi_select !== "boolean" || typeof q.allow_custom !== "boolean" || !Array.isArray(q.options) ||
        q.options.some(o => !obj(o) || !nonempty(o.label) || !(o.description === null || str(o.description))) ||
        new Set(q.options.map((o: unknown) => obj(o) ? o.label : undefined)).size !== q.options.length ||
        (!q.allow_custom && !q.options.length)) throw new Error("Некорректный вопрос фасилитатора");
  }
  if (new Set(v.questions.map((q: unknown) => obj(q) ? q.text : undefined)).size !== v.questions.length)
    throw new Error("Одинаковые тексты вопросов: ответы нельзя передать однозначно");
  return v as QuestionGroup;
}
export function buildAnswers(group: QuestionGroup, draft: Record<string, AnswerValue>): Record<string, string> {
  parseQuestion(group);
  return Object.fromEntries(group.questions.map(q => {
    const value = draft[q.text] || { selected: [], custom: "" };
    const custom = value.custom.trim();
    if (new Set(value.selected).size !== value.selected.length ||
        value.selected.some(v => !q.options.some(o => o.label === v)) ||
        (custom && !q.allow_custom) ||
        (!q.multi_select && value.selected.length + Number(Boolean(custom)) > 1))
      throw new Error("Ответ не соответствует вариантам вопроса");
    const parts = [...value.selected, ...(custom ? [custom] : [])];
    if (!parts.length) throw new Error("Ответьте на каждый вопрос фасилитатора");
    return [q.text, parts.join(", ")];
  }));
}
export function parseApproval(v: unknown, artifact: Artifact): Approval {
  if (!obj(v)) throw new Error("Сервис не подтвердил одобрение выбранной сохранённой версии");
  const exported = artifact.exports?.find(e => e.id === v.exportId);
  if ( !artifact.saved || !nonempty(v.receiptId) || v.artifactId !== artifact.id ||
      v.version !== artifact.version || v.approved !== true || !str(v.approvedAt) || !Number.isFinite(Date.parse(v.approvedAt)) ||
      (v.exportId !== undefined && (!exported || v.outputFormat !== exported.requestedFormat || v.sha256 !== exported.file?.sha256)))
    throw new Error("Сервис не подтвердил одобрение выбранной сохранённой версии");
  return v as Approval;
}
export function projectRuns(p: Project): Run[] {
  return [...new Map([...(p.runs || []), ...(p.run ? [p.run] : [])].map(r => [r.id, r])).values()];
}
export function projectArtifacts(p: Project): Artifact[] {
  return [...new Map(projectRuns(p).flatMap(r => r.artifacts).map(a => [a.id, a])).values()];
}
export function projectMessages(p: Project): Message[] {
  return [...new Map(projectRuns(p).flatMap(r => r.messages).map(m => [m.id, m])).values()];
}
export function artifactRunId(p: Project, artifactId: string): string | undefined {
  return projectRuns(p).find(r => r.artifacts.some(a => a.id === artifactId))?.id;
}
export function preferredArtifact(p: Project, stageId: string): Artifact | undefined {
  const artifacts = projectArtifacts(p);
  if (p.outputFormat !== "md") {
    const exported = artifacts
      .filter(a => a.exports?.some(e => e.requestedFormat === p.outputFormat && e.status === "ready" && e.formatVerified))
      .sort((a, b) => b.version - a.version)[0];
    if (exported) return exported;
  }
  return artifacts
    .filter(a => a.stageId === stageId)
    .sort((a, b) => b.version - a.version)[0];
}
export function approved(p: Project, a: Artifact): boolean {
  const receipt = p.approvals?.[a.id];
  if (!a.saved || !receipt || receipt.artifactId !== a.id || receipt.version !== a.version) return false;
  if (p.outputFormat === "md") return true;
  const exported = a.exports?.find(e => e.id === receipt.exportId);
  return Boolean(exported?.status === "ready" && exported.formatVerified && receipt.outputFormat === exported.requestedFormat && receipt.sha256 === exported.file?.sha256);
}
export function parseFacilitatorPlan(v: unknown): FacilitatorPlan {
  const text = (value: unknown, max: number) => nonempty(value) && value.length <= max &&
    !/CORETEAMS_(PLAN|QUESTION)/.test(value);
  if (!obj(v) || !text(v.summary, 4000) || !Array.isArray(v.unknowns) || v.unknowns.length > 32 ||
      v.unknowns.some(item => !text(item, 1000)) || !Array.isArray(v.stages) ||
      v.stages.length < 1 || v.stages.length > MAX_PLAN_STAGES ||
      v.stages.some(s => !obj(s) || !nonempty(s.id) || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(s.id) ||
        s.id === FACILITATION_STAGE || !text(s.title, 200) || !text(s.goal, 1000) ||
        (s.purpose !== undefined && !["understand", "options", "result", "additional"].includes(String(s.purpose)))) ||
      new Set(v.stages.map(s => s.id)).size !== v.stages.length)
    throw new Error("Сервис не подтвердил корректный план фасилитатора");
  return { summary: v.summary as string, unknowns: [...v.unknowns], stages: copyStages(v.stages) };
}
export function parseRun(v: unknown): Run {
  if (
    !obj(v) ||
    !nonempty(v.id) ||
    !Number.isInteger(v.revision) ||
    Number(v.revision) < 0 ||
    !["queued", "running", "clarification", "waiting_for_input", "review", "completed", "failed", "outcome_unknown"].includes(
      String(v.status),
    ) ||
    !nonempty(v.stageId) ||
    (v.outputFormat !== undefined && !outputFormat(v.outputFormat)) ||
    !Array.isArray(v.messages) ||
    !Array.isArray(v.artifacts)
  )
    throw new Error("Несовместимый ответ сервиса");
  if ((v.facilitation !== undefined && v.facilitation !== true) ||
      (v.facilitation === true && v.stageId !== FACILITATION_STAGE) ||
      (v.facilitatorPlan !== undefined && (v.facilitation !== true || v.status !== "completed")))
    throw new Error("Некорректный запуск подготовки");
  if ((v.workflowVersion !== undefined && (v.workflowVersion !== 2 || v.facilitation !== true)) ||
    (["research", "preliminaryAnalysis", "analysisId"].some(key => v[key] !== undefined) && v.workflowVersion !== 2))
    throw Error("Несовместимая версия подготовки");
  const research = v.research !== undefined ? parseResearch(v.research) : undefined;
  const preliminaryAnalysis = v.preliminaryAnalysis !== undefined ? parsePreliminaryAnalysis(v.preliminaryAnalysis, research) : undefined;
  const dependent = v.status === "completed" || isWaiting(v as Run);
  if (v.workflowVersion === 2 && ((dependent && !preliminaryAnalysis) ||
    (v.analysisId != null && (!preliminaryAnalysis || v.analysisId !== preliminaryAnalysis.id)) ||
    (dependent && v.analysisId !== preliminaryAnalysis?.id))) throw Error("Вопрос или план не связан с сохранённым разбором");
  const facilitatorPlan = v.facilitation === true && v.status === "completed"
    ? parseFacilitatorPlan(v.facilitatorPlan) : undefined;
  if (v.facilitation === true && v.artifacts.length)
    throw new Error("Подготовка не является результатом исполнения");
  const replacingQuestion = obj(v.progress) && ["interrupted", "recovering"].includes(String(v.progress.stage));
  const question = isWaiting(v as Run) && !(replacingQuestion && v.question == null) ? parseQuestion(v.question) : undefined;
  if (v.roleEvents !== undefined && (!Array.isArray(v.roleEvents) || v.roleEvents.some(e =>
    !obj(e) || !nonempty(e.id) || !nonempty(e.roleId) || !["role.started", "role.completed", "role.finished", "role.failed"].includes(String(e.type)) ||
    !str(e.at) || !Number.isFinite(Date.parse(e.at))) || new Set(v.roleEvents.map((e: unknown) => obj(e) ? e.id : undefined)).size !== v.roleEvents.length))
    throw new Error("Некорректные события исполнения ролей");
  if (v.progress !== undefined && (!obj(v.progress) || !["interrupted", "recovering", "working"].includes(String(v.progress.stage)) ||
      (v.progress.attempt !== undefined && (!Number.isInteger(v.progress.attempt) || Number(v.progress.attempt) < 1)) ||
      (v.progress.context_restored !== undefined && typeof v.progress.context_restored !== "boolean")))
    throw new Error("Некорректное состояние восстановления");
  if (isTerminal(v as Run) && v.progress && (obj(v.progress) && v.progress.stage) !== "working")
    throw new Error("Терминальный запуск не может продолжать восстановление");
  for (const field of ["parentRunId", "sourceArtifactId"])
    if (v[field] !== undefined && !nonempty(v[field])) throw new Error("Некорректная связь доработки");
  const messages = v.messages.map((m: unknown) => {
    if (
      !obj(m) ||
      !nonempty(m.id) ||
      !["user", "facilitator", "system"].includes(String(m.role)) ||
      !str(m.text) ||
      !str(m.at) ||
      !Number.isFinite(Date.parse(m.at))
    )
      throw new Error("Некорректное сообщение");
    return m as Message;
  });
  const artifacts = v.artifacts.map((a: unknown) => {
    if (
      !obj(a) ||
      !nonempty(a.id) ||
      !nonempty(a.stageId) ||
      !nonempty(a.documentId) ||
      !Number.isInteger(a.version) ||
      Number(a.version) < 1 ||
      !nonempty(a.title) ||
      !str(a.content) ||
      typeof a.saved !== "boolean" ||
      (a.approved !== undefined && typeof a.approved !== "boolean") ||
      (a.saved && (!str(a.savedAt) || !Number.isFinite(Date.parse(a.savedAt)))) ||
      (a.file !== undefined && !validFile(a.file))
    )
      throw new Error("Некорректная версия артефакта");
    if (a.review !== undefined) {
      const r = a.review;
      if (!obj(r) || !nonempty(r.projectId) || r.producingRunId !== v.id || r.artifactId !== a.id || r.version !== a.version ||
        !str(r.sourceSha256) || !/^[0-9a-f]{64}$/.test(r.sourceSha256) ||
        !["ready", "needs_revision", "research_blocked"].includes(String(r.state)) ||
        [r.reasons, r.missing, r.sourceIds].some(items => !Array.isArray(items) || items.length > 64 || !items.every(nonempty)) ||
        (r.reviewerAssignmentId !== undefined && !nonempty(r.reviewerAssignmentId)) ||
        (r.state === "ready" && (!r.reviewerAssignmentId || (r.reasons as string[]).length || (r.missing as string[]).length)))
        throw Error("Проверка результата не соответствует сохранённой версии");
    }
    if (a.exports !== undefined) {
      if (!Array.isArray(a.exports) || a.exports.some((e: unknown) =>
        !obj(e) || !nonempty(e.id) || !outputFormat(e.requestedFormat) ||
        (e.detectedFormat !== undefined && !outputFormat(e.detectedFormat)) ||
        typeof e.formatVerified !== "boolean" || !["pending", "ready", "failed"].includes(String(e.status)) ||
        (e.errorCode !== undefined && !nonempty(e.errorCode)) ||
        (e.file !== undefined && !validExportFile(e.file)) ||
        (e.status === "ready" && (!e.formatVerified || e.detectedFormat !== e.requestedFormat || !e.file))
      )) throw new Error("Некорректный экспорт артефакта");
      if (new Set(a.exports.map((e: unknown) => obj(e) ? e.id : undefined)).size !== a.exports.length)
        throw new Error("Дубли экспортов");
    }
    return a as Artifact;
  });
  if (
    new Set(artifacts.map((a) => a.id)).size !== artifacts.length ||
    new Set(
      artifacts.map(
        (a) => `${a.stageId}\u0000${a.documentId}\u0000${a.version}`,
      ),
    ).size !== artifacts.length ||
    new Set(messages.map((m) => m.id)).size !== messages.length
  )
    throw new Error("Дубли в ответе сервиса");
  let usage: Usage | undefined;
  if (v.usage !== undefined) {
    if (!obj(v.usage)) throw new Error("Некорректные замеры");
    usage = {};
    for (const field of [
      "inputTokens",
      "outputTokens",
      "requests",
      "computeSeconds",
      "cost",
    ] as const) {
      if (v.usage[field] !== undefined && v.usage[field] !== null) {
        if (!count(v.usage[field])) throw new Error("Некорректный замер");
        if (
          ["inputTokens", "outputTokens", "requests"].includes(field) &&
          !Number.isInteger(v.usage[field])
        )
          throw new Error("Счётчик должен быть целым");
        usage[field] = v.usage[field] as number;
      }
    }
    if (v.usage.currency !== undefined && v.usage.currency !== null) {
      if (!nonempty(v.usage.currency)) throw new Error("Некорректная валюта");
      usage.currency = v.usage.currency;
    }
    if (usage.cost !== undefined && !usage.currency)
      throw new Error("Затраты без валюты");
  }
  if (v.errorCode !== undefined && !nonempty(v.errorCode)) throw new Error("Некорректный код ошибки запуска");
  const retryResearch = v.status === "completed" && v.workflowVersion === 2 && v.facilitation === true &&
    Boolean(facilitatorPlan) && research && ["partial", "blocked"].includes(research.state) && research.reasons.length > 0;
  if (v.retryAttemptId !== undefined && ((v.status !== "failed" && !retryResearch) || !nonempty(v.retryAttemptId)))
    throw new Error("Некорректная попытка повтора");
  if (v.retryCount !== undefined && (!Number.isSafeInteger(v.retryCount) || Number(v.retryCount) < 1))
    throw new Error("Некорректное число повторов");
  return {
    id: v.id,
    revision: v.revision as number,
    ...(v.errorCode ? { errorCode: v.errorCode as string } : {}),
    ...(v.retryAttemptId ? { retryAttemptId: v.retryAttemptId as string } : {}),
    ...(v.retryCount ? { retryCount: v.retryCount as number } : {}),
    status: v.status as Run["status"],
    stageId: v.stageId,
    ...(v.facilitation === true ? { facilitation: true as const } : {}),
    ...(facilitatorPlan ? { facilitatorPlan } : {}),
    ...(v.workflowVersion === 2 ? { workflowVersion: 2 as const } : {}),
    ...(preliminaryAnalysis ? { preliminaryAnalysis } : {}),
    ...(v.analysisId !== undefined ? { analysisId: v.analysisId as string | null } : {}),
    ...(research ? { research } : {}),
    outputFormat: (v.outputFormat as OutputFormat | undefined) ?? "md",
    ...(question ? { question } : {}),
    ...(v.progress ? { progress: v.progress as Run["progress"] } : {}),
    ...(v.parentRunId ? { parentRunId: v.parentRunId as string } : {}),
    ...(v.sourceArtifactId ? { sourceArtifactId: v.sourceArtifactId as string } : {}),
    messages,
    artifacts,
    ...(v.roleEvents ? { roleEvents: v.roleEvents as RoleEvent[] } : {}),
    ...(usage ? { usage } : {}),
  };
}
function validateReviewChange(previous: Artifact["review"], incoming: Artifact["review"]) {
  if (!previous || !incoming || JSON.stringify(previous) === JSON.stringify(incoming)) return;
  if (["projectId", "producingRunId", "artifactId", "version", "sourceSha256"].some(key =>
    previous[key as keyof typeof previous] !== incoming[key as keyof typeof incoming]) || previous.reviewerAssignmentId || !incoming.reviewerAssignmentId)
    throw Error("Изменилась проверка сохранённой версии");
}
export function mergeRun(p: Project, run: Run): Project {
  if (run.preliminaryAnalysis?.sourceIds.some(id => id.startsWith("material:") &&
    !p.files.some(file => `material:${file.uploadedId}:${file.sha256}` === id))) throw Error("Разбор ссылается на неподтверждённый материал");
  if (run.artifacts.some(a => a.review && a.review.projectId !== p.serverId)) throw Error("Проверка результата относится к другому проекту");
  const historical = (p.runs || []).flatMap(r => r.artifacts);
  for (const a of run.artifacts) {
    const existing = historical.find(old => old.id === a.id);
    if (existing) {
      const withoutExports = (value: Artifact) => ({ ...value, exports: undefined, review: undefined });
      validateReviewChange(existing.review, a.review);
      if (JSON.stringify(withoutExports(a)) !== JSON.stringify(withoutExports(existing)))
        throw new Error("Изменилась историческая версия документа");
      const priorExports = new Map(existing.exports?.map(item => [item.id, item]) || []);
      for (const item of a.exports || []) {
        const old = priorExports.get(item.id);
        if (old && JSON.stringify(old) !== JSON.stringify(item)) throw new Error("Изменился исторический экспорт");
      }
    } else if (historical.some(old => a.documentId === old.documentId && a.stageId === old.stageId && a.version <= old.version))
      throw new Error("Версия не продолжает историю документа");
  }
  for (const m of run.messages) {
    const existing = (p.runs || []).flatMap(r => r.messages).find(old => old.id === m.id);
    if (existing && JSON.stringify(existing) !== JSON.stringify(m)) throw new Error("Изменено сообщение прежнего запуска");
  }
  if (
    (!(run.facilitation === true && run.stageId === FACILITATION_STAGE && p.workflow === "facilitated") &&
      !p.stages.some((s) => s.id === run.stageId)) ||
    run.artifacts.some((a) => !p.stages.some((s) => s.id === a.stageId))
  )
    throw new Error("Сервис вернул неизвестный этап");
  if (p.run && p.run.id !== run.id)
    throw new Error("Ответ относится к другому запуску");
  if (run.facilitation && p.workflow !== "facilitated") throw new Error("Подготовка не включена для проекта");
  if (p.run && run.facilitation !== p.run.facilitation) throw new Error("Изменился тип запуска");
  if (run.facilitatorPlan && (run.facilitatorPlan.stages.length !== p.stages.length ||
      run.facilitatorPlan.stages.some((s, i) => s.id !== p.stages[i].id)))
    throw new Error("План изменил согласованные ID этапов");
  if (run.outputFormat !== (run.facilitation ? "md" : p.outputFormat))
    throw new Error("Сервис изменил формат результата");
  if (p.run && run.revision < p.run.revision) return p;
  if (p.run && run.workflowVersion !== p.run.workflowVersion) throw Error("Изменилась версия подготовки");
  if (p.run) validatePreparationChange(p.run, run);
  const confirmationCorrection = confirmationPending(p.run) && run.revision > p.run!.revision &&
    (run.status === "completed" ||
      (run.status === "waiting_for_input" && Boolean(run.question)) ||
      confirmationPending(run) ||
      (run.status === "outcome_unknown" && run.errorCode === "artifact_confirmation_failed"));
  const retryTransition = p.run && ["failed", "completed"].includes(p.run.status) && Boolean(p.run.retryAttemptId) &&
    run.revision > p.run.revision && (run.retryCount ?? 0) > (p.run.retryCount ?? 0);
  const terminalChange = confirmationCorrection || retryTransition;
  if (isTerminal(p.run) && !terminalChange && (run.status !== p.run!.status || run.revision !== p.run!.revision))
    throw new Error("Завершённый Run нельзя переоткрыть или дополнять событиями");
  if (terminalChange && (run.stageId !== p.run!.stageId || run.parentRunId !== p.run!.parentRunId || run.sourceArtifactId !== p.run!.sourceArtifactId))
    throw new Error("Изменилась принадлежность запуска");
  const artifacts = new Map(p.run?.artifacts.map((a) => [a.id, a]) || []);
  for (const a of run.artifacts) {
    const old = artifacts.get(a.id);
    validateReviewChange(old?.review, a.review);
    if (
      old &&
      (old.documentId !== a.documentId ||
        old.version !== a.version ||
        old.stageId !== a.stageId ||
        old.content !== a.content ||
        old.title !== a.title)
    )
      throw new Error("Сервис попытался изменить уже существующую версию");
    const exports = new Map(old?.exports?.map(e => [e.id, e]) || []);
    for (const item of a.exports || []) {
      const previous = exports.get(item.id);
      if (previous && JSON.stringify(previous) !== JSON.stringify(item))
        throw new Error("Сервис изменил уже существующий экспорт");
      exports.set(item.id, item);
    }
    artifacts.set(a.id, { ...old, ...a, ...(old?.review && !a.review ? { review: old.review } : {}), ...(exports.size ? { exports: [...exports.values()] } : {}) });
  }
  const messages = new Map(p.run?.messages.map((m) => [m.id, m]) || []);
  const roleEvents = new Map(p.run?.roleEvents?.map(e => [e.id, e]) || []);
  for (const e of run.roleEvents || []) {
    const old = roleEvents.get(e.id);
    if (old && JSON.stringify(old) !== JSON.stringify(e)) throw new Error("Изменено событие исполнения роли");
    roleEvents.set(e.id, e);
  }
  for (const m of run.messages) {
    const old = messages.get(m.id);
    if (old && (old.text !== m.text || old.role !== m.role))
      throw new Error("Сервис изменил сообщение в истории");
    messages.set(m.id, m);
  }
  if (isTerminal(p.run) && !terminalChange && (run.errorCode !== p.run!.errorCode || run.retryAttemptId !== p.run!.retryAttemptId ||
      run.retryCount !== p.run!.retryCount || JSON.stringify([...artifacts.values()].map(a => ({ ...a, review: undefined }))) !== JSON.stringify(p.run!.artifacts.map(a => ({ ...a, review: undefined }))) ||
      JSON.stringify([...messages.values()]) !== JSON.stringify(p.run!.messages) ||
      run.stageId !== p.run!.stageId || JSON.stringify(run.usage) !== JSON.stringify(p.run!.usage) ||
      JSON.stringify(run.facilitatorPlan) !== JSON.stringify(p.run!.facilitatorPlan) ||
      JSON.stringify(run.preliminaryAnalysis) !== JSON.stringify(p.run!.preliminaryAnalysis) ||
      JSON.stringify(run.research) !== JSON.stringify(p.run!.research) || run.analysisId !== p.run!.analysisId ||
      JSON.stringify(run.progress) !== JSON.stringify(p.run!.progress) ||
      JSON.stringify([...roleEvents.values()]) !== JSON.stringify(p.run!.roleEvents || []) ||
      run.parentRunId !== p.run!.parentRunId || run.sourceArtifactId !== p.run!.sourceArtifactId))
    throw new Error("История закрытого Run изменилась");
  return {
    ...p,
    run: {
      ...run,
      artifacts: [...artifacts.values()],
      messages: [...messages.values()],
      ...(roleEvents.size ? { roleEvents: [...roleEvents.values()] } : {}),
    },
    updatedAt: new Date().toISOString(),
  };
}
// Receipt observation must follow a successful durable draft write, never a stale response.
export function persistRunReceipt(p: Project, run: Run, persist: (next: Project) => boolean, observe: (projectId: string, run: Run) => void): boolean {
  const next = mergeRun(p, run);
  if (next === p || !persist(next)) return false;
  observe(p.id, next.run!);
  return true;
}
export function mergeWorkflowProject(p: Project, state: WorkflowState, incoming?: Run): Project {
  if (p.workflowVersion !== 2) throw Error("Состояние не относится к версии проекта");
  const workflowState = mergeWorkflow(p.workflowState, state);
  if (workflowState !== state) return p;
  let next: Project = { ...p, workflowState };
  if (state.phase !== "preparation" && state.preparationRunId && !p.acceptedFacilitationRunId) {
    const preparation = projectRuns(p).find(r => r.id === state.preparationRunId);
    if (!preparation?.facilitatorPlan || preparation.preliminaryAnalysis?.id !== state.analysisId)
      throw Error("Состояние не связано с подготовкой проекта");
    next = { ...next, acceptedFacilitationRunId: preparation.id, preparationStages: p.preparationStages || copyStages(p.stages),
      stages: copyStages(preparation.facilitatorPlan.stages) };
  }
  if (incoming) {
    if (incoming.id !== state.activeRunId && !(state.activeRunId === null && (incoming.id === p.run?.id ||
      state.history.some(item => item.type === "phase_completed" && item.runId === incoming.id))))
      throw Error("Запуск не соответствует состоянию задачи");
    if (p.run?.id !== incoming.id) {
      if (p.run && !isTerminal(p.run)) throw Error("Прежний запуск ещё не завершён");
      next = { ...next, runs: projectRuns(p), run: undefined };
    }
    next = mergeRun(next, incoming);
  }
  return next;
}
export function restartFacilitation(p: Project): Project {
  const run = p.run;
  if (p.workflow !== "facilitated" || !run?.facilitation ||
      !["completed", "failed"].includes(run.status) || p.pending ||
      projectRuns(p).some(r => !r.facilitation))
    throw new Error("Уточнение доступно только после завершения подготовки, до исполнения");
  return { ...p, runs: projectRuns(p), run: undefined, step: 0,
    stages: copyStages(p.preparationStages || p.stages), preparationStages: undefined,
    acceptedFacilitationRunId: undefined, answerDraft: undefined, draftMessage: "" };
}
export function acceptFacilitatorPlan(p: Project): Project {
  const run = p.run;
  if (p.workflow !== "facilitated" || !run?.facilitation || run.status !== "completed" ||
      !run.facilitatorPlan || p.pending) throw new Error("Сначала дождитесь готового плана фасилитатора");
  return { ...p, acceptedFacilitationRunId: run.id,
    preparationStages: p.preparationStages || copyStages(p.stages), stages: copyStages(run.facilitatorPlan.stages) };
}
export function executionPayload(p: Project) {
  const run = p.run;
  if (p.workflow !== "facilitated" || !run?.facilitation || run.status !== "completed" ||
      !run.facilitatorPlan || p.acceptedFacilitationRunId !== run.id || p.pending || !p.team.length)
    throw new Error("Исполнение требует принятого плана и выбранной команды");
  return { ...projectPayload(p), stageId: run.facilitatorPlan.stages[0].id,
    facilitationRunId: run.id, files: p.files };
}
export function mergeExecution(p: Project, run: Run, facilitationRunId: string): Project {
  if (!p.run?.facilitation || p.run.id !== facilitationRunId ||
      p.acceptedFacilitationRunId !== facilitationRunId || p.run.status !== "completed" ||
      run.facilitation || run.id === facilitationRunId || projectRuns(p).some(r => r.id === run.id) ||
      run.stageId !== p.run.facilitatorPlan?.stages[0].id || run.parentRunId || run.sourceArtifactId)
    throw new Error("Сервис не подтвердил переход от подготовки к работе");
  return mergeRun({ ...p, runs: projectRuns(p), run: undefined }, run);
}
export function mergeRework(p: Project, run: Run, parentRunId: string, sourceArtifactId: string): Project {
  const parent = p.run;
  const source = projectArtifacts(p).find(a => a.id === sourceArtifactId);
  if (!parent || parent.id !== parentRunId || !canRework(parent) || !source?.saved ||
      run.id === parent.id || projectRuns(p).some(r => r.id === run.id) ||
      run.parentRunId !== parentRunId || run.sourceArtifactId !== sourceArtifactId)
    throw new Error("Сервис не подтвердил связь нового Run с доработкой");
  // Validate against ALL closed runs before adding the new current attempt.
  return mergeRun({ ...p, runs: projectRuns(p), run: undefined }, run);
}
export function latest(artifacts: Artifact[], stageId: string) {
  return artifacts
    .filter((a) => a.stageId === stageId)
    .sort((a, b) => b.version - a.version)[0];
}
export function readProjects(value: string | null): Project[] {
  if (value === null) return [];
  const data: unknown = JSON.parse(value);
  if (!obj(data) || (data.version !== 2 && data.version !== 3) || !Array.isArray(data.projects))
    throw new Error("Неизвестный формат черновиков");
  return data.projects.map((v: unknown) => {
    if (
      !obj(v) ||
      !nonempty(v.id) ||
      !str(v.title) ||
      !str(v.goal) ||
      !str(v.context) ||
      !str(v.scenario) ||
      !Array.isArray(v.answers) ||
      v.answers.length !== 3 ||
      !v.answers.every(str) ||
      !Array.isArray(v.team) ||
      !v.team.every(str) ||
      !str(v.teamNote) ||
      (v.outputFormat !== undefined && !outputFormat(v.outputFormat)) ||
      !Array.isArray(v.stages) ||
      v.stages.length === 0 ||
      !Array.isArray(v.files) ||
      !Number.isInteger(v.step) ||
      Number(v.step) < 0 ||
      Number(v.step) > 4 ||
      !str(v.createdAt) ||
      !str(v.updatedAt) ||
      !str(v.draftMessage)
    )
      throw new Error("Некорректный черновик");
    if (
      v.stages.some(
        (s: unknown) =>
          !obj(s) || !nonempty(s.id) || !str(s.title) || !str(s.goal),
      ) ||
      new Set(v.stages.map((s: unknown) => obj(s) ? s.id : undefined)).size !== v.stages.length
    )
      throw new Error("Некорректный план");
    if (
      v.files.some(
        (f: unknown) =>
          !obj(f) ||
          !nonempty(f.id) ||
          !str(f.name) ||
          !count(f.size) ||
          !str(f.type) ||
          !str(f.sha256) ||
          (f.uploadedId !== undefined && !nonempty(f.uploadedId)),
      )
    )
      throw new Error("Некорректные материалы");
    if (v.serverId !== undefined && !nonempty(v.serverId))
      throw new Error("Некорректный ID проекта");
    if (
      v.pending !== undefined &&
      (!obj(v.pending) ||
        !nonempty(v.pending.id) ||
        !["start", "answer", "message", "rework", "approve", "retry"].includes(
          String(v.pending.action),
        ) ||
        !obj(v.pending.body) ||
        (v.pending.targetId !== undefined && !str(v.pending.targetId)) ||
        (v.pending.runId !== undefined && !nonempty(v.pending.runId)) ||
        (v.pending.legacy !== undefined && typeof v.pending.legacy !== "boolean") ||
        (v.pending.rejected !== undefined && typeof v.pending.rejected !== "boolean"))
    )
      throw new Error("Некорректный запрос");
    if (
      v.answerDraft !== undefined &&
      (!obj(v.answerDraft) ||
        !nonempty(v.answerDraft.questionId) ||
        (v.answerDraft.text !== undefined && !str(v.answerDraft.text)) ||
        (v.answerDraft.answers !== undefined && (!obj(v.answerDraft.answers) ||
          Object.values(v.answerDraft.answers).some(a => !obj(a) || !Array.isArray(a.selected) || !a.selected.every(str) || !str(a.custom)))))
    )
      throw new Error("Некорректный черновик ответа");
    if (v.workflow !== undefined && v.workflow !== "facilitated") throw new Error("Неизвестный путь проекта");
    if (v.acceptedFacilitationRunId !== undefined && !nonempty(v.acceptedFacilitationRunId))
      throw new Error("Некорректное принятие плана");
    if (v.preparationStages !== undefined && (!Array.isArray(v.preparationStages) ||
        v.preparationStages.length !== v.stages.length || v.preparationStages.some((s, i) =>
          !obj(s) || s.id !== (v.stages as Stage[])[i].id || !nonempty(s.title) || !nonempty(s.goal))))
      throw new Error("Некорректные исходные этапы");
    if (v.workflowVersion !== undefined && (v.workflowVersion !== 2 || v.workflow !== "facilitated" ||
      !["decision_owner", "implementer"].includes(String(v.persona)) || !["public_allowed", "materials_only"].includes(String(v.sourcePolicy))))
      throw Error("Некорректная версия пути проекта");
    if ((v.workflowState !== undefined || v.workflowPending !== undefined) && v.workflowVersion !== 2) throw Error("Состояние не относится к версии проекта");
    if (v.workflowState !== undefined) v.workflowState = parseWorkflow(v.workflowState);
    if (v.registeredTeam !== undefined) v.registeredTeam = parseTeam(v.registeredTeam);
    if (v.competenceDraft !== undefined && !str(v.competenceDraft)) throw Error("Некорректный черновик компетенции");
    if (v.teamPending !== undefined && (!obj(v.teamPending) || !nonempty(v.teamPending.requestId) || !nonempty(v.teamPending.competence) || v.teamPending.competence.length > 200 ||
      v.teamPending.source !== "team_note" || v.teamPending.intent !== "add")) throw Error("Некорректный запрос участника");
    if (v.workflowPending !== undefined) v.workflowPending = parseWorkflowOperation(v.workflowPending);
    if (v.workflowDraft !== undefined && (!obj(v.workflowDraft) || !Number.isSafeInteger(v.workflowDraft.optionsVersion) || Number(v.workflowDraft.optionsVersion) < 1 || !str(v.workflowDraft.text)))
      throw Error("Некорректное уточнение вариантов");
    const p = v as Project;
    p.outputFormat = outputFormat(v.outputFormat) ? v.outputFormat : "md";
    const migrateRun = (r: unknown): Run => {
      if (!obj(r)) return parseRun(r);
      const q = r.question;
      const upgraded = data.version === 2 && obj(q) && !q.questions && nonempty(q.text)
        ? { ...r, question: { id: q.id, questions: [{ text: q.text, header: null, options: [], multi_select: false, allow_custom: true }] } } : r;
      return parseRun(upgraded);
    };
    if (p.run) p.run = migrateRun(p.run);
    if (p.runs !== undefined) {
      if (!Array.isArray(p.runs)) throw new Error("Некорректная история запусков");
      p.runs = p.runs.map(migrateRun);
      if (new Set(p.runs.map(r => r.id)).size !== p.runs.length || p.runs.some(r => r.id === p.run?.id)) throw new Error("Дубли запусков");
    }
    for (let i = 0; i < (p.runs?.length || 0); i++)
      mergeRun({ ...p, runs: p.runs!.slice(0, i), run: undefined }, p.runs![i]);
    if (p.run) mergeRun(p, p.run);
    if (p.acceptedFacilitationRunId) {
      const preparation = projectRuns(p).find(r => r.id === p.acceptedFacilitationRunId);
      if (p.workflow !== "facilitated" || !preparation?.facilitation || preparation.status !== "completed" ||
          !preparation.facilitatorPlan || !p.preparationStages ||
          JSON.stringify(p.stages) !== JSON.stringify(preparation.facilitatorPlan.stages))
        throw new Error("Принятый план не соответствует подготовке");
    }
    if (data.version === 2 && p.pending) p.pending = { ...p.pending, legacy: true };
    if (p.approvals !== undefined) {
      if (!obj(p.approvals)) throw new Error("Некорректные подтверждения одобрения");
      for (const [id, receipt] of Object.entries(p.approvals)) {
        const a = projectArtifacts(p).find(a => a.id === id);
        if (!a) throw new Error("Неизвестная одобренная версия");
        parseApproval(receipt, a);
      }
    }
    return p;
  });
}
export const MAX_PLAN_STAGES = 12;
export function projectPayload(p: Project) {
  if (p.stages.length < 1 || p.stages.length > MAX_PLAN_STAGES)
    throw new Error(`В плане должно быть от 1 до ${MAX_PLAN_STAGES} этапов. Измените план перед запуском.`);
  return {
    clientProjectId: p.id,
    ...(p.workflow ? { workflow: p.workflow } : {}),
    ...(p.workflowVersion === 2 ? { workflowVersion: 2, persona: p.persona, sourcePolicy: p.sourcePolicy } : {}),
    title: p.title,
    goal: p.goal,
    context: p.context,
    scenario: p.scenario,
    // Keep decision-owner answers in the local draft if the perspective was switched.
    // The implementer receives live, run-scoped questions instead of the preparation form.
    answers: p.team.includes(IMPLEMENTER_ROLE) ? ["", "", ""] : p.answers,
    team: p.team,
    teamNote: p.teamNote,
    outputFormat: p.outputFormat,
    stages: p.preparationStages || p.stages,
  };
}
export function exampleProject(): Project {
  const p = newProject();
  p.id = "example-coffee";
  p.title = "Стоит ли открыть кофейню у университета?";
  p.goal = "Выбрать первый шаг проверки идеи до аренды помещения";
  p.context =
    "Учебный пример: небольшая команда, ограниченный бюджет. Пока нет подтверждённых данных о спросе.";
  p.answers = [
    "Понять, что проверить до вложений",
    "Будущие посетители университета",
    "Не арендовать помещение до проверки спроса",
  ];
  p.step = 4;
  p.run = {
    id: "example-run",
    revision: 2,
    status: "review",
    stageId: "options",
    outputFormat: "md",
    usage: undefined,
    messages: [
      {
        id: "e1",
        role: "user",
        text: "Хочу открыть кофейню, но сначала проверить, нужна ли она рядом с университетом.",
        at: "2026-10-01T10:00:00Z",
      },
      {
        id: "e2",
        role: "facilitator",
        text: "В этом учебном примере сначала отделим факты от предположений. Какое решение вы пока не хотите принимать?",
        at: "2026-10-01T10:01:00Z",
      },
      {
        id: "e3",
        role: "user",
        text: "Не хочу подписывать аренду, пока не понятен спрос.",
        at: "2026-10-01T10:02:00Z",
      },
      {
        id: "e4",
        role: "facilitator",
        text: "Откройте «Варианты решения» слева. Справа можно сравнить версии артефакта и написать замечание. Все данные здесь учебные, CTF не запускался.",
        at: "2026-10-01T10:03:00Z",
      },
    ],
    artifacts: [
      {
        id: "e-a1",
        documentId: "map",
        stageId: "understand",
        version: 1,
        title: "Карта исходных данных",
        content:
          "# Что известно\nИдея кофейни рядом с университетом. Есть ограничение по бюджету.\n# Что предстоит проверить\n- Поток посетителей и время визитов\n- Существующие альтернативы\n- Причины выбора места\n# Граница примера\nЭто учебный документ. Интервью и поиск источников не проводились.",
        saved: false,
        approved: true,
      },
      {
        id: "e-a2",
        documentId: "plan",
        stageId: "options",
        version: 1,
        title: "План проверки спроса",
        content:
          "# Первый вариант\nСначала поговорить с потенциальными посетителями.\n# Открытый вопрос\nКак отличить интерес к идее от готовности покупать?\n# Статус\nУчебная версия v1, не вывод CTF.",
        saved: false,
      },
      {
        id: "e-a3",
        documentId: "plan",
        stageId: "options",
        version: 2,
        title: "План проверки спроса",
        content:
          "# Проверка до аренды\n1. Сформулировать проверяемую гипотезу.\n2. Спросить о последних реальных покупках кофе.\n3. Подготовить небольшой тест с реальным предложением после согласования.\n# Критерий решения\nЧисловой порог нужно согласовать до теста.\n# Источники и ограничения\nЭто пример структуры. Реальные ответы, цены и подтверждённые источники отсутствуют.",
        saved: false,
      },
    ],
  };
  p.run!.artifacts.push({
    id: "e-a4",
    documentId: "interview",
    stageId: "options",
    version: 1,
    title: "Вопросы для проверки",
    content:
      "# Пример вопросов\n- Расскажите о последней покупке кофе рядом с университетом.\n- Как вы выбирали место и что мешало?\n- Каким способом вы решили бы эту задачу сейчас?\n# Граница\nЭто учебный список. Интервью ещё не проводились.",
    saved: false,
  });
  return p;
}
