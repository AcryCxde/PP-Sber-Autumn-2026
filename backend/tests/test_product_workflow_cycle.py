"""Versioned workflow actions, phase gates and immutable decision provenance."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import main
from backend.models import ProductRun, Project
from backend.product import request_hash
from backend.tests.auth_helpers import sign_in
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app, write_tool_events
from backend.tests.test_product_api import post, wait_run
from backend.tests.test_product_facilitation import PLAN, plan_frame
from backend.tests.test_product_workflow import ANALYSIS, analysis_frame, begin_versioned, versioned_plan


CYCLE_PLAN = {**PLAN, 'stages': [
    *[{**stage, 'purpose': stage['id']} for stage in PLAN['stages']],
    {'id': 'result', 'purpose': 'result', 'title': 'Результат', 'goal': 'Применимый документ'},
]}


def prepared(client):
    pid, body, rid = begin_versioned(client, versioned_plan(stages=CYCLE_PLAN['stages']))
    done = wait_run(client, pid, rid)
    assert done['status'] == 'completed', done
    return pid, body, rid, done


def action(client, pid, revision, kind, key=None, **fields):
    return post(client, f'projects/{pid}/workflow/actions', {
        'type': kind, 'expectedRevision': revision, **fields,
    }, key)


def test_plan_acceptance_is_independent_of_start_and_replay(tmp_path, monkeypatch):
    calls = []
    async def execute(prompt, *args, **kwargs):
        calls.append(prompt)
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)))
    monkeypatch.setattr(main, 'start_claude', execute)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        pid, body, rid, done = prepared(client)
        state = client.get(f'/api/v2/projects/{pid}/workflow')
        assert state.status_code == 200, state.text
        state = state.json()
        assert state['nextAction'] == 'accept_plan'
        key = str(uuid4())
        fields = dict(analysisId=done['preliminaryAnalysis']['id'], preparationRunId=rid,
                      planVersion=request_hash(done['facilitatorPlan']))
        accepted = action(client, pid, state['revision'], 'accept_plan', key, **fields)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()['phase'] == 'plan_accepted'
        assert accepted.json()['activeRunId'] is None
        assert len(calls) == 2
        assert action(client, pid, state['revision'], 'accept_plan', key, **fields).json() == accepted.json()
        assert action(client, pid, state['revision'], 'accept_plan', **fields).status_code == 409
        assert action(client, pid, state['revision'], 'accept_plan', key, **{**fields, 'analysisId': 'other'}).json()['code'] == 'idempotency_conflict'
        direct = post(client, f'projects/{pid}/runs', {**body, 'stageId': 'understand', 'facilitationRunId': rid})
        assert direct.status_code == 409 and direct.json()['code'] == 'workflow_action_required'
        assert client.get(f'/api/v2/projects/{pid}/workflow').json() == accepted.json()
        async def count():
            async with app.state.database.session() as db:
                return list(await db.scalars(select(ProductRun.id).where(ProductRun.project_id == pid)))
        assert client.portal.call(count) == [rid]


@pytest.mark.parametrize('policy,required', [('public_allowed', True), ('materials_only', False)])
def test_accepted_plan_preserves_requirement_to_verify_public_research(tmp_path, monkeypatch, policy, required):
    async def execute(prompt, *args, **kwargs):
        output = analysis_frame({**ANALYSIS, 'requiresPublicResearch': True}) if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)
        return FakeProcess(claude_lines(output))

    monkeypatch.setattr(main, 'start_claude', execute)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        sign_in(client)
        body = {**versioned_plan(stages=CYCLE_PLAN['stages']), 'sourcePolicy': policy}
        pid, _, rid = begin_versioned(client, body)
        done = wait_run(client, pid, rid)
        assert done['status'] == 'completed', done
        state = client.get(f'/api/v2/projects/{pid}/workflow').json()
        accepted = action(client, pid, 0, 'accept_plan', analysisId=state['analysisId'],
                          preparationRunId=rid, planVersion=state['planVersion'])
        assert accepted.status_code == 200, accepted.text

        async def requirement():
            async with app.state.database.session() as db:
                project = await db.get(Project, pid)
                return project.product['acceptedPreparation']['requiresPublicResearch']

        assert client.portal.call(requirement) is required


def test_workflow_ownership_and_strict_actions(tmp_path, monkeypatch):
    async def execute(prompt, *args, **kwargs):
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)))
    monkeypatch.setattr(main, 'start_claude', execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, _, _ = prepared(client)
        invalid = action(client, pid, 0, 'start_work', planVersion='bad', invented=True)
        assert invalid.status_code == 422, invalid.text
        assert client.get('/api/v2/projects/missing/workflow').status_code == 404
        assert action(client, 'missing', 0, 'choose_option', optionsVersion=1, optionId='B').status_code == 404


UNDERSTANDING = {'findings': ['При 100 операциях А 24 000 ₽, Б 26 400 ₽. Порог 125 операций.'],
                 'assumptions': [], 'unknowns': [], 'sourceIds': []}
COMPARISON = {
    'criteria': ['Полная годовая стоимость', 'Обязательная выгрузка'],
    'options': [
        {'id': 'A', 'title': 'А', 'summary': '24 000 ₽ в год', 'eligible': True, 'reason': 'Есть выгрузка', 'tradeoffs': []},
        {'id': 'B', 'title': 'Б', 'summary': '26 400 ₽ в год', 'eligible': True, 'reason': 'Есть выгрузка', 'tradeoffs': ['Переплата 2 400 ₽ при 100 операциях']},
        {'id': 'C', 'title': 'В', 'summary': '19 000 ₽ в год', 'eligible': False, 'reason': 'Нет обязательной выгрузки', 'tradeoffs': []},
    ], 'recommendedOptionId': 'A', 'sourceIds': [],
}


@pytest.mark.parametrize('without', [False, True])
def test_comparison_decision_clarification_full_cycle_and_draft_approval_gate(tmp_path, monkeypatch, without):
    prompts = []
    async def execute(prompt, *args, **kwargs):
        prompts.append(prompt)
        if 'CORETEAMS_UNDERSTANDING' in prompt:
            text = 'CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING, ensure_ascii=False)
        elif 'CORETEAMS_COMPARISON' in prompt:
            text = 'CORETEAMS_COMPARISON ' + json.dumps(COMPARISON, ensure_ascii=False)
        elif kwargs.get('workflow_phase') == 'result':
            assert '"optionId": "B"' in prompt
            assert 'финансовый директор' in prompt or without
            lines = claude_lines('Документ сохранён')
            lines[1:1] = write_tool_events('coreteams/result.md', '# Обоснование Б\n26 400 ₽; переплата 2 400 ₽; порог 125 операций.')
            return FakeProcess(lines)
        else:
            text = analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)
        return FakeProcess(claude_lines(text))
    monkeypatch.setattr(main, 'start_claude', execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid, done = prepared(client)
        route = f'/api/v2/projects/{pid}/workflow'
        state = client.get(route).json()
        accepted = action(client, pid, state['revision'], 'accept_plan', analysisId=state['analysisId'],
                          preparationRunId=rid, planVersion=state['planVersion'])
        assert accepted.status_code == 200, accepted.text
        state = accepted.json()
        for expected_phase in ['understanding_ready', 'awaiting_selection']:
            run = action(client, pid, state['revision'], 'start_work', planVersion=state['planVersion'])
            assert run.status_code == 200, run.text
            done = wait_run(client, pid, run.json()['activeRunId'])
            assert done['status'] == 'completed', done
            assert len(done['artifacts']) == 1, done
            # Reproduce READ COMMITTED: ownership reads the project before the
            # finalization transaction; the later Run query observes completion.
            import backend.api.product as product_api
            from sqlalchemy.orm.attributes import set_committed_value
            original_require = product_api.require_project
            async def earlier_project_snapshot(db, project_id, user):
                project = await original_require(db, project_id, user)
                set_committed_value(project, 'workflow_state', {'revision': 1, 'history': []})
                return project
            with monkeypatch.context() as race:
                race.setattr(product_api, 'require_project', earlier_project_snapshot)
                coherent = client.get(f"/api/v2/projects/{pid}/runs/{done['id']}").json()
            assert coherent == done, coherent
            intermediate = done['artifacts'][0]
            assert intermediate['stageId'] == ('understand' if expected_phase == 'understanding_ready' else 'options')
            source_route = f"/api/v2/projects/{pid}/runs/{done['id']}/artifacts/{intermediate['id']}"
            downloaded = client.get(source_route + '/download/md')
            assert downloaded.status_code == 200, downloaded.text
            assert downloaded.content == intermediate['content'].encode('utf-8')
            import hashlib
            assert downloaded.headers['X-Source-SHA256'] == hashlib.sha256(downloaded.content).hexdigest()
            assert downloaded.headers['X-Content-SHA256'] == downloaded.headers['X-Source-SHA256']
            assert client.get(source_route + '/download/html').status_code == 200
            blocked = post(client, source_route.removeprefix('/api/v2/') + '/approve', {
                'artifactId': intermediate['id'], 'version': intermediate['version'],
            })
            assert blocked.status_code == 409 and blocked.json()['code'] == 'intermediate_not_approvable', blocked.text
            state = client.get(route).json()
            assert state['phase'] == expected_phase, state
        assert state['comparison']['recommendedOptionId'] == 'A'
        comparison_document = done['artifacts'][0]
        comparison_run_id = done['id']
        async def repeated_terminal_delivery():
            from backend.models import ProjectRun
            from backend.product_workflow import complete_workflow_phase
            async with client.app.state.database.session() as db:
                technical_id = await db.scalar(select(ProjectRun.run_id).where(ProjectRun.product_run_id == comparison_run_id))
                await complete_workflow_phase(db, technical_id, 'duplicate terminal delivery')
                await db.commit()
        client.portal.call(repeated_terminal_delivery)
        assert client.get(f"/api/v2/projects/{pid}/runs/{comparison_run_id}").json()['artifacts'] == [comparison_document]
        assert action(client, pid, state['revision'], 'choose_option', optionsVersion=0, optionId='B').status_code == 422
        assert action(client, pid, state['revision'], 'choose_option', optionsVersion=1, optionId='C').json()['code'] == 'option_unavailable'
        assert action(client, pid, state['revision'], 'confirm_without_clarifications', optionsVersion=1, optionId='B').status_code == 409
        before = len(prompts)
        selected = action(client, pid, state['revision'], 'choose_option', optionsVersion=1, optionId='B')
        assert selected.status_code == 200, selected.text
        repeat = action(client, pid, state['revision'], 'choose_option', optionsVersion=1, optionId='B')
        assert repeat.json() == selected.json()
        assert len(prompts) == before
        state = selected.json()
        fields = {'optionsVersion': 1, 'optionId': 'B'}
        if not without:
            fields['text'] = 'Адресат — финансовый директор. Покажи разницу и порог.'
        result = action(client, pid, state['revision'], 'confirm_without_clarifications' if without else 'confirm_clarifications', **fields)
        assert result.status_code == 200, result.text
        done = wait_run(client, pid, result.json()['activeRunId'])
        assert done['status'] == 'completed', done
        assert len(done['artifacts']) == 1, done
        document = done['artifacts'][0]
        assert document['review']['state'] == 'needs_revision', document
        approve = post(client, f"projects/{pid}/runs/{done['id']}/artifacts/{document['id']}/approve", {
            'artifactId': document['id'], 'version': document['version'],
        })
        assert approve.status_code == 409 and approve.json()['code'] == 'result_not_ready', approve.text
        assert 'independent_result_review' in approve.json()['missing']
        state = client.get(route).json()
        assert state['phase'] == 'result_ready' and state['activeRunId'] is None
        assert state['selection']['optionId'] == 'B' and state['clarifications']['withoutAdditional'] == without
        assert sum(item['type'] == 'option_chosen' for item in state['history']) == 1
        async def review_exact_version():
            from backend.models import Artifact, ProjectRun
            from backend.product import now
            from backend.product_workflow import ResultReview, input_hash, record_result_review
            from backend import product_team as team
            async with client.app.state.database.session() as db:
                project = await db.get(Project, pid)
                technical_id = await db.scalar(select(ProjectRun.run_id).where(ProjectRun.product_run_id == done['id']))
                artifact = await db.get(Artifact, int(document['id'][1:]))
                roster = team.request_agent(team.load_team(project), competence='editor', request_id='reviewer', source='message')
                agent = next(item for item in roster.agents if item.template == 'editor')
                roster = team.confirm_registration(roster, agent_id=agent.id, version=agent.version,
                    definition_sha256=agent.definitionSha256, runtime_id='review-runtime', observed_names=[agent.runtimeName])
                roster = team.send_assignment(roster, assignment_id='review-assignment', run_id=technical_id,
                    stage_id='result', agent_id=agent.id, agent_version=agent.version, call_id='review-call',
                    task_label='editorial_review', expected_outcome='review', at=now())
                roster = team.observe_assignment(roster, team.AssignmentObservation(id='review-return', projectId=pid,
                    runId=technical_id, stageId='result', callId='review-call', kind='returned', at=now(),
                    resultToolUseId='review-call', resultConfirmed=True))
                review = ResultReview(state='ready', reasons=[], missing=[], sourceIds=[])
                evidence = 'review:' + input_hash({'artifactId': document['id'], 'version': document['version'],
                    'sourceSha256': artifact.sha256, 'review': review.model_dump()})
                roster = team.accept_contribution(roster, assignment_id='review-assignment', evidence_id=evidence, at=now())
                producing = await db.get(ProductRun, done['id'])
                comparison_id = producing.workflow_input['comparison']['runId']
                comparison_technical = await db.scalar(select(ProjectRun.run_id).where(ProjectRun.product_run_id == comparison_id))
                for competence in ['researcher', 'analyst']:
                    roster = team.request_agent(roster, competence=competence, request_id=competence, source='team_note')
                    specialist = next(item for item in roster.agents if item.template == competence)
                    roster = team.confirm_registration(roster, agent_id=specialist.id, version=1,
                        definition_sha256=specialist.definitionSha256, runtime_id='comparison-runtime', observed_names=[specialist.runtimeName])
                    roster = team.send_assignment(roster, assignment_id=competence, run_id=comparison_technical,
                        stage_id='options', agent_id=specialist.id, agent_version=1, call_id=competence,
                        task_label='independent_analysis', expected_outcome='comparison', at=now())
                    roster = team.observe_assignment(roster, team.AssignmentObservation(id=competence+'-return', projectId=pid,
                        runId=comparison_technical, stageId='options', callId=competence, kind='returned', at=now(),
                        resultToolUseId=competence, resultConfirmed=True))
                    roster = team.accept_contribution(roster, assignment_id=competence, evidence_id='accepted:'+competence, at=now())
                project.team_state = roster.model_dump(mode='json')
                await db.flush()
                await record_result_review(db, technical_id, document['id'], document['version'], artifact.sha256,
                                          review, 'review-assignment')
                await db.commit()
        client.portal.call(review_exact_version)
        ready = client.get(f"/api/v2/projects/{pid}/runs/{done['id']}").json()['artifacts'][0]
        assert ready['review']['state'] == 'ready'
        approval_body = {'artifactId': document['id'], 'version': document['version']}
        key = str(uuid4())
        path = f"projects/{pid}/runs/{done['id']}/artifacts/{document['id']}/approve"
        approved = post(client, path, approval_body, key)
        assert approved.status_code == 200 and approved.json()['approved'], approved.text
        assert post(client, path, approval_body, key).json() == approved.json()
        assert post(client, path, {**approval_body, 'version': 2}).status_code == 409
        state = client.get(route).json()
        revised = action(client, pid, state['revision'], 'revise_result', artifactId=document['id'],
                         version=document['version'], text='Исправь заголовок без повторного исследования')
        assert revised.status_code == 200, revised.text
        revision = wait_run(client, pid, revised.json()['activeRunId'])
        assert revision['status'] == 'completed' and revision['artifacts'][0]['version'] == 2, revision
        assert revision['artifacts'][0]['review']['state'] == 'needs_revision'
        old = client.get(f"/api/v2/projects/{pid}/runs/{done['id']}").json()['artifacts'][0]
        assert old == ready
        assert client.get(f"/api/v2/projects/{pid}/runs/{comparison_run_id}").json()['artifacts'] == [comparison_document]
        assert post(client, path, approval_body, key).json() == approved.json()
        assert any('revisionSource' in prompt and json.dumps(document['content'], ensure_ascii=False) in prompt for prompt in prompts)


def test_materials_only_search_denial_does_not_make_review_research_blocked():
    from backend.product_workflow import required_research_missing
    assert not required_research_missing({'acceptedPreparation': {'inputs': {'sourcePolicy': 'materials_only'}},
                                         'research': {'state': 'blocked', 'reason': 'access_denied'}})
    assert required_research_missing({'acceptedPreparation': {'inputs': {'sourcePolicy': 'public_allowed'},
                                                              'requiresPublicResearch': True},
                                     'research': {'state': 'blocked'}})


def test_workflow_phase_failure_retry_is_explicit_bounded_and_get_never_restarts(tmp_path, monkeypatch):
    attempts = []
    async def execute(prompt, *args, **kwargs):
        if kwargs.get('workflow_phase'):
            attempts.append(prompt)
            if len(attempts) == 1:
                return FakeProcess(claude_lines('Not a valid understanding frame'))
            return FakeProcess(claude_lines('CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING)))
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)))
    monkeypatch.setattr(main, 'start_claude', execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        route = f'/api/v2/projects/{pid}/workflow'
        state = client.get(route).json()
        accepted = action(client, pid, 0, 'accept_plan', analysisId=state['analysisId'],
                          preparationRunId=rid, planVersion=state['planVersion']).json()
        started = action(client, pid, accepted['revision'], 'start_work', planVersion=accepted['planVersion']).json()
        failed = wait_run(client, pid, started['activeRunId'])
        assert failed['status'] == 'failed' and failed['errorCode'] == 'workflow_phase_invalid', failed
        assert failed['retryAttemptId']
        for _ in range(3):
            blocked = client.get(route).json()
            assert blocked['phase'] == 'blocked' and blocked['nextAction'] == 'retry'
        assert len(attempts) == 1
        key = str(uuid4())
        path = f"projects/{pid}/runs/{failed['id']}/retry"
        retried = post(client, path, {'attemptId': failed['retryAttemptId']}, key)
        assert retried.status_code == 200, retried.text
        done = wait_run(client, pid, failed['id'])
        assert done['status'] == 'completed', done
        assert len(attempts) == 2
        assert post(client, path, {'attemptId': failed['retryAttemptId']}, key).json() == done
        assert client.get(route).json()['phase'] == 'understanding_ready'


def test_comparison_discussion_and_requirements_never_select_and_stale_tabs_fail(tmp_path, monkeypatch):
    async def execute(prompt, *args, **kwargs):
        if kwargs.get('workflow_phase') == 'understand':
            return FakeProcess(claude_lines('CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING)))
        if kwargs.get('workflow_phase') == 'options':
            return FakeProcess(claude_lines('CORETEAMS_COMPARISON ' + json.dumps(COMPARISON)))
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)))
    monkeypatch.setattr(main, 'start_claude', execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        route = f'/api/v2/projects/{pid}/workflow'
        state = client.get(route).json()
        state = action(client, pid, 0, 'accept_plan', analysisId=state['analysisId'], preparationRunId=rid,
                       planVersion=state['planVersion']).json()
        for _ in range(2):
            started = action(client, pid, state['revision'], 'start_work', planVersion=state['planVersion'])
            wait_run(client, pid, started.json()['activeRunId'])
            state = client.get(route).json()
        selected = action(client, pid, state['revision'], 'choose_option', optionsVersion=1, optionId='B').json()
        discussion = action(client, pid, selected['revision'], 'discuss_options', optionsVersion=1, message='Сравни ещё раз')
        assert discussion.status_code == 200, discussion.text
        wait_run(client, pid, discussion.json()['activeRunId'])
        current = client.get(route).json()
        assert current['optionsVersion'] == 2 and current['selection'] is None
        assert current['selectedOptionId'] is None and current['phase'] == 'awaiting_selection'
        assert action(client, pid, current['revision'], 'choose_option', optionsVersion=1, optionId='B').json()['code'] == 'workflow_stale'
        assert action(client, pid, state['revision'], 'choose_option', optionsVersion=2, optionId='A').json()['code'] == 'workflow_stale'
        revised = action(client, pid, current['revision'], 'revise_requirements', optionsVersion=2, text='Теперь 150 операций')
        assert revised.status_code == 200, revised.text
        wait_run(client, pid, revised.json()['activeRunId'])
        state = client.get(route).json()
        assert state['phase'] == 'understanding_ready' and state['selection'] is None
        assert any(item['type'] == 'option_chosen' and item['selection']['optionId'] == 'B' for item in state['history'])


@pytest.mark.parametrize('same_key', [True, False])
def test_concurrent_plan_actions_serialize_under_project_root(tmp_path, monkeypatch, same_key):
    async def execute(prompt, *args, **kwargs):
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)))
    monkeypatch.setattr(main, 'start_claude', execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        state = client.get(f'/api/v2/projects/{pid}/workflow').json()
        keys = [str(uuid4()), str(uuid4())]
        if same_key:
            keys[1] = keys[0]
        barrier = Barrier(2)
        def submit(index):
            barrier.wait()
            return action(client, pid, 0, 'accept_plan', keys[index], analysisId=state['analysisId'],
                          preparationRunId=rid, planVersion=state['planVersion'])
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(submit, range(2)))
        assert sorted(reply.status_code for reply in replies) == ([200, 200] if same_key else [200, 409])
        latest = client.get(f'/api/v2/projects/{pid}/workflow').json()
        assert latest['phase'] == 'plan_accepted' and latest['revision'] == 1
        if same_key:
            assert replies[0].json() == replies[1].json()


@pytest.mark.parametrize('tamper', ['goal', 'stages'])
def test_accepted_renamed_stages_do_not_invalidate_original_brief_or_materials(tmp_path, monkeypatch, tamper):
    proposed = {**CYCLE_PLAN, 'stages': [{**item, 'title': 'Уточнённый ' + item['title'],
                                        'goal': 'Согласованная цель ' + item['goal']} for item in CYCLE_PLAN['stages']]}
    async def execute(prompt, *args, **kwargs):
        if kwargs.get('workflow_phase'):
            return FakeProcess(claude_lines('CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING)))
        return FakeProcess(claude_lines(analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(proposed)))
    monkeypatch.setattr(main, 'start_claude', execute)
    with TestClient(make_app(tmp_path)) as client:
        sign_in(client)
        pid, _, rid, _ = prepared(client)
        state = client.get(f'/api/v2/projects/{pid}/workflow').json()
        accepted = action(client, pid, 0, 'accept_plan', analysisId=state['analysisId'],
                          preparationRunId=rid, planVersion=state['planVersion'])
        assert accepted.status_code == 200, accepted.text
        start = action(client, pid, accepted.json()['revision'], 'start_work', planVersion=state['planVersion'])
        assert start.status_code == 200, start.text
        assert wait_run(client, pid, start.json()['activeRunId'])['status'] == 'completed'
        async def change():
            async with client.app.state.database.session() as db:
                project = await db.get(Project, pid)
                changed = dict(project.product)
                if tamper == 'goal':
                    changed['goal'] = 'Совсем другая задача'
                else:
                    changed['stages'] = [{**item, 'goal': 'Не принятое условие'} for item in changed['stages']]
                project.product = changed
                await db.commit()
        client.portal.call(change)
        state = client.get(f'/api/v2/projects/{pid}/workflow').json()
        assert action(client, pid, state['revision'], 'start_work', planVersion=state['planVersion']).json()['code'] == 'workflow_stale'


def test_phase_markdown_is_deterministic_structural_and_escapes_frame_data():
    from backend.product_workflow import ComparisonContent, UnderstandingContent, phase_markdown
    understanding = UnderstandingContent(findings=['Первый вывод', 'Второй вывод'], assumptions=[], unknowns=['Пробел'], sourceIds=[])
    rendered = phase_markdown(understanding)
    assert rendered.startswith('# Содержательный разбор\n\n## Выводы\n\n1. Первый вывод\n2. Второй вывод\n')
    assert rendered == phase_markdown(understanding)
    comparison = ComparisonContent.model_validate({**COMPARISON, 'options': [
        {**COMPARISON['options'][0], 'summary': '<script>alert(1)</script> | подмена\n# заголовок'},
        *COMPARISON['options'][1:],
    ]})
    rendered = phase_markdown(comparison)
    assert rendered == phase_markdown(comparison)
    assert '| ID | Название | Вывод | Допустимость | Основание |' in rendered
    assert rendered.index('| A |') < rendered.index('| B |') < rendered.index('| C |')
    assert '<script>' not in rendered and '\\| подмена \\# заголовок' in rendered
    assert 'Рекомендация команды не является выбором пользователя' in rendered
