import test from "node:test";
import assert from "node:assert/strict";
import {
  CtfApi, ApiError, recoverRejectedOperation, assertDraftCurrent, draftStorageChanged,
  parseCapabilities,
} from "../src/api.ts";
import {
  parseRun, parseQuestion, buildAnswers, mergeRun, mergeRework, newProject,
  projectArtifacts, projectRuns, artifactRunId, preferredArtifact, parseApproval, approved, readProjects,
  canRework, projectPayload, MAX_PLAN_STAGES, shouldPollRun,
} from "../src/domain.ts";
const base = () => ({ id: "run-1", revision: 1, status: "running", stageId: "understand", messages: [], artifacts: [] });
const artifact = () => ({ id: "a1", documentId: "d1", stageId: "understand", version: 1,
  title: "Result", content: "Immutable", saved: true, savedAt: "2026-10-15T00:00:00Z" });
const group = () => ({ id: "q1", questions: [
  { text: "Exact question?", header: null, options: [{ label: "A", description: null }, { label: "B", description: "Detail" }], multi_select: true, allow_custom: true },
  { text: "Second question?", header: "Choose one", options: [{ label: "Yes", description: null }], multi_select: false, allow_custom: false },
] });
test("only marked higher-revision confirmation corrections can advance a terminal snapshot", () => {
  const pending = parseRun({ ...base(), status: "outcome_unknown", errorCode: "artifact_confirmation_pending" });
  const project = { ...newProject(), run: pending };
  assert.equal(shouldPollRun(pending), true);
  const completed = parseRun({ ...base(), revision: 2, status: "completed", artifacts: [artifact()] });
  assert.equal(mergeRun(project, completed).run!.status, "completed");
  assert.equal(shouldPollRun(completed), false);
  assert.equal(mergeRun(project, parseRun({ ...base(), revision: 0, status: "completed" })), project);
  assert.throws(() => mergeRun(project, parseRun({ ...completed, revision: 1 })));
  assert.throws(() => mergeRun(project, parseRun({ ...base(), revision: 2 })));
  const unknown = parseRun({ ...base(), status: "outcome_unknown" });
  assert.equal(shouldPollRun(unknown), false);
  assert.throws(() => mergeRun({ ...project, run: unknown }, completed));
  assert.throws(() => mergeRun({ ...project, run: completed }, parseRun({ ...base(), revision: 3 })));
  assert.throws(() => mergeRun(project, parseRun({ ...completed, artifacts: [{ ...artifact(), content: "different" }], id: "other-run" })));
  assert.throws(() => mergeRun({ ...project, run: { ...pending, artifacts: [artifact()] } },
    parseRun({ ...completed, artifacts: [{ ...artifact(), content: "different" }] })));
  assert.equal(mergeRun(project, parseRun({ ...pending, revision: 2, artifacts: [artifact()] })).run!.revision, 2);
});
test("pending artifact acknowledgement restores parsed facilitator fork; permanent failure stops polling", () => {
  const pending = parseRun({ ...base(), status: "outcome_unknown", errorCode: "artifact_confirmation_pending" });
  const project = { ...newProject(), run: pending };
  const waiting = parseRun({ ...base(), revision: 2, status: "waiting_for_input", question: group(), artifacts: [artifact()] });
  const restored = mergeRun(project, waiting);
  assert.equal(restored.run!.status, "waiting_for_input");
  assert.equal(restored.run!.question!.id, "q1");
  assert.equal(shouldPollRun(restored.run), true);
  assert.deepEqual(buildAnswers(restored.run!.question!, {
    "Exact question?": { selected: ["A"], custom: "" },
    "Second question?": { selected: ["Yes"], custom: "" },
  }), { "Exact question?": "A", "Second question?": "Yes" });
  const failed = parseRun({ ...base(), revision: 2, status: "outcome_unknown", errorCode: "artifact_confirmation_failed" });
  const terminal = mergeRun(project, failed);
  assert.equal(terminal.run!.errorCode, "artifact_confirmation_failed");
  assert.equal(shouldPollRun(terminal.run), false);
  assert.equal(mergeRun(terminal, pending), terminal);
  assert.throws(() => mergeRun(terminal, parseRun({ ...base(), revision: 3, status: "completed" })));
  assert.throws(() => mergeRun(project, parseRun({ ...failed, revision: 1 })));
  assert.throws(() => mergeRun(project, parseRun({ ...waiting, question: undefined })));
  assert.throws(() => mergeRun({ ...project, run: { ...pending, artifacts: [artifact()] } },
    parseRun({ ...waiting, artifacts: [{ ...artifact(), content: "changed" }] })));
});
test("account storage events and pre-request CAS stop stale uploads without overwriting receipts", async () => {
  const key = "drafts:alice";
  const storage = { value: "original", getItem: () => storage.value };
  assert.equal(draftStorageChanged(key, key), true);
  assert.equal(draftStorageChanged(null, key), true);
  assert.equal(draftStorageChanged("drafts:bob", key), false);
  let requests = 0;
  const send = async () => { assertDraftCurrent(storage, key, "original"); requests++; };
  await send();
  storage.value = "other-tab"; // While file bytes are being read / prior HTTP receipt is awaited.
  await assert.rejects(send(), /другой вкладке/);
  assert.equal(requests, 1);
  assert.equal(storage.value, "other-tab");
  const blob = new Blob(["input"]);
  const bytes = await blob.arrayBuffer();
  const hash = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))).map(n => n.toString(16).padStart(2, "0")).join("");
  const api = new CtfApi("http://fixture.invalid/api", true, async () => { requests++; return Response.json({ id: "upload", sha256: hash }); });
  await assert.rejects(api.upload("p", "f", "input.txt", blob, hash, () => assertDraftCurrent(storage, key, "original")), /другой вкладке/);
  assert.equal(requests, 1); // The guard runs after asynchronous byte hashing and before fetch.
});
test("create/upload validate unknown receipts without accepting missing IDs or mismatched hashes", async () => {
  const blob = new Blob(["input"]);
  const hash = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", await blob.arrayBuffer())))
    .map(n => n.toString(16).padStart(2, "0")).join("");
  for (const receipt of [null, false, 1, "id", [], {}, { id: 1 }, { id: "" }]) {
    const api = new CtfApi("http://fixture.invalid/api", true, async () => Response.json(receipt));
    await assert.rejects(api.create({}, "op"), /ID проекта/);
    await assert.rejects(api.upload("p", "f", "input.txt", blob, hash), /содержимое файла/);
  }
  const api = (receipt: unknown) => new CtfApi("http://fixture.invalid/api", true, async () => Response.json(receipt));
  assert.equal(await api({ id: "p1" }).create({}, "op"), "p1");
  await assert.rejects(api({ id: "f1", sha256: "wrong" }).upload("p", "f", "input.txt", blob, hash), /содержимое файла/);
  assert.equal(await api({ id: "f1", sha256: hash }).upload("p", "f", "input.txt", blob, hash), "f1");
});
test("validated collections reject malformed entries and duplicate identifiers", () => {
  for (const entry of [null, 1, "bad", {}]) {
    assert.throws(() => parseQuestion({ ...group(), questions: [entry] }));
    assert.throws(() => parseQuestion({ ...group(), questions: [{ ...group().questions[0], options: [entry] }] }));
    assert.throws(() => parseRun({ ...base(), roleEvents: [entry] }));
    assert.throws(() => readProjects(JSON.stringify({ version: 3, projects: [{ ...newProject(), stages: [entry] }] })));
  }
  const option = group().questions[0].options[0];
  assert.throws(() => parseQuestion({ ...group(), questions: [{ ...group().questions[0], options: [option, option] }] }));
  const event = { id: "e1", roleId: "analyst", type: "role.started", at: "2026-10-15T00:00:00Z" };
  assert.throws(() => parseRun({ ...base(), roleEvents: [event, event] }));
  const project = newProject();
  project.stages.push(project.stages[0]);
  assert.throws(() => readProjects(JSON.stringify({ version: 3, projects: [project] })));
});
test("16/18: full structured questions, exact keys and runner comma-space multiselect", () => {
  const q = parseQuestion(group());
  assert.deepEqual(buildAnswers(q, {
    "Exact question?": { selected: ["A", "B"], custom: "other" },
    "Second question?": { selected: ["Yes"], custom: "" },
  }), { "Exact question?": "A, B, other", "Second question?": "Yes" });
  assert.equal(parseRun({ ...base(), status: "waiting_for_input", question: q }).question!.questions.length, 2);
});
test("18: incomplete, duplicate and forbidden custom answers fail closed", () => {
  assert.throws(() => buildAnswers(group(), {}));
  for (const value of [{ selected: ["Yes", "Yes"], custom: "" }, { selected: ["Unknown"], custom: "" }, { selected: [], custom: "not allowed" }])
    assert.throws(() => buildAnswers(group(), { "Exact question?": { selected: ["A"], custom: "" }, "Second question?": value }));
  assert.throws(() => parseQuestion({ ...group(), questions: [group().questions[0], group().questions[0]] }));
});
test("17: explicit unknown outcome and progress are not inferred from transport", () => {
  assert.equal(parseRun({ ...base(), status: "outcome_unknown" }).status, "outcome_unknown");
  assert.equal(parseRun({ ...base(), progress: { stage: "recovering", attempt: 2, context_restored: false } }).progress!.attempt, 2);
  assert.throws(() => parseRun({ ...base(), status: "completed", progress: { stage: "recovering" } }));
  assert.throws(() => parseRun({ ...base(), progress: { stage: "recovering", attempt: 0 } }));
  assert.equal(parseRun({ ...base(), status: "waiting_for_input", progress: { stage: "interrupted" } }).question, undefined);
});
test("17: no events, usage updates or reopening after terminal", () => {
  const p = { ...newProject(), run: parseRun({ ...base(), status: "completed", artifacts: [artifact()] }) };
  assert.equal(mergeRun(p, p.run).run!.status, "completed");
  for (const change of [{ revision: 2 }, { status: "running" }, { usage: { requests: 1 } }, { artifacts: [{ ...artifact(), approved: true }] },
    { messages: [{ id: "m1", role: "system", text: "Late event", at: "2026-10-15T00:00:00Z" }] }])
    assert.throws(() => mergeRun(p, parseRun({ ...p.run, ...change })));
});
test("A confirmed model failure can advance to a new attempt without rewriting old artifacts", () => {
  const failed = parseRun({ ...base(), status: "failed", errorCode: "ai_model_request_failed",
    retryAttemptId: "attempt-1", artifacts: [artifact()] });
  const project = { ...newProject(), run: failed };
  const retried = parseRun({ ...base(), revision: 2, status: "queued", retryCount: 1 });
  const next = mergeRun(project, retried);
  assert.equal(next.run!.status, "queued");
  assert.deepEqual(next.run!.artifacts, failed.artifacts);
  assert.throws(() => mergeRun(project, parseRun({ ...retried, retryCount: undefined })));
  assert.throws(() => mergeRun(project, parseRun({ ...retried, artifacts: [{ ...artifact(), content: "Changed" }] })));
  const unknown = parseRun({ ...base(), status: "outcome_unknown", errorCode: "ai_model_interrupted" });
  assert.throws(() => mergeRun({ ...project, run: unknown }, retried));
});
test("20: rework is a linked NEW run in SAME project; old documents/versions survive", () => {
  const p = { ...newProject(), run: parseRun({ ...base(), status: "completed", artifacts: [artifact()] }) };
  const next = mergeRework(p, parseRun({ ...base(), id: "run-2", parentRunId: "run-1", sourceArtifactId: "a1" }), "run-1", "a1");
  assert.equal(next.id, p.id);
  assert.equal(next.context, p.context);
  assert.deepEqual(projectRuns(next).map(r => r.id), ["run-1", "run-2"]);
  assert.equal(artifactRunId(next, "a1"), "run-1");
  const withVersion = mergeRun(next, parseRun({ ...next.run, revision: 2, artifacts: [{ ...artifact(), id: "a2", version: 2 }] }));
  assert.deepEqual(projectArtifacts(withVersion).map(a => a.version), [1, 2]);
  assert.equal(p.run.artifacts[0].content, "Immutable");
  assert.throws(() => mergeRework(p, parseRun({ ...base(), id: "run-2" }), "run-1", "a1"));
  assert.throws(() => mergeRework(p, p.run, "run-1", "a1"));
});
test("20: polling new run cannot mutate or reuse historical versions", () => {
  const p = { ...newProject(), run: parseRun({ ...base(), status: "completed", artifacts: [artifact()] }) };
  const next = mergeRework(p, parseRun({ ...base(), id: "run-2", parentRunId: "run-1", sourceArtifactId: "a1" }), "run-1", "a1");
  assert.throws(() => mergeRun(next, parseRun({ ...next.run, revision: 2, artifacts: [{ ...artifact(), content: "Changed" }] })));
  assert.throws(() => mergeRun(next, parseRun({ ...next.run, revision: 2, artifacts: [{ ...artifact(), id: "a2" }] })));
});
test("21: saved and approval independent; legacy approved bool is NOT server receipt", () => {
  const a = { ...artifact(), approved: true }, p = newProject();
  assert.equal(approved(p, a), false);
  const receipt = parseApproval({ receiptId: "receipt1", artifactId: a.id, version: 1, approved: true, approvedAt: a.savedAt }, a);
  assert.equal(approved({ ...p, approvals: { [a.id]: receipt } }, a), true);
  assert.throws(() => parseApproval({ ...receipt, version: 2 }, a));
  assert.throws(() => parseApproval(receipt, { ...a, saved: false }));
  assert.throws(() => parseApproval({ ...receipt, receiptId: "" }, a));
});
test("v2 migration preserves old text, marks in-flight mutation legacy; v3 keeps typed draft/history", () => {
  const p = { ...newProject(), run: { ...base(), status: "clarification", question: { id: "q1", text: "Old?" } },
    answerDraft: { questionId: "q1", text: "Preserve" }, pending: { action: "answer", id: "op1", body: { answer: "Preserve" } } };
  const migrated = readProjects(JSON.stringify({ version: 2, projects: [p] }))[0];
  assert.equal(migrated.run!.question!.questions[0].text, "Old?");
  assert.equal(migrated.answerDraft!.text, "Preserve");
  assert.equal(migrated.pending!.legacy, true);
  assert.deepEqual(migrated.pending!.body, p.pending.body);
  assert.equal(readProjects(JSON.stringify({ version: 3, projects: [migrated] }))[0].pending!.id, "op1");
  assert.throws(() => readProjects(JSON.stringify({ version: "3", projects: [] })));
});
test("17: unknown usage remains unknown; actual zero stays zero", () => {
  assert.deepEqual(parseRun({ ...base(), usage: { inputTokens: null, outputTokens: 0, currency: null } }).usage, { outputTokens: 0 });
});
test("18: API recognizes only structured rejection; never echoes untrusted error text", async () => {
  const api = new CtfApi("http://fixture.invalid/api", true, async () => new Response(JSON.stringify({ code: "unknown_fork", message: "DO NOT DISPLAY" }), { status: 409 }));
  await assert.rejects(api.run("answers", {}, "op1"), e => e instanceof ApiError && e.code === "unknown_fork" && !e.message.includes("DO NOT DISPLAY"));
});
test("20: manual delivery retry reuses operation key and exact original bytes", async () => {
  const calls: RequestInit[] = [];
  const api = new CtfApi("http://fixture.invalid/api", true, async (_url, init) => {
    calls.push(init!);
    if (calls.length === 1) throw new TypeError("Connection interrupted");
    return Response.json(base());
  });
  const body = { parentRunId: "run-0", sourceArtifactId: "a0", text: "Change", stageId: "understand" };
  await assert.rejects(api.run("projects/p/runs", body, "stable-op"));
  assert.equal(calls.length, 1); // no automatic POST retry
  await api.run("projects/p/runs", body, "stable-op");
  assert.equal(calls[0].body, calls[1].body);
  assert.deepEqual(calls[0].headers, calls[1].headers);
});
test("definite request rejection unlocks editing while ambiguous outcomes retain exact pending bytes", async () => {
  for (const status of [400, 401, 403, 404, 413, 415, 422]) {
    const draft = newProject();
    const pending = { action: "start" as const, id: "rejected-op", body: { text: "too long" } };
    const project = { ...draft, serverId: "saved-project", pending };
    const api = new CtfApi("http://fixture.invalid/api", true, async () => new Response("", { status }));
    await assert.rejects(api.run("runs", pending.body, pending.id), error => {
      const recovered = recoverRejectedOperation(project, pending.id, error);
      assert.equal(recovered.pending, undefined);
      assert.equal(recovered.serverId, "saved-project");
      assert.equal(recovered.goal, draft.goal);
      assert.equal(readProjects(JSON.stringify({ version: 3, projects: [recovered] }))[0].pending, undefined);
      return true;
    });
  }
  const pending = { action: "answer" as const, id: "unknown-op", body: { answers: { Q: "Original" } } };
  const project = { ...newProject(), pending };
  for (const error of [new TypeError("network"), new Error("timeout"), new ApiError("invalid response"),
    ...[408, 409, 425, 429, 500, 502, 503, 504].map(status => new ApiError("unknown", "idempotency_conflict", status))]) {
    assert.equal(recoverRejectedOperation(project, pending.id, error), project);
  }
  assert.equal(recoverRejectedOperation(project, "other-operation", new ApiError("bad", undefined, 422)), project);
});
test("output format survives payload, migration and verified export parsing", () => {
  assert.deepEqual(parseCapabilities({ outputFormats: { md: true, docx: false } }), {
    outputFormats: { md: true, docx: false },
  });
  assert.throws(() => parseCapabilities({ outputFormats: { md: true } }));
  const research = { search: "unavailable", read: "denied" };
  const outputFormats = { md: true, docx: false };
  assert.deepEqual(parseCapabilities({ outputFormats, research }), { outputFormats, research });
  assert.deepEqual(parseCapabilities({ outputFormats, research: { search: "unknown" } }), { outputFormats });
  const project = newProject();
  project.outputFormat = "docx";
  assert.equal(projectPayload(project).outputFormat, "docx");
  const legacy = { ...newProject() } as Record<string, unknown>;
  delete legacy.outputFormat;
  assert.equal(readProjects(JSON.stringify({ version: 3, projects: [legacy] }))[0].outputFormat, "md");
  const file = { name: "result.docx", sizeBytes: 10, contentType: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    sha256: "a".repeat(64), downloadUrl: "/api/v2/projects/p/runs/r/artifacts/a1/exports/e1/file" };
  const run = parseRun({ ...base(), outputFormat: "docx", artifacts: [{ ...artifact(), documentId: "understand" }, { ...artifact(), id: "a2",
    documentId: "result", stageId: "result", exports: [{ id: "e1", requestedFormat: "docx",
    detectedFormat: "docx", formatVerified: true, status: "ready", file }] }] });
  assert.equal(run.artifacts[1].exports?.[0].file?.sha256, "a".repeat(64));
  const docxProject = { ...project, outputFormat: "docx" as const, run };
  assert.equal(preferredArtifact(docxProject, "understand")?.documentId, "result");
  assert.equal(preferredArtifact({ ...docxProject, outputFormat: "md" }, "understand")?.documentId, "understand");
  assert.throws(() => parseRun({ ...base(), outputFormat: "docx", artifacts: [{ ...artifact(), exports: [{ id: "e1", requestedFormat: "docx",
    detectedFormat: "md", formatVerified: true, status: "ready", file }] }] }));
});

test("plan payload accepts 12 stages but rejects 13 without truncating the draft", () => {
  const project = newProject();
  project.stages = Array.from({ length: MAX_PLAN_STAGES }, (_, i) => ({ id: `s${i}`, title: "Stage", goal: "Result" }));
  assert.equal(projectPayload(project).stages.length, 12);
  project.stages.push({ id: "extra", title: "Extra", goal: "Result" });
  assert.throws(() => projectPayload(project), /12/);
  assert.equal(project.stages.length, 13);
});
test("21: approval endpoint parses receipt, not a mutated terminal Run", async () => {
  const api = new CtfApi("http://fixture.invalid/api", true, async () => Response.json({ ...base(), status: "completed" }));
  await assert.rejects(api.approve("approve", { artifactId: "a1", version: 1 }, "op", artifact()));
});
test("19: corrupted input bytes stop BEFORE upload/start", async () => {
  let called = false;
  const api = new CtfApi("http://fixture.invalid/api", true, async () => { called = true; return Response.json({}); });
  await assert.rejects(api.upload("p1", "f1", "input.txt", new Blob(["changed bytes"]), "0".repeat(64)), /SHA-256/);
  assert.equal(called, false);
});
test("facilitated preparation uses existing create/runs/answers/poll routes and exact fork ID", async () => {
  const calls: { url: string; body: Record<string, unknown> | undefined }[] = [];
  const question = { id: "exact-fork", questions: [{ text: "Срок проверки?", header: null, options: [], multi_select: false, allow_custom: true }] };
  const snapshot = { ...base(), stageId: "facilitation", facilitation: true, status: "waiting_for_input", question };
  const api = new CtfApi("http://fixture.invalid/api/v2", true, async (url, init) => {
    calls.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : undefined });
    return Response.json(String(url).endsWith("/projects") ? { id: "project-1" } : snapshot);
  });
  const p = { ...newProject(), workflow: "facilitated" as const };
  const payload = { ...projectPayload(p), stageId: "facilitation", fileIds: [] };
  const id = await api.create(projectPayload(p), "create-op");
  const route = `projects/${id}/runs`;
  const started = await api.run(route, payload, "prepare-op");
  assert.equal(started.facilitation, true);
  const replied = await api.run(`${route}/${started.id}/answers`, { questionId: started.question!.id, answers: { "Срок проверки?": "Месяц" } }, "answer-op");
  assert.equal(replied.id, started.id);
  await api.run(`${route}/${started.id}`);
  assert.equal(calls[0].body!.workflow, "facilitated");
  assert.equal(calls[1].body!.stageId, "facilitation");
  assert.equal(calls[2].body!.questionId, "exact-fork");
  assert.equal(calls[3].body, undefined);
  assert.deepEqual(calls.map(c => c.url.replace("http://fixture.invalid/api/v2/", "")), ["projects", route, `${route}/${started.id}/answers`, `${route}/${started.id}`]);
});
test("facilitated role.finished preserves unknown outcome rather than claiming success", () => {
  const event = { id: "finish-1", roleId: "analyst", type: "role.finished", at: "2026-12-17T10:00:00Z" };
  assert.deepEqual(parseRun({ ...base(), roleEvents: [event] }).roleEvents, [event]);
});
test("19: role activity requires validated events, not a selected team or prompt", () => {
  assert.equal(parseRun(base()).roleEvents, undefined);
  const event = { id: "event1", roleId: "analyst", type: "role.started", at: "2026-10-16T00:00:00Z" };
  const p = { ...newProject(), run: parseRun({ ...base(), roleEvents: [event] }) };
  assert.throws(() => mergeRun(p, parseRun({ ...base(), revision: 2, roleEvents: [{ ...event, type: "role.completed" }] })));
  assert.equal(mergeRun(p, parseRun({ ...base(), revision: 2 })).run!.roleEvents!.length, 1);
  assert.throws(() => parseRun({ ...base(), roleEvents: [{ ...event, at: "not a date" }] }));
  assert.equal(canRework(parseRun({ ...base(), status: "review" })), false);
});
