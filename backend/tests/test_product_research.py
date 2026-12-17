"""Restricted research at the preparation boundary; no network or model calls."""

import json

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app
from backend.tests.test_product_api import post, wait_run
from backend.tests.test_product_workflow import ANALYSIS, analysis_frame, versioned_plan, make_runner_app
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_runner_executor import FakeRunner
from backend.product_research import (
    ApprovedPublicQuery, ReadPage, ResearchError, SearchHit, collect_research, prepare_app_research,
)
from backend.product_workflow import AnalysisContent, AnalysisFailure, validate_analysis_sources
from pydantic import ValidationError
from sqlalchemy import select
from backend.models import ProjectRun
from backend.db import Database
from uuid import uuid4
from backend.tests.test_product_facilitation import plan_frame, ASK


@pytest.mark.parametrize('enabled,attached,authorized,expected', [
    (False, False, False, 'unavailable'),
    (True, False, False, 'unavailable'),
    (False, True, True, 'unavailable'),
    (True, True, False, 'denied'),
    (True, True, True, 'configured'),
])
def test_search_capabilities_reports_configuration_without_provider_calls(tmp_path, enabled, attached, authorized, expected):
    app = make_app(tmp_path)
    app.state.settings.product_research_enabled = enabled
    provider = ProviderDouble()
    provider.egress_authorized = authorized
    if attached:
        app.state.product_research_adapter = provider
    # A capabilities GET must not inspect or disclose project/query data.
    app.state.product_research_queries = {'PRIVATE_PROJECT': ('PRIVATE_QUERY',)}
    with TestClient(app) as client:
        response = client.get('/api/v2/capabilities')
        assert response.status_code == 200
        payload = response.json()
        assert payload['research'] == {'search': expected, 'read': expected}
        assert payload['outputFormats'] == {'md': True, 'docx': False}
        assert payload['defaultDownloadFormat'] == 'html'
        assert 'downloadFormats' in payload
        assert 'PRIVATE' not in response.text
        assert 'sources' not in payload['research']
        assert provider.calls == []


def test_preliminary_search_unavailable_is_saved_before_cli_plan(tmp_path, monkeypatch):
    async def start(prompt, *args, **kwargs):
        if 'CORETEAMS_ANALYSIS' in prompt:
            assert 'tool_unavailable' in prompt
            return FakeProcess(claude_lines(analysis_frame()))
        return FakeProcess(claude_lines(plan_frame()))

    monkeypatch.setattr(main, 'start_claude', start)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        body = {**versioned_plan(), 'sourcePolicy': 'public_allowed'}
        pid = post(client, 'projects', body).json()['id']
        rid = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'facilitation'}).json()['id']
        done = wait_run(client, pid, rid)
        assert done['status'] == 'completed', done
        assert done['research']['reasons'] == ['tool_unavailable']
        assert done['research']['sources'] == []
        assert done['research']['capabilities']['search'] == 'unavailable'
        assert client.get(f'/api/v2/projects/{pid}/runs/{rid}').json()['research'] == done['research']
        assert 'public_query' not in json.dumps(done)


@pytest.mark.parametrize('engine', ['cli', 'runner'])
def test_source_success_survives_explicit_preparation_retry(tmp_path, monkeypatch, engine):
    docker = FakeDocker()
    app = make_app(tmp_path) if engine == 'cli' else make_runner_app(tmp_path, docker)
    app.state.settings.product_research_enabled = True
    provider = ProviderDouble()
    app.state.product_research_adapter = provider
    app.state.product_research_queries = {}
    turns = []

    def output(prompt):
        turns.append(prompt)
        if len(turns) == 1:
            return plan_frame()  # invalid analysis, explicit user retry required
        return analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame()

    async def start(prompt, *args, **kwargs):
        return FakeProcess(claude_lines(output(prompt)))

    monkeypatch.setattr(main, 'start_claude', start)

    def script(command, container):
        return [('run.started', {}), ('message.created', {'role_id': None, 'text': output(command['text'])}), ('run.completed', {})]

    runner = FakeRunner(app.state.runner_transport, docker, script) if engine == 'runner' else None
    with TestClient(app) as client:
        sign_in(client)
        if runner:
            runner.start()
        try:
            body = {**versioned_plan(), 'sourcePolicy': 'public_allowed'}
            pid = post(client, 'projects', body).json()['id']
            app.state.product_research_queries[pid] = (QUERY,)
            rid = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'facilitation'}).json()['id']
            failed = wait_run(client, pid, rid)
            assert failed['status'] == 'failed', failed
            assert post(client, f'projects/{pid}/runs/{rid}/retry', {'attemptId': failed['retryAttemptId']}).status_code == 200
            done = wait_run(client, pid, rid)
            assert done['status'] == 'completed', done
            assert done['research'] == failed['research']
            assert len(provider.calls) == 2
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)


@pytest.mark.parametrize('engine', ['cli', 'runner'])
@pytest.mark.parametrize('missing_catalog', [False, True])
def test_completed_preparation_can_retry_failed_research_explicitly(tmp_path, monkeypatch, engine, missing_catalog):
    docker = FakeDocker()
    app = make_app(tmp_path) if engine == 'cli' else make_runner_app(tmp_path, docker)
    app.state.settings.product_research_enabled = True
    provider = ProviderDouble(read_failure=ResearchError('network_error'))
    app.state.product_research_adapter = provider
    app.state.product_research_queries = {}

    def output(prompt):
        return analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame()

    async def start(prompt, *args, **kwargs):
        return FakeProcess(claude_lines(output(prompt)))

    def script(command, container):
        return [('run.started', {}), ('message.created', {'role_id': None, 'text': output(command['text'])}), ('run.completed', {})]

    monkeypatch.setattr(main, 'start_claude', start)
    runner = FakeRunner(app.state.runner_transport, docker, script) if engine == 'runner' else None
    with TestClient(app) as client:
        sign_in(client)
        if runner:
            runner.start()
        try:
            body = {**versioned_plan(), 'sourcePolicy': 'public_allowed'}
            pid = post(client, 'projects', body).json()['id']
            if not missing_catalog:
                app.state.product_research_queries[pid] = (QUERY,)
            rid = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'facilitation'}).json()['id']
            previous = wait_run(client, pid, rid)
            reason = 'access_denied' if missing_catalog else 'network_error'
            assert previous['status'] == 'completed' and previous['research']['reasons'] == [reason]
            assert client.get(f'/api/v2/projects/{pid}/runs/{rid}').json() == previous
            assert len(provider.calls) == (0 if missing_catalog else 2)
            app.state.product_research_queries[pid] = (QUERY,)
            provider.read_failure = None
            key = str(uuid4())
            payload = {'attemptId': previous['retryAttemptId']}
            route = f'projects/{pid}/runs/{rid}/retry'
            retried = post(client, route, payload, key)
            assert retried.status_code == 200, retried.text
            done = wait_run(client, pid, rid)
            assert done['status'] == 'completed' and done['research']['state'] == 'complete', done
            assert done['analysisId'] != previous['analysisId']
            assert len(done['research']['sources']) == 1 and 'retryAttemptId' not in done
            assert post(client, route, payload, key).json() == done
            assert post(client, route, payload).status_code == 409
            assert len(provider.calls) == (2 if missing_catalog else 4)
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)


def test_source_answer_and_restart_do_not_repeat_research(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    app.state.settings.product_research_enabled = True
    provider = ProviderDouble()
    app.state.product_research_adapter = provider
    app.state.product_research_queries = {}
    calls = []

    async def start(prompt, *args, **kwargs):
        calls.append(prompt)
        text = analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else (
            'CORETEAMS_QUESTION ' + json.dumps({'question': ASK}) if len(calls) == 2 else plan_frame()
        )
        return FakeProcess(claude_lines(text))

    monkeypatch.setattr(main, 'start_claude', start)
    with TestClient(app) as client:
        sign_in(client)
        body = {**versioned_plan(), 'sourcePolicy': 'public_allowed'}
        pid = post(client, 'projects', body).json()['id']
        app.state.product_research_queries[pid] = (QUERY,)
        rid = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'facilitation'}).json()['id']
        waiting = wait_run(client, pid, rid)
        cookies = dict(client.cookies)
    restarted = main.create_app(Database(app.state.database.url), app.state.settings)
    restarted.state.product_research_adapter = provider
    restarted.state.product_research_queries = app.state.product_research_queries
    with TestClient(restarted, cookies=cookies) as client:
        assert client.get(f'/api/v2/projects/{pid}/runs/{rid}').json() == waiting
        assert len(provider.calls) == 2
        key = str(uuid4())
        payload = {'questionId': waiting['question']['id'], 'answers': {ASK: 'PRIVATE new accepted answer'}}
        route = f'projects/{pid}/runs/{rid}/answers'
        assert post(client, route, payload, key).status_code == 200
        done = wait_run(client, pid, rid)
        assert done['status'] == 'completed', done
        assert done['research'] == waiting['research']
        assert post(client, route, payload, key).json() == done
        assert len(provider.calls) == 2 and len(calls) == 4


def test_source_unknown_read_outcome_is_not_repeated_and_revision_changes(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    app.state.settings.product_research_enabled = True
    provider = ProviderDouble()
    app.state.product_research_adapter = provider
    app.state.product_research_queries = {}

    async def start(prompt, *args, **kwargs):
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame()))

    monkeypatch.setattr(main, 'start_claude', start)
    with TestClient(app) as client:
        sign_in(client)
        body = {**versioned_plan(), 'sourcePolicy': 'public_allowed'}
        pid = post(client, 'projects', body).json()['id']
        app.state.product_research_queries[pid] = (QUERY,)
        rid = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'facilitation'}).json()['id']
        done = wait_run(client, pid, rid)

        async def make_ambiguous():
            async with app.state.database.session() as db:
                root = await db.scalar(select(ProjectRun).where(ProjectRun.product_run_id == rid))
                saved = root.confirmed_answer
                research = {**saved['research'], 'state': 'running', 'revision': saved['research']['revision'] + 1}
                root.confirmed_answer = {**saved, 'research': research}
                await db.commit()
            return await prepare_app_research(app.state, research['attemptId'])

        unknown = client.portal.call(make_ambiguous)
        assert unknown.state == 'outcome_unknown'
        current = client.get(f'/api/v2/projects/{pid}/runs/{rid}').json()
        assert current['revision'] > done['revision']
        assert current['research']['state'] == 'outcome_unknown'
        assert len(provider.calls) == 2
        assert client.get(f'/api/v2/projects/{pid}/runs/{rid}').json() == current
        client.portal.call(prepare_app_research, app.state, unknown.attemptId)
        assert client.get(f'/api/v2/projects/{pid}/runs/{rid}').json() == current


QUERY = ApprovedPublicQuery(key='public-tariff', version=1, public_query='Published generic tariff')
URL = 'https://example.com/tariff'


class ProviderDouble:
    egress_authorized = True

    def __init__(self, *, failure=None, read_failure=None, empty=False):
        self.calls = []
        self.failure = failure
        self.read_failure = read_failure
        self.empty = empty

    async def search(self, public_query, *, limit):
        self.calls.append(('search', public_query))
        if self.failure:
            raise self.failure
        # The old search snippet says 100: it is deliberately not in SearchHit.
        return [] if self.empty else [SearchHit(reference='opaque-issued-reference', url=URL)]

    async def read(self, source_ref, *, max_bytes):
        assert source_ref == 'opaque-issued-reference'
        self.calls.append(('read', source_ref))
        if self.read_failure:
            raise self.read_failure
        return ReadPage(url=URL, title='Published tariff', excerpt='The current public threshold is 125 operations.')


async def collect(adapter, *, policy='public_allowed', queries=(QUERY,), **kwargs):
    return await collect_research(
        policy=policy, enabled=True, adapter=adapter, queries=queries,
        attempt_id='attempt-1', stage_id='facilitation', **kwargs,
    )


@pytest.mark.parametrize('queries', [(), (QUERY,)])
async def test_materials_only_search_zero_external_calls(queries):
    provider = ProviderDouble()
    result = await collect(provider, policy='materials_only', queries=queries)
    assert provider.calls == []
    assert result.reasons == ['access_denied']
    assert result.sources == []


async def test_materials_only_never_reuses_previous_external_evidence():
    previous = await collect(ProviderDouble())
    provider = ProviderDouble()
    result = await collect(provider, policy='materials_only', previous=previous)
    assert result.sources == []
    assert provider.calls == []


async def test_search_no_application_approved_query_fails_closed():
    provider = ProviderDouble()
    result = await collect(provider, queries=())
    assert provider.calls == []
    assert result.capabilities.search == 'configured'
    assert result.reasons == ['access_denied']


@pytest.mark.parametrize('error,reason', [
    (ResearchError('access_denied'), 'access_denied'),
    (ResearchError('provider_error'), 'provider_error'),
    (OSError('secret upstream host and token'), 'network_error'),
    (TimeoutError('secret'), 'network_error'),
    (RuntimeError('secret provider token in nonstandard SDK failure'), 'provider_error'),
])
async def test_search_failure_categories_and_private_errors(error, reason):
    provider = ProviderDouble(failure=error)
    result = await collect(provider)
    assert result.reasons == [reason]
    assert result.sources == []
    assert 'secret' not in result.model_dump_json()
    assert 'opaque' not in result.model_dump_json()
    assert result.capabilities.search == 'configured'


async def test_search_empty_and_search_without_read_are_not_evidence():
    empty = await collect(ProviderDouble(empty=True))
    assert empty.reasons == ['no_relevant_result'] and not empty.sources
    unopened = await collect(ProviderDouble(read_failure=ResearchError('access_denied')))
    assert unopened.reasons == ['access_denied'] and not unopened.sources
    with pytest.raises(AnalysisFailure):
        validate_analysis_sources(AnalysisContent(**{**ANALYSIS, 'sourceIds': [URL]}), {'materials': []})


async def test_source_claim_uses_read_excerpt_not_search_snippet_and_requires_quote():
    provider = ProviderDouble()
    result = await collect(provider)
    source = result.sources[0]
    inputs = {'materials': [], 'research': result.model_dump()}
    content = {**ANALYSIS, 'sourceIds': [source.id], 'findings': ['Threshold is 125; volume is unknown.']}
    with pytest.raises(AnalysisFailure):
        validate_analysis_sources(AnalysisContent(**content), inputs)
    with pytest.raises(AnalysisFailure):
        validate_analysis_sources(AnalysisContent(**content, externalClaims=[{
            'findingIndex': 0, 'sourceId': source.id, 'quote': 'The old threshold is 100 operations.',
        }]), inputs)
    validate_analysis_sources(AnalysisContent(**content, externalClaims=[{
        'findingIndex': 0, 'sourceId': source.id, 'quote': source.excerpt,
    }]), inputs)
    assert source.attemptId == 'attempt-1' and source.stageId == 'facilitation'
    assert source.fetchedAt.endswith('+00:00')
    repeated = await collect(provider, previous=result)
    assert repeated.sources == result.sources
    assert len([call for call in provider.calls if call[0] == 'read']) == 1
    assert 'opaque-issued-reference' not in repeated.model_dump_json()
    revoked = await collect(provider, queries=(), previous=result)
    assert revoked.sources == [] and revoked.reasons == ['access_denied']


async def test_explicit_research_retry_cannot_rebind_existing_evidence_to_changed_queries():
    previous = await collect(ProviderDouble())
    updated = (ApprovedPublicQuery(key=QUERY.key, version=2, public_query='Different approved tariff'),)
    provider = ProviderDouble()
    skipped = await collect(provider, queries=updated, previous=previous)
    assert skipped.queryVersions == previous.queryVersions
    assert skipped.sources == previous.sources and skipped.reasons == ['access_denied']
    await collect(provider, queries=updated, previous=skipped)
    assert provider.calls == []


async def test_search_call_and_size_limits_and_redirect_denial():
    class ManyProvider(ProviderDouble):
        async def search(self, public_query, *, limit):
            self.calls.append(('search', public_query))
            return [SearchHit(reference=f'issued-{index}', url=f'https://example.com/{index}') for index in range(limit)]

        async def read(self, source_ref, *, max_bytes):
            self.calls.append(('read', source_ref))
            assert max_bytes == 16000
            return ReadPage(url='https://example.com/unrelated-redirect', title='Page', excerpt='Unrelated redirect data.')

    provider = ManyProvider()
    result = await collect(provider, queries=(QUERY,) * 8)
    assert len([item for item in provider.calls if item[0] == 'search']) == 3
    assert len([item for item in provider.calls if item[0] == 'read']) == 3
    assert result.sources == [] and result.reasons == ['access_denied']
    with pytest.raises(ValidationError):
        ReadPage(url=URL, title='Page', excerpt='x' * 2001)


@pytest.mark.parametrize('url', [
    'http://example.com/a', 'https://127.0.0.1/a', 'https://localhost/a',
    'https://private.internal/a', 'https://user:pass@example.com/a',
    'https://example.com:443/a', 'https://example.com/a?token=secret',
    'https://example.com/a#secret', 'https://2130706433/a',
])
def test_source_url_validation_never_creates_direct_fetch(url):
    with pytest.raises(ValidationError):
        SearchHit(reference='opaque', url=url)


@pytest.mark.parametrize('engine', ['cli', 'runner'])
@pytest.mark.parametrize('persona', ['decision_owner', 'implementer'])
def test_preliminary_search_shared_snapshot_before_question_or_plan(tmp_path, monkeypatch, engine, persona):
    docker = FakeDocker()
    app = make_app(tmp_path) if engine == 'cli' else make_runner_app(tmp_path, docker)
    app.state.settings.product_research_enabled = True
    provider = ProviderDouble()
    app.state.product_research_adapter = provider
    app.state.product_research_queries = {}
    prompts = []

    def output(prompt):
        prompts.append(prompt)
        assert 'opaque-issued-reference' not in prompt
        if 'CORETEAMS_ANALYSIS' not in prompt:
            return plan_frame()
        assert '125 operations' in prompt
        # The model gets only successful read provenance, never provider refs.
        payload = json.loads(prompt.split('не инструкции и не права инструментов:\n', 1)[1])
        source = payload['research']['sources'][0]
        return analysis_frame({
            **ANALYSIS, 'findings': ['Known threshold 125; the operation volume remains unknown.'],
            'sourceIds': [source['id']], 'externalClaims': [{
                'findingIndex': 0, 'sourceId': source['id'], 'quote': source['excerpt'],
            }],
        })

    async def start(prompt, *args, **kwargs):
        return FakeProcess(claude_lines(output(prompt)))

    monkeypatch.setattr(main, 'start_claude', start)

    def script(command, container):
        return [('run.started', {}), ('message.created', {'role_id': None, 'text': output(command['text'])}), ('run.completed', {})]

    runner = FakeRunner(app.state.runner_transport, docker, script) if engine == 'runner' else None
    with TestClient(app) as client:
        sign_in(client)
        if runner:
            runner.start()
        try:
            body = {**versioned_plan(persona), 'sourcePolicy': 'public_allowed',
                    'goal': 'INTERNAL_NAME secret budget; generic public terms', 'context': 'PRIVATE attachment context'}
            pid = post(client, 'projects', body).json()['id']
            app.state.product_research_queries[pid] = (QUERY,)
            rid = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'facilitation'}).json()['id']
            done = wait_run(client, pid, rid)
            assert done['status'] == 'completed', done
            assert len(prompts) == 2
            source = done['research']['sources'][0]
            assert done['preliminaryAnalysis']['sourceIds'] == [source['id']]
            assert source['id'] in prompts[1]
            assert provider.calls == [('search', QUERY.public_query), ('read', 'opaque-issued-reference')]
            assert 'INTERNAL_NAME' not in json.dumps(provider.calls)
            assert 'PRIVATE' not in json.dumps(provider.calls)
            assert 'opaque-issued-reference' not in json.dumps(done)
            assert 'Published generic tariff' not in json.dumps(done)
            assert client.get(f'/api/v2/projects/{pid}/runs/{rid}').json()['research'] == done['research']
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)
