"""Bounded input and output for a single incoming control HTTP request.

This layer never dispatches, schedules, or retries work. The server keeps
authentication and business decisions. Every request closes its connection.
"""

import asyncio
import json

HEADER_SECONDS = 3.0
BODY_SECONDS = 3.0
WRITE_SECONDS = 3.0
MAX_BODY = 131072
MAX_FIELDS = 40


async def _headers(reader):
    request = await reader.readline()
    if len(request) > 1024 or not request.endswith(b'\n'):
        raise ValueError('invalid request line')
    method, path, version = request.decode('ascii').strip().split(' ', 2)
    if not method or not path or version not in ('HTTP/1.0', 'HTTP/1.1'):
        raise ValueError('invalid request line')
    headers = {}
    for index in range(MAX_FIELDS + 1):
        line = await reader.readline()
        if line in (b'\r\n', b'\n'):
            return method, path, headers
        if index == MAX_FIELDS or len(line) > 2048 or not line.endswith(b'\n'):
            raise ValueError('incomplete or oversized headers')
        key, value = line.decode('latin1').split(':', 1)
        key = key.strip().lower()
        if not key or key == 'transfer-encoding':
            raise ValueError('unsupported header')
        if key in ('authorization', 'content-length') and key in headers:
            raise ValueError('ambiguous header')
        headers[key] = value.strip()
    raise ValueError('too many headers')


async def read_headers(reader):
    # One budget for the complete header, independent of the number of fields.
    return await asyncio.wait_for(_headers(reader), HEADER_SECONDS)


async def read_body(reader, headers):
    length = headers.get('content-length', '0')
    if not length.isascii() or not length.isdecimal() or int(length) > MAX_BODY:
        raise ValueError('invalid body length')
    size = int(length)
    return await asyncio.wait_for(reader.readexactly(size), BODY_SECONDS) if size else b''


async def respond(writer, code, payload):
    data = json.dumps(payload, separators=(',', ':'), allow_nan=False).encode()
    header = (f'HTTP/1.1 {code} {"OK" if code == 200 else "Error"}\r\n'
              f'Content-Type: application/json\r\nContent-Length: {len(data)}\r\n'
              'Cache-Control: no-store\r\nConnection: close\r\n\r\n')
    writer.write(header.encode() + data)
    await asyncio.wait_for(writer.drain(), WRITE_SECONDS)
