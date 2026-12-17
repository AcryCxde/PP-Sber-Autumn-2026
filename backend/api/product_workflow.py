"""Opt-in V2 phase actions. One root lock; workers are released only after commit."""

from typing import Annotated, Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.history import SessionDependency
from backend.auth import CurrentUser
from backend.models import Artifact, ProductRun, Project, User, WorkflowAction
from backend.product import ProductError, Workspace, load_workspace, request_hash
from backend.product_exports import SourceSnapshot, read_source, utf8_source
from backend.product_team import register_project_text
from backend.product_workflow import (
    AnalysisFailure, WorkflowState, committed_preparation, next_plan_stage, phase_instruction,
    preparation_input, source_ids, stage_purpose,
)

router = APIRouter()
IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=64)]


class ActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expectedRevision: int = Field(ge=0)


class AcceptPlanAction(ActionBody):
    type: Literal["accept_plan"]
    analysisId: str = Field(min_length=1, max_length=36)
    preparationRunId: str = Field(min_length=1, max_length=36)
    planVersion: str = Field(pattern=r"^[0-9a-f]{64}$")


class StartWorkAction(ActionBody):
    type: Literal["start_work"]
    planVersion: str = Field(pattern=r"^[0-9a-f]{64}$")


class ChooseOptionAction(ActionBody):
    type: Literal["choose_option"]
    optionsVersion: int = Field(ge=1)
    optionId: str = Field(min_length=1, max_length=64)


class DiscussOptionsAction(ActionBody):
    type: Literal["discuss_options"]
    optionsVersion: int = Field(ge=1)
    message: str = Field(min_length=1, max_length=3000)


class ConfirmClarificationsAction(ChooseOptionAction):
    type: Literal["confirm_clarifications"]
    text: str = Field(min_length=1, max_length=3000)


class ConfirmWithoutClarificationsAction(ChooseOptionAction):
    type: Literal["confirm_without_clarifications"]


class ReviseResultAction(ActionBody):
    type: Literal["revise_result"]
    artifactId: str = Field(pattern=r"^a[1-9][0-9]*$")
    version: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=3000)


class ReviseRequirementsAction(ActionBody):
    type: Literal["revise_requirements"]
    optionsVersion: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=3000)


ActionRequest = Annotated[
    AcceptPlanAction | StartWorkAction | ChooseOptionAction | DiscussOptionsAction
    | ConfirmClarificationsAction | ConfirmWithoutClarificationsAction | ReviseRequirementsAction | ReviseResultAction,
    Field(discriminator="type"),
]


async def workflow_state(project: Project, workspace: Workspace) -> WorkflowState:
    if project.workflow_version != 2:
        raise ProductError(409, "workflow_unavailable", "Этот проект использует прежний процесс")
    state = WorkflowState.model_validate(project.workflow_state or {})
    if state.phase == "preparation" and workspace.chains:
        preparation = workspace.chains[-1]
        if preparation.facilitation and preparation.facilitator_plan and preparation.preliminary_analysis:
            state.analysisId = preparation.preliminary_analysis.id
            state.preparationRunId = preparation.product.id
            state.planVersion = request_hash(preparation.facilitator_plan.model_dump(exclude_none=True))
    if state.activeRunId:
        chain = workspace.chain(state.activeRunId)
        if chain and chain.status() in {"failed", "outcome_unknown"}:
            # Projection only: GET cannot retry or accept an ambiguous result.
            state.phase, state.nextAction = "blocked", "retry"
    return state


@router.get("/projects/{project_id}/workflow")
async def get_workflow(project_id: str, session: SessionDependency, user: CurrentUser) -> dict[str, Any]:
    from backend.api.product import require_project
    project = await require_project(session, project_id, user)
    return (await workflow_state(project, await load_workspace(session, project))).model_dump()


def phase_stage(plan: dict[str, Any], purpose: str) -> str:
    candidates = [stage for stage in plan["stages"] if stage.get("purpose", stage["id"]) == purpose]
    if len(candidates) != 1:
        raise ProductError(409, "workflow_plan_invalid", "План должен содержать один этап с назначением " + purpose)
    return candidates[0]["id"]


async def accept_plan(
    session: AsyncSession, project: Project, workspace: Workspace, state: WorkflowState, data: AcceptPlanAction,
) -> None:
    preparation = workspace.chain(data.preparationRunId)
    if (state.phase != "preparation" or not preparation or workspace.chains[-1] is not preparation
            or not preparation.facilitation or preparation.status() != "completed"
            or preparation.facilitator_plan is None or preparation.preliminary_analysis is None):
        raise ProductError(409, "workflow_stale", "Завершите актуальную подготовку")
    approved = preparation.facilitator_plan.model_dump(exclude_none=True)
    saved = preparation.links[-1][0].confirmed_answer or {}
    try:
        inputs, analysis = await committed_preparation(session, preparation.last.id)
    except AnalysisFailure as error:
        raise ProductError(409, "workflow_stale", "Вводные изменились; повторите подготовку") from error
    if (analysis is None or analysis.id != data.analysisId or saved.get("planAnalysisId") != data.analysisId
            or data.planVersion != request_hash(approved)):
        raise ProductError(409, "workflow_stale", "Разбор или план изменились; обновите проект")
    plan = dict(project.product or {})
    plan["stages"] = approved["stages"]
    for stage in plan["stages"]:
        if "purpose" not in stage and stage["id"] in {"understand", "options", "result"}:
            stage["purpose"] = stage["id"]
    for purpose in ("understand", "options", "result"):
        phase_stage(plan, purpose)
    if [stage_purpose(stage) for stage in plan["stages"] if stage_purpose(stage) != "additional"] != ["understand", "options", "result"]:
        raise ProductError(409, "workflow_plan_invalid", "Разбор, варианты и результат должны идти в этом порядке")
    state.nextStageId = plan["stages"][0]["id"]
    plan["acceptedPreparation"] = {
        "runId": preparation.product.id, "plan": approved,
        "answers": inputs["confirmedAnswers"], "analysisId": analysis.id,
        "analysisRevision": analysis.revision, "inputHash": analysis.inputHash,
        "workflowVersion": 2, "planHash": data.planVersion,
        "inputs": inputs, "preliminaryAnalysis": analysis.model_dump(),
        "requiresPublicResearch": inputs["sourcePolicy"] == "public_allowed" and (
            analysis.requiresPublicResearch or bool((inputs.get("research") or {}).get("queryVersions"))
        ),
        "requiredSourceIds": analysis.sourceIds,
        "fileIds": preparation.product.file_ids or [], "executionStages": plan["stages"],
    }
    project.product = plan
    state.phase, state.nextAction = "plan_accepted", "start_work"
    state.analysisId, state.planVersion, state.preparationRunId = analysis.id, data.planVersion, preparation.product.id


async def create_phase(
    session: AsyncSession, project: Project, workspace: Workspace, state: WorkflowState, phase: str, key: str, digest: str,
) -> ProductRun:
    accepted = (project.product or {}).get("acceptedPreparation")
    if accepted is None:
        raise ProductError(409, "workflow_stale", "Нет принятого плана")
    preparation = workspace.chain(state.preparationRunId or "")
    try:
        current = await preparation_input(session, project, accepted["fileIds"])
    except AnalysisFailure as error:
        raise ProductError(409, "workflow_stale", "Исходные материалы недоступны; повторите подготовку") from error
    # Accepting the facilitator plan intentionally replaces reviewed stage titles
    # and goals. Compare the current accepted plan while retaining original brief
    # and material fingerprints; never mistake that authorized change for staleness.
    original = preparation.product.workflow_input if preparation is not None else None
    if original is not None:
        original = {**original, "brief": {**original["brief"], "stages": accepted["executionStages"]}}
    if original != current:
        raise ProductError(409, "workflow_stale", "Исходные материалы изменились; повторите подготовку")
    stage_id = state.nextStageId if phase == "additional" else phase_stage(project.product, phase)
    stage = next((item for item in project.product["stages"] if item["id"] == stage_id), None)
    if stage is None or stage_purpose(stage) != phase:
        raise ProductError(409, "workflow_plan_invalid", "Ожидаемый этап отсутствует в принятом плане")
    options_index = next(i for i, item in enumerate(project.product["stages"]) if stage_purpose(item) == "options")
    stage_index = project.product["stages"].index(stage)
    if stage_index > options_index and (not state.selection or not state.clarifications):
        raise ProductError(409, "workflow_stale", "Сначала выберите решение и подтвердите уточнения")
    preceding_ids = {item["id"] for item in project.product["stages"][:stage_index]}
    state.additionalResults = [item for item in state.additionalResults if item["stageId"] in preceding_ids]
    previous_documents = {document.stage_id: document for chain in workspace.chains for document in chain.documents
                          if document.stage_id in preceding_ids}
    inputs = accepted["inputs"]
    snapshot = {
        "workflowVersion": 2, "revision": state.revision, "stageId": stage_id, "stage": stage,
        "previousStageResults": state.additionalResults,
        "previousDocuments": [{"stageId": document.stage_id, "artifactId": document.id,
                               "version": document.version, "content": document.content,
                               "complete": document.file is not None}
                              for document in previous_documents.values()],
        "acceptedPreparation": accepted, "preliminaryAnalysis": accepted["preliminaryAnalysis"],
        "understanding": state.understanding, "comparison": state.comparison,
        "selection": state.selection, "clarifications": state.clarifications,
        "requirements": [item for item in state.history if item["type"] == "requirements_changed"],
        "discussion": [item for item in state.history if item["type"] == "discussion"],
        "sourceIds": source_ids(inputs), "research": inputs.get("research"),
    }
    product = ProductRun(
        id=str(uuid4()), project_id=project.id,
        client_request_id=str(uuid5(NAMESPACE_URL, f"coreteams:workflow:{project.id}:{key}")),
        request_hash=digest, file_ids=accepted["fileIds"], workflow_input=snapshot,
        workflow_phase=phase, output_format="md", stage_id=stage_id,
        parent_run_id=workspace.chains[-1].product.id,
    )
    session.add(product)
    state.activeRunId, state.activeStage = product.id, stage
    state.phase = {"understand": "understanding_running", "options": "options_running", "result": "result_running",
                   "additional": "additional_running"}[phase]
    state.nextAction = "wait"
    return product


def option_action(state: WorkflowState, data: ActionBody) -> str | None:
    if (state.phase not in {"awaiting_selection", "awaiting_clarifications", "result_ready"}
            or data.optionsVersion != state.optionsVersion or state.comparison is None):
        raise ProductError(409, "workflow_stale", "Сравнение изменилось; выберите актуальную версию")
    if isinstance(data, ReviseRequirementsAction):
        if not data.text.strip():
            raise ProductError(422, "invalid_request", "Укажите новые условия")
        state.history.append({"type": "requirements_changed", "optionsVersion": state.optionsVersion, "text": data.text})
        state.selection, state.clarifications, state.selectedOptionId = None, None, None
        return "understand"
    if isinstance(data, DiscussOptionsAction):
        if not data.message.strip():
            raise ProductError(422, "invalid_request", "Напишите вопрос для обсуждения")
        state.history.append({"type": "discussion", "optionsVersion": state.optionsVersion, "message": data.message})
        state.selection, state.clarifications, state.selectedOptionId = None, None, None
        # A bounded options turn addresses the message; it never records a choice.
        return "options"
    option = next((item for item in state.comparison["options"] if item["id"] == data.optionId), None)
    if option is None or not option["eligible"]:
        raise ProductError(409, "option_unavailable", "Вариант недопустим в актуальном сравнении")
    if isinstance(data, (ConfirmClarificationsAction, ConfirmWithoutClarificationsAction)):
        if (state.phase != "awaiting_clarifications" or state.selectedOptionId != data.optionId
                or state.selection is None or state.selection["optionsVersion"] != data.optionsVersion):
            raise ProductError(409, "workflow_stale", "Сначала явно выберите актуальный вариант")
        text = data.text.strip() if isinstance(data, ConfirmClarificationsAction) else ""
        if isinstance(data, ConfirmClarificationsAction) and not text:
            raise ProductError(422, "invalid_request", "Напишите дополнения или подтвердите их отсутствие")
        state.clarificationVersion += 1
        state.clarifications = {
            "id": str(uuid4()), "version": state.clarificationVersion,
            "optionsVersion": data.optionsVersion, "optionId": data.optionId,
            "text": text, "withoutAdditional": isinstance(data, ConfirmWithoutClarificationsAction),
        }
        state.history.append({"type": "clarifications_confirmed", "clarifications": state.clarifications})
        return "result"
    if isinstance(data, ChooseOptionAction):
        state.selection = {"id": str(uuid4()), "optionsVersion": data.optionsVersion, "optionId": data.optionId}
        state.selectedOptionId, state.clarifications = data.optionId, None
        state.phase, state.nextAction = "awaiting_clarifications", "confirm_clarifications"
        state.history.append({"type": "option_chosen", "selection": state.selection})
    return None


def validate_revision_source(workspace: Workspace, state: WorkflowState, data: ReviseResultAction) -> None:
    document = workspace.document(data.artifactId)
    last = next((chain for chain in reversed(workspace.chains) if chain.product.workflow_phase == "result"), None)
    if (state.phase != "result_ready" or document is None or document.version != data.version
            or last is None or document.product_run_id != last.product.id
            or not data.text.strip()):
        raise ProductError(409, "workflow_stale", "Выберите актуальную полную версию результата")


@router.post("/projects/{project_id}/workflow/actions")
async def workflow_action(
    project_id: str, body: dict[str, Any], request: Request,
    session: SessionDependency, user: CurrentUser, idempotency_key: IdempotencyKey = None,
) -> dict[str, Any]:
    from backend.api.product import require_key, require_project, start
    key = require_key(idempotency_key)
    project = await require_project(session, project_id, user)
    try:
        data = TypeAdapter(ActionRequest).validate_python(body, strict=True)
    except ValidationError as error:
        raise ProductError(422, "invalid_request", error.errors()[0]["msg"]) from None
    digest = request_hash(body)
    source_snapshot = None
    source_content = None
    if isinstance(data, ReviseResultAction):
        # An already accepted revision must replay even if storage is now down.
        replay = await session.scalar(select(WorkflowAction).where(
            WorkflowAction.project_id == project.id, WorkflowAction.client_request_id == key,
        ))
        if replay is not None:
            if replay.request_hash != digest:
                raise ProductError(409, "idempotency_conflict", "Этот ключ уже использован для другого действия")
            return replay.response
        workspace = await load_workspace(session, project)
        state = await workflow_state(project, workspace)
        if data.expectedRevision != state.revision:
            raise ProductError(409, "workflow_stale", "Состояние изменилось; обновите проект")
        validate_revision_source(workspace, state, data)
        artifact = await session.get(Artifact, int(data.artifactId[1:]))
        if artifact is None:
            raise ProductError(409, "artifact_unavailable", "Исходная версия недоступна")
        source_snapshot = SourceSnapshot(artifact.storage_key, artifact.sha256, artifact.size_bytes,
                                         artifact.content, artifact.truncated)
        await session.rollback()
        source_content = utf8_source(await read_source(
            source_snapshot, getattr(request.app.state, "storage", None),
            request.app.state.settings.artifact_max_storage_bytes,
        ))
        await session.refresh(user)
        project = await require_project(session, project_id, user)
    # Storage I/O holds no transaction or project lock; revalidate under the same
    # root lock used by every workflow action before releasing any paid worker.
    await session.execute(update(Project).where(Project.id == project.id).values(updated_at=Project.updated_at))
    await session.refresh(project)
    if project.workflow_version != 2:
        raise ProductError(409, "workflow_unavailable", "Этот проект использует прежний процесс")
    replay = await session.scalar(select(WorkflowAction).where(
        WorkflowAction.project_id == project.id, WorkflowAction.client_request_id == key,
    ))
    if replay is not None:
        if replay.request_hash != digest:
            raise ProductError(409, "idempotency_conflict", "Этот ключ уже использован для другого действия")
        return replay.response
    workspace = await load_workspace(session, project)
    state = await workflow_state(project, workspace)
    # Same accepted choice under another key is a no-op, never a duplicate decision.
    duplicate_choice = (isinstance(data, ChooseOptionAction) and type(data) is ChooseOptionAction
                        and state.phase == "awaiting_clarifications" and state.selectedOptionId == data.optionId
                        and state.optionsVersion == data.optionsVersion)
    if not duplicate_choice and data.expectedRevision != state.revision:
        raise ProductError(409, "workflow_stale", "Состояние изменилось; обновите проект")
    if workspace.busy() or state.activeRunId is not None:
        raise ProductError(409, "workflow_stale", "Предыдущий запуск ещё не завершён или требует явного повтора")
    phase = None
    revision_source = None
    if isinstance(data, ReviseResultAction):
        validate_revision_source(workspace, state, data)
        artifact = await session.get(Artifact, int(data.artifactId[1:]), populate_existing=True)
        if (artifact is None or source_snapshot is None or source_content is None
                or (artifact.storage_key, artifact.sha256, artifact.size_bytes) != (
                    source_snapshot.storage_key, source_snapshot.sha256, source_snapshot.size_bytes)):
            raise ProductError(409, "artifact_unavailable", "Исходник изменился во время чтения; обновите проект")
        revision_source = {"artifactId": data.artifactId, "version": data.version,
                           "sourceSha256": artifact.sha256, "content": source_content, "text": data.text.strip()}
        state.history.append({"type": "result_revision_requested", "artifactId": data.artifactId,
                              "version": data.version, "text": data.text.strip()})
        phase = "result"
    elif duplicate_choice:
        pass
    elif isinstance(data, AcceptPlanAction):
        await accept_plan(session, project, workspace, state, data)
    elif isinstance(data, StartWorkAction):
        if data.planVersion != state.planVersion or state.nextAction != "start_work":
            raise ProductError(409, "workflow_stale", "План или ожидаемая фаза изменились")
        stage = next((item for item in project.product["stages"] if item["id"] == state.nextStageId), None)
        # Older accepted V2 snapshots did not yet persist the plan cursor.
        phase = stage_purpose(stage) if stage else ("understand" if state.phase == "plan_accepted" else "options")
    else:
        phase = option_action(state, data)
        if isinstance(data, ReviseRequirementsAction):
            state.additionalResults = []
            state.nextStageId = project.product["stages"][0]["id"]
            phase = stage_purpose(project.product["stages"][0])
        elif isinstance(data, (ConfirmClarificationsAction, ConfirmWithoutClarificationsAction)):
            stage = next_plan_stage(project.product, phase_stage(project.product, "options"))
            state.nextStageId = stage["id"]
            phase = stage_purpose(stage)
    if not duplicate_choice:
        state.revision += 1
    product = None
    if phase is not None:
        if await session.scalar(select(User.ai_frozen).where(User.id == user.id)):
            raise ProductError(403, "ai_access_frozen", "AI-доступ временно приостановлен.")
        product = await create_phase(session, project, workspace, state, phase, key, digest)
        if revision_source is not None:
            product.workflow_input = {**product.workflow_input, "revisionSource": revision_source}
            product.source_artifact_id = revision_source["artifactId"]
    # The action has passed revision, ownership and phase checks. Registration
    # commits atomically with the accepted action, before its worker is released.
    if isinstance(data, DiscussOptionsAction):
        register_project_text(project, text=data.message, request_id="workflow:" + key, source="message")
    elif isinstance(data, ConfirmClarificationsAction):
        register_project_text(project, text=data.text, request_id="workflow:" + key, source="answer")
    elif isinstance(data, (ReviseRequirementsAction, ReviseResultAction)):
        register_project_text(project, text=data.text, request_id="workflow:" + key, source="rework")
    project.workflow_state = state.model_dump()
    response = state.model_dump()
    session.add(WorkflowAction(project_id=project.id, client_request_id=key, request_hash=digest, response=response))
    if product is not None:
        await session.flush()
        await start(
            request, session, project, product, client_request_id=product.id,
            content=phase_instruction(phase, product.workflow_input),
            display_text={"understand": "Начать содержательный разбор", "options": "Сравнить варианты", "result": "Подготовить выбранный результат",
                          "additional": "Выполнить этап: " + product.workflow_input["stage"]["title"]}[phase],
            kind="stage", owner_id=user.id,
            confirmed_answer={"acceptedPreparation": project.product["acceptedPreparation"]},
        )
    else:
        await session.commit()
    return response
