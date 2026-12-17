from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.db import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid4())


class SafeText(TypeDecorator[str]):
    """Text, в который можно записать вывод агента: Postgres не хранит NUL, он заменяется на U+FFFD."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Any) -> str | None:
        del dialect
        if value is not None and "\x00" in value:
            return value.replace("\x00", "\ufffd")
        return value


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("ai_policy_version >= 0", name="ck_users_ai_policy_version"),
    )

    ai_frozen: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    ai_policy_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    # Хранится нормализованным (strip + lower): уникальность не зависит от регистра.
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    # user | admin; admin открывает /api/admin (панель вовлечённости).
    role: Mapped[str] = mapped_column(String(20), default="user", server_default="user")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    # Последний авторизованный запрос; обновляется не чаще раза в несколько минут.
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sessions: Mapped[list[AuthSession]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class AiPolicyAudit(Base):
    __tablename__ = "ai_policy_audits"
    __table_args__ = (
        UniqueConstraint("actor_id", "idempotency_key", name="uq_ai_policy_audits_actor_key"),
        CheckConstraint("action IN ('freeze', 'unfreeze')", name="ck_ai_policy_audits_action"),
        CheckConstraint("before_version >= 0 AND after_version = before_version + 1", name="ck_ai_policy_audits_versions"),
        CheckConstraint("length(idempotency_key) BETWEEN 1 AND 64", name="ck_ai_policy_audits_key"),
        # Structural guard only: Unicode strip/validation belongs to ai_access.
        CheckConstraint(
            "(reason IS NULL AND action = 'unfreeze') OR "
            "(reason IS NOT NULL AND length(reason) <= 1000 AND "
            "(action = 'unfreeze' OR length(trim(reason)) > 0))",
            name="ck_ai_policy_audits_reason",
        ),
        Index("ix_ai_policy_audits_target_created_id", "target_id", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    target_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, server_default=text("CURRENT_TIMESTAMP"))
    action: Mapped[str] = mapped_column(String(8))
    reason: Mapped[str | None] = mapped_column(Text)
    before_version: Mapped[int] = mapped_column(Integer)
    after_version: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict[str, Any]] = mapped_column(JSON)


class AiModelRouting(Base):
    __tablename__ = "ai_model_routing"
    __table_args__ = (CheckConstraint("id = 1", name="ck_ai_model_routing_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    primary_model: Mapped[str | None] = mapped_column(String(128))
    reserve_model: Mapped[str | None] = mapped_column(String(128))
    paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    active_model: Mapped[str | None] = mapped_column(String(128))
    reason: Mapped[str | None] = mapped_column(String(32))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AiModelHealth(Base):
    __tablename__ = "ai_model_health"

    model: Mapped[str] = mapped_column(String(128), primary_key=True)
    state: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(32))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    compatible: Mapped[bool] = mapped_column(Boolean)
    reported_model: Mapped[str | None] = mapped_column(String(128))


class AiModelRoutingAudit(Base):
    __tablename__ = "ai_model_routing_audits"
    __table_args__ = (Index("ix_ai_model_routing_audits_created_id", "created_at", "id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    actor: Mapped[str | None] = mapped_column(String(254))
    action: Mapped[str] = mapped_column(String(32))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class UserActivityDay(Base):
    """День (UTC), в который пользователь обращался к API: основа DAU/WAU/MAU и удержания."""

    __tablename__ = "user_activity_days"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True, index=True)


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    # SHA-256 от токена из cookie: утечка таблицы не даёт готовых сессий.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    user: Mapped[User] = relationship(back_populates="sessions")


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    # NULL у диалогов, созданных до появления пользователей: их не видит никто.
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    claude_session_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    context_state: Mapped[str] = mapped_column(String(20), default="new")
    next_message_seq: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        index=True,
    )

    runs: Mapped[list[Run]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    messages: Mapped[list[Message]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.sequence",
    )


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_runs_started_id", "started_at", "id"),
        Index(
            "uq_runs_one_active_per_conversation",
            "conversation_id",
            unique=True,
            sqlite_where=text("status IN ('pending', 'running')"),
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    client_request_id: Mapped[str] = mapped_column(
        String(36),
        unique=True,
        index=True,
    )
    context_mode: Mapped[str] = mapped_column(String(20), default="new")
    resume_session_id: Mapped[str | None] = mapped_column(String(100))
    claude_session_id: Mapped[str | None] = mapped_column(String(100))
    error_code: Mapped[str | None] = mapped_column(String(64))
    next_event_seq: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    admitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    admission_policy_version: Mapped[int | None] = mapped_column(Integer)
    admission_attempt_id: Mapped[str | None] = mapped_column(String(36))
    execution_model: Mapped[str | None] = mapped_column(String(128))
    harness_estimate: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    turns: Mapped[int | None] = mapped_column(Integer)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(SafeText)

    conversation: Mapped[Conversation] = relationship(back_populates="runs")
    messages: Mapped[list[Message]] = relationship(back_populates="run")
    events: Mapped[list[Event]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="Event.seq",
    )
    artifacts: Mapped[list[Artifact]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
    )
    artifact_confirmations: Mapped[list[ArtifactConfirmation]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id",
            "sequence",
            name="uq_messages_conversation_sequence",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    role: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(32), default="text")
    sequence: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(SafeText)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )

    conversation: Mapped[Conversation] = relationship(back_populates="messages")
    run: Mapped[Run | None] = relationship(back_populates="messages")


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_events_run_sequence"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"),
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(50))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )

    run: Mapped[Run] = relationship(back_populates="events")


class Artifact(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint("run_id", "event_seq", name="uq_artifacts_run_event"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"),
        index=True,
    )
    event_seq: Mapped[int] = mapped_column(Integer)
    path: Mapped[str] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(SafeText)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    # Исходные байты файла в объектном хранилище (backend/storage.py); content — текстовое превью.
    storage_key: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64))
    content_type: Mapped[str | None] = mapped_column(String(255))
    # Заполняются, когда результат зафиксирован в git-репозитории проекта.
    git_path: Mapped[str | None] = mapped_column(Text)
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    git_tree_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )

    run: Mapped[Run] = relationship(back_populates="artifacts")
    source_exports: Mapped[list[ArtifactExport]] = relationship(
        back_populates="source_artifact",
        foreign_keys="ArtifactExport.source_artifact_id",
        cascade="all, delete-orphan",
    )
    binary_exports: Mapped[list[ArtifactExport]] = relationship(
        back_populates="export_artifact",
        foreign_keys="ArtifactExport.export_artifact_id",
        cascade="all, delete-orphan",
    )


class ArtifactConfirmation(Base):
    __tablename__ = "artifact_confirmations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'confirming', 'confirmed', 'conflicted')",
            name="ck_artifact_confirmations_status",
        ),
        UniqueConstraint(
            "run_id",
            "artifact_id",
            name="uq_artifact_confirmations_run_artifact",
        ),
        Index(
            "ix_artifact_confirmations_status_next_attempt_at",
            "status",
            "next_attempt_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"),
        index=True,
    )
    project_id: Mapped[str] = mapped_column(String(36), index=True)
    transport_run_id: Mapped[str] = mapped_column(String(36))
    artifact_id: Mapped[str] = mapped_column(String(64))
    source_event_seq: Mapped[int] = mapped_column(Integer)
    version_id: Mapped[str] = mapped_column(String(100))
    receipt: Mapped[dict[str, Any]] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error_category: Mapped[str | None] = mapped_column(String(64))
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    abandon_delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )

    run: Mapped[Run] = relationship(back_populates="artifact_confirmations")


class ArtifactExport(Base):
    """Проверенный бинарный экспорт канонической Markdown-версии артефакта."""

    __tablename__ = "artifact_exports"
    __table_args__ = (
        CheckConstraint(
            "requested_format IN ('docx')",
            name="ck_artifact_exports_requested_format",
        ),
        CheckConstraint(
            "status IN ('pending', 'ready', 'failed')",
            name="ck_artifact_exports_status",
        ),
        UniqueConstraint(
            "source_artifact_id",
            "requested_format",
            name="uq_artifact_exports_source_format",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    source_artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"),
        index=True,
    )
    export_artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"),
        unique=True,
        index=True,
    )
    product_run_id: Mapped[str] = mapped_column(
        ForeignKey("product_runs.id", ondelete="CASCADE"),
        index=True,
    )
    commit_sha: Mapped[str] = mapped_column(String(64))
    generator: Mapped[str] = mapped_column(String(64))
    source_sha256: Mapped[str] = mapped_column(String(64))
    requested_format: Mapped[str] = mapped_column(String(10))
    detected_format: Mapped[str | None] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    filename: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(255))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )

    source_artifact: Mapped[Artifact] = relationship(
        back_populates="source_exports",
        foreign_keys=[source_artifact_id],
    )
    export_artifact: Mapped[Artifact] = relationship(
        back_populates="binary_exports",
        foreign_keys=[export_artifact_id],
    )


def empty_answers() -> list[list[str]]:
    return [[], [], []]


def empty_custom() -> list[str]:
    return ["", "", ""]


class Project(Base):
    """Проект CoreTeams: подготовка задачи и три этапа работы в своём диалоге."""

    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("owner_id", "client_project_id", name="uq_projects_owner_client_project"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        unique=True,
    )
    scenario: Mapped[str] = mapped_column(String(20), default="other")
    example: Mapped[bool] = mapped_column(Boolean, default=False)
    name: Mapped[str] = mapped_column(String(120), default="")
    problem: Mapped[str] = mapped_column(Text, default="")
    context: Mapped[str] = mapped_column(Text, default="")
    answers: Mapped[list[list[str]]] = mapped_column(JSON, default=empty_answers)
    custom: Mapped[list[str]] = mapped_column(JSON, default=empty_custom)
    team_feedback: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[list[str]] = mapped_column(JSON, default=list)
    setup_step: Mapped[str] = mapped_column(String(20), default="welcome")
    question_index: Mapped[int] = mapped_column(Integer, default=0)
    stage: Mapped[int] = mapped_column(Integer, default=0)
    # draft | active | ready | done; состояние этапа выводится из его запусков.
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    feedback: Mapped[str] = mapped_column(String(20), default="")
    feedback_note: Mapped[str] = mapped_column(Text, default="")
    git_repo_url: Mapped[str | None] = mapped_column(Text)
    # Проект рабочего пространства (контракт V2): ID черновика в браузере и его план и команда.
    # У проектов прежнего интерфейса оба поля пустые.
    client_project_id: Mapped[str | None] = mapped_column(String(64))
    product: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Immutable opt-in at project creation; null preserves historical behavior.
    workflow_version: Mapped[int | None] = mapped_column(Integer)
    workflow_state: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    team_state: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        index=True,
    )

    runs: Mapped[list[ProjectRun]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="ProjectRun.created_at",
    )
    files: Mapped[list[ProjectFile]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="ProjectFile.created_at",
    )


class ProjectRun(Base):
    """Запуск Claude в рамках этапа: начало этапа, доработка или ответ на вопрос агента."""

    __tablename__ = "project_runs"

    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        index=True,
    )
    stage: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))
    accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Запуск рабочего пространства, в цепочку которого входит этот запуск Claude.
    product_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("product_runs.id", ondelete="CASCADE"),
        index=True,
    )
    # Что пользователь видит своим сообщением вместо собранного промпта.
    display_text: Mapped[str | None] = mapped_column(Text)
    # Immutable body fingerprint for idempotent answer replay; legacy links remain null.
    request_hash: Mapped[str | None] = mapped_column(String(64))
    # Explicitly accepted inputs for the exact facilitator question, not generated text.
    confirmed_answer: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    # Runner transport keeps one technical run across backend attempts after a question.
    transport_run_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )

    project: Mapped[Project] = relationship(back_populates="runs")
    run: Mapped[Run] = relationship()


class ProductRun(Base):
    """Run контракта V2: исходный запуск Claude и его продолжения ответами на вопросы.

    Доработка после завершения — новый ProductRun со ссылкой на родителя и исходную версию.
    """

    __tablename__ = "product_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        index=True,
    )
    # Idempotency-Key клиента и SHA-256 тела: повтор с другим телом отклоняется.
    client_request_id: Mapped[str] = mapped_column(String(64), unique=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    # Server ProjectFile IDs selected for this chain; null preserves legacy all-files behavior.
    file_ids: Mapped[list[str] | None] = mapped_column(JSON)
    # Server-owned immutable brief and exact selected material versions for preparation.
    workflow_input: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    workflow_phase: Mapped[str | None] = mapped_column(String(20))
    output_format: Mapped[str] = mapped_column(String(10), default="md")
    stage_id: Mapped[str] = mapped_column(String(64))
    parent_run_id: Mapped[str | None] = mapped_column(String(36))
    source_artifact_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )


class WorkflowAction(Base):
    """Immutable response and body fingerprint, serialized with the project root."""

    __tablename__ = "workflow_actions"
    __table_args__ = (UniqueConstraint("project_id", "client_request_id", name="uq_workflow_actions_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    client_request_id: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ArtifactApproval(Base):
    """Квитанция об одобрении конкретной сохранённой версии документа; Run она не меняет."""

    __tablename__ = "artifact_approvals"
    __table_args__ = (
        UniqueConstraint("project_id", "artifact_id", name="uq_artifact_approvals_artifact"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    product_run_id: Mapped[str] = mapped_column(ForeignKey("product_runs.id", ondelete="CASCADE"))
    artifact_id: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer)
    export_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifact_exports.id", ondelete="SET NULL"),
    )
    output_format: Mapped[str | None] = mapped_column(String(10))
    export_sha256: Mapped[str | None] = mapped_column(String(64))
    client_request_id: Mapped[str] = mapped_column(String(64), unique=True)
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )


class ProductSkill(Base):
    """Immutable archive for an approved version in the product workspace."""

    __tablename__ = "product_skills"

    approval_id: Mapped[str] = mapped_column(
        ForeignKey("artifact_approvals.id", ondelete="CASCADE"), primary_key=True
    )
    rules_sha256: Mapped[str] = mapped_column(String(64))
    # Present in role-based packages; legacy CSV packages have no technical provenance.
    technical_run_id: Mapped[str | None] = mapped_column(String(36))
    sha256: Mapped[str] = mapped_column(String(64))
    archive: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ProjectFile(Base):
    __tablename__ = "project_files"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_project_files_name"),
        UniqueConstraint("project_id", "client_file_id", name="uq_project_files_client_file"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200))
    size_bytes: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    # Только у файлов рабочего пространства: ID файла в браузере и SHA-256 полученных байтов.
    client_file_id: Mapped[str | None] = mapped_column(String(64))
    sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )

    project: Mapped[Project] = relationship(back_populates="files")


class ConversationFile(Base):
    """Документ, приложенный к свободному диалогу; у проектов — свои ProjectFile."""

    __tablename__ = "conversation_files"
    __table_args__ = (
        UniqueConstraint("conversation_id", "name", name="uq_conversation_files_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200))
    size_bytes: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )


class RunnerContainer(Base):
    """Экземпляр runner-контейнера диалога: от создания до удаления по простою или вместе с томами.

    Контейнер одноразовый, поэтому у диалога может быть много записей; открытая — со статусом
    running. Источник правды о живых контейнерах — Docker, таблица хранит их историю.
    """

    __tablename__ = "containers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )
    last_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    docker_container_id: Mapped[str | None] = mapped_column(String(255))
    container_name: Mapped[str] = mapped_column(String(255))
    agent_role: Mapped[str] = mapped_column(String(100))
    image_tag: Mapped[str] = mapped_column(String(255))
    network_name: Mapped[str | None] = mapped_column(String(255))
    # running | retired (тома сохранены) | discarded (удалён с томами) | gone (пропал вне backend)
    status: Mapped[str] = mapped_column(String(20), index=True)
    stop_reason: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
    )
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeploymentAudit(Base):
    """Release candidates verified privately before opening public traffic."""

    __tablename__ = "deployment_audits"
    __table_args__ = (
        UniqueConstraint(
            "release_sha",
            "workflow_run_id",
            "run_attempt",
            name="uq_deployment_audits_release",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="deployed"
    )
    release_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    workflow_run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    run_attempt: Mapped[int | None] = mapped_column(Integer, nullable=True)
    migration_head: Mapped[str] = mapped_column(String(64), nullable=False)
    backend_digest: Mapped[str | None] = mapped_column(String(71), nullable=True)
    frontend_digest: Mapped[str | None] = mapped_column(String(71), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
