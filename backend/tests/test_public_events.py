import pytest

from backend.public_events import (
    project_public_event_data,
    validate_public_event_data,
)


def test_public_projection_removes_unapproved_fields() -> None:
    projected = project_public_event_data(
        {
            "type": "run.completed",
            "schema_version": 1,
            "status": "completed",
            "client_request_id": "request-1",
            "session_state": "active",
            "session_id": "secret-session",
            "cwd": "/host/private",
            "cost_usd": 10,
            "permission_denials": ["secret"],
            "subagent_stats": {"secret": 1},
        }
    )

    assert projected == {
        "type": "run.completed",
        "schema_version": 1,
        "status": "completed",
        "client_request_id": "request-1",
        "session_state": "active",
    }


@pytest.mark.parametrize("code", ["workflow_phase_invalid", "runner_preparation_unavailable"])
def test_known_workflow_failure_preserves_code_without_private_detail(code: str) -> None:
    projected = project_public_event_data({
        "type": "run.failed", "status": "failed", "error_code": code,
        "error": "private executor detail",
    })
    assert projected["error_code"] == code
    assert "private executor detail" not in str(projected)


def test_unknown_stored_event_becomes_redacted_placeholder() -> None:
    projected = project_public_event_data(
        {
            "type": "tool_result",
            "schema_version": 1,
            "content": "secret tool output",
        }
    )

    assert projected == {
        "type": "legacy.redacted",
        "schema_version": 1,
        "redacted": True,
    }


def test_unsafe_artifact_path_is_redacted_on_read() -> None:
    projected = project_public_event_data(
        {
            "type": "artifact.saved",
            "schema_version": 1,
            "path": "C:\\host\\secret.txt",
            "size_bytes": 10,
        }
    )

    assert projected == {
        "type": "legacy.redacted",
        "schema_version": 1,
        "redacted": True,
    }


def test_new_internal_event_cannot_be_persisted() -> None:
    with pytest.raises(ValueError, match="Unsupported public event type"):
        validate_public_event_data(
            {
                "type": "tool",
                "schema_version": 1,
                "input": {"content": "secret"},
            }
        )


def test_agent_progress_uses_only_known_roles_and_status() -> None:
    event = {"type": "agent.progress", "role": "dev", "state": "working", "title": "Private prompt"}
    assert validate_public_event_data(event) == {
        "type": "agent.progress", "schema_version": 1, "role": "dev", "state": "working",
    }
    assert project_public_event_data({**event, "role": "/private/path"})["type"] == "legacy.redacted"


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_finished_agent_progress_preserves_only_public_outcome(outcome) -> None:
    event = {
        "type": "agent.progress", "role": "dev", "state": "finished", "outcome": outcome,
        "input": {"prompt": "private"}, "content": "private result", "tool_id": "private-id",
    }
    expected = {
        "type": "agent.progress", "schema_version": 1,
        "role": "dev", "state": "finished", "outcome": outcome,
    }
    assert validate_public_event_data(event) == expected
    assert project_public_event_data(event) == expected


@pytest.mark.parametrize("state,outcome", [
    ("working", "completed"), ("working", "failed"), ("finished", "secret"),
    ("finished", {"private": "result"}), ("finished", None),
])
def test_agent_progress_omits_unconfirmed_or_invalid_outcome(state, outcome) -> None:
    event = {"type": "agent.progress", "role": "dev", "state": state, "outcome": outcome}
    expected = {"type": "agent.progress", "schema_version": 1, "role": "dev", "state": state}
    assert validate_public_event_data(event) == expected
    assert project_public_event_data(event) == expected


def test_legacy_finished_progress_remains_outcome_less() -> None:
    assert project_public_event_data({"type": "agent.progress", "role": "dev", "state": "finished"}) == {
        "type": "agent.progress", "schema_version": 1, "role": "dev", "state": "finished",
    }
