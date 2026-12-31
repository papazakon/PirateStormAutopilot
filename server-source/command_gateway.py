"""Single server boundary for writing automation commands to the game.

Feature state machines decide *what* should happen. This gateway owns framing,
sequence updates, arena command reservation, socket writes and observation of
the exact outgoing timestamp. It is intentionally unaware of feature timing
policy and retry counts.
"""

import time


class CommandGateway:
    def __init__(self, session, frame_factory, wall_clock=None,
                 monotonic_clock=None):
        self.session = session
        self.frame_factory = frame_factory
        self.wall_clock = wall_clock or time.time
        self.monotonic_clock = monotonic_clock or time.monotonic

    @staticmethod
    def normalize(messages):
        normalized = []
        for message_id, payload in messages:
            message_id = int(message_id)
            payload = bytes(payload)
            if not 1 <= message_id <= 65535 or len(payload) > 4096:
                raise ValueError('invalid injected message')
            normalized.append((message_id, payload))
        return normalized

    async def inject_locked(self, messages, source):
        session = self.session
        if session.up_writer is None or session.last_forwarded_seq is None:
            return {'ok': False, 'error': 'game socket is not ready'}
        normalized = self.normalize(messages)
        if not normalized:
            return {'ok': True, 'sent': 0}

        if source != 'arena' and any(
                kind in (1130, 1579) for kind, _body in normalized):
            if session.arena.reserved():
                session.relay.event(
                    'arena_order_blocked', session=session.id,
                    uid=session.uid, source=source)
                return {'ok': False, 'error': 'arena order reserve'}
            if session.arena.awaiting is not None:
                for kind, body in normalized:
                    session.arena.other_send(session, kind, body)

        seq = (session.last_forwarded_seq + 1) & 65535
        frames = []
        for message_id, payload in normalized:
            frames.append(self.frame_factory(seq, message_id, payload))
            seq = (seq + 1) & 65535
        sent_at = self.wall_clock()
        write_mono = self.monotonic_clock()
        session.up_writer.write(b''.join(frames))
        session.last_forwarded_seq = (seq - 1) & 65535
        session.seq_offset = (session.seq_offset + len(frames)) & 65535
        await session._drain(session.up_writer)
        if session.automation is not None:
            for message_id, payload in normalized:
                session.automation.observe(
                    'out', message_id, payload, source,
                    event_time=sent_at, write_mono=write_mono)
        return {'ok': True, 'sent': len(frames),
                'last_seq': session.last_forwarded_seq,
                'write_mono': write_mono}
