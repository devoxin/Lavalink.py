Quickstart
==========

Setting up Lavalink server
--------------------------
Download the latest `Lavalink.jar <https://github.com/lavalink-devs/Lavalink/releases/>`_
Place an ``application.yml`` file in the same directory. The file should look like `this <https://github.com/lavalink-devs/Lavalink/blob/master/LavalinkServer/application.yml.example/>`_.

Run ``java -jar Lavalink.jar`` in the directory of the jar.

Using Lavalink.py
-----------------
This example uses `discord.py <https://github.com/Rapptz/discord.py/>`_ with
`Lavalink v4.2 or newer <https://github.com/lavalink-devs/Lavalink/releases/>`_ for Discord voice with DAVE.

Place the `example cog <https://github.com/Devoxin/Lavalink.py/blob/master/examples/music.py>`_ in your cogs folder or anywhere in your bot's file directory.
To add the cog you will need to add this line to your main bot file.

.. code-block:: python

    Bot.add_cog('directory.music')

Integrating Discord voice
-------------------------

Forward the bot's ``VOICE_STATE_UPDATE`` and the guild's ``VOICE_SERVER_UPDATE`` to
:meth:`lavalink.Client.voice_update_handler` in Gateway dispatch order. Before
requesting a join or channel move, call :meth:`lavalink.BasePlayer.prepare_voice_update`
with the target channel ID. Pass ``None`` before requesting a leave. The player
can then pair either order of the two join events.

On :class:`lavalink.WebSocketClosedEvent` with code ``4006``, Lavalink.py stops
sending the invalid voice credentials. To reconnect, have the bot send a
Gateway voice disconnect and wait for its own voice state with ``channel_id: null``.
Then call ``prepare_voice_update`` with the target channel and request a new join.
Keep recovery bounded and serialize requests per guild. A synchronous Kairo
handshake can report the same close through the PATCH's ``RequestError``.
