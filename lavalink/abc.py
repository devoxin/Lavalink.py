"""
MIT License

Copyright (c) 2017-present Devoxin

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
import asyncio
import logging
from abc import ABC, abstractmethod
from typing import (TYPE_CHECKING, Any, Dict, Final, Generic, Optional, Sequence,
                    Tuple, TypeVar, Union, cast)
from urllib.parse import urlsplit

from .common import MISSING, VoiceServerUpdateData, VoiceStateUpdateData
from .errors import InvalidTrack, LoadError, RequestError
from .events import Event, TrackLoadFailedEvent
from .server import AudioTrack, RawPlayer, RawPlayerState, RawPlayerVoiceState
from .transport import ConnectionState

if TYPE_CHECKING:
    from .client import Client
    from .node import Node
    from .server import LoadResult

__all__ = (
    "BasePlayer",
    "DeferredAudioTrack",
    "Source",
    "Filter",
)

_log = logging.getLogger(__name__)

FilterValueT = TypeVar('FilterValueT', Dict[str, Any], Sequence[float], Sequence[int], float)
_VOICE_FIELDS = frozenset(('sessionId', 'channelId', 'token', 'endpoint'))


def _valid_voice_endpoint(endpoint: Optional[str]) -> bool:
    if not isinstance(endpoint, str) or not endpoint or any(char.isspace() or char in '#\\' for char in endpoint):
        return False

    try:
        address = urlsplit(f'//{endpoint}')
        port = address.port
    except ValueError:
        return False

    return bool(address.hostname and address.username is None and not address.netloc.endswith(':') and port != 0)


class BasePlayer(ABC):
    """
    Represents the BasePlayer all players must be inherited from.

    Attributes
    ----------
    client: :class:`Client`
        The Lavalink client instance.
    guild_id: :class:`int`
        The guild id of the player.
    node: :class:`Node`
        The node that the player is connected to.
    channel_id: Optional[:class:`int`]
        The ID of the voice channel the player is connected to.
        This could be ``None`` if the player isn't connected.
    current: Optional[:class:`AudioTrack`]
        The currently playing track.
    """
    __slots__ = ('client', 'guild_id', 'node', 'channel_id', 'current', '_next', '_internal_id',
                 '_original_node', '_voice_state', '_voice_lock', '_voice_revision', '_voice_attempt',
                 '_voice_sent', '_voice_invalid', '_voice_left', '_voice_leaving', '_expected_voice_channel', '_voice_destroyed')

    def __init__(self, guild_id: int, node: 'Node'):
        self.client: Final['Client'] = node.manager.client
        self.guild_id: Final[int] = guild_id
        self.node: 'Node' = node
        self.channel_id: Optional[int] = None
        self.current: Optional[AudioTrack] = None

        self._next: Optional[AudioTrack] = None
        self._internal_id: Final[str] = str(guild_id)
        self._original_node: Optional['Node'] = None  # This is used internally for failover.
        self._voice_state: Dict[str, str] = {}
        self._voice_lock = asyncio.Lock()
        self._voice_revision = 0
        self._voice_attempt: Optional[Tuple['Node', str]] = None
        self._voice_sent: Optional[Tuple['Node', str, int]] = None
        self._voice_invalid = False
        self._voice_left = False
        self._voice_leaving = False
        self._expected_voice_channel: Optional[int] = None
        self._voice_destroyed = False

    @abstractmethod
    async def handle_event(self, event: Event):
        """|coro|

        Handles an :class:`Event` received directly from the websocket.

        Parameters
        ----------
        event: :class:`Event`
            The event that will be handled.
        """
        raise NotImplementedError

    @abstractmethod
    async def update_state(self, state: RawPlayerState):
        """|coro|

        .. _state object: https://lavalink.dev/api/websocket#player-state

        Updates this player's state with the `state object`_ received from the server.

        Parameters
        ----------
        state: Dict[:class:`str`, Any]
            The player state.
        """
        raise NotImplementedError

    async def play_track(self,
                         track: Union[AudioTrack, 'DeferredAudioTrack'],
                         start_time: int = MISSING,
                         end_time: int = MISSING,
                         no_replace: bool = MISSING,
                         volume: int = MISSING,
                         pause: bool = MISSING,
                         **kwargs) -> Optional[RawPlayer]:
        """|coro|

        .. _player object: https://lavalink.dev/api/rest.html#Player

        Plays the given track.

        Warning
        -------
        Multiple calls to this method within a short timeframe could cause issues with the player's
        internal state, which can cause errors when processing a :class:`TrackStartEvent`.

        Parameters
        ----------
        track: Union[:class:`AudioTrack`, :class:`DeferredAudioTrack`]
            The track to play.
        start_time: :class:`int`
            The number of milliseconds to offset the track by.
            If left unspecified or ``None`` is provided, the track will start from the beginning.
        end_time: :class:`int`
            The position at which the track should stop playing.
            This is an absolute position, so if you want the track to stop at 1 minute, you would pass 60000.
            The default behaviour is to play until no more data is received from the remote server.
            If left unspecified or ``None`` is provided, the default behaviour is exhibited.
        no_replace: :class:`bool`
            If set to true, operation will be ignored if a track is already playing or paused.
            The default behaviour is to always replace.
            If left unspecified or ``None`` is provided, the default behaviour is exhibited.
        volume: :class:`int`
            The initial volume to set. This is useful for changing the volume between tracks etc.
            If left unspecified or ``None`` is provided, the volume will remain at its current setting.
        pause: :class:`bool`
            Whether to immediately pause the track after loading it.
            The default behaviour is to never pause.
            If left unspecified or ``None`` is provided, the default behaviour is exhibited.
        **kwargs: Any
            The kwargs to use when playing. You can specify any extra parameters that may be
            used by plugins, which offer extra features not supported out-of-the-box by Lavalink.py.

            Note
            ----
            Keyword argument names are given to the server exactly as they are typed, so make sure you don't
            mix up snake_case and camelCase!

        Returns
        -------
        Optional[:class:`RawPlayer`]
            The updated `player object`_, or ``None`` if a request wasn't made due to an empty payload.
        """
        if track is MISSING or not isinstance(track, AudioTrack):
            raise ValueError('track must be an instance of an AudioTrack!')

        options = kwargs

        if start_time is not MISSING:
            if not isinstance(start_time, int) or 0 > start_time:
                raise ValueError('start_time must be an int with a value equal to, or greater than 0')

            options['position'] = start_time

        if end_time is not MISSING:
            if not isinstance(end_time, int) or 1 > end_time:
                raise ValueError('end_time must be an int with a value equal to, or greater than 1')

            options['end_time'] = end_time

        if no_replace is not MISSING:
            if not isinstance(no_replace, bool):
                raise TypeError('no_replace must be a bool')

            options['no_replace'] = no_replace

        if volume is not MISSING:
            if not isinstance(volume, int):
                raise TypeError('volume must be an int')

            options['volume'] = max(min(volume, 1000), 0)

        if pause is not MISSING:
            if not isinstance(pause, bool):
                raise TypeError('pause must be a bool')

            options['paused'] = pause

        playable_track = track.track

        if playable_track is None:
            if not isinstance(track, DeferredAudioTrack):
                raise InvalidTrack('Cannot play the AudioTrack as \'track\' is None, and it is not a DeferredAudioTrack!')

            try:
                playable_track = await track.load(self.client)
            except LoadError as load_error:
                self.client._dispatch_event(TrackLoadFailedEvent(self, track, load_error))
                return

            if playable_track is None:
                self.client._dispatch_event(TrackLoadFailedEvent(self, track, None))
                return

        self._next = track

        if 'user_data' not in options:
            if track.user_data:
                options['user_data'] = track.user_data

        response = await self.node.update_player(guild_id=self._internal_id, encoded_track=playable_track, **options)
        return cast(RawPlayer, response)

    def cleanup(self):
        pass

    async def destroy(self):
        """|coro|

        Destroys the current player instance.

        Shortcut for :func:`PlayerManager.destroy`.
        """
        await self.client.player_manager.destroy(self.guild_id)

    def prepare_voice_update(self, channel_id: Optional[int]) -> None:
        """Call before asking Discord to join, move to or leave a voice channel.

        This lets either Gateway event arrive first without using credentials from
        the previous channel. Pass ``None`` before requesting a leave. For a rejoin
        to the same channel, wait for the bot's disconnected voice state first.
        """
        if self._voice_destroyed or (channel_id is not None and channel_id == self.channel_id):
            return

        self._clear_voice_state()
        self._expected_voice_channel = channel_id
        self._voice_leaving = channel_id is None

    def _clear_voice_state(self):
        self._voice_state.clear()
        self._voice_revision += 1
        self._voice_attempt = None
        self._voice_sent = None
        self._voice_invalid = False
        self._voice_leaving = False
        self._expected_voice_channel = None

    def _close_voice_state(self):
        self._voice_destroyed = True
        self.channel_id = None
        self._clear_voice_state()

    def _invalidate_voice_session(self, node: 'Node'):
        if self._voice_attempt != (node, node.session_id):
            return

        self._voice_invalid = True
        self._voice_state.pop('endpoint', None)
        self._voice_state.pop('token', None)
        self._voice_revision += 1
        self._voice_sent = None
        self._voice_attempt = None
        _log.debug('[Player:%s] Discord voice session invalidated by close code 4006', self.guild_id)

    async def _voice_server_update(self, data: VoiceServerUpdateData):
        if self._voice_destroyed or self._voice_invalid or self._voice_leaving:
            return

        if self._voice_left and self._expected_voice_channel is None:
            return

        endpoint = data['endpoint']
        token = data['token']
        if endpoint is None or not _valid_voice_endpoint(endpoint) or not isinstance(token, str) or not token.strip():
            # Discord sends a null endpoint while reallocating a voice server.
            self._voice_state.pop('endpoint', None)
            self._voice_state.pop('token', None)
            self._voice_revision += 1
            return

        if (endpoint, token) != (self._voice_state.get('endpoint'), self._voice_state.get('token')):
            self._voice_state.update(endpoint=endpoint, token=token)
            self._voice_revision += 1

        await self._dispatch_voice_update()

    async def _voice_state_update(self, data: VoiceStateUpdateData):
        if self._voice_destroyed:
            return

        raw_channel_id = data['channel_id']
        if not raw_channel_id:
            self.channel_id = None
            self._clear_voice_state()
            self._voice_left = True
            return

        channel_id = int(raw_channel_id)
        if self._voice_leaving or (self._expected_voice_channel is not None and channel_id != self._expected_voice_channel):
            return

        self.channel_id = channel_id
        self._voice_left = False
        session_id = data.get('session_id')
        current_channel = self._voice_state.get('channelId')
        current_session = self._voice_state.get('sessionId')
        channel = str(channel_id)

        if not isinstance(session_id, str) or not session_id.strip():
            # Keep the 4006 fence until a valid state establishes a new binding.
            if not self._voice_invalid:
                expected_channel = self._expected_voice_channel
                self._clear_voice_state()
                self._expected_voice_channel = expected_channel
            return

        if current_channel is not None and (current_channel != channel or current_session != session_id):
            self._clear_voice_state()

        self._expected_voice_channel = None
        self._voice_state.update(channelId=channel, sessionId=session_id)
        await self._dispatch_voice_update()

    async def _dispatch_voice_update(self):
        if not _VOICE_FIELDS.issubset(self._voice_state):
            return

        # Gateway callbacks update the pending state before waiting for HTTP.
        # Read it again under the lock so queued callbacks send only the latest snapshot.
        async with self._voice_lock:
            await self._update_node_voice()

    async def _update_node_voice(self, **options):
        """Send the latest complete state. The caller holds the voice lock."""
        node = self.node
        session_id = node.session_id
        if self._voice_destroyed or not session_id:
            return
        if node.state != ConnectionState.READY and node._transport._connection_task is not None:
            return

        sent = (node, session_id, self._voice_revision)
        if self._voice_sent != sent and _VOICE_FIELDS.issubset(self._voice_state):
            options['voice_state'] = cast(RawPlayerVoiceState, self._voice_state.copy())
            attempt = (node, session_id)
            self._voice_attempt = attempt
            try:
                await node.update_player(guild_id=self._internal_id, **options)
            except RequestError as error:
                close = 'voice connection failed: gateway closed during handshake: 4006'
                message = error.message
                if (self._voice_attempt is attempt and error.status == 500 and isinstance(message, str)
                        and (message == close or message.startswith(close + ' '))):
                    self._invalidate_voice_session(node)
                raise

            if self._voice_attempt is attempt:
                self._voice_sent = sent
        elif options:
            await node.update_player(guild_id=self._internal_id, **options)

    async def _node_ready(self, resumed: bool, was_unavailable: bool):
        if not resumed and was_unavailable:
            await self.change_node(self.node)
        else:
            await self._dispatch_voice_update()

    @abstractmethod
    async def node_unavailable(self):
        """|coro|

        Called when a player's node becomes unavailable.
        Useful for changing player state before it's moved to another node.
        """
        raise NotImplementedError

    @abstractmethod
    async def change_node(self, node: 'Node'):
        """|coro|

        Called when a node change is requested for the current player instance.

        Parameters
        ----------
        node: :class:`Node`
            The new node to switch to.
        """
        raise NotImplementedError


class DeferredAudioTrack(ABC, AudioTrack):
    """
    Similar to an :class:`AudioTrack`, however this track only stores metadata up until it's
    played, at which time :func:`load` is called to retrieve a base64 string which is then used for playing.

    Note
    ----
    For implementation: The ``track`` field need not be populated as this is done later via
    the :func:`load` method. You can optionally set ``self.track`` to the result of :func:`load`
    during implementation, as a means of caching the base64 string to avoid fetching it again later.
    This should serve the purpose of speeding up subsequent play calls in the event of repeat being enabled,
    for example.
    """
    __slots__ = ()

    @abstractmethod
    async def load(self, client: 'Client') -> Optional[str]:
        """|coro|

        Retrieves a base64 string that's playable by Lavalink.
        For example, you can use this method to search Lavalink for an identical track from other sources,
        which you can then use the base64 string of to play the track on Lavalink.

        Parameters
        ----------
        client: :class:`Client`
            This will be an instance of the Lavalink client 'linked' to this track.

        Returns
        -------
        Optional[:class:`str`]
            A Lavalink-compatible base64-encoded string containing track metadata.
            If a track string cannot be returned, you may return ``None`` or throw a :class:`LoadError`.
        """
        raise NotImplementedError


class Source(ABC):
    __slots__ = ('name',)

    def __init__(self, name: str):
        self.name: str = name

    def __eq__(self, other):
        if self.__class__ is other.__class__:
            return self.name == other.name

        return False

    def __hash__(self):
        return hash(self.name)

    @abstractmethod
    async def load_item(self, client: 'Client', query: str) -> Optional['LoadResult']:
        """|coro|

        Loads a track with the given query.

        Parameters
        ----------
        client: :class:`Client`
            The Lavalink client. This could be useful for performing a Lavalink search
            for an identical track from other sources, if needed.
        query: :class:`str`
            The search query that was provided.

        Returns
        -------
        Optional[:class:`LoadResult`]
            A LoadResult, or ``None`` if there were no matches for the provided query.
        """
        raise NotImplementedError

    def __repr__(self):
        return f'<Source name={self.name}>'


class Filter(ABC, Generic[FilterValueT]):
    """
    A class representing a Lavalink audio filter.

    Parameters
    ----------
    values: Union[Dict[str, Any], Sequence[Union[float, int]], float]
        The values for this filter.
    plugin_filter: :class:`bool`
        Whether this filter is part of a Lavalink plugin. Typically, this will be ``True``
        when creating your own filters.

    Attributes
    ----------
    values: Union[Dict[str, Any], Sequence[Union[float, int]], float]
        The values for this filter.
    plugin_filter: :class:`bool`
        Whether this filter is part of a Lavalink plugin.
    """
    __slots__ = ('values', 'plugin_filter')

    def __init__(self, values: FilterValueT, plugin_filter: bool = False):
        self.values: FilterValueT = values
        self.plugin_filter: Final[bool] = plugin_filter

    @abstractmethod
    def update(self, **kwargs):
        """ Updates the internal values to match those provided. """
        raise NotImplementedError

    @abstractmethod
    def serialize(self) -> Dict[str, FilterValueT]:
        """
        Transforms the internal values into a dict matching the structure Lavalink expects.

        Example:

            .. code:: python

                return {"yourCustomFilter": {"gain": 5}}
        """
        raise NotImplementedError
