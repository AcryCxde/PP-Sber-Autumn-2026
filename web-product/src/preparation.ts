export type PreliminaryAnalysis = {
  id: string; revision: number; inputHash: string; state: "complete" | "partial";
  findings: string[]; approaches: string[]; assumptions: string[]; unknowns: string[]; sourceIds: string[];
  externalClaims: { findingIndex: number; sourceId: string; quote: string }[];
};
export type SourceEvidence = { id: string; url: string; title: string; excerpt: string; fetchedAt: string; attemptId: string; stageId: string };
export type Research = {
  version: 1; revision: number; state: "running" | "complete" | "partial" | "blocked" | "outcome_unknown";
  attemptId: string; stageId: string; capabilities: { search: "unavailable" | "denied" | "configured"; read: "unavailable" | "denied" | "configured" };
  reasons: ("tool_unavailable" | "access_denied" | "provider_error" | "network_error" | "no_relevant_result")[];
  sources: SourceEvidence[];
};
const obj = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const text = (v: unknown, max = 2000): v is string => typeof v === "string" && Boolean(v.trim()) && v.length <= max && !v.includes("CORETEAMS_");
const list = (v: unknown, min: number, max: number, length = 2000): v is string[] => Array.isArray(v) && v.length >= min && v.length <= max && v.every(x => text(x, length)) && new Set(v).size === v.length;
const revision = (v: unknown) => Number.isSafeInteger(v) && Number(v) >= 1;
const member = (v: unknown, values: readonly string[]) => typeof v === "string" && values.includes(v);
const sourceId = (v: unknown): v is string => typeof v === "string" && /^source:[0-9a-f-]{36}$/.test(v);
export function sourceUrl(value: unknown): value is string {
  if (typeof value !== "string" || value.length > 2048 || /[^\x21-\x7e]/.test(value)) return false;
  try {
    const url = new URL(value), host = url.hostname;
    return url.protocol === "https:" && !url.username && !url.password && !url.port && !url.search && !url.hash &&
      /^[a-z0-9.-]+$/.test(host) && host.includes(".") && !host.endsWith(".") && !host.includes("..") &&
      !/\.(local|internal|localhost|invalid)$/.test(host) && /^[a-z][a-z0-9-]*$/.test(host.split(".").at(-1)!);
  } catch { return false; }
}
export function parseResearch(value: unknown): Research {
  if (!obj(value) || value.version !== 1 || !revision(value.revision) ||
    !member(value.state, ["running", "complete", "partial", "blocked", "outcome_unknown"]) ||
    !text(value.attemptId, 160) || value.stageId !== "facilitation" || !obj(value.capabilities) ||
    !member(value.capabilities.search, ["unavailable", "denied", "configured"]) ||
    !member(value.capabilities.read, ["unavailable", "denied", "configured"]) ||
    !Array.isArray(value.reasons) || value.reasons.length > 5 || value.reasons.some(v => !member(v, ["tool_unavailable", "access_denied", "provider_error", "network_error", "no_relevant_result"])) ||
    new Set(value.reasons).size !== value.reasons.length || !Array.isArray(value.sources) || value.sources.length > 12)
    throw Error("Некорректное состояние источников");
  const sources = value.sources.map((v: unknown): SourceEvidence => {
    if (!obj(v) || !sourceId(v.id) || !sourceUrl(v.url) || !text(v.title, 300) || !text(v.excerpt) ||
      typeof v.fetchedAt !== "string" || !Number.isFinite(Date.parse(v.fetchedAt)) || !text(v.attemptId, 160) || v.stageId !== value.stageId)
      throw Error("Некорректное свидетельство чтения источника");
    return { id: v.id, url: v.url, title: v.title, excerpt: v.excerpt, fetchedAt: v.fetchedAt, attemptId: v.attemptId, stageId: v.stageId as string };
  });
  if (new Set(sources.map(s => s.id)).size !== sources.length || new Set(sources.map(s => s.url)).size !== sources.length)
    throw Error("Дубли источников");
  return { version: 1, revision: value.revision as number, state: value.state as Research["state"], attemptId: value.attemptId,
    stageId: value.stageId, capabilities: value.capabilities as Research["capabilities"], reasons: value.reasons as Research["reasons"], sources };
}
export function parsePreliminaryAnalysis(value: unknown, research?: Research): PreliminaryAnalysis {
  if (!obj(value) || !text(value.id, 160) || !revision(value.revision) || typeof value.inputHash !== "string" || !/^[0-9a-f]{64}$/.test(value.inputHash) ||
    !member(value.state, ["complete", "partial"]) || !list(value.findings, 1, 32) || !list(value.approaches, 1, 12) ||
    !list(value.assumptions, 0, 32) || !list(value.unknowns, 0, 32) || !list(value.sourceIds, 0, 64, 160) ||
    !Array.isArray(value.externalClaims) || value.externalClaims.length > 64)
    throw Error("Некорректный первичный разбор");
  const ids = value.sourceIds;
  const claims = value.externalClaims.map((v: unknown) => {
    if (!obj(v) || !Number.isSafeInteger(v.findingIndex) || Number(v.findingIndex) < 0 || Number(v.findingIndex) >= (value.findings as string[]).length ||
      !sourceId(v.sourceId) || !ids.includes(v.sourceId) || !text(v.quote) || v.quote.length < 8 ||
      !research?.sources.some(s => s.id === v.sourceId && s.excerpt.includes(v.quote as string)))
      throw Error("Вывод не связан с прочитанным источником");
    return { findingIndex: v.findingIndex as number, sourceId: v.sourceId, quote: v.quote };
  });
  if (ids.some(id => !sourceId(id) && !/^material:[^:]+:[0-9a-f]{64}$/.test(id)) ||
    ids.filter(sourceId).some(id => !claims.some(c => c.sourceId === id))) throw Error("Нет основания вывода");
  return { id: value.id, revision: value.revision as number, inputHash: value.inputHash, state: value.state as PreliminaryAnalysis["state"],
    findings: [...value.findings], approaches: [...value.approaches], assumptions: [...value.assumptions], unknowns: [...value.unknowns], sourceIds: [...ids], externalClaims: claims };
}
export function validatePreparationChange(previous: { preliminaryAnalysis?: PreliminaryAnalysis; research?: Research }, incoming: { preliminaryAnalysis?: PreliminaryAnalysis; research?: Research }) {
  const old = previous.preliminaryAnalysis, next = incoming.preliminaryAnalysis;
  if (old && next && (next.revision < old.revision ||
    ((old.id === next.id || old.revision === next.revision) && JSON.stringify(old) !== JSON.stringify(next))))
    throw Error("Изменилась сохранённая версия разбора");
  const before = previous.research, after = incoming.research;
  if (before && after) {
    if (after.revision < before.revision || (after.revision === before.revision && JSON.stringify(before) !== JSON.stringify(after)))
      throw Error("Изменилась сохранённая версия источников");
    for (const source of before.sources) {
      const current = after.sources.find(s => s.id === source.id);
      if (current && JSON.stringify(current) !== JSON.stringify(source)) throw Error("Изменился прочитанный источник");
    }
  }
}
