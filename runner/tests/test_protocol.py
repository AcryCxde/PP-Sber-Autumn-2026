import pytest

from ctrunner.gateway import command_to_raw
from ctrunner.prompt import turn_started_payload
from ctrunner.protocol import (
    MAX_INPUT_FILES,
    MAX_INPUT_PATH_LEN,
    MAX_LABEL_LEN,
    MAX_ROLES,
    ForkAnswerCmd,
    MessageCmd,
    OutputSpec,
    ProtocolError,
    StopCmd,
    parse_command,
)
from ctrunner.state import OpenTurn, PersistedState, parse_state, to_json


def test_parse_message() -> None:
    raw = {"id": "c1", "kind": "message", "text": "привет"}
    assert parse_command(raw) == MessageCmd("c1", "привет")


def test_comparison_result_opt_in_survives_all_command_boundaries() -> None:
    cmd = MessageCmd(
        "comparison", "compare", tool_policy="read_only_business", comparison_result=True
    )
    state = PersistedState(None, OpenTurn(cmd.id, cmd), None, 0, (cmd,))
    assert parse_state(to_json(state)) == state
    assert parse_command(command_to_raw(cmd)) == cmd
    assert turn_started_payload("prompt", cmd)["comparison_result"] is True
    assert "comparison_result" not in turn_started_payload("prompt", MessageCmd("normal", "normal"))
    for value in (None, 1, "true", {}):
        with pytest.raises(ProtocolError):
            parse_command({"id": "bad", "kind": "message", "text": "x",
                           "tool_policy": "read_only_business", "comparison_result": value})
    with pytest.raises(ProtocolError):
        MessageCmd("bad", "x", comparison_result=True)


def test_read_only_preparation_is_strict_and_survives_state_roundtrip() -> None:
    cmd = parse_command(
        {"id": "c1", "kind": "message", "text": "prepare", "tool_policy": "read_only_preparation"}
    )
    assert isinstance(cmd, MessageCmd)
    assert cmd.tool_policy == "read_only_preparation"
    state = PersistedState(None, OpenTurn("c1", cmd), None, 0, (cmd,))
    assert parse_state(to_json(state)) == state
    for invalid in (False, "default", {}, "read_only"):
        with pytest.raises(ProtocolError):
            parse_command(
                {"id": "c1", "kind": "message", "text": "prepare", "tool_policy": invalid}
            )


@pytest.mark.parametrize("policy", ["read_only_business", "write_business"])
def test_business_policy_survives_durable_queue(policy: str) -> None:
    raw = {"id": "business", "kind": "message", "text": "business", "tool_policy": policy}
    if policy == "write_business":
        raw["business_output_path"] = "coreteams/result.md"
    cmd = parse_command(raw)
    assert isinstance(cmd, MessageCmd)
    state = PersistedState(None, OpenTurn("business", cmd), None, 0, (cmd,))
    assert parse_state(to_json(state)) == state


@pytest.mark.parametrize("path", [None, "../result.md", "/tmp/result.md", "coreteams/private.txt"])
def test_business_write_requires_safe_canonical_markdown_path(path: str | None) -> None:
    with pytest.raises(ProtocolError):
        parse_command(
            {
                "id": "business",
                "kind": "message",
                "text": "business",
                "tool_policy": "write_business",
                "business_output_path": path,
            }
        )


def test_parse_fork_answer() -> None:
    raw = {"id": "c2", "kind": "fork_answer", "fork_id": "f1", "answers": {"Вопрос?": "Да"}}
    assert parse_command(raw) == ForkAnswerCmd("c2", "f1", {"Вопрос?": "Да"})


def test_parse_stop() -> None:
    assert parse_command({"id": "c3", "kind": "stop"}) == StopCmd("c3")


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"id": "c", "kind": "nope"},
        {"id": "", "kind": "stop"},
        {"id": 1, "kind": "stop"},
        {"id": "c", "kind": "message"},
        {"id": "c", "kind": "message", "text": ""},
        {"id": "c", "kind": "fork_answer", "fork_id": "f", "answers": {"q": 1}},
        {"id": "c", "kind": "fork_answer", "fork_id": "", "answers": {}},
        ["not", "object"],
        {"id": "a b", "kind": "stop"},
        {"id": "line\nbreak", "kind": "stop"},
        {"id": "x" * 65, "kind": "stop"},
    ],
)
def test_rejects_malformed(raw: object) -> None:
    with pytest.raises(ProtocolError):
        parse_command(raw)


def test_accepts_uuid_command_id() -> None:
    raw = {"id": "7c2e4a90-b1d3-4f6e-8a5b-0c9d1e2f3a4b", "kind": "stop"}
    assert parse_command(raw) == StopCmd("7c2e4a90-b1d3-4f6e-8a5b-0c9d1e2f3a4b")


def test_parse_message_with_inputs() -> None:
    raw = {
        "id": "c1", "kind": "message", "text": "go", "roles": ["методист", "рецензент"],
        "stage": "ревью", "input_files": ["inputs/a.md", "b/c.txt"],
    }  # fmt: skip
    assert parse_command(raw) == MessageCmd(
        "c1", "go", ("методист", "рецензент"), "ревью", ("inputs/a.md", "b/c.txt")
    )


def test_parse_message_with_docx_output_contract() -> None:
    raw = _message(
        output={
            "format": "docx",
            "canonical_path": "coreteams/result.md",
            "export_path": "coreteams/result.docx",
            "generator": "coreteams-docx-node-v1",
        }
    )
    assert parse_command(raw) == MessageCmd(
        "c",
        "go",
        output=OutputSpec(
            "docx", "coreteams/result.md", "coreteams/result.docx", "coreteams-docx-node-v1"
        ),
    )


def test_message_inputs_are_optional_and_null_means_absent() -> None:
    raw = {"id": "c1", "kind": "message", "text": "go", "roles": None, "stage": None,
           "input_files": None}  # fmt: skip
    assert parse_command(raw) == MessageCmd("c1", "go")


def _message(**extra: object) -> dict[str, object]:
    return {"id": "c", "kind": "message", "text": "go", **extra}


@pytest.mark.parametrize(
    "extra",
    [
        {"roles": "методист"},
        {"roles": [1]},
        {"roles": [""]},
        {"roles": ["x" * (MAX_LABEL_LEN + 1)]},
        {"roles": ["r"] * (MAX_ROLES + 1)},
        {"stage": 1},
        {"stage": ""},
        {"stage": "x" * (MAX_LABEL_LEN + 1)},
        {"input_files": "a.md"},
        {"input_files": [1]},
        {"input_files": [""]},
        {"input_files": ["/etc/passwd"]},
        {"input_files": ["/workspace/project/a.md"]},
        {"input_files": ["../a.md"]},
        {"input_files": ["a/../../b"]},
        {"input_files": ["a\\..\\b"]},
        {"input_files": ["a\x00b"]},
        {"input_files": ["a\nb"]},
        {"input_files": ["x" * (MAX_INPUT_PATH_LEN + 1)]},
        {"input_files": [f"f{i}" for i in range(MAX_INPUT_FILES + 1)]},
        {"output": {}},
        {
            "output": {
                "format": "pdf",
                "canonical_path": "coreteams/a.md",
                "export_path": "coreteams/a.docx",
                "generator": "coreteams-docx-node-v1",
            }
        },
        {
            "output": {
                "format": "docx",
                "canonical_path": "../a.md",
                "export_path": "a.docx",
                "generator": "coreteams-docx-node-v1",
            }
        },
        {
            "output": {
                "format": "docx",
                "canonical_path": "coreteams/a.md",
                "export_path": "coreteams/b.docx",
                "generator": "coreteams-docx-node-v1",
            }
        },
        {
            "output": {
                "format": "docx",
                "canonical_path": "coreteams/a.md",
                "export_path": "coreteams/a.docx",
                "generator": "other",
            }
        },
    ],
)
def test_rejects_bad_message_inputs(extra: dict[str, object]) -> None:
    with pytest.raises(ProtocolError):
        parse_command(_message(**extra))


def test_accepts_limits_exactly() -> None:
    cmd = parse_command(_message(
        roles=["r"] * MAX_ROLES, stage="s" * MAX_LABEL_LEN,
        input_files=["p" * MAX_INPUT_PATH_LEN] + [f"f{i}" for i in range(MAX_INPUT_FILES - 1)],
    ))  # fmt: skip
    assert isinstance(cmd, MessageCmd)
    assert len(cmd.input_files) == MAX_INPUT_FILES
