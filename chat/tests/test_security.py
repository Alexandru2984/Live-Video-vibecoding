import json
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.test import TestCase

from chat.models import ChatRoom, Poll, PollOption

User = get_user_model()


class ScriptDataParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_poll_data = False
        self.poll_data = ''

    def handle_starttag(self, tag, attrs):
        self.in_poll_data = tag == 'script' and dict(attrs).get('id') == 'initial-polls'

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_poll_data = False

    def handle_data(self, data):
        if self.in_poll_data:
            self.poll_data += data


class PollEmbeddingSecurityTests(TestCase):
    def test_poll_markup_cannot_escape_json_script(self):
        user = User.objects.create_user('reader')
        room = ChatRoom.objects.create(name='poll_security', owner=user)
        payload = '</script><p id="poll-injection">injected</p>'
        poll = Poll.objects.create(room=room, creator=user, question=payload)
        PollOption.objects.create(poll=poll, text=payload)
        self.client.force_login(user)
        html = self.client.get('/room/poll_security/').content.decode()
        self.assertNotIn(payload, html)
        parser = ScriptDataParser()
        parser.feed(html)
        data = json.loads(parser.poll_data)
        self.assertEqual(data[0]['question'], payload)
        self.assertEqual(data[0]['options'][0]['text'], payload)
