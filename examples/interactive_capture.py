"""Client-controlled form capture. The trusted analysis service accepts multipart
fields html and image and returns a JSON array of [x, y] pairs in PNG pixels.
"""
import argparse
import struct
from contextlib import suppress

import requests

from pylacus import CaptureResponse, InteractiveError, PyLacus


def capture(client: PyLacus, url: str, analysis_url: str, *, selector: str,
            submit: str, result: str) -> CaptureResponse:
    uid = client.enqueue(url=url, interactive=True, headless=True,
                         java_script_enabled=False, general_timeout_in_sec=300)
    try:
        client.wait_until_ready(uid)
        html = client.get_html(uid)
        image = client.screenshot_element(uid, selector)
        width, height = struct.unpack('>II', image[16:24])

        # This HTTP request is made by the calling script. Only share content
        # you are authorized to send to this service.
        response = requests.post(analysis_url, data={'html': html},
                                 files={'image': ('options.png', image, 'image/png')}, timeout=30)
        response.raise_for_status()
        points = response.json()
        if not isinstance(points, list) or not points:
            raise ValueError('The analysis service returned no selections')
        for x, y in points:
            if not (type(x) is int and type(y) is int and 0 <= x < width and 0 <= y < height):
                raise ValueError('Invalid selection')
        for x, y in points:
            client.click(uid, selector, x=x, y=y)
        client.click(uid, submit)
        client.wait_for_selector(uid, result)
        client.finish(uid)
    except BaseException:
        with suppress(InteractiveError, requests.RequestException):
            client.abort(uid, wait=False)
        raise
    return client.get_capture(uid)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url')
    parser.add_argument('analysis_url')
    parser.add_argument('--lacus', default='http://127.0.0.1:7100')
    parser.add_argument('--selector', default='#options')
    parser.add_argument('--submit', default='button[type=submit]')
    parser.add_argument('--result', default='#result')
    args = parser.parse_args()
    response = capture(PyLacus(args.lacus), args.url, args.analysis_url, selector=args.selector,
                       submit=args.submit, result=args.result)
    print(response.get('last_redirected_url'), len(response.get('png') or b''), 'PNG bytes')
