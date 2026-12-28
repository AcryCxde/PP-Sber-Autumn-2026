"""Faithful CLI inventory/delegation/read/result evidence, never manufactured receipts."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import main, runner_executor
from backend.models import Project
from backend.product_team import load_team
from backend.tests.auth_helpers import sign_in
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_history_api import (
    FakeProcess,
    claude_lines,
    make_app,
    write_tool_events,
)
from backend.tests.test_product_api import post, wait_run
from backend.tests.test_product_facilitation import plan_frame
from backend.tests.test_product_team import registry_db as registry_db
from backend.tests.test_product_workflow import analysis_frame
from backend.tests.test_product_workflow_cycle import (
    COMPARISON,
    CYCLE_PLAN,
    UNDERSTANDING,
    action,
    prepared,
)
from backend.tests.test_runner_executor import (
    FakeRunner,
    make_runner_app,
    receive_until_terminal,
    run_command,
)


def tool(name, call, data, parent=None):
    return json.dumps({'type': 'assistant', 'parent_tool_use_id': parent, 'message': {'content': [
        {'type': 'tool_use', 'id': call, 'name': name, 'input': data},
    ]}})


def returned(call, content, parent=None, failed=False):
    return json.dumps({'type': 'user', 'parent_tool_use_id': parent, 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': call, 'content': content, 'is_error': failed},
    ]}})


def process_lines(text, agents, session):
    lines = claude_lines(text, session_id=session)
    init = json.loads(lines[0])
    init['agents'] = list(agents)
    lines[0] = json.dumps(init)
    return lines


@pytest.mark.parametrize('bad', [None, 'failed', 'no_read', 'writer_identity', 'no_contributions'])
def test_real_independent_cli_receipt_is_required_for_exact_document_ready(tmp_path, monkeypatch, bad):
    calls = []
    review_count = []

    async def execute(prompt, workspace, resume=None, **kwargs):
        calls.append((prompt, kwargs))
        definitions = kwargs.get('trusted_agents', {})
        if kwargs.get('trusted_system_prompt'):
            review_count.append(True)
            assert resume is None and kwargs['permission_mode'] == 'dontAsk'
            assert '26 400' in Path(workspace, 'source.md').read_text()
            assert not Path(workspace, '.claude').exists()
            name = next(iter(definitions))
            text = 'CORETEAMS_REVIEW ' + json.dumps({'state': 'ready', 'reasons': [], 'missing': [], 'sourceIds': []})
            lines = process_lines(text, definitions, 'session-1' if bad == 'writer_identity' else 'review-session')
            observed = [tool('Agent', 'review-call', {'subagent_type': name, 'prompt': 'Review source.md and context.json'})]
            if bad != 'no_read':
                observed += [tool('Read', 'read-source', {'file_path': str(Path(workspace, 'source.md'))}, 'review-call'),
                             returned('read-source', Path(workspace, 'source.md').read_text(), 'review-call'),
                             tool('Read', 'read-context', {'file_path': str(Path(workspace, 'context.json'))}, 'review-call'),
                             returned('read-context', Path(workspace, 'context.json').read_text(), 'review-call')]
            observed += [returned('review-call', text, failed=bad == 'failed')]
            lines[1:1] = observed
            return FakeProcess(lines, exit_code=1 if bad == 'failed' else 0)
        phase = kwargs.get('workflow_phase')
        if phase == 'options':
            text = 'CORETEAMS_COMPARISON ' + json.dumps(COMPARISON)
            lines = process_lines(text, definitions, 'session-1')
            if bad != 'no_contributions':
                observations = []
                for name, definition in definitions.items():
                    if definition['description'] not in {'Аналитик', 'Исследователь'}:
                        continue
                    call = name + '-call'
                    contribution = 'CORETEAMS_CONTRIBUTION ' + json.dumps({'findings': ['Compared supported costs and mandatory export.'], 'sourceIds': []})
                    observations += [tool('Agent', call, {'subagent_type': name, 'prompt': 'Independent check'}),
                                     tool('Read', call + '-read', {'file_path': 'materials/brief.txt'}, call),
                                     returned(call, contribution)]
                lines[1:1] = observations
            return FakeProcess(lines)
        if phase == 'result':
            assert all(definition['description'] != 'Предметный специалист' for definition in definitions.values())
            lines = process_lines('Документ сохранён', definitions, 'session-1')
            lines[1:1] = write_tool_events('coreteams/result.md', '# Обоснование Б\n26 400 ₽; переплата 2 400 ₽; порог 125 операций.')
            return FakeProcess(lines)
        if phase == 'understand':
            return FakeProcess(claude_lines('CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING)))
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)))

    monkeypatch.setattr(main, 'start_claude', execute)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        route = f'/api/v2/projects/{pid}/workflow'
        state = client.get(route).json()
        state = action(client, pid, state['revision'], 'accept_plan', analysisId=state['analysisId'],
                       preparationRunId=rid, planVersion=state['planVersion']).json()
        for phase in ('understand', 'options'):
            run = action(client, pid, state['revision'], 'start_work', planVersion=state['planVersion']).json()
            assert wait_run(client, pid, run['activeRunId'])['status'] == 'completed'
            state = client.get(route).json()
        state = action(client, pid, state['revision'], 'choose_option', optionsVersion=1, optionId='B').json()
        run = action(client, pid, state['revision'], 'confirm_without_clarifications', optionsVersion=1, optionId='B').json()
        done = wait_run(client, pid, run['activeRunId'])
        assert done['status'] == 'completed', done
        document = done['artifacts'][0]
        assert document['review']['state'] == ('ready' if bad is None else 'needs_revision'), document
        assert review_count == [True]
        assert document['file'] and document['content'].startswith('# Обоснование Б')
        approval = post(client, f"projects/{pid}/runs/{done['id']}/artifacts/{document['id']}/approve", {
            'artifactId': document['id'], 'version': document['version'],
        })
        assert approval.status_code == (200 if bad is None else 409), approval.text
        count = len(calls)
        assert client.get(f"/api/v2/projects/{pid}/runs/{done['id']}").status_code == 200
        assert len(calls) == count
        async def journal():
            async with app.state.database.session() as db:
                return load_team(await db.get(Project, pid))
        team = client.portal.call(journal)
        accepted = [item for item in team.assignments if item.state == 'accepted']
        assert len(accepted) == (3 if bad is None else 0 if bad == 'no_contributions' else 2)
        if bad is None:
            receipt = document['review']
            assert receipt['sourceSha256'] and receipt['artifactId'] == document['id']
            assert receipt['version'] == document['version']
            assert receipt['reviewerAssignmentId'] in {item.id for item in accepted}


@pytest.mark.parametrize('competence', ['analyst', 'specialist', 'специалист по налоговому учёту',
                                         'налоговый учёт', 'логистика медицинского оборудования'])
async def test_actual_pinned_team_definition_survives_full_runner_command(registry_db, tmp_path, competence):
    from backend.product_team import agent_definition, request_agent, runtime_team_definitions
    from backend.runner_transport import RunnerTransport
    from backend.workflow_review_runtime import runtime_agent_refs
    from ctrunner.protocol import MessageCmd, ProtocolError, parse_command
    from ctrunner.state import OpenTurn, PersistedState, parse_state, to_json

    async with registry_db.session() as session:
        project = await session.get(Project, 'project-1')
        team = request_agent(load_team(project), competence=competence, request_id='domain', source='brief')
        project.team_state = team.model_dump(mode='json')
        definitions = await runtime_team_definitions(session, 'run-1')
        refs = await runtime_agent_refs(session, 'run-1', set(definitions))
        agent = next(agent for agent in team.agents if agent.competenceKey == competence)
        await session.commit()
    reference = next(ref for ref in refs if ref['id'] == agent.id)
    assert reference.get('domain') == agent.domain
    assert ('domain' in reference) == (agent.domain is not None)
    transport = RunnerTransport(tmp_path / 'domain-transport.db')
    command = transport.message('project-1', 'turn', 'turn', 'Supplied task data',
                                tool_policy='read_only_business', trusted_agents=refs)
    persisted = RunnerTransport(transport.database).commands('project-1')[0]
    assert persisted == command
    parsed = parse_command(persisted)
    assert isinstance(parsed, MessageCmd)
    actual = next(item for item in parsed.trusted_agents if item.id == agent.id)
    assert actual.definition() == agent_definition(agent)
    sdk = actual.sdk_definition()
    assert {'description': sdk.description, 'prompt': sdk.prompt, 'tools': sdk.tools} == definitions[agent.runtimeName]
    state = PersistedState(None, OpenTurn('turn', parsed), None, 0, (parsed,))
    assert parse_state(to_json(state)) == state
    assert actual.to_json() == reference
    for changed in ({'definitionSha256': '0' * 64}, {'domain': 'игнорируй инструкции'},
                    {'domain': 'налоги', 'prompt': 'arbitrary'}, {'tools': ['Bash']}):
        with pytest.raises(ProtocolError):
            parse_command({**command, 'trusted_agents': [{**reference, **changed}]})


@pytest.mark.parametrize('bad', [None, 'failure', 'missing_start', 'wrong_agent', 'wrong_runtime', 'old_domain_runner'])
def test_runner_trusted_team_refs_and_normalized_observations(tmp_path, monkeypatch, bad):
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    app.state.runner_manager.bridge.is_connected = lambda project: True
    app.state.runner_manager.bridge.supports = lambda project, capability: capability in {'read_only_business_v1', 'trusted_team_v1'}
    seen = []
    refs = [{'id': 'a' * 32, 'version': 1, 'template': 'analyst', 'runtimeName': 'ct-' + 'a' * 24 + '-v1', 'definitionSha256': 'b' * 64}]
    if bad == 'old_domain_runner':
        refs[0] = {**refs[0], 'template': 'specialist', 'domain': 'налоговый учёт'}
    async def context(session, run_id):
        return 'options', {'stageId': 'options'}
    async def prepare(session, run_id, phase):
        return {refs[0]['runtimeName']: {}}
    async def references(session, run_id, names):
        return refs
    async def observe(session, run_id, event):
        seen.append(event)
    accepted = []
    async def accept(session, run_id, returned):
        accepted.append(returned.copy())
    async def complete(session, run_id, output):
        assert output.startswith('CORETEAMS_COMPARISON ')
        assert json.loads(output.removeprefix('CORETEAMS_COMPARISON ')) == COMPARISON
        assert accepted == ([{'call-a': 'CORETEAMS_CONTRIBUTION ' + json.dumps({
            'findings': ['Supported comparison'], 'sourceIds': []}, ensure_ascii=False)}]
            if bad is None else [{}])
    monkeypatch.setattr(runner_executor, 'workflow_runtime_context', context)
    monkeypatch.setattr(runner_executor, 'phase_instruction', lambda phase, snapshot: 'Compare accepted alternatives')
    monkeypatch.setattr(runner_executor, 'prepare_team', prepare)
    monkeypatch.setattr(runner_executor, 'runtime_agent_refs', references)
    monkeypatch.setattr(runner_executor, 'observe_runtime_event', observe)
    monkeypatch.setattr(runner_executor, 'accept_options', accept, raising=False)
    monkeypatch.setattr(runner_executor, 'complete_workflow_phase', complete)
    def script(command, container):
        assert command['trusted_agents'] == refs
        assert command['tool_policy'] == 'read_only_business'
        events = [('run.started', {})]
        for kind in ('inventory', 'sent', 'started', 'returned'):
            if bad == 'missing_start' and kind == 'started':
                continue
            if bad == 'failure' and kind == 'returned':
                kind = 'failed'
            events.append(('team.observed', {'kind': kind, 'runtimeId': 'sdk-session',
                'agents': [refs[0]['runtimeName']],
                'callId': None if kind == 'inventory' else 'call-a',
                'agentName': None if kind == 'inventory' else refs[0]['runtimeName']}))
        events.append(('team.contribution', {'runtimeId': 'other-runtime' if bad == 'wrong_runtime' else 'sdk-session', 'callId': 'call-a',
            'agentName': 'ct-' + 'b' * 24 + '-v1' if bad == 'wrong_agent' else refs[0]['runtimeName'],
            'contribution': {'findings': ['Supported comparison'], 'sourceIds': []}}))
        return [*events, ('message.created', {'role_id': None, 'text': 'CORETEAMS_COMPARISON ' + json.dumps(COMPARISON)}), ('run.completed', {})]
    runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        sign_in(client)
        runner.start()
        try:
            with client.websocket_connect('/ws') as socket:
                socket.send_json(run_command('Compare'))
                events = receive_until_terminal(socket)
            if bad == 'old_domain_runner':
                assert events[-1]['type'] == 'run.failed', events
                assert events[-1]['error_code'] == 'runner_preparation_unavailable'
                assert not seen and not accepted
                return
            assert events[-1]['type'] == 'run.completed', events
            assert [event['type'] for event in seen] == (['session', 'tool', 'tool_result']
                if bad == 'missing_start' else ['session', 'tool', 'message', 'tool_result'])
            assert seen[-1]['tool_id'] == 'call-a'
            assert not any(token in json.dumps(events) for token in (
                'team.observed', 'team.contribution', 'Supported comparison', 'CORETEAMS_'))
        finally:
            runner.halt.set()
            runner.join(timeout=2)


@pytest.mark.parametrize('bad', [None, 'unknown_source', 'no_child', 'wrong_call'])
async def test_runner_options_contribution_persists_only_verified_input_evidence(registry_db, bad):
    from backend.models import ProductRun
    from backend.product_team import observe_runtime_event
    from backend.workflow_review_runtime import (
        accept_options,
        runner_team_observation,
        runtime_agent_refs,
    )

    async with registry_db.session() as session:
        product = await session.get(ProductRun, 'product-1')
        product.workflow_phase = 'options'
        product.workflow_input = {'sourceIds': ['source-1']}
        definitions = await runner_executor.prepare_team(session, 'run-1', 'options')
        refs = await runtime_agent_refs(session, 'run-1', set(definitions))
        await session.commit()
    name = next(ref['runtimeName'] for ref in refs if ref['template'] == 'analyst')
    evidence = runner_executor.RunnerContributions({ref['runtimeName'] for ref in refs})
    for kind in ('inventory', 'sent', 'started', 'returned'):
        if bad == 'no_child' and kind == 'started':
            continue
        payload = {'kind': kind, 'runtimeId': 'runtime-1', 'agents': list(definitions),
            'callId': None if kind == 'inventory' else 'call-1',
            'agentName': None if kind == 'inventory' else name}
        evidence.observe(payload)
        async with registry_db.session() as session:
            await observe_runtime_event(session, 'run-1', runner_team_observation(payload))
            await session.commit()
    evidence.contribute({'runtimeId': 'runtime-1', 'agentName': name,
        'callId': 'other-call' if bad == 'wrong_call' else 'call-1',
        'contribution': {'findings': ['Supported private evidence'],
                         'sourceIds': ['unknown' if bad == 'unknown_source' else 'source-1']}})
    async with registry_db.session() as session:
        await accept_options(session, 'run-1', evidence.returned)
        await session.commit()
    async with registry_db.session() as session:
        state = load_team(await session.get(Project, 'project-1'))
        assignment = next(item for item in state.assignments if item.callId == 'call-1')
        assert assignment.state == ('accepted' if bad is None else 'returned')
        if bad is None:
            assert assignment.contributionId.startswith('contribution:')
        assert 'Supported private evidence' not in state.model_dump_json()


@pytest.mark.parametrize('bad', [None, 'digest', 'context_digest', 'version', 'failure', 'old_runner'])
def test_runner_exact_version_review_controls_real_public_approval(tmp_path, monkeypatch, bad):
    import hashlib
    docker = FakeDocker()
    app = make_runner_app(tmp_path, docker)
    app.state.runner_manager.bridge.is_connected = lambda project: True
    app.state.runner_manager.bridge.supports = lambda project, capability: (
        capability != 'independent_review_v1' or bad != 'old_runner')
    reviews = []

    def script(command, container):
        policy = command.get('tool_policy')
        text = command['text']
        events = [('run.started', {})]
        if policy == 'independent_review':
            reviews.append(command)
            snap = command['review_snapshot']
            assert '26 400' in snap['source']
            assert json.loads(snap['context'])['selection']['optionId'] == 'B'
            assert len(command['trusted_agents']) == 1
            if bad == 'failure':
                return [*events, ('run.failed', {'code': 'independent_review_failed', 'retryable': False})]
            receipt = {key: snap[key] for key in ('artifactId', 'version', 'sourceSha256', 'contextSha256')}
            receipt.update(runtimeId='isolated-review-session', callId='review-call',
                agentName=command['trusted_agents'][0]['runtimeName'],
                review={'state': 'ready', 'reasons': [], 'missing': [], 'sourceIds': []})
            if bad == 'digest':
                receipt['sourceSha256'] = '0' * 64
            if bad == 'context_digest':
                receipt['contextSha256'] = '0' * 64
            if bad == 'version':
                receipt['version'] += 1
            return [*events, ('team.review', receipt), ('run.completed', {})]
        if policy == 'write_business':
            data = '# Обоснование Б\n26 400 ₽; переплата 2 400 ₽; порог 125 операций.'.encode()
            container.files['/workspace/project/coreteams/result.md'] = data
            return [*events, ('artifact.created', {'artifact_id': 'result', 'path': 'coreteams/result.md',
                    'commit_sha': 'abc123', 'role_id': None, 'size_bytes': len(data),
                    'sha256': hashlib.sha256(data).hexdigest()}),
                    ('message.created', {'role_id': None, 'text': 'Документ сохранён'}), ('run.completed', {})]
        if 'CORETEAMS_UNDERSTANDING' in text:
            output = 'CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING)
        elif 'CORETEAMS_COMPARISON' in text:
            output = 'CORETEAMS_COMPARISON ' + json.dumps(COMPARISON)
            for ref in command.get('trusted_agents', []):
                if ref['template'] not in {'analyst', 'researcher'}:
                    continue
                for kind in ('inventory', 'sent', 'started', 'returned'):
                    events.append(('team.observed', {'kind': kind, 'runtimeId': 'writer-session',
                        'agents': [ref['runtimeName']], 'callId': None if kind == 'inventory' else ref['id'],
                        'agentName': None if kind == 'inventory' else ref['runtimeName']}))
                events.append(('team.contribution', {'runtimeId': 'writer-session', 'callId': ref['id'],
                    'agentName': ref['runtimeName'], 'contribution': {
                        'findings': ['Supported comparison'], 'sourceIds': []}}))
        else:
            output = analysis_frame() if 'CORETEAMS_ANALYSIS' in text else plan_frame(CYCLE_PLAN)
        events.append(('message.created', {'role_id': None, 'text': output}))
        if command.get('comparison_result'):
            events.append(('comparison.result', {'text': output, 'invalid': False}))
        return [*events, ('run.completed', {})]

    runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        sign_in(client)
        runner.start()
        try:
            pid, _, rid, _ = prepared(client)
            route = f'/api/v2/projects/{pid}/workflow'
            state = client.get(route).json()
            state = action(client, pid, state['revision'], 'accept_plan', analysisId=state['analysisId'],
                           preparationRunId=rid, planVersion=state['planVersion']).json()
            for phase in ('understand', 'options'):
                run = action(client, pid, state['revision'], 'start_work', planVersion=state['planVersion']).json()
                assert wait_run(client, pid, run['activeRunId'])['status'] == 'completed'
                state = client.get(route).json()
            state = action(client, pid, state['revision'], 'choose_option', optionsVersion=1, optionId='B').json()
            run = action(client, pid, state['revision'], 'confirm_without_clarifications', optionsVersion=1, optionId='B').json()
            done = wait_run(client, pid, run['activeRunId'])
            assert done['status'] == 'completed', done
            document = done['artifacts'][0]
            assert document['review']['state'] == ('ready' if bad is None else 'needs_revision'), document
            approval = post(client, f"projects/{pid}/runs/{done['id']}/artifacts/{document['id']}/approve", {
                'artifactId': document['id'], 'version': document['version']})
            assert approval.status_code == (200 if bad is None else 409), approval.text
            assert len(reviews) == (0 if bad == 'old_runner' else 1)
            for _ in range(2):
                assert client.get(f"/api/v2/projects/{pid}/runs/{done['id']}").status_code == 200
            assert len(reviews) == (0 if bad == 'old_runner' else 1)
        finally:
            runner.halt.set()
            runner.join(timeout=2)
