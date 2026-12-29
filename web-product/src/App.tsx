import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  ApiError, CtfApi, recoverRejectedOperation, assertDraftCurrent, draftStorageChanged,
  type ProductCapabilities,
} from "./api.ts";
import { FacilitatorQuestions } from "./FacilitatorQuestions.tsx";
import { PreliminaryAnalysisPanel, SourceEvidencePanel } from "./PreparationPanels.tsx";
import { WorkflowPanel } from "./WorkflowPanel.tsx";
import { RegisteredTeamPanel, RegisteredTeamSummary, TeamUpdate } from "./RegisteredTeamPanel.tsx";
import { MessageMarkdown } from "./MessageMarkdown.tsx";
import { workflowActionBody, workflowStatus, type WorkflowState, type WorkflowAction } from "./workflow.ts";
import { CsvSkillPanel } from "./CsvSkillPanel.tsx";
import { ImplementerSkillPanel } from "./ImplementerSkillPanel.tsx";
import { ResultDownload } from "./ResultDownload.tsx";
import { csvSkillTarget } from "./csvSkill.ts";
import {
  IDENTITY,
  KEY,
  ROLES,
  IMPLEMENTER_ROLE,
  QUESTIONS,
  exampleProject,
  latest,
  mergeRun,
  mergeWorkflowProject,
  persistRunReceipt,
  mergeRework,
  mergeExecution,
  acceptFacilitatorPlan,
  restartFacilitation,
  executionPayload,
  FACILITATION_STAGE,
  projectArtifacts,
  projectMessages,
  projectRuns,
  latestRoleEvents,
  roleName,
  roleEventLabel,
  artifactRunId,
  preferredArtifact,
  approved,
  canRework,
  isWaiting,
  shouldPollRun,
  newProject,
  projectPayload,
  projectPerspective,
  MAX_PLAN_STAGES,
  readProjects,
  type Project,
  type Pending,
  type Run,
  type Artifact,
} from "./domain.ts";
import { getFile, keepFile, removeFile } from "./files.ts";
import { JourneyPanel } from "./JourneyPanel.tsx";
import { JourneyRecorder, accountJourneyKey, type EventName, type Fields } from "./journey.ts";
import type { User } from "./auth.tsx";
import { LegacyProjects } from "./LegacyProjects.tsx";
import { BrandMark } from "./BrandMark.tsx";

// By default the same-origin CoreTeams backend serves contract V2 at /api/v2; the session
// cookie comes from signing in to the main interface.
const api = new CtfApi(
  import.meta.env.VITE_CTF_API_URL || new URL("/api/v2", window.location.origin).href,
  import.meta.env.VITE_CTF_V2_ENABLED !== "false",
);
const labels = {
  queued: "Запуск в очереди",
  running: "Команда работает",
  clarification: "Нужен ваш ответ",
  waiting_for_input: "Нужен ваш ответ",
  review: "Результат на проверке",
  completed: "Работа завершена",
  failed: "Запуск завершился ошибкой",
  outcome_unknown: "Исход запуска неизвестен — проверьте результат",
};
const STEP_NAMES = ["Задача и материалы", "Вопросы", "Команда", "План"];
const TOUR = [
  {
    title: "Начните с решения, которое вам нужно",
    body: "Например: хочу открыть кофейню у университета, но не знаю, что проверить до аренды. Добавьте факты, ссылки, расчёты или заметки. Идеальная формулировка не нужна.",
    detail:
      "Вы передаёте контекст. Он остаётся рядом с обсуждением и результатами.",
  },
  {
    title: "Фасилитатор задаёт уточняющие вопросы",
    body: "Какое решение вы пока не готовы принимать? Для кого нужен результат? Какие ограничения важно соблюдать? Ответы помогают не подменять вашу задачу предположением.",
    detail:
      "Вы отвечаете одному фасилитатору, а не управляете каждым AI-агентом.",
  },
  {
    title: "Посмотрите и измените состав команды",
    body: "Исследователь собирает основания. Аналитик сравнивает варианты. Предметный специалист проверяет риски. Редактор объединяет выводы. Вы можете исключить роль или указать недостающую экспертизу.",
    detail:
      "Это AI-роли. Они не означают участие реальных людей. Доступность ролей должен подтвердить CTF.",
  },
  {
    title: "Согласуйте этапы и ожидаемые результаты",
    body: "Сначала карта задачи, затем варианты решения, затем итоговый документ. Проверьте границы, добавьте этап или уточните результат. Работа запускается отдельно после вашего подтверждения.",
    detail: "В рабочем пространстве каждый этап имеет свои артефакты и версии.",
  },
  {
    title: "Проверяйте результат и возвращайтесь к версиям",
    body: "Слева выбирайте этап. По центру обсуждайте вопросы и замечания. Справа открывайте артефакты, сравнивайте версии и подтверждайте подходящий результат.",
    detail:
      "Далее можно открыть готовый учебный пример. Это статический образец пути, не выполненная работа CTF.",
  },
];
function initial(key: string) {
  try {
    const raw = localStorage.getItem(key);
    return { projects: readProjects(raw), raw, issue: "" };
  } catch {
    return {
      projects: [] as Project[],
      raw: null,
      issue:
        "Не удалось прочитать черновики. Существующие данные не перезаписаны. Проверьте хранилище браузера.",
    };
  }
}
function bytes(n: number) {
  return n < 1024
    ? `${n} Б`
    : n < 1048576
      ? `${(n / 1024).toFixed(1)} КБ`
      : `${(n / 1048576).toFixed(1)} МБ`;
}
function downloadText(a: Artifact) {
  const link = document.createElement("a"),
    url = URL.createObjectURL(
      new Blob([a.content], { type: "text/markdown;charset=utf-8" }),
    );
  link.href = url;
  link.download = `coreteams-${a.stageId.replace(/[^a-z0-9_-]/gi, "_")}-v${a.version}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
export function App({ user, onLogout }: { user: User; onLogout: () => void }) {
  // Drafts are kept per account: another user of this browser does not see them.
  const storageKey = `${KEY}:${user.id}`;
  const [study] = useState(
    () =>
      new JourneyRecorder({
        getItem: (key) => window.localStorage.getItem(key),
        setItem: (key, value) => window.localStorage.setItem(key, value),
      }, undefined, undefined, accountJourneyKey(user.id)),
  );
  const [loaded] = useState(() => initial(storageKey)),
    [projects, setProjects] = useState(loaded.projects),
    [issue, setIssue] = useState(loaded.issue);
  const projectsRef = useRef(projects),
    rawRef = useRef(loaded.raw),
    busyRef = useRef(false);
  const [view, setView] = useState<"home" | "tour" | "onboard" | "workspace">(
      "home",
    ),
    [activeId, setActiveId] = useState<string>(),
    [sample, setSample] = useState(false),
    [tourStep, setTourStep] = useState(0),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [notice, setNotice] = useState(""),
    [capabilities, setCapabilities] = useState<ProductCapabilities>({
      outputFormats: { md: true, docx: false },
    });
  const [capabilityRequest, setCapabilityRequest] = useState(0);
  const [loadingCapabilities, setLoadingCapabilities] = useState(api.available);
  const [stageId, setStageId] = useState("understand"),
    [stageChosen, setStageChosen] = useState(false),
    [documentId, setDocumentId] = useState(""),
    [artifactId, setArtifactId] = useState(""),
    [sideTab, setSideTab] = useState<"artifacts" | "team" | "usage">(
      "artifacts",
    ),
    [preview, setPreview] = useState<{ name: string; text: string } | null>(
      null,
    ),
    [poll, setPoll] = useState(true);
  const previewOpener = useRef<HTMLElement | null>(null);
  const threadRef = useRef<HTMLDivElement>(null);
  const [example] = useState(exampleProject);
  const p = sample ? example : projects.find((x) => x.id === activeId);
  const block = busy || Boolean(issue);
  const run = p?.run;
  const currentRoleEvents = latestRoleEvents(run);
  const studyContext = useRef({ projectId: p?.id, sample });
  studyContext.current = { projectId: p?.id, sample };
  function track(name: EventName, fields: Fields = {}, dedupe?: string) {
    if (!sample) study.record(name, { projectId: p?.id, ...fields }, dedupe);
  }
  function observeRun(projectId: string, incoming: Run) {
    const session = study.active();
    if (
      sample ||
      !session ||
      session.phase === "baseline" ||
      (session.projectId && session.projectId !== projectId)
    )
      return;
    study.record(
      "run_received",
      { projectId, runId: incoming.id },
      incoming.id,
    );
    study.record(
      "run_status",
      { projectId, runId: incoming.id, status: incoming.status },
      `${incoming.id}:${incoming.revision}`,
    );
    if (incoming.usage)
      study.record(
        "usage_received",
        { projectId, runId: incoming.id, ...incoming.usage },
        `${incoming.id}:${incoming.revision}`,
      );
    for (const artifact of incoming.artifacts) {
      if (artifact.saved)
        study.record(
          "artifact_saved",
          {
            projectId,
            runId: incoming.id,
            artifactId: artifact.id,
            stageId: artifact.stageId,
          },
          artifact.id,
        );
    }
    if (incoming.status === "running" && study.active()?.mode === "active")
      study.mode("wait");
    else if (incoming.status !== "running" && study.active()?.mode === "wait")
      study.mode("active");
  }
  useEffect(() => {
    if (!api.available) return;
    let active = true;
    api.capabilities()
      .then(value => {
        if (active) setCapabilities(value);
      })
      .catch(() => {
        // Keep any previously confirmed formats; retry is available at the result.
      })
      .finally(() => {
        if (active) setLoadingCapabilities(false);
      });
    return () => {
      active = false;
    };
  }, [capabilityRequest]);
  function retryCapabilities() {
    setLoadingCapabilities(true);
    setCapabilityRequest(previous => previous + 1);
  }
  useEffect(() => {
    api.onMetric = (name, fields) => {
      const context = studyContext.current;
      if (!context.sample)
        study.record(name, { projectId: context.projectId, ...fields });
    };
    const timer = setInterval(() => study.checkpoint(), 5000);
    const hidden = () => {
      if (document.hidden && study.active()?.phase !== "baseline")
        study.mode("pause");
    };
    const leave = () => study.mode("unobserved");
    document.addEventListener("visibilitychange", hidden);
    window.addEventListener("pagehide", leave);
    return () => {
      leave(); // Account logout/unmount ends observation; remount recovers as paused.
      api.onMetric = undefined;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", hidden);
      window.removeEventListener("pagehide", leave);
    };
  }, [study]);
  useEffect(() => {
    if (sample) {
      study.record("sample_viewed");
      return;
    }
    if (view === "tour") study.record("guide_viewed", { step: tourStep });
    if (view === "onboard" && p) track("preparation_step", { step: p.step });
    if (view === "workspace" && p) {
      track("workspace_entered", {}, `${p.id}:${run?.id || "draft"}`);
      if (isWaiting(run) && run?.question)
        track(
          "clarification_shown",
          { runId: run.id, questionId: run.question.id },
          run.question.id,
        );
    }
  }, [view, tourStep, p?.id, p?.step, run?.id, run?.question?.id, sample]);
  function save(next: Project[]) {
    if (issue) return false;
    try {
      if (localStorage.getItem(storageKey) !== rawRef.current) {
        setIssue(
          "Черновики изменились в другой вкладке. Обновите страницу перед продолжением.",
        );
        return false;
      }
      const raw = JSON.stringify({ version: 3, projects: next });
      localStorage.setItem(storageKey, raw);
      rawRef.current = raw;
      projectsRef.current = next;
      setProjects(next);
      return true;
    } catch {
      setIssue(
        "Не удалось записать черновик. Проверьте место и разрешение браузера. Файлы не отправлялись автоматически.",
      );
      return false;
    }
  }
  function update(next: Project) {
    return save(
      projectsRef.current.map((x) =>
        x.id === next.id ? { ...next, updatedAt: new Date().toISOString() } : x,
      ),
    );
  }
  function patch(changes: Partial<Project>) {
    if (!p || sample) return;
    if (update({ ...p, ...changes })) {
      if (changes.team) track("team_changed", { count: changes.team.length });
      if (changes.stages)
        track(
          "plan_changed",
          { count: changes.stages.length },
          `${p.id}:plan-${changes.stages.length}`,
        );
    }
  }
  function startProject() {
    const draft = newProject();
    // New projects use V2; existing projects keep their persisted version.
    const versioned = api.available && new URLSearchParams(window.location.search).get("workflow") !== "1";
    const next: Project = { ...draft, ...(api.available ? { workflow: "facilitated" as const } : {}),
      ...(versioned ? { workflowVersion: 2 as const, persona: "decision_owner" as const, sourcePolicy: "materials_only" as const,
        stages: draft.stages.map(stage => ({ ...stage, purpose: stage.id as "understand" | "options" | "result" })) } : {}) };
    if (save([next, ...projectsRef.current])) {
      study.record("project_created", { projectId: next.id });
      setSample(false);
      setActiveId(next.id);
      setView("onboard");
      setStageId(next.stages[0].id);
      setStageChosen(false);
      setArtifactId("");
      setError("");
      setNotice("");
    }
  }
  function begin() {
    try {
      if (localStorage.getItem(`${KEY}:learned`) === "true") {
        startProject();
        return;
      }
    } catch {
      /* The guide remains available if browser storage is unavailable. */
    }
    setTourStep(0);
    setView("tour");
    setSample(false);
  }
  function finishTour() {
    try {
      localStorage.setItem(`${KEY}:learned`, "true");
    } catch {
      /* Remembering tour completion is optional; startProject reports draft storage failures. */
    }
    startProject();
  }
  function openProject(project: Project) {
    study.record("project_reopened", { projectId: project.id });
    setActiveId(project.id);
    setSample(false);
    setView(project.step === 4 ? "workspace" : "onboard");
    setStageId(project.run?.stageId || project.stages[0].id);
    setStageChosen(false);
    setArtifactId("");
    setDocumentId("");
    setSideTab("artifacts");
    setError("");
    setNotice("");
    setPoll(true);
  }
  function home() {
    if (busy) return;
    if (view === "workspace") track("workspace_left", { runId: run?.id });
    setSample(false);
    setView("home");
    setError("");
    setNotice("");
  }
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (draftStorageChanged(e.key, storageKey))
        setIssue(
          "Черновики изменились в другой вкладке. Обновите страницу перед продолжением.",
        );
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [storageKey]);
  function requireCurrentDraft() {
    try { assertDraftCurrent(localStorage, storageKey, rawRef.current); }
    catch (e) {
      setIssue(e instanceof Error ? e.message : "Не удалось проверить черновики");
      throw e;
    }
  }
  function working(flag: boolean) {
    busyRef.current = flag;
    setBusy(flag);
  }
  async function upload(files: FileList | null) {
    if (!p || !files || sample || block || p.run || p.pending) return;
    working(true);
    setError("");
    const kept = [];
    try {
      for (const file of Array.from(files))
        kept.push(await keepFile(p.id, file));
      if (!update({ ...p, files: [...p.files, ...kept] })) {
        for (const f of kept) await removeFile(p.id, f.id);
      } else track("file_added", { count: kept.length });
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось добавить материалы",
      );
    } finally {
      working(false);
    }
  }
  async function inspectFile(id: string) {
    if (!p) return;
    previewOpener.current = document.activeElement as HTMLElement;
    try {
      const f = p.files.find((f) => f.id === id)!;
      const blob = await getFile(p.id, id);
      const isText =
        /\.(txt|md|csv|json|tsv)$/i.test(f.name) || /^text\//i.test(f.type);
      setPreview({
        name: f.name,
        text: isText
          ? await blob.slice(0, 16000).text()
          : `${f.name}\n${bytes(f.size)}\nФайл сохранён полностью в этом браузере. Предпросмотр этого формата не встроен. Разбор содержимого требует подключённого CTF. ${f.uploadedId ? "Получение файла сервером подтверждено." : "Файл ещё не передан сервису."}`,
      });
    } catch (e) {
      setError(String(e));
    }
  }
  useEffect(() => {
    if (!preview) return;
    const close =
      document.querySelector<HTMLButtonElement>(".file-modal button");
    close?.focus();
    const keys = (e: KeyboardEvent) => {
      if (e.key === "Escape") setPreview(null);
      if (e.key === "Tab") {
        e.preventDefault();
        close?.focus();
      }
    };
    document.addEventListener("keydown", keys);
    return () => {
      document.removeEventListener("keydown", keys);
      previewOpener.current?.focus();
    };
  }, [preview]);
  async function deleteFile(id: string) {
    if (!p || sample || block || p.run || p.pending) return;
    try {
      if (update({ ...p, files: p.files.filter((f) => f.id !== id) })) {
        await removeFile(p.id, id);
        track("file_removed", { count: 1 });
      }
    } catch (e) {
      setError(String(e));
    }
  }
  async function perform(
    action: Pending["action"],
    body: Record<string, unknown>,
    targetId?: string,
  ) {
    if (!p || sample || block || busyRef.current) return;
    setError("");
    setNotice("");
    if (!api.available) {
      track("request_failed", { status: "unavailable" });
      setError(
        "CTF пока не подключён. Ваши материалы, ответы, команда и план сохранены локально. Это не запуск AI-команды.",
      );
      return;
    }
    let next = { ...p };
    const pending = next.pending || {
      action,
      id: crypto.randomUUID(),
      body,
      targetId,
      runId: action === "approve" && targetId ? artifactRunId(next, targetId) : next.run?.id,
    };
    if (pending.legacy || pending.action === "message" || pending.rejected) {
      setError("Этот запрос нельзя повторить автоматически: устаревший формат или вопрос. Перечитайте состояние; прежние данные сохранены.");
      return;
    }
    if (!next.pending && pending.action === "answer" && (!isWaiting(next.run) || next.run?.question?.id !== pending.body.questionId || next.run?.progress?.stage === "interrupted" || next.run?.progress?.stage === "recovering")) {
      setError("Вопрос изменился или временно недоступен. Обновите статус; прежний ответ не отправлен.");
      return;
    }
    next.pending = pending;
    if (pending.action === "start" && next.workflow === "facilitated") next.step = 4;
    if (!update(next)) return;
    if (pending.action === "answer")
      track(
        "answer_sent",
        { runId: next.run?.id, requestId: pending.id },
        pending.id,
      );
    if (pending.action === "rework")
      track(
        "message_submitted",
        { runId: next.run?.id, requestId: pending.id },
        pending.id,
      );
    if (
      study.active()?.phase !== "baseline" &&
      study.active()?.projectId === p.id &&
      study.active()?.mode === "active"
    )
      study.mode("wait");
    working(true);
    try {
      let result: Run;
      requireCurrentDraft();
      if (pending.action === "start") {
        if (!next.serverId) {
          next.serverId = await api.create(pending.body, `${next.id}:create`);
          if (!update(next))
            throw new Error(
              "Нельзя сохранить ID сервера: продолжение остановлено",
            );
        }
        const serverId = next.serverId;
        if (!serverId) throw new Error("Нет подтверждённого ID проекта");
        for (const file of next.files.filter((f) => !f.uploadedId)) {
          const blob = await getFile(next.id, file.id);
          requireCurrentDraft();
          const uploadedId = await api.upload(
            serverId,
            file.id,
            file.name,
            blob,
            file.sha256,
            requireCurrentDraft,
          );
          next = {
            ...next,
            files: next.files.map((f) =>
              f.id === file.id ? { ...f, uploadedId } : f,
            ),
          };
          if (!update(next))
            throw new Error("Нельзя сохранить подтверждение загрузки");
        }
        requireCurrentDraft();
        result = await api.run(
          `projects/${encodeURIComponent(serverId)}/runs`,
          { ...pending.body, fileIds: next.files.map((f) => f.uploadedId) },
          pending.id,
        );
      } else if (pending.action === "rework") {
        if (!next.serverId || !canRework(next.run) || next.run?.id !== pending.runId)
          throw new Error("Для доработки нужен подтверждённый завершённый запуск");
        result = await api.run(`projects/${encodeURIComponent(next.serverId)}/runs`, pending.body, pending.id);
      } else if (pending.action === "approve") {
        const artifact = projectArtifacts(next).find(a => a.id === pending.targetId);
        if (!next.serverId || !artifact || !pending.runId) throw new Error("Нет сохранённой версии для одобрения");
        const receipt = await api.approve(
          `projects/${encodeURIComponent(next.serverId)}/runs/${encodeURIComponent(pending.runId)}/artifacts/${encodeURIComponent(artifact.id)}/approve`,
          pending.body, pending.id, artifact,
        );
        const current = projectsRef.current.find(x => x.id === next.id) || next;
        if (!update({ ...current, pending: undefined, approvals: { ...current.approvals, [artifact.id]: receipt } }))
          throw new Error("Подтверждение одобрения не сохранено в браузере");
        track("artifact_accepted", { runId: pending.runId, artifactId: artifact.id }, artifact.id);
        setNotice("Сервер подтвердил одобрение конкретной версии. Закрытый запуск и содержимое документа не изменены.");
        return;
      } else {
        if (!next.serverId || !next.run)
          throw new Error("Нет подтверждённого запуска");
        if (next.run.id !== pending.runId) throw new Error("Запрос относится к другому запуску");
        const prefix = `projects/${encodeURIComponent(next.serverId)}/runs/${encodeURIComponent(next.run.id)}`;
        result = await api.run(`${prefix}/${pending.action === "retry" ? "retry" : "answers"}`, pending.body, pending.id);
        if (result.id !== next.run.id)
          throw new Error("Ответ относится к другому запуску");
      }
      const current = projectsRef.current.find((x) => x.id === next.id) || next;
      const withServer = { ...current, serverId: next.serverId, files: next.files };
      next = pending.action === "rework"
        ? mergeRework(withServer, result, pending.runId!, String(pending.body.sourceArtifactId))
        : pending.action === "start" && typeof pending.body.facilitationRunId === "string"
          ? mergeExecution(withServer, result, pending.body.facilitationRunId)
          : mergeRun(withServer, result);
      if (pending.action === "start" && next.workflow === "facilitated") {
        next.step = 4;
        setView("workspace");
        setStageId(result.stageId);
        setStageChosen(false);
      }
      next.pending = undefined;
      next.draftMessage = "";
      next.answerDraft = undefined;
      if (!update(next)) throw new Error("Ответ не сохранён в браузере");
      if (pending.action === "rework") setArtifactId("");
      observeRun(next.id, result);
      if (pending.action === "answer")
        track(
          "answer_acknowledged",
          { runId: result.id, requestId: pending.id },
          pending.id,
        );
      if (pending.action === "rework")
        track(
          "message_acknowledged",
          { runId: result.id, requestId: pending.id },
          pending.id,
        );
      setPoll(true);
      setNotice(
        "Ответ сервиса получен. Сохранение каждого артефакта подтверждается отдельно.",
      );
    } catch (e) {
      if (study.active()?.phase !== "baseline" && study.active()?.projectId === p.id && study.active()?.mode === "wait") study.mode("active");
      if (pending.action === "answer" && e instanceof ApiError && e.code === "unknown_fork" && e.status && e.status >= 400 && e.status < 500) {
        // A definite rejection, unlike timeout, makes this answer safe NOT to replay.
        const current = projectsRef.current.find(x => x.id === next.id) || next;
        update({ ...current, pending: { ...pending, rejected: true } });
        try {
          requireCurrentDraft();
          const fresh = await api.run(`projects/${encodeURIComponent(next.serverId!)}/runs/${encodeURIComponent(pending.runId!)}`);
          const latestProject = projectsRef.current.find(x => x.id === next.id) || current;
          if (update({ ...mergeRun(latestProject, fresh), pending: undefined, answerDraft: undefined })) observeRun(next.id, fresh);
          setError("Прежний вопрос отклонён как устаревший. Загружено текущее состояние; заполните актуальные вопросы заново. Старый ответ не отправлен.");
        } catch {
          setError("Вопрос устарел (unknown_fork). Не удалось перечитать состояние. Нажмите «Обновить статус»; старый ответ не будет повторён.");
        }
        track("operation_failed", { requestId: pending.id, status: "unknown_fork" });
        return;
      }
      if (
        study.active()?.phase !== "baseline" &&
        study.active()?.projectId === p.id &&
        study.active()?.mode === "wait"
      )
        study.mode("active");
      const current = projectsRef.current.find(x => x.id === next.id) || next;
      const recovered = recoverRejectedOperation(current, pending.id, e);
      const rejected = recovered !== current && update(recovered);
      track("operation_failed", {
        requestId: pending.id,
        status: rejected ? "rejected" : "unconfirmed",
      });
      if (rejected) {
        const failure = e as ApiError;
        setError(failure.status === 503 || failure.code === "retry_not_available" ? failure.message :
          `Сервис отклонил запрос (${failure.status}). Исправьте вводные или ответ и отправьте заново. Данные сохранены. ID запроса: ${pending.id}`);
        return;
      }
      setError(
        `${e instanceof Error ? e.message : "Не удалось обработать ответ"} ID запроса: ${pending.id}`,
      );
    } finally {
      working(false);
    }
  }
  async function receiveWorkflow(project: Project, state: WorkflowState, clearPending = false) {
    const prefix = `projects/${encodeURIComponent(project.serverId!)}/runs/`;
    let current = projectsRef.current.find(x => x.id === project.id) || project;
    if (state.revision < (current.workflowState?.revision ?? 0)) return;
    const completedId = [...state.history].reverse().find(item => item.type === "phase_completed" && typeof item.runId === "string")?.runId;
    const targetRunId = state.activeRunId || (typeof completedId === "string" ? completedId : current.run?.id);
    // Capture the closed prior phase before installing a new authoritative active Run.
    if (targetRunId && current.run && targetRunId !== current.run.id) {
      const closed = await api.run(`${prefix}${encodeURIComponent(current.run.id)}`);
      requireCurrentDraft();
      current = mergeRun(projectsRef.current.find(x => x.id === project.id) || current, closed);
    }
    const incoming = targetRunId ? await api.run(`${prefix}${encodeURIComponent(targetRunId)}`) : undefined;
    const registeredTeam = await api.team(project.serverId!);
    requireCurrentDraft();
    const latest = projectsRef.current.find(x => x.id === project.id) || current;
    if (state.revision < (latest.workflowState?.revision ?? 0)) return;
    if (!clearPending && (latest.workflowPending || latest.teamPending)) return;
    // Keep the freshly confirmed closed run while retaining edits made during awaits.
    if (current.run && latest.run?.id === current.run.id) current = { ...latest, run: current.run };
    else current = latest;
    let next = mergeWorkflowProject(current, state, incoming);
    if (registeredTeam.revision >= (current.registeredTeam?.revision ?? 0)) next = { ...next, registeredTeam };
    if (clearPending) next = { ...next, workflowPending: undefined, ...(state.optionsVersion !== project.workflowState?.optionsVersion || state.clarifications ? { workflowDraft: undefined } : {}) };
    if (!update(next)) throw Error("Состояние задачи не сохранено в браузере");
    if (incoming) observeRun(next.id, incoming);
    if (incoming && incoming.id !== project.run?.id) { setStageId(incoming.stageId); setStageChosen(false); }
  }
  async function addTeamAgent() {
    if (!p?.serverId || p.workflowVersion !== 2 || block || sample || busyRef.current || p.pending || p.workflowPending) return;
    const operation = p.teamPending || { competence: (p.competenceDraft || "").trim(), requestId: crypto.randomUUID(), source: "team_note" as const, intent: "add" as const };
    if (!operation.competence) return;
    if (!p.teamPending && !update({ ...p, teamPending: operation })) return;
    working(true); setError("");
    try {
      requireCurrentDraft();
      const registeredTeam = await api.addTeamAgent(p.serverId, operation);
      requireCurrentDraft();
      const current = projectsRef.current.find(x => x.id === p.id) || p;
      if (!update({ ...current, registeredTeam, teamPending: undefined, competenceDraft: "" })) throw Error("Запрос участника не сохранён");
      setNotice("Запрос участника сохранён. Доступность подтвердит реестр исполнителя.");
    } catch (e) {
      if (e instanceof ApiError && e.status && [400, 403, 404, 409, 422].includes(e.status)) {
        const current = projectsRef.current.find(x => x.id === p.id) || p;
        update({ ...current, teamPending: undefined });
      }
      setError(e instanceof Error ? e.message : "Регистрация участника не подтверждена");
    } finally { working(false); }
  }
  async function performWorkflow(action: WorkflowAction) {
    if (!p?.serverId || p.workflowVersion !== 2 || !p.workflowState || sample || block || busyRef.current || p.pending) return;
    setError("");
    let operation = p.workflowPending;
    try {
      operation ||= { id: crypto.randomUUID(), body: workflowActionBody(p.workflowState, action) };
      if (!p.workflowPending && !update({ ...p, workflowPending: operation })) return;
      working(true);
      requireCurrentDraft();
      const state = await api.workflowAction(p.serverId, operation);
      await receiveWorkflow(p, state, true);
      setPoll(true);
      setNotice("Решение подтверждено сервером и сохранено в браузере.");
    } catch (e) {
      if (e instanceof ApiError && e.status && [400, 403, 404, 409, 422].includes(e.status)) {
        const current = projectsRef.current.find(x => x.id === p.id) || p;
        if (update({ ...current, workflowPending: undefined })) {
          try { await receiveWorkflow(current, await api.workflow(p.serverId)); } catch { /* Preserve existing state and draft on refresh failure. */ }
        }
      }
      setError(`${e instanceof Error ? e.message : "Состояние не подтверждено"}. Сохранённый запрос при повторе использует прежний ID и данные.`);
    } finally { working(false); }
  }
  useEffect(() => {
    if (sample || p?.workflowVersion !== 2 || !p.serverId || !run || issue || p.workflowPending || p.pending) return;
    let active = true, inFlight = false;
    const refreshState = async () => {
      if (!active || inFlight || busyRef.current) return;
      inFlight = true;
      try {
        const state = await api.workflow(p.serverId!);
        if (active && !busyRef.current) await receiveWorkflow(p, state);
      } catch (e) { if (active) setError(e instanceof Error ? e.message : "Состояние не обновлено"); }
      finally { inFlight = false; }
    };
    void refreshState();
    const timer = setInterval(() => { void refreshState(); }, 2500);
    return () => { active = false; clearInterval(timer); };
  }, [p?.id, p?.serverId, p?.workflowVersion, Boolean(p?.workflowPending), Boolean(p?.pending), run?.id, sample, issue]);
  async function refresh() {
    if (!p?.serverId || !run || sample || busyRef.current || issue) return;
    setError("");
    try {
      if (p.workflowVersion === 2) { await receiveWorkflow(p, await api.workflow(p.serverId)); return; }
      const nextRun = await api.run(
        `projects/${encodeURIComponent(p.serverId)}/runs/${encodeURIComponent(run.id)}`,
      );
      if (nextRun.id !== run.id) throw new Error("Другой ID запуска");
      const current = projectsRef.current.find((x) => x.id === p.id);
      if (current) {
        const merged = mergeRun(current, nextRun);
        if (current.pending?.rejected) { merged.pending = undefined; merged.answerDraft = undefined; }
        if (update(merged)) observeRun(current.id, nextRun);
      }
      setPoll(true);
    } catch (e) {
      setPoll(false);
      setError(
        `Статус не обновлён: ${e instanceof Error ? e.message : String(e)}. Можно проверить вручную.`,
      );
    }
  }
  async function downloadZip() {
    if (!p?.serverId || !run || !a?.saved || sample || block) return;
    working(true);
    setError("");
    try {
      const blob = await api.zip(
          `projects/${encodeURIComponent(p.serverId)}/runs/${encodeURIComponent(artifactRunId(p, a.id)!)}/artifacts/${encodeURIComponent(a.id)}/zip`,
        ),
        url = URL.createObjectURL(blob),
        link = document.createElement("a");
      link.href = url;
      link.download = `coreteams-v${a.version}.zip`;
      link.click();
      track("zip_download_handed", { runId: artifactRunId(p, a.id), artifactId: a.id });
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setNotice(
        "ZIP получен с сервера и передан браузеру. Сохранение на диске выполняет браузер.",
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось скачать ZIP");
    } finally {
      working(false);
    }
  }
  useEffect(() => {
    if (
      sample ||
      !api.available ||
      p?.workflowVersion === 2 ||
      !p?.serverId ||
      !run ||
      !shouldPollRun(run) ||
      p.pending ||
      !poll ||
      issue
    )
      return;
    let stopped = false,
      inFlight = false;
    const timer = setInterval(async () => {
      if (stopped || busyRef.current || inFlight) return;
      inFlight = true;
      try {
        const incoming = await api.run(
          `projects/${encodeURIComponent(p.serverId!)}/runs/${encodeURIComponent(run.id)}`,
        );
        if (stopped) return;
        if (incoming.id !== run.id) throw new Error("Другой ID запуска");
        const current = projectsRef.current.find((x) => x.id === p.id);
        if (current) persistRunReceipt(current, incoming, update, observeRun);
      } catch (e) {
        if (!stopped) {
          setPoll(false);
          setError(
            `Автообновление остановлено: ${e instanceof Error ? e.message : String(e)}. Проверьте статус вручную.`,
          );
        }
      } finally {
        inFlight = false;
      }
    }, 2500);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [
    p?.id,
    p?.serverId,
    run?.id,
    run?.status,
    Boolean(p?.pending),
    sample,
    poll,
    issue,
  ]);
  const facilitated = p?.workflow === "facilitated";
  const preparing = facilitated && (!run || run.facilitation === true);
  const preparationRun = p && [...projectRuns(p)].reverse().find(r => r.facilitation);
  const planAccepted = Boolean(preparationRun && p?.acceptedFacilitationRunId === preparationRun.id);
  const navigationStages = p ? (facilitated
    ? [{ id: FACILITATION_STAGE, title: "Разбор с фасилитатором", goal: "Подготовить и согласовать план" }, ...p.stages]
    : p.stages) : [];
  const selectedStage = navigationStages.find((s) => s.id === stageId) || navigationStages[0];
  const artifacts = p ? projectArtifacts(p) : [];
  const preferred = p && selectedStage && !stageChosen
    ? preferredArtifact(p, selectedStage.id)
    : undefined;
  const displayStage = p?.stages.find((s) => s.id === preferred?.stageId) || selectedStage;
  const stageArtifacts = artifacts.filter((a) => a.stageId === displayStage?.id);
  const documents = Array.from(
    new Map(stageArtifacts.map((a) => [a.documentId, a])).values(),
  );
  const activeDocument =
    documents.find((d) => d.documentId === documentId) ||
    documents.find((d) => d.documentId === preferred?.documentId) ||
    documents[0];
  const versions =
    stageArtifacts
      .filter((a) => a.documentId === activeDocument?.documentId)
      .sort((a, b) => b.version - a.version) || [];
  const a = versions.find((a) => a.id === artifactId) ||
    versions.find((item) => item.id === preferred?.id) ||
    versions[0];
  const skillTarget = !sample && p && a ? csvSkillTarget(p, a) : undefined;
  const isImplementer = Boolean(p?.team.includes(IMPLEMENTER_ROLE));
  const ResultSkillPanel = isImplementer ? ImplementerSkillPanel : CsvSkillPanel;
  const answerDraft = p?.answerDraft?.questionId === run?.question?.id
    ? p?.answerDraft?.answers || (p?.answerDraft?.text && run?.question?.questions.length === 1
      ? { [run.question.questions[0].text]: { selected: [], custom: p.answerDraft.text } } : {}) : {};
  const questionReady = isWaiting(run) && run?.progress?.stage !== "interrupted" && run?.progress?.stage !== "recovering";
  const phase = p?.workflowState?.phase;
  const hasPlan = Boolean(preparationRun?.facilitatorPlan);
  const nextAction = p?.workflowState?.nextAction;
  const teamSizeAtStart = phase === "plan_accepted" ? p?.registeredTeam?.agents.length : undefined;
  // The comparison endpoint may include a diagnostic immediately before the
  // final system notice. Never borrow an explanation from an earlier retry.
  const beforeFailure = run?.status === "failed" && run.errorCode === "workflow_phase_invalid"
    ? run.messages.at(-2) : undefined;
  useLayoutEffect(() => {
    const thread = threadRef.current;
    if (!thread || view !== "workspace" || !phase || sample) return;
    // Keep the new decision in view inside the conversation. Polls and typing
    // must not move either the page or a user reading an older message.
    const decision =
      phase === "awaiting_clarifications" ? "[data-testid='confirm-without-clarifications']" :
      phase === "preparation" && hasPlan ? "[data-testid='accept-facilitator-plan']" :
      nextAction === "start_work" ? "[data-testid='workflow-start-work']" : undefined;
    const selector =
      run?.status === "failed" ? "[data-run-failure]" :
      questionReady ? ".facilitator-question" :
      decision ?? (phase === "preparation" ? "[data-testid='preliminary-analysis']" : ".workflow-panel");
    const target = thread.querySelector<HTMLElement>(selector);
    if (!target) return;
    const rect = target.getBoundingClientRect();
    const top = thread.getBoundingClientRect().top;
    const offset = selector === decision
      ? rect.bottom - top - thread.clientHeight + 16
      : rect.top - top - 12;
    thread.scrollTop += offset;
    if (selector === decision && !document.activeElement?.matches("textarea, input, select")) {
      // On narrow layouts there are two scroll containers. Align the whole
      // panel in the page so both the input and its active action are visible.
      const panel = thread.closest<HTMLElement>(".conversation");
      const primary = phase === "awaiting_clarifications"
        ? thread.querySelector<HTMLElement>(".workflow-panel .actions .primary") : null;
      const visible = panel && panel.offsetHeight < window.innerHeight ? panel : primary ?? target;
      visible.scrollIntoView({ block: "nearest", behavior: "instant" });
    }
  }, [view, p?.id, sample, phase, nextAction, run?.id, run?.status, run?.question?.id, questionReady, hasPlan, teamSizeAtStart]);
  useEffect(() => {
    if (!sample && view === "workspace" && sideTab === "artifacts" && a) {
      track(
        "result_shown",
        { runId: p ? artifactRunId(p, a.id) : undefined, artifactId: a.id, stageId: a.stageId },
        a.id,
      );
      track("artifact_viewed", {
        runId: p ? artifactRunId(p, a.id) : undefined,
        artifactId: a.id,
        stageId: a.stageId,
      });
    }
  }, [view, p?.id, sample, sideTab, a?.id]);
  const onboarding = view === "onboard" && p && !sample;
  const inProject = Boolean(p) && !sample && (view === "onboard" || view === "workspace");
  const prepLocked = Boolean(p?.run || p?.pending);
  const preparationStep = isImplementer && p?.step === 1 ? 2 : (p?.step ?? 0);
  const preparationNumber = isImplementer && preparationStep > 1 ? preparationStep : preparationStep + 1;
  const answeredCount = p ? p.answers.findIndex((x) => !x.trim()) : 0;
  // Questions open one at a time; an already answered later question stays visible.
  const lastAnswered = p
    ? p.answers.reduce((last, x, i) => (x.trim() ? i : last), -1)
    : -1;
  const visibleQuestions = !p
    ? 0
    : answeredCount === -1
      ? QUESTIONS.length
      : Math.max(answeredCount, lastAnswered) + 1;
  const statusLine = sample
    ? "Учебный пример · CTF не запускался"
    : p?.workflowState ? workflowStatus(p.workflowState, run?.status)
    : run?.facilitation
      ? run.status === "completed" ? "План готов · исполнение не запущено" : `Подготовка · ${labels[run.status]}`
      : run
      ? labels[run.status]
      : p?.step === 4
        ? "Работа ещё не запущена"
        : "Черновик в этом браузере";
  const nextStep = !p
    ? ""
    : preparationStep === 0
      ? "Назовите проект и опишите задачу"
      : preparationStep === 1
        ? answeredCount === -1
          ? "Посмотреть и выбрать команду"
          : "Ответьте на вопрос фасилитатора"
        : preparationStep === 2
          ? "Проверьте состав команды"
          : "Согласуйте этапы и результаты";
  function goToStep(i: number) {
    if (!p || block || (isImplementer && i === 1)) return;
    if (i === 4) {
      setView("workspace");
      setStageId(run?.stageId || p.stages[0].id);
      setStageChosen(false);
      setSideTab("artifacts");
      return;
    }
    if (view === "workspace") track("workspace_left", { runId: run?.id });
    patch({ step: i });
    setView("onboard");
  }
  function team() {
    if (p?.workflowVersion === 2) return <RegisteredTeamPanel team={p.registeredTeam} run={run}
      disabled={block || Boolean(p.pending) || Boolean(p.workflowPending)} pending={Boolean(p.teamPending)} draft={p.competenceDraft || ""}
      onDraft={competenceDraft => patch({ competenceDraft })} onAdd={() => { void addTeamAgent(); }} />;
    if (preparing && !planAccepted) return <p className="muted">Сначала дождитесь плана фасилитатора и примите его. Затем выберите роли для исполнения.</p>;
    return (
      <>
        <div className="team-list">
          <article className="team-role-row fixed">
            <span className="team-role-number" aria-hidden>
              ✳
            </span>
            <div>
              <strong>Фасилитатор</strong>
              <p>Связывает работу ролей и обсуждает с вами вопросы и результаты.</p>
            </div>
          </article>
          {ROLES.filter((r) => p?.team.includes(r.id)).map((r, i) => (
            <article className="team-role-row" key={r.id}>
              <span className="team-role-number" aria-hidden>
                {String(i + 1).padStart(2, "0")}
              </span>
              <div>
                <strong>{r.name}</strong>
                <p>{r.purpose}</p>
                <small>Результат: {r.output}</small>
              </div>
            </article>
          ))}
        </div>
        {p?.teamNote ? (
          <p className="note">Ваше уточнение: {p.teamNote}</p>
        ) : null}
        <p className="muted">
          {sample
            ? "Состав учебного примера. CTF не запускался."
            : "Планируемые AI-роли выбраны пользователем. Назначение сервисом не подтверждено; события исполнения ниже показаны отдельно."}
        </p>
        {!sample ? (
          <div className="role-evidence">
            <h3>Исполнение по событиям сервиса</h3>
            {p && projectRuns(p).some((r) => r.roleEvents?.length) ? (
              <ul>
                {projectRuns(p).flatMap((r) =>
                  (r.roleEvents || []).map((e) => (
                    <li key={`${r.id}:${e.id}`}>
                      {roleName(e.roleId)}: {roleEventLabel(e.type)}
                      <small> · {new Date(e.at).toLocaleString("ru")}</small>
                    </li>
                  )),
                )}
              </ul>
            ) : (
              <p className="muted">
                Подтверждённых событий ролей пока нет. Выбор команды и названия
                ролей в запросе не доказывают их исполнение.
              </p>
            )}
          </div>
        ) : null}
      </>
    );
  }
  function fileList() {
    return (
      <ul className="files">
        {p?.files.map((f) => (
          <li key={f.id}>
            <button className="file-link" onClick={() => inspectFile(f.id)}>
              <span className="file-icon" aria-hidden>
                ▤
              </span>
              <span>
                {f.name}
                <small>
                  {bytes(f.size)} ·{" "}
                  {f.uploadedId
                    ? "Сервис получил файл"
                    : "Полный файл в этом браузере"}
                </small>
              </span>
            </button>
            {!sample && !p.run && !p.pending ? (
              <button
                className="icon-btn"
                disabled={block}
                onClick={() => deleteFile(f.id)}
                aria-label={`Убрать ${f.name}`}
              >
                ×
              </button>
            ) : null}
          </li>
        ))}
      </ul>
    );
  }
  function stageNav() {
    if (!p) return null;
    return (
      <nav className="nav-list" aria-label="Этапы работы">
        {navigationStages.map((s, i) => {
          const preparation = facilitated && s.id === FACILITATION_STAGE;
          const result = latest(artifacts, s.id);
          const ids = new Set(
            artifacts.filter((a) => a.stageId === s.id).map((a) => a.documentId),
          );
          const phaseApproved =
            ids.size > 0 &&
            [...ids].every((id) => {
              const version = artifacts
                .filter((a) => a.stageId === s.id && a.documentId === id)
                .sort((a, b) => b.version - a.version)[0];
              return version && (sample ? version.approved : approved(p, version));
            });
          const active = selectedStage?.id === s.id;
          return (
            <button
              key={s.id}
              className={`nav-button stage-nav${active ? " active" : ""}${phaseApproved ? " done" : ""}`}
              onClick={() => {
                setStageId(s.id);
                setStageChosen(true);
                setDocumentId("");
                setArtifactId("");
                setSideTab("artifacts");
              }}
              aria-current={active ? "step" : undefined}
            >
              <span className="nav-num">
                {phaseApproved ? "✓" : i + 1}
              </span>
              <span className="nav-text">
                <strong>{s.title}</strong>
                <small>
                  {preparation
                    ? planAccepted ? "План принят" : preparationRun?.status === "completed" ? "План готов · ждёт принятия" : preparationRun ? labels[preparationRun.status] : "Не начат"
                    : result
                    ? phaseApproved
                      ? "Последние версии согласованы"
                      : result.saved ? `Сохранено · документов: ${ids.size}` : `Ожидает сохранения · документов: ${ids.size}`
                    : facilitated && run?.status === "completed" && !run.facilitation
                      ? "Нет сохранённого результата"
                      : run?.stageId === s.id
                        ? labels[run.status]
                        : "Планируется"}
                </small>
              </span>
            </button>
          );
        })}
      </nav>
    );
  }
  return (
    <>
      <a className="skip" href="#main">
        Перейти к содержимому
      </a>
      <div className={`shell${view === "workspace" ? " workspace-app" : ""}`}>
        <aside className="sidebar" aria-label="Навигация по проекту">
          <button className="brand" onClick={home} disabled={busy}>
            <BrandMark />
            <span>coreteams</span>
          </button>
          <button
            className={`projects-link${view === "home" ? " active" : ""}`}
            onClick={home}
            disabled={busy}
          >
            Мои проекты <span>{projects.length}</span>
          </button>
          {inProject && p ? (
            <div className="sidebar-group">
              <p className="sidebar-caption">{facilitated ? "Задача и рабочее пространство" : "Подготовка проекта"}</p>
              <nav className="nav-list" aria-label="Подготовка проекта">
                {NAV_STEPS.map((name, i) => {
                  if ((facilitated && i !== 0 && i !== 4) || (!facilitated && isImplementer && i === 1)) return null;
                  const current =
                    i === 4 ? view === "workspace" : view === "onboard" && preparationStep === i;
                  const enabled =
                    i === 4 ? p.step === 4 : !prepLocked && i <= preparationStep;
                  const done = !facilitated && i < preparationStep && !current;
                  return (
                    <button
                      key={name}
                      className={`nav-button${current ? " active" : ""}${done ? " done" : ""}`}
                      disabled={block || !enabled}
                      aria-current={current ? "step" : undefined}
                      onClick={() => goToStep(i)}
                    >
                      <span className="nav-num">
                        {done ? "✓" : isImplementer && i >= 2 ? i : i + 1}
                      </span>
                      <span className="nav-text">{name}</span>
                    </button>
                  );
                })}
              </nav>
            </div>
          ) : null}
          {view === "workspace" && p ? (
            <div className="sidebar-group">
              <p className="sidebar-caption">Этапы работы</p>
              {stageNav()}
              {facilitated && planAccepted && !preparing ? (
                <section className="team-progress" aria-label="Команда проекта">
                  <button type="button" className="nav-button" onClick={() => setSideTab("team")}>
                    <span className="nav-text"><strong>Команда проекта</strong></span>
                  </button>
                  {p.workflowVersion === 2 ? (
                    <RegisteredTeamSummary team={p.registeredTeam} run={run} />
                  ) : <>
                  <p className="team-progress-caption">События текущего запуска</p>
                  {currentRoleEvents.length ? (
                    <ul>
                      {currentRoleEvents.map(event => (
                        <li key={event.roleId}>
                          <strong>{roleName(event.roleId)}</strong>
                          <span>{roleEventLabel(event.type)}</span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="team-progress-waiting">Ожидаем события ролей текущего запуска. Выбор команды не подтверждает исполнение.</p>
                  )}
                  </>}
                </section>
              ) : null}
            </div>
          ) : null}
          {view === "workspace" && p ? (
            <div className="sidebar-extra">
              {run ? (
                <details className="run-history">
                  <summary>История запусков · {projectRuns(p).length}</summary>
                  <ol>
                    {projectRuns(p).map((attempt, i) => (
                      <li key={attempt.id}>
                        <strong>
                          Запуск {i + 1}
                          {attempt.id === run.id ? " · текущий" : ""}
                        </strong>
                        <small>{labels[attempt.status]}</small>
                        <code>{attempt.id}</code>
                        {attempt.sourceArtifactId ? (
                          <small>Доработка версии: {attempt.sourceArtifactId}</small>
                        ) : null}
                      </li>
                    ))}
                  </ol>
                  <p className="muted">
                    Диалог и версии всех запусков остаются в этом проекте.
                    Техническое завершение не означает ваше одобрение.
                  </p>
                </details>
              ) : null}
              <p className="sidebar-caption">Материалы</p>
              {p.files.length ? (
                fileList()
              ) : (
                <p className="muted">
                  {sample
                    ? "В примере используются только текстовые вводные."
                    : "Вводные файлы не добавлены"}
                </p>
              )}
              <details>
                <summary>Контекст задачи</summary>
                <p className="context-text">{p.goal}</p>
                <p className="context-text">
                  {p.context || "Дополнительный контекст не указан"}
                </p>
              </details>
            </div>
          ) : null}
          <div className="sidebar-bottom">
            <div className="draft-note">
              <strong>
                {sample
                  ? "Учебные данные"
                  : p && view !== "home" && view !== "tour"
                    ? `${p.files.length} файлов · ${bytes(p.files.reduce((n, f) => n + f.size, 0))}`
                    : "Черновики на этом устройстве"}
              </strong>
              {sample
                ? "Не пользовательский результат."
                : "Черновики и файлы хранятся в этом браузере. Сохранение на сервере подтверждается отдельно."}
            </div>
            <div className="account">
              <span title={user.email}>{user.email}</span>
              <button className="text-btn" onClick={onLogout} disabled={busy}>
                Выйти
              </button>
            </div>
          </div>
        </aside>
        <div className="main-shell">
          <header className="topbar">
            <div className="topbar-left">
              <span className="project-label">
                {view === "home"
                  ? "Мои проекты"
                  : view === "tour"
                    ? "Как работает CoreTeams"
                    : p?.title || "Новый проект"}
              </span>
              {view === "onboard" || view === "workspace" ? (
                <>
                  <span className="topbar-dot" aria-hidden />
                  <span className="topbar-sub">{statusLine}</span>
                </>
              ) : null}
            </div>
            <nav className="topbar-actions" aria-label="Основная навигация">
              <button
                className="text-btn"
                onClick={() => {
                  setTourStep(0);
                  setView("tour");
                }}
                disabled={busy}
              >
                Как это работает
              </button>
              <a className="text-btn" href="/chat/">
                Свободный чат
              </a>
              {user.role === "admin" ? (
                <a className="text-btn" href="/#admin/overview">
                  Админка
                </a>
              ) : null}
              {sample || !api.available ? (
                <span className="service-status">
                  {sample ? "Учебный пример" : "CTF не подключён"}
                </span>
              ) : null}
            </nav>
          </header>
          <JourneyPanel
            recorder={study}
            configured={api.available}
            projectId={p?.id}
            hasRun={Boolean(run)}
            sample={sample}
            savedArtifact={
              !sample &&
              a?.saved &&
              run &&
              view === "workspace" &&
              sideTab === "artifacts"
                ? { artifactId: a.id, runId: artifactRunId(p!, a.id)! }
                : undefined
            }
          />
          {issue || error || notice ? (
            <div className="banners">
              {issue ? (
                <div role="alert" className="banner error">
                  {issue}
                </div>
              ) : null}
              {error ? (
                <div role="alert" className="banner error">
                  {error}
                </div>
              ) : null}
              {notice ? (
                <div role="status" className="banner notice">
                  {notice}
                </div>
              ) : null}
            </div>
          ) : null}
          <div className={`work-grid${onboarding && !facilitated ? " with-aside" : ""}`}>
            <main className="main-content" id="main">
              {view === "home" ? (
                <div className="home-page">
                  <section aria-labelledby="home-title">
                    <p className="eyebrow">CORETEAMS · ВАША ЗАДАЧА, НУЖНАЯ КОМАНДА</p>
                    <h1 className="page-title" id="home-title">
                      Когда одной экспертизы мало — <em>соберите команду.</em>
                    </h1>
                    <p className="identity">{IDENTITY}</p>
                    <p className="lead">
                      Принесите вводные. Обсудите вопросы с фасилитатором.
                      Выберите команду и план. Проверяйте результаты по этапам и
                      возвращайтесь к версиям.
                    </p>
                    <div className="actions">
                      <button className="primary" disabled={block} onClick={begin}>
                        Начать свою задачу
                      </button>
                      <button
                        className="secondary"
                        onClick={() => {
                          setTourStep(0);
                          setView("tour");
                        }}
                      >
                        Посмотреть пример пути <span aria-hidden>↗</span>
                      </button>
                    </div>
                    <p className="notice-line">
                      {api.available
                        ? "Подготовьте проект и запустите AI-команду. Пример можно изучить без запуска."
                        : "Сейчас можно подготовить проект и изучить пример. Реальное исполнение появится после интеграции CTF."}
                    </p>
                  </section>
                  <section className="section-block capabilities" aria-labelledby="capabilities-title">
                    <p className="section-kicker">С ЧЕГО МОЖНО НАЧАТЬ</p>
                    <h2 className="section-title" id="capabilities-title">
                      Какие задачи решает команда
                    </h2>
                    <div className="card-grid">
                      {CAPABILITIES.map((c, i) => (
                        <article className="card" key={c.title}>
                          <span className="card-symbol" aria-hidden>
                            {["◇", "⌘", "✳"][i]}
                          </span>
                          <span className="card-kicker">{c.kicker}</span>
                          <h3>{c.title}</h3>
                          <p>{c.text}</p>
                        </article>
                      ))}
                    </div>
                  </section>
                  <section className="section-block projects-section" aria-labelledby="projects-title">
                    <div className="section-heading">
                      <h2 className="section-title" id="projects-title">
                        Мои проекты · {projects.length}
                      </h2>
                      <button className="secondary small" disabled={block} onClick={begin}>
                        + Новый проект
                      </button>
                    </div>
                    {projects.length ? (
                      <div className="project-list">
                        {projects.map((x) => (
                          <button
                            key={x.id}
                            className="project-row"
                            onClick={() => openProject(x)}
                          >
                            <span className="project-details">
                              <span className="project-status">
                                {x.workflowState ? workflowStatus(x.workflowState, x.run?.status) : x.run
                                  ? labels[x.run.status]
                                  : x.step === 4
                                    ? "План подготовлен"
                                    : "Черновик вводных"}
                              </span>
                              <strong>{x.title || "Новый проект"}</strong>
                              <small>
                                {x.files.length} файлов · {x.stages.length} этапов ·{" "}
                                {new Date(x.updatedAt).toLocaleDateString("ru")}
                              </small>
                            </span>
                            <span className="project-open" aria-hidden>
                              Открыть →
                            </span>
                          </button>
                        ))}
                      </div>
                    ) : (
                      <p className="empty">
                        Начните с примера пути, затем создайте свой проект.
                        Черновики и файлы пока хранятся на этом устройстве.
                      </p>
                    )}
                  </section>
                  <LegacyProjects />
                </div>
              ) : null}
              {view === "tour" ? (
                <section className="tour-page" aria-labelledby="tour-title">
                  <p className="eyebrow">
                    СНАЧАЛА ПРИМЕР · {tourStep + 1} ИЗ {TOUR.length}
                  </p>
                  <h1 className="page-title" id="tour-title">
                    Как работает CoreTeams
                  </h1>
                  <p className="lead">
                    Разберём путь на идее кофейни. Здесь нет реальных
                    пользовательских данных или результатов CTF.
                  </p>
                  <nav className="tour-steps" aria-label="Шаги примера">
                    {TOUR.map((s, i) => (
                      <button
                        key={s.title}
                        onClick={() => setTourStep(i)}
                        className={tourStep === i ? "active" : ""}
                        aria-current={tourStep === i ? "step" : undefined}
                      >
                        <span className="nav-num">{String(i + 1).padStart(2, "0")}</span>
                        <span>
                          {["Задача", "Вопросы", "Команда", "План", "Результаты"][i]}
                        </span>
                      </button>
                    ))}
                  </nav>
                  <div className="tour-content surface">
                    <span className="tour-number">
                      {String(tourStep + 1).padStart(2, "0")}
                    </span>
                    <div>
                      <h2>{TOUR[tourStep].title}</h2>
                      <p>{TOUR[tourStep].body}</p>
                      <p className="note">{TOUR[tourStep].detail}</p>
                    </div>
                  </div>
                  <div className="actions">
                    {tourStep > 0 ? (
                      <button
                        className="secondary"
                        onClick={() => setTourStep(tourStep - 1)}
                      >
                        Назад
                      </button>
                    ) : null}
                    {tourStep < 4 ? (
                      <button
                        className="primary"
                        onClick={() => setTourStep(tourStep + 1)}
                      >
                        Дальше
                      </button>
                    ) : (
                      <>
                        <button
                          className="primary"
                          onClick={() => {
                            setSample(true);
                            setView("workspace");
                            setStageId("options");
                            setStageChosen(true);
                            setArtifactId("");
                            setSideTab("artifacts");
                            setError("");
                          }}
                        >
                          Открыть рабочее пространство примера
                        </button>
                        <button
                          className="secondary"
                          disabled={block}
                          onClick={finishTour}
                        >
                          Начать свой проект
                        </button>
                      </>
                    )}
                  </div>
                </section>
              ) : null}
              {view === "onboard" && p ? (
                <section className="onboarding" aria-labelledby="onboard-title">
                  <p className="eyebrow">
                    ГОТОВИМ ВАШ ПРОЕКТ · ШАГ {preparationNumber} ИЗ {isImplementer ? 3 : 4}
                  </p>
                  <h1 className="page-title" id="onboard-title">
                    {
                      [
                        <>Что вы хотите <em>сделать?</em></>,
                        <>Уточним задачу <em>вместе.</em></>,
                        <>Выберите команду <em>вокруг задачи.</em></>,
                        <>Согласуйте путь <em>к результату.</em></>,
                      ][preparationStep]
                    }
                  </h1>
                  <p className="lead">
                    {
                      [
                        "Достаточно сути. Факты, ссылки и файлы помогут команде не подменять вашу задачу предположениями.",
                        "Фасилитатор задаёт вопросы по одному. Ответ «пока не знаю» лучше выдуманного факта.",
                        "Посмотрите вклад каждой AI-роли: вы можете изменить состав и указать недостающую экспертизу.",
                        "Проверьте этапы и ожидаемые результаты. Работа запускается отдельно после вашего подтверждения.",
                      ][preparationStep]
                    }
                  </p>
                  {p.step > 0 ? (
                    <div className="workspace-summary">
                      <small>ВАША ЗАДАЧА · {p.title}</small>
                      <strong>{p.goal}</strong>
                    </div>
                  ) : null}
                  {p.step === 0 ? (
                    <div className="brief-box surface">
                      <p className="section-kicker">01 / СУТЬ ЗАДАЧИ</p>
                      <fieldset className="project-perspective">
                        <legend className="field-label">Ваша роль в этом проекте</legend>
                        <label className="question-option">
                          <input type="radio" name="project-role" value="decision-owner"
                            checked={!isImplementer} disabled={block}
                            onChange={() => patch({ ...projectPerspective(p, false), ...(p.workflowVersion === 2 ? { persona: "decision_owner" as const, stages: p.stages } : {}) })} />
                          <span>Владелец решения</span>
                        </label>
                        <label className="question-option">
                          <input type="radio" name="project-role" value={IMPLEMENTER_ROLE}
                            checked={isImplementer} disabled={block}
                            onChange={() => patch({ ...projectPerspective(p, true), ...(p.workflowVersion === 2 ? { persona: "implementer" as const, stages: p.stages } : {}) })} />
                          <span>Ответственный за реализацию</span>
                        </label>
                      </fieldset>
                      {p.workflowVersion === 2 ? <label className="field">
                        <span className="field-label">Источники для анализа</span>
                        <select className="input" value={p.sourcePolicy} disabled={block || Boolean(p.serverId) || Boolean(p.pending)}
                          onChange={event => patch({ sourcePolicy: event.target.value === "public_allowed" ? "public_allowed" : "materials_only" })}>
                          <option value="materials_only">Только мои материалы</option>
                          <option value="public_allowed">Разрешить открытые источники</option>
                        </select>
                        <small className="muted">Внешний поиск использует только утверждённые публичные запросы. Вложения и текст задачи поисковому сервису не отправляются.</small>
                        {p.sourcePolicy === "public_allowed" && capabilities.research &&
                          (capabilities.research.search !== "configured" || capabilities.research.read !== "configured") ? (
                          <small role="status" className="note">Сейчас сервис не может проверить открытые источники. Для анализа добавьте нужные сведения в материалы проекта.</small>
                        ) : null}
                      </label> : null}
                      <label className="field">
                        <span className="field-label">Название проекта</span>
                        <input
                          className="input"
                          name="project-title"
                          autoComplete="off"
                          value={p.title}
                          onChange={(e) => patch({ title: e.target.value })}
                          disabled={block}
                          placeholder="Например, проверить идею нового сервиса"
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">Какую задачу нужно решить?</span>
                        <textarea
                          className="textarea"
                          name="project-goal"
                          autoComplete="off"
                          rows={4}
                          value={p.goal}
                          onChange={(e) => patch({ goal: e.target.value })}
                          disabled={block}
                          placeholder="Что хочется понять или получить?"
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">Направление</span>
                        <select
                          className="input"
                          name="scenario"
                          value={p.scenario}
                          onChange={(e) => patch({ scenario: e.target.value })}
                          disabled={block}
                        >
                          <option value="other">Другая задача / пока не знаю</option>
                          <option value="business">Бизнес и новая идея</option>
                          <option value="course">Обучение и курс</option>
                          <option value="book">Книга и материалы</option>
                        </select>
                      </label>
                      <label className="field">
                        <span className="field-label">Контекст, факты и ссылки</span>
                        <textarea
                          className="textarea"
                          name="context"
                          autoComplete="off"
                          rows={5}
                          value={p.context}
                          onChange={(e) => patch({ context: e.target.value })}
                          disabled={block}
                          placeholder="Аудитория, ограничения, известные источники, что нельзя менять…"
                        />
                      </label>
                      <div className="section-heading">
                        <p className="section-kicker">02 / ВВОДНЫЕ ФАЙЛЫ</p>
                        <label className="upload-label">
                          <PaperclipIcon />
                          Добавить файлы
                          <input
                            name="input-files"
                            type="file"
                            multiple
                            aria-label="Добавить вводные файлы"
                            onChange={(e) => {
                              void upload(e.target.files);
                              e.target.value = "";
                            }}
                            disabled={block}
                          />
                        </label>
                      </div>
                      {fileList()}
                      <p className="helper">
                        Храним полное содержимое файлов локально, не только
                        названия. Передача сервису начнётся после явного запуска.
                        Не добавляйте секреты и персональные данные.
                      </p>
                      <div className="form-actions">
                        <button
                          className="primary"
                          data-testid={facilitated ? "start-facilitation" : undefined}
                          disabled={block || Boolean(p.pending) || !p.title.trim() || !p.goal.trim()}
                          onClick={() => {
                            if (!facilitated) { patch({ step: isImplementer ? 2 : 1 }); return; }
                            try {
                              // Open recovery controls even if delivery is interrupted.
                              if (!update({ ...p, step: 4 })) return;
                              setView("workspace");
                              setStageId(FACILITATION_STAGE);
                              void perform("start", { ...projectPayload(p), stageId: FACILITATION_STAGE, files: p.files });
                            } catch (e) { setError(e instanceof Error ? e.message : "Проверьте вводные"); }
                          }}
                        >
                          {facilitated ? "Обсудить с фасилитатором" : isImplementer ? "К выбору команды" : "К вопросам фасилитатора"}
                        </button>
                        <span className="notice-line">
                          {facilitated ? "Передадим вводные для подготовки плана. Исполнение начнётся только после вашего подтверждения. Если данных достаточно, дополнительных вопросов не будет." : isImplementer ? "После запуска фасилитатор уточнит недостающее по одному вопросу." : "Сроки, ограничения и детали уточним в диалоге."}
                        </span>
                      </div>
                    </div>
                  ) : null}
                  {preparationStep === 1 ? (
                    <div className="facilitator-chat surface" aria-label="Вопросы фасилитатора">
                      <div className="chat-header">
                        <div className="question-top">
                          <span className="facilitator-icon" aria-hidden>
                            ✳
                          </span>
                          <div>
                            <strong>Фасилитатор</strong>
                            <small>
                              {answeredCount === -1
                                ? "Основные вопросы пройдены. Можно уточнить ответы."
                                : api.available
                                  ? "Вопросы для подготовки: ответы уйдут команде вместе с задачей."
                                  : "Вопросы для подготовки. Во время запуска фасилитатор сможет задать дополнительные."}
                            </small>
                          </div>
                        </div>
                      </div>
                      <div className="chat-thread" role="log" aria-label="Вопросы и ответы">
                        {QUESTIONS.slice(0, visibleQuestions).map((q, i) => (
                          <div className="chat-pair" key={q}>
                            <div
                              className={`chat-message facilitator${i === answeredCount ? " current" : ""}`}
                            >
                              <small>Фасилитатор · вопрос {i + 1}</small>
                              <p>{q}</p>
                            </div>
                            <label className="chat-message user answer">
                              <small>Ваш ответ</small>
                              <textarea
                                className="chat-answer"
                                name={`preparation-${i}`}
                                aria-label={q}
                                autoComplete="off"
                                rows={2}
                                value={p.answers[i]}
                                onChange={(e) =>
                                  patch({
                                    answers: p.answers.map((s, n) =>
                                      n === i ? e.target.value : s,
                                    ),
                                  })
                                }
                                disabled={block}
                                placeholder="Свой ответ или «пока не знаю»"
                              />
                              {!p.answers[i].trim() ? (
                                <button
                                  type="button"
                                  className="chip"
                                  disabled={block}
                                  onClick={() =>
                                    patch({
                                      answers: p.answers.map((s, n) =>
                                        n === i ? "Пока не знаю" : s,
                                      ),
                                    })
                                  }
                                >
                                  Пока не знаю
                                </button>
                              ) : null}
                            </label>
                          </div>
                        ))}
                      </div>
                      <div className="chat-footer">
                        <small>
                          Ответы сохраняются в этом браузере по мере ввода.
                        </small>
                        <button
                          className="primary"
                          disabled={block || p.answers.some((a) => !a.trim())}
                          onClick={() => patch({ step: 2 })}
                        >
                          Посмотреть и выбрать команду
                        </button>
                      </div>
                    </div>
                  ) : null}
                  {preparationStep === 2 ? (
                    <>
                      <div className="team-pane surface">
                        <div className="team-pane-head">
                          <div>
                            <p className="section-kicker">01 / КОМАНДА</p>
                            <h2 className="section-title">Кто участвует</h2>
                          </div>
                        </div>
                        <div className="team-list">
                          <article className="team-role-row fixed">
                            <span className="team-role-number" aria-hidden>
                              ✳
                            </span>
                            <div>
                              <strong>Фасилитатор · связывает работу</strong>
                              <p>
                                Уточняет задачу, передаёт контекст ролям и
                                возвращается к вам за решением.
                              </p>
                            </div>
                            <span className="team-added-label">Всегда в команде</span>
                          </article>
                          {ROLES.filter(r => r.id !== IMPLEMENTER_ROLE).map((r) => (
                            <label
                              className={`team-role-row selectable${p.team.includes(r.id) ? " chosen" : ""}`}
                              key={r.id}
                            >
                              <input
                                name="selected-roles"
                                value={r.id}
                                type="checkbox"
                                checked={p.team.includes(r.id)}
                                disabled={block}
                                onChange={(e) =>
                                  patch({
                                    team: e.target.checked
                                      ? [...p.team, r.id]
                                      : p.team.filter((id) => id !== r.id),
                                  })
                                }
                              />
                              <div>
                                <strong>{r.name}</strong>
                                <p>{r.purpose}</p>
                                <small>Результат: {r.output}</small>
                              </div>
                            </label>
                          ))}
                        </div>
                        <label className="field">
                          <span className="field-label">
                            Что изменить в составе или какую экспертизу добавить?
                          </span>
                          <textarea
                            className="textarea"
                            name="team-note"
                            autoComplete="off"
                            rows={3}
                            value={p.teamNote}
                            onChange={(e) => patch({ teamNote: e.target.value })}
                            disabled={block}
                            placeholder="Например, нужен взгляд специалиста по закупкам…"
                          />
                        </label>
                        <p className="helper">
                          Сейчас это черновик выбора, не запущенные агенты. CTF
                          должен подтвердить доступность ролей. Нельзя создать
                          рабочего специалиста одним названием.
                        </p>
                      </div>
                      <div className="confirm-bar">
                        <button
                          className="secondary"
                          disabled={block}
                          onClick={() => patch({ step: isImplementer ? 0 : 1 })}
                        >
                          {isImplementer ? "← Вернуться к задаче" : "← Вернуться к вопросам"}
                        </button>
                        <span>Выбранные роли станут частью плана.</span>
                        <button
                          className="primary"
                          disabled={block || !p.team.length}
                          onClick={() => patch({ step: 3 })}
                        >
                          Команда подходит — к плану
                        </button>
                      </div>
                    </>
                  ) : null}
                  {p.step === 3 ? (
                    <>
                      <div className="team-pane surface">
                        <div className="team-pane-head">
                          <div>
                            <p className="section-kicker">02 / ПЛАН</p>
                            <h2 className="section-title">Как придём к результату</h2>
                          </div>
                          <button
                            className="secondary small"
                            disabled={block || p.stages.length >= MAX_PLAN_STAGES}
                            onClick={() =>
                              p.stages.length < MAX_PLAN_STAGES &&
                              patch({
                                stages: [
                                  ...p.stages,
                                  {
                                    id: crypto.randomUUID(),
                                    title: "Новый этап",
                                    goal: "Какой артефакт нужен?",
                                  },
                                ],
                              })
                            }
                          >
                            + Добавить этап
                          </button>
                        </div>
                        <div className="plan-editor">
                          {p.stages.map((s, i) => (
                            <fieldset className="plan-edit-step" key={s.id}>
                              <legend>
                                <b>{String(i + 1).padStart(2, "0")}</b> Этап {i + 1}
                              </legend>
                              <label className="field">
                                <span className="field-label">Название этапа {i + 1}</span>
                                <input
                                  className="input"
                                  name={`stage-title-${i}`}
                                  autoComplete="off"
                                  value={s.title}
                                  disabled={block}
                                  onChange={(e) =>
                                    patch({
                                      stages: p.stages.map((x) =>
                                        x.id === s.id ? { ...x, title: e.target.value } : x,
                                      ),
                                    })
                                  }
                                />
                              </label>
                              <label className="field">
                                <span className="field-label">Результат этапа {i + 1}</span>
                                <textarea
                                  className="textarea"
                                  name={`stage-goal-${i}`}
                                  autoComplete="off"
                                  rows={2}
                                  value={s.goal}
                                  disabled={block}
                                  onChange={(e) =>
                                    patch({
                                      stages: p.stages.map((x) =>
                                        x.id === s.id ? { ...x, goal: e.target.value } : x,
                                      ),
                                    })
                                  }
                                />
                              </label>
                              {p.stages.length > 1 ? (
                                <button
                                  className="text-btn danger"
                                  disabled={block}
                                  onClick={() =>
                                    patch({
                                      stages: p.stages.filter((x) => x.id !== s.id),
                                    })
                                  }
                                >
                                  Убрать этап {i + 1}
                                </button>
                              ) : null}
                            </fieldset>
                          ))}
                        </div>
                        <p className="helper">
                          В плане — от 1 до {MAX_PLAN_STAGES} этапов (ограничение
                          сервиса). Фактическое потребление покажем из CTF, когда
                          появятся подтверждённые данные.
                        </p>
                        <div className="section-block">
                          <p className="section-kicker">03 / ФОРМАТ ИТОГОВОГО РЕЗУЛЬТАТА</p>
                          <h2 className="section-title">Что подготовить для скачивания</h2>
                          <div className="actions" role="group" aria-label="Формат итогового результата">
                            {(["md", "docx"] as const).map((format) => {
                              const available = capabilities.outputFormats[format];
                              return (
                                <button
                                  key={format}
                                  type="button"
                                  className={p.outputFormat === format ? "primary" : "secondary"}
                                  aria-pressed={p.outputFormat === format}
                                  disabled={block || !available}
                                  title={!available ? "Формат недоступен в текущей конфигурации" : undefined}
                                  onClick={() => patch({ outputFormat: format })}
                                >
                                  {format === "md" ? "Markdown" : format.toUpperCase()}
                                </button>
                              );
                            })}
                          </div>
                          <p className="helper">
                            Этапы сохраняются в Markdown. При выборе DOCX модель в runner вызовет фиксированный Node.js-инструмент, а backend проверит и сохранит оба файла итогового этапа.
                          </p>
                        </div>
                      </div>
                      <div className="confirm-bar">
                        <button
                          className="secondary"
                          disabled={block}
                          onClick={() => patch({ step: 2 })}
                        >
                          ← Вернуться к команде
                        </button>
                        <span>Это план. Работа запустится отдельно в рабочем пространстве.</span>
                        <button
                          className="primary"
                          disabled={
                            block ||
                            p.stages.length < 1 ||
                            p.stages.length > MAX_PLAN_STAGES ||
                            p.stages.some((s) => !s.title.trim() || !s.goal.trim())
                          }
                          onClick={() => {
                            patch({ step: 4 });
                            setView("workspace");
                            setStageId(p.stages[0].id);
                            setStageChosen(false);
                            setSideTab("artifacts");
                          }}
                        >
                          План подходит — в рабочее пространство
                        </button>
                      </div>
                    </>
                  ) : null}
                  {preparationStep === 1 ? (
                    <button
                      className="text-btn back-link"
                      disabled={block}
                      onClick={() => patch({ step: 0 })}
                    >
                      ← Вернуться к задаче
                    </button>
                  ) : null}
                </section>
              ) : null}
              {view === "workspace" && p ? (
                <section className="workspace" aria-labelledby="workspace-title">
                  {sample ? (
                    <div className="work-honesty sample-banner" role="note">
                      <div>
                        <strong>Учебный пример · CTF не запускался</strong>
                        <span>
                          Изучите этапы и версии. Данные и роли здесь
                          подготовлены заранее.
                        </span>
                      </div>
                      <button className="primary small" onClick={finishTour} disabled={block}>
                        Начать свой проект
                      </button>
                    </div>
                  ) : null}
                  <div className="workspace-heading">
                    <div>
                      <p className="eyebrow">РАБОЧЕЕ ПРОСТРАНСТВО</p>
                      <h1 className="page-title" id="workspace-title">
                        {p.title}
                      </h1>
                      <p className="lead">
                        {sample
                          ? "Пример пути"
                          : run
                            ? statusLine
                            : facilitated ? "Вводные готовы к обсуждению. Команда ещё не исполняет задачу." : "Вводные, команда и план подготовлены. Работа ещё не запущена."}
                      </p>
                    </div>
                    <div className="actions">
                      {!sample && !run ? (
                        <>
                          <button
                            className="secondary"
                            disabled={block || Boolean(p.pending)}
                            onClick={() => {
                              patch({ step: 0 });
                              setView("onboard");
                            }}
                          >
                            Изменить вводные
                          </button>
                          <button
                            className="primary"
                            disabled={block}
                            onClick={() => {
                              try {
                                void perform("start", {
                                  ...projectPayload(p),
                                  stageId: facilitated ? FACILITATION_STAGE : p.stages[0].id,
                                  files: p.files,
                                });
                              } catch (e) {
                                setError(e instanceof Error ? e.message : "Проверьте план");
                              }
                            }}
                          >
                            {p.pending
                              ? "Повторить прежний запрос"
                              : facilitated ? "Обсудить с фасилитатором" : "Запустить работу команды"}
                          </button>
                        </>
                      ) : null}
                      {!sample && run ? (
                        <button className="secondary" disabled={block} onClick={refresh}>
                          Обновить статус
                        </button>
                      ) : null}
                    </div>
                  </div>
                  {p.pending && !sample && !busy ? (
                    <div className="banner pending">
                      <span>
                        {p.pending.legacy || p.pending.action === "message"
                          ? "Сохранён запрос прежнего формата. Он не повторяется новым протоколом. Нужна сверка его исхода с сервером; данные не удалены."
                          : p.pending.rejected
                            ? "Прежний вопрос отклонён. Обновите статус; старый ответ не повторяется."
                            : "Исход доставки запроса не подтверждён. Это не терминальный outcome_unknown. Сначала обновите статус; повтор вручную использует прежние данные и тот же ID."}
                      </span>
                      <button
                        className="text-btn"
                        disabled={
                          block ||
                          p.pending.legacy ||
                          p.pending.rejected ||
                          p.pending.action === "message"
                        }
                        onClick={() =>
                          perform(p.pending!.action, p.pending!.body, p.pending!.targetId)
                        }
                      >
                        Повторить запрос
                      </button>
                    </div>
                  ) : null}
                  <div className="result-dashboard">
                    <section className="facilitator-chat surface conversation">
                      <div className="chat-header">
                        <div className="question-top">
                          <span className="facilitator-icon" aria-hidden>
                            ✳
                          </span>
                          <div>
                            <h2>Диалог с фасилитатором</h2>
                            <small>{preparing ? planAccepted ? "Состав команды" : "Первичный разбор и план" : "Работа над задачей"}</small>
                          </div>
                        </div>
                        <span className="status-pill">
                          {sample ? "Пример" : p.workflowState ? statusLine : run ? labels[run.status] : "Не запущено"}
                        </span>
                      </div>
                      <div ref={threadRef} className="chat-thread" role="log" aria-label="История диалога">
                        {!run ? (
                          <div className="chat-message facilitator current">
                            <small>Ваш следующий шаг</small>
                            {facilitated ? <p>Нажмите «Обсудить с фасилитатором». Он разберёт вводные и задаст вопрос только при нехватке данных. Это подготовка, не исполнение плана.</p> : <p>
                              Контекст, материалы, команда и план собраны.{" "}
                              {api.available ? "Нажмите" : "После подключения CTF нажмите"}{" "}
                              «Запустить работу команды». Здесь появятся реальные
                              вопросы, объяснения и результаты.
                            </p>}
                            <p className="muted">
                              До запуска ничего не передаём сервису. Сейчас нет
                              выполненных артефактов или измеренного потребления.
                            </p>
                          </div>
                        ) : (
                          projectMessages(p).map((m) => (
                            <article
                              key={m.id}
                              className={`chat-message ${m.role === "user" ? "user" : m.role === "facilitator" ? "facilitator" : "system"}`}
                            >
                              <small>
                                {m.role === "user"
                                  ? "Вы"
                                  : m.role === "facilitator"
                                    ? "Фасилитатор"
                                    : "Сервис"}
                                {sample ? " · учебный пример" : ""}
                              </small>
                              {m.role === "facilitator" ? <MessageMarkdown text={m.text} /> : <p>{m.text}</p>}
                            </article>
                          ))
                        )}
                        <PreliminaryAnalysisPanel run={preparationRun} />
                        {p.workflowPending && !busy ? <div className="banner pending" role="status">
                          <p>Ответ сервиса ещё не получен. Повтор отправит тот же запрос.</p>
                          <button className="secondary" disabled={block} onClick={() => { void performWorkflow(p.workflowPending!.body); }}>Повторить сохранённое действие</button>
                        </div> : null}
                        {isWaiting(run) && run?.question ? (
                          <FacilitatorQuestions
                            key={run.question.id}
                            group={run.question}
                            sequential={facilitated || isImplementer}
                            draft={answerDraft}
                            disabled={block || sample || Boolean(p.pending) || !questionReady}
                            onChange={(answers) =>
                              patch({ answerDraft: { questionId: run.question!.id, answers } })
                            }
                            onSubmit={(answers) =>
                              void perform("answer", { questionId: run.question!.id, answers })
                            }
                          />
                        ) : null}
                        {preparationRun?.facilitatorPlan && (preparing || selectedStage?.id === FACILITATION_STAGE) ? (
                          <section className="facilitator-plan" aria-label="План фасилитатора">
                            <p className="section-kicker">ОСНОВА ПЛАНА · ПОДГОТОВКА</p>
                            <h3>{planAccepted ? "Принятый план" : "План готов к согласованию"}</h3>
                            <MessageMarkdown text={preparationRun.facilitatorPlan.summary} />
                            <h4>Что пока неизвестно</h4>
                            {preparationRun.facilitatorPlan.unknowns.length ? <ul>
                              {preparationRun.facilitatorPlan.unknowns.map((text, i) => <li key={i}>{text}</li>)}
                            </ul> : <p>Фасилитатор не указал дополнительных неизвестных.</p>}
                            <ol>{preparationRun.facilitatorPlan.stages.map(stage => <li key={stage.id}>
                              <strong>{stage.title}</strong><p>{stage.goal}</p>
                            </li>)}</ol>
                            <p className="muted">Это согласуемый план, не готовый документ и не свидетельство работы ролей.</p>
                            {preparing && !planAccepted && run?.status === "completed" && run.retryAttemptId ? <button
                              type="button" className="secondary" disabled={block || sample || Boolean(p.pending) || Boolean(p.workflowPending)}
                              onClick={() => void perform("retry", { attemptId: run.retryAttemptId })}>
                              Повторить проверку источников
                            </button> : null}
                            {preparing && !planAccepted ? <button className="primary" data-testid="accept-facilitator-plan"
                              disabled={block || Boolean(p.pending) || Boolean(p.workflowPending) || (p.workflowVersion === 2 && !p.workflowState?.planVersion)} onClick={() => {
                                if (p.workflowVersion === 2) {
                                  if (p.workflowState?.analysisId && p.workflowState.planVersion && p.workflowState.preparationRunId)
                                    void performWorkflow({ type: "accept_plan", analysisId: p.workflowState.analysisId, preparationRunId: p.workflowState.preparationRunId, planVersion: p.workflowState.planVersion });
                                  return;
                                }
                                try { update(acceptFacilitatorPlan(p)); }
                                catch (e) { setError(e instanceof Error ? e.message : "План не принят"); }
                              }}>План подходит — выбрать команду</button> : null}
                          </section>
                        ) : null}
                        {p.workflowVersion !== 2 && preparing && run?.facilitation && ["completed", "failed"].includes(run.status) ? (
                          <button type="button" className="secondary" data-testid="restart-facilitation"
                            disabled={block || Boolean(p.pending)} onClick={() => {
                              try {
                                if (update(restartFacilitation(p))) { setView("onboard"); setStageId(FACILITATION_STAGE); setStageChosen(false); }
                              } catch (e) { setError(e instanceof Error ? e.message : "Уточнение недоступно"); }
                            }}>Уточнить вводные и подготовить заново</button>
                        ) : null}
                        {preparing && planAccepted && (p.workflowVersion !== 2 || sideTab !== "team") ? (
                          <section className="facilitator-team" aria-label="Выбор команды">
                            {p.workflowVersion === 2 ? team() : <>
                            <h3>Выберите AI-роли перед исполнением</h3>
                            {isImplementer ? <p>Ответственный за реализацию — выбранная вами персона проекта.</p> : null}
                            {ROLES.filter(role => role.id !== IMPLEMENTER_ROLE).map(role => <label className="question-option" key={role.id}>
                              <input type="checkbox" name="selected-roles" value={role.id} checked={p.team.includes(role.id)}
                                disabled={block || Boolean(p.pending)} onChange={e => patch({ team: e.target.checked
                                  ? [...p.team, role.id] : p.team.filter(id => id !== role.id) })} />
                              <span>{role.name}<small>{role.purpose}</small></span>
                            </label>)}
                            <label>Уточнение к составу команды<textarea rows={2} name="team-note" value={p.teamNote}
                              disabled={block || Boolean(p.pending)} onChange={e => patch({ teamNote: e.target.value })} /></label>
                            <p className="muted">Выбраны роли для запроса, не назначенные исполнители. Фактическую работу покажем только по событиям сервиса.</p>
                            {p.workflowVersion !== 2 ? <button className="primary" data-testid="start-execution" disabled={block || Boolean(p.pending) || !p.team.length}
                              onClick={() => {
                                try { void perform("start", executionPayload(p)); }
                                catch (e) { setError(e instanceof Error ? e.message : "Проверьте план и команду"); }
                              }}>Подтвердить команду и запустить работу</button> : null}
                            </>}
                          </section>
                        ) : null}
                        {p.workflowVersion === 2 ? <TeamUpdate team={p.registeredTeam} run={run} /> : null}
                        {p.workflowState && phase !== "preparation" ? <WorkflowPanel state={p.workflowState}
                          nextStageTitle={p.stages.find(stage => stage.id === p.workflowState?.nextStageId)?.title}
                          disabled={block || sample || Boolean(p.workflowPending) || Boolean(p.pending) || Boolean(p.teamPending)}
                          text={p.workflowDraft?.optionsVersion === p.workflowState.optionsVersion ? p.workflowDraft.text : ""}
                          onText={text => patch({ workflowDraft: { optionsVersion: p.workflowState!.optionsVersion, text } })}
                          onAction={action => { void performWorkflow(action); }} /> : null}
                        {run?.progress ? (
                          <p className="note" role="status">
                            {run.progress.stage === "interrupted"
                              ? "Связь с исполнением прервана. Ожидаем состояние сервера."
                              : run.progress.stage === "recovering"
                                ? "Сервис восстанавливает выполнение. Повторный запуск не создаём."
                                : "Сервис сообщает: выполнение продолжается."}
                            {run.progress.attempt
                              ? ` Попытка восстановления: ${run.progress.attempt}.`
                              : ""}
                            {run.progress.context_restored === true
                              ? " Восстановление контекста подтверждено сервером."
                              : ""}
                          </p>
                        ) : null}
                        {run?.status === "outcome_unknown" ? (
                          <p className="error-note" role="status">
                            Сервер сообщил неизвестный исход. Успех и сохранение не
                            подтверждены этим статусом. Проверьте версии и состояние
                            с командой; автоматического повтора или нового запуска нет.
                          </p>
                        ) : null}
                        {run?.status === "failed" ? (
                          <div className="error-note" data-run-failure role="alert">
                            {run.errorCode === "workflow_phase_invalid" ? <>
                              <p>{run.stageId === "options"
                                ? "Сервис не смог сохранить сравнение вариантов. Разбор задачи доступен в предыдущем этапе."
                                : "Сервис не смог принять результат этапа."}</p>
                              {beforeFailure?.role === "facilitator" && <details>
                                <summary>Последнее сообщение фасилитатора</summary>
                                <MessageMarkdown text={beforeFailure.text} />
                              </details>}
                              {!run.retryAttemptId && <p>Повтор недоступен. Передайте код и номер запуска команде поддержки.</p>}
                              <small>Код ошибки · {run.errorCode}<br />ID запуска · {run.id}</small>
                            </> : <p>{run.errorCode?.startsWith("artifact_export_") || run.errorCode === "artifact_format_mismatch"
                              ? "Markdown сохранён, но итоговый файл сформировать не удалось."
                              : run.errorCode === "runner_preparation_unavailable"
                                ? "Исполнитель пока не поддерживает безопасную подготовку. Попросите администратора обновить образ runner и повторите подготовку."
                                : `Запуск завершился ошибкой. ID: ${run.id}.`}</p>}
                            {run.retryAttemptId && !run.errorCode?.startsWith("artifact_export_") && run.errorCode !== "artifact_format_mismatch" ? (
                              <button
                                type="button"
                                className="secondary small"
                                disabled={block || sample || Boolean(p.pending)}
                                onClick={() => void perform("retry", { attemptId: run.retryAttemptId })}
                              >
                                {run.errorCode === "workflow_phase_invalid" ? "Повторить этап" : "Повторить на доступной модели"}
                              </button>
                            ) : null}
                          </div>
                        ) : null}
                      </div>
                      {!preparing && p.workflowVersion !== 2 ? <form
                        className="chat-composer"
                        onSubmit={(e) => {
                          e.preventDefault();
                          try {
                            if (p.draftMessage.trim() && canRework(run) && a?.saved)
                              void perform("rework", {
                                ...projectPayload(p),
                                text: p.draftMessage.trim(),
                                stageId: a.stageId,
                                parentRunId: run!.id,
                                sourceArtifactId: a.id,
                                documentId: a.documentId,
                                sourceVersion: a.version,
                                fileIds: p.files.map((f) => f.uploadedId),
                              });
                          } catch (e) {
                            setError(e instanceof Error ? e.message : "Проверьте план");
                          }
                        }}
                      >
                        <label className="field">
                          <span className="field-label">Вопрос или замечание к результату</span>
                          <textarea
                            className="textarea"
                            name="revision-message"
                            autoComplete="off"
                            rows={3}
                            disabled={
                              sample || block || Boolean(p.pending) || !canRework(run) || !a?.saved
                            }
                            value={sample ? "" : p.draftMessage}
                            onChange={(e) => patch({ draftMessage: e.target.value })}
                            placeholder={
                              sample
                                ? "В учебном примере отправка отключена"
                                : "Что уточнить или доработать? Укажите нужный этап или версию…"
                            }
                          />
                        </label>
                        <div className="composer-footer">
                          <small>
                            {sample
                              ? "Для своей задачи создайте проект"
                              : run
                                ? canRework(run)
                                  ? "Доработка создаст новый запуск в этом же проекте. Выбранные документ, версия и история сохранят связь."
                                  : "Дождитесь завершения запуска. На вопросы отвечайте в форме выше; доработка не переоткрывает завершённый Run."
                                : "Черновик замечания сохранён. Для отправки нужен запуск CTF."}
                          </small>
                          <button
                            className="primary"
                            disabled={
                              sample ||
                              block ||
                              !canRework(run) ||
                              !a?.saved ||
                              Boolean(p.pending) ||
                              !p.draftMessage.trim()
                            }
                          >
                            Доработать в новом запуске
                          </button>
                        </div>
                      </form> : null}
                    </section>
                    <aside className="results-pane surface">
                      <nav className="pane-tabs" aria-label="Панель проекта">
                        {(["artifacts", "team", "usage"] as const).map((t) => (
                          <button
                            key={t}
                            aria-pressed={sideTab === t}
                            className={sideTab === t ? "active" : ""}
                            onClick={() => setSideTab(t)}
                          >
                            {t === "artifacts" ? "Артефакты" : t === "team" ? "Команда" : "Замеры"}
                          </button>
                        ))}
                      </nav>
                      <div className="results-body">
                        <SourceEvidencePanel run={preparationRun} />
                        {sideTab === "team" ? team() : null}
                        {sideTab === "usage" ? (
                          <>
                            <p className="section-kicker">ФАКТИЧЕСКОЕ ПОТРЕБЛЕНИЕ</p>
                            <h2 className="section-title">Замеры CTF</h2>
                            <p className="muted">
                              Данные текущего запуска, не сумма по проекту. Запусков в
                              истории: {projectRuns(p).length}.
                            </p>
                            <dl className="usage-list">
                              {[
                                ["Входные токены", run?.usage?.inputTokens],
                                ["Выходные токены", run?.usage?.outputTokens],
                                ["Запросы", run?.usage?.requests],
                                ["Время вычисления, с", run?.usage?.computeSeconds],
                              ].map(([label, value]) => (
                                <div key={String(label)}>
                                  <dt>{label}</dt>
                                  <dd>
                                    {value === undefined
                                      ? "Не измерено"
                                      : Number(value).toLocaleString("ru")}
                                  </dd>
                                </div>
                              ))}
                              <div>
                                <dt>Затраты</dt>
                                <dd>
                                  {run?.usage?.cost === undefined
                                    ? "Не измерено"
                                    : `${run.usage.cost.toFixed(4)} ${run.usage.currency}`}
                                </dd>
                              </div>
                            </dl>
                            <p className="note">
                              Продуктовые ограничения по токенам, запускам и проектам
                              пока не включены. Неизмеренные значения не заменяются
                              нулём.
                            </p>
                            <p className="muted">
                              Показываем данные из backend, не прогноз. Ограничения
                              безопасности и техническая ёмкость сервера/браузера
                              сохраняются.
                            </p>
                          </>
                        ) : null}
                        {sideTab === "artifacts" ? (
                          <>
                            <p className="section-kicker">РЕЗУЛЬТАТ ЭТАПА</p>
                            <h2 className="section-title">{displayStage?.title}</h2>
                            <p className="muted">{displayStage?.goal}</p>
                            {a ? (() => {
                              const exported = p.outputFormat === "md" ? undefined : a.exports?.find(e => e.requestedFormat === p.outputFormat && e.status === "ready" && e.formatVerified);
                              const approvalBody = exported ? {
                                artifactId: a.id,
                                version: a.version,
                                exportId: exported.id,
                                outputFormat: exported.requestedFormat,
                                sha256: exported.file!.sha256,
                              } : { artifactId: a.id, version: a.version };
                              const producingRun = artifactRunId(p, a.id);
                              const canonical = a.documentId === a.stageId;
                              const derived = !sample && facilitated && canonical;
                              return <>
                                <div className="artifact-selects">
                                  <label className="field">
                                    <span className="field-label">Артефакт этапа</span>
                                    <select
                                      className="input"
                                      name="artifact-document"
                                      aria-label="Артефакт этапа"
                                      value={activeDocument?.documentId}
                                      onChange={(e) => {
                                        setDocumentId(e.target.value);
                                        setArtifactId("");
                                      }}
                                    >
                                      {documents.map((d) => (
                                        <option value={d.documentId} key={d.documentId}>
                                          {d.title}
                                        </option>
                                      ))}
                                    </select>
                                  </label>
                                  <label className="field">
                                    <span className="field-label">Версия артефакта</span>
                                    <select
                                      className="input"
                                      name="artifact-version"
                                      aria-label="Версия артефакта"
                                      value={a.id}
                                      onChange={(e) => setArtifactId(e.target.value)}
                                    >
                                      {versions.map((v) => (
                                        <option key={v.id} value={v.id}>
                                          v{v.version} · {v.title}
                                          {(sample ? v.approved : approved(p, v)) ? " · одобрена" : ""}
                                        </option>
                                      ))}
                                    </select>
                                  </label>
                                </div>
                                <div className="artifact">
                                  <div className="artifact-head">
                                    <span className="artifact-icon" aria-hidden>
                                      v{a.version}
                                    </span>
                                    <div>
                                      <h3>{a.title}</h3>
                                      <small>
                                        {sample
                                          ? "Учебная версия, не результат CTF"
                                          : a.saved
                                            ? `Сервер подтвердил запись${a.savedAt ? ` · ${new Date(a.savedAt).toLocaleString("ru")}` : ""}`
                                            : "Постоянное сохранение не подтверждено"}
                                      </small>
                                      {!sample ? (
                                        <small>
                                          {approved(p, a)
                                            ? "Одобрено вами · подтверждено сервером для этой версии"
                                            : "Пользовательское одобрение этой версии не подтверждено"}
                                        </small>
                                      ) : null}
                                    </div>
                                  </div>
                                  {p.workflowVersion === 2 && a.review ? <section className="note" aria-label="Проверка результата" data-testid="result-review">
                                    <h4>{a.review?.state === "ready" ? "Независимая проверка подтверждена" : a.review?.state === "research_blocked" ? "Не хватает обязательных источников" : "Независимая проверка не подтверждена"}</h4>
                                    <p>Сохранение и скачивание не означают готовность к применению или ваше одобрение.</p>
                                    {a.review?.reasons.length ? <ul>{a.review.reasons.map((reason, i) => <li key={i}>{reason}</li>)}</ul> : null}
                                    {a.review?.missing.length ? <p>Не хватает: {a.review.missing.map(item => ({ independent_result_review: "независимой проверки этой версии", source_evidence: "подтверждённых источников" }[item] || item)).join("; ")}.</p> : null}
                                  </section> : null}
                                  {a.content || !a.file ? (
                                    <div className="document"><MessageMarkdown text={a.content} /></div>
                                  ) : (
                                    <p className="note">
                                      Файл «{a.file.name}» не текстовый или слишком
                                      большой для просмотра. Скачайте его, чтобы открыть.
                                    </p>
                                  )}
                                </div>
                                {p.workflowVersion === 2 && p.workflowState?.phase === "result_ready" && Boolean(a.review) ? <section aria-label="Доработка результата">
                                  <label>Замечание к выбранной версии<textarea aria-label="Замечание к выбранной версии" rows={3} maxLength={3000} value={p.draftMessage}
                                    disabled={block || Boolean(p.workflowPending)} onChange={event => patch({ draftMessage: event.target.value })} /></label>
                                  <button className="secondary" disabled={block || Boolean(p.workflowPending) || !p.draftMessage.trim() || !a.saved}
                                    onClick={() => { void performWorkflow({ type: "revise_result", artifactId: a.id, version: a.version, text: p.draftMessage }); }}>Доработать выбранную версию</button>
                                  <p className="muted">Создадим новую версию с тем же выбором и подтверждёнными уточнениями. Прежняя версия останется доступна.</p>
                                </section> : null}
                                <div className="artifact-actions">
                                  {!sample ? (
                                    <button
                                      className="primary"
                                      disabled={
                                        block ||
                                        Boolean(p.pending) ||
                                        approved(p, a) ||
                                        a.id !== versions[0]?.id ||
                                        !a.saved ||
                                        (p.workflowVersion === 2 && (a.review?.state !== "ready" || Boolean(p.workflowState?.nextStageId))) ||
                                        (p.outputFormat !== "md" && !exported)
                                      }
                                      onClick={() => perform("approve", approvalBody, a.id)}
                                    >
                                      {approved(p, a) ? "Версия согласована" : "Согласовать результат"}
                                    </button>
                                  ) : null}
                                  {derived && a.saved && a.file && p.serverId && producingRun ? (
                                    <ResultDownload
                                      key={`${p.serverId}/${producingRun}/${a.id}`}
                                      api={api} projectId={p.serverId} runId={producingRun} artifactId={a.id}
                                      formats={capabilities.downloadFormats ?? []}
                                      loadingFormats={loadingCapabilities} retryFormats={retryCapabilities}
                                      onDownload={() => track("file_download_handed", { runId: producingRun, artifactId: a.id })}
                                    />
                                  ) : derived && a.saved ? (
                                    <p className="helper">Полный исходник версии недоступен для скачивания.</p>
                                  ) : null}
                                  {exported?.file && !sample && !derived ? (
                                    <a
                                      className="primary"
                                      href={exported.file.downloadUrl}
                                      download={exported.file.name}
                                    >
                                      Скачать {exported.requestedFormat.toUpperCase()} · {bytes(exported.file.sizeBytes ?? 0)}
                                    </a>
                                  ) : null}
                                  {a.file && !sample && !derived && (p.outputFormat === "md" || !canonical) ? (
                                    <a
                                      className="secondary"
                                      href={a.file.downloadUrl}
                                      download={a.file.name}
                                      onClick={() =>
                                        track("file_download_handed", {
                                          runId: artifactRunId(p, a.id),
                                          artifactId: a.id,
                                        })
                                      }
                                    >
                                      Скачать {a.file.name}
                                      {a.file.sizeBytes !== null ? ` · ${bytes(a.file.sizeBytes)}` : ""}
                                    </a>
                                  ) : null}
                                  {p.outputFormat === "md" && !facilitated ? (
                                    <button
                                      className="secondary"
                                      hidden={!a.content && Boolean(a.file)}
                                      onClick={() => {
                                        downloadText(a);
                                        track("text_download_handed", {
                                          runId: artifactRunId(p, a.id),
                                          artifactId: a.id,
                                        });
                                      }}
                                    >
                                      Скачать текст версии
                                    </button>
                                  ) : null}
                                  {!sample && !facilitated ? (
                                    <button
                                      className="secondary"
                                      disabled={block || !a.saved || !p.serverId || Boolean(p.pending)}
                                      onClick={downloadZip}
                                    >
                                      Скачать ZIP версии
                                    </button>
                                  ) : null}
                                </div>
                                {skillTarget && (!facilitated || isImplementer) ? (
                                  <ResultSkillPanel
                                    key={`${skillTarget.projectId}/${skillTarget.runId}/${skillTarget.artifactId}/v${skillTarget.version}`}
                                    api={api} target={skillTarget} saved={a.saved} approved={approved(p, a)} hasFile={Boolean(a.file)}
                                    blocked={block || Boolean(p.pending)}
                                  />
                                ) : null}
                                {!sample ? (
                                  <p className="helper">
                                    Для доработки напишите замечание в диалоге. Новая
                                    версия появится только из ответа CTF; прежняя
                                    останется доступна.
                                  </p>
                                ) : null}
                              </>;
                            })() : (
                              <div className="artifact-empty">
                                <span aria-hidden>▤</span>
                                <h3>Здесь появится артефакт этапа</h3>
                                <p>
                                  Результат, его версии и подтверждение сохранения
                                  будут получены из сервиса. Пока этап только в плане.
                                </p>
                              </div>
                            )}
                          </>
                        ) : null}
                      </div>
                    </aside>
                  </div>
                </section>
              ) : null}
            </main>
            {onboarding && p && !facilitated ? (
              <aside className="aside" aria-label="Состояние работы">
                <h3>Сейчас</h3>
                <div className="aside-item">
                  <small>Этап</small>
                  <strong>{STEP_NAMES[p.step]}</strong>
                  <div className="progress-track" aria-hidden>
                    <div className="progress-fill" style={{ width: `${((p.step + 1) / 5) * 100}%` }} />
                  </div>
                </div>
                <div className="aside-item">
                  <small>Следующий шаг</small>
                  <strong>{nextStep}</strong>
                </div>
                <div className="aside-item">
                  <small>{GUIDE[p.step].title}</small>
                  <p>{GUIDE[p.step].text}</p>
                </div>
                <div className="aside-item">
                  <small>Сервис</small>
                  <strong>
                    {api.available
                      ? "CTF подключён — запуск после согласования плана"
                      : "CTF пока не подключён. Подготовка проекта работает локально."}
                  </strong>
                </div>
              </aside>
            ) : null}
          </div>
        </div>
      </div>
      {preview ? (
        <div className="modal-backdrop">
          <section
            className="file-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="file-preview-title"
          >
            <div className="section-heading">
              <h2 id="file-preview-title">{preview.name}</h2>
              <button autoFocus className="secondary small" onClick={() => setPreview(null)}>
                Закрыть просмотр
              </button>
            </div>
            <p className="muted">
              Без выполнения содержимого. Для текстовых файлов — первые 16 КБ,
              оригинал хранится полностью.
            </p>
            <pre>{preview.text}</pre>
          </section>
        </div>
      ) : null}
    </>
  );
}

const NAV_STEPS = [...STEP_NAMES, "Рабочее пространство"];
const GUIDE = [
  {
    title: "Не нужно начинать с идеального ТЗ",
    text: "Расскажите о ситуации и добавьте имеющиеся материалы. Команда получает содержание файлов только при явном запуске.",
  },
  {
    title: "Неизвестное можно назвать неизвестным",
    text: "Ответ «пока не знаю» лучше выдуманного факта. Во время работы фасилитатор вернётся за уточнением.",
  },
  {
    title: "Вы участвуете в выборе",
    text: "Вы видите, зачем нужна роль и что она должна передать дальше. Роли ИИ не заменяют проверку реальными специалистами.",
  },
  {
    title: "Каждый этап оставляет результат",
    text: "Артефакты и версии появятся в рабочем пространстве. Там можно задать вопрос, попросить доработку или согласовать результат.",
  },
];
const CAPABILITIES = [
  {
    kicker: "01 / РЕШЕНИЕ",
    title: "Разобраться в незнакомой области",
    text: "Собрать основания, сравнить варианты, обозначить неизвестное.",
  },
  {
    kicker: "02 / МАТЕРИАЛЫ",
    title: "Подготовить документ или план",
    text: "Приложить вводные и согласовать ожидаемый результат.",
  },
  {
    kicker: "03 / ПРОВЕРКА",
    title: "Посмотреть на задачу с разных сторон",
    text: "Обсудить состав AI-команды и проверить допущения.",
  },
];

function PaperclipIcon() {
  return (
    <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m20.5 11.5-8.8 8.8a5 5 0 0 1-7.1-7.1l9.2-9.2a3.5 3.5 0 0 1 5 5l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5" />
    </svg>
  );
}
