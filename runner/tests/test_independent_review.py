import asyncio
import hashlib
import json

import pytest
from test_session import Env, FakeClient
from test_team import reference

import ctrunner.review as runtime
from ctrunner.checkpoint import Head
from ctrunner.protocol import EventKind, ProtocolError, parse_command
from ctrunner.recovery import GiveUp, plan
from ctrunner.review import ReviewProof
from ctrunner.state import OpenTurn, PersistedState, parse_state, to_json


def snapshot():
    source = "# Decision\n26 400 ₽"
    context = json.dumps({"selection": {"optionId": "B"}})
    return {
        "artifactId": "a1",
        "version": 1,
        "source": source,
        "context": context,
        "sourceSha256": hashlib.sha256(source.encode()).hexdigest(),
        "contextSha256": hashlib.sha256(context.encode()).hexdigest(),
    }


def command():
    return parse_command(
        {
            "id": "review-1",
            "kind": "message",
            "text": "Review",
            "tool_policy": "independent_review",
            "trusted_agents": [reference("specialist")],
            "review_snapshot": snapshot(),
        }
    )


def test_exact_review_command_survives_restart_but_is_never_rebilled():
    cmd = command()
    state = PersistedState(None, OpenTurn(cmd.id, cmd), None, 0, ())
    assert parse_state(to_json(state)) == state
    assert isinstance(plan(state, Head("a" * 40, None), resumable=False), GiveUp)


@pytest.mark.parametrize(
    "change",
    [{"sourceSha256": "0" * 64}, {"version": 0}, {"context": "x" * 64001}, {"source": "x" * 64001}],
)
def test_snapshot_tampering_and_oversize_rejected(change):

    with pytest.raises(ProtocolError):
        parse_command(
            {
                "id": "r",
                "kind": "message",
                "text": "Review",
                "tool_policy": "independent_review",
                "trusted_agents": [reference("specialist")],
                "review_snapshot": {**snapshot(), **change},
            }
        )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "partial",
        "wrong_child",
        "failed",
        "mismatched_final",
        "wrong_runtime",
        "missing_context",
        "forbidden_tool",
    ],
)
def test_receipt_requires_complete_reads_and_linked_successful_child(tmp_path, bad):

    cmd = command()
    proof = ReviewProof(cmd.review_snapshot, cmd.trusted_agents[0], tmp_path)
    name = cmd.trusted_agents[0].runtimeName
    frame = "CORETEAMS_REVIEW " + json.dumps(
        {"state": "ready", "reasons": [], "missing": [], "sourceIds": []}
    )
    events = [
        {"type": "system", "subtype": "init", "session_id": "review-session", "agents": [name]}
    ]

    def tool(name, call, args, parent=None):
        return {
            "type": "assistant",
            "parent_tool_use_id": parent,
            "message": {"content": [{"type": "tool_use", "id": call, "name": name, "input": args}]},
        }

    def result(call, text, parent=None):
        return {
            "type": "user",
            "parent_tool_use_id": parent,
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call,
                        "content": text,
                        "is_error": bad == "failed",
                    }
                ]
            },
        }

    events += [tool("Agent", "child", {"subagent_type": name})]
    for filename, text in [
        ("source.md", cmd.review_snapshot.source),
        ("context.json", cmd.review_snapshot.context),
    ]:
        if bad == "missing_context" and filename == "context.json":
            continue
        parent = "other" if bad == "wrong_child" else "child"
        events += [
            tool(
                "Bash" if bad == "forbidden_tool" else "Read",
                filename,
                {"file_path": filename},
                parent,
            ),
            result(filename, text[:3] if bad == "partial" else text, parent),
        ]
    events += [
        result("child", frame),
        {
            "type": "result",
            "is_error": False,
            "session_id": "writer-session" if bad == "wrong_runtime" else "review-session",
            "result": "different" if bad == "mismatched_final" else frame,
        },
    ]
    if bad:
        with pytest.raises(ProtocolError):
            for event in events:
                proof.observe(event)
        assert proof.receipt is None
    else:
        for event in events:
            proof.observe(event)
        assert proof.receipt["sourceSha256"] == cmd.review_snapshot.source_sha256
        assert proof.receipt["contextSha256"] == cmd.review_snapshot.context_sha256


async def test_sdk_review_is_fresh_and_has_no_project_settings_or_writer_identity(
    tmp_path, monkeypatch
):

    seen = []

    class FakeClient:
        def __init__(self, *, options):
            seen.append(options)
            assert options.resume is None and options.setting_sources == []
            assert options.permission_mode == "dontAsk"
            assert options.env["CLAUDE_CONFIG_DIR"] != "/writer/config"
            assert set(options.tools) == {"Read", "Agent", "Task"}
            assert set(options.agents) == {command().trusted_agents[0].runtimeName}
            assert options.cwd != tmp_path

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def query(self, prompt):
            pass

        async def receive_response(self):
            if False:
                yield None

    monkeypatch.setattr(runtime, "ClaudeSDKClient", FakeClient)
    cmd = command()
    with pytest.raises(ProtocolError, match="not independent"):
        await runtime.execute_review(
            cmd.review_snapshot,
            cmd.trusted_agents[0],
            {"CLAUDE_CONFIG_DIR": "/writer/config"},
            "writer-session",
        )
    assert len(seen) == 1


async def test_review_session_journals_before_paid_call_and_never_uses_writer_query(tmp_path):
    cmd = command()
    state = PersistedState("writer-session", None, None, 0, (cmd,))
    env = Env(tmp_path, state)
    calls = []

    async def review(command, writer_session):
        saved = env.session.reconfiguration_state()
        assert saved.open_turn.cmd == cmd
        assert "turn_started" in env.kinds()
        calls.append(command.id)
        return {"proof": "bounded"}

    env.session._independent_review = review
    client = FakeClient([])
    task = asyncio.create_task(env.session.run(client))
    try:
        async with asyncio.timeout(2):
            await env.observed.seen[EventKind.TURN_COMPLETED].wait()
        env.session.request_stop()
        await task
        assert calls == [cmd.id]
        assert client.prompts == []
        assert env.commit.turns == []
    finally:
        env.session.request_stop()
        await asyncio.gather(task, return_exceptions=True)
        env.log.close()


async def test_interrupted_review_recovery_closes_unknown_attempt_without_query(tmp_path):
    cmd = command()
    state = PersistedState("writer-session", OpenTurn(cmd.id, cmd), None, 0, ())
    env = Env(tmp_path, state)
    client = FakeClient([])
    recovery = plan(state, Head("a" * 40, None), resumable=True)
    task = asyncio.create_task(env.session.run(client, recovery))
    try:
        async with asyncio.timeout(2):
            await env.observed.seen[EventKind.TURN_FAILED].wait()
        env.session.request_stop()
        await task
        assert client.prompts == []
        assert env.session.reconfiguration_state().open_turn is None
        assert "turn_started" in env.kinds()
        assert "turn_failed" in env.kinds()
    finally:
        env.session.request_stop()
        await asyncio.gather(task, return_exceptions=True)
        env.log.close()
