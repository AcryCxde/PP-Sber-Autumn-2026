"""Application-owned, fail-closed research boundary; never a model URL fetch tool.

No network provider is bundled. An injected adapter must be explicitly authorized
by the application and enforce public DNS/address and redirect policy at egress,
streaming size caps, and transport deadlines. Queries are separately approved
application inputs, never extracted from project text. Search snippets are not
accepted by this interface. A read establishes provenance, not factual truth.
"""

import asyncio
import ipaddress
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
from typing import Annotated, Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update
from starlette.datastructures import State

from backend.db import Database
from backend.models import ProductRun, Project, ProjectRun


Reason = Literal['tool_unavailable', 'access_denied', 'provider_error', 'network_error', 'no_relevant_result']
Text = Annotated[str, Field(min_length=1, max_length=2000)]


class StrictValue(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


class ApprovedPublicQuery(StrictValue):
    """Only a trusted application policy may construct these; no browser field."""

    key: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    version: int = Field(ge=1)
    public_query: str = Field(min_length=1, max_length=256, repr=False)

    @field_validator('public_query')
    @classmethod
    def printable(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError('Invalid approved query')
        return value


def public_url(value: str) -> str:
    """Display URL validation only, not an SSRF-safe HTTP implementation."""
    if len(value) > 2048 or any(ord(char) <= 32 or ord(char) >= 127 for char in value):
        raise ValueError('Invalid public source URL')
    parsed = urlsplit(value)
    host = parsed.hostname or ''
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port is not None
            or parsed.query or parsed.fragment or not re.fullmatch(r'[a-z0-9.-]+', host)
            or '.' not in host or host.endswith(('.local', '.internal', '.localhost', '.invalid'))
            or host.endswith('.') or '..' in host):
        raise ValueError('Invalid public source URL')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r'[a-z][a-z0-9-]*', host.rsplit('.', 1)[-1]):
            raise ValueError('Invalid public source URL') from None
    else:
        raise ValueError('IP source URLs are not permitted')
    return value


class SearchHit(StrictValue):
    # Opaque provider reference remains internal and is never passed from a model.
    reference: str = Field(min_length=1, max_length=512, repr=False)
    url: str

    _public_url = field_validator('url')(public_url)


class ReadPage(StrictValue):
    url: str
    title: str = Field(min_length=1, max_length=300)
    excerpt: Text

    _public_url = field_validator('url')(public_url)

    @field_validator('title', 'excerpt')
    @classmethod
    def plain_text(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 and char not in '\n\t' for char in value):
            raise ValueError('Invalid source text')
        return value


class SearchAdapter(Protocol):
    """Consumer-owned boundary, selected only by application startup/configuration.

    read must resolve *only* its own search references. It must not interpret a
    reference as an arbitrary URL. Redirects require the same authorized public
    egress checks; no credentials, private addresses or fallback provider.
    Returned excerpts are bounded plain source data, never raw provider bodies.
    """

    egress_authorized: bool

    async def search(self, public_query: str, *, limit: int) -> Sequence[SearchHit]: ...

    async def read(self, source_ref: str, *, max_bytes: int) -> ReadPage: ...


class ResearchError(Exception):
    def __init__(self, reason: Reason):
        self.reason = reason
        super().__init__(reason)


class SourceEvidence(ReadPage):
    id: str
    fetchedAt: str
    attemptId: str
    stageId: str


class ResearchCapabilities(StrictValue):
    search: Literal['unavailable', 'denied', 'configured']
    read: Literal['unavailable', 'denied', 'configured']


class ResearchSnapshot(StrictValue):
    version: Literal[1] = 1
    revision: int = Field(default=1, ge=1)
    state: Literal['running', 'complete', 'partial', 'blocked', 'outcome_unknown']
    attemptId: str
    stageId: str
    capabilities: ResearchCapabilities
    reasons: list[Reason] = Field(default_factory=list, max_length=5)
    sources: list[SourceEvidence] = Field(default_factory=list, max_length=12)
    # Policy identities only; query text and provider references are never durable/public.
    queryVersions: list[str] = Field(default_factory=list, max_length=3)


def availability(enabled: bool, adapter: SearchAdapter | None, policy: str) -> ResearchCapabilities:
    state = ('denied' if policy == 'materials_only' else 'unavailable'
             if not enabled or adapter is None else 'configured' if adapter.egress_authorized else 'denied')
    return ResearchCapabilities(search=state, read=state)


async def adapter_search(adapter: SearchAdapter, query: str, limit: int, timeout: float) -> Sequence[SearchHit]:
    """Provider boundary: unknown provider errors become a recorded failure."""
    try:
        async with asyncio.timeout(timeout):
            hits = await adapter.search(query, limit=limit)
        if len(hits) > limit:
            raise ResearchError('provider_error')
        return [SearchHit.model_validate(hit) for hit in hits]
    except ResearchError:
        raise
    except (TimeoutError, OSError) as error:
        raise ResearchError('network_error') from error
    except Exception as error:
        raise ResearchError('provider_error') from error


async def adapter_read(adapter: SearchAdapter, hit: SearchHit, timeout: float) -> ReadPage:
    try:
        async with asyncio.timeout(timeout):
            page = ReadPage.model_validate(await adapter.read(hit.reference, max_bytes=16000))
        if page.url != hit.url:
            raise ResearchError('access_denied')
        return page
    except ResearchError:
        raise
    except (TimeoutError, OSError) as error:
        raise ResearchError('network_error') from error
    except Exception as error:
        raise ResearchError('provider_error') from error


async def collect_research(
    *, policy: str, enabled: bool, adapter: SearchAdapter | None,
    queries: Sequence[ApprovedPublicQuery], attempt_id: str, stage_id: str,
    timeout_seconds: float = 10, max_queries: int = 3, max_reads: int = 3,
    previous: ResearchSnapshot | None = None,
    save_read: Callable[[ResearchSnapshot], Awaitable[None]] | None = None,
) -> ResearchSnapshot:
    """Bounded calls, no automatic retries or fallback; persist each successful read."""
    capabilities = availability(enabled, adapter, policy)
    reasons: list[Reason] = []
    sources = list(previous.sources) if previous and capabilities.search == 'configured' and queries else []
    versions = [f'{item.key}:{item.version}' for item in queries[:max_queries]]
    revision = previous.revision + 1 if previous else 1

    def snapshot(state: Literal['running', 'complete', 'partial', 'blocked']) -> ResearchSnapshot:
        return ResearchSnapshot(
            revision=revision, state=state, attemptId=attempt_id, stageId=stage_id,
            capabilities=capabilities, reasons=list(dict.fromkeys(reasons)), sources=list(sources),
            queryVersions=versions,
        )

    if capabilities.search != 'configured':
        reasons.append('access_denied' if capabilities.search == 'denied' else 'tool_unavailable')
        return snapshot('blocked')
    if not queries:
        reasons.append('access_denied')  # No application-approved public input: fail closed.
        return snapshot('blocked')
    if previous and previous.queryVersions != versions and (previous.queryVersions or previous.sources):
        # An explicit retry may fill an initially missing catalog, but never
        # reinterpret prior queries or refresh already accepted evidence.
        versions = previous.queryVersions
        reasons.append('access_denied')
        return snapshot('partial' if sources else 'blocked')
    assert adapter is not None
    reads = 0
    seen = {source.url for source in sources}
    for query in queries[:max_queries]:
        try:
            hits = await adapter_search(adapter, query.public_query, max_reads, timeout_seconds)
            for hit in hits:
                # Validate injected adapter returns too, not just its annotation.
                hit = SearchHit.model_validate(hit)
                if hit.url in seen or reads >= max_reads or len(sources) >= 12:
                    continue
                reads += 1
                try:
                    page = await adapter_read(adapter, hit, timeout_seconds)
                    source = SourceEvidence(
                        **page.model_dump(), id='source:' + str(uuid4()),
                        fetchedAt=datetime.now(timezone.utc).isoformat(), attemptId=attempt_id, stageId=stage_id,
                    )
                    sources.append(source)
                    seen.add(source.url)
                    if save_read is not None:
                        await save_read(snapshot('running'))
                except ResearchError as error:
                    reasons.append(error.reason)
        except ResearchError as error:
            reasons.append(error.reason)
    if not sources and not reasons:
        reasons.append('no_relevant_result')
    return snapshot('partial' if sources and reasons else 'complete' if sources else 'blocked')


async def preparation_research(
    database: Database, run_id: str, *, enabled: bool, adapter: SearchAdapter | None,
    queries: Sequence[ApprovedPublicQuery], timeout_seconds: float = 10,
) -> ResearchSnapshot:
    """Claim under root lock, release transaction before egress, durably checkpoint reads.

    Stored on the first link of a ProductRun, shared by answers/retries. A retry
    may retry failed reads; an answer does not repeat research. Frozen successful
    reads never expire implicitly; a new preparation explicitly creates a new set.
    An interrupted same-attempt claim is not silently restarted.
    """
    async with database.session() as session:
        product = await session.scalar(select(ProductRun).join(ProjectRun, ProjectRun.product_run_id == ProductRun.id).where(
            ProjectRun.run_id == run_id,
        ))
        if product is None or product.workflow_input is None:
            raise ValueError('Missing research preparation')
        await session.scalar(select(Project).where(Project.id == product.project_id).with_for_update())
        if session.get_bind().dialect.name == 'sqlite':
            await session.execute(update(Project).where(Project.id == product.project_id).values(updated_at=Project.updated_at))
        root = await session.scalar(select(ProjectRun).where(ProjectRun.product_run_id == product.id).order_by(
            ProjectRun.created_at, ProjectRun.run_id,
        ).limit(1))
        link = await session.get(ProjectRun, run_id)
        saved = root.confirmed_answer or {}
        previous = ResearchSnapshot.model_validate(saved['research']) if saved.get('research') else None
        policy = product.workflow_input['sourcePolicy']
        capabilities = availability(enabled, adapter, policy)
        if previous is not None and (capabilities.search != 'configured' or not queries) and previous.sources:
            blocked = previous.model_copy(update={
                'sources': [], 'state': 'blocked', 'capabilities': capabilities,
                'reasons': ['tool_unavailable' if capabilities.search == 'unavailable' else 'access_denied'],
                'revision': previous.revision + 1,
            })
            root.confirmed_answer = {**saved, 'research': blocked.model_dump()}
            await session.commit()
            return blocked
        if previous is not None:
            if previous.state == 'outcome_unknown':
                return previous
            if previous.state == 'running':
                unknown = previous.model_copy(update={'state': 'outcome_unknown', 'revision': previous.revision + 1})
                root.confirmed_answer = {**saved, 'research': unknown.model_dump()}
                await session.commit()
                return unknown
            if previous.state != 'running' and (not previous.reasons or link.kind != 'retry' or previous.attemptId == run_id):
                return previous
        policy = product.workflow_input['sourcePolicy']
        claim = ResearchSnapshot(
            revision=(previous.revision + 1 if previous else 1), state='running', attemptId=run_id,
            stageId=product.stage_id, capabilities=availability(enabled, adapter, policy),
            sources=list(previous.sources) if previous else [],
            queryVersions=(previous.queryVersions if previous and previous.queryVersions
                           else [f'{item.key}:{item.version}' for item in queries[:3]]),
        )
        root.confirmed_answer = {**saved, 'research': claim.model_dump()}
        root_id, project_id = root.run_id, product.project_id
        await session.commit()

    async def persist(value: ResearchSnapshot) -> None:
        async with database.session() as session:
            await session.scalar(select(Project).where(Project.id == project_id).with_for_update())
            if session.get_bind().dialect.name == 'sqlite':
                await session.execute(update(Project).where(Project.id == project_id).values(updated_at=Project.updated_at))
            root = await session.get(ProjectRun, root_id, populate_existing=True)
            saved = root.confirmed_answer or {}
            current = ResearchSnapshot.model_validate(saved['research'])
            if current.attemptId != run_id or current.state != 'running':
                raise ValueError('Research claim changed')
            root.confirmed_answer = {**saved, 'research': value.model_copy(update={'revision': current.revision + 1}).model_dump()}
            await session.commit()

    result = await collect_research(
        policy=policy, enabled=enabled, adapter=adapter, queries=queries, attempt_id=run_id,
        stage_id=claim.stageId, previous=previous, timeout_seconds=timeout_seconds, save_read=persist,
    )
    await persist(result)
    return result


async def prepare_app_research(app_state: State, run_id: str) -> ResearchSnapshot:
    """Small startup injection seam; there is deliberately no dynamic vendor loader."""
    database = app_state.database
    async with database.session() as session:
        project_id = await session.scalar(select(ProjectRun.project_id).where(ProjectRun.run_id == run_id))
    catalog = getattr(app_state, 'product_research_queries', {})
    return await preparation_research(
        database, run_id, enabled=app_state.settings.product_research_enabled,
        adapter=getattr(app_state, 'product_research_adapter', None), queries=catalog.get(project_id, ()),
        timeout_seconds=app_state.settings.product_research_timeout_seconds,
    )
