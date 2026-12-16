"""Remote control of a single, live Lacus capture."""
from __future__ import annotations

import time
from base64 import b64decode
from typing import Any, cast
from urllib.parse import urljoin
from uuid import UUID

from lookyloo_models import interactive_action
from requests import Session


class InteractiveError(RuntimeError):
    """The worker or API rejected a command, or the session ended."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class InteractiveClient:
    root_url: str
    session: Session

    def __init__(self) -> None:
        self._session_tokens: dict[str, str] = {}

    def _session_headers(self, uuid: str) -> dict[str, str]:
        token = self._session_tokens.get(uuid)
        return {'X-Lacus-Session': token} if token else {}

    def _interactive(self, uuid: str, operation: str = '', *,
                     body: dict[str, Any] | None = None, timeout: float = 10) -> dict[str, Any]:
        url = urljoin(self.root_url, f'interactive/{UUID(uuid)}')
        if operation:
            url += f'/{operation}'
        response = self.session.request('POST' if operation else 'GET', url, json=body,
                                        headers=self._session_headers(uuid), timeout=timeout,
                                        allow_redirects=False)
        if not 200 <= response.status_code < 300:
            try:
                error = response.json()
            except ValueError:
                error = {}
            message = error.get('error') or error.get('message') or response.reason
            raise InteractiveError(message, response.status_code)
        return response.json()

    def interactive_status(self, uuid: str) -> dict[str, Any]:
        return self._interactive(uuid)

    def _wait(self, uuid: str, status: str, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            metadata = self._interactive(uuid, timeout=min(remaining, 10))
            if metadata['status'] == status:
                return metadata
            if metadata['status'] in {'error', 'expired', 'aborted', 'stopped'}:
                raise InteractiveError(f"Session {uuid} ended with status {metadata['status']}")
            time.sleep(.1)
        raise TimeoutError(f'Session {uuid} did not reach {status} within {timeout}s')

    def wait_until_ready(self, uuid: str, *, timeout: float = 60) -> dict[str, Any]:
        """Wait for the worker to open the initial page."""
        return self._wait(uuid, 'ready', timeout)

    def finish(self, uuid: str, *, wait: bool = True, timeout: float = 60) -> dict[str, Any]:
        """Finalize the current page. By default get_capture can be called immediately afterwards."""
        reply = self._interactive(uuid, 'finish')
        return self._wait(uuid, 'stopped', timeout) if wait else reply

    def abort(self, uuid: str, *, wait: bool = True, timeout: float = 30) -> dict[str, Any]:
        """Cancel an unfinished capture without taking a snapshot."""
        reply = self._interactive(uuid, 'abort')
        return self._wait(uuid, 'aborted', timeout) if wait else reply

    def action(self, uuid: str, action: str, **params: Any) -> str | bytes | None:
        """Run one command. Optional command_id identifies a single operation across requests."""
        command = interactive_action.validate_python({'action': action, **params})
        payload = command.model_dump(mode='json', exclude_none=True)
        reply = self._interactive(uuid, 'action', body=payload, timeout=command.timeout_ms / 1000 + 5)
        if reply.get('command_id') != command.command_id or not reply.get('success'):
            raise InteractiveError('Unexpected command response')
        if reply.get('encoding') == 'base64':
            return b64decode(reply['result'], validate=True)
        return reply['result']

    def get_url(self, uuid: str) -> str:
        return cast(str, self.action(uuid, 'get_url'))

    def get_html(self, uuid: str) -> str:
        return cast(str, self.action(uuid, 'get_html'))

    def get_image(self, uuid: str, selector: str, *, timeout_ms: int = 10000) -> bytes:
        """Read the original image response from the browser, without fetching it again."""
        return cast(bytes, self.action(uuid, 'get_image', selector=selector, timeout_ms=timeout_ms))

    def screenshot(self, uuid: str, *, timeout_ms: int = 10000) -> bytes:
        """Viewport PNG in CSS pixels."""
        return cast(bytes, self.action(uuid, 'screenshot', timeout_ms=timeout_ms))

    def screenshot_element(self, uuid: str, selector: str, *, timeout_ms: int = 10000) -> bytes:
        """Element PNG in CSS pixels, including its border."""
        return cast(bytes, self.action(uuid, 'screenshot_element', selector=selector, timeout_ms=timeout_ms))

    def click(self, uuid: str, selector: str | None = None, *, x: float | None = None,
              y: float | None = None, timeout_ms: int = 10000, command_id: str | None = None) -> None:
        """Click the selector, a position in its PNG, or viewport coordinates if no selector."""
        params = {'command_id': command_id} if command_id is not None else {}
        self.action(uuid, 'click', selector=selector, x=x, y=y, timeout_ms=timeout_ms, **params)

    def goto(self, uuid: str, url: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'goto', url=url, timeout_ms=timeout_ms)

    def wait_for_selector(self, uuid: str, selector: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'wait_for_selector', selector=selector, timeout_ms=timeout_ms)

    def wait_for_url(self, uuid: str, url: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'wait_for_url', url=url, timeout_ms=timeout_ms)

    def fill(self, uuid: str, selector: str, value: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'fill', selector=selector, value=value, timeout_ms=timeout_ms)

    def check(self, uuid: str, selector: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'check', selector=selector, timeout_ms=timeout_ms)

    def hover(self, uuid: str, selector: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'hover', selector=selector, timeout_ms=timeout_ms)

    def press(self, uuid: str, key: str, *, selector: str | None = None, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'press', key=key, selector=selector, timeout_ms=timeout_ms)

    def reload(self, uuid: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'reload', timeout_ms=timeout_ms)

    def go_back(self, uuid: str, *, timeout_ms: int = 10000) -> None:
        self.action(uuid, 'go_back', timeout_ms=timeout_ms)

    def get_text(self, uuid: str, selector: str, *, timeout_ms: int = 10000) -> str:
        return cast(str, self.action(uuid, 'get_text', selector=selector, timeout_ms=timeout_ms))

    def get_attribute(self, uuid: str, selector: str, name: str, *, timeout_ms: int = 10000) -> str | None:
        return cast(str | None, self.action(uuid, 'get_attribute', selector=selector, name=name, timeout_ms=timeout_ms))
