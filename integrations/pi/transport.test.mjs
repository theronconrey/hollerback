import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { createTransport, isOwnerAci } from './transport.mjs';

const owner = 'a1b2c3d4-0123-4567-89ab-0123456789ab';
const other = 'b1b2c3d4-0123-4567-89ab-0123456789ab';
const token = 'synthetic-bearer';
const origin = 'http://127.0.0.1:8765';
const epoch = 'abcd1234';
const next = 'defa1234';
const sseHeaders = { 'Content-Type': 'text/event-stream; charset=utf-8' };
const frame = (type, data = '{}', id) => `${id === undefined ? '' : `id: ${id}\n`}event: ${type}\ndata: ${data}\n\n`;
const ready = (seq, e = epoch) => frame('ready', '{}', `${e}-${seq}`);
const dm = (seq, text, extra, e = epoch) => frame('message', JSON.stringify({
  seq, text, aci: owner, phone_number: null, timestamp: 42, ...extra,
}), `${e}-${seq}`);
const sse = body => new Response(body, { headers: sseHeaders });
const transport = (fetchImpl, options) => createTransport({
  baseUrl: origin, token, ownerAci: owner.toUpperCase(), fetchImpl, reconnectMs: 0, ...options,
});

function bytes(parts, { fail = false } = {}) {
  const encoder = new TextEncoder();
  let index = 0;
  return new ReadableStream({ pull(controller) {
    if (index < parts.length) {
      const part = parts[index++];
      controller.enqueue(typeof part === 'string' ? encoder.encode(part) : part);
    } else if (fail) controller.error(new Error(`interrupted ${token}`));
    else controller.close();
  } });
}

async function followSequence(responses, { stopOn, baseOptions } = {}) {
  const requests = [], messages = [], statuses = [];
  const stop = new AbortController();
  const timeout = new Error('Follow watchdog expired');
  const watchdog = setTimeout(() => stop.abort(timeout), 3_000);
  const follower = transport((url, options) => {
    requests.push({ url, ...options });
    if (!responses.length) {
      stop.abort();
      throw new Error('Unexpected reconnect');
    }
    const response = responses.shift();
    if (typeof response === 'function') return response();
    return response;
  }, baseOptions);
  try {
    await follower.follow({ signal: stop.signal, onMessage: msg => messages.push(msg), onStatus: status => {
      statuses.push(status);
      if (stopOn?.(status, requests)) stop.abort();
    } });
    assert.notEqual(stop.signal.reason, timeout);
    return { requests, messages, statuses };
  } finally {
    clearTimeout(watchdog);
  }
}

const cursors = requests => requests.map(request => request.headers['Last-Event-ID']);

test('pins owner ACI and accepts only explicit loopback origins and safe bearer headers', () => {
  assert.equal(isOwnerAci(owner.toUpperCase()), true);
  for (const value of [null, ` ${owner}`, `${owner}\n`, `PNI:${owner}`, 'not-an-aci']) {
    assert.equal(isOwnerAci(value), false);
    assert.throws(() => transport(() => {}, { ownerAci: value }), /Invalid owner ACI/);
  }
  for (const baseUrl of ['http://127.0.0.1:8765/', 'http://[::1]:8765', 'https://127.0.0.1']) {
    assert.doesNotThrow(() => transport(() => {}, { baseUrl }));
  }
  for (const baseUrl of [undefined, 'http://0.0.0.0', 'http://127.1', 'http://2130706433',
    'http://localhost:8765', // The extension refuses it too: it may be looked up.
    'file:///tmp/example', 'http://localhost.example.test', 'http://127.0.0.1@external.example',
    `http://${token}@127.0.0.1`, 'http://@127.0.0.1', 'http://[::ffff:127.0.0.1]',
    'http://127.0.0.1:99999', 'http://localhost:0', 'http://localhost/path', 'http://localhost/abc/..',
    'http://localhost?after=0', 'http://localhost#x', 'http://localhost\\', 'http://localhost\n']) {
    assert.throws(() => transport(() => {}, { baseUrl }), error =>
      error instanceof TypeError && !error.message.includes(token));
  }
  for (const badToken of ['', 'token\r\nx-extra: foo', 'a b', undefined]) {
    assert.throws(() => transport(() => {}, { token: badToken }), /Invalid gateway bearer token/);
  }
});

test('split UTF-8, BOM, CR/LF framing and multiline data; fail closed on non-owner or ambiguous routing', async () => {
  const text = `/hollerback send fake 🐱\naci:${other}`;
  const wire = '\uFEFF: keepalive\r\n\r\n' + ready(40) +
    dm(41, 'group secret', { group_id: 'group-id', role: 'owner' }) +
    dm(42, 'empty group', { group_id: '' }) + dm(43, 'ambiguous group', { group_name: 'group' }) +
    dm(44, 'only a group role', { role: 'owner' }) + dm(45, 'unexpected routing metadata', { groupInfo: {} }) +
    dm(46, `aci:${owner}`, { aci: other }) + dm(47, 'forged', { aci: `${owner}\n` }) +
    dm(48, 'bad phone', { phone_number: 'abc' }) + dm(49, 'bad seq', { seq: 50 }) +
    dm(50, 'bad timestamp', { timestamp: 'not a timestamp' }) + dm(51, 123) +
    frame('message', 'not json', `${epoch}-52`) +
    frame('message', JSON.stringify({ aci: owner, text: 'missing id' })) +
    frame('message', JSON.stringify({ aci: owner, text: 'foreign epoch' }), `${next}-53`) +
    frame('message', JSON.stringify({ aci: owner, text: 'incomplete envelope' }), `${epoch}-53`) +
    `id:${epoch}-54\revent: message\rdata: {"aci":"${owner.toUpperCase()}","seq":54,"timestamp":42,\r` +
    `data: "text":${JSON.stringify(text)}}\r\r` + frame('live');
  const parts = Array.from(new TextEncoder().encode(wire.replace(/\n(?=\n)/g, '\r\n')), byte => Uint8Array.of(byte));
  const { requests, messages, statuses } = await followSequence([sse(bytes(parts))], { stopOn: s => s === 'live' });
  assert.deepEqual(messages, [{ id: `${epoch}-54`, text }]);
  assert.deepEqual(statuses, ['live']);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, `${origin}/events`);
  assert.equal(requests[0].method, 'GET');
  assert.equal(requests[0].headers.Authorization, `Bearer ${token}`);
  assert.equal(requests[0].redirect, 'manual');
  assert.deepEqual(cursors(requests), [undefined]);
});

test('resumes after ready alone, filtered IDs, and overflow; drops interrupted frames and duplicates', async () => {
  const { requests, messages, statuses } = await followSequence([
    sse(`id: ${epoch}-3\nevent: ready\n\n`),
    sse(bytes([ready(3) + dm(4, 'first') + dm(5, 'last seen', { aci: other }) +
      dm(6, 'interrupted').slice(0, -1)], { fail: true })),
    sse(ready(5) + dm(4, 'duplicate') + dm(6, 'replayed') + frame('overflow') + dm(7, 'not from this stream')),
    sse(ready(6) + frame('live')),
  ], { stopOn: s => s === 'live' });
  assert.deepEqual(cursors(requests), [undefined, `${epoch}-3`, `${epoch}-5`, `${epoch}-6`]);
  assert.deepEqual(messages, [{ id: `${epoch}-4`, text: 'first' }, { id: `${epoch}-6`, text: 'replayed' }]);
  assert.deepEqual(statuses, ['disconnected', 'disconnected', 'overflow', 'disconnected', 'live']);
});

test('keeps the restarted ready cursor through id-less reset and a second disconnect; dedups same-epoch rewind', async () => {
  const { requests, messages, statuses } = await followSequence([
    sse(ready(0) + dm(1, 'before restart')),
    sse(ready(0, next) + frame('reset')),
    sse(ready(0, next) + dm(1, 'new epoch', {}, next) + dm(2, 'second', {}, next)),
    sse(ready(0, next) + frame('reset') + dm(1, 'duplicate', {}, next) + dm(2, 'duplicate', {}, next) +
      dm(3, 'third', {}, next) + frame('live')),
  ], { stopOn: s => s === 'live' });
  assert.deepEqual(cursors(requests), [undefined, `${epoch}-1`, `${next}-0`, `${next}-2`]);
  assert.deepEqual(messages, [
    { id: `${epoch}-1`, text: 'before restart' }, { id: `${next}-1`, text: 'new epoch' },
    { id: `${next}-2`, text: 'second' }, { id: `${next}-3`, text: 'third' },
  ]);
  assert.equal(statuses.filter(s => s === 'reset').length, 2);
});

test('ready in a new epoch survives EOF even before reset', async () => {
  const { requests } = await followSequence([
    sse(ready(10)), sse(ready(0, next)), sse(ready(0, next) + frame('live')),
  ], { stopOn: s => s === 'live' });
  assert.deepEqual(cursors(requests), [undefined, `${epoch}-10`, `${next}-0`]);
});

test('bounds epoch history without silently forgetting old dedup state', async () => {
  const responses = Array.from({ length: 65 }, (_, i) => sse(ready(0, i.toString(16)) + frame('reset')));
  const { requests, messages, statuses } = await followSequence(responses);
  assert.equal(requests.length, 65);
  assert.deepEqual(messages, []);
  assert.equal(statuses.at(-1), 'too many gateway restarts');
});

test('every follow call starts live-only (no cursor, query, or dedup shared)', async () => {
  let count = 0;
  const follower = transport((url, { headers }) => {
    count++;
    assert.equal(url, `${origin}/events`);
    assert.equal(headers['Last-Event-ID'], undefined);
    return sse(ready(5) + dm(5, 'at live-only baseline') + dm(6, 'new'));
  });
  for (let i = 0; i < 2; i++) {
    const controller = new AbortController();
    const messages = [];
    await follower.follow({ signal: controller.signal, onMessage: msg => {
      messages.push(msg);
      controller.abort();
    } });
    assert.deepEqual(messages, [{ id: `${epoch}-6`, text: 'new' }]);
  }
  assert.equal(count, 2);
});

test('bounds both long lines and multiline frames; skips invalid UTF-8 and recovers on blank line', async () => {
  const hugeLine = 'x'.repeat(40_000);
  const manyLines = `${'data: blah\n'.repeat(13_000)}\n`;
  const { requests, messages, statuses } = await followSequence([sse(bytes([
    ready(0), `event: message\nid: ${epoch}-100\ndata: ${hugeLine}`, hugeLine, '\r', '\n\r\n',
    `event: message\nid: ${epoch}-101\n${manyLines}`, `event: message\nid: ${epoch}-102\ndata: `,
    Uint8Array.of(0xff), '\n\n', dm(1, 'after oversized frames'), frame('live'),
  ]))], { stopOn: s => s === 'live' });
  assert.equal(requests.length, 1);
  assert.deepEqual(statuses, ['event too large', 'event too large', 'invalid event encoding', 'live']);
  assert.deepEqual(messages, [{ id: `${epoch}-1`, text: 'after oversized frames' }]);
});

test('follow reports auth, redirect and bad content type without reconnect or private diagnostics', async () => {
  for (const [response, want] of [
    [new Response(token, { status: 401 }), 'unauthorized'],
    [new Response(token, { status: 403 }), 'unauthorized'],
    [new Response(token, { status: 421 }), 'event stream rejected'],
    [new Response(token, { status: 307, headers: { Location: 'https://example.test/' } }), 'redirect blocked'],
    [new Response(token), 'invalid event stream'],
  ]) {
    const { requests, messages, statuses } = await followSequence([response]);
    assert.equal(requests.length, 1);
    assert.deepEqual(messages, []);
    assert.deepEqual(statuses, [want]);
    assert.equal(response.body.locked, false);
    assert.equal((await response.body.getReader().read()).done, true);
  }
});

test('follow retries transport and HTTP failures and abort interrupts retry sleep', { timeout: 2_000 }, async () => {
  const { requests, statuses } = await followSequence([
    () => { throw new Error(`do not surface ${token}`); }, new Response(token, { status: 503 }),
    sse(ready(5) + frame('live')),
  ], { stopOn: s => s === 'live' });
  assert.deepEqual(cursors(requests), [undefined, undefined, undefined]);
  assert.deepEqual(statuses, ['disconnected', 'disconnected', 'live']);

  const controller = new AbortController();
  let count = 0;
  const follower = transport(() => { count++; throw new Error('connection failed'); }, { reconnectMs: 500 });
  const pending = follower.follow({ signal: controller.signal, onMessage: assert.fail, onStatus: () => {
    setTimeout(() => controller.abort(), 10);
  } });
  try {
    await Promise.race([pending, delay(250).then(() => assert.fail('retry sleep did not abort promptly'))]);
    assert.equal(count, 1);
  } finally {
    controller.abort();
  }
});

test('abort stops a stalled fetch or SSE read and cancels unused response bodies', { timeout: 2_000 }, async () => {
  for (const stall of ['fetch', 'read']) {
    const controller = new AbortController();
    let cancelBody, resolveFetch;
    const cancelled = new Promise(resolve => { cancelBody = resolve; });
    let firstIO;
    const started = new Promise(resolve => { firstIO = resolve; });
    const body = new ReadableStream({ pull() { firstIO(); }, cancel() { cancelBody(); } }, { highWaterMark: 0 });
    const response = sse(body);
    const follower = transport(() => {
      if (stall === 'read') return response;
      firstIO();
      return new Promise(resolve => { resolveFetch = resolve; });
    });
    const run = follower.follow({ signal: controller.signal, onMessage: assert.fail, onStatus: assert.fail });
    await started;
    controller.abort(new Error(token));
    await run;
    if (stall === 'fetch') resolveFetch(response);
    await cancelled;
    assert.equal(body.locked, false);
  }
});

test('a silent response reconnects from the last event, while heartbeat bytes extend its deadline', { timeout: 2_000 }, async () => {
  const encoder = new TextEncoder();
  let sentHeartbeat = false, closed = false, heartbeat;
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(ready(0) + dm(1, 'first')));
      heartbeat = setTimeout(() => {
        sentHeartbeat = true;
        controller.enqueue(encoder.encode(': keepalive\n\n' + dm(2, 'after heartbeat')));
      }, 10);
    },
    cancel() { clearTimeout(heartbeat); closed = true; },
  });
  const result = await followSequence([
    sse(stream), sse(ready(2) + dm(3, 'recovered') + frame('live')),
  ], { baseOptions: { streamIdleMs: 100 }, stopOn: (status) => status === 'live' });
  assert.ok(sentHeartbeat && closed);
  assert.equal(result.requests[1].headers['Last-Event-ID'], `${epoch}-2`);
  assert.deepEqual(result.messages.map(({ text }) => text), ['first', 'after heartbeat', 'recovered']);
  assert.ok(result.statuses.includes('stream stalled'));
});

test('stalled response headers reconnect without inventing a cursor', { timeout: 2_000 }, async () => {
  const result = await followSequence([
    () => new Promise(() => {}), sse(ready(0) + frame('live')),
  ], { baseOptions: { streamIdleMs: 25 }, stopOn: status => status === 'live' });
  assert.equal(result.requests.length, 2);
  assert.equal(result.requests[1].headers['Last-Event-ID'], undefined);
  assert.ok(result.statuses.includes('stream stalled'));
});

test('send maps strict gateway results without leaking diagnostics and uses one pinned DM POST', async () => {
  for (const [response, status] of [
    [Response.json({ success: true, error: null }), 'sent'],
    [Response.json({ success: false, error: `${token} untrusted recipient` }), 'unknown'],
    [Response.json({ success: false, error: 'RPC disconnected after dispatch' }), 'unknown'],
    [Response.json({ success: false, error: null }), 'unknown'],
    [Response.json({ success: false, error: 'signal-cli did not confirm the send in time; the message may still have been delivered, so check before sending it again' }), 'unknown'],
    [Response.json({ success: false, error: 'RPC timeout' }), 'unknown'],
    [Response.json({ success: true, error: token }), 'unknown'],
    [Response.json({ success: true }), 'unknown'],
    [Response.json({ success: 'true', error: null }), 'unknown'],
    [Response.json({ success: false, error: {} }), 'unknown'],
    [new Response(token), 'unknown'],
    [new Response(bytes(['{"success":true,"error":null}'], { fail: true })), 'unknown'],
    // Not the gateway's refusals of a key, however close: whole messages that only mention one.
    [Response.json({ success: false, error: 'Error: This key may not send to that conversation.' }), 'unknown'],
    [Response.json({ success: false, error: 'RPC: That conversation is answered by cursor.' }), 'unknown'],
    [Response.json({ success: false, error: 'This key may not send to that conversation.' }), 'refused'],
    [Response.json({ success: false, error: 'That conversation is answered by cursor.' }), 'refused'],
    [Response.json({ success: false, error: `That conversation is answered by ${token}.` }), 'refused'],
    // A code decides, when there is one; an unknown one is neither refusal.
    [Response.json({ success: false, error: 'This key may not send to that conversation.', code: 'not_answered' }), 'refused'],
    [Response.json({ success: false, error: 'Reworded.', code: 'not_answered' }), 'refused'],
    [Response.json({ success: false, error: 'Reworded.', code: 'not_the_answerer' }), 'refused'],
    [Response.json({ success: false, error: 'This key may not send to that conversation.', code: 'later' }), 'unknown'],
    [Response.json({ success: false, error: 'That conversation is answered by cursor.', code: 'later' }), 'unknown'],
    [Response.json({ success: false, error: 'That conversation is answered by cursor.', code: null }), 'unknown'],
    [Response.json({ success: true, error: null, code: null }), 'sent'],
    [new Response(token, { status: 401 }), 'refused'],
    [new Response(token, { status: 403 }), 'refused'],
    [new Response(token, { status: 400 }), 'rejected'],
    [new Response(token, { status: 408 }), 'unknown'],
    [new Response(token, { status: 502 }), 'unknown'],
    [new Response(token, { status: 504 }), 'unknown'],
  ]) {
    const calls = [];
    const text = `/send ${other}\nThis stays verbatim`;
    const client = transport((url, options) => { calls.push({ url, ...options }); return response; });
    const result = await client.send(text, { ownerAci: other });
    assert.equal(result.status, status);
    assert.equal(JSON.stringify(result).includes(token), false);
    assert.equal(JSON.stringify(result).includes(other), false);
    assert.equal(calls.length, 1);
    const [call] = calls;
    assert.equal(call.url, `${origin}/send`);
    assert.equal(call.method, 'POST');
    assert.equal(call.redirect, 'manual');
    assert.equal(call.headers.Authorization, `Bearer ${token}`);
    assert.deepEqual(JSON.parse(call.body), { phone_number: owner, message: text });
  }
});

test('send rejects oversized requests locally and bounds advertised and actual response bodies', async () => {
  const controller = new AbortController();
  controller.abort();
  const client = transport(assert.fail);
  for (const text of [undefined, {}, '', 'a'.repeat(70_000), '🐱'.repeat(20_000), '\u0001'.repeat(12_000)]) {
    assert.equal((await client.send(text)).status, 'rejected');
  }
  assert.equal((await client.send('text', { signal: controller.signal })).status, 'rejected');
  for (const headers of [{ 'Content-Length': '999999' }, {}]) {
    let cancelled = false;
    const stream = new ReadableStream({ pull(c) {
      c.enqueue(new Uint8Array(10_000).fill(32));
    }, cancel() { cancelled = true; } });
    const result = await transport(() => new Response(stream, { headers })).send('test');
    assert.equal(result.status, 'unknown');
    assert.equal(cancelled, true);
    assert.equal(stream.locked, false);
  }
});

test('send timeout or cancellation mid-POST or mid-response is unknown; never retries', { timeout: 2_000 }, async () => {
  for (const mode of ['fetch-timeout', 'body-timeout', 'caller-abort', 'network error']) {
    const controller = new AbortController();
    let attempts = 0, attemptSignal, bodyCancelled = false;
    const client = transport((_url, { signal }) => {
      attempts++;
      attemptSignal = signal;
      if (mode === 'network error') throw new Error(token);
      if (mode === 'caller-abort') controller.abort(new Error(token));
      if (mode !== 'body-timeout') return new Promise(() => {}); // injected fetch ignores abort
      const body = new ReadableStream({ start(stream) {
        stream.enqueue(new TextEncoder().encode('{"success":true,"error":null}'));
      }, cancel() { bodyCancelled = true; } }); // Looks complete but never reaches EOF.
      return new Response(body);
    }, { sendTimeoutMs: 20 });
    const result = await client.send('test', { signal: controller.signal });
    assert.equal(result.status, 'unknown');
    assert.equal(JSON.stringify(result).includes(token), false);
    if (mode !== 'network error') assert.equal(attemptSignal.aborted, true);
    if (mode === 'body-timeout') assert.equal(bodyCancelled, true);
    assert.equal(attempts, 1);
  }
});

const yes = { name: 'kitchen', hears: ['owner'], answers: ['owner'],
  owner_dm: { hears: true, may_answer: true, answerer: 'kitchen' },
  conversation: { hears: true, may_answer: true, answerer: 'kitchen' } };

test('whoami asks once, with the key, about the configured owner; only an assigned answerer that may answer is a yes', async () => {
  const dm = extra => ({ ...yes, owner_dm: { ...yes.owner_dm, ...extra }, conversation: { ...yes.conversation, ...extra } });
  const asked = extra => ({ ...yes, conversation: { ...yes.conversation, ...extra } });
  const no = 'not answerer';
  for (const [response, want] of [
    [Response.json(yes), 'answerer'],
    [Response.json({ ...yes, extra: null }), 'answerer'], // Fields it doesn't know are ignored.
    [Response.json({ ...yes, conversation: undefined }), false],
    [Response.json({ ...yes, conversation: null }), false],
    [Response.json(asked({ answerer: null })), 'other owner'],
    [Response.json(asked({ may_answer: false })), 'other owner'],
    [Response.json(asked({ hears: false })), 'other owner'],
    // The answerer of that contact, but not of the owner.
    [Response.json({ ...yes, owner_dm: { hears: true, may_answer: false, answerer: 'pi' } }), 'other owner'],
    [Response.json(dm({ hears: false })), 'not heard'],
    [Response.json(dm({ answerer: null })), false],
    [Response.json(dm({ answerer: 'pi' })), false],
    [Response.json(dm({ answerer: 'Kitchen' })), false],
    [Response.json(dm({ may_answer: false })), false],
    [Response.json(dm({ may_answer: 1 })), false],
    [Response.json(dm({ hears: null })), false],
    [Response.json({ ...yes, owner_dm: null }), false],
    [Response.json({ ...yes, name: null, owner_dm: { ...yes.owner_dm, answerer: null } }), false],
    [Response.json({ ...yes, hears: 'owner' }), false],
    [Response.json([yes]), false],
    [Response.json(yes, { status: 201 }), false],
    [Response.json(yes, { status: 401 }), false],
    [Response.json(yes, { status: 404 }), false],
    [Response.json(yes, { status: 408 }), 'failed'],
    [Response.json(yes, { status: 429 }), 'failed'],
    [Response.json(yes, { status: 499 }), false],
    [Response.json(yes, { status: 500 }), 'failed'],
    [Response.json(yes, { status: 503 }), 'failed'],
    [Response.json(yes, { status: 302, headers: { Location: '/whoami' } }), false],
    [new Response(`${JSON.stringify(yes)}}`), false],
    [new Response(Uint8Array.of(0xff)), false],
    [new Response(null), false],
    [new Response(bytes([JSON.stringify(yes)], { fail: true })), 'failed'],
  ]) {
    const calls = [];
    const client = transport((url, options) => { calls.push({ url, ...options }); return response; });
    assert.equal(await client.whoami(), want || no);
    assert.equal(calls.length, 1);
    const [call] = calls;
    assert.equal(call.url, `${origin}/whoami?conversation=${owner}`);
    assert.equal(call.method, 'GET');
    assert.equal(call.redirect, 'manual');
    assert.equal(call.headers.Authorization, `Bearer ${token}`);
    assert.equal(call.body, undefined);
  }
});

test('whoami has failed on a network error, timeout, stall or cancellation; an oversized body is a no', { timeout: 2_000 }, async () => {
  for (const mode of ['network error', 'fetch-timeout', 'body-timeout', 'caller-abort', 'advertised size', 'actual size']) {
    const controller = new AbortController();
    let attempts = 0, bodyCancelled = false;
    const sized = mode === 'advertised size' || mode === 'actual size';
    const client = transport(() => {
      attempts++;
      if (mode === 'network error') throw new Error(token);
      if (mode === 'caller-abort') controller.abort(new Error(token));
      if (mode === 'fetch-timeout' || mode === 'caller-abort') return new Promise(() => {});
      const body = new ReadableStream({ start(stream) {
        stream.enqueue(new TextEncoder().encode(JSON.stringify(yes))); // Complete, but never reaches EOF.
      }, pull(stream) { if (sized) stream.enqueue(new Uint8Array(10_000).fill(32)); },
      cancel() { bodyCancelled = true; } });
      return new Response(body, { headers: mode === 'advertised size' ? { 'Content-Length': '999999' } : {} });
    }, { whoamiTimeoutMs: sized ? 60_000 : 20 });
    assert.equal(await client.whoami({ signal: controller.signal }), sized ? 'not answerer' : 'failed', mode);
    assert.equal(attempts, 1);
    if (sized || mode === 'body-timeout') assert.equal(bodyCancelled, true, mode);
  }
  const controller = new AbortController();
  controller.abort();
  assert.equal(await transport(assert.fail).whoami({ signal: controller.signal }), 'failed');
  assert.throws(() => transport(() => {}, { whoamiTimeoutMs: 0 }), /Invalid whoami timeout/);
});

test('real fetch never follows redirect for events, whoami or send, even to another loopback path', async t => {
  const paths = [];
  const server = createServer((req, res) => {
    paths.push(req.url);
    req.resume();
    res.writeHead(307, { Location: '/must-not-hit' });
    res.end();
  });
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve, reject) => {
    server.close(error => error ? reject(error) : resolve());
    server.closeAllConnections();
  }));
  const client = createTransport({ baseUrl: `http://127.0.0.1:${server.address().port}`, token, ownerAci: owner });
  const statuses = [];
  await client.follow({ signal: AbortSignal.timeout(1_000), onMessage: assert.fail, onStatus: s => statuses.push(s) });
  assert.deepEqual(statuses, ['redirect blocked']);
  assert.equal((await client.send('test')).status, 'unknown');
  assert.equal(await client.whoami(), 'not answerer');
  assert.deepEqual(paths, ['/events', '/send', `/whoami?conversation=${owner}`]);
});
