// Runs inside QtWebEngineProcess. Hooks the existing game socket, without another login.
const ws = Process.getModuleByName('ws2_32.dll');
const nativeSend = new NativeFunction(ws.getExportByName('send'), 'int', ['pointer', 'pointer', 'int', 'int']);
const currentThreadId = new NativeFunction(
  Process.getModuleByName('kernel32.dll').getExportByName('GetCurrentThreadId'), 'uint', []);
const queryHandles = new NativeFunction(
  Process.getModuleByName('ntdll.dll').getExportByName('NtQuerySystemInformation'),
  'uint', ['uint', 'pointer', 'uint', 'pointer']);
const getPeerName = new NativeFunction(ws.getExportByName('getpeername'),
  'int', ['pointer', 'pointer', 'pointer']);
const MAGIC = [0xde, 0xad, 0xc0, 0xde];
const resume = __STATE_INIT__;
let gameSocket = resume.socket ? ptr(resume.socket) : null;
let lastAppSeq = Number.isInteger(resume.lastAppSeq) ? resume.lastAppSeq : null;
let seqOffset = resume.seqOffset || 0;
let sendingThread = null;
let lastManualMoveAt = 0;
let lastInjectedMoveAt = 0;
let pendingLocalHarborExit = false;
let pendingLocalHarborExitAt = 0;
let localHarborExitCount = 0;
let lastSocketScanAt = 0;
let pendingSync = false;
let syncAttempted = false;

function peerPort(handle) {
  const address = Memory.alloc(128);
  const size = Memory.alloc(4);
  size.writeS32(128);
  if (getPeerName(handle, address, size) !== 0) return null;
  return (address.add(2).readU8() << 8) | address.add(3).readU8();
}

function discoverGameSocket() {
  if (gameSocket !== null && peerPort(gameSocket) === 722) return true;
  if (Date.now() - lastSocketScanAt < 1000) return false;
  lastSocketScanAt = Date.now();
  const needed = Memory.alloc(4);
  let capacity = 1024 * 1024;
  let table, result;
  do {
    table = Memory.alloc(capacity);
    result = queryHandles(64, table, capacity, needed);
    if (result === 0) break;
    if (result !== 0xc0000004) throw new Error('Handle scan failed: 0x' + result.toString(16));
    capacity = Math.max(capacity * 2, needed.readU32() + 65536);
  } while (capacity <= 64 * 1024 * 1024);
  if (result !== 0) throw new Error('Handle table too large');
  const count = parseInt(table.readPointer().toString());
  const stride = Process.pointerSize === 8 ? 40 : 28;
  const start = Process.pointerSize * 2;
  for (let i = 0; i < count; i++) {
    const entry = table.add(start + i * stride);
    if (parseInt(entry.add(Process.pointerSize).readPointer().toString()) !== Process.id) continue;
    const handle = entry.add(Process.pointerSize * 2).readPointer();
    if (peerPort(handle) !== 722) continue;
    const resumed = resume.socket && handle.equals(ptr(resume.socket));
    gameSocket = handle;
    if (!resumed) { lastAppSeq = null; seqOffset = 0; }
    pendingLocalHarborExit = false;
    pendingSync = false;
    syncAttempted = resumed && lastAppSeq !== null;
    send({kind: 'socket', handle: gameSocket.toString(), discovered: true});
    return true;
  }
  gameSocket = null;
  lastAppSeq = null;
  seqOffset = 0;
  return false;
}

function parseFrames(pointer, length) {
  if (length < 15 || length > 65536) return [];
  const bytes = new Uint8Array(pointer.readByteArray(length));
  const frames = [];
  let pos = 0;
  while (pos + 15 <= length) {
    if (MAGIC.some((value, i) => bytes[pos + i] !== value)) return [];
    const bodyLength = (bytes[pos + 9] * 0x1000000) + (bytes[pos + 10] << 16) +
      (bytes[pos + 11] << 8) + bytes[pos + 12];
    if (bodyLength < 2 || bodyLength > 65536 || pos + 13 + bodyLength > length) return [];
    frames.push({pos, seq: (bytes[pos + 4] << 8) | bytes[pos + 5],
      id: (bytes[pos + 13] << 8) | bytes[pos + 14]});
    pos += 13 + bodyLength;
  }
  return pos === length ? frames : [];
}

function asHexBytes(hex) {
  if (typeof hex !== 'string' || (hex.length % 2) !== 0 || !/^[0-9a-fA-F]*$/.test(hex))
    throw new Error('Invalid hex payload');
  const out = [];
  for (let i = 0; i < hex.length; i += 2) out.push(parseInt(hex.slice(i, i + 2), 16));
  return out;
}

function makeFrame(seq, id, payload) {
  const bodyLength = 2 + payload.length;
  const out = new Uint8Array(13 + bodyLength);
  out.set(MAGIC, 0);
  out[4] = seq >> 8; out[5] = seq & 255;
  out[8] = 0xf0;
  out[9] = bodyLength >>> 24; out[10] = (bodyLength >>> 16) & 255;
  out[11] = (bodyLength >>> 8) & 255; out[12] = bodyLength & 255;
  out[13] = id >> 8; out[14] = id & 255;
  out.set(payload, 15);
  return out;
}

Interceptor.attach(ws.getExportByName('WSASend'), {
  onEnter(args) {
    // send() can call WSASend on this same thread. Other client threads must
    // still have their sequence number adjusted while an injection is active.
    if (sendingThread !== null && sendingThread === currentThreadId()) return;
    try {
      if (args[2].toInt32() !== 1) return;
      const descriptor = args[1];
      const length = descriptor.readU32();
      const buffer = descriptor.add(Process.pointerSize === 8 ? 8 : 4).readPointer();
      const frames = parseFrames(buffer, length);
      if (frames.length === 0) return;
      if (gameSocket === null || !gameSocket.equals(args[0])) {
        gameSocket = args[0]; lastAppSeq = null; seqOffset = 0;
        pendingLocalHarborExit = false;
        pendingSync = false;
        syncAttempted = false;
        send({kind: 'socket', handle: gameSocket.toString()});
      }
      if (frames[0].id === 1003) {
        seqOffset = 0;
        pendingLocalHarborExit = false;
        pendingSync = false;
        syncAttempted = true;
        send({kind: 'login_seen'});
      }
      for (const f of frames) {
        if (f.id === 1017) lastManualMoveAt = Date.now();
        lastAppSeq = f.seq;
        if (seqOffset !== 0) {
          const seq = (f.seq + seqOffset) & 65535;
          buffer.add(f.pos + 4).writeU8(seq >> 8);
          buffer.add(f.pos + 5).writeU8(seq & 255);
        }
      }
      if (lastAppSeq !== null) pendingSync = false;
      // Do not forward the login frame, which contains a session key.
      if (frames.some(f => f.id === 1003)) send({kind: 'out', ids: [1003], redacted: true});
      else send({kind: 'out', ids: frames.map(f => f.id)}, buffer.readByteArray(length));
    } catch (e) {
      send({kind: 'agent_error', stage: 'WSASend', error: String(e)});
    }
  }
});

Interceptor.attach(ws.getExportByName('recv'), {
  onEnter(args) {
    this.isGame = gameSocket !== null && gameSocket.equals(args[0]);
    this.buffer = args[1];
    this.capacity = args[2].toInt32();
  },
  onLeave(result) {
    if (!this.isGame) return;
    const length = result.toInt32();
    if (length > 0 && length <= 65536) {
      try {
        // Keep the recorder faithful to the network. The extra frame below is
        // local to the game client and never goes over the TCP connection.
        send({kind: 'in'}, this.buffer.readByteArray(length));
        if (pendingSync) {
          const frames = parseFrames(this.buffer, length);
          if (frames.length > 0 && this.capacity >= length + 17) {
            const last = frames[frames.length - 1];
            const local = makeFrame((last.seq + 1) & 65535, 1477, [0, 0]);
            this.buffer.add(length).writeByteArray(local);
            result.replace(ptr(length + local.length));
            pendingSync = false;
            send({kind: 'local_sync_trigger', id: 1477});
          }
        }
        if (pendingLocalHarborExit) {
          if (Date.now() - pendingLocalHarborExitAt > 5000) {
            pendingLocalHarborExit = false;
            send({kind: 'local_mirror_timeout', id: 1108});
          } else {
            const frames = parseFrames(this.buffer, length);
            const received = new Uint8Array(this.buffer.readByteArray(length));
            let actualHarborExit = frames.some(f => f.id === 1108);
            for (let i = 0; i + 1 < received.length && !actualHarborExit; i++) {
              if (received[i] === 0x04 && received[i + 1] === 0x54)
                actualHarborExit = true;
            }
            if (actualHarborExit) {
              pendingLocalHarborExit = false;
              send({kind: 'local_mirror_skipped', id: 1108});
            } else if (frames.length > 0 && this.capacity >= length + 15) {
              const last = frames[frames.length - 1];
              const local = makeFrame((last.seq + 1) & 65535, 1108, []);
              this.buffer.add(length).writeByteArray(local);
              result.replace(ptr(length + local.length));
              pendingLocalHarborExit = false;
              localHarborExitCount++;
              send({kind: 'local_mirror', id: 1108});
            }
          }
        }
      }
      catch (e) { send({kind: 'agent_error', stage: 'recv', error: String(e)}); }
    }
  }
});

Interceptor.attach(ws.getExportByName('closesocket'), {
  onEnter(args) {
    if (gameSocket !== null && gameSocket.equals(args[0])) {
      gameSocket = null;
      lastAppSeq = null;
      seqOffset = 0;
      pendingLocalHarborExit = false;
      pendingSync = false;
      syncAttempted = false;
      send({kind: 'socket_closed'});
    }
  }
});

rpc.exports = {
  status() {
    discoverGameSocket();
    return {socket: gameSocket === null ? null : gameSocket.toString(),
      lastAppSeq, seqOffset, pendingLocalHarborExit, localHarborExitCount,
      pendingSync, syncAttempted};
  },
  sync() {
    discoverGameSocket();
    if (gameSocket === null) throw new Error('Game socket not discovered yet');
    if (lastAppSeq !== null || syncAttempted) return false;
    pendingSync = true;
    syncAttempted = true;
    return true;
  },
  emit(messages) {
    discoverGameSocket();
    if (gameSocket === null || lastAppSeq === null) throw new Error('Game socket not discovered yet');
    if (!Array.isArray(messages) || messages.length < 1 || messages.length > 8)
      throw new Error('Expected 1 to 8 messages');
    const hasMove = messages.some(x => x.id === 1017);
    if (hasMove && Date.now() - lastManualMoveAt < 1200)
      throw new Error('Client movement is active');
    if (hasMove && Date.now() - lastInjectedMoveAt < 600)
      throw new Error('Movement send rate exceeded');
    const packets = [];
    let total = 0;
    const baseSeq = (lastAppSeq + 1 + seqOffset) & 65535;
    for (let i = 0; i < messages.length; i++) {
      const id = messages[i].id;
      const payload = asHexBytes(messages[i].hex || '');
      if (!Number.isInteger(id) || id < 0 || id > 65535 || payload.length > 512)
        throw new Error('Invalid message ID or payload length');
      const packet = makeFrame((baseSeq + i) & 65535, id, payload);
      packets.push(packet); total += packet.length;
    }
    const joined = new Uint8Array(total);
    let pos = 0;
    for (const packet of packets) { joined.set(packet, pos); pos += packet.length; }
    const memory = Memory.alloc(total);
    memory.writeByteArray(joined);
    sendingThread = currentThreadId();
    let sent;
    try { sent = nativeSend(gameSocket, memory, total, 0); }
    finally { sendingThread = null; }
    if (sent !== total) throw new Error('Winsock send returned ' + sent + ' of ' + total);
    seqOffset = (seqOffset + packets.length) & 65535;
    if (hasMove) lastInjectedMoveAt = Date.now();
    if (messages.some(x => x.id === 1108)) {
      pendingLocalHarborExit = true;
      pendingLocalHarborExitAt = Date.now();
    }
    send({kind: 'injected', ids: messages.map(x => x.id), bytes: total,
      baseSeq, seqOffset}, joined.buffer);
    return {sent, baseSeq, seqOffset};
  }
};
try { discoverGameSocket(); }
catch (e) { send({kind: 'agent_error', stage: 'socket_discovery', error: String(e)}); }
send({kind: 'ready', pid: Process.id});
