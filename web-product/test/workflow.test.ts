import test from "node:test";
import assert from "node:assert/strict";
import * as domain from "../src/domain.ts";
import { CtfApi } from "../src/api.ts";
import { parseTeam } from "../src/team.ts";
import { decisionLabel, parseWorkflow, mergeWorkflow, workflowActionBody, workflowStatus, type WorkflowState } from "../src/workflow.ts";

const sourceId = "source:12345678-1234-1234-1234-123456789abc";
const source = () => ({ id: sourceId, title: "Публичный источник", url: "https://example.org/article",
  excerpt: "Подтверждённое прочтение источника", fetchedAt: "2026-12-17T10:00:00Z", attemptId: "attempt-1", stageId: "facilitation" });
const research = () => ({ version: 1, revision: 1, state: "partial", attemptId: "attempt-1", stageId: "facilitation",
  capabilities: { search: "configured", read: "configured" }, reasons: ["network_error"], sources: [source()] });
const analysis = () => ({ id: "analysis-1", revision: 1, inputHash: "a".repeat(64), state: "partial",
  findings: ["Основание решения"], approaches: ["Сначала проверить спрос"], assumptions: ["Спрос неизвестен"], unknowns: ["Нет бюджета"],
  sourceIds: [sourceId], externalClaims: [{ findingIndex: 0, sourceId, quote: "прочтение источника" }] });
const question = () => ({ id: "q-1", questions: [{ text: "Какой бюджет?", header: null, options: [], multi_select: false, allow_custom: true }] });
const snapshot = () => ({ id: "prep-1", revision: 2, status: "running", stageId: "facilitation", facilitation: true,
  workflowVersion: 2, messages: [], artifacts: [], research: research(), preliminaryAnalysis: analysis(), analysisId: "analysis-1" });
const project = () => ({ ...domain.newProject(), workflow: "facilitated" as const });
const state = (): WorkflowState => ({ workflowVersion: 2, revision: 3, phase: "awaiting_selection", nextAction: "choose_option",
  analysisId: "analysis-1", planVersion: "a".repeat(64), preparationRunId: "prep-1", optionsVersion: 1,
  selectedOptionId: null, clarificationVersion: 0, activeRunId: "options-1", understanding: null,
  comparison: { id: "comparison-1", version: 1, runId: "options-1", criteria: ["Стоимость"],
    options: [{ id: "A", title: "Первый", summary: "Дешевле", eligible: true, reason: "Можно проверить", tradeoffs: ["Медленно"] },
      { id: "B", title: "Второй", summary: "Быстрее", eligible: true, reason: "Допустим", tradeoffs: ["Дороже"] },
      { id: "C", title: "Недоступный", summary: "Нет доступа", eligible: false, reason: "Не хватает условий", tradeoffs: [] }],
    recommendedOptionId: "A", sourceIds: [] }, selection: null, clarifications: null, history: [] });

test("pending user decisions take precedence over a completed technical run", () => {
  assert.equal(workflowStatus(state(), "completed"), "Выберите вариант");
  assert.equal(workflowStatus({ ...state(), phase: "awaiting_clarifications" }, "completed"), "Подтвердите уточнения");
  assert.equal(workflowStatus({ ...state(), phase: "preparation" }, "waiting_for_input"), "Нужен ваш ответ");
  assert.equal(workflowStatus({ ...state(), phase: "preparation" }, "completed"), "Согласуйте план");
  assert.equal(workflowStatus({ ...state(), comparison: { ...state().comparison!, recommendedOptionId: null } }), "Нет подходящих вариантов");
});

test("decision history uses server event names and never borrows a title from a newer comparison", () => {
  const { comparison } = state();
  const selection = { type: "option_chosen", selection: { optionId: "B", optionsVersion: 1 } };
  assert.equal(decisionLabel(selection, comparison), "Выбран вариант «Второй»");
  assert.equal(decisionLabel(selection, { ...comparison!, version: 2 }), "Выбран вариант B");
  assert.equal(decisionLabel({ type: "requirements_changed", text: "До 10 рублей" }, comparison), "Новые требования · До 10 рублей");
  assert.equal(decisionLabel({ type: "discussion", message: "Почему?" }, comparison), "Обсуждение · Почему?");
  assert.equal(decisionLabel({ type: "clarifications_confirmed", clarifications: { withoutAdditional: true } }, comparison), "Продолжили без уточнений");
});

test("workflow comparison requires explicit eligible selection, never auto-selects recommendation or lone option", () => {
  const parsed = parseWorkflow(state());
  assert.equal(parsed.selectedOptionId, null);
  assert.deepEqual(workflowActionBody(parsed, { type: "choose_option", optionsVersion: 1, optionId: "B" }),
    { type: "choose_option", expectedRevision: 3, optionsVersion: 1, optionId: "B" });
  assert.throws(() => workflowActionBody(parsed, { type: "choose_option", optionsVersion: 1, optionId: "C" }));
  assert.throws(() => workflowActionBody(parsed, { type: "choose_option", optionsVersion: 0, optionId: "A" }));
  assert.throws(() => workflowActionBody(parsed, { type: "confirm_without_clarifications", optionsVersion: 1, optionId: "A" }));
  assert.equal(workflowActionBody(parsed, { type: "discuss_options", optionsVersion: 1, message: "Почему второй дороже?" }).type, "discuss_options");
  const lone = { ...state(), comparison: { ...state().comparison!, options: [state().comparison!.options[0]] } };
  assert.equal(parseWorkflow(lone).selectedOptionId, null);
  for (const change of [{ comparison: { ...state().comparison!, recommendedOptionId: "C" } },
    { comparison: { ...state().comparison!, version: 2 } }, { selectedOptionId: "B" },
    { comparison: { ...state().comparison!, options: [state().comparison!.options[0], state().comparison!.options[0]] } }])
    assert.throws(() => parseWorkflow({ ...state(), ...change }));
});
test("additional stage cursor, exact result and current assignment survive project reload", () => {
  const additional = { ...state(), phase: "additional_running" as const, nextAction: "wait" as const,
    nextStageId: "verify", activeStage: { id: "verify", title: "Проверка", goal: "Проверить ограничения" },
    additionalResults: [{ stageId: "first", runId: "extra-1", artifactId: "a8", sourceSha256: "f".repeat(64),
      markdown: "# Самостоятельный результат\n\nПроверены ограничения.", sourceIds: [] }] };
  assert.deepEqual(parseWorkflow(additional), additional);
  const p = { ...project(), workflowVersion: 2 as const, persona: "decision_owner" as const,
    sourcePolicy: "materials_only" as const, workflowState: additional };
  assert.deepEqual(domain.readProjects(JSON.stringify({ version: 3, projects: [p] }))[0].workflowState, additional);
  const ready = parseWorkflow({ ...additional, phase: "additional_ready", nextAction: "start_work", activeStage: null });
  assert.equal(workflowActionBody(ready, { type: "start_work", planVersion: ready.planVersion! }).type, "start_work");
  for (const change of [{ activeStage: { id: "verify", title: "", goal: "Проверить" } },
    { additionalResults: [{ ...additional.additionalResults[0], markdown: "CORETEAMS_RESULT {}" }] },
    { nextStageId: "" }]) assert.throws(() => parseWorkflow({ ...additional, ...change }));
});

test("a comparison with no viable option allows changing requirements but not selection", () => {
  const current = state();
  const comparison = current.comparison!;
  const excluded = { ...comparison, options: comparison.options.map(option => ({ ...option, eligible: false })), recommendedOptionId: null };
  const parsed = parseWorkflow({ ...current, comparison: excluded });
  assert.equal(parsed.comparison?.recommendedOptionId, null);
  assert.throws(() => workflowActionBody(parsed, { type: "choose_option", optionsVersion: 1, optionId: "A" }));
  assert.equal(workflowActionBody(parsed, { type: "revise_requirements", optionsVersion: 1, text: "Можно без выгрузки" }).type, "revise_requirements");
  assert.throws(() => parseWorkflow({ ...current, comparison: { ...comparison, recommendedOptionId: null } }));
  assert.throws(() => parseWorkflow({ ...current, comparison: { ...excluded, recommendedOptionId: "A" } }));
});

test("workflow state and exact pending action survive reload; stale states do not overwrite choices", async () => {
  const p = { ...project(), workflowVersion: 2 as const, persona: "decision_owner" as const, sourcePolicy: "materials_only" as const,
    workflowState: state(), workflowPending: { id: "op-1", body: workflowActionBody(state(), { type: "choose_option", optionsVersion: 1, optionId: "B" }) } };
  assert.deepEqual(domain.readProjects(JSON.stringify({ version: 3, projects: [p] }))[0], p);
  const previous = state();
  assert.equal(mergeWorkflow(previous, { ...previous, revision: 2 }), previous);
  assert.throws(() => mergeWorkflow(previous, { ...previous, nextAction: "wait" }));
  const calls: string[] = [];
  const api = new CtfApi("http://fixture.invalid/api", true, async (_url, init) => { calls.push(String(init?.body)); return Response.json(state()); });
  await api.workflowAction("p", p.workflowPending);
  await api.workflowAction("p", p.workflowPending);
  assert.equal(calls[0], calls[1]);
  for (const body of [{ type: "choose_option", expectedRevision: 3 }, { ...p.workflowPending.body, arbitrary: "hidden" },
    { ...p.workflowPending.body, optionsVersion: 0 }, { ...p.workflowPending.body, optionId: "" }])
    assert.throws(() => domain.readProjects(JSON.stringify({ version: 3, projects: [{ ...p, workflowPending: { id: "op-1", body } }] })));
});

test("team registration is requested, not available or accepted; receipt and exact request persist", async () => {
  const team = { schemaVersion: 1 as const, revision: 1, agents: [{ id: "agent-1", version: 1, name: "Аналитик", registration: "requested" as const, reason: null }], assignments: [], roleEvents: [] };
  assert.deepEqual(parseTeam(team), team);
  for (const change of [{ agents: [{ ...team.agents[0], registration: "working" }] }, { agents: [team.agents[0], team.agents[0]] },
    { assignments: [{ id: "invented", agentId: "foreign" }] }, { roleEvents: [{ id: "unscoped" }] }]) assert.throws(() => parseTeam({ ...team, ...change }));
  const operation = { competence: "аналитик", requestId: "team-op-1", source: "team_note" as const, intent: "add" as const };
  const calls: RequestInit[] = [];
  const api = new CtfApi("http://fixture.invalid/api", true, async (_url, init) => { calls.push(init!); return Response.json(team); });
  await api.addTeamAgent("p-1", operation); await api.addTeamAgent("p-1", operation);
  assert.equal(calls[0].body, calls[1].body);
  assert.equal((calls[0].headers as Record<string, string>)["Idempotency-Key"], operation.requestId);
  const p = { ...project(), registeredTeam: parseTeam(team), teamPending: operation };
  assert.deepEqual(domain.readProjects(JSON.stringify({ version: 3, projects: [p] }))[0].teamPending, operation);
});
test("completed phase receipt can arrive before an active state snapshot and still preserves preparation", () => {
  const draft = project();
  const preparedRun = domain.parseRun({ ...snapshot(), status: "completed", facilitatorPlan: { summary: "План", unknowns: [], stages: draft.stages } });
  const prepared = { ...draft, workflowVersion: 2 as const, persona: "decision_owner" as const, sourcePolicy: "materials_only" as const, run: preparedRun };
  const stateWithoutActive = { ...state(), activeRunId: null, history: [{ type: "phase_completed", phase: "options", runId: "options-1" }] };
  const completed = domain.parseRun({ id: "options-1", revision: 1, stageId: "options", status: "completed", messages: [], artifacts: [] });
  const next = domain.mergeWorkflowProject(prepared, stateWithoutActive, completed);
  assert.equal(next.run?.id, "options-1");
  assert.equal(next.runs?.[0].id, "prep-1");
  assert.equal(next.acceptedFacilitationRunId, "prep-1");
  assert.equal(domain.readProjects(JSON.stringify({ version: 3, projects: [next] }))[0].run?.id, "options-1");
  assert.throws(() => domain.mergeWorkflowProject(prepared, stateWithoutActive, { ...completed, id: "foreign" }));
});
test("result revision requires result-ready and exact version; discussion cannot replace explicit confirmation", () => {
  const ready = { ...state(), phase: "result_ready" as const, nextAction: "review_result" as const };
  assert.deepEqual(workflowActionBody(ready, { type: "revise_result", artifactId: "a1", version: 1, text: "Уточнить расчёт" }),
    { type: "revise_result", expectedRevision: 3, artifactId: "a1", version: 1, text: "Уточнить расчёт" });
  assert.throws(() => workflowActionBody(state(), { type: "revise_result", artifactId: "a1", version: 1, text: "Уточнить" }));
  assert.throws(() => workflowActionBody(ready, { type: "revise_result", artifactId: "a1", version: 0, text: "Уточнить" }));
});

test("strict V2 project creation excludes run-only fields while leaving legacy request bytes unchanged", async () => {
  const calls: unknown[] = [];
  const api = new CtfApi("http://fixture.invalid/api", true, async (_url, init) => { calls.push(JSON.parse(String(init?.body))); return Response.json({ id: "p-1" }); });
  const body = { ...domain.projectPayload(project()), workflowVersion: 2, persona: "decision_owner", sourcePolicy: "materials_only", stageId: "facilitation", files: [], fileIds: [] };
  await api.create(body, "key-1");
  const expected = Object.fromEntries(Object.entries(body).filter(([field]) => !["stageId", "files", "fileIds"].includes(field)));
  assert.deepEqual(calls[0], expected);
  await api.create({ stageId: "understand", files: [] }, "legacy");
  assert.deepEqual(calls[1], { stageId: "understand", files: [] });
});

test("material evidence and artifact review are bound to exact project/version identities", () => {
  const materialId = `material:uploaded-1:${"c".repeat(64)}`;
  const run = domain.parseRun({ ...snapshot(), preliminaryAnalysis: { ...analysis(), sourceIds: [materialId], externalClaims: [] } });
  assert.throws(() => domain.mergeRun(project(), run));
  const p = { ...project(), files: [{ id: "local-1", uploadedId: "uploaded-1", name: "brief.txt", sha256: "c".repeat(64), size: 1, type: "text/plain" }] };
  assert.equal(domain.mergeRun(p, run).run?.preliminaryAnalysis?.sourceIds[0], materialId);
  const review = { projectId: p.id, producingRunId: "work-1", artifactId: "a1", version: 1, sourceSha256: "d".repeat(64), state: "needs_revision", reasons: ["Нет независимой проверки"], missing: ["independent_result_review"], sourceIds: [] };
  const artifact = { id: "a1", documentId: "result", stageId: "result", version: 1, title: "Итог", content: "Содержательный итог", saved: true, savedAt: "2026-12-17T10:00:00Z", review };
  const execution = { id: "work-1", revision: 1, status: "completed", stageId: "result", messages: [], artifacts: [artifact] };
  assert.deepEqual(domain.parseRun(execution).artifacts[0].review, review);
  for (const change of [{ artifactId: "foreign" }, { producingRunId: "foreign" }, { version: 2 }, { state: "ready" }, { reasons: [null] }])
    assert.throws(() => domain.parseRun({ ...execution, artifacts: [{ ...artifact, review: { ...review, ...change } }] }));
  assert.throws(() => domain.mergeRun(project(), domain.parseRun(execution)));
});

test("independent review metadata may arrive after completion without changing immutable document bytes", () => {
  const p = { ...project(), serverId: "server-1" };
  const review = { projectId: "server-1", producingRunId: "work-1", artifactId: "a1", version: 1, sourceSha256: "d".repeat(64),
    state: "needs_revision" as const, reasons: ["Нет проверки"], missing: ["independent_result_review"], sourceIds: [] };
  const artifact = { id: "a1", documentId: "result", stageId: "result", version: 1, title: "Итог", content: "Неизменяемый текст", saved: true, savedAt: "2026-12-17T10:00:00Z", review };
  const closed = domain.mergeRun(p, domain.parseRun({ id: "work-1", revision: 1, stageId: "result", status: "completed", messages: [], artifacts: [artifact] }));
  const reviewed = domain.parseRun({ ...closed.run!, artifacts: [{ ...artifact, review: { ...review, state: "ready", reasons: [], missing: [], reviewerAssignmentId: "reviewer-1" } }] });
  const next = domain.mergeRun(closed, reviewed);
  assert.equal(next.run?.artifacts[0].review?.state, "ready");
  assert.equal(next.run?.artifacts[0].content, artifact.content);
  assert.throws(() => domain.mergeRun(next, closed.run!));
  assert.throws(() => domain.mergeRun(closed, domain.parseRun({ ...reviewed, artifacts: [{ ...reviewed.artifacts[0], content: "Изменённый текст" }] })));
  assert.throws(() => domain.mergeRun(closed, domain.parseRun({ ...reviewed, artifacts: [{ ...reviewed.artifacts[0], review: { ...reviewed.artifacts[0].review!, sourceSha256: "e".repeat(64) } }] })));
});

test("only incomplete public research permits retrying a completed preparation", () => {
  const completed = { ...snapshot(), status: "completed", retryAttemptId: "attempt-1",
    facilitatorPlan: { summary: "План", unknowns: [], stages: project().stages } };
  const first = domain.parseRun(completed);
  const saved = domain.mergeRun(project(), first);
  const next = domain.parseRun({ ...snapshot(), revision: 3, retryCount: 1 });
  assert.equal(domain.mergeRun(saved, next).run?.retryCount, 1);
  assert.throws(() => domain.mergeRun(saved, { ...next, retryCount: undefined }));
  assert.throws(() => domain.parseRun({ ...completed, research: { ...research(), state: "complete", reasons: [] } }));
  assert.throws(() => domain.parseRun({ ...completed, research: { ...research(), state: "outcome_unknown" } }));
});

test("v2 preparation preserves validated analysis, source evidence and limitations across reload", () => {
  const run = domain.parseRun(snapshot());
  assert.deepEqual(run.preliminaryAnalysis, analysis());
  assert.deepEqual(run.research, research());
  assert.equal(run.workflowVersion, 2);
  const stored = domain.readProjects(JSON.stringify({ version: 3, projects: [domain.mergeRun(project(), run)] }))[0];
  assert.deepEqual(stored.run, run);
  assert.deepEqual(domain.projectArtifacts(stored), []);
  assert.equal(domain.projectPayload(domain.newProject()).workflowVersion, undefined, "No default opt-in");
});

test("v2 questions and plans require the exact persisted preliminary analysis, not prose", () => {
  const ready = { ...snapshot(), status: "waiting_for_input", question: question() };
  assert.equal(domain.parseRun(ready).question?.id, "q-1");
  for (const change of [{ preliminaryAnalysis: undefined }, { analysisId: undefined }, { analysisId: "foreign" },
    { workflowVersion: undefined }, { workflowVersion: 3 }, { facilitation: undefined }])
    assert.throws(() => domain.parseRun({ ...ready, ...change }));
  const plan = { summary: "План", unknowns: [], stages: project().stages };
  assert.throws(() => domain.parseRun({ ...snapshot(), status: "completed", preliminaryAnalysis: undefined, facilitatorPlan: plan }));
  assert.deepEqual(domain.parseRun({ ...snapshot(), status: "completed", facilitatorPlan: plan }).facilitatorPlan, plan);
  assert.equal(domain.parseRun({ ...snapshot(), preliminaryAnalysis: undefined, analysisId: undefined }).preliminaryAnalysis, undefined);
});

test("reject malformed analysis, unsupported evidence links and unbound external claims", () => {
  for (const change of [{ findings: [] }, { findings: [" "] }, { findings: ["A", "A"] }, { revision: 0 },
    { inputHash: "wrong" }, { state: "done" }, { sourceIds: [sourceId, sourceId] },
    { externalClaims: [] }, { externalClaims: [{ findingIndex: 2, sourceId, quote: "прочтение источника" }] },
    { externalClaims: [{ findingIndex: 0, sourceId, quote: "Не прочитанная цитата" }] }])
    assert.throws(() => domain.parseRun({ ...snapshot(), preliminaryAnalysis: { ...analysis(), ...change } }));
  for (const url of ["javascript:alert(1)", "http://example.org/article", "https://user:pass@example.org/article", "https://127.0.0.1/a", "https://example.org/a?secret=x", "https://example.local/a", "https://example.org/a#x"]) {
    assert.throws(() => domain.parseRun({ ...snapshot(), research: { ...research(), sources: [{ ...source(), url }] } }));
  }
  for (const change of [{ version: 2 }, { state: "done" }, { revision: 0 }, { reasons: ["arbitrary server body"] },
    { sources: [source(), source()] }, { capabilities: { search: true, read: "configured" } },
    { sources: [{ ...source(), fetchedAt: "yesterday" }] }])
    assert.throws(() => domain.parseRun({ ...snapshot(), research: { ...research(), ...change } }));
});

test("analysis/evidence identities are immutable; higher revisions replace analysis without erasing partial evidence", () => {
  const p = domain.mergeRun(project(), domain.parseRun(snapshot()));
  assert.equal(domain.mergeRun(p, domain.parseRun({ ...snapshot(), revision: 1 })), p);
  for (const change of [{ preliminaryAnalysis: { ...analysis(), findings: ["Переписано"] } },
    { research: { ...research(), sources: [{ ...source(), title: "Переписано" }] } },
    { workflowVersion: undefined, preliminaryAnalysis: undefined, research: undefined, analysisId: undefined }])
    assert.throws(() => domain.mergeRun(p, domain.parseRun({ ...snapshot(), revision: 3, ...change })));
  const updated = domain.mergeRun(p, domain.parseRun({ ...snapshot(), revision: 3,
    preliminaryAnalysis: { ...analysis(), id: "analysis-2", revision: 2, inputHash: "b".repeat(64) }, analysisId: "analysis-2" }));
  assert.equal(updated.run!.preliminaryAnalysis!.id, "analysis-2");
  assert.deepEqual(updated.run!.research?.sources, [source()]);
  const terminal = domain.mergeRun(p, domain.parseRun({ ...snapshot(), revision: 3, status: "failed" }));
  assert.throws(() => domain.mergeRun(terminal, domain.parseRun({ ...terminal.run!, preliminaryAnalysis: { ...analysis(), id: "analysis-2", revision: 2 }, analysisId: "analysis-2" })));
});

test("receive validates and persists before publishing a receipt; failed storage and stale responses cannot publish", async () => {
  const order: string[] = [];
  const api = new CtfApi("http://fixture.invalid/api", true, async () => Response.json(snapshot()));
  const p = project();
  let saved: domain.Project | undefined;
  const incoming = await api.run("projects/p/runs/prep-1");
  const persist = (next: domain.Project) => { order.push("persist"); saved = domain.readProjects(JSON.stringify({ version: 3, projects: [next] }))[0]; return true; };
  const observe = (_id: string, run: domain.Run) => { order.push("observe"); assert.deepEqual(saved?.run, run); };
  assert.equal(domain.persistRunReceipt(p, incoming, persist, observe), true);
  assert.deepEqual(order, ["persist", "observe"]);
  order.length = 0;
  assert.equal(domain.persistRunReceipt(p, incoming, () => { order.push("failed"); return false; }, observe), false);
  assert.deepEqual(order, ["failed"]);
  order.length = 0;
  assert.equal(domain.persistRunReceipt(saved!, domain.parseRun({ ...snapshot(), revision: 1 }), persist, observe), false);
  assert.deepEqual(order, []);
  const malformed = new CtfApi("http://fixture.invalid/api", true, async () => Response.json({ ...snapshot(), preliminaryAnalysis: { ...analysis(), findings: [] } }));
  await assert.rejects(malformed.run("projects/p/runs/prep-1"));
});
