"""Explicit project-scoped team registration; no model calls or hot reload."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update

from backend.api.history import SessionDependency
from backend.auth import CurrentUser
from backend.models import Project
from backend.product import ProductError
from backend.product_team import Source, TeamFailure, load_team, public_team, request_agent

router = APIRouter()
IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=64)]


class AgentRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    competence: str = Field(min_length=1, max_length=200)
    requestId: str = Field(min_length=1, max_length=64)
    source: Source
    intent: Literal["add", "mention", "exclude"] = "add"


@router.get("/projects/{project_id}/team")
async def get_team(project_id: str, session: SessionDependency, user: CurrentUser) -> dict[str, Any]:
    from backend.api.product import require_project

    project = await require_project(session, project_id, user)
    if project.workflow_version != 2:
        raise ProductError(409, "team_not_available", "Реестр доступен для новых проектов.")
    return public_team(load_team(project))


@router.post("/projects/{project_id}/team/agents")
async def add_agent(project_id: str, body: AgentRequestBody, session: SessionDependency,
                    user: CurrentUser, idempotency_key: IdempotencyKey = None) -> dict[str, Any]:
    from backend.api.product import require_key, require_project

    key = require_key(idempotency_key)
    if key != body.requestId:
        raise ProductError(409, "idempotency_conflict", "Ключ запроса не совпадает с requestId.")
    await session.execute(update(Project).where(Project.id == project_id,
        Project.owner_id == user.id, Project.deleted.is_(False)).values(updated_at=Project.updated_at))
    project = await require_project(session, project_id, user)
    if project.workflow_version != 2:
        raise ProductError(409, "team_not_available", "Реестр доступен для новых проектов.")
    try:
        state = request_agent(load_team(project), competence=body.competence,
            request_id=body.requestId, source=body.source, intent=body.intent)
    except TeamFailure as error:
        raise ProductError(409, "team_request_conflict", "Запрос состава конфликтует с сохранённым состоянием.") from error
    project.team_state = state.model_dump(mode="json")
    await session.commit()
    return public_team(state)
