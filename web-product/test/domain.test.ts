import test from "node:test";
import assert from "node:assert/strict";
import {
  parseRun,
  mergeRun,
  newProject,
  readProjects,
  exampleProject,
  latest,
  projectPayload,
} from "../src/domain.ts";
import * as domain from "../src/domain.ts";
const base = () => ({
  id: "r1",
  revision: 1,
  status: "running",
  stageId: "understand",
  messages: [],
  artifacts: [],
});
test("run requires real question and validates numeric usage", () => {
  assert.throws(() => parseRun({ ...base(), status: "clarification" }));
  assert.throws(() => parseRun({ ...base(), usage: { inputTokens: -1 } }));
  assert.throws(() => parseRun({ ...base(), usage: { cost: 3 } }));
  assert.deepEqual(
    parseRun({
      ...base(),
      usage: { inputTokens: 0, outputTokens: 1, cost: 0, currency: "USD" },
    }).usage,
    { inputTokens: 0, outputTokens: 1, cost: 0, currency: "USD" },
  );
  assert.equal(parseRun(base()).usage, undefined);
});
test("saved means explicit timestamp, duplicate artifact IDs are rejected", () => {
  const a = {
    id: "a1",
    documentId: "d1",
    stageId: "understand",
    version: 1,
    title: "Result",
    content: "Plain text",
    saved: true,
  };
  assert.throws(() => parseRun({ ...base(), artifacts: [a] }));
  assert.throws(() =>
    parseRun({
      ...base(),
      artifacts: [
        { ...a, saved: false },
        { ...a, saved: false },
      ],
    }),
  );
});
test("schema preserves every version and rejects stale revisions", () => {
  const p = newProject();
  p.run = parseRun({ ...base(), revision: 3 });
  assert.equal(mergeRun(p, parseRun(base())), p);
  const ex = exampleProject();
  assert.equal(ex.run!.artifacts.length, 4);
  assert.equal(latest(ex.run!.artifacts, "options")?.version, 2);
});
test("unknown stages rejected; preparation includes team and context", () => {
  const p = newProject();
  assert.throws(() => mergeRun(p, parseRun({ ...base(), stageId: "unknown" })));
  assert.deepEqual(projectPayload(p).team, p.team);
  assert.equal(projectPayload(p).context, p.context);
});
test("draft round trip and no destructive fallback on corruption", () => {
  const p = newProject();
  p.title = "Task";
  const raw = JSON.stringify({ version: 2, projects: [p] });
  assert.equal(readProjects(raw)[0].id, p.id);
  assert.throws(() => readProjects("broken"));
  assert.throws(() =>
    readProjects(JSON.stringify({ version: 1, projects: [p] })),
  );
  assert.throws(() =>
    readProjects(
      JSON.stringify({ version: 2, projects: [{ ...p, stages: [] }] }),
    ),
  );
});
test("no artificial project quota; sample reports no CTF usage", () => {
  const projects = Array.from({ length: 5 }, () => newProject());
  assert.equal(
    readProjects(JSON.stringify({ version: 2, projects })).length,
    5,
  );
  assert.equal(exampleProject().run?.usage, undefined);
});
test("historical versions survive partial snapshots; changing an existing version fails", () => {
  const p = exampleProject(),
    old = p.run!;
  const partial = { ...old, revision: 3, artifacts: [old.artifacts[3]] };
  assert.equal(mergeRun(p, partial).run!.artifacts.length, 4);
  assert.throws(() =>
    mergeRun(p, {
      ...old,
      revision: 3,
      artifacts: [
        { ...old.artifacts[0], content: "Changed immutable content" },
      ],
    }),
  );
  assert.throws(() => parseRun({ ...base(), usage: { requests: 1.5 } }));
});
test("facilitator answer draft survives reload", () => {
  const p = newProject();
  p.answerDraft = { questionId: "q1", text: "Safe draft" };
  assert.deepEqual(
    readProjects(JSON.stringify({ version: 2, projects: [p] }))[0].answerDraft,
    p.answerDraft,
  );
});
test("latest role evidence follows snapshot order, not timestamps or the planned team", () => {
  const event = (id: string, roleId: string, type: domain.RoleEvent["type"], at: string): domain.RoleEvent => ({ id, roleId, type, at });
  const started = event("1", "architect", "role.started", "2026-12-17T10:02:00Z");
  const failed = event("2", "dev", "role.failed", "2026-12-17T10:01:00Z");
  const completed = event("3", "architect", "role.completed", "2026-12-17T10:00:00Z");
  const restarted = event("4", "dev", "role.started", "2026-12-17T09:59:00Z");
  const run = parseRun({ ...base(), roleEvents: [started, failed, completed, restarted] });
  assert.deepEqual(domain.latestRoleEvents(run), [completed, restarted]);
  assert.deepEqual(run.roleEvents, [started, failed, completed, restarted], "History is not reduced in place");
  assert.deepEqual(domain.latestRoleEvents(), []);
  assert.deepEqual(domain.latestRoleEvents(parseRun(base())), []);
  assert.deepEqual(domain.latestRoleEvents(parseRun({ ...base(), roleEvents: [] })), []);
  const p = { ...newProject(), runs: [run], run: parseRun({ ...base(), id: "rework" }) };
  assert.deepEqual(domain.latestRoleEvents(p.run), [], "Closed runs and selected roles are not current evidence");
  const next = event("new", "test", "role.finished", "2026-12-17T11:00:00Z");
  assert.deepEqual(domain.latestRoleEvents({ ...p.run, roleEvents: [next] }), [next]);
  assert.deepEqual(domain.projectRuns(p)[0].roleEvents, run.roleEvents);
});
test("role evidence localizes public backend roles and distinguishes confirmed outcomes", () => {
  for (const [id, label] of Object.entries({ architect: "Архитектор", cto: "Технический директор",
    dev: "Разработчик", facilitator: "Фасилитатор", keeper: "Хранитель знаний", test: "Тестировщик" }))
    assert.equal(domain.roleName(id), label);
  assert.equal(domain.roleName("researcher"), "Исследователь");
  assert.equal(domain.roleName("future-role"), "future-role", "Unknown historical roles retain their identity");
  for (const [type, label] of Object.entries({ "role.started": "работа начата", "role.completed": "работа завершена",
    "role.failed": "ошибка при выполнении", "role.finished": "Работа роли завершилась · исход не сообщён" }))
    assert.equal(domain.roleEventLabel(type as domain.RoleEvent["type"]), label);
});
const plan = () => ({ summary: "Проверим решение до вложений", unknowns: ["Спрос неизвестен"],
  stages: newProject().stages.map(s => ({ ...s, title: `План: ${s.title}` })) });
const preparation = () => ({ ...base(), stageId: "facilitation", facilitation: true,
  status: "completed", facilitatorPlan: plan() });
test("preparation validates the structured final plan, never promotes prose or artifacts", () => {
  assert.deepEqual(parseRun(preparation()).facilitatorPlan, plan());
  for (const facilitatorPlan of [undefined, null, {}, { ...plan(), summary: " " },
    { ...plan(), unknowns: [""] }, { ...plan(), stages: [] },
    { ...plan(), stages: [plan().stages[0], plan().stages[0]] },
    { ...plan(), stages: [{ id: "facilitation", title: "Prep", goal: "No" }] }])
    assert.throws(() => parseRun({ ...preparation(), facilitatorPlan }));
  assert.throws(() => parseRun({ ...preparation(), facilitation: "true" }));
  assert.throws(() => parseRun({ ...preparation(), stageId: "understand" }));
  assert.throws(() => parseRun({ ...preparation(), facilitation: undefined }));
  assert.equal(parseRun(base()).facilitation, undefined);
  assert.equal(parseRun({ ...base(), stageId: "facilitation" }).facilitation, undefined);
  assert.throws(() => parseRun({ ...preparation(), facilitatorPlan: { ...plan(), stages: Array.from({ length: 13 }, (_, i) => ({ id: `s${i}`, title: "Stage", goal: "Goal" })) } }));
  assert.throws(() => parseRun({ ...preparation(), artifacts: [{ id: "fake", documentId: "prep", stageId: "facilitation", version: 1, title: "Not a result", content: "Prose", saved: false }] }));
});
test("preparation snapshot and exact answer draft survive reload without becoming deliverables", () => {
  const p = { ...newProject(), workflow: "facilitated" as const, step: 4 };
  const waiting = parseRun({ ...preparation(), status: "waiting_for_input", facilitatorPlan: undefined,
    question: { id: "fork-1", questions: [{ text: "Какой срок?", header: null, options: [], multi_select: false, allow_custom: true }] } });
  const draft = { questionId: "fork-1", answers: { "Какой срок?": { selected: [], custom: "Через месяц" } } };
  const stored = readProjects(JSON.stringify({ version: 3, projects: [{ ...mergeRun(p, waiting), answerDraft: draft }] }))[0];
  assert.equal(stored.run!.id, waiting.id);
  assert.equal(stored.run!.facilitation, true);
  assert.deepEqual(stored.answerDraft, draft);
  assert.deepEqual(domain.projectArtifacts(stored), []);
  assert.equal(projectPayload(stored).workflow, "facilitated");
  assert.equal(projectPayload(newProject()).workflow, undefined);
});
test("accepted preparation transitions to execution once and retains immutable preparation history", () => {
  const p = { ...newProject(), workflow: "facilitated" as const };
  const prepared = mergeRun(p, parseRun(preparation()));
  assert.throws(() => domain.executionPayload(prepared));
  const accepted = domain.acceptFacilitatorPlan(prepared);
  assert.equal(accepted.acceptedFacilitationRunId, "r1");
  assert.deepEqual(accepted.stages, plan().stages);
  const body = domain.executionPayload(accepted);
  assert.equal(body.facilitationRunId, "r1");
  // Frozen brief stages, not model wording, are sent for server stale-input validation.
  assert.deepEqual(body.stages, p.stages);
  const execution = parseRun({ ...base(), id: "execution-1" });
  const next = domain.mergeExecution(accepted, execution, "r1");
  assert.equal(next.run!.id, "execution-1");
  assert.equal(next.runs![0].id, "r1");
  assert.deepEqual(next.runs![0].facilitatorPlan, plan());
  assert.throws(() => domain.mergeExecution(next, execution, "r1"));
  assert.throws(() => domain.mergeExecution(accepted, execution, "foreign"));
  assert.throws(() => domain.executionPayload(next));
  assert.equal(readProjects(JSON.stringify({ version: 3, projects: [next] }))[0].runs![0].facilitation, true);
  assert.throws(() => mergeRun(prepared, parseRun({ ...preparation(), facilitatorPlan: { ...plan(), summary: "Changed" } })));
});
test("both personas can receive a plan without artificial questions; unready preparations cannot start work", () => {
  for (const implementer of [false, true]) {
    const draft = { ...newProject(), workflow: "facilitated" as const };
    const p = { ...draft, ...domain.projectPerspective(draft, implementer) };
    const ready = mergeRun(p, parseRun({ ...preparation(), facilitatorPlan: { ...plan(), stages: p.stages } }));
    assert.equal(ready.run!.question, undefined);
    assert.equal(domain.executionPayload(domain.acceptFacilitatorPlan(ready)).stageId, p.stages[0].id);
    for (const status of ["running", "failed", "outcome_unknown"]) {
      const unready = mergeRun(p, parseRun({ ...preparation(), status, facilitatorPlan: undefined }));
      assert.throws(() => domain.acceptFacilitatorPlan(unready));
      assert.throws(() => domain.executionPayload(unready));
    }
    assert.throws(() => mergeRun(p, parseRun({ ...preparation(), facilitatorPlan: { ...plan(), stages: [{ id: "foreign", title: "Other", goal: "Other" }] } })));
  }
});
test("restart preparation preserves identity and history without allowing work", () => {
  const p = { ...newProject(), workflow: "facilitated" as const, serverId: "server-1" };
  for (const ready of [mergeRun(p, parseRun(preparation())),
    mergeRun(p, parseRun({ ...preparation(), status: "failed", facilitatorPlan: undefined, errorCode: "facilitator_plan_invalid" }))]) {
    const next = domain.restartFacilitation(ready);
    assert.equal(next.id, p.id);
    assert.equal(next.serverId, p.serverId);
    assert.equal(next.step, 0);
    assert.equal(next.run, undefined);
    assert.equal(next.acceptedFacilitationRunId, undefined);
    assert.deepEqual(next.runs, [ready.run]);
    assert.throws(() => domain.executionPayload(next));
    const reloaded = readProjects(JSON.stringify({ version: 3, projects: [next] }))[0];
    const revised = mergeRun(reloaded, parseRun({ ...preparation(), id: "prep-2" }));
    assert.deepEqual(revised.runs, [ready.run]);
    assert.equal(revised.run?.id, "prep-2");
    assert.throws(() => domain.executionPayload(revised));
  }
  assert.throws(() => domain.restartFacilitation(mergeRun(p, parseRun({ ...preparation(), status: "running", facilitatorPlan: undefined }))));
  assert.throws(() => domain.restartFacilitation(mergeRun(p, parseRun(base()))));
});
test("artifact file link must be a same-origin backend download path", () => {
  const artifact = (downloadUrl: string) => ({
    id: "a1", documentId: "report.docx", stageId: "understand", version: 1, title: "report.docx",
    content: "", saved: true, savedAt: "2026-10-30T10:00:00Z",
    file: { name: "report.docx", sizeBytes: 2048, contentType: "application/octet-stream", downloadUrl },
  });
  const ok = parseRun({ ...base(), artifacts: [artifact("/api/runs/r-1/events/3/file")] });
  assert.equal(ok.artifacts[0].file?.name, "report.docx");
  assert.throws(() => parseRun({ ...base(), artifacts: [artifact("https://evil.example/file")] }));
  assert.throws(() => parseRun({ ...base(), artifacts: [artifact("/api/runs/r-1/../../logout")] }));
});
