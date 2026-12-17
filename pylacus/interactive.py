"""Remote control of a single, live Lacus capture."""
from __future__ import annotations

import time
from base64 import b64decode
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Self, cast, overload
from urllib.parse import urljoin
from uuid import UUID

from lookyloo_models import interactive_action

if TYPE_CHECKING:
    from .api import CaptureResponse, PyLacus


class InteractiveError(RuntimeError):
    """The worker or API rejected a command, or the session ended."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class InteractiveCapture:
    """One live browser page, created by PyLacus.interactive_capture()."""

    _TERMINAL = {'error', 'expired', 'aborted', 'stopped'}

    def __init__(self, client: PyLacus, uuid: str) -> None:
        if not client._session_headers(uuid):
            raise InteractiveError('This client does not own an interactive capture with that UUID')
        self._client = client
        self._uuid = uuid
        self._url = urljoin(client.root_url, f'interactive/{UUID(uuid)}')
        self._state = 'starting'
        self._expires_at: int | None = None
        self._result: CaptureResponse | None = None

    @property
    def uuid(self) -> str:
        """Capture ID for status checks and subsequent result retrieval."""
        return self._uuid

    @property
    def result(self) -> CaptureResponse | None:
        """Decoded capture after a successful finish, otherwise None."""
        return self._result

    @property
    def closed(self) -> bool:
        """Whether the session has ended or a close request was accepted."""
        return self._state in self._TERMINAL or self._state in {'finishing', 'aborting'}

    @property
    def expires_at(self) -> int | None:
        """Server deadline as a Unix timestamp, available once the worker starts."""
        return self._expires_at

    @property
    def remaining_time(self) -> float | None:
        """Estimated seconds left, or None before receiving a worker deadline."""
        if self.closed:
            return 0.0
        if self._expires_at is None:
            return None
        return max(0.0, self._expires_at - time.time())

    @property
    def is_expired(self) -> bool:
        """Whether the server reported expiry or the live deadline has passed."""
        return self._state == 'expired' or (not self.closed and self.remaining_time == 0)

    def __enter__(self) -> Self:
        try:
            self.wait_until_ready()
        except BaseException as exc:
            self._abort_safely(exc)
            raise
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if exc is not None:
            self._abort_safely(exc)
        elif self._state in {'error', 'expired'}:
            raise InteractiveError(f'Session {self.uuid} ended with status {self._state}')
        elif not self.closed:
            try:
                self.finish()
            except BaseException as failure:
                self._abort_safely(failure)
                raise

    def _abort_safely(self, exc: BaseException) -> None:
        if not self.closed:
            try:
                self.abort()
            except Exception as cleanup_error:
                exc.add_note(f'Could not abort interactive capture {self.uuid}: {cleanup_error}')

    def _ensure_open(self) -> None:
        # Only the worker can confirm expiry. The client clock may be skewed.
        if self.is_expired and not self.closed:
            self.status()
        if self.closed:
            raise InteractiveError(f'Session {self.uuid} is {self._state}', 409)

    def _request(self, operation: str = '', *, body: dict[str, Any] | None = None,
                 timeout: float = 10) -> dict[str, Any]:
        url = f'{self._url}/{operation}' if operation else self._url
        response = self._client.session.request('POST' if operation else 'GET', url, json=body,
                                                headers=self._client._session_headers(self.uuid),
                                                timeout=timeout, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            try:
                error = response.json()
            except ValueError:
                error = {}
            message = error.get('error') or error.get('message') or response.reason
            raise InteractiveError(message, response.status_code)
        return response.json()

    def status(self, *, timeout: float = 10) -> dict[str, Any]:
        """Refresh session status and the worker's absolute deadline."""
        metadata = self._request(timeout=timeout)
        self._state = metadata['status']
        if metadata.get('expires_at') is not None:
            self._expires_at = int(metadata['expires_at'])
        return metadata

    def _wait(self, status: str, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            metadata = self.status(timeout=min(remaining, 10))
            if self._state == status:
                return metadata
            if self._state in self._TERMINAL:
                raise InteractiveError(f'Session {self.uuid} ended with status {self._state}')
            time.sleep(min(.1, remaining))
        raise TimeoutError(f'Session {self.uuid} did not reach {status} within {timeout}s')

    def wait_until_ready(self, *, timeout: float = 60) -> dict[str, Any]:
        """Wait for the initial page. Entering a with block does this automatically."""
        self._ensure_open()
        return self._wait('ready', timeout)

    @overload
    def finish(self, *, wait: Literal[True] = True, timeout: float = 60) -> CaptureResponse: ...

    @overload
    def finish(self, *, wait: Literal[False], timeout: float = 60) -> None: ...

    def finish(self, *, wait: bool = True, timeout: float = 60) -> CaptureResponse | None:
        """Save the page once. By default wait for and cache the decoded result."""
        if self._state not in {'finishing', 'stopped'}:
            self._ensure_open()
            self._request('finish')
            self._state = 'finishing'
        if not wait:
            return None
        if self._state != 'stopped':
            self._wait('stopped', timeout)
        if self._result is None:
            self._result = self._client.get_capture(self.uuid)
        return self._result

    def abort(self, *, wait: bool = True, timeout: float = 30) -> None:
        """Cancel an unfinished capture without taking a snapshot."""
        if self._state not in {'aborting', 'aborted'}:
            self._ensure_open()
            self._request('abort')
            self._state = 'aborting'
        if wait and self._state != 'aborted':
            self._wait('aborted', timeout)

    def action(self, action: str, **params: Any) -> str | bytes | None:
        """Run one command. Optional command_id identifies a single operation across requests."""
        self._ensure_open()
        command = interactive_action.validate_python({'action': action, **params})
        payload = command.model_dump(mode='json', exclude_none=True)
        reply = self._request('action', body=payload, timeout=command.timeout_ms / 1000 + 5)
        if reply.get('command_id') != command.command_id or not reply.get('success'):
            raise InteractiveError('Unexpected command response')
        if reply.get('encoding') == 'base64':
            return b64decode(reply['result'], validate=True)
        return reply['result']

    def get_url(self) -> str:
        """Return the live page's current URL."""
        return cast(str, self.action('get_url'))

    def get_html(self) -> str:
        """Read the current DOM as HTML without closing the page."""
        return cast(str, self.action('get_html'))

    def get_image(self, selector: str, *, timeout_ms: int = 10000) -> bytes:
        """Read the original image response from the browser, without fetching it again."""
        return cast(bytes, self.action('get_image', selector=selector, timeout_ms=timeout_ms))

    def screenshot(self, *, timeout_ms: int = 10000) -> bytes:
        """Viewport PNG in CSS pixels."""
        return cast(bytes, self.action('screenshot', timeout_ms=timeout_ms))

    def screenshot_element(self, selector: str, *, timeout_ms: int = 10000) -> bytes:
        """Element PNG in CSS pixels, including its border."""
        return cast(bytes, self.action('screenshot_element', selector=selector, timeout_ms=timeout_ms))

    def click(self, selector: str | None = None, *, x: float | None = None,
              y: float | None = None, timeout_ms: int = 10000, command_id: str | None = None) -> None:
        """Click the selector, a position in its PNG, or viewport coordinates if no selector."""
        params = {'command_id': command_id} if command_id is not None else {}
        self.action('click', selector=selector, x=x, y=y, timeout_ms=timeout_ms, **params)

    def goto(self, url: str, *, timeout_ms: int = 10000) -> None:
        """Navigate this tab to an HTTP or HTTPS URL."""
        self.action('goto', url=url, timeout_ms=timeout_ms)

    def wait_for_selector(self, selector: str, *, timeout_ms: int = 10000) -> None:
        """Wait for a matching element to be visible."""
        self.action('wait_for_selector', selector=selector, timeout_ms=timeout_ms)

    def wait_for_url(self, url: str, *, timeout_ms: int = 10000) -> None:
        """Wait for the page to match a URL or Playwright glob pattern."""
        self.action('wait_for_url', url=url, timeout_ms=timeout_ms)

    def fill(self, selector: str, value: str, *, timeout_ms: int = 10000) -> None:
        """Replace an editable field's contents."""
        self.action('fill', selector=selector, value=value, timeout_ms=timeout_ms)

    def check(self, selector: str, *, timeout_ms: int = 10000) -> None:
        """Select a checkbox or radio button."""
        self.action('check', selector=selector, timeout_ms=timeout_ms)

    def hover(self, selector: str, *, timeout_ms: int = 10000) -> None:
        """Move the pointer over an element."""
        self.action('hover', selector=selector, timeout_ms=timeout_ms)

    def press(self, key: str, *, selector: str | None = None, timeout_ms: int = 10000) -> None:
        """Send a key or key combination, optionally focusing an element first."""
        self.action('press', key=key, selector=selector, timeout_ms=timeout_ms)

    def reload(self, *, timeout_ms: int = 10000) -> None:
        """Reload this tab."""
        self.action('reload', timeout_ms=timeout_ms)

    def go_back(self, *, timeout_ms: int = 10000) -> None:
        """Go back one entry in this tab's history."""
        self.action('go_back', timeout_ms=timeout_ms)

    def get_text(self, selector: str, *, timeout_ms: int = 10000) -> str:
        """Read the element's inner text."""
        return cast(str, self.action('get_text', selector=selector, timeout_ms=timeout_ms))

    def get_attribute(self, selector: str, name: str, *, timeout_ms: int = 10000) -> str | None:
        """Return the attribute value, or None when absent."""
        return cast(str | None, self.action('get_attribute', selector=selector, name=name, timeout_ms=timeout_ms))
