# Python client and module for Lacus

Use this module to interact with a [Lacus](https://github.com/ail-project/lacus) instance.

## Installation

```bash
pip install pylacus
```

## Usage

### Command line

You can use the `pylacus` command:

```bash
$ pylacus -h
usage: pylacus [-h] --url-instance URL_INSTANCE [--redis_up] {enqueue,status,result} ...

Query a Lacus instance.

positional arguments:
  {enqueue,status,result}
                        Available commands
    enqueue             Enqueue a url for capture
    status              Get status of a capture
    result              Get result of a capture.

options:
  -h, --help            show this help message and exit
  --url-instance URL_INSTANCE
                        URL of the instance.
  --redis_up            Check if redis is up.

```

### Library

See [API Reference](https://pylacus.readthedocs.io/en/latest/api_reference.html)

# Example

## Enqueue

```python
from pylacus import PyLacus

lacus = PyLacus("http://127.0.0.1:7100")
uuid = lacus.enqueue(url='google.fr')
```

## Status of a capture

```python
status = lacus.get_capture_status(uuid)
```

## Capture result

```python
result = lacus.get_capture(uuid)
```

## Control a live page

Use a Lacus instance with `allow_interactive` enabled. Call
`client.interactive_capture(...)` to enqueue a live page. Each
`InteractiveCapture` owns its browser actions and exposes its ID as
`capture.uuid`. Keep the same PyLacus client for result retrieval because it
holds the session secret in memory. Ordinary `client.enqueue(...)` calls
continue to return a UUID.

```python
from pylacus import PyLacus

client = PyLacus("http://127.0.0.1:7100")
with client.interactive_capture(url="https://example.org/",
                                java_script_enabled=False,
                                general_timeout_in_sec=120) as capture:
    html = capture.get_html()
    png = capture.screenshot_element("h1")
    print(capture.remaining_time)

result = capture.result
```

Entering the block waits for the page to be ready. Successful exit, including
an early `return`, saves the page and stores the decoded response in
`capture.result`. An exception during startup or inside the block triggers
an attempt to abort and propagates the original exception. You can also
explicitly `finish()` or `abort()` inside the block. The context manager
respects that choice. After an abort, `capture.result` is `None`.

[Complete example with a client-side analysis service](examples/interactive_capture.py).
The script posts HTML and a PNG to a service you choose. It expects a JSON
array such as `[[54, 34], [114, 34]]`, clicks the returned points and submits
the form. Only send content to a service trusted to process it.

### Manual control

```python
capture = client.interactive_capture(url="https://example.org/")
try:
    capture.wait_until_ready(timeout=60)
    html = capture.get_html()
    result = capture.finish()
finally:
    if not capture.closed:
        capture.abort()
```

`finish()` returns the decoded response and caches it in `capture.result`.
Both `finish()` and `abort()` wait by default. Pass `wait=False` to return as
soon as the request is accepted. After `finish(wait=False)`, call `finish()`
to wait for the same result. You can also retrieve stored results with
`client.get_capture(capture.uuid)`.

### Time limits

The worker enforces an absolute lifetime of `general_timeout_in_sec`
(default 300 seconds), capped by the server's `max_capture_time`. The timer
starts when the worker takes the job and includes browser startup, time spent
in your analysis service, and finalization. Sending commands never resets it.
The worker closes the browser on expiry even if the Python client disconnects.
Your Python code can still be waiting on an external service, so set a separate
timeout on that request.

- `capture.expires_at` is the server's Unix deadline in seconds.
- `capture.remaining_time` estimates seconds left using the client clock.
  It returns zero once the capture closes.
- `capture.is_expired` indicates that the live deadline has passed or the
  server has reported expiry. A successful finish or an abort leaves it false.

The two time values are `None` until `wait_until_ready()`, context entry or
`status()` receives a worker deadline. Reading these properties makes no
network requests. Call `capture.status()` for the latest server state.
The `timeout` on `wait_until_ready()` limits the client's wait for a worker.
Each action also has a separate `timeout_ms` of 10 seconds by default,
configurable up to 60 seconds.

### InteractiveCapture methods

| Method | Result or behavior |
| --- | --- |
| `status()`, `wait_until_ready()` | Get state or wait for the initial page |
| `get_html()`, `get_url()` | Current DOM or URL |
| `get_image(selector)` | Browser response bytes or a data URI image, when available |
| `screenshot()`, `screenshot_element(selector)` | Viewport or element PNG, one pixel per CSS pixel |
| `click(selector)`, `click(selector, x=…, y=…)` | Click an element or a point in its element screenshot |
| `click(x=…, y=…)` | Click a viewport point |
| `goto(url)`, `reload()`, `go_back()` | Navigate the same tab |
| `fill(selector, value)`, `press(key, selector=…)`, `check(selector)`, `hover(selector)` | Interact with controls |
| `get_text(selector)`, `get_attribute(selector, name)` | Read text or an attribute |
| `wait_for_selector(selector)`, `wait_for_url(url)` | Wait for visibility or a Playwright URL pattern |
| `finish()`, `abort()` | Save the current page or cancel it |

Use the unchanged PNG and the same selector for each point. The origin is the
top left of the PNG, including the border. The worker adjusts the offset,
scrolls the element into view and rejects points on the border or outside.
Take a fresh screenshot if the page navigates, the element resizes or its
content changes. CSS transforms and resized analysis images require special
handling. With website JavaScript disabled, native HTML controls still work,
but JavaScript-only event handlers cannot run.

Use `capture.click("#save", command_id="save-once")` to supply a stable ID.
The worker rejects repeated IDs. If a timeout occurs after a click, check the
page before deciding whether another action is appropriate.

## Local integration tests

Run the client lifecycle tests with
`.venv/bin/python -m pytest -q tests/test_capture_context.py`.
They require no running server.

Place `PyLacus`, `lacus`, `LacusCore`, `lookyloo-models` and `valkey` in the
same parent directory. Install the three Poetry projects with in-project
virtual environments, install Playwright's browsers in the server environment,
and build Valkey. From PyLacus run

```sh
LACUS_E2E=1 .venv/bin/python -m pytest -q tests/test_interactive.py
```

Set `LACUS_BROWSER` to `firefox` or `webkit` to switch engines. The suite
uses a temporary configuration, local HTTP fixtures, a dedicated Valkey socket,
Gunicorn and a capture worker. Only that temporary instance allows loopback
targets. It needs no external service or Xpra.
