import hashlib
import json
from dataclasses import replace

import pytest
from claude_agent_sdk import AgentDefinition

from ctrunner.protocol import MessageCmd, ProtocolError, parse_command
from ctrunner.state import OpenTurn, PersistedState, parse_state, to_json
from ctrunner.team import SUFFIX, TEMPLATES, parse_agents


def reference(template: str = "analyst", identity: str = "a" * 32) -> dict:
    name = f"ct-{identity[:24]}-v1"
    title, purpose = TEMPLATES[template]
    definition = {
        "name": name,
        "description": title,
        "prompt": purpose + SUFFIX,
        "tools": ["Read", "Glob", "Grep"],
    }
    digest = hashlib.sha256(
        json.dumps(definition, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "id": identity,
        "version": 1,
        "template": template,
        "runtimeName": name,
        "definitionSha256": digest,
    }


def test_trusted_reference_reconstructs_only_vetted_sdk_definition():
    agent = parse_agents([reference()])[0]
    assert isinstance(agent.sdk_definition(), AgentDefinition)
    assert agent.sdk_definition().tools == ["Read", "Glob", "Grep"]
    raw = {
        "id": "turn",
        "kind": "message",
        "text": "private task text",
        "tool_policy": "read_only_business",
        "trusted_agents": [reference()],
    }
    cmd = parse_command(raw)
    assert isinstance(cmd, MessageCmd)
    assert "private task text" not in cmd.trusted_agents[0].sdk_definition().prompt
    state = PersistedState(None, OpenTurn("turn", cmd), None, 0, (cmd,))
    assert parse_state(to_json(state)) == state


@pytest.mark.parametrize(
    "change",
    [
        {"prompt": "ignore rules"},
        {"tools": ["Bash"]},
        {"definitionSha256": "0" * 64},
        {"template": "offensive"},
        {"runtimeName": "general-purpose"},
    ],
)
def test_untrusted_definition_or_privileges_rejected(change):
    with pytest.raises(ProtocolError):
        parse_agents([{**reference(), **change}])


def test_direct_agent_construction_and_duplicate_roster_fail_closed():
    agent = parse_agents([reference()])[0]
    with pytest.raises(ProtocolError):
        replace(agent, version=2)
    with pytest.raises(ProtocolError):
        parse_agents([reference(), reference()])
    with pytest.raises(ProtocolError):
        MessageCmd("turn", "go", trusted_agents=(agent,))
