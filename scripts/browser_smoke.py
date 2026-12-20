"""Exercise the normal browser entry points against an isolated ASGI server."""

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
TEST_PASSWORD = 'Isolated-browser-test!748'


def wait_for_server(url, process):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('The test server exited before becoming ready.')
        try:
            with urlopen(url + '/healthz', timeout=1) as response:
                if response.status == 200:
                    return
        except (URLError, TimeoutError):
            time.sleep(0.2)
    raise RuntimeError('The test server did not become ready.')


def login(page, url, username):
    page.goto(url + '/login/')
    page.get_by_label('Nume utilizator').fill(username)
    page.get_by_label('Parolă', exact=True).fill(TEST_PASSWORD)
    page.get_by_role('button', name='Conectează-te').click()
    expect(page.get_by_role('heading', name='Conversațiile tale')).to_be_visible()


def browser_flow(url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),
            args=['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
        )
        reader_context = browser.new_context(viewport={'width': 390, 'height': 844})
        writer_context = browser.new_context(viewport={'width': 1440, 'height': 900})
        for context in (reader_context, writer_context):
            context.grant_permissions(['camera', 'microphone'], origin=url)
        reader = reader_context.new_page()
        writer = writer_context.new_page()
        errors = []
        for page in (reader, writer):
            page.on('pageerror', lambda error: errors.append(str(error)))

        reader.goto(url + '/room/smoke/')
        expect(reader.get_by_role('heading', name='smoke')).to_be_visible()
        expect(reader.locator('meta[name=robots]')).to_have_attribute('content', 'index, follow')
        expect(reader.locator('#chat-log')).to_have_count(0)
        login(reader, url, 'browser_reader')
        login(writer, url, 'browser_writer')

        reader.get_by_role('button', name='Adaugă la favorite: smoke').click()
        reader.get_by_role('link', name='Favorite', exact=True).click()
        expect(reader.get_by_role('button', name='Elimină din favorite: smoke')).to_be_visible()
        reader.get_by_role('link', name='Intră în smoke').click()
        writer.goto(url + '/room/smoke/')
        for page in (reader, writer):
            expect(page.locator('#connectionStatus')).to_contain_text('Conectat')
            expect(page.locator('#userCount')).to_contain_text('2 online')
        reader.evaluate('window.scrollTo(0, 0)')
        assert reader.locator('#chat-message-input').evaluate(
            'element => element.getBoundingClientRect().bottom <= window.innerHeight'
        )
        writer.get_by_role('textbox', name='Mesajul tău').fill('Browser smoke message')
        writer.get_by_role('button', name='Trimite mesajul').click()
        expect(reader.get_by_text('Browser smoke message', exact=True)).to_be_visible()
        message = reader.locator('.message').filter(has_text='Browser smoke message')
        message.get_by_role('button', name='Salvează mesajul').click()
        expect(message.get_by_role('button', name='Elimină mesajul salvat')).to_be_visible()
        message.get_by_role('button', name='Raportează mesajul').click()
        reader.get_by_role('button', name='Trimite raportul').click()
        expect(reader.get_by_text('Raport trimis.', exact=True)).to_be_visible()
        reader.get_by_role('button', name='Închide').click()

        # Make media and signaling exercise the real browser APIs on loopback.
        for page in (reader, writer):
            page.bring_to_front()
            page.get_by_role('button', name='Intră în apel').click()
            try:
                expect(page.locator('#videoStatus')).to_have_text('În apel', timeout=15000)
            except AssertionError:
                print('Call setup:', page.locator('.alert-danger').all_text_contents(),
                      'JavaScript errors:', errors, file=sys.stderr)
                raise
        for page in (reader, writer):
            expect(page.locator('#callCount')).to_have_text('2', timeout=15000)
            page.wait_for_function(
                """() => Array.from(document.querySelectorAll('#videoGrid video')).some(
                    video => video.id !== 'localVideo' && video.srcObject && video.videoWidth > 0
                )""",
                timeout=20000,
            )
        reader.get_by_role('button', name='Ieși din apel').click()
        expect(writer.locator('#callCount')).to_have_text('1')
        writer.get_by_role('button', name='Ieși din apel').click()
        expect(reader.locator('#callCount')).to_have_text('0')
        expect(writer.locator('#callCount')).to_have_text('0')
        assert reader.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
        reader.goto(url + '/account/saved/')
        expect(reader.get_by_text('Browser smoke message', exact=True)).to_be_visible()
        if errors:
            raise AssertionError(f'Browser JavaScript errors: {errors}')
        browser.close()


def main():
    with tempfile.TemporaryDirectory(prefix='video-browser-') as directory:
        env = os.environ | {
            'DJANGO_DEBUG': 'True', 'DJANGO_SECRET_KEY': secrets.token_urlsafe(64),
            'DJANGO_DATABASE_PATH': str(Path(directory) / 'db.sqlite3'),
            'DJANGO_ALLOWED_HOSTS': '127.0.0.1,localhost', 'DJANGO_PUBLIC_ORIGIN': '',
            'REDIS_URL': '', 'STUN_URLS': '', 'TURN_URLS': '', 'TURN_SHARED_SECRET': '',
            'WEBRTC_FORCE_RELAY': 'False', 'SENTRY_DSN': '',
        }
        command = [sys.executable, str(ROOT / 'manage.py')]
        subprocess.run([*command, 'migrate', '--noinput', '-v', '0'], cwd=ROOT, env=env, check=True)
        seed = (
            'from django.contrib.auth.models import User; from chat.models import ChatRoom; '
            f'User.objects.create_user("browser_reader", password={TEST_PASSWORD!r}); '
            f'User.objects.create_user("browser_writer", password={TEST_PASSWORD!r}); '
            'ChatRoom.objects.create(name="smoke", description="Browser smoke test")'
        )
        subprocess.run([*command, 'shell', '-c', seed], cwd=ROOT, env=env, check=True)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        url = f'http://127.0.0.1:{port}'
        with (Path(directory) / 'server.log').open('w+') as log:
            server = subprocess.Popen(
                [*command, 'runserver', f'127.0.0.1:{port}', '--noreload'],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                wait_for_server(url, server)
                browser_flow(url)
            except Exception:
                log.seek(0)
                print(log.read()[-4000:], file=sys.stderr)
                raise
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
    print('Browser smoke test passed.')


if __name__ == '__main__':
    main()
