#!/usr/bin/env python3

from __future__ import annotations

from base64 import b64decode
from datetime import datetime, date
from enum import IntEnum, unique
from importlib.metadata import version
from pathlib import PurePosixPath
from typing import Literal, Any, TypedDict, overload, cast
from urllib.parse import urljoin, urlparse

import requests

from pydantic import ValidationError
from urllib3.util import Retry
from requests.adapters import HTTPAdapter

from lookyloo_models import (Cookie, CaptureSettings, HttpCredentialsSettings,
                             GeolocationSettings, ViewportSettings, CaptureSettingsError,
                             ProxySettings, StorageStateSettings)

from .interactive import InteractiveCapture, InteractiveError

BROWSER = Literal['chromium', 'firefox', 'webkit']


@unique
class SessionStatus(IntEnum):
    '''The status of an remote headed session'''
    UNKNOWN = -1
    STARTING = 0
    READY = 1
    ERROR = 2
    STOPPED = 3
    EXPIRED = 4
    CAPTURE_REQUESTED = 5


class RemoteHeadedSessionResponse(TypedDict, total=False):
    '''Response from the remote headed session status and finish endpoints.'''
    uuid: str
    status: str
    raw_status: int
    finish_requested: bool
    view_url: str | None
    created_at: int
    expires_at: int
    error: str | None


class FramesResponse(TypedDict, total=False):

    name: str
    url: str
    content: str | None
    children: list[FramesResponse] | None


@unique
class CaptureStatus(IntEnum):
    '''The status of the capture'''
    UNKNOWN = -1
    QUEUED = 0
    DONE = 1
    ONGOING = 2


class CaptureResponse(TypedDict, total=False):
    '''A capture made by Lacus. With the base64 encoded image and downloaded file decoded to bytes.'''

    status: int
    last_redirected_url: str | None
    har: dict[str, Any] | None
    cookies: list[dict[str, Any]] | None
    storage: dict[str, Any] | None
    error: str | None
    html: str | None
    frames: FramesResponse | None
    png: bytes | None
    downloaded_filename: str | None
    downloaded_file: bytes | None
    video_filename: str | None
    video_file: bytes | None
    children: list[Any] | None
    runtime: float | None
    potential_favicons: set[bytes] | None
    trusted_timestamps: dict[str, str] | None
    console_messages: list[dict[str, str | int | float]] | None
    javascript_context: dict[str, str] | None


class CaptureResponseJson(TypedDict, total=False):
    '''A capture made by Lacus. With the base64 encoded image and downloaded file *not* decoded.'''

    status: int
    last_redirected_url: str | None
    har: dict[str, Any] | None
    cookies: list[dict[str, Any]] | None
    storage: dict[str, Any] | None
    error: str | None
    html: str | None
    frames: FramesResponse | None
    png: str | None
    downloaded_filename: str | None
    downloaded_file: str | None
    video_filename: str | None
    video_file: str | None
    children: list[Any] | None
    runtime: float | None
    potential_favicons: list[str] | None
    trusted_timestamps: dict[str, str] | None
    console_messages: list[dict[str, str | int | float]] | None
    javascript_context: dict[str, str] | None


class PyLacus:

    def __init__(self, root_url: str, useragent: str | None=None,
                 *, proxies: dict[str, str] | None=None) -> None:
        '''Query a specific instance.

        :param root_url: URL of the instance to query.
        :param useragent: The User Agent used by requests to run the HTTP requests against Lacus, it is *not* passed to the captures.
        :param proxies: The proxies to use to connect to lacus (not the ones given to the capture itself) - More details: https://requests.readthedocs.io/en/latest/user/advanced/#proxies
        '''
        self._session_tokens: dict[str, str] = {}
        self.root_url = root_url

        if not urlparse(self.root_url).scheme:
            self.root_url = 'http://' + self.root_url
        if not self.root_url.endswith('/'):
            self.root_url += '/'
        self.session = requests.session()
        self.session.headers['user-agent'] = useragent if useragent else f'PyLacus / {version("pylacus")}'
        if proxies:
            self.session.proxies.update(proxies)
        retries = Retry(total=5, backoff_factor=0.1, status_forcelist=[500, 502, 503, 504])
        self.session.mount('http://', HTTPAdapter(max_retries=retries))

    @property
    def is_up(self) -> bool:
        '''Test if the given instance is accessible'''
        try:
            r = self.session.head(self.root_url, timeout=2.0)
        except requests.exceptions.ConnectionError:
            return False
        return r.status_code == 200

    def redis_up(self) -> dict[str, Any]:
        '''Check if redis is up and running'''
        r = self.session.get(urljoin(self.root_url, 'redis_up'))
        return r.json()

    def _session_headers(self, uuid: str) -> dict[str, str]:
        token = self._session_tokens.get(uuid)
        return {'X-Lacus-Session': token} if token else {}

    def interactive_capture(self, *, url: str | None = None,
                            general_timeout_in_sec: int | None = None,
                            settings: CaptureSettings | dict[str, Any] | None = None,
                            **options: Any) -> InteractiveCapture:
        """Enqueue one live page with the same options as enqueue.

        Use a with block for automatic waiting, finalization and cancellation.
        The worker limits the lifetime to the smaller of the requested timeout
        (default 300 seconds) and the configured server maximum.
        """
        if settings is not None:
            if url is not None or options:
                raise TypeError('Pass settings or individual capture options, not both')
            # Validate the interactive constraints even for a prebuilt settings object.
            values = settings.model_dump() if isinstance(settings, CaptureSettings) else dict(settings)
            if general_timeout_in_sec is not None:
                values['general_timeout_in_sec'] = general_timeout_in_sec
            uuid = self.enqueue(settings={**values, 'interactive': True})
        else:
            uuid = self.enqueue(url=url, general_timeout_in_sec=general_timeout_in_sec,
                                interactive=True, **options)
        return InteractiveCapture(self, uuid)

    @overload
    def enqueue(self, *, settings: CaptureSettings | dict[str, Any] | None=None) -> str:
        ...

    @overload
    def enqueue(self, *,
                url: str | None=None,
                document_name: str | None=None, document: str | None=None,
                depth: int=0,
                browser: BROWSER | None=None, device_name: str | None=None,
                user_agent: str | None=None,
                proxy: ProxySettings | str | dict[str, str] | None=None,
                general_timeout_in_sec: int | None=None,
                cookies: str | dict[str, str] | list[dict[str, Any]] | list[Cookie] | None=None,
                storage: StorageStateSettings | str | dict[str, Any] | None=None,
                headers: str | dict[str, str] | None=None,
                http_credentials: dict[str, str] | HttpCredentialsSettings | None=None,
                geolocation: dict[str, str | int | float] | GeolocationSettings | None=None,
                timezone_id: str | None=None,
                locale: str | None=None,
                color_scheme: Literal['dark', 'light', 'no-preference', 'null'] | None=None,
                java_script_enabled: bool=True,
                viewport: dict[str, int | str] | ViewportSettings | None=None,
                referer: str | None=None,
                with_screenshot: bool=True,
                with_favicon: bool=False,
                with_video: bool=False,
                with_trusted_timestamps: bool=False,
                allow_tracking: bool=False,
                headless: bool=True,
                remote_headfull: bool=False,
                interactive: bool=False,
                init_script: str | None=None,
                rendered_hostname_only: bool=True,
                force: bool=False,
                recapture_interval: int=300,
                final_wait: int=5,
                priority: int=0,
                max_retries: int | None=None,
                uuid: str | None=None,
                ) -> str:
        ...

    def enqueue(self, *,
                settings: CaptureSettings | dict[str, Any] | None=None,
                url: str | None=None,
                document_name: str | None=None, document: str | None=None,
                depth: int=0,
                browser: BROWSER | None=None, device_name: str | None=None,
                user_agent: str | None=None,
                proxy: ProxySettings | str | dict[str, str] | None=None,
                general_timeout_in_sec: int | None=None,
                cookies: str | dict[str, str] | list[dict[str, Any]] | list[Cookie] | None=None,
                storage: StorageStateSettings | str | dict[str, Any] | None=None,
                headers: str | dict[str, str] | None=None,
                http_credentials: dict[str, str] | HttpCredentialsSettings | None=None,
                geolocation: dict[str, str | int | float] | GeolocationSettings | None=None,
                timezone_id: str | None=None,
                locale: str | None=None,
                color_scheme: Literal['dark', 'light', 'no-preference', 'null'] | None=None,
                java_script_enabled: bool=True,
                viewport: dict[str, str | int] | ViewportSettings | None=None,
                referer: str | None=None,
                with_screenshot: bool=True,
                with_favicon: bool=False,
                with_video: bool=False,
                with_trusted_timestamps: bool=False,
                allow_tracking: bool=False,
                headless: bool=True,
                remote_headfull: bool=False,
                interactive: bool=False,
                init_script: str | None=None,
                rendered_hostname_only: bool=True,
                force: bool=False,
                recapture_interval: int=300,
                final_wait: int=5,
                priority: int=0,
                max_retries: int | None=None,
                uuid: str | None=None,
                ) -> str:
        '''Submit a new capture. Pass a typed dictionary or any of the relevant settings, get the UUID.'''
        if not settings:
            settings = {'depth': depth, 'rendered_hostname_only': rendered_hostname_only,
                        'url': url, 'document_name': document_name, 'document': document,
                        'browser': browser, 'device_name': device_name,
                        'user_agent': user_agent, 'proxy': proxy,
                        'general_timeout_in_sec': general_timeout_in_sec,
                        'cookies': cookies, 'storage': storage, 'headers': headers,
                        'http_credentials': http_credentials, 'geolocation': geolocation,
                        'timezone_id': timezone_id, 'locale': locale,
                        'color_scheme': color_scheme, 'java_script_enabled': java_script_enabled,
                        'viewport': viewport, 'referer': referer,
                        'with_screenshot': with_screenshot, 'with_favicon': with_favicon,
                        'with_video': with_video,
                        'with_trusted_timestamps': with_trusted_timestamps,
                        'allow_tracking': allow_tracking, 'final_wait': final_wait,
                        'headless': headless, 'remote_headfull': remote_headfull,
                        'init_script': init_script, 'interactive': interactive,
                        'max_retries': max_retries, 'force': force,
                        'recapture_interval': recapture_interval,
                        'priority': priority, 'uuid': uuid
                        }
        if isinstance(settings, dict):
            try:
                to_enqueue = CaptureSettings.model_validate(settings)
            except ValidationError as e:
                raise CaptureSettingsError('Invalid settings', e)
        else:
            to_enqueue = settings
        r = self.session.post(urljoin(self.root_url, 'enqueue'), data=to_enqueue.model_dump_json(exclude_none=True),
                              timeout=30 if to_enqueue.interactive else None, allow_redirects=not to_enqueue.interactive)
        if to_enqueue.interactive:
            if not r.ok or 'X-Lacus-Session' not in r.headers:
                raise InteractiveError('Interactive enqueue failed. Check server support, allow_interactive and capture settings.', r.status_code)
            capture_id: str = r.json()
            self._session_tokens[capture_id] = r.headers['X-Lacus-Session']
            return capture_id
        return r.json()

    def get_capture_status(self, uuid: str) -> CaptureStatus:
        '''Get the status of the capture.'''
        r = self.session.get(urljoin(self.root_url, str(PurePosixPath('capture_status', uuid))),
                             headers=self._session_headers(uuid), allow_redirects=uuid not in self._session_tokens,
                             timeout=30 if uuid in self._session_tokens else None)
        r.raise_for_status()
        return r.json()

    def get_remote_headed_session(self, uuid: str) -> RemoteHeadedSessionResponse:
        '''Get the status and public view details for a remote headfull capture session.'''
        r = self.session.get(urljoin(self.root_url, str(PurePosixPath('interactive', uuid))))
        return r.json()

    def finish_remote_headed_session(self, uuid: str) -> RemoteHeadedSessionResponse:
        '''Request a final capture of the current page for a remote headed session.'''
        r = self.session.post(urljoin(self.root_url, str(PurePosixPath('interactive', uuid, 'finish'))))
        return r.json()

    def _decode_response(self, capture: CaptureResponseJson) -> CaptureResponse:
        decoded_capture = cast(CaptureResponse, capture)
        if capture.get('png') and capture['png']:
            decoded_capture['png'] = b64decode(capture['png'])
        if capture.get('downloaded_file') and capture['downloaded_file']:
            decoded_capture['downloaded_file'] = b64decode(capture['downloaded_file'])
        if capture.get('video_file') and capture['video_file']:
            decoded_capture['video_file'] = b64decode(capture['video_file'])
        if capture.get('potential_favicons') and capture['potential_favicons']:
            decoded_capture['potential_favicons'] = {b64decode(f) for f in capture['potential_favicons']}
        if capture.get('children') and capture['children']:
            for child in capture['children']:
                child = self._decode_response(child)
        return decoded_capture

    @overload
    def get_capture(self, uuid: str, *, decode: Literal[True]=True) -> CaptureResponse:
        ...

    @overload
    def get_capture(self, uuid: str, *, decode: Literal[False]) -> CaptureResponseJson:
        ...

    def get_capture(self, uuid: str, *, decode: bool=True) -> CaptureResponse | CaptureResponseJson:
        '''Get the the capture, with the screenshot, downloaded, and video file decoded to bytes or base64 encoded.'''
        r = self.session.get(urljoin(self.root_url, str(PurePosixPath('capture_result', uuid))),
                             headers=self._session_headers(uuid), allow_redirects=uuid not in self._session_tokens,
                             timeout=30 if uuid in self._session_tokens else None)
        r.raise_for_status()
        response: CaptureResponseJson = r.json()
        if not decode:
            return response
        return self._decode_response(response)

    def push_capture(self, uuid: str, push_to: str) -> dict[str, Any]:
        '''Push the capture to a specific endpoint.

        :param uuid: UUID of the capture to push (in the lacus instance you are querying).
        :param push_to: Endpoint to push the results of the capture to.
        '''
        results = self.get_capture(uuid, decode=False)
        response = requests.post(push_to, json=results)
        return response.json()

    # # Stats and status of the lacus instance

    def daily_stats(self, d: str | date | datetime | None=None, /, *, cardinality_only: bool=True) -> dict[str, Any]:
        '''Get the stats for a specific day (only the last few days are stored in lacus).

        :param cardinality_only: If True, only return the number of entries in each list (captures, retries, failed retries), instead of the URLs.
        '''
        if cardinality_only:
            url_path = PurePosixPath('daily_stats')
        else:
            url_path = PurePosixPath('daily_stats_details')

        if d:
            if isinstance(d, (date, datetime)):
                url_path /= d.isoformat()
            else:
                url_path /= d

        r = self.session.get(urljoin(self.root_url, str(url_path)))
        return r.json()

    def db_status(self) -> dict[str, Any]:
        '''Gets the database status (number of keys, memory usage)'''
        r = self.session.get(urljoin(self.root_url, 'db_status'))
        return r.json()

    def ongoing_captures(self, *, with_settings: bool=False) -> list[dict[str, Any]]:
        r = self.session.get(urljoin(self.root_url, 'ongoing_captures'),
                             params={'with_settings': True} if with_settings else {})
        return r.json()

    def enqueued_captures(self, *, with_settings: bool=False) -> list[dict[str, Any]]:
        r = self.session.get(urljoin(self.root_url, 'enqueued_captures'),
                             params={'with_settings': True} if with_settings else {})
        return r.json()

    def status(self) -> dict[str, Any]:
        '''Get the status of the instance.'''
        r = self.session.get(urljoin(self.root_url, 'lacus_status'))
        return r.json()

    def is_busy(self) -> bool:
        '''Check if the instance is busy.'''
        r = self.session.get(urljoin(self.root_url, 'is_busy'))
        return r.json()

    def proxies(self) -> dict[str, Any]:
        '''Get the proxies enabled on the instance.'''
        r = self.session.get(urljoin(self.root_url, 'proxies'))
        return r.json()

    def playwright_devices(self) -> dict[str, Any]:
        '''Get the proxies enabled on the instance.'''
        r = self.session.get(urljoin(self.root_url, 'playwright_devices'))
        return r.json()

    def settings(self) -> dict[str, str | bool | int]:
        """The public settings for the instance"""
        r = self.session.get(urljoin(self.root_url, 'settings'))
        return r.json()
