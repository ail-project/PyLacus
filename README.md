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

Use a Lacus instance with `allow_interactive` enabled. Keep the same PyLacus
instance for the entire capture, including result retrieval. It holds a
per-session secret in memory. The returned UUID alone cannot control a tab.

```python
from pylacus import PyLacus

client = PyLacus("http://127.0.0.1:7100")
uid = client.enqueue(url="https://example.org/", interactive=True,
                     java_script_enabled=False, general_timeout_in_sec=300)
client.wait_until_ready(uid)
html = client.get_html(uid)
png = client.screenshot_element(uid, "h1")
client.finish(uid)
capture = client.get_capture(uid)
```

[Complete example with a client-side analysis service](examples/interactive_capture.py).
The script posts HTML and a PNG to a service you choose. It expects a JSON
array such as `[[54, 34], [114, 34]]`, clicks the returned points and submits
the form. Only send content to a service trusted to process it.

| Method after the UUID argument | Result or behavior |
| --- | --- |
| `interactive_status()`, `wait_until_ready()` | Get state or wait for the initial page |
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

`finish()` and `abort()` wait for the terminal state by default. Pass
`wait=False` for asynchronous behavior. The default action timeout is 10 seconds.
Use `timeout_ms` to override it, up to 60 seconds. Use `client.action(uid,
"click", selector="#save", command_id="save-once")` to supply a stable ID.
The worker rejects repeated IDs. If a timeout occurs after a click, check the
page before deciding whether another action is appropriate.

## Local integration tests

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
