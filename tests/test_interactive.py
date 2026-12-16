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

from pylacus import CaptureStatus, InteractiveError, PyLacus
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

    def open_session(self, lifetime: int = 60, *, path: str = '', device: str | None = None,
                     javascript: bool = False) -> str:
        client = self.client
        uid = client.enqueue(url=self.url + path, interactive=True, java_script_enabled=javascript, device_name=device,
                             general_timeout_in_sec=lifetime, browser=cast(BROWSER, os.environ.get('LACUS_BROWSER', 'chromium')))

        def close() -> None:
            if client.interactive_status(uid)['status'] in {'starting', 'ready'}:
                client.abort(uid, wait=False)
        self.addCleanup(close)
        client.wait_until_ready(uid, timeout=20)
        return uid

    def test_hidpi_image_points(self) -> None:
        devices = {'chromium': 'Desktop Chrome HiDPI', 'firefox': 'Desktop Firefox HiDPI', 'webkit': 'Desktop Safari'}
        device = devices[os.environ.get('LACUS_BROWSER', 'chromium')]
        uid = self.open_session(path='image', device=device, javascript=True)
        c = self.client
        # The source, CSS size and device pixel size are all different.
        self.assertEqual(c.get_image(uid, '#image'), SVG)
        png = c.screenshot_element(uid, '#image')
        self.assertEqual(struct.unpack('>II', png[16:24]), (248, 98))
        points = [[11, 12], [219, 82]]
        for x, y in points:
            c.click(uid, '#image', x=x, y=y)
        self.assertEqual(json.loads(c.get_text(uid, '#points')), [2, points])
        c.abort(uid)

    def test_round_trip(self) -> None:
        c = self.client
        uid = self.open_session()
        self.assertEqual(c.get_capture_status(uid), CaptureStatus.ONGOING)
        self.assertEqual(c.interactive_status(uid)['status'], 'ready')
        self.assertEqual(c.get_url(uid), self.url)
        html = c.get_html(uid)
        self.assertIn('Options', html)
        self.assertEqual(c.get_image(uid, '#preview'), SVG)
        self.assertEqual(c.get_attribute(uid, '#preview', 'src'), '/image.svg')
        self.assertTrue(c.screenshot(uid).startswith(b'\x89PNG'))
        png = c.screenshot_element(uid, '#options')
        # Browser engines round fractional screenshot edges outwards.
        width, height = struct.unpack('>II', png[16:24])
        self.assertIn(width, (168, 169))
        self.assertIn(height, (68, 69))
        decision = requests.post(self.url + 'analyze', files={'image': png}, data={'html': html}, timeout=3)
        decision.raise_for_status()
        for x, y in decision.json():
            c.click(uid, '#options', x=x, y=y)
        c.fill(uid, '#name', 'Hello')
        c.press(uid, 'End', selector='#name')
        c.press(uid, 'x')
        c.check(uid, '#gift')
        c.hover(uid, 'button')
        c.click(uid, 'button')
        c.wait_for_selector(uid, '#result')
        c.wait_for_url(uid, '**/result?**')
        self.assertEqual(json.loads(c.get_text(uid, '#result')),
                         {'extra': ['frame', 'wrap'], 'name': ['Hellox'], 'gift': ['on']})
        c.finish(uid)
        result = c.get_capture(uid)
        self.assertEqual(result['status'], CaptureStatus.DONE)
        self.assertIn('frame', result['html'] or '')
        self.assertTrue((result['png'] or b'').startswith(b'\x89PNG'))
        self.assertGreaterEqual(len((result['har'] or {})['log']['entries']), 3)
        self.assertEqual(requests.get(f'{self.api}/capture_result/{uid}', timeout=2).status_code, 403)
        with self.assertRaises(InteractiveError):
            c.click(uid, '#options')

    def test_validation_auth_and_duplicates(self) -> None:
        c = self.client
        uid = self.open_session()
        path = f'{self.api}/interactive/{uid}'
        for suffix in ('action', 'abort', 'finish'):
            self.assertEqual(requests.post(f'{path}/{suffix}', json={}, timeout=2).status_code, 403)
        self.assertEqual(requests.get(path, timeout=2).status_code, 403)
        for invalid in ({'action': 'click', 'x': 1}, {'action': 'evaluate'}, {'action': 'goto', 'url': 'file:///tmp'}):
            reply = requests.post(path + '/action', json=invalid, headers=c._session_headers(uid), timeout=2)
            self.assertEqual(reply.status_code, 400)
        headers = c._session_headers(uid)
        self.assertEqual(requests.get(path, headers=headers, timeout=2).headers['Cache-Control'], 'no-store')
        with self.assertRaises(ValidationError):
            c.click(uid, '#gift', x=1)
        c.click(uid, '#gift', command_id='click-once')
        with self.assertRaises(InteractiveError) as err:
            c.click(uid, '#gift', command_id='click-once')
        self.assertEqual(err.exception.status_code, 409)
        c.wait_for_selector(uid, '#gift:checked')
        with self.assertRaises(InteractiveError):
            c.click(uid, '#options', x=500, y=12)
        with self.assertRaises(InteractiveError) as err:
            c.wait_for_selector(uid, '#missing', timeout_ms=100)
        self.assertEqual(err.exception.status_code, 504)
        c.screenshot_element(uid, '#options')
        with self.assertRaises(InteractiveError):
            c.click(uid, '#options', x=1, y=1)  # Border is outside the clickable padding box.
        c.goto(uid, self.url + 'next')
        with self.assertRaises(InteractiveError):
            c.click(uid, '#options', x=54, y=34)
        c.reload(uid)
        c.go_back(uid)
        self.assertEqual(c.get_url(uid), self.url)
        c.abort(uid)
        self.assertIn('aborted', c.get_capture(uid)['error'] or '')

    def test_two_sessions_and_abort_during_wait(self) -> None:
        c = self.client
        first = self.open_session()
        second = self.open_session()
        self.assertNotEqual(first, second)
        wrong_session = requests.get(f'{self.api}/interactive/{first}', headers=c._session_headers(second), timeout=2)
        self.assertEqual(wrong_session.status_code, 403)
        # Both capture slots are busy. Cancellation must not depend on a free worker.
        queued = c.enqueue(url=self.url, interactive=True)
        self.assertEqual(c.get_capture_status(queued), CaptureStatus.QUEUED)
        self.assertEqual(c.abort(queued, timeout=3)['status'], 'aborted')
        self.assertEqual(c.get_capture_status(queued), CaptureStatus.DONE)
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(c.wait_for_selector, first, '#missing', timeout_ms=15000)
            self.assertEqual(c.get_text(second, 'h1'), 'Options')
            c.abort(first, timeout=5)
            with self.assertRaises(InteractiveError):
                pending.result(timeout=3)
        c.abort(second)

    def test_expiry(self) -> None:
        c = self.client
        uid = self.open_session(lifetime=12)
        for _ in range(130):
            if c.interactive_status(uid)['status'] == 'expired':
                break
            time.sleep(.1)
        self.assertEqual(c.interactive_status(uid)['status'], 'expired')
        self.assertIn('expired', c.get_capture(uid)['error'] or '')


if __name__ == '__main__':
    unittest.main()
