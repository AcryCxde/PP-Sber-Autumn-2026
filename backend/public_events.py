from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Required, TypedDict


EVENT_SCHEMA_VERSION = 1

PUBLIC_EVENT_TYPES = {
    "run.accepted",
    "run.started",
    "context.reset",
    "message.created",
    "agent.progress",
    "artifact.saved",
    "question.asked",
    "run.completed",
    "run.failed",
    "run.outcome_unknown",
    "legacy.redacted",
}

TERMINAL_EVENT_TYPES = {
    "run.completed",
    "run.failed",
    "run.outcome_unknown",
}
SAFE_FAILURE_CODES = {
    "ai_access_frozen",
    "ai_policy_unavailable",
    "ai_launches_paused",
    "ai_models_unavailable",
    "ai_model_request_failed",
    "artifact_save_failed",
    "output_contract_failed",
    "output_format_unavailable",
    "container_read",
    "database",
    "encoding",
    "hash",
    "size",
    "transport_conflict",
    "runner_question_unavailable",
    "cli_question_timeout",
    "backend_task_cancelled",
    "claude_cli_failed",
    "claude_request_failed",
    "claude_session_mismatch",
    "claude_session_unavailable",
    "result_error",
    "runner_preparation_unavailable",
    "workflow_phase_invalid",
}
SAFE_UNKNOWN_CODES = {
    "ai_model_interrupted",
    "artifact_confirmation_failed",
    "artifact_confirmation_pending",
    "backend_restarted",
    "heartbeat_lost",
    "claude_session_state_uncertain",
}
SAFE_CONTEXT_STATES = {"new", "active", "reset", "unavailable"}
PUBLIC_AGENT_ROLES = ("architect", "cto", "dev", "facilitator", "keeper", "test")


class PublicEventDraft(TypedDict):
    type: Required[str]
    schema_version: Required[int]


def _safe_relative_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        return None
    if value.startswith("/") or (len(value) >= 2 and value[1] == ":"):
        return None
    parts = value.split("/")
    if any(
        not part or part in {".", "..", ".git", ".runner"}
        for part in parts
    ):
        return None
    return value


def _safe_message(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None

    result: dict[str, Any] = {}
    for key in (
        "id",
        "conversation_id",
        "run_id",
        "role",
        "kind",
        "sequence",
        "content",
        "created_at",
    ):
        item = value.get(key)
        if isinstance(item, (str, int)) or item is None:
            result[key] = item
    return result


def _safe_text(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _safe_questions(value: Any) -> list[dict[str, Any]] | None:
    """Вопрос агента: только текст и варианты, без внутренних полей runner."""
    if not isinstance(value, list) or not value:
        return None
    questions = []
    for item in value[:4]:
        if not isinstance(item, Mapping) or _safe_text(item.get("text"), 2000) is None:
            return None
        options = []
        for option in item.get("options") or []:
            if isinstance(option, Mapping) and _safe_text(option.get("label"), 200):
                options.append({
                    "label": option["label"][:200],
                    "description": _safe_text(option.get("description"), 500),
                })
        questions.append({
            "text": item["text"][:2000],
            "header": _safe_text(item.get("header"), 200),
            "multi_select": item.get("multi_select") is True,
            "options": options[:8],
        })
    return questions


def project_public_event_data(event_data: Mapping[str, Any]) -> dict[str, Any]:
    event_type = str(event_data.get("type", ""))
    schema_version = event_data.get("schema_version")
    if not isinstance(schema_version, int):
        schema_version = EVENT_SCHEMA_VERSION

    projected: dict[str, Any] = {
        "type": event_type,
        "schema_version": schema_version,
    }

    if event_type == "run.accepted":
        for key in ("client_request_id", "context_mode"):
            value = event_data.get(key)
            if isinstance(value, str):
                projected[key] = value
        message = _safe_message(event_data.get("message"))
        if message is not None:
            projected["message"] = message
    elif event_type == "run.started":
        pass
    elif event_type == "context.reset":
        message = _safe_message(event_data.get("message"))
        if message is not None:
            projected["message"] = message
    elif event_type == "message.created":
        role = event_data.get("role")
        content = event_data.get("content")
        if isinstance(role, str):
            projected["role"] = role
        if isinstance(content, str):
            projected["content"] = content
    elif event_type == "agent.progress":
        role = event_data.get("role")
        state = event_data.get("state")
        if role not in PUBLIC_AGENT_ROLES or state not in ("working", "finished"):
            return legacy_redacted_event()
        projected.update(role=role, state=state)
        outcome = event_data.get("outcome")
        if state == "finished" and outcome in ("completed", "failed"):
            projected["outcome"] = outcome
    elif event_type == "artifact.saved":
        path = _safe_relative_path(event_data.get("path"))
        if path is None:
            return {
                "type": "legacy.redacted",
                "schema_version": EVENT_SCHEMA_VERSION,
                "redacted": True,
            }
        projected["path"] = path
        for key in ("size_bytes", "num_lines"):
            value = event_data.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                projected[key] = value
        projected["truncated"] = event_data.get("truncated") is True
    elif event_type == "question.asked":
        questions = _safe_questions(event_data.get("questions"))
        if questions is None:
            return legacy_redacted_event()
        projected["questions"] = questions
    elif event_type == "run.completed":
        projected["status"] = "completed"
        client_request_id = event_data.get("client_request_id")
        if isinstance(client_request_id, str):
            projected["client_request_id"] = client_request_id
        session_state = event_data.get("session_state")
        if session_state in SAFE_CONTEXT_STATES:
            projected["session_state"] = session_state
        message = _safe_message(event_data.get("assistant_message"))
        if message is not None:
            projected["assistant_message"] = message
    elif event_type in {"run.failed", "run.outcome_unknown"}:
        session_state = event_data.get("session_state")
        if session_state in SAFE_CONTEXT_STATES:
            projected["session_state"] = session_state
        if event_type == "run.failed":
            status = event_data.get("status")
            projected["status"] = (
                status if status in {"failed", "cancelled"} else "failed"
            )
            code = event_data.get("error_code")
            projected["error_code"] = (
                code if code in SAFE_FAILURE_CODES else "claude_request_failed"
            )
            projected["message"] = "Запрос ассистентом завершился с ошибкой."
        else:
            projected["status"] = "outcome_unknown"
            code = event_data.get("error_code")
            projected["error_code"] = (
                code if code in SAFE_UNKNOWN_CODES else "heartbeat_lost"
            )
            projected["message"] = "Не удалось определить результат запуска."
        projected["retryable"] = event_data.get("retryable") is True
        projected["can_reset_context"] = (
            event_data.get("can_reset_context") is True
        )
    elif event_type == "legacy.redacted":
        projected["redacted"] = True
    else:
        return {
            "type": "legacy.redacted",
            "schema_version": EVENT_SCHEMA_VERSION,
            "redacted": True,
        }

    return projected


def validate_public_event_data(event_data: Mapping[str, Any]) -> dict[str, Any]:
    event_type = event_data.get("type")
    if event_type not in PUBLIC_EVENT_TYPES:
        raise ValueError(f"Unsupported public event type: {event_type!r}")
    projected = project_public_event_data(event_data)
    if projected["type"] != event_type:
        raise ValueError(f"Unsafe public event payload for type: {event_type!r}")
    return projected


def run_accepted_event(
    *,
    client_request_id: str,
    context_mode: str,
    message: Mapping[str, Any],
) -> dict[str, Any]:
    return validate_public_event_data(
        {
            "type": "run.accepted",
            "schema_version": EVENT_SCHEMA_VERSION,
            "client_request_id": client_request_id,
            "context_mode": context_mode,
            "message": dict(message),
        }
    )


def context_reset_event(message: Mapping[str, Any]) -> dict[str, Any]:
    return validate_public_event_data(
        {
            "type": "context.reset",
            "schema_version": EVENT_SCHEMA_VERSION,
            "message": dict(message),
        }
    )


def run_started_event() -> dict[str, Any]:
    return {
        "type": "run.started",
        "schema_version": EVENT_SCHEMA_VERSION,
    }


def message_created_event(content: str, *, role: str = "claude") -> dict[str, Any]:
    return validate_public_event_data(
        {
            "type": "message.created",
            "schema_version": EVENT_SCHEMA_VERSION,
            "role": role,
            "content": content,
        }
    )


def artifact_saved_event(
    *,
    path: str,
    size_bytes: int | None,
    truncated: bool,
    num_lines: int | None,
) -> dict[str, Any]:
    return validate_public_event_data(
        {
            "type": "artifact.saved",
            "schema_version": EVENT_SCHEMA_VERSION,
            "path": path,
            "size_bytes": size_bytes,
            "truncated": truncated,
            "num_lines": num_lines,
        }
    )


def question_asked_event(questions: Any) -> dict[str, Any]:
    return validate_public_event_data(
        {
            "type": "question.asked",
            "schema_version": EVENT_SCHEMA_VERSION,
            "questions": questions,
        }
    )


def legacy_redacted_event() -> dict[str, Any]:
    return {
        "type": "legacy.redacted",
        "schema_version": EVENT_SCHEMA_VERSION,
        "redacted": True,
    }
