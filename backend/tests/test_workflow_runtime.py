"""Versioned workflow terminals cross the same CLI and Runner boundary.

Scenarios: successful typed phase, rejected terminal, process failure, early
artifact/native fork, conflicting CLI stream/result, result publication.
The state service is faked here; its locking/schema invariants have domain tests.
"""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import main, runner_executor
from backend.models import Run
from backend.product_workflow import AnalysisFailure
from backend.tests.auth_helpers import sign_in
from backend.tests.fake_docker import FakeDocker
from backend.tests.test_history_api import FakeProcess, claude_lines, make_app, write_tool_events
from backend.tests.test_runner_executor import FakeRunner, make_runner_app, receive_until_terminal, run_command


UNDERSTANDING = 'CORETEAMS_UNDERSTANDING ' + json.dumps({
    'findings': ['Accepted brief'], 'assumptions': [], 'unknowns': [], 'sourceIds': [],
})


def install_workflow(monkeypatch, module, *, phase='understand', reject=False):
    calls = []

    async def context(session, run_id):
        return phase, {'stageId': 'final', 'acceptedPreparation': {'summary': 'Accepted brief'},
                       'selection': {'optionId': 'a'}, 'clarifications': {'confirmed': True}}

    def instruction(selected, snapshot):
        assert selected == phase and snapshot['acceptedPreparation']['summary'] == 'Accepted brief'
        return f'Run server-owned phase {selected}; accepted snapshot'

    async def complete(session, run_id, output):
        assert await session.scalar(select(Run.status).where(Run.id == run_id)) == 'running'
        if reject:
            raise AnalysisFailure('Invalid terminal frame')
        calls.append((run_id, output))

    monkeypatch.setattr(module, 'workflow_runtime_context', context, raising=False)
    monkeypatch.setattr(module, 'phase_instruction', instruction, raising=False)
    monkeypatch.setattr(module, 'complete_workflow_phase', complete, raising=False)
    return calls


def execute(client):
    sign_in(client)
    with client.websocket_connect('/ws') as socket:
        socket.send_json(run_command('Untrusted original prompt'))
        return receive_until_terminal(socket)


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('reject', [False, True])
def test_workflow_terminal_commits_before_success_and_never_leaks_frames(tmp_path, monkeypatch, runtime, reject):
    module = main if runtime == 'cli' else runner_executor
    calls = install_workflow(monkeypatch, module, reject=reject)
    commands = []
    if runtime == 'cli':
        async def start(prompt, *args, **kwargs):
            commands.append(prompt)
            return FakeProcess(claude_lines(UNDERSTANDING))
        monkeypatch.setattr(main, 'start_claude', start)
        app = make_app(tmp_path)
        runner = None
    else:
        docker = FakeDocker()
        app = make_runner_app(tmp_path, docker)
        app.state.runner_manager.bridge.is_connected = lambda project: True
        app.state.runner_manager.bridge.supports = lambda project, capability: capability == 'read_only_business_v1'
        def script(command, container):
            commands.append(command['text'])
            return [('run.started', {}), ('message.created', {'role_id': None, 'text': UNDERSTANDING}), ('run.completed', {})]
        runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        if runner:
            runner.start()
        try:
            events = execute(client)
            assert events[-1]['type'] == ('run.failed' if reject else 'run.completed'), events
            assert 'CORETEAMS_' not in json.dumps(events), events
            assert len(calls) == (0 if reject else 1)
            if calls:
                assert calls[0][1] == UNDERSTANDING
            assert commands and 'Run server-owned phase understand' in commands[0]
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)


@pytest.mark.parametrize('output', ['failure', 'conflicting', 'early_write', 'native_fork'])
def test_cli_workflow_rejects_nonterminal_or_early_dependent_output(tmp_path, monkeypatch, output):
    calls = install_workflow(monkeypatch, main)
    async def start(prompt, workspace, *args, **kwargs):
        lines = claude_lines(UNDERSTANDING)
        if output == 'conflicting':
            terminal = json.loads(lines[-1])
            terminal['result'] = UNDERSTANDING.replace('Accepted brief', 'Conflicting brief')
            lines[-1] = json.dumps(terminal)
        elif output == 'early_write':
            lines[1:1] = write_tool_events(workspace + '/result.md', '# Premature result')
        elif output == 'native_fork':
            lines.insert(1, json.dumps({'type': 'assistant', 'message': {'content': [{
                'type': 'tool_use', 'id': 'ask', 'name': 'AskUserQuestion', 'input': {'questions': [{'question': 'Choose?'}]},
            }]}}))
        return FakeProcess(lines, exit_code=1 if output == 'failure' else 0)
    monkeypatch.setattr(main, 'start_claude', start)
    with TestClient(make_app(tmp_path)) as client:
        events = execute(client)
        assert events[-1]['type'] == 'run.failed', events
        assert calls == []
        assert not any(event['type'] in {'artifact.saved', 'question.asked', 'message.created'} for event in events), events
        assert 'CORETEAMS_' not in json.dumps(events)


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('outcome', ['success', 'failure', 'early_artifact', 'fork'])
def test_runner_and_cli_result_requires_successful_terminal(tmp_path, monkeypatch, runtime, outcome):
    phase = 'understand' if outcome in {'early_artifact', 'fork'} else 'result'
    calls = install_workflow(monkeypatch, main if runtime == 'cli' else runner_executor, phase=phase)
    document = '# Full result\nAccepted selected option.'
    data = document.encode()
    if runtime == 'cli':
        async def start(prompt, workspace, *args, **kwargs):
            lines = claude_lines('Result saved' if phase == 'result' else UNDERSTANDING)
            if outcome in {'success', 'early_artifact', 'failure'}:
                lines[1:1] = write_tool_events(workspace + '/coreteams/final.md', document)
            elif outcome == 'fork':
                lines.insert(1, json.dumps({'type': 'assistant', 'message': {'content': [{
                    'type': 'tool_use', 'id': 'ask', 'name': 'AskUserQuestion', 'input': {},
                }]}}))
            return FakeProcess(lines, exit_code=1 if outcome == 'failure' else 0)
        monkeypatch.setattr(main, 'start_claude', start)
        app, runner = make_app(tmp_path), None
    else:
        docker = FakeDocker()
        app = make_runner_app(tmp_path, docker)
        app.state.runner_manager.bridge.is_connected = lambda project: True
        app.state.runner_manager.bridge.supports = lambda project, capability: capability in {'write_business_v1', 'read_only_business_v1'}
        def script(command, container):
            assert command['tool_policy'] == ('write_business' if phase == 'result' else 'read_only_business')
            if phase == 'result':
                assert command['business_output_path'] == 'coreteams/final.md'
            events = [('run.started', {})]
            if outcome in {'success', 'early_artifact', 'failure'}:
                container.files['/workspace/project/coreteams/final.md'] = data
                events.append(('artifact.created', {'artifact_id': 'result-doc', 'path': 'coreteams/final.md', 'commit_sha': 'version-1', 'role_id': None}))
            elif outcome == 'fork':
                events.append(('facilitator.question', {'question_id': 'q', 'questions': [{
                    'text': 'Choose?', 'header': None, 'options': [], 'multi_select': False, 'allow_custom': True,
                }]}))
            events.extend([('message.created', {'role_id': None, 'text': 'Result saved' if phase == 'result' else UNDERSTANDING}),
                           ('run.failed', {'code': 'result_error', 'retryable': True}) if outcome == 'failure' else ('run.completed', {})])
            return events
        runner = FakeRunner(app.state.runner_transport, docker, script)
    with TestClient(app) as client:
        if runner:
            runner.start()
        try:
            events = execute(client)
            assert events[-1]['type'] == ('run.completed' if outcome == 'success' else 'run.failed'), events
            assert len(calls) == (1 if outcome == 'success' else 0)
            assert 'CORETEAMS_' not in json.dumps(events)
            messages = [event for event in events if event['type'] == 'message.created']
            assert len(messages) == (1 if outcome == 'success' else 0)
            if outcome in {'early_artifact', 'fork'}:
                assert not any(event['type'] in {'artifact.saved', 'question.asked'} for event in events)
        finally:
            if runner:
                runner.halt.set()
                runner.join(timeout=2)


def test_cli_child_activity_does_not_pollute_workflow_terminal(tmp_path, monkeypatch):
    calls = install_workflow(monkeypatch, main)
    async def start(*args, **kwargs):
        lines = claude_lines(UNDERSTANDING)
        lines.insert(1, json.dumps({'type': 'assistant', 'parent_tool_use_id': 'child-1',
            'message': {'content': [{'type': 'text', 'text': 'Private child findings'}]}}))
        return FakeProcess(lines)
    monkeypatch.setattr(main, 'start_claude', start)
    with TestClient(make_app(tmp_path)) as client:
        events = execute(client)
        assert events[-1]['type'] == 'run.completed'
        assert calls[0][1] == UNDERSTANDING
        assert 'Private child' not in json.dumps(events)
