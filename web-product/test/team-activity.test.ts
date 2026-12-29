import assert from "node:assert/strict";
import test from "node:test";
import type { Run } from "../src/domain.ts";
import { parseTeam, teamActivity, type Team, type TeamStatus } from "../src/team.ts";

const first = "11111111-1111-4111-8111-111111111111";
const second = "22222222-2222-4222-8222-222222222222";
const third = "33333333-3333-4333-8333-333333333333";
const at = "2026-12-28T10:24:20Z";
const message = (id: string, role: "user" | "facilitator" | "system" = "user") => ({ id, role, text: "", at });
function run(extra: Partial<Run> = {}): Run {
  return { id: "product-run", revision: 1, status: "running", stageId: "options",
    messages: [], artifacts: [], outputFormat: "md", roleEvents: [], ...extra };
}
function ledger(ids: string[], state: TeamStatus = "returned"): Team {
  const agents = ["Аналитик", "Исследователь"].map((name, i) => ({
    id: "agent-" + i, name, version: 1, registration: "available", reason: null,
  }));
  const assignments = ids.flatMap(runId => agents.map(agent => ({
    id: runId + "-" + agent.id, runId, stageId: "options", agentId: agent.id, agentVersion: 1,
    callId: "call-" + agent.id, taskLabel: "Независимый анализ", expectedOutcome: "findings",
    state, contributionId: null,
  })));
  const roleEvents = assignments.map(a => ({
    id: "result-" + a.id, assignmentId: a.id, callId: a.callId, agentId: a.agentId,
    agentVersion: 1, stageId: "options", runId: a.runId, type: state, at, taskLabel: a.taskLabel,
  }));
  return parseTeam({ schemaVersion: 1, revision: 1, agents, assignments, roleEvents });
}

test("the public run and the team's technical attempt are distinct identities", () => {
  const team = ledger([first, second]);
  const view = teamActivity(team, run({ messages: [message(first + ":user")] }));
  assert.equal(view.scope, "run");
  assert.deepEqual(view.assignments.map(a => a.runId), [first, first]);
  assert.deepEqual(view.latest.map(a => a.name), ["Исследователь", "Аналитик"]);
  assert.ok(view.latest.every(a => a.label === "Ответ получен, ещё не принят" && !a.contributionId));
  assert.equal(teamActivity(ledger(["product-run"]), run()).scope, "run");
});

test("only the latest confirmed retry is current, including after the retry limit", () => {
  const team = ledger([first, second, third]);
  const failed = run({ status: "failed", errorCode: "workflow_phase_invalid" });
  const messages = [first, second, third].flatMap(id => [message(id + ":user"), message(id + ":end", "system")]);
  const one = teamActivity(team, { ...failed, retryCount: 1, retryAttemptId: second, messages: messages.slice(0, 4) });
  assert.equal(one.scope, "retry");
  assert.deepEqual(one.assignments.map(a => a.runId), [second, second]);
  const two = teamActivity(team, { ...failed, retryCount: 2, messages });
  assert.equal(two.scope, "retry");
  assert.deepEqual(two.assignments.map(a => a.runId), [third, third]);
  assert.equal(team.roleEvents.length, 6);
});

test("a missing retry receipt, unrelated stage or arbitrary text never binds older tasks", () => {
  const team = ledger([first], "working");
  for (const snapshot of [
    undefined, run(), run({ parentRunId: first }),
    run({ retryCount: 1, messages: [message(first + ":user")] }),
    run({ retryCount: 1, retryAttemptId: second, status: "failed", messages: [message(first + ":user")] }),
    run({ stageId: "result", messages: [message(first + ":user")] }),
    run({ messages: [{ ...message("client-id"), text: first + ":user" }] }),
    run({ messages: [message(first + ":end"), message(first + ":7:user"), message(first + ":bad", "system")] }),
    run({ messages: [message(second + ":user")] }),
  ]) {
    const view = teamActivity(team, snapshot);
    assert.equal(view.scope, "project");
    assert.equal(view.latest.length, 2);
    assert.ok(view.latest.every(item => item.label !== "В работе"));
  }
  assert.equal(teamActivity(undefined, run()).latest.length, 0);
  assert.equal(teamActivity(ledger([]), run()).latest.length, 0);
});

test("role events can establish an attempt, registration alone cannot", () => {
  const team = ledger([first, second], "working");
  const snapshot = run({ roleEvents: [{ id: first + ":7", roleId: "analyst", at, type: "role.started" }] });
  const view = teamActivity(team, snapshot);
  assert.equal(view.scope, "run");
  assert.ok(view.latest.every(a => a.runId === first && a.label === "В работе"));
  assert.equal(teamActivity(team, run()).latest.length, 2);
  assert.equal(teamActivity(ledger([]), snapshot).assignments.length, 0);
});
