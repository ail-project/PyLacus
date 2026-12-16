"""Client lifecycle tests without Valkey, browsers or a server."""
from __future__ import annotations

import json
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
import requests
from lookyloo_models import CaptureSettingsError

from pylacus import CaptureSettings, InteractiveCapture, InteractiveError, PyLacus


@pytest.fixture
def client() -> PyLacus:
    client = PyLacus('http://example.test')
    session = Mock(spec=requests.Session)
    session.post.return_value = Mock(ok=True, headers={'X-Lacus-Session': 'private'})
    session.post.return_value.json.return_value = str(uuid4())
    client.session = session
    return client


def test_separate_interactive_methods(client: PyLacus) -> None:
    for name in ('click', 'goto', 'get_html', 'action', 'finish', 'abort', 'wait_until_ready'):
        assert not hasattr(client, name)
    uid = client.enqueue(url='https://example.test')
    assert isinstance(uid, str)
    assert not client._session_headers(uid)
    with pytest.raises(InteractiveError):
        InteractiveCapture(client, uid)


def test_settings_and_session_token(client: PyLacus) -> None:
    settings = CaptureSettings(url='https://example.test', java_script_enabled=False)
    with patch.object(client.session, 'post', wraps=client.session.post) as post:
        capture = client.interactive_capture(settings=settings, general_timeout_in_sec=120)
    assert isinstance(capture, InteractiveCapture)
    assert not settings.interactive and settings.general_timeout_in_sec is None
    wire = json.loads(post.call_args.kwargs['data'])
    assert wire['interactive'] and not wire['java_script_enabled']
    assert wire['general_timeout_in_sec'] == 120
    assert client._session_headers(capture.uuid) == {'X-Lacus-Session': 'private'}
    with pytest.raises(CaptureSettingsError):
        client.interactive_capture(url=settings.url, general_timeout_in_sec=0)
    with pytest.raises(CaptureSettingsError):
        client.interactive_capture(settings={'url': settings.url, 'remote_headfull': True})


def test_deadline_and_cached_remaining_time(client: PyLacus) -> None:
    capture = client.interactive_capture(url='https://example.test')
    assert capture.expires_at is None and capture.remaining_time is None
    assert not capture.is_expired
    with patch.object(capture, '_request', side_effect=[
            {'status': 'ready', 'expires_at': 750}, {'status': 'expired', 'expires_at': 750}
    ]) as request, patch('pylacus.interactive.time.time', return_value=700) as clock:
        capture.wait_until_ready()
        assert capture.expires_at == 750
        assert capture.remaining_time == 50
        clock.return_value = 755
        assert capture.remaining_time == 0
        assert capture.is_expired
        assert request.call_count == 1
        with pytest.raises(InteractiveError, match='expired'):
            capture.click('button')
        assert capture.closed
        assert request.call_count == 2


def test_failed_entry_attempts_abort(client: PyLacus) -> None:
    capture = client.interactive_capture(url='https://example.test')
    with patch.object(capture, 'wait_until_ready', side_effect=TimeoutError('startup')), \
            patch.object(capture, 'abort') as abort, pytest.raises(TimeoutError, match='startup'):
        with capture:
            pytest.fail('must not enter the block')
    abort.assert_called_once_with()


def test_cleanup_failure_preserves_caller_exception(client: PyLacus) -> None:
    capture = client.interactive_capture(url='https://example.test')
    with patch.object(capture, 'wait_until_ready'), \
            patch.object(capture, 'abort', side_effect=requests.ConnectionError('offline')), \
            pytest.raises(ValueError, match='analysis failed') as failure:
        with capture:
            raise ValueError('analysis failed')
    assert 'offline' in failure.value.__notes__[0]


def test_early_return_finishes_once(client: PyLacus) -> None:
    capture = client.interactive_capture(url='https://example.test')

    def leave_early() -> None:
        with capture:
            return

    with patch.object(capture, '_request', side_effect=[
            {'status': 'ready'}, {'status': 'finishing'}, {'status': 'stopped'}
    ]) as request, patch.object(client, 'get_capture', return_value={'html': 'saved'}) as get_capture:
        leave_early()
        assert capture.closed
        assert capture.finish() is capture.result
        assert capture.result == {'html': 'saved'}
        assert request.call_count == 3
        get_capture.assert_called_once_with(capture.uuid)


def test_failed_finish_attempts_abort(client: PyLacus) -> None:
    capture = client.interactive_capture(url='https://example.test')
    with patch.object(capture, '_request', side_effect=[
            {'status': 'ready'}, requests.ConnectionError('offline'), {'status': 'aborting'}, {'status': 'aborted'}
    ]) as request, pytest.raises(requests.ConnectionError, match='offline'):
        with capture:
            pass
    assert request.call_args_list[2].args == ('abort',)
    assert capture.closed and capture.result is None


def test_explicit_background_finish_is_never_replayed(client: PyLacus) -> None:
    capture = client.interactive_capture(url='https://example.test')
    with patch.object(capture, '_request', side_effect=[
            {'status': 'ready'}, {'status': 'finishing'}, {'status': 'stopped'}
    ]) as request, patch.object(client, 'get_capture', return_value={'html': 'saved'}):
        with capture:
            capture.finish(wait=False)
        assert capture.closed and capture.result is None
        assert capture.finish() == {'html': 'saved'}
        assert request.call_count == 3
