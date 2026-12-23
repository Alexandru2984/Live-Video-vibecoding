"""Exercise the main browser flows against an isolated ASGI server.

The flows run in parallel browsers against one server and use separate rooms.
Pass flow names (conversation, media, call, moderation) to run only those.
"""

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from PIL import Image
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
TEST_PASSWORD = 'Isolated-browser-test!748'
PEOPLE = ('reader', 'writer', 'caller', 'callee', 'owner', 'guest', 'artist', 'viewer')
PHONE = {'viewport': {'width': 390, 'height': 844}, 'has_touch': True, 'is_mobile': True}
DESKTOP = {'viewport': {'width': 1440, 'height': 900}}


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


class Session:
    """One flow: its own browser, signed-in people and collected page errors."""

    def __init__(self, playwright, url):
        self.url = url
        self.errors = []
        self.browser = playwright.chromium.launch(
            executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),
            args=['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
        )

    def page(self, device):
        context = self.browser.new_context(**device)
        context.grant_permissions(
            ['camera', 'microphone', 'clipboard-read', 'clipboard-write'], origin=self.url)
        page = context.new_page()
        page.set_default_timeout(15000)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        # Content security policy violations are only reported in the console.
        page.on('console', lambda message: self.errors.append(message.text)
                if 'Content Security Policy' in message.text else None)
        return page

    def sign_in(self, username, device):
        page = self.page(device)
        page.goto(self.url + '/login/')
        page.get_by_label('Nume utilizator').fill(username)
        page.get_by_label('Parolă', exact=True).fill(TEST_PASSWORD)
        page.get_by_role('button', name='Conectează-te').click()
        expect(page.get_by_role('heading', name=f'Salut, {username}.')).to_be_visible()
        return page

    def enter(self, page, room):
        page.goto(f'{self.url}/room/{room}/')
        expect(page.locator('#roomStatus')).not_to_have_text('Se conectează…')
        expect(page.locator('#roomStatus')).not_to_have_text('Se reconectează…')

    def finish(self):
        self.browser.close()
        if self.errors:
            raise AssertionError(f'Browser errors: {self.errors}')


def say(page, text):
    page.get_by_label('Mesajul tău').fill(text)
    page.get_by_role('button', name='Trimite mesajul').click()


def message(page, text):
    return page.locator('.msg').filter(has_text=text).last


def act(page, target, label):
    target.hover()
    target.get_by_role('button', name='Acțiuni pentru mesaj').click()
    page.get_by_role('button', name=label, exact=True).click()


def fits(page):
    """No page may scroll sideways."""
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), page.url


def conversation_flow(playwright, url):
    session = Session(playwright, url)
    visitor = session.page(PHONE)
    for path in ('/', '/help/', '/privacy/', '/register/', '/camere/filme/', '/room/smoke/'):
        visitor.goto(url + path)
        fits(visitor)
    expect(visitor.get_by_role('heading', name='smoke')).to_be_visible()
    expect(visitor.locator('meta[name=robots]')).to_have_attribute('content', 'index, follow')
    expect(visitor.locator('#chatLog')).to_have_count(0)

    reader = session.sign_in('reader', PHONE)
    writer = session.sign_in('writer', DESKTOP)
    reader.get_by_role('button', name='Adaugă la favorite: smoke').click()
    reader.get_by_role('link', name='Favorite', exact=True).click()
    expect(reader.get_by_role('button', name='Elimină din favorite: smoke')).to_be_visible()
    # Following a room and being mentioned reach a page that is not in the room.
    session.enter(writer, 'smoke')
    say(writer, 'Salut @reader, uite https://example.org/pagina.')
    expect(reader.locator('.toast')).to_contain_text('writer în smoke')
    reader.goto(url + '/activity/')
    reader.get_by_role('link', name='te-a menționat').click()
    # A reply quotes the original text, so select by author as well.
    first = reader.locator('.msg:not(.own)').filter(has_text='example.org')
    expect(first).to_be_visible()
    assert first.get_by_role('link').get_attribute('href') == 'https://example.org/pagina'
    expect(reader.locator('#roomStatus')).to_contain_text('2 persoane online')
    assert reader.locator('#messageInput').evaluate(
        'element => element.getBoundingClientRect().bottom <= window.innerHeight')

    act(reader, first, 'Răspunde')
    say(reader, 'Mulțumesc, **mă uit** acum')
    answer = message(writer, 'mă uit')
    expect(answer.locator('strong', has_text='mă uit')).to_be_visible()
    expect(answer.locator('.msg-quote')).to_contain_text('writer')
    act(reader, first, 'Reacționează cu 🔥')
    original = writer.locator('.msg.own', has_text='example.org')
    expect(original.locator('.reaction')).to_contain_text('1')
    say(writer, 'cu greseala')
    act(writer, message(writer, 'cu greseala'), 'Editează')
    say(writer, 'fără greșeală')
    expect(message(reader, 'fără greșeală')).to_contain_text('editat')
    act(writer, message(writer, 'fără greșeală'), 'Șterge')
    writer.get_by_role('button', name='Șterge mesajul').click()
    expect(reader.get_by_text('fără greșeală')).to_have_count(0)

    act(reader, first, 'Salvează mesajul')
    expect(reader.get_by_text('Mesaj salvat.')).to_be_visible()
    act(reader, first, 'Raportează')
    reader.get_by_role('button', name='Trimite raportul').click()
    expect(reader.get_by_text('Raport trimis.')).to_be_visible()

    say(writer, '/roll 3d6')
    expect(message(reader, '🎲 3d6')).to_be_visible()
    say(writer, '<img src=x onerror=alert(1)>')
    expect(message(reader, '<img src=x onerror=alert(1)>')).to_be_visible()

    writer.get_by_role('button', name='Adaugă imagine, sondaj, joc sau desen').click()
    writer.get_by_role('button', name='Pornește un sondaj').click()
    writer.get_by_label('Întrebarea').fill('Când?')
    writer.get_by_label('Varianta 1').fill('Azi')
    writer.get_by_label('Varianta 2').fill('Mâine')
    writer.get_by_role('button', name='Pornește sondajul').click()
    message(reader, 'Când?').get_by_role('button', name='Mâine').click()
    expect(message(writer, 'Când?')).to_contain_text('1 vot')
    fits(reader)

    writer.keyboard.press('Control+k')
    writer.get_by_label('Caută o cameră sau o persoană').last.fill('smoke')
    expect(writer.locator('#palette .menu-item').first).to_have_text('smoke')
    writer.keyboard.press('Escape')
    reader.goto(url + '/account/saved/')
    expect(reader.get_by_text('example.org')).to_be_visible()
    session.finish()


def media_flow(playwright, url):
    session = Session(playwright, url)
    artist = session.sign_in('artist', DESKTOP)
    viewer = session.sign_in('viewer', PHONE)
    for page in (artist, viewer):
        session.enter(page, 'studio')
    with tempfile.NamedTemporaryFile(suffix='.png') as picture:
        Image.new('RGB', (900, 600), '#d14a2f').save(picture.name)
        artist.locator('#imageInput').set_input_files(picture.name)
        artist.get_by_label('Descriere (opțional)').fill('Un perete')
        artist.locator('#imageDialog').get_by_role('button', name='Trimite').click()
        expect(message(viewer, 'Un perete').locator('img')).to_be_visible()
        viewer.wait_for_function(
            "() => [...document.querySelectorAll('.photo img')].some(i => i.naturalWidth === 900)")
    artist.get_by_role('button', name='Înregistrează un mesaj vocal').click()
    expect(artist.locator('#voiceTimer')).to_have_text('0:01')
    artist.locator('#voiceSend').click()
    viewer.get_by_role('button', name='Redă mesajul vocal').click()
    expect(viewer.get_by_role('button', name='Pune pauză')).to_be_visible()

    artist.get_by_label('Mesajul tău').fill('/xo')
    artist.get_by_label('Mesajul tău').press('Enter')
    artist.locator('.game-cell').nth(0).click()
    for page, cell in ((viewer, 3), (artist, 1), (viewer, 4), (artist, 2)):
        expect(page.locator('.game')).to_contain_text('E rândul tău.' if page is artist or cell == 4
                                                      else 'Mută și joci tu.')
        page.locator('.game-cell').nth(cell).click()
    expect(viewer.locator('.game')).to_contain_text('A câștigat artist.')

    for page in (artist, viewer):
        page.get_by_role('button', name='Adaugă imagine, sondaj, joc sau desen').click()
        page.get_by_role('button', name='Deschide tabla de desen').click()
        expect(page.locator('#board')).to_be_visible()
    box = artist.locator('#board').bounding_box()
    artist.mouse.move(box['x'] + 60, box['y'] + 60)
    artist.mouse.down()
    artist.mouse.move(box['x'] + box['width'] - 60, box['y'] + box['height'] - 60, steps=12)
    artist.mouse.up()
    viewer.wait_for_function("""() => {
        const board = document.getElementById('board');
        const middle = board.getContext('2d').getImageData(
            Math.round(board.width / 2) - 6, Math.round(board.height / 2) - 6, 12, 12).data;
        return [...middle].some((value, index) => index % 4 === 0 && value < 100);
    }""")
    fits(viewer)
    session.finish()


def call_flow(playwright, url):
    """Media and signalling use the real browser APIs on loopback."""
    session = Session(playwright, url)
    caller = session.sign_in('caller', DESKTOP)
    callee = session.sign_in('callee', PHONE)
    caller.get_by_role('button', name='Mesaj direct', exact=True).click()
    caller.get_by_label('Numele de utilizator').fill('callee')
    caller.get_by_role('button', name='Deschide conversația').click()
    caller.get_by_role('button', name='Intră în apel', exact=True).click()
    caller.locator('#prejoinDialog').get_by_role('button', name='Intră în apel').click()
    expect(caller.locator('#callStage')).to_be_visible()
    callee.get_by_role('button', name='Răspunde').click()
    callee.locator('#prejoinDialog').get_by_role('button', name='Intră în apel').click()
    for page in (caller, callee):
        expect(page.locator('#callCount')).to_have_text('2')
        page.wait_for_function("""() => [...document.querySelectorAll('.tile:not(.mine) video')]
            .some(video => video.videoWidth > 0 && !video.paused)""")
    fits(callee)
    callee.get_by_role('button', name='Oprește microfonul').click()
    expect(caller.locator('.tile:not(.mine) .tile-muted')).to_be_visible()
    callee.get_by_role('button', name='Oprește camera').click()
    expect(caller.locator('.tile:not(.mine)')).to_have_class('tile no-video')
    callee.get_by_role('button', name='Pornește camera').click()
    expect(caller.locator('.tile:not(.mine)')).not_to_have_class('tile no-video')
    callee.get_by_role('button', name='Ridică mâna').click()
    expect(caller.locator('.tile:not(.mine) .tile-hand')).to_be_visible()
    callee.get_by_role('button', name='Ieși din apel').click()
    expect(caller.locator('#callCount')).to_have_text('1')
    caller.get_by_role('button', name='Ieși din apel').click()
    expect(callee.locator('#callCount')).to_have_text('0')
    session.finish()


def moderation_flow(playwright, url):
    session = Session(playwright, url)
    owner = session.sign_in('owner', DESKTOP)
    guest = session.sign_in('guest', PHONE)
    owner.get_by_role('button', name='Cameră nouă').last.click()
    owner.get_by_label('Numele camerei').fill('club')
    owner.locator('#createRoom').get_by_text('Doar cu invitație').click()
    owner.get_by_role('button', name='Creează camera').click()
    expect(owner.get_by_role('heading', name='club')).to_be_visible()
    owner.get_by_role('button', name='Setările camerei').first.click()
    owner.get_by_role('button', name='Creează link de invitație').click()
    expect(owner.locator('#inviteResult')).to_be_visible()
    invitation = owner.locator('#inviteLink').input_value()
    owner.keyboard.press('Escape')
    guest.goto(invitation)
    guest.get_by_role('button', name='Intră în cameră').click()
    expect(guest.get_by_role('heading', name='club')).to_be_visible()
    expect(guest.locator('#roomStatus')).to_contain_text('2 persoane online')
    say(guest, 'Bună seara')
    message(owner, 'Bună seara').get_by_role('button', name='Profil: guest').click()
    owner.get_by_role('button', name='Oprește mesajele').click()
    expect(guest.get_by_text('Un moderator ți-a oprit mesajele')).to_be_visible()
    owner.locator('#peopleList').get_by_role('button', name='guest').click()
    owner.get_by_role('button', name='Blochează accesul').click()
    guest.wait_for_url(url + '/')
    guest.goto(url + '/room/club/')
    expect(guest.get_by_text('Camera nu există sau ai nevoie de o invitație.')).to_be_visible()
    fits(guest)
    session.finish()


def run_flow(flow, url):
    with sync_playwright() as playwright:
        flow(playwright, url)
    print(f'{flow.__name__}: passed', flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix='video-browser-') as directory:
        env = os.environ | {
            'DJANGO_DEBUG': 'True', 'DJANGO_SECRET_KEY': secrets.token_urlsafe(64),
            'DJANGO_DATABASE_PATH': str(Path(directory) / 'db.sqlite3'),
            'DJANGO_MEDIA_ROOT': str(Path(directory) / 'media'),
            'DJANGO_ALLOWED_HOSTS': '127.0.0.1,localhost', 'DJANGO_PUBLIC_ORIGIN': '',
            'REDIS_URL': '', 'STUN_URLS': '', 'TURN_URLS': '', 'TURN_SHARED_SECRET': '',
            'WEBRTC_FORCE_RELAY': 'False', 'SENTRY_DSN': '',
        }
        command = [sys.executable, str(ROOT / 'manage.py')]
        subprocess.run([*command, 'migrate', '--noinput', '-v', '0'], cwd=ROOT, env=env, check=True)
        seed = (
            'from django.contrib.auth.models import User; from chat.models import ChatRoom; '
            f'[User.objects.create_user(name, password={TEST_PASSWORD!r}) for name in {PEOPLE!r}]; '
            'ChatRoom.objects.create(name="smoke", description="Browser smoke test"); '
            'ChatRoom.objects.create(name="studio")'
        )
        subprocess.run([*command, 'shell', '-v', '0', '-c', seed], cwd=ROOT, env=env, check=True)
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
                flows = [flow for flow in (
                    conversation_flow, media_flow, call_flow, moderation_flow,
                ) if not sys.argv[1:] or flow.__name__.removesuffix('_flow') in sys.argv[1:]]
                failed = False
                with ThreadPoolExecutor(2) as pool:
                    for flow, result in [(flow, pool.submit(run_flow, flow, url))
                                         for flow in flows]:
                        if result.exception():
                            failed = True
                            print(f'{flow.__name__}: FAILED\n{result.exception()}', file=sys.stderr)
                if failed:
                    log.seek(0)
                    print(log.read()[-3000:], file=sys.stderr)
                    sys.exit(1)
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
