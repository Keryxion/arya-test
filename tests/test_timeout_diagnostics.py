"""Offline controls for bounded, private timeout evidence in public reports."""
from types import SimpleNamespace

import pytest

from arya_test.client import Client
from tests.conftest import pytest_terminal_summary


async def timeout_message(events, *, kind='set_wake_word', **kwargs):
    c = Client('ws://private-url', 'private-key')
    c.events.extend(events)
    with pytest.raises(TimeoutError) as exc:
        await c.wait(kind, timeout=0, **kwargs)
    return str(exc.value)


async def test_timeout_counts_only_events_after_offset_and_known_roles():
    message = await timeout_message([
        {'type': 'error'},  # earlier history is outside the wait
        {'type': 'transcript', 'role': 'user', 'text': 'private-text'},
        {'type': 'transcript', 'role': 'assistant'},
        {'type': 'transcript', 'role': 'private-role'},
        {'type': 'transcript', 'role': 'error'},  # not a protocol role
        {'type': 'user'}, {'type': 'assistant'},  # not protocol event types
        {'type': 'thinking'}, {'type': 'speaking'}, {'type': 'turn_done'},
        {'type': 'private-type'},
    ], after=1)
    assert 'events(after): user=1 assistant=1 thinking=1 speaking=1 interrupted=0 turn_done=1 set_wake_word=0 error=0' in message
    assert 'private' not in message


async def test_timeout_counts_requested_turn_without_revealing_ids():
    c = Client('ws://private-url', 'private-key')
    c.events.extend([
        {'type': 'turn_done', 'turn_id': 'private-other'},
        {'type': 'interrupted', 'turn_id': 'private-other'},
        {'type': 'speaking', 'turn_id': 'private-target'},
        {'type': 'turn_done', 'turn_id': 'private-target'},
        {'type': 'error', 'error': 'private-error'},  # no turn, outside scope
    ])
    with pytest.raises(TimeoutError) as exc:
        await c.wait('interrupted', turn_id='private-target', timeout=0)
    assert 'events(after,turn): user=0 assistant=0 thinking=0 speaking=1 interrupted=0 turn_done=1 set_wake_word=0 error=0' in str(exc.value)
    assert 'private' not in str(exc.value)


async def test_counts_are_bounded_and_never_serialize_frame_values():
    events = [{'type': 'thinking', 'text': 'private-key', 'url': 'ws://private-url',
               'turn_id': 'private-id', 'state': 'private-state', 'custom': 'private-custom'}] * 1200
    message = await timeout_message(events)
    assert 'thinking=999+' in message
    assert len(message) < 200
    assert 'private' not in message


@pytest.mark.parametrize('kind,seconds,fields', [
    ('set_wake_word', 120, {}), ('interrupted', 40, {'turn_id': 'private-id'}),
])
async def test_report_retains_stage_evidence_without_raw_frames(tmp_path, monkeypatch, kind, seconds, fields):
    monkeypatch.chdir(tmp_path)
    message = await timeout_message([
        {'type': 'transcript', 'role': 'user', 'text': 'private-utterance', 'turn_id': 'private-id'},
        {'type': 'transcript', 'role': 'assistant', 'text': 'private-reply', 'turn_id': 'private-id'},
        {'type': 'turn_done', 'turn_id': 'private-id'},
    ], kind=kind, **fields)
    # Both real failure messages must fit the report's 200-character reason.
    message = message.replace('after 0s', f'after {seconds}s')
    failure = SimpleNamespace(when='call', nodeid='test_wake', longrepr='TimeoutError: ' + message)
    pytest_terminal_summary(SimpleNamespace(stats={'failed': [failure]}), 1)
    report = (tmp_path / 'reports/summary.md').read_text()
    assert 'user=1 assistant=1' in report and 'turn_done=1 set_wake_word=0 error=0' in report
    assert 'private' not in report


async def test_diagnostics_preserve_success_and_original_failure():
    c = Client('ws://invalid', 'unused')
    event = {'type': 'turn_done', 'turn_id': 'target'}
    c.events.append(event)
    assert await c.wait('turn_done', turn_id='target', timeout=0) is event
    c.failure = AssertionError('original validation failure')
    with pytest.raises(AssertionError) as exc:
        await c.wait('interrupted', timeout=0)
    assert exc.value is c.failure
