import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { ApiError, CtfApi } from "../src/api.ts";
import { csvSkillRules, csvSkillTarget, parseSkillReceipt, skillRoute } from "../src/csvSkill.ts";
import { newProject, type Artifact, type Project, type Run } from "../src/domain.ts";

const target = { projectId: "p/X", runId: "r/X", artifactId: "a/X", version: 2 };
const fakeZip = Buffer.from([80, 75, 5, 6, ...Array(18).fill(0)]);
const receipt = { ...target, status: "not_run", sha256: createHash("sha256").update(fakeZip).digest("hex") } as const;

test("CSV skill targets the completed canonical result, even if a newer version is selected in the project", () => {
  const artifact: Artifact = { id: target.artifactId, stageId: "result", documentId: "result", version: target.version, saved: true, title: "Итог", content: "Проверяем CSV" };
  const run: Run = { id: target.runId, stageId: "result", revision: 1, status: "completed", messages: [], artifacts: [artifact] };
  const p: Project = { ...newProject(), serverId: target.projectId, runs: [run], run: { ...run, id: "new", artifacts: [{ ...artifact, id: "new", version: 3 }] } };
  assert.deepEqual(csvSkillTarget(p, artifact), target);
  assert.equal(csvSkillTarget(p, { ...artifact, stageId: "options" }), undefined);
  assert.equal(csvSkillTarget(p, { ...artifact, documentId: "report.csv" }), undefined);
  assert.equal(csvSkillTarget({ ...p, runs: [{ ...run, status: "failed" }] }, artifact), undefined);
});

test("CSV skill parses column names by line and never confirms a different version or trial status", () => {
  assert.deepEqual(csvSkillRules(" Номер заявки \r\nДата\n\nПакет, код", "Номер заявки\nПакет, код"), {
    requiredColumns: ["Номер заявки", "Дата", "Пакет, код"], uniqueColumns: ["Номер заявки", "Пакет, код"],
  });
  assert.throws(() => csvSkillRules("  ", ""), /обязательный столбец/);
  assert.throws(() => csvSkillRules("Номер\nНомер", ""), /повторяться/);
  assert.throws(() => csvSkillRules("А".repeat(129), ""), /128 символов/);
  for (const change of [{ runId: "other" }, { projectId: "other" }, { artifactId: "other" },
    { version: 3 }, { status: "verified" }, { sha256: "bad" }]) {
    assert.throws(() => parseSkillReceipt({ ...receipt, ...change }, target), /не подтвердил/);
  }
});

test("CSV skill understands only the exact not-found response and verifies the downloaded bytes", async () => {
  const requests: { url: string; method: string | undefined; body: BodyInit | null | undefined }[] = [];
  const replies = [Response.json({ code: "skill_not_found" }, { status: 404 }), Response.json(receipt),
    new Response(fakeZip, { headers: { "Content-Type": "application/zip" } }),
    new Response(Buffer.concat([fakeZip, Buffer.from([0])]), { headers: { "Content-Type": "application/zip" } }),
    Response.json({ code: "project_not_found" }, { status: 404 })];
  const api = new CtfApi("https://coreteams.test/api/v2", true, async (url, init) => {
    requests.push({ url: String(url), method: init?.method, body: init?.body });
    return replies.shift()!;
  });
  const route = `https://coreteams.test/api/v2/${skillRoute(target)}`;
  assert.equal(route, "https://coreteams.test/api/v2/projects/p%2FX/runs/r%2FX/artifacts/a%2FX/skill");
  assert.equal(await api.csvSkill(target), null);
  const rules = { requiredColumns: ["Номер"], uniqueColumns: [] };
  assert.deepEqual(await api.createCsvSkill(target, rules), receipt);
  assert.deepEqual(requests[1], { url: route, method: "POST", body: JSON.stringify(rules) });
  assert.deepEqual(Buffer.from(await (await api.downloadCsvSkill(receipt)).arrayBuffer()), fakeZip);
  assert.equal(requests[2].url, `${route}/zip`);
  await assert.rejects(api.downloadCsvSkill(receipt), /не совпадает/);
  await assert.rejects(api.csvSkill(target), (e: unknown) => e instanceof ApiError && e.status === 404);
  assert.equal(replies.length, 0);
});
