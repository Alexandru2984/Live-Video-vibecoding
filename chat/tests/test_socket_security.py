from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings

from chat import consumers
from chat.models import ChatRoom
from chat.tests.test_consumers import application, drain

User = get_user_model()


@override_settings(ALLOWED_HOSTS=['testserver'])
class SocketAccessSecurityTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        consumers._room_members.clear()
        consumers._call_members.clear()
        consumers._room_peers.clear()
        self.owner = User.objects.create_user('owner')
        self.reader = User.objects.create_user('reader')
        self.room = ChatRoom.objects.create(name='access_test', owner=self.owner)

    async def connect_user(self, user):
        comm = WebsocketCommunicator(application(), '/ws/chat/access_test/')
        comm.scope['user'] = user
        self.assertTrue((await comm.connect())[0])
        await drain(comm)
        return comm

    def test_public_to_private_stops_existing_reader_before_next_message(self):
        async def body():
            owner = await self.connect_user(self.owner)
            reader = await self.connect_user(self.reader)
            await drain(owner)
            await sync_to_async(ChatRoom.objects.filter(pk=self.room.pk).update)(is_private=True)
            await owner.send_json_to({'message': 'private after conversion'})
            output = await reader.receive_output(timeout=1)
            self.assertEqual(output['type'], 'websocket.close')
            self.assertEqual(output['code'], 4403)
            await reader.disconnect()
            await owner.disconnect()
        async_to_sync(body)()

    def test_old_socket_cannot_write_into_recreated_room(self):
        async def body():
            reader = await self.connect_user(self.reader)
            await sync_to_async(self.room.delete)()
            replacement = await sync_to_async(ChatRoom.objects.create)(
                name='access_test', owner=self.owner,
            )
            await reader.send_json_to({'message': 'old socket'})
            output = await reader.receive_output(timeout=1)
            self.assertEqual(output['type'], 'websocket.close')
            self.assertEqual(output['code'], 4404)
            self.assertFalse(await sync_to_async(replacement.messages.exists)())
            await reader.disconnect()
        async_to_sync(body)()

    def test_revoked_member_cannot_send_typing_or_call_signals(self):
        self.room.is_private = True
        self.room.save()
        self.room.members.add(self.reader)

        async def body():
            reader = await self.connect_user(self.reader)
            await sync_to_async(self.room.members.remove)(self.reader)
            await reader.send_json_to({'type': 'call_join'})
            output = await reader.receive_output(timeout=1)
            self.assertEqual(output['type'], 'websocket.close')
            self.assertEqual(output['code'], 4403)
            self.assertFalse(any(consumers._call_members.values()))
            await reader.disconnect()
        async_to_sync(body)()

    def test_logout_revokes_an_existing_authenticated_socket(self):
        from websocket_project.asgi import application as full_application
        self.client.force_login(self.reader)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value

        async def body():
            reader = WebsocketCommunicator(
                full_application, '/ws/chat/access_test/', headers=[
                    (b'origin', b'https://video.micutu.com'),
                    (b'cookie', f'{settings.SESSION_COOKIE_NAME}={cookie}'.encode()),
                ],
            )
            self.assertTrue((await reader.connect())[0])
            await drain(reader)
            await sync_to_async(self.client.logout)()
            await reader.send_json_to({'message': 'must be rejected'})
            output = await reader.receive_output(timeout=1)
            self.assertEqual(output['type'], 'websocket.close')
            self.assertEqual(output['code'], 4401)
            await reader.disconnect()
        async_to_sync(body)()

    def test_disabled_user_cannot_keep_reading_a_public_room(self):
        async def body():
            owner = await self.connect_user(self.owner)
            reader = await self.connect_user(self.reader)
            await drain(owner)
            await sync_to_async(User.objects.filter(pk=self.reader.pk).update)(is_active=False)
            await owner.send_json_to({'message': 'after disabling reader'})
            output = await reader.receive_output(timeout=1)
            self.assertEqual(output['type'], 'websocket.close')
            await reader.disconnect()
            await owner.disconnect()
        async_to_sync(body)()

    def test_http_privacy_update_evicts_reader_without_waiting_for_chat(self):
        self.client.force_login(self.owner)

        async def body():
            reader = await self.connect_user(self.reader)
            response = await sync_to_async(self.client.post)(
                '/room/access_test/update/', {'is_private': 'true'},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual((await reader.receive_output(timeout=1))['type'], 'websocket.close')
            await reader.disconnect()
        async_to_sync(body)()

    def test_foreign_origin_cannot_use_an_authenticated_cookie(self):
        from websocket_project.asgi import application as full_application
        self.client.force_login(self.reader)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value

        async def body():
            reader = WebsocketCommunicator(
                full_application, '/ws/chat/access_test/', headers=[
                    (b'origin', b'https://attacker.example'),
                    (b'cookie', f'{settings.SESSION_COOKIE_NAME}={cookie}'.encode()),
                ],
            )
            self.assertFalse((await reader.connect())[0])
            await reader.disconnect()
        async_to_sync(body)()

    def test_insecure_or_local_origins_are_rejected_in_production(self):
        from websocket_project.asgi import application as full_application
        self.client.force_login(self.reader)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value

        async def body():
            for origin in (b'http://video.micutu.com', b'https://localhost:443'):
                reader = WebsocketCommunicator(
                    full_application, '/ws/chat/access_test/', headers=[
                        (b'origin', origin), (b'cookie', f'{settings.SESSION_COOKIE_NAME}={cookie}'.encode()),
                    ],
                )
                self.assertFalse((await reader.connect())[0])
                await reader.disconnect()
        async_to_sync(body)()


class SocketPayloadSecurityTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        consumers._room_members.clear()
        consumers._call_members.clear()
        consumers._room_peers.clear()
        self.user = User.objects.create_user('payload_reader')
        self.room = ChatRoom.objects.create(name='payload_test', owner=self.user)

    def test_malformed_payloads_do_not_crash_a_connection(self):
        async def body():
            comm = WebsocketCommunicator(application(), '/ws/chat/payload_test/')
            comm.scope['user'] = self.user
            self.assertTrue((await comm.connect())[0])
            await drain(comm)
            for payload in [
                {'type': []}, {'type': {}}, {'type': 1},
                {'message': ['invalid']},
                {'type': 'edit_message', 'id': 1, 'message': 5},
                {'type': 'create_poll', 'question': {'x': 1}, 'options': ['a', 'b']},
                {'type': 'set_topic', 'topic': ['invalid']},
                {'message': '\ud800'}, {'message': '\x00'},
                {'type': 'delete_message', 'id': 2**100},
                {'type': 'edit_message', 'id': True, 'message': 'invalid'},
                {'type': 'vote_poll', 'poll_id': 2**100, 'option_id': 2**100},
            ]:
                await comm.send_json_to(payload)
            await comm.send_to(text_data='{"type":' + '[' * 1100 + '0' + ']' * 1100 + '}')
            await comm.send_to(text_data='{"id":' + '9' * 5000 + '}')
            await comm.send_json_to({'message': 'still connected'})
            messages = await drain(comm, timeout=0.2)
            self.assertTrue(any(m.get('message') == 'still connected' for m in messages))
            await comm.disconnect()
        async_to_sync(body)()

    def test_maximum_length_room_supports_peer_groups(self):
        self.room.name = 'r' * 100
        self.room.save()

        async def body():
            comm = WebsocketCommunicator(application(), '/ws/chat/' + self.room.name + '/')
            comm.scope['user'] = self.user
            self.assertTrue((await comm.connect())[0])
            await drain(comm)
            await comm.send_json_to({'type': 'call_join'})
            self.assertTrue(any(m.get('type') == 'call_joined' for m in await drain(comm)))
            await comm.disconnect()
        async_to_sync(body)()
