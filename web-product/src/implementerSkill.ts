import { parseSkillReceipt, type SkillReceipt, type SkillTarget } from "./csvSkill.ts";

export type ImplementerSkillReceipt = SkillReceipt & { technicalRunId: string; resultVersionId: string };

export function parseImplementerSkillReceipt(value: unknown, target: SkillTarget): ImplementerSkillReceipt {
  const receipt = parseSkillReceipt(value, target);
  const metadata = value as Partial<ImplementerSkillReceipt>;
  if (metadata.resultVersionId !== target.artifactId || typeof metadata.technicalRunId !== "string" ||
      !/^[\w-]{1,64}$/.test(metadata.technicalRunId)) {
    throw new Error("Сервис не подтвердил запуск и сохранённую версию результата для скилла.");
  }
  return { ...receipt, resultVersionId: metadata.resultVersionId, technicalRunId: metadata.technicalRunId };
}
