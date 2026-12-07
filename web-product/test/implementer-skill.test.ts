import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { CtfApi } from "../src/api.ts";
import { IMPLEMENTER_ROLE, newProject, projectPayload, projectPerspective } from "../src/domain.ts";
import { parseImplementerSkillReceipt } from "../src/implementerSkill.ts";

const target = { projectId: "project-a", runId: "run-a", artifactId: "a1", version: 1 };
const zip = Uint8Array.from([80, 75, 5, 6, ...Array(18).fill(0)]);
const receipt = {
  ...target,
  technicalRunId: "technical-run-a",
  resultVersionId: "a1",
  status: "not_run",
  sha256: createHash("sha256").update(zip).digest("hex"),
};
const route = "/api/v2/projects/project-a/runs/run-a/artifacts/a1/implementer-skill";

test("implementer default is one technical stage and omits the decision-owner preparation form", () => {
  const owner = { ...newProject(), answers: ["Решение", "Пользователь", "Сроки"] };
  const implementer = { ...owner, ...projectPerspective(owner, true) };
  assert(implementer.team.includes(IMPLEMENTER_ROLE));
  assert.deepEqual(implementer.stages.map(stage => stage.id), ["result"]);
  assert.deepEqual(projectPayload(implementer).answers, ["", "", ""]);
  assert.deepEqual(implementer.answers, owner.answers);
  assert.deepEqual(projectPerspective(implementer, false), { team: owner.team, stages: owner.stages });
  const edited = { ...implementer, stages: [{ ...implementer.stages[0], title: "Моя проверка" }] };
  assert.deepEqual(projectPerspective(edited, false).stages, edited.stages);
});

test("implementer receipt refuses mismatched projects, runs and result versions", () => {
  assert.deepEqual(parseImplementerSkillReceipt(receipt, target), receipt);
  for (const mismatch of [{ projectId: "project-b" }, { runId: "run-b" }, { artifactId: "a2" },
    { version: 2 }, { resultVersionId: "a2" }, { technicalRunId: "" }, { status: "verified" }]) {
    assert.throws(() => parseImplementerSkillReceipt({ ...receipt, ...mismatch }, target));
  }
});

test("implementer uses a no-rules POST and checks downloaded bytes against the saved SHA", async () => {
  const calls: [string, string, BodyInit | null | undefined][] = [];
  let download = zip;
  const api = new CtfApi("http://fixture.test/api/v2", true, async (input, config) => {
    const path = new URL(String(input)).pathname;
    calls.push([path, config?.method ?? "GET", config?.body]);
    if (path === `${route}/zip`) return new Response(download, { headers: { "Content-Type": "application/zip" } });
    if (config?.method === "POST") return Response.json(receipt, { status: 201 });
    return Response.json({ code: "skill_not_found" }, { status: 404 });
  });
  assert.equal(await api.implementerSkill(target), null);
  const created = await api.createImplementerSkill(target);
  const blob = await api.downloadImplementerSkill(created);
  assert.deepEqual(new Uint8Array(await blob.arrayBuffer()), zip);
  assert.deepEqual(calls, [[route, "GET", undefined], [route, "POST", "{}"], [`${route}/zip`, "GET", undefined]]);
  download = Uint8Array.from([...zip, 0]);
  await assert.rejects(api.downloadImplementerSkill(created), /Архив не совпадает/);
});
