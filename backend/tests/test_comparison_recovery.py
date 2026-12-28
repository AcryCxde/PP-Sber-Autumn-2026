"""Deterministic envelope recovery, including both real backend execution paths."""

import copy
import json

import pytest

from backend.comparison_recovery import ComparisonEnvelopeFailure, recover_comparison_envelope
from backend.product_workflow import ComparisonContent, ComparisonFailure, ComparisonOutput, validate_comparison
from backend.tests import test_comparison_contract as contract
from backend.tests.test_product_workflow_cycle import COMPARISON


MARKER = 'CORETEAMS_COMPARISON'


def split_canonical(value):
    """Real JSON object messages within an already-open canonical frame."""
    return [MARKER + ' {"criteria": ' + json.dumps(value['criteria']) + ', "options": [',
            *[json.dumps(option) + (',' if index + 1 < len(value['options']) else '')
              for index, option in enumerate(value['options'])],
            '], "recommendedOptionId": ' + json.dumps(value['recommendedOptionId'])
            + ', "sourceIds": ' + json.dumps(value['sourceIds']) + '}']


def envelope(shape, value=None):
    payload = json.dumps(COMPARISON if value is None else value, ensure_ascii=False)
    if shape == 'bare':
        return payload
    if shape == 'json_fence':
        return '```json\n' + payload + '\n```'
    if shape == 'marked_fence':
        return '```json\n' + MARKER + ' ' + payload + '\n```'
    return MARKER + ' ' + payload


@pytest.mark.parametrize('side', ['stream', 'final', 'both'])
def test_canonical_separate_prefix_and_frame_limits_preserved(side):
    value = {**COMPARISON, 'criteria': [str(index) + 'x' * 1800 for index in range(17)]}
    canonical = envelope('canonical', value)
    combined = 'Н' * 40000 + '\n' + canonical
    assert 64000 < len(combined) < 128000 and len(canonical) < 64000
    assert recover_comparison_envelope(combined, marker=MARKER) == combined
    fold = ComparisonOutput()
    fold.add_message(combined if side != 'final' else canonical)
    resolved = fold.resolve(combined if side != 'stream' else canonical)
    assert json.loads(resolved.removeprefix(MARKER + ' ')) == value
    with pytest.raises(ComparisonFailure, match='bad_frame'):
        fold.resolve('Н' * 64001 + '\n' + canonical)


@pytest.mark.parametrize('final', ['', 'canonical', 'json_fence'])
def test_original_canonical_assembly_precedes_part_recovery(final):
    fold = ComparisonOutput()
    for part in split_canonical(COMPARISON):
        assert fold.add_message(part) is None
    resolved = fold.resolve(envelope(final) if final else '')
    assert json.loads(resolved.removeprefix(MARKER + ' ')) == COMPARISON


@pytest.mark.parametrize('shape', ['bare', 'json_fence'])
@pytest.mark.parametrize('position', ['before', 'after'])
def test_distinct_candidate_cannot_hide_beside_split_canonical(shape, position):
    parts = split_canonical(COMPARISON)
    parts.insert(0 if position == 'before' else len(parts), envelope(shape))
    fold = ComparisonOutput()
    for part in parts:
        fold.add_message(part)
    with pytest.raises(ComparisonFailure):
        fold.resolve(envelope('canonical'))


@pytest.mark.parametrize('shape', ['json_fence', 'marked_fence'])
def test_backticks_inside_json_strings_are_not_fence_boundaries(shape):
    value = {**COMPARISON, 'criteria': ['Текст ```json и ``` внутри строки', 'SENSITIVE_MODEL_DATA']}
    fold = ComparisonOutput()
    assert fold.add_message(envelope(shape, value)) is None
    resolved = fold.resolve(envelope(shape, value))
    assert json.loads(resolved.removeprefix(MARKER + ' ')) == value


@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
def test_recovery_only_rewraps_exact_payload(shape):
    value = copy.deepcopy(COMPARISON)
    value['stand'] = 'SENSITIVE_MODEL_DATA'
    output = envelope(shape, value)
    recovered = recover_comparison_envelope(output, marker=MARKER)
    assert recovered == envelope('canonical', value)
    # The helper does not silently filter an unknown field to make it valid.
    fold = ComparisonOutput()
    fold.add_message(output)
    with pytest.raises(ComparisonFailure, match='invalid_schema'):
        fold.resolve()


@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
@pytest.mark.parametrize('side', ['stream', 'final', 'both'])
def test_recovered_stream_and_terminal_must_be_equivalent(shape, side):
    fold = ComparisonOutput()
    fold.add_message(envelope(shape if side != 'final' else 'canonical'))
    final = envelope(shape if side != 'stream' else 'canonical')
    assert json.loads(fold.resolve(final).removeprefix(MARKER + ' ')) == COMPARISON
    other = {**COMPARISON, 'recommendedOptionId': 'B'}
    with pytest.raises(ComparisonFailure, match='conflicting_finals'):
        fold.resolve(envelope(shape, other))


@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
@pytest.mark.parametrize('equivalent', [True, False])
def test_multiple_stream_candidates_never_collapsed(shape, equivalent):
    fold = ComparisonOutput()
    fold.add_message(envelope(shape))
    other = COMPARISON if equivalent else {**COMPARISON, 'recommendedOptionId': 'B'}
    fold.add_message(envelope(shape, other))
    with pytest.raises(ComparisonFailure, match='conflicting_finals'):
        fold.resolve()


@pytest.mark.parametrize('text', [
    '```\n{}\n```', '```JSON\n{}\n```', '```python\n{}\n```',
    '```json\n{}\n```\n```json\n{}\n```', '{"unfinished":', '[{}]',
    '```json\n{}', '{' + ' ' * 64000 + '}',
])
def test_unsupported_candidates_cannot_be_ignored_for_a_valid_terminal(text):
    with pytest.raises(ComparisonEnvelopeFailure):
        recover_comparison_envelope(text, marker=MARKER)
    fold = ComparisonOutput()
    fold.add_message(text)
    with pytest.raises(ComparisonFailure, match='bad_frame'):
        fold.resolve(envelope('canonical'))


@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
@pytest.mark.parametrize('defect,category', [
    ('schema', 'invalid_schema'), ('unknown_source', 'unknown_source'),
    ('recommendation', 'invalid_recommendation'), ('duplicate_option', 'duplicate_option'),
    ('duplicate_key', 'duplicate_key'), ('json', 'invalid_json'),
])
def test_recovery_never_repairs_invalid_content(shape, defect, category):
    value = copy.deepcopy(COMPARISON)
    if defect == 'schema':
        value['stand'] = 'SENSITIVE_MODEL_DATA'
    elif defect == 'unknown_source':
        value['sourceIds'] = ['source:unobserved']
    elif defect == 'recommendation':
        value['recommendedOptionId'] = 'C'
    elif defect == 'duplicate_option':
        value['options'][1]['id'] = 'A'
    output = envelope(shape, value)
    if defect == 'duplicate_key':
        output = output.replace('"criteria":', '"criteria": [], "criteria":', 1)
    elif defect == 'json':
        output = output.replace('"criteria":', '"criteria": BROKEN,', 1)
    fold = ComparisonOutput()
    fold.add_message(output)
    with pytest.raises(ComparisonFailure, match=category):
        resolved = fold.resolve()
        content = ComparisonContent.model_validate_json(resolved.removeprefix(MARKER + ' '))
        validate_comparison(content, set())


@pytest.mark.parametrize('text', [
    'Ниже результат\n' + envelope('bare'), envelope('bare') + '\nГотово',
    '```json\n' + envelope('bare') + '\n```\nГотово',
])
def test_no_prose_extraction_or_new_repair_pass(text):
    if text.startswith('Ниже'):
        assert recover_comparison_envelope(text, marker=MARKER) == text
    else:
        with pytest.raises(ComparisonEnvelopeFailure):
            recover_comparison_envelope(text, marker=MARKER)
    fold = ComparisonOutput()
    fold.add_message(contract.PROGRESS)
    with pytest.raises(ComparisonFailure):
        fold.resolve(text)


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('case', ['split_canonical', 'embedded_backticks', 'large_canonical'])
def test_review_regressions_preserve_backend_contract(tmp_path, monkeypatch, caplog, runtime, case):
    value = {**COMPARISON, 'criteria': [*COMPARISON['criteria'], 'SENSITIVE_MODEL_DATA']}
    if case == 'embedded_backticks':
        value['criteria'] = [*value['criteria'], 'Литерал ```json и ``` в строке']
        roots = [envelope('json_fence', value)]
        final = envelope('json_fence', value)
    elif case == 'split_canonical':
        roots = split_canonical(value)
        final = envelope('canonical', value)
    else:
        value['criteria'] += [str(index) + 'x' * 1800 for index in range(17)]
        roots = ['Н' * 40000 + '\n' + envelope('canonical', value)]
        final = roots[0]
    monkeypatch.setattr(contract, 'comparison_case', lambda unused: (
        [contract.PROGRESS, *roots], final,
    ))
    contract._exercise(tmp_path, monkeypatch, caplog, runtime, 'success')


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
def test_recovery_opens_selection_once_without_extra_calls(tmp_path, monkeypatch, caplog, runtime, shape):
    # Exercise HTTP start/finalize/read/replay plus durable messages/artifacts and
    # idempotent completion. The shared harness also counts exactly one options
    # execution and injects ignored child output, rather than calling resolve alone.
    value = {**COMPARISON, 'criteria': [*COMPARISON['criteria'], 'SENSITIVE_MODEL_DATA']}
    monkeypatch.setattr(contract, 'comparison_case', lambda case: (
        [contract.PROGRESS, envelope(shape, value)], envelope('bare', value),
    ))
    contract._exercise(tmp_path, monkeypatch, caplog, runtime, 'success')


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
def test_recovery_rejection_remains_diagnosed_and_manually_retryable(tmp_path, monkeypatch, caplog, runtime, shape):
    def outputs(case):
        value = {**COMPARISON, 'stand': 'SENSITIVE_MODEL_DATA'} if case == 'schema' else COMPARISON
        return [contract.PROGRESS, envelope(shape, value)], envelope('bare', value)

    monkeypatch.setattr(contract, 'comparison_case', outputs)
    # The first attempt rejects an unknown field without publishing it; only the
    # explicit HTTP retry executes options again and saves exactly one comparison.
    contract._exercise(tmp_path, monkeypatch, caplog, runtime, 'schema')


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('shape', ['bare', 'json_fence', 'marked_fence'])
@pytest.mark.parametrize('equivalent', [True, False])
def test_recovered_terminal_must_match_stream(tmp_path, monkeypatch, caplog, runtime, shape, equivalent):
    value = {**COMPARISON, 'criteria': [*COMPARISON['criteria'], 'SENSITIVE_MODEL_DATA']}
    other = value if equivalent else {**value, 'recommendedOptionId': 'B'}
    monkeypatch.setattr(contract, 'comparison_case', lambda case: (
        [contract.PROGRESS, envelope('canonical', value)], envelope(shape, other),
    ))
    # Runner negotiates comparison_result_v1 and carries the mirror separately in
    # comparison.result; it must apply the same equivalence/publication barrier.
    contract._exercise(tmp_path, monkeypatch, caplog, runtime, 'success' if equivalent else 'conflict')


@pytest.mark.parametrize('runtime', ['cli', 'runner'])
@pytest.mark.parametrize('equivalent', [True, False])
def test_backend_never_chooses_between_recovered_stream_candidates(tmp_path, monkeypatch, caplog, runtime, equivalent):
    other = COMPARISON if equivalent else {**COMPARISON, 'recommendedOptionId': 'B'}
    monkeypatch.setattr(contract, 'comparison_case', lambda case: (
        [contract.PROGRESS, envelope('bare'), envelope('json_fence', other)], envelope('bare'),
    ))
    contract._exercise(tmp_path, monkeypatch, caplog, runtime, 'multiple')
