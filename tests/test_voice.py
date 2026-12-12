import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web

from lavalink import BasePlayer, Client, ConnectionState, Node
from lavalink.errors import RequestError
from lavalink.events import NodeReadyEvent, WebSocketClosedEvent
from lavalink.server import AudioTrack


USER = '11'
GUILD = 21
CHANNEL = '31'
SESSION = 'discord-session'
ENDPOINT = 'c-fra12.discord.media:443'
TRACK = {
    'encoded': 'encoded-track',
    'info': {'identifier': 'id', 'isSeekable': True, 'author': 'author', 'length': 60000,
             'isStream': False, 'position': 0, 'title': 'title', 'uri': 'https://example.com',
             'artworkUrl': None, 'isrc': None, 'sourceName': 'http'},
}


def voice(token='voice-one', channel=CHANNEL, session=SESSION, endpoint=ENDPOINT):
    return {'sessionId': session, 'channelId': channel, 'token': token, 'endpoint': endpoint}


def close_frame(code=4006, guild=GUILD):
    return {'op': 'event', 'type': 'WebSocketClosedEvent', 'guildId': str(guild),
            'code': code, 'reason': 'Session is no longer valid.', 'byRemote': True}


class Gateway:
    def __init__(self, client):
        self.client = client

    async def state(self, channel=CHANNEL, session=SESSION, guild=GUILD, user=USER):
        data = {'guild_id': str(guild), 'channel_id': channel, 'user_id': user}
        if session is not None:
            data['session_id'] = session
        await self.client.voice_update_handler({'t': 'VOICE_STATE_UPDATE', 'd': data})

    async def server(self, token='voice-one', endpoint=ENDPOINT, guild=GUILD):
        await self.client.voice_update_handler({
            't': 'VOICE_SERVER_UPDATE',
            'd': {'guild_id': str(guild), 'token': token, 'endpoint': endpoint},
        })

    async def join(self):
        await self.state()
        await self.server()


class CustomPlayer(BasePlayer):
    def __init__(self, guild_id, node):
        super().__init__(guild_id, node)
        self.moves = []

    async def handle_event(self, event):
        pass

    async def update_state(self, state):
        pass

    async def node_unavailable(self):
        pass

    async def change_node(self, node):
        self.moves.append(node)
        self.node = node


class VoiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = Client(USER, connect_back=True)
        self.addAsyncCleanup(self.client.close)
        self.node = self.client.add_node('localhost', 2333, 'password', 'eu', session_id='node-one', connect=False)
        self.other = self.client.add_node('localhost', 2334, 'password', 'eu', session_id='node-two', connect=False)
        self.player = self.client.player_manager.create(GUILD, node=self.node)
        self.gateway = Gateway(self.client)
        self.updates = []
        self.deletes = []
        self.record_update = self._record_update
        self.record_delete = self._record_delete

        async def update(node, **kwargs):
            await self.record_update(node, kwargs)

        async def delete(node, guild_id):
            await self.record_delete(node, guild_id)

        for name, effect in (('update_player', update), ('destroy_player', delete)):
            patcher = patch.object(Node, name, autospec=True, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _record_update(self, node, kwargs):
        self.updates.append((node, kwargs))

    async def _record_delete(self, node, guild_id):
        self.deletes.append((node, str(guild_id)))

    def sent_voice(self):
        return [data['voice_state'] for _, data in self.updates if 'voice_state' in data]

    async def test_state_first_and_duplicate_events(self):
        await self.gateway.state()
        self.assertEqual(self.updates, [])
        await self.gateway.server()
        await self.gateway.state()
        await self.gateway.server()
        self.assertEqual(self.sent_voice(), [voice()])

    async def test_server_first_and_other_user(self):
        await self.gateway.server()
        await self.gateway.state(user='12')
        self.assertEqual(self.updates, [])
        await self.gateway.state()
        self.assertEqual(self.sent_voice(), [voice()])

    async def test_token_rotation_and_region_reallocation(self):
        await self.gateway.join()
        await self.gateway.server('voice-two')
        await self.gateway.server('ignored', None)
        for bad in ('', ' ', '/voice', 'host:incorrect'):
            await self.gateway.server('ignored', bad)
        endpoint = 'weu.discord.media:443/31'
        await self.gateway.server('voice-three', endpoint)
        self.assertEqual(self.sent_voice(), [voice(), voice('voice-two'), voice('voice-three', endpoint=endpoint)])

    async def test_channel_change_keeps_session_identifier_but_waits_for_server(self):
        await self.gateway.join()
        await self.gateway.state(channel='32')
        self.assertEqual(self.sent_voice(), [voice()])
        await self.gateway.server('voice-two')
        self.assertEqual(self.sent_voice(), [voice(), voice('voice-two', channel='32')])

    async def test_session_change_waits_for_server(self):
        await self.gateway.join()
        await self.gateway.state(session='new-session')
        self.assertEqual(self.sent_voice(), [voice()])
        await self.gateway.server('voice-two')
        self.assertEqual(self.sent_voice(), [voice(), voice('voice-two', session='new-session')])

    async def test_announced_move_with_server_first_ignores_old_channel(self):
        await self.gateway.join()
        self.player.prepare_voice_update(32)
        await self.gateway.server('voice-two')
        await self.gateway.state()
        self.assertEqual(self.sent_voice(), [voice()])
        await self.gateway.state(channel='32')
        self.assertEqual(self.sent_voice(), [voice(), voice('voice-two', channel='32')])

    async def test_missing_session_never_falls_back_to_old_value(self):
        await self.gateway.join()
        await self.gateway.state(channel='32', session=None)
        await self.gateway.server('voice-two')
        self.assertEqual(self.sent_voice(), [voice()])
        await self.gateway.state(channel='32', session='new-session')
        self.assertEqual(self.sent_voice(), [voice(), voice('voice-two', channel='32', session='new-session')])

    async def test_disconnect_during_patch_discards_pending_updates(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def delayed_update(node, kwargs):
            entered.set()
            await finish.wait()
            await self._record_update(node, kwargs)

        self.record_update = delayed_update
        await self.gateway.state()
        in_flight = asyncio.create_task(self.gateway.server())
        await asyncio.wait_for(entered.wait(), 1)
        later = asyncio.create_task(self.gateway.server('obsolete'))
        await asyncio.sleep(0)
        await self.gateway.state(channel=None)
        self.assertIsNone(self.player.channel_id)
        finish.set()
        await asyncio.wait_for(asyncio.gather(in_flight, later), 1)
        self.assertEqual(self.sent_voice(), [voice()])
        await self.gateway.state(session='new-session')
        self.assertEqual(len(self.updates), 1)
        await self.gateway.server('fresh')
        self.assertEqual(self.sent_voice()[-1], voice('fresh', session='new-session'))

    async def test_late_events_during_and_after_an_explicit_leave(self):
        await self.gateway.join()
        self.player.prepare_voice_update(None)
        await self.gateway.state()
        await self.gateway.server('late')
        await self.gateway.state(channel=None)
        await self.gateway.server('late')
        await self.gateway.state()
        await self.node._transport._handle_event(close_frame())
        self.assertEqual(self.sent_voice(), [voice()])
        await self.gateway.server('fresh')
        self.assertEqual(self.sent_voice()[-1], voice('fresh'))

    async def test_reconnect_coalesces_pending_updates_and_uses_immutable_snapshot(self):
        entered = asyncio.Event()
        finish = asyncio.Event()
        started = []

        async def delayed_update(node, kwargs):
            started.append(kwargs)
            if len(started) == 1:
                entered.set()
                await finish.wait()
            await self._record_update(node, kwargs)

        self.record_update = delayed_update
        await self.gateway.state()
        in_flight = asyncio.create_task(self.gateway.server())
        await asyncio.wait_for(entered.wait(), 1)
        stale = asyncio.create_task(self.gateway.server('obsolete'))
        await asyncio.sleep(0)
        await self.gateway.state(channel=None)
        await self.gateway.state(session='new-session')
        fresh = asyncio.create_task(self.gateway.server('fresh'))
        await asyncio.sleep(0)
        count_before_response = len(started)
        finish.set()
        await asyncio.wait_for(asyncio.gather(in_flight, stale, fresh), 1)
        self.assertEqual(count_before_response, 1)
        self.assertEqual(self.sent_voice(), [voice(), voice('fresh', session='new-session')])

    async def test_invalid_session_rejects_rotated_tokens_in_only_one_guild(self):
        other_guild = GUILD + 1
        self.client.player_manager.create(other_guild, node=self.node)
        await self.gateway.join()
        await self.node._transport._handle_event(close_frame())
        for token in ('voice-two', 'voice-three', 'voice-four'):
            await self.gateway.server(token)
            await self.gateway.state()
        await self.gateway.server('voice-five', 'weu.discord.media:443/32', other_guild)
        await self.gateway.state(channel='32', guild=other_guild)
        self.assertEqual(self.sent_voice(), [voice(), voice('voice-five', channel='32', endpoint='weu.discord.media:443/32')])
        await self.gateway.state(channel=None)
        self.player.prepare_voice_update(int(CHANNEL))
        await self.gateway.server('fresh')
        await self.gateway.state()
        self.assertEqual(self.sent_voice()[-1], voice('fresh'))

    async def test_migration_sends_complete_voice_with_track_and_ignores_old_node_close(self):
        await self.gateway.join()
        self.player.current = AudioTrack(TRACK)
        await self.player.change_node(self.other)
        await self.node._transport._handle_event(close_frame())
        await self.gateway.server('voice-two')
        self.assertEqual(self.deletes, [(self.node, str(GUILD))])
        self.assertEqual(self.updates[1][0], self.other)
        self.assertEqual(self.updates[1][1]['encoded_track'], 'encoded-track')
        self.assertEqual(self.sent_voice(), [voice(), voice(), voice('voice-two')])

    async def test_automatic_failover_and_connect_back_forward_voice_for_an_idle_player(self):
        await self.gateway.join()
        self.other._transport._state = ConnectionState.READY
        await self.client.node_manager._handle_node_disconnect(self.node)
        self.assertIs(self.player.node, self.other)
        self.assertIs(self.player._original_node, self.node)
        await self.node._transport._handle_message({'op': 'ready', 'sessionId': 'node-new', 'resumed': False})
        self.assertIs(self.player.node, self.node)
        self.assertIsNone(self.player._original_node)
        self.assertEqual([node for node, _ in self.updates], [self.node, self.other, self.node])
        self.assertEqual(self.sent_voice(), [voice(), voice(), voice()])

    async def test_migration_never_replays_invalid_credentials(self):
        await self.gateway.join()
        await self.node._transport._handle_event(close_frame())
        self.player.current = AudioTrack(TRACK)
        await self.player.change_node(self.other)
        self.assertEqual(self.sent_voice(), [voice()])
        self.assertEqual(self.updates[-1][1]['encoded_track'], 'encoded-track')
        await self.gateway.server('still-invalid')
        self.assertEqual(self.sent_voice(), [voice()])

    async def test_custom_player_restore_callback_only_runs_for_new_session(self):
        player = self.client.player_manager.create(GUILD + 1, node=self.node, cls=CustomPlayer)
        await self.client.node_manager._handle_node_disconnect(self.node)
        await self.node._transport._handle_message({'op': 'ready', 'sessionId': 'node-one', 'resumed': True})
        self.assertEqual(player.moves, [])
        self.node._transport._state = ConnectionState.DISCONNECTED
        await self.client.node_manager._handle_node_disconnect(self.node)
        await self.node._transport._handle_message({'op': 'ready', 'sessionId': 'node-new', 'resumed': False})
        self.assertEqual(player.moves, [self.node])

    async def test_idle_migration_and_destroy_do_not_leave_pending_voice(self):
        await self.gateway.join()
        await self.player.change_node(self.other)
        self.assertEqual(self.sent_voice(), [voice(), voice()])
        await self.player.destroy()
        await self.gateway.server('discarded')
        self.assertEqual(self.player._voice_state, {})
        self.assertEqual(self.deletes, [(self.node, str(GUILD)), (self.other, str(GUILD))])

    async def test_migration_waits_for_active_patch_and_coalesces_new_credentials(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def delayed_update(node, kwargs):
            if not self.updates:
                entered.set()
                await finish.wait()
            await self._record_update(node, kwargs)

        self.record_update = delayed_update
        initial = asyncio.create_task(self.gateway.join())
        await asyncio.wait_for(entered.wait(), 1)
        migration = asyncio.create_task(self.player.change_node(self.other))
        await asyncio.sleep(0)
        rotation = asyncio.create_task(self.gateway.server('rotated'))
        await asyncio.sleep(0)
        before_response = self.deletes.copy()
        finish.set()
        await asyncio.wait_for(asyncio.gather(initial, migration, rotation), 1)
        self.assertEqual(before_response, [])
        self.assertEqual(self.sent_voice(), [voice(), voice('rotated')])
        self.assertEqual([node for node, _ in self.updates], [self.node, self.other])

    async def test_destroy_orders_delete_before_patch_from_replacement_player(self):
        await self.gateway.join()
        entered = asyncio.Event()
        finish = asyncio.Event()
        operations = []

        async def delete(node, guild_id):
            entered.set()
            await finish.wait()
            operations.append('delete')

        async def update(node, kwargs):
            operations.append('patch')

        self.record_update = update
        self.record_delete = delete
        destruction = asyncio.create_task(self.player.destroy())
        await asyncio.wait_for(entered.wait(), 1)
        replacement = self.client.player_manager.create(GUILD, node=self.node)
        self.assertIsNot(replacement, self.player)
        connection = asyncio.create_task(self.gateway.join())
        await asyncio.sleep(0)
        finish.set()
        await asyncio.wait_for(asyncio.gather(destruction, connection), 1)

        self.assertEqual(operations, ['delete', 'patch'])
        self.assertEqual(self.player._voice_state, {})
        self.assertEqual(replacement.channel_id, int(CHANNEL))

    async def test_blocked_patch_on_one_guild_does_not_block_another(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def delayed_update(node, kwargs):
            if kwargs['guild_id'] == str(GUILD):
                entered.set()
                await finish.wait()
            await self._record_update(node, kwargs)

        self.record_update = delayed_update
        other_guild = GUILD + 1
        self.client.player_manager.create(other_guild, node=self.node)
        connection = asyncio.create_task(self.gateway.join())
        await asyncio.wait_for(entered.wait(), 1)
        try:
            await self.gateway.state(guild=other_guild)
            await asyncio.wait_for(self.gateway.server('independent', guild=other_guild), 1)
            self.assertEqual(self.sent_voice(), [voice('independent')])
        finally:
            finish.set()
            await asyncio.wait_for(connection, 1)

    async def test_nonstandard_transport_close_code_survives_missing_close_frame(self):
        socket = Mock(close_code=4500)
        socket.receive = AsyncMock(return_value=aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None))
        code, _, cancelled = await self.node._transport._listen(socket)
        self.assertEqual(code, 4500)
        self.assertFalse(cancelled)

    async def test_network_errors_propagate_and_later_update_can_progress(self):
        for error in (asyncio.TimeoutError(), aiohttp.ClientConnectionError('offline')):
            async def fail(node, kwargs, failure=error):
                raise failure

            self.record_update = fail
            await self.gateway.state()
            with self.assertRaises(type(error)):
                await self.gateway.server()
            self.record_update = self._record_update
            await self.gateway.server()
            await self.gateway.state(channel=None)
        self.assertEqual(self.sent_voice(), [voice(), voice()])


class VoiceHTTPTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patches = []
        self.deletes = []
        self.socket = None
        self.ready_events = asyncio.Queue()
        self.socket_opened = asyncio.Queue()
        self.closed_events = asyncio.Queue()
        self.headers = []
        self.session = 'node-session'
        self.resumed = False
        self.http_error = None
        self.ready_gate = None
        self.patch_gate = None
        self.reset_connection = False
        self.app = web.Application()
        self.app.router.add_get('/v4/websocket', self.websocket)
        self.app.router.add_patch('/v4/sessions/{session}/players/{guild}', self.patch_player)
        self.app.router.add_delete('/v4/sessions/{session}/players/{guild}', self.delete_player)
        runner = web.AppRunner(self.app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        self.client = Client(USER, request_timeout=aiohttp.ClientTimeout(total=2), request_tracebacks=True)
        self.addAsyncCleanup(self.client.close)
        self.client.add_event_hook(self.ready_events.put, event=NodeReadyEvent)
        self.client.add_event_hook(self.closed_events.put, event=WebSocketClosedEvent)
        port = runner.addresses[0][1]
        self.node = self.client.add_node('127.0.0.1', port, 'password', 'eu', connect=False)
        await self.node.connect()
        await asyncio.wait_for(self.ready_events.get(), 2)
        self.player = self.client.player_manager.create(GUILD, node=self.node)
        self.gateway = Gateway(self.client)
        await self.socket_opened.get()

    async def websocket(self, request):
        self.headers.append(request.headers.get('Session-Id'))
        self.socket = web.WebSocketResponse()
        await self.socket.prepare(request)
        await self.socket_opened.put(self.socket)
        if self.ready_gate is not None:
            await self.ready_gate.wait()
        await self.socket.send_json({'op': 'ready', 'sessionId': self.session, 'resumed': self.resumed})
        async for _ in self.socket:
            pass
        return self.socket

    async def patch_player(self, request):
        body = await request.json()
        self.patches.append((request.match_info['session'], request.match_info['guild'], body))
        if self.patch_gate is not None:
            await self.patch_gate.wait()
        if self.reset_connection:
            request.transport.close()
        if self.http_error:
            return web.json_response(self.http_error(body), status=500)
        return web.json_response({})

    async def delete_player(self, request):
        self.deletes.append((request.match_info['session'], request.match_info['guild']))
        return web.Response(status=204)

    async def test_production_shape_with_4006_and_isolation(self):
        await self.gateway.join()
        await self.socket.send_json(close_frame())
        closed = await asyncio.wait_for(self.closed_events.get(), 2)
        self.assertEqual(closed.code, 4006)
        for token in ('voice-two', 'voice-three', 'voice-four'):
            await self.gateway.server(token)
        self.client.player_manager.create(GUILD + 1, node=self.node)
        endpoint = 'weu.discord.media:443/32'
        await self.gateway.state(channel='32', guild=GUILD + 1)
        await self.gateway.server('voice-five', endpoint, guild=GUILD + 1)
        self.assertEqual(self.patches, [
            (self.session, str(GUILD), {'voice': voice()}),
            (self.session, str(GUILD + 1), {'voice': voice('voice-five', '32', endpoint=endpoint)}),
        ])

    async def test_kairo_synchronous_handshake_close_propagates_http_error_and_blocks_replay(self):
        self.http_error = lambda _: {'message': 'voice connection failed: gateway closed during handshake: 4006 Session is no longer valid.'}
        with self.assertRaises(RequestError):
            await self.gateway.join()
        self.http_error = None
        await self.gateway.server('voice-two')
        self.assertEqual(len(self.patches), 1)

    async def test_token_redacted_in_request_log_and_server_error(self):
        self.http_error = lambda body: {'message': 'invalid ' + body['voice']['token'], 'trace': str(body)}
        with self.assertLogs('lavalink.transport', 'DEBUG') as logs:
            with self.assertRaises(RequestError) as failure:
                await self.gateway.join()
        self.assertNotIn('voice-one', '\n'.join(logs.output))
        self.assertNotIn('voice-one', str(failure.exception))
        self.assertNotIn('voice-one', failure.exception.trace)

    async def test_http_timeout_and_connection_reset_release_voice_lock(self):
        self.patch_gate = asyncio.Event()
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await self.gateway.join()
        finally:
            self.patch_gate.set()
            self.patch_gate = None

        self.reset_connection = True
        with self.assertRaises(aiohttp.ClientConnectionError):
            await self.gateway.server('network-reset')
        self.reset_connection = False
        await self.gateway.server('fresh')
        self.assertEqual([body['voice']['token'] for _, _, body in self.patches], ['voice-one', 'network-reset', 'fresh'])

    async def test_gateway_updates_wait_for_new_lavalink_session(self):
        await self.gateway.join()
        self.ready_gate = asyncio.Event()
        self.session = 'replacement-session'
        await self.socket.close()
        await asyncio.wait_for(self.socket_opened.get(), 2)
        try:
            await self.gateway.server('fresh')
            self.assertEqual(len(self.patches), 1)
        finally:
            self.ready_gate.set()

        await asyncio.wait_for(self.ready_events.get(), 2)
        await asyncio.wait_for(self.player._dispatch_voice_update(), 2)
        self.assertEqual(self.patches[-1], (self.session, str(GUILD), {'voice': voice('fresh')}))
        self.assertEqual(len(self.patches), 2)

    async def test_ambiguous_kairo_close_does_not_fabricate_4006(self):
        await self.gateway.join()
        await self.socket.send_json(close_frame(code=1006))
        await asyncio.wait_for(self.closed_events.get(), 2)
        await self.gateway.server('fresh')
        self.assertEqual(len(self.patches), 2)

    async def test_shutdown_drains_transport_tasks(self):
        await self.gateway.join()
        await asyncio.wait_for(self.client.close(), 2)
        self.assertEqual(self.player._voice_state, {})
        self.assertIsNone(self.node._transport._connection_task)
        self.assertEqual(self.node._transport._lifecycle_tasks, set())

    async def test_resume_keeps_existing_player_and_new_session_restores_it(self):
        await self.gateway.join()
        self.player.current = AudioTrack(TRACK)
        await self.socket.send_json(close_frame(code=4015))
        await asyncio.wait_for(self.closed_events.get(), 2)
        self.resumed = True
        await self.socket.close(code=4500)
        ready = await asyncio.wait_for(self.ready_events.get(), 2)
        self.assertTrue(ready.resumed)
        self.assertEqual(len(self.patches), 1)
        self.resumed = False
        self.session = 'replacement-session'
        await self.socket.close()
        ready = await asyncio.wait_for(self.ready_events.get(), 2)
        self.assertFalse(ready.resumed)
        self.assertEqual(self.headers, [None, 'node-session', 'node-session'])
        # Wait until ready processing completes. Its event may be delivered during the PATCH.
        await asyncio.wait_for(self.player._dispatch_voice_update(), 2)
        self.assertEqual(self.deletes, [])
        self.assertEqual(len(self.patches), 2)
        self.assertEqual(self.patches[-1][0], self.session)
        self.assertEqual(self.patches[-1][2]['track'], {'encoded': 'encoded-track'})
