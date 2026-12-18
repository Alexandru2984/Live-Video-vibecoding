from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase

from chat.models import ChatRoom, Message, MessageReport, SavedMessage, UserProfile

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
