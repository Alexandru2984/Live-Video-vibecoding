#!/usr/bin/env python3
"""Check that a release works, not only that its process answers.

    probe_release.py http://127.0.0.1:18121 --static /opt/video/releases/<revision>/staticfiles
    probe_release.py https://video.micutu.com

`/healthz` answered 200 on 2026-12-29 while every page returned 500: the pages need the
manifest of the static files, and the health check does not. This reads pages and requests
the files they name. It only sends GET requests, signs in nobody and writes nothing.
"""
import argparse
import base64
import http.client
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

HOST = 'video.micutu.com'


class ProbeError(Exception):
    pass


def request(base, path, headers=None):
    url = urlsplit(base)
    kind = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
    connection = kind(url.hostname, url.port, timeout=10)
    try:
        # The headers nginx adds. Django builds secure links and cookies from them.
        connection.request('GET', path, headers={
            'Host': HOST, 'X-Forwarded-Proto': 'https', 'User-Agent': 'video-release-probe',
            **(headers or {}),
        })
        response = connection.getresponse()
        # A WebSocket that opens never ends its response, and a proxy may cut the refusal
        # short. Only pages need their body.
        body = b'' if 'Upgrade' in (headers or {}) else response.read(2_000_000)
        return response.status, response.headers, body.decode('utf-8', 'replace')
    except (OSError, http.client.HTTPException) as error:
        raise ProbeError(f'{path}: {error}') from error
    finally:
        connection.close()


def expect(condition, message):
    if not condition:
        raise ProbeError(message)


def check_page(base, path, contains):
    status, headers, body = request(base, path)
    expect(status == 200, f'{path}: HTTP {status} instead of 200')
    expect(headers.get_content_type() == 'text/html', f'{path}: not an HTML page')
    expect('</html>' in body, f'{path}: the page is cut off')
    expect(contains in body, f'{path}: {contains!r} is missing from the page')
    return set(re.findall(r'(?:href|src)="(/static/[^"?#]+)', body))


def check_assets(base, assets, static):
    expect(any(asset.endswith('.css') for asset in assets), 'the pages name no stylesheet')
    expect(any(asset.endswith('.js') for asset in assets), 'the pages name no script')
    for asset in sorted(assets):
        if static:
            file = Path(static) / asset.removeprefix('/static/')
            expect(file.is_file(), f'{asset}: missing from {static}')
            expect(file.stat().st_mode & 0o004, f'{asset}: the web server cannot read it')
            expect(file.stat().st_size, f'{asset}: empty')
        else:
            status, headers, _ = request(base, asset)
            expect(status == 200, f'{asset}: HTTP {status} instead of 200')
            expect(headers.get_content_type() != 'text/html', f'{asset}: answered with a page')


def check_socket(base):
    """The application itself refuses an anonymous visitor, so the socket stack works."""
    status, _, _ = request(base, '/ws/inbox/', {
        'Connection': 'Upgrade', 'Upgrade': 'websocket', 'Origin': f'https://{HOST}',
        'Sec-WebSocket-Version': '13',
        'Sec-WebSocket-Key': base64.b64encode(os.urandom(16)).decode(),
    })
    expect(status == 403, f'/ws/inbox/: HTTP {status} instead of 403 for an anonymous visitor')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('base')
    parser.add_argument('--static', help='read static files here; the application does not serve them')
    options = parser.parse_args()
    try:
        status, _, body = request(options.base, '/healthz')
        expect(status == 200 and '"ok"' in body, f'/healthz: HTTP {status} {body[:80]}')
        # The first page lists rooms from the database; the second has a form.
        assets = check_page(options.base, '/', '</main>')
        assets |= check_page(options.base, '/login/', 'csrfmiddlewaretoken')
        check_assets(options.base, assets, options.static)
        status, headers, _ = request(options.base, '/activity/')
        expect(status == 302 and '/login/' in headers.get('Location', ''),
               f'/activity/: HTTP {status}; an anonymous visitor must be sent to the login page')
        check_socket(options.base)
    except ProbeError as error:
        sys.exit(f'probe failed: {error}')
    print(f'probe passed: 2 pages, {len(assets)} static files, login redirect, WebSocket')


if __name__ == '__main__':
    main()
