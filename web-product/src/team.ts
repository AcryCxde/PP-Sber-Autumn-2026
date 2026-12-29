import type { Run } from "./domain.ts";

export type Team = {
  schemaVersion: 1; revision: number;
  agents: { id: string; version: number; name: string; registration: "requested" | "available" | "failed"; reason: "registration_failed" | "runtime_unavailable" | null }[];
  assignments: { id: string; runId: string; stageId: string; agentId: string; agentVersion: number; callId: string; taskLabel: string; expectedOutcome: string; state: TeamStatus; contributionId: string | null }[];
  roleEvents: { id: string; assignmentId: string; callId: string; agentId: string; agentVersion: number; stageId: string; runId: string; type: TeamStatus; at: string; taskLabel: string }[];
};
export type TeamStatus = "sent" | "working" | "paused" | "returned" | "accepted" | "failed" | "cancelled" | "outcome_unknown";
export type TeamOperation = { competence: string; requestId: string; source: "team_note"; intent: "add" };
const obj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === "string" && Boolean(v.trim()) && v.length <= 200;
const positive = (v: unknown) => Number.isSafeInteger(v) && Number(v) >= 1;
const status = (v: unknown) => ["sent", "working", "paused", "returned", "accepted", "failed", "cancelled", "outcome_unknown"].includes(String(v));
export function parseTeam(value: unknown): Team {
  if (!obj(value) || value.schemaVersion !== 1 || !Number.isSafeInteger(value.revision) || Number(value.revision) < 0 ||
    !Array.isArray(value.agents) || !Array.isArray(value.assignments) || !Array.isArray(value.roleEvents)) throw Error("Несовместимый реестр команды");
  for (const agent of value.agents) if (!obj(agent) || !text(agent.id) || !positive(agent.version) || !text(agent.name) ||
    !["requested", "available", "failed"].includes(String(agent.registration)) || ![null, "registration_failed", "runtime_unavailable"].includes(agent.reason as string | null)) throw Error("Некорректная регистрация участника");
  for (const a of value.assignments) if (!obj(a) || ![a.id, a.runId, a.stageId, a.agentId, a.callId, a.taskLabel].every(text) || !positive(a.agentVersion) || !status(a.state) ||
    !["comparison", "findings", "review", "edited_text"].includes(String(a.expectedOutcome)) || !(a.contributionId === null || text(a.contributionId)) ||
    !value.agents.some(agent => agent.id === a.agentId && agent.version === a.agentVersion)) throw Error("Некорректное назначение участника");
  for (const e of value.roleEvents) if (!obj(e) || ![e.id, e.assignmentId, e.callId, e.agentId, e.stageId, e.runId, e.taskLabel].every(text) || !positive(e.agentVersion) || !status(e.type) ||
    typeof e.at !== "string" || !Number.isFinite(Date.parse(e.at)) || !value.assignments.some(a => a.id === e.assignmentId && a.runId === e.runId && a.callId === e.callId && a.agentId === e.agentId && a.agentVersion === e.agentVersion && a.stageId === e.stageId)) throw Error("Некорректное событие участника");
  for (const entries of [value.agents, value.assignments, value.roleEvents]) if (new Set(entries.map(e => e.id)).size !== entries.length) throw Error("Дубли реестра команды");
  return value as Team;
}
export const teamStatusLabel: Record<TeamStatus, string> = { sent: "Задание отправлено", working: "В работе", paused: "Приостановлено", returned: "Ответ получен, ещё не принят", accepted: "Вклад принят", failed: "Ошибка", cancelled: "Отменено", outcome_unknown: "Исход не подтверждён" };

type ActivityRun = Pick<Run, "id" | "stageId" | "messages" | "roleEvents" | "retryAttemptId" | "retryCount" | "status">;

// ProductRun.id is stable across retries. The team ledger uses Run.id instead.
// backend/product.py projects this UUID into message and event IDs in link order.
// Ignore free text, client-generated IDs and unrecognised shapes.
const projectedId = /^([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}):(user|end|\d+)$/i;

function lastAttempt(run: ActivityRun) {
  if (run.retryAttemptId) return run.retryAttemptId;
  const ids = new Set<string>();
  for (const message of run.messages) {
    const match = projectedId.exec(message.id);
    if (!match) continue;
    const [, id, suffix] = match;
    const expected = suffix === "user" ? "user" : suffix === "end" ? "system" : "facilitator";
    if (message.role === expected) ids.add(id);
  }
  // An old snapshot may already have the retry count but no messages from the
  // new attempt. Never present assignments from the previous attempt as active.
  if (ids.size >= (run.retryCount ?? 0) + 1) return [...ids].at(-1);
  const events = new Set<string>();
  for (const event of run.roleEvents ?? []) {
    const match = projectedId.exec(event.id);
    if (match && /^\d+$/.test(match[2])) events.add(match[1]);
  }
  if (events.size >= (run.retryCount ?? 0) + 1 && [...ids].every(id => events.has(id))) {
    return [...events].at(-1);
  }
}

export function teamActivity(team?: Team, run?: ActivityRun) {
  const attempt = run && lastAttempt(run);
  const linked = team?.assignments.filter(a => run && a.stageId === run.stageId &&
    (a.runId === attempt || (!run.retryCount && a.runId === run.id))) ?? [];
  const scope = !linked.length ? "project" : run?.retryCount ? "retry" : "run";
  const assignments = (linked.length ? linked : team?.assignments ?? []).map(a => ({
    ...a,
    name: team?.agents.find(agent => agent.id === a.agentId && agent.version === a.agentVersion)?.name ?? "Участник",
    label: a.state === "working" && (scope === "project" || run?.status !== "running")
      ? "Работа начата" : teamStatusLabel[a.state],
  }));
  // Prefer the ledger's sequence over client time or event timestamps.
  const ordered = new Map(assignments.map(a => [a.id, a]));
  for (const event of team?.roleEvents ?? []) {
    const assignment = ordered.get(event.assignmentId);
    if (!assignment) continue;
    ordered.delete(assignment.id);
    ordered.set(assignment.id, assignment);
  }
  const latest = new Map<string, typeof assignments[number]>();
  for (const a of [...ordered.values()].reverse()) {
    if (!latest.has(a.agentId)) latest.set(a.agentId, a);
  }
  return { scope, assignments, latest: [...latest.values()] };
}
