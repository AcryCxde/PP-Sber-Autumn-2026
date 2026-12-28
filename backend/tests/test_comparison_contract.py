"""Synthetic root/child transcript regressions; no external report scripts or data."""

import copy
import json
import logging
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import main, runner_executor
from backend.models import Artifact, Message, Project, ProjectRun
from backend.product_workflow import (
    COMPARISON_FAILURE_MESSAGES,
    ComparisonFailure,
    ComparisonOutput,
    complete_workflow_phase,
)
from backend.tests.auth_helpers import sign_in
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app
from backend.tests.test_product_api import post, wait_run
from backend.tests.test_product_facilitation import plan_frame
from backend.tests.test_product_workflow import analysis_frame
from backend.tests.test_product_workflow_cycle import COMPARISON, CYCLE_PLAN, UNDERSTANDING, action, prepared
from backend.tests.test_runner_executor import FakeRunner, make_runner_app


PROGRESS = 'Проверяю варианты с аналитиком'
MARKER = 'CORETEAMS_COMPARISON '


def frame(value=COMPARISON, **kwargs):
    return MARKER + json.dumps(value, ensure_ascii=False, **kwargs)


def comparison_case(case):
    content = copy.deepcopy(COMPARISON)
    if case == 'schema':
        content['private_unexpected_field'] = 'SENSITIVE_MODEL_DATA'
    elif case == 'unknown_source':
        content['sourceIds'] = ['SENSITIVE_MODEL_DATA']
    elif case == 'recommendation':
        content['recommendedOptionId'] = 'C'
    elif case == 'duplicate_option':
        content['options'][1]['id'] = 'A'
    text = frame(content)
    if case == 'missing' or case == 'child_only':
        return [PROGRESS], ''
    if case == 'json':
        text = MARKER + '{"SENSITIVE_MODEL_DATA":'
    elif case == 'duplicate_key':
        text = text.replace('"criteria":', '"criteria": [], "criteria":', 1)
    elif case == 'bad_frame':
        text = 'prefix without newline ' + text
    elif case == 'multiple':
        return [PROGRESS, text, frame({**COMPARISON, 'recommendedOptionId': 'B'})], text
    if case == 'conflict':
        return [PROGRESS, text], frame({**COMPARISON, 'recommendedOptionId': 'B'})
    if case == 'invalid_final':
        return [PROGRESS, text], MARKER + '{}'
    if case == 'prose_final':
        return [PROGRESS, text], 'SENSITIVE_MODEL_DATA'
    if case == 'combined':
        return [PROGRESS + '\n' + text], text
    return [PROGRESS, text], frame(content, indent=2, sort_keys=True) if case == 'success' else text


CATEGORIES = {
    'missing': 'missing_frame', 'child_only': 'missing_frame', 'json': 'invalid_json',
    'schema': 'invalid_schema', 'unknown_source': 'unknown_source',
    'recommendation': 'invalid_recommendation', 'duplicate_option': 'duplicate_option',
    'duplicate_key': 'duplicate_key', 'bad_frame': 'bad_frame', 'multiple': 'conflicting_finals',
    'conflict': 'conflicting_finals', 'invalid_final': 'invalid_schema', 'prose_final': 'missing_frame',
    'stale': 'stale_execution', 'unsafe': 'unsafe_execution',
    'object_final': 'bad_frame', 'list_final': 'bad_frame', 'number_final': 'bad_frame',
}


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('case', ['success', 'combined', 'missing', 'child_only', 'json', 'schema',
                                 'unknown_source', 'recommendation', 'duplicate_option',
                                 'duplicate_key', 'bad_frame', 'multiple', 'stale', 'unsafe'])
def test_options_root_contract_persists_progress_and_atomic_result(tmp_path, monkeypatch, caplog, runtime, case):
    _exercise(tmp_path, monkeypatch, caplog, runtime, case)


@pytest.mark.parametrize('case', ['conflict', 'invalid_final', 'prose_final', 'child_result', 'duplicate_result',
                                 'object_final', 'list_final', 'number_final'])
def test_cli_final_cannot_override_or_repair_stream(tmp_path, monkeypatch, caplog, case):
    _exercise(tmp_path, monkeypatch, caplog, 'cli', case)


def _exercise(tmp_path, monkeypatch, caplog, runtime, case):
    calls = []
    option_cases = [case]
    newer_run = str(uuid4())
    if case == 'stale':
        module = main if runtime == 'cli' else runner_executor
        original_complete = module.complete_workflow_phase

        async def stale_complete(db, run_id, text):
            link = await db.get(ProjectRun, run_id)
            project = await db.get(Project, link.project_id)
            if project.workflow_state['phase'] == 'options_running':
                project.workflow_state = {**project.workflow_state, 'activeRunId': newer_run}
                await db.commit()
            await original_complete(db, run_id, text)
        monkeypatch.setattr(module, 'complete_workflow_phase', stale_complete)

    def output(prompt):
        if 'CORETEAMS_COMPARISON' in prompt:
            calls.append('options')
            return None
        if 'CORETEAMS_UNDERSTANDING' in prompt:
            return 'CORETEAMS_UNDERSTANDING ' + json.dumps(UNDERSTANDING)
        return analysis_frame() if 'CORETEAMS_ANALYSIS' in prompt else plan_frame(CYCLE_PLAN)

    async def execute(prompt, *args, **kwargs):
        text = output(prompt)
        if text is not None:
            return FakeProcess(claude_lines(text))
        current_roots, current_final = comparison_case(option_cases[0])
        lines = claude_lines(current_final)
        children = [json.dumps({'type': 'assistant', 'parent_tool_use_id': 'child-call',
            'message': {'content': [{'type': 'text', 'text': frame({**COMPARISON, 'recommendedOptionId': 'B'})}]}})]
        child_result = json.loads(claude_lines(frame({**COMPARISON, 'recommendedOptionId': 'B'}))[-1])
        child_result['parent_tool_use_id'] = 'child-call'
        children.append(json.dumps(child_result))
        messages = [claude_lines(part)[1] for part in current_roots]
        if case == 'child_result':
            # A child final cannot rescue a root stream with no comparison.
            messages = [claude_lines(PROGRESS)[1]]
            terminal = json.loads(lines[-1])
            terminal['result'] = ''
            lines[-1] = json.dumps(terminal)
        if case in {'object_final', 'list_final', 'number_final'}:
            terminal = json.loads(lines[-1])
            terminal['result'] = {'object_final': {}, 'list_final': [], 'number_final': 7}[case]
            lines[-1] = json.dumps(terminal)
        if case == 'unsafe':
            messages.append(json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'forbidden', 'name': 'Bash', 'input': {'command': 'SENSITIVE_MODEL_DATA'}},
            ]}}))
        result = [lines[0], *children, *messages, lines[-1]]
        if case == 'duplicate_result':
            result.append(lines[-1])
        return FakeProcess(result)

    runner = None
    if runtime == 'cli':
        monkeypatch.setattr(main, 'start_claude', execute)
        app = make_app(tmp_path)
    else:
        docker = FakeDocker()
        app = make_runner_app(tmp_path, docker)
        app.state.runner_manager.bridge.is_connected = lambda project: True
        app.state.runner_manager.bridge.supports = lambda project, capability: True

        def script(command, container):
            if command['kind'] != 'message':
                return []
            text = output(command['text'])
            if text is not None:
                messages = [('message.created', {'role_id': None, 'text': text})]
            else:
                current_roots, _ = comparison_case(option_cases[0])
                messages = [('message.created', {'role_id': 'untrusted-child', 'text': frame()})]
                messages += [('message.created', {'role_id': None, 'text': part}) for part in current_roots]
                if case == 'unsafe':
                    messages.append(('facilitator.question', {'question_id': 'forbidden', 'questions': [{
                        'text': 'SENSITIVE_MODEL_DATA', 'header': None, 'options': [],
                        'multi_select': False, 'allow_custom': True,
                    }]}))
            return [('run.started', {}), *messages, ('run.completed', {})]

        runner = FakeRunner(app.state.runner_transport, docker, script)

    with TestClient(app) as client:
        if runner:
            runner.start()
        try:
            logging.getLogger('backend').addHandler(caplog.handler)
            sign_in(client)
            pid, _, preparation, _ = prepared(client)
            route = f'/api/v2/projects/{pid}/workflow'
            state = client.get(route).json()
            state = action(client, pid, state['revision'], 'accept_plan', analysisId=state['analysisId'],
                           preparationRunId=preparation, planVersion=state['planVersion']).json()
            for _ in range(2):
                started = action(client, pid, state['revision'], 'start_work', planVersion=state['planVersion']).json()
                public_id = started['activeRunId']
                done = wait_run(client, pid, public_id)
                state = client.get(route).json()
            success = case in {'success', 'combined'}
            assert done['status'] == ('completed' if success else 'failed'), done
            assert calls == ['options']  # no hidden repair/team rerun
            run_route = f'/api/v2/projects/{pid}/runs/{public_id}'
            assert client.get(run_route).json() == done
            assert sum(item['text'] == PROGRESS for item in done['messages']) == 1
            assert 'CORETEAMS_' not in json.dumps(done['messages'])
            assert 'SENSITIVE_MODEL_DATA' not in json.dumps(done['messages'])

            async def evidence():
                async with app.state.database.session() as db:
                    technical_id = await db.scalar(select(ProjectRun.run_id).where(ProjectRun.product_run_id == public_id))
                    artifacts = list(await db.scalars(select(Artifact).where(Artifact.run_id == technical_id)))
                    messages = list(await db.scalars(select(Message.content).where(Message.run_id == technical_id, Message.role == 'assistant')))
                    return technical_id, len(artifacts), messages

            technical_id, artifact_count, stored_messages = client.portal.call(evidence)
            assert 'CORETEAMS_' not in json.dumps(stored_messages)
            replay = [event for event in client.get(f'/api/runs/{technical_id}/events').json()
                      if event['type'] not in {'run.accepted', 'context.reset'}]
            assert 'CORETEAMS_' not in json.dumps(replay)
            assert 'SENSITIVE_MODEL_DATA' not in json.dumps(replay)
            if success:
                assert state['phase'] == 'awaiting_selection'
                assert state['comparison']['recommendedOptionId'] == 'A'
                assert state['optionsVersion'] == artifact_count == len(done['artifacts']) == 1
                before = copy.deepcopy(state)

                async def repeat():
                    async with app.state.database.session() as db:
                        await complete_workflow_phase(db, technical_id, frame())
                        await db.commit()
                client.portal.call(repeat)
                assert client.get(route).json() == before
                assert client.get(run_route).json()['artifacts'] == done['artifacts']
            else:
                category = ('missing_frame' if case == 'child_result' else 'conflicting_finals'
                            if case == 'duplicate_result' else CATEGORIES[case])
                assert done['errorCode'] == 'workflow_phase_invalid'
                assert done['retryAttemptId'] == technical_id
                assert artifact_count == 0 and done['artifacts'] == []
                assert state['comparison'] is None and state['optionsVersion'] == 0
                if case == 'stale':
                    assert state['activeRunId'] == newer_run
                assert any(COMPARISON_FAILURE_MESSAGES[category] in item['text'] for item in done['messages'])
                assert f'attempt_id={technical_id} category={category}' in caplog.text
                assert 'SENSITIVE_MODEL_DATA' not in caplog.text
                # The unchanged workflow_phase_invalid retry contract is still usable.
                if case == 'schema':
                    option_cases[0] = 'success'
                    retried = post(client, f'projects/{pid}/runs/{public_id}/retry', {'attemptId': technical_id})
                    assert retried.status_code == 200, retried.text
                    recovered = wait_run(client, pid, public_id)
                    assert recovered['status'] == 'completed', recovered
                    assert len(recovered['artifacts']) == 1
                    assert client.get(route).json()['optionsVersion'] == 1
                    assert calls == ['options', 'options']
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)


def test_comparison_fold_limits_and_semantic_equality():
    fold = ComparisonOutput()
    assert fold.add_message(PROGRESS) == PROGRESS
    fold.add_message(frame())
    assert json.loads(fold.resolve(frame(indent=2, sort_keys=True))[len(MARKER):]) == COMPARISON
    with pytest.raises(ComparisonFailure, match='bad_frame'):
        ComparisonOutput().add_message('x' * 128001)
    with pytest.raises(ComparisonFailure, match='bad_frame'):
        fold.resolve(MARKER + ' ' * 64000 + '{}')
    with pytest.raises(ComparisonFailure, match='invalid_schema'):
        fold.resolve(MARKER + '{}')
