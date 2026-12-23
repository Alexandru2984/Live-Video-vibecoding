from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from chat.models import (
    ChatRoom, Message, MessageReport, ModerationEntry, PostRefused, RoomSanction, SavedMessage,
    UserBlock, UserProfile,
)
from chat.tests.test_consumers import SocketTestCase, drain
from asgiref.sync import async_to_sync, sync_to_async

User = get_user_model()


class ModerationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user('owner')
        self.reader = User.objects.create_user('reader')
        self.room = ChatRoom.objects.create(name='private', owner=self.owner, is_private=True)
        self.room.members.add(self.reader)
        self.message = Message.objects.create(room=self.room, user=self.owner, content='private note')
        self.client.force_login(self.reader)
        self.base = f'/room/private/messages/{self.message.pk}/'

    def test_bookmarks_are_private_and_hidden_after_membership_revocation(self):
        self.assertEqual(self.client.post(self.base + 'save/', {'saved': 'true'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').json(), {'is_saved': True})
        self.assertContains(self.client.get('/account/saved/'), 'private note')
        self.assertTrue(self.client.get('/room/private/messages/').json()['messages'][0]['is_saved'])
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get('/account/saved/'), 'private note')
        self.client.force_login(self.reader)
        self.room.members.remove(self.reader)
        self.assertNotContains(self.client.get('/account/saved/'), 'private note')
        self.assertEqual(self.client.post(self.base + 'save/', {'saved': 'false'}).status_code, 404)
        self.assertEqual(SavedMessage.objects.count(), 1)

    def test_report_is_scoped_and_idempotent(self):
        payload = {'category': 'spam', 'details': 'Repeated messages'}
        self.assertTrue(self.client.post(self.base + 'report/', payload).json()['created'])
        self.assertFalse(self.client.post(self.base + 'report/', payload).json()['created'])
        self.assertEqual(MessageReport.objects.count(), 1)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.base + 'report/', payload).status_code, 400)
        self.client.force_login(self.reader)
        self.room.members.remove(self.reader)
        self.assertEqual(self.client.post(self.base + 'report/', payload).status_code, 404)

    def test_account_export_includes_new_preferences_without_other_users_content(self):
        self.client.post(self.base + 'save/', {'saved': 'true'})
        self.client.post(self.base + 'report/', {'category': 'spam'})
        self.client.post('/room/private/favorite/', {'favorite': 'true'})
        data = self.client.get('/account/export/').json()
        self.assertEqual(data['saved_message_ids'], [self.message.pk])
        self.assertEqual(data['reports'][0]['category'], 'spam')
        self.assertTrue(data['room_preferences'][0]['is_favorite'])
        self.assertEqual(data['messages'], [])
        self.assertFalse(data['messages_truncated'])

    def test_private_room_member_can_leave(self):
        self.assertRedirects(self.client.post('/room/private/leave/'), '/')
        self.assertFalse(self.room.can_access(self.reader))
        self.assertEqual(self.client.get('/room/private/messages/').status_code, 403)

    def test_dm_preference_prevents_new_conversations(self):
        UserProfile.objects.create(user=self.owner, allow_new_direct_messages=False)
        self.assertEqual(self.client.post('/dm/owner/').status_code, 403)
        self.client.force_login(self.owner)
        # The owner may initiate a new conversation herself.
        self.assertEqual(self.client.post('/dm/reader/').status_code, 200)
        self.client.force_login(self.reader)
        self.assertEqual(self.client.post('/dm/owner/').status_code, 200)

    def test_report_for_message_in_other_room_is_rejected(self):
        other = ChatRoom.objects.create(name='public')
        message = Message.objects.create(room=other, user=self.owner, content='other')
        response = self.client.post(f'/room/private/messages/{message.pk}/report/', {'category': 'spam'})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(MessageReport.objects.exists())

    def test_report_evidence_survives_message_and_room_deletion(self):
        self.client.post(self.base + 'report/', {'category': 'threat'})
        self.message.delete()
        self.room.delete()
        report = MessageReport.objects.get()
        self.assertEqual(report.message_text, 'private note')
        self.assertEqual((report.reported_username, report.room_name), ('owner', 'private'))


class RoomRoleTests(TestCase):
    def setUp(self):
        cache.clear()
        names = ('owner', 'helper', 'second', 'guest', 'staff')
        self.owner, self.helper, self.second, self.guest, self.staff = (
            User.objects.create_user(name, is_staff=name == 'staff') for name in names)
        self.room = ChatRoom.objects.create(name='plaza', owner=self.owner)
        self.room.moderators.add(self.helper, self.second)

    def act(self, user, action, username='guest', **data):
        self.client.force_login(user)
        return self.client.post(
            '/room/plaza/moderate/', {'action': action, 'username': username} | data).status_code

    def test_role_boundaries(self):
        self.assertEqual(self.act(self.guest, 'mute', 'helper'), 403)
        self.assertEqual(self.act(self.helper, 'mute'), 200)
        for target in ('owner', 'second', 'helper', 'staff'):
            with self.subTest(target=target):
                self.assertEqual(self.act(self.helper, 'ban', target), 403)
        for action in ('promote', 'demote', 'transfer'):
            self.assertEqual(self.act(self.helper, action), 403)
        self.assertEqual(self.act(self.owner, 'ban', 'second'), 200)
        self.assertFalse(self.room.moderators.filter(pk=self.second.pk).exists())
        self.assertEqual(self.act(self.owner, 'mute', duration='5'), 400)

    def test_ban_hides_the_room_everywhere_until_it_expires(self):
        self.assertEqual(self.act(self.helper, 'ban', duration='3600'), 200)
        self.client.force_login(self.guest)
        self.assertNotContains(self.client.get('/'), 'plaza')
        self.assertRedirects(self.client.get('/room/plaza/'), '/')
        self.assertEqual(self.client.get('/room/plaza/messages/').status_code, 403)
        self.assertEqual(self.client.get('/room/plaza/export/').status_code, 403)
        RoomSanction.objects.update(until=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get('/room/plaza/').status_code, 200)

    def test_private_ban_revokes_membership_and_cannot_be_undone_by_an_invitation(self):
        self.room.is_private = True
        self.room.save()
        self.room.members.add(self.guest)
        self.act(self.owner, 'ban')
        invite = self.client.post('/room/plaza/invite/').json()['invite_url']
        self.client.force_login(self.guest)
        self.assertRedirects(self.client.post(invite), '/')
        self.assertFalse(self.room.members.filter(pk=self.guest.pk).exists())

    def test_mute_stops_writing_but_not_reading(self):
        self.act(self.helper, 'mute', duration='0')
        with self.assertRaises(PostRefused):
            self.room.check_can_post(self.guest)
        self.assertTrue(self.room.can_access(self.guest))
        self.act(self.helper, 'unmute')
        self.room.check_can_post(self.guest)

    def test_transfer_and_account_deletion_keep_the_room_managed(self):
        self.assertEqual(self.act(self.owner, 'transfer', 'guest'), 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.owner, self.guest)
        self.assertTrue(self.room.can_moderate(self.owner))
        self.guest.set_password('Synthetic-pass!748')
        self.guest.save()
        self.client.force_login(self.guest)
        self.client.post('/account/delete/', {'password': 'Synthetic-pass!748'})
        self.room.refresh_from_db()
        self.assertIsNotNone(self.room.owner)

    def test_log_is_for_moderators_only(self):
        self.act(self.helper, 'mute')
        self.assertEqual(ModerationEntry.objects.count(), 1)
        data = self.client.get('/room/plaza/moderation/').json()
        self.assertEqual(data['log'][0]['actor'], 'helper')
        self.assertEqual(data['sanctions'][0]['username'], 'guest')
        self.client.force_login(self.guest)
        self.assertEqual(self.client.get('/room/plaza/moderation/').status_code, 403)

    def test_direct_conversations_have_no_moderators_and_cannot_be_erased_by_one_side(self):
        self.client.force_login(self.owner)
        name = self.client.post('/dm/guest/').json()['room_name']
        room = ChatRoom.objects.get(name=name)
        self.assertFalse(room.can_moderate(self.owner) or room.can_moderate(self.staff))
        self.assertEqual(self.client.post(f'/room/{name}/delete/').status_code, 403)
        self.client.post('/users/guest/block/', {'blocked': 'true'})
        for person in (self.owner, self.guest):
            with self.assertRaises(PostRefused):
                room.check_can_post(person)

    def test_block_prevents_a_new_conversation_without_announcing_itself(self):
        self.client.force_login(self.guest)
        self.client.post('/users/owner/block/', {'blocked': 'true'})
        self.client.force_login(self.owner)
        blocked = self.client.post('/dm/guest/')
        UserProfile.objects.create(user=self.helper, allow_new_direct_messages=False)
        declined = self.client.post('/dm/helper/')
        self.assertEqual((blocked.status_code, blocked.json()),
                         (declined.status_code, declined.json()))
        self.assertEqual(UserBlock.objects.count(), 1)


class ModerationSocketTests(SocketTestCase):
    @async_to_sync
    async def test_muted_and_slowed_members_get_an_explanation(self):
        await sync_to_async(ChatRoom.objects.filter(pk=self.room.pk).update)(
            owner=self.ana, slow_mode=60)
        john, _, _ = await self._connect(self.john)
        ana, _, _ = await self._connect(self.ana)
        await john.send_json_to({'message': 'first'})
        await john.send_json_to({'message': 'second'})
        await ana.send_json_to({'message': 'owner one'})
        await ana.send_json_to({'message': 'owner two'})
        events = await drain(john)
        texts = [event['message'] for event in events if event['type'] == 'message']
        self.assertEqual(texts, ['first', 'owner one', 'owner two'])
        self.assertTrue(any('Mod lent' in e.get('error', '') for e in events))
        await sync_to_async(RoomSanction.objects.create)(
            room=self.room, user=self.john, kind='mute')
        await sync_to_async(cache.clear)()
        message = await sync_to_async(self.room.messages.first)()
        for payload in ({'message': 'muted'}, {'type': 'react_message', 'id': message.pk, 'emoji': '👍'},
                        {'type': 'create_poll', 'question': 'q', 'options': ['a', 'b']}):
            await john.send_json_to(payload)
        events = await drain(john)
        self.assertEqual([event['type'] for event in events], ['error'] * 3)
        await john.disconnect()
        await ana.disconnect()

    def test_ban_closes_the_open_socket(self):
        ChatRoom.objects.filter(pk=self.room.pk).update(owner=self.ana)

        async def flow():
            john, _, _ = await self._connect(self.john)
            await drain(john)
            await sync_to_async(self.client.force_login)(self.ana)
            await sync_to_async(self.client.post)(
                '/room/general/moderate/', {'action': 'ban', 'username': 'john'})
            events = []
            while True:
                event = await john.receive_output(timeout=2)
                events.append(event['type'])
                if event['type'] == 'websocket.close':
                    break
            _, connected, _ = await self._connect(self.john)
            return event['code'], connected
        self.assertEqual(async_to_sync(flow)(), (4403, False))
