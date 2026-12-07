import { projectRuns, type Artifact, type Project } from "./domain.ts";

export type SkillTarget = { projectId: string; runId: string; artifactId: string; version: number };
export type SkillReceipt = SkillTarget & { status: "not_run"; sha256: string };
export type SkillRules = { requiredColumns: string[]; uniqueColumns: string[] };

// Side files (and artifacts from earlier stages) are not the agreed final document.
export function csvSkillTarget(project: Project, artifact: Artifact): SkillTarget | undefined {
  if (!project.serverId || artifact.stageId !== project.stages.at(-1)?.id || artifact.documentId !== artifact.stageId) return;
  const run = projectRuns(project).find(r => r.artifacts.some(a => a.id === artifact.id));
  if (run?.status !== "completed") return;
  return { projectId: project.serverId, runId: run.id, artifactId: artifact.id, version: artifact.version };
}

export function skillRoute({ projectId, runId, artifactId }: SkillTarget, type: "skill" | "implementer-skill" = "skill"): string {
  return `projects/${encodeURIComponent(projectId)}/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}/${type}`;
}

export function parseSkillReceipt(value: unknown, target: SkillTarget): SkillReceipt {
  const v = value as Partial<SkillReceipt> | null;
  if (!v || typeof v !== "object" || v.status !== "not_run" || v.projectId !== target.projectId ||
      v.runId !== target.runId || v.artifactId !== target.artifactId || v.version !== target.version ||
      typeof v.sha256 !== "string" || !/^[0-9a-f]{64}$/.test(v.sha256)) {
    throw new Error("Сервис не подтвердил скилл для выбранной версии.");
  }
  return { ...target, status: v.status, sha256: v.sha256 };
}

export function csvSkillRules(required: string, unique: string): SkillRules {
  const lines = (value: string) => value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  const requiredColumns = lines(required), uniqueColumns = lines(unique);
  if (!requiredColumns.length) throw new Error("Укажите хотя бы один обязательный столбец.");
  if ([requiredColumns, uniqueColumns].some(columns => columns.length > 32 || columns.some(column => [...column].length > 128))) {
    throw new Error("В каждом списке может быть до 32 столбцов, а в названии — до 128 символов.");
  }
  if (new Set(requiredColumns).size !== requiredColumns.length || new Set(uniqueColumns).size !== uniqueColumns.length) {
    throw new Error("Название столбца не должно повторяться в одном списке.");
  }
  return { requiredColumns, uniqueColumns };
}
