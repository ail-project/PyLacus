"""Run with LACUS_E2E=1 against isolated local processes and synthetic pages only."""
from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import requests
from pydantic import ValidationError

from pylacus import CaptureStatus, InteractiveCapture, InteractiveError, PyLacus
from pylacus.api import BROWSER

SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="60"><rect width="160" height="60" fill="blue"/></svg>'
IMAGE_PAGE = b"""<!doctype html><title>Image</title>
<div style="height:1300px"></div>
<img id="image" src="/image.svg" style="display:block;width:240px;height:90px;border:4px solid">
<pre id="points"></pre>
<script>
const points = [];
document.querySelector('#image').addEventListener('click', event => {
    const box = event.target.getBoundingClientRect();
    points.push([event.clientX - box.left, event.clientY - box.top]);
    document.querySelector('#points').textContent = JSON.stringify([devicePixelRatio, points]);
});
</script>"""
FORM = b"""<!doctype html><title>Order</title><h1>Options</h1>
<script>document.body.innerHTML="JS was enabled"</script>
<form action="/result">
<img id="preview" src="/image.svg">
<div style="height:1200px"></div>
<div id="options" style="position:relative;width:160px;height:60px;border:4px solid black">
<input type="checkbox" name="extra" value="frame" style="position:absolute;left:40px;top:20px;margin:0;width:20px;height:20px">
<input type="checkbox" name="extra" value="wrap" style="position:absolute;left:100px;top:20px;margin:0;width:20px;height:20px">
</div>
<input id="name" name="name"><input type="checkbox" id="gift" name="gift">
<button type="submit">Continue</button></form>"""


class Fixture(BaseHTTPRequestHandler):
    def send_body(self, body: bytes, mime: str = 'text/html') -> None:
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == '/image.svg':
            self.send_body(SVG, 'image/svg+xml')
        elif url.path == '/image':
            self.send_body(IMAGE_PAGE)
        elif url.path == '/result':
            data = parse_qs(url.query)
            self.send_body(f'<p id="result">{json.dumps(data)}</p>'.encode())
        else:
            self.send_body(FORM)

    def do_POST(self) -> None:
        # A local stand-in for the service called by the orchestrating script.
        data = self.rfile.read(int(self.headers['Content-Length']))
        if b'Options' not in data or b'\x89PNG' not in data:
            self.send_error(400)
            return
        self.send_body(b'[[54,34],[114,34]]', 'application/json')


@unittest.skipUnless(os.environ.get('LACUS_E2E'), 'requires sibling Lacus stack and a browser')
class LiveTest(unittest.TestCase):
    api: str
    url: str

    @classmethod
    def setUpClass(cls) -> None:
        root = Path(__file__).resolve().parents[2]
        server = root / 'lacus'
        bin_dir = server / '.venv/bin'
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        home = Path(tmp.name)
        for directory in ['config', 'cache', 'logs']:
            (home / directory).mkdir()
        for sample in (server / 'config').glob('*.json.sample'):
            shutil.copy(sample, home / 'config')
        settings = json.loads((home / 'config/generic.json.sample').read_text())
        # Only the private test instance is allowed to visit our loopback fixture.
        settings.update(allow_interactive=True, only_global_lookups=False, max_capture_time=90)
        (home / 'config/generic.json').write_text(json.dumps(settings))
        env = dict(os.environ, LACUS_HOME=str(home), PYTHONPATH=str(server),
                   GUNICORN_CMD_ARGS=f'--control-socket {home}/gunicorn.ctl')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            listen = f'127.0.0.1:{sock.getsockname()[1]}'
        cls.api = f'http://{listen}'

        def start(*args: str | Path) -> None:
            proc = subprocess.Popen(args, cwd=home, env=env)

            def stop() -> None:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            cls.addClassCleanup(stop)

        start(root / 'valkey/src/valkey-server', '--port', '0', '--save', '',
              '--unixsocket', home / 'cache/cache.sock', '--loglevel', 'warning')
        start(bin_dir / 'gunicorn', '-w', '2', '--timeout', '90', '-b', listen, 'website.web:app')
        start(bin_dir / 'capture_manager')
        for _ in range(100):
            try:
                if requests.get(cls.api + '/redis_up', timeout=1).json() is True:
                    break
            except requests.RequestException:
                pass
            time.sleep(.1)
        else:
            raise RuntimeError('Test API failed to start')
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
        cls.addClassCleanup(httpd.server_close)
        cls.addClassCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{httpd.server_port}/'

    def setUp(self) -> None:
        self.client = PyLacus(self.api)
        self.addCleanup(self.client.session.close)

    def session(self, lifetime: int | None = None, *, path: str = '', device: str | None = None,
                javascript: bool = False) -> InteractiveCapture:
        capture = self.client.interactive_capture(
            url=self.url + path, java_script_enabled=javascript, device_name=device,
            general_timeout_in_sec=lifetime, browser=cast(BROWSER, os.environ.get('LACUS_BROWSER', 'chromium')))

        def close() -> None:
            if not capture.closed and capture.status()['status'] in {'starting', 'ready'}:
                capture.abort(wait=False)
        self.addCleanup(close)
        return capture

    def test_hidpi_image_points(self) -> None:
        devices = {'chromium': 'Desktop Chrome HiDPI', 'firefox': 'Desktop Firefox HiDPI', 'webkit': 'Desktop Safari'}
        device = devices[os.environ.get('LACUS_BROWSER', 'chromium')]
        with self.session(path='image', device=device, javascript=True) as capture:
            # The source, CSS size and device pixel size are all different.
            self.assertEqual(capture.get_image('#image'), SVG)
            png = capture.screenshot_element('#image')
            self.assertEqual(struct.unpack('>II', png[16:24]), (248, 98))
            points = [[11, 12], [219, 82]]
            for x, y in points:
                capture.click('#image', x=x, y=y)
            self.assertEqual(json.loads(capture.get_text('#points')), [2, points])
            capture.abort()

        self.assertIsNone(capture.result)
        self.assertEqual(capture.status()['status'], 'aborted')

    def test_round_trip(self) -> None:
        started = time.time()
        with self.session(lifetime=300) as capture:
            self.assertIsNotNone(capture.expires_at)
            # The worker caps a requested 300s at this instance's 90s maximum.
            self.assertGreaterEqual(capture.expires_at or 0, int(started) + 90)
            self.assertLessEqual(capture.expires_at or 0, int(time.time()) + 90)
            remaining = capture.remaining_time
            self.assertFalse(capture.is_expired)
            self.assertEqual(self.client.get_capture_status(capture.uuid), CaptureStatus.ONGOING)
            self.assertEqual(capture.status()['status'], 'ready')
            self.assertEqual(capture.get_url(), self.url)
            html = capture.get_html()
            self.assertIn('Options', html)
            self.assertEqual(capture.get_image('#preview'), SVG)
            self.assertEqual(capture.get_attribute('#preview', 'src'), '/image.svg')
            self.assertTrue(capture.screenshot().startswith(b'\x89PNG'))
            png = capture.screenshot_element('#options')
            # Browser engines round fractional screenshot edges outwards.
            width, height = struct.unpack('>II', png[16:24])
            self.assertIn(width, (168, 169))
            self.assertIn(height, (68, 69))
            decision = requests.post(self.url + 'analyze', files={'image': png}, data={'html': html}, timeout=3)
            decision.raise_for_status()
            for x, y in decision.json():
                capture.click('#options', x=x, y=y)
            capture.fill('#name', 'Hello')
            capture.press('End', selector='#name')
            capture.press('x')
            capture.check('#gift')
            capture.hover('button')
            capture.click('button')
            capture.wait_for_selector('#result')
            capture.wait_for_url('**/result?**')
            self.assertEqual(json.loads(capture.get_text('#result')),
                             {'extra': ['frame', 'wrap'], 'name': ['Hellox'], 'gift': ['on']})
            self.assertLess(capture.remaining_time or 0, remaining or 0)
        self.assertTrue(capture.closed)
        self.assertFalse(capture.is_expired)
        self.assertEqual(capture.remaining_time, 0)
        result = capture.result
        assert result is not None
        self.assertIs(capture.finish(), result)
        self.assertEqual(result['status'], CaptureStatus.DONE)
        self.assertIn('frame', result['html'] or '')
        self.assertTrue((result['png'] or b'').startswith(b'\x89PNG'))
        self.assertGreaterEqual(len((result['har'] or {})['log']['entries']), 3)
        self.assertEqual(requests.get(f'{self.api}/capture_result/{capture.uuid}', timeout=2).status_code, 403)
        with self.assertRaises(InteractiveError):
            capture.click('#options')

    def test_validation_auth_and_duplicates(self) -> None:
        capture = self.session()
        capture.wait_until_ready(timeout=20)
        path = f'{self.api}/interactive/{capture.uuid}'
        for suffix in ('action', 'abort', 'finish'):
            self.assertEqual(requests.post(f'{path}/{suffix}', json={}, timeout=2).status_code, 403)
        self.assertEqual(requests.get(path, timeout=2).status_code, 403)
        for invalid in ({'action': 'click', 'x': 1}, {'action': 'evaluate'}, {'action': 'goto', 'url': 'file:///tmp'}):
            reply = requests.post(path + '/action', json=invalid, headers=self.client._session_headers(capture.uuid), timeout=2)
            self.assertEqual(reply.status_code, 400)
        headers = self.client._session_headers(capture.uuid)
        self.assertEqual(requests.get(path, headers=headers, timeout=2).headers['Cache-Control'], 'no-store')
        with self.assertRaises(ValidationError):
            capture.click('#gift', x=1)
        capture.click('#gift', command_id='click-once')
        with self.assertRaises(InteractiveError) as err:
            capture.click('#gift', command_id='click-once')
        self.assertEqual(err.exception.status_code, 409)
        capture.wait_for_selector('#gift:checked')
        with self.assertRaises(InteractiveError):
            capture.click('#options', x=500, y=12)
        with self.assertRaises(InteractiveError) as err:
            capture.wait_for_selector('#missing', timeout_ms=100)
        self.assertEqual(err.exception.status_code, 504)
        capture.screenshot_element('#options')
        with self.assertRaises(InteractiveError):
            capture.click('#options', x=1, y=1)  # Border is outside the clickable padding box.
        capture.goto(self.url + 'next')
        with self.assertRaises(InteractiveError):
            capture.click('#options', x=54, y=34)
        capture.reload()
        capture.go_back()
        self.assertEqual(capture.get_url(), self.url)
        capture.abort()
        self.assertIn('aborted', self.client.get_capture(capture.uuid)['error'] or '')

    def test_two_sessions_and_abort_during_wait(self) -> None:
        first = self.session()
        second = self.session()
        first.wait_until_ready(timeout=25)
        second.wait_until_ready(timeout=25)
        self.assertNotEqual(first.uuid, second.uuid)
        wrong_session = requests.get(f'{self.api}/interactive/{first.uuid}',
                                     headers=self.client._session_headers(second.uuid), timeout=2)
        self.assertEqual(wrong_session.status_code, 403)
        # Both capture slots are busy. Cancellation must not depend on a free worker.
        queued = self.session()
        self.assertEqual(self.client.get_capture_status(queued.uuid), CaptureStatus.QUEUED)
        self.assertIsNone(queued.status().get('expires_at'))
        self.assertIsNone(queued.remaining_time)
        queued.abort(timeout=3)
        self.assertEqual(queued.status()['status'], 'aborted')
        self.assertEqual(self.client.get_capture_status(queued.uuid), CaptureStatus.DONE)
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(first.wait_for_selector, '#missing', timeout_ms=15000)
            self.assertEqual(second.get_text('h1'), 'Options')
            first.abort(timeout=5)
            with self.assertRaises(InteractiveError):
                pending.result(timeout=3)
        second.abort()

    def test_expiry(self) -> None:
        with self.assertRaisesRegex(InteractiveError, 'expired'):
            with self.session(lifetime=12) as capture:
                self.assertGreater(capture.remaining_time or 0, 0)
                self.assertLessEqual(capture.remaining_time or 0, 12)
                deadline = capture.expires_at
                capture.get_html()
                self.assertEqual(capture.status()['expires_at'], deadline)
                # The worker must close the page while the caller is idle.
                time.sleep((capture.remaining_time or 0) + 1.5)
                self.assertTrue(capture.is_expired)
                self.assertEqual(capture.remaining_time, 0)
                for _ in range(50):
                    if capture.status()['status'] == 'expired':
                        break
                    time.sleep(.1)
                self.assertEqual(capture.status()['status'], 'expired')
        self.assertIn('expired', self.client.get_capture(capture.uuid)['error'] or '')

    def test_exception_aborts(self) -> None:
        with self.assertRaisesRegex(ValueError, 'analysis failed'):
            with self.session() as capture:
                capture.click('#gift')
                raise ValueError('analysis failed')
        self.assertIsNone(capture.result)
        self.assertEqual(capture.status()['status'], 'aborted')
        self.assertIn('aborted', self.client.get_capture(capture.uuid)['error'] or '')

    def test_explicit_finish(self) -> None:
        with self.session() as capture:
            capture.click('button')
            capture.wait_for_selector('#result')
            result = capture.finish()
            self.assertEqual(result['status'], CaptureStatus.DONE)
        self.assertIs(capture.result, result)
        self.assertEqual(capture.status()['status'], 'stopped')


if __name__ == '__main__':
    unittest.main()
