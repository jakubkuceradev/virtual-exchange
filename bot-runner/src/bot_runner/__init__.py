"""Base strategy and runtime for trading bots on the Virtual Exchange.

Layers, each depending only on the ones listed before it:

- ``bot_runner.strategy``: what strategy authors import; pure, no I/O.
- ``bot_runner.transport``: the exchange's REST API and WebSocket protocol.
- ``bot_runner.host``: the boundary through which a session calls a strategy.
- ``bot_runner.session``: one bot trading one account; connects, synchronises
  and executes actions.
- ``bot_runner.engine``: runs one session per bot, as the website backend
  commands through Redis.
"""
