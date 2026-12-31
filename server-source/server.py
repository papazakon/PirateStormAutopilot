"""One fixed-destination PirateStorm TCP relay with an authenticated control API.

No account credentials or game payloads are logged. The upstream socket is
opened only after a client sends a complete game frame.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import time
from collections import deque
from pathlib import Path

# Keep the original module-level imports available to existing callers.
try:
    from .relay_session import (
        HEADER, MAGIC, MAX_FRAME, Arena, CommandGateway, FinisherMixin, GameSession,
        ItemDetails, ProtocolError, ROCKET_IDS, Rule, ServerAutomation,
        health_states, health_updates, incoming_records, make_game_frame, take_frame,
        update_world,
    )
    from .relay_state import RelayState, SettingsUnavailable as SettingsUnavailable
    from .relay_control import RelayControl
except ImportError:  # Running as /opt/ps-game-relay/server.py.
    from relay_session import (
        HEADER, MAGIC, MAX_FRAME, Arena, CommandGateway, FinisherMixin, GameSession,
        ItemDetails, ProtocolError, ROCKET_IDS, Rule, ServerAutomation,
        health_states, health_updates, incoming_records, make_game_frame, take_frame,
        update_world,
    )
    from relay_state import RelayState, SettingsUnavailable as SettingsUnavailable
    from relay_control import RelayControl


POLICY = (b'<?xml version="1.0"?>\n<cross-domain-policy>'
          b'<allow-access-from domain="*" to-ports="722" secure="false"/>'
          b'</cross-domain-policy>\x00')
LOG = logging.getLogger('ps-game-relay')


class Relay(RelayControl, RelayState):
    def __init__(self, token: str, bind: str, game_port: int, policy_port: int,
                 control_port: int, up_host: str, up_port: int, source_ip: str | None,
                 state_file: Path | None = None):
        self.token = token.strip()
        if len(self.token) < 32:
            raise ValueError('control token too short')
        self.bind = bind
        self.game_port = game_port
        self.policy_port = policy_port
        self.control_port = control_port
        self.up_host = up_host
        self.up_port = up_port
        self.source_ip = source_ip
        self.sessions: dict[str, GameSession] = {}
        self.session_tasks: set[asyncio.Task] = set()
        self._close_task = None
        self.events = deque(maxlen=200)
        self.servers = []
        self.loop = None
        self._initialize_relay_state(state_file)

    def event(self, kind: str, **fields):
        row = {'time': time.time(), 'kind': kind, **fields}
        self.events.append(row)
        LOG.info('%s %s', kind, {k: v for k, v in fields.items()
                                  if k not in ('address',)})

    def warning(self, kind: str, **fields):
        row = {'time': time.time(), 'kind': kind, **fields}
        self.events.append(row)
        LOG.warning('%s %s', kind, {k: v for k, v in fields.items()
                                     if k not in ('address',)})

    async def _accept_game(self, reader, writer):
        if self._close_task is not None or len(self.sessions) >= 64:
            writer.close()
            return
        ident = secrets.token_hex(6)
        session = GameSession(self, ident, reader, writer)
        self.sessions[ident] = session
        task = asyncio.current_task()
        self.session_tasks.add(task)
        try:
            await session.run()
        finally:
            self.session_tasks.discard(task)

    async def _accept_policy(self, reader, writer):
        try:
            await asyncio.wait_for(reader.read(64), 1)
            writer.write(POLICY)
            await asyncio.wait_for(writer.drain(), GameSession.DRAIN_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    async def _wait_listener_closed(self, listener):
        try:
            await asyncio.wait_for(listener.wait_closed(), GameSession.CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            self.event('connection_error', error='TimeoutError',
                       operation='wait_closed', endpoint='listener')
            # Available on Python 3.13+. Older asyncio listeners have no
            # public transport-abort API, but shutdown must still finish.
            abort = getattr(listener, 'abort_clients', None)
            if abort is not None:
                abort()

    async def start(self):
        if self._close_task is not None or self.servers:
            raise RuntimeError('relay already started or closed')
        self.loop = asyncio.get_running_loop()
        endpoints = ((self._accept_game, self.bind, self.game_port),
                     (self._accept_policy, self.bind, self.policy_port),
                     (self._accept_control, '127.0.0.1', self.control_port))
        try:
            for callback, host, port in endpoints:
                server = await asyncio.start_server(callback, host, port)
                if self._close_task is not None:
                    server.close()
                    await self._wait_listener_closed(server)
                    raise RuntimeError('relay closed during startup')
                self.servers.append(server)
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise
        self.persistence_task = asyncio.create_task(self._persistence_loop())
        for server in self.servers:
            LOG.info('listening on %s', server.sockets[0].getsockname())

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self):
        # wait_closed() can wait for connected clients. Close both ends of
        # every session before waiting on any individual listener.
        for server in self.servers:
            server.close()
        for session in tuple(self.sessions.values()):
            session.close_streams()
        tasks = list(self.session_tasks)
        if self.persistence_task is not None:
            tasks.append(self.persistence_task)
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(self._wait_listener_closed(server)
                                   for server in self.servers))
        finally:
            if self.state_dirty:
                self._save_state()

    async def serve(self):
        await self.start()
        listeners = [asyncio.create_task(server.serve_forever()) for server in self.servers]
        try:
            # Cancelling gather(serve_forever(...)) can itself wait for clients
            # before we get a chance to close them. wait() leaves cleanup to us.
            done, _ = await asyncio.wait(listeners, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            await self.close()
            # serve_forever() may be awaiting its own wait_closed() after
            # listener.close(). Do not wait again on an expired listener.
            for task in listeners:
                if not task.done():
                    task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(*listeners, return_exceptions=True),
                                       GameSession.CLOSE_TIMEOUT)
            except asyncio.TimeoutError:
                self.event('connection_error', error='TimeoutError',
                           operation='serve_forever', endpoint='listener')


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--bind', default=os.environ.get('PS_RELAY_BIND', '2.27.29.136'))
    parser.add_argument('--game-port', type=int, default=722)
    parser.add_argument('--policy-port', type=int, default=843)
    parser.add_argument('--control-port', type=int, default=18724)
    parser.add_argument('--upstream', default='170.33.13.202')
    parser.add_argument('--upstream-port', type=int, default=722)
    parser.add_argument('--source-ip', default=os.environ.get('PS_RELAY_SOURCE_IP',
                                                            '2.27.29.136'))
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--state-file', type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    relay = Relay(args.token_file.read_text(encoding='ascii'), args.bind,
                  args.game_port, args.policy_port, args.control_port,
                  args.upstream, args.upstream_port, args.source_ip,
                  args.state_file)
    await relay.serve()


if __name__ == '__main__':
    asyncio.run(main())
