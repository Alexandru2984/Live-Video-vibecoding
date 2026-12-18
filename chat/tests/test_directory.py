from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase

from chat.models import ChatRoom, Message, RoomPreference

User = get_user_model()


class DirectoryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.reader = User.objects.create_user('reader')
        self.writer = User.objects.create_user('writer')
        self.room = ChatRoom.objects.create(name='general', owner=self.writer)
        self.client.force_login(self.reader)

    def entries(self, **params):
        response = self.client.get('/', params)
        self.assertEqual(response.status_code, 200)
        return list(response.context['rooms'])

    def test_favorite_and_unread_preference_is_per_account(self):
        first = Message.objects.create(room=self.room, user=self.writer, content='first')
        self.client.post('/room/general/favorite/', {'favorite': 'true'})
        self.assertEqual(self.entries(kind='favorites')[0].pk, self.room.pk)
        self.assertEqual(self.entries(kind='unread')[0].unread_count, 1)
        self.assertEqual(self.client.post('/room/general/read/', {'id': first.pk}).status_code, 200)
        self.assertEqual(self.entries(kind='unread'), [])
        second = Message.objects.create(room=self.room, user=self.writer, content='second')
        Message.objects.create(room=self.room, user=self.reader, content='mine')
        self.assertEqual(self.entries(kind='unread')[0].unread_count, 1)
        self.client.post('/room/general/read/', {'id': second.pk})
        self.client.post('/room/general/read/', {'id': first.pk})
        self.assertEqual(RoomPreference.objects.get(user=self.reader, room=self.room).last_read_id, second.pk)
        self.client.force_login(self.writer)
        self.assertEqual(self.entries(kind='favorites'), [])

    def test_read_and_favorite_cannot_cross_room_or_membership_boundaries(self):
        private = ChatRoom.objects.create(name='private', owner=self.writer, is_private=True)
        message = Message.objects.create(room=private, user=self.writer, content='secret')
        self.assertEqual(self.client.post('/room/private/favorite/', {'favorite': 'true'}).status_code, 404)
        self.assertEqual(self.client.post('/room/private/read/', {'id': message.pk}).status_code, 404)
        self.assertEqual(self.client.post('/room/general/read/', {'id': message.pk}).status_code, 400)
        self.assertFalse(RoomPreference.objects.exists())

    def test_new_direct_message_is_unread_without_existing_preference(self):
        response = self.client.post('/dm/writer/').json()
        direct = ChatRoom.objects.get(name=response['room_name'])
        Message.objects.create(room=direct, user=self.writer, content='hey')
        self.assertEqual(self.entries(kind='unread')[0].pk, direct.pk)
        self.assertEqual(self.entries(kind='direct')[0].pk, direct.pk)

    def test_search_and_pagination_are_server_side(self):
        ChatRoom.objects.bulk_create([ChatRoom(name=f'topic_{i}') for i in range(30)])
        self.assertEqual(len(self.entries()), 24)
        self.assertEqual(len(self.entries(page=2)), 7)
        self.assertEqual([room.name for room in self.entries(q='topic_19')], ['topic_19'])
        self.room.topic = 'meeting agenda'
        self.room.save()
        self.assertEqual([room.name for room in self.entries(q='agenda')], ['general'])
