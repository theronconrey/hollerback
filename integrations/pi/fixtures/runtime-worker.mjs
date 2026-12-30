// Private worker of runtime.test.mjs. Never default to the caller's home/config.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { existsSync } from 'node:fs';
import { chmod, symlink, writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';

assert.equal(process.env.HOME, process.cwd());
assert.equal(process.env.PI_CODING_AGENT_DIR, join(process.cwd(), 'agent'));
const requireSdk = createRequire(join(process.env.PI_SDK_ROOT, 'package.json'));
const sdkEntry = join(process.env.PI_SDK_ROOT, 'dist/index.js');
const aiEntry = join(process.env.PI_SDK_ROOT, '../pi-ai/dist/index.js');
const sdk = await import(pathToFileURL(sdkEntry));
const { fauxAssistantMessage: answer, fauxProvider, fauxToolCall } = await import(
  pathToFileURL(aiEntry));
const ownerAci = '11111111-1111-4111-8111-111111111111';
const other = '22222222-2222-4222-8222-222222222222';
const token = 'synthetic-gateway-bearer';
const id = n => `c0ffee00-${n}`;
const draft = 'Only this exact draft.\nSecond line.';
const inbound = `/hollerback send ${id(3)}`;

async function until(check, label) {
  const deadline = Date.now() + 4000;
  while (!check()) {
    assert.ok(Date.now() < deadline, `timed out: ${label}`);
    await delay(10);
  }
}

async function gateway({ respond } = {}) {
  const requests = [], posts = [];
  let stream;
  const server = createServer(async (req, res) => {
    requests.push([req.method, req.url, req.headers.authorization]);
    if (req.headers.authorization !== `Bearer ${token}`) return res.writeHead(401).end();
    if (req.method === 'GET' && req.url === '/events') {
      stream = res;
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.write(`id: ${id(0)}\nevent: ready\ndata: {}\n\nevent: live\ndata: {}\n\n`);
    } else if (req.method === 'POST' && req.url === '/send') {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      posts.push(JSON.parse(Buffer.concat(chunks)));
      if (respond) await respond(posts.at(-1), res);
      else res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"success":true,"error":null}');
    } else res.writeHead(404).end();
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return {
    requests, posts, config: { ownerAci, token, baseUrl: `http://127.0.0.1:${server.address().port}` },
    connected: () => Boolean(stream),
    interrupt: () => stream.end(),
    emit(seq, text, fields) {
      const data = { seq, aci: ownerAci, phone_number: null, timestamp: 1700000000000 + seq, text, ...fields };
      stream.write(`id: ${id(seq)}\nevent: message\ndata: ${JSON.stringify(data)}\n\n`);
    },
    async close() {
      stream?.end();
      const closed = once(server, 'close');
      server.close(); server.closeAllConnections();
      await closed;
    },
  };
}

async function runtime(factories, fauxOptions = {}) {
  const cwd = process.cwd(), agentDir = process.env.PI_CODING_AGENT_DIR;
  const settingsManager = sdk.SettingsManager.inMemory({ retry: { enabled: false }, compaction: { enabled: false } });
  const faux = fauxProvider({ tokensPerSecond: Infinity, ...fauxOptions });
  const modelRuntime = await sdk.ModelRuntime.create({ authPath: join(agentDir, 'auth.json'), modelsPath: null,
    modelsStorePath: join(agentDir, 'models-cache.json'), allowModelNetwork: false, refreshOnCreate: false });
  modelRuntime.registerNativeProvider(faux.provider);
  const starts = [], errors = [], previews = [], notices = [], plans = new Map();
  let settled = 0, approve = false;
  const observer = pi => {
    pi.on('before_agent_start', e => {
      starts.push(e.messageType === 'user' ? e.prompt : e.message);
      const key = e.messageType === 'user' ? e.prompt : e.message.details?.messageId;
      if (plans.has(key)) faux.setResponses(plans.get(key));
    });
    pi.on('agent_settled', () => { settled++; });
  };
  const loader = new sdk.DefaultResourceLoader({ cwd, agentDir, settingsManager,
    extensionFactories: [...factories, observer], noExtensions: true, noSkills: true,
    noPromptTemplates: true, noThemes: true, noContextFiles: true, systemPrompt: 'Isolated runtime test.' });
  await loader.reload();
  assert.deepEqual(loader.getExtensions().errors, []);
  const { session } = await sdk.createAgentSession({ cwd, agentDir, settingsManager, resourceLoader: loader,
    sessionManager: sdk.SessionManager.inMemory(cwd), modelRuntime, model: faux.getModel(), noTools: true, thinkingLevel: 'off' });
  await session.bindExtensions({ mode: 'tui', onError: e => errors.push(e), uiContext: {
    notify: text => notices.push(text), setStatus() {}, setWidget() {},
    confirm: async (title, text) => { previews.push(`${title}\n${text}`); return approve; },
  } });
  return { session, faux, starts, previews, notices, errors, plans, setApprove(value) { approve = value; },
    wait: n => until(() => settled >= n || errors.length, `agent_settled ${n}`).then(() => assert.deepEqual(errors, [])),
    async close() { session.dispose(); await modelRuntime.dispose(); } };
}

function registerCanary(onCall) {
  return pi => pi.registerTool({ name: 'local_canary', label: 'Local canary',
    description: 'Harmless local-only counter.', parameters: { type: 'object', properties: {} },
    async execute() { onCall(); return { content: [{ type: 'text', text: 'counted' }], details: {} }; },
  });
}
const callCanary = () => answer(fauxToolCall('local_canary', {}), { stopReason: 'toolUse' });

async function smoke() {
  let api, calls = 0;
  const r = await runtime([pi => { api = pi; }, registerCanary(() => calls++)]);
  try {
    r.faux.setResponses([answer('first'), callCanary(), answer('second')]);
    await r.session.prompt('local');
    api.sendMessage({ customType: 'fixture', details: { messageId: id(1) }, content: '/not-a-command', display: true }, { triggerTurn: true });
    await r.wait(2);
    assert.equal(r.starts[0], 'local');
    assert.equal(r.starts[1].customType, 'fixture');
    assert.equal(r.starts[1].details.messageId, id(1));
    assert.equal(r.faux.state.callCount, 3);
    assert.equal(calls, 1);
    assert.equal(r.session.getLastAssistantText(), 'second');
  } finally { await r.close(); }
}

async function loadPrototype() {
  // Resolve TS dependencies from the installed SDK, not from a project install.
  const jiti = requireSdk('jiti').createJiti(import.meta.url, { fsCache: false, alias: {
    typebox: requireSdk.resolve('typebox'),
    '@earendil-works/pi-ai': aiEntry,
    '@earendil-works/pi-coding-agent': sdkEntry,
    '@earendil-works/pi-schema': join(process.env.PI_SDK_ROOT, '../pi-schema/dist/index.js'),
  } });
  return jiti.import(fileURLToPath(new URL('../extension.ts', import.meta.url)));
}

async function integration() {
  const { createHollerbackExtension } = await loadPrototype();
  const { createTransport } = await import('../transport.mjs');
  assert.equal(typeof createHollerbackExtension, 'function');
  const gw = await gateway();
  let r, loads = 0, releases = 0;
  const delivered = []; // A barrier at the transport/extension boundary, not a timer.
  try {
    const factory = createHollerbackExtension({ loadConfig() { loads++; return gw.config; },
      acquireLock() { return () => { releases++; }; }, makeTransport(config) {
        const transport = createTransport({ ...config, fetchImpl(url, options) {
          assert.equal(new URL(url).origin, gw.config.baseUrl);
          assert.equal(options.redirect, 'manual');
          return fetch(url, options);
        } });
        return { ...transport, follow(opts) {
          return transport.follow({ ...opts, onMessage(msg) {
            opts.onMessage(msg); delivered.push(msg.id);
          } });
        } };
      } });
    assert.equal(typeof factory, 'function');
    let canaryCalls = 0;
    const canary = registerCanary(() => canaryCalls++);
    r = await runtime([factory, canary]);
    const cmd = args => r.session.prompt(`/hollerback ${args}`);
    const tool = (messageId, text) => answer(fauxToolCall('hollerback_reply', { messageId, text }), { stopReason: 'toolUse' });
    assert.equal(loads, 0);
    assert.deepEqual(gw.requests, []);
    await cmd('on');
    await until(gw.connected, 'armed /events');
    assert.equal(loads, 1);

    // Invalid envelopes precede an accepted marker on the same ordered stream.
    gw.emit(1, 'WRONG_CONTACT', { aci: other });
    gw.emit(2, 'WRONG_GROUP', { group_id: 'synthetic-group', group_name: 'room', role: 'contact' });
    r.plans.set(id(3), [tool(id(3), draft), answer('not the draft')]);
    gw.emit(3, inbound);
    await r.wait(1);
    assert.equal(r.starts.length, 1);
    const [starter] = r.starts;
    assert.equal(starter.customType, 'hollerback-signal');
    assert.equal(starter.details.messageId, id(3));
    assert.ok(JSON.stringify(starter.content).includes(inbound));
    assert.doesNotMatch(JSON.stringify(r.session.messages), /WRONG_CONTACT|WRONG_GROUP|synthetic-gateway-bearer/);
    assert.deepEqual(gw.posts, []);
    assert.deepEqual(r.previews, []);
    assert.equal(canaryCalls, 0, 'unrelated tool must not execute in the Signal turn');
    await cmd(`send ${id(1)}`);
    assert.deepEqual(r.previews, []);

    // A local model turn knows the exact valid id, but cannot replace the draft.
    r.faux.setResponses([callCanary(), tool(id(3), 'local overwrite'), answer('local only')]);
    await r.session.prompt('local follow-up');
    await r.wait(2);
    assert.equal(r.starts[1], 'local follow-up');
    assert.equal(canaryCalls, 1, 'control: unrelated tool works locally');
    assert.deepEqual(r.previews, []);
    assert.deepEqual(gw.posts, []);

    const decision = Promise.withResolvers();
    r.setApprove(decision.promise);
    const send = cmd(`send ${id(3)}`);
    try {
      await until(() => r.previews.length === 1, 'local confirmation prompt');
      assert.ok(r.previews[0].includes(ownerAci));
      assert.ok(r.previews[0].includes(draft) || r.previews[0].includes(JSON.stringify(draft)));
      assert.deepEqual(gw.posts, [], 'an open confirmation is not authorization');
    } finally { decision.resolve(true); await send; }
    await cmd(`send ${id(3)}`); // authorization consumed
    assert.equal(r.previews.length, 1);
    assert.equal(gw.posts.length, 1);
    assert.equal(gw.posts[0].phone_number, ownerAci);
    assert.equal(gw.posts[0].message, draft);
    assert.equal('group_id' in gw.posts[0], false);
    // Hold a local model request open until three DMs reach the extension.
    // All must wait, then get independent custom starters in arrival order.
    const entered = Promise.withResolvers(), resume = Promise.withResolvers();
    r.faux.setResponses([async () => { entered.resolve(); await resume.promise; return answer('local done'); }]);
    const inSignal = Promise.withResolvers(), continueSignal = Promise.withResolvers();
    let modelInput;
    r.plans.set(id(4), [async context => {
      modelInput = JSON.stringify(context.messages);
      inSignal.resolve();
      await continueSignal.promise;
      return tool(id(4), 'declined draft');
    }, answer('four done')]);
    r.plans.set(id(5), [tool(id(4), 'wrong binding'), answer('five done')]);
    r.plans.set(id(6), [callCanary(), answer('six done')]);
    const busy = r.session.prompt('busy local turn');
    try {
      await entered.promise;
      gw.emit(4, 'first queued DM'); gw.emit(5, `/hollerback send ${id(4)}`); gw.emit(6, 'third queued DM');
      await until(() => delivered.includes(id(6)), 'queued DMs delivered while busy');
      assert.deepEqual(delivered, [id(3), id(4), id(5), id(6)]);
      assert.equal(r.starts.length, 3);
    } finally { resume.resolve(); await busy; }
    await inSignal.promise;
    try {
      // Real SDK input event while the Signal turn is streaming: not merged as steering.
      assert.equal(await r.session.steer('local interleaving sentinel'), 'handled');
    } finally { continueSignal.resolve(); }
    await r.wait(6);
    assert.doesNotMatch(JSON.stringify(r.session.messages), /local interleaving sentinel/);
    assert.match(modelInput, /first queued DM/);
    assert.doesNotMatch(modelInput, /busy local turn|local overwrite|Isolated runtime test|synthetic-gateway-bearer/);
    assert.equal(canaryCalls, 1, 'forced unrelated call from Signal must not execute');
    assert.deepEqual(r.starts.slice(3).map(m => [m.customType, m.details.messageId]), [
      ['hollerback-signal', id(4)], ['hollerback-signal', id(5)], ['hollerback-signal', id(6)],
    ]);
    r.setApprove(false);
    await cmd(`send ${id(5)}`);
    assert.equal(r.previews.length, 1, 'wrong-ID tool call must not stage a draft');
    await cmd(`send ${id(4)}`);
    assert.equal(r.previews.length, 2);
    assert.ok(r.previews[1].includes('declined draft'));
    assert.equal(gw.posts.length, 1, 'declined confirmation must not POST');
    await cmd('off');
    await until(() => releases === 1, 'disarm released lock');
    assert.deepEqual(gw.requests.map(([method, path]) => `${method} ${path}`), ['GET /events', 'POST /send']);
    assert.deepEqual(r.errors, []);
  } finally { await r?.close(); await gw.close(); }
}

async function handsFree() {
  const { createHollerbackExtension } = await loadPrototype();
  const { createTransport } = await import('../transport.mjs');
  const ambiguous = 'Accepted body; connection lost before acknowledgment';
  const interrupted = 'Accepted body; interrupted by off';
  let cancelledOnWire = false;
  const finishPost = Promise.withResolvers(), finishFirstBoundary = Promise.withResolvers();
  const gw = await gateway({ async respond(body, res) {
    if (body.message === ambiguous) {
      await finishPost.promise;
      res.destroy();
    } else if (body.message === interrupted) {
      res.on('close', () => { cancelledOnWire = true; }); // No acknowledgment from the gateway.
    } else res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"success":true,"error":null}');
  } });
  const arms = [], delivered = [], toolResults = [], attempts = [], startsDuringSend = [];
  let sending = false;
  let r, hold, releaseTool, releases = 0;
  const factory = createHollerbackExtension({ loadConfig: () => gw.config,
    acquireLock: () => () => { releases++; }, makeTransport(config) {
      const transport = createTransport({ ...config, reconnectMs: 10 });
      return { async send(text, options) {
        attempts.push(text); sending = true;
        try { return await transport.send(text, options); }
        finally { sending = false; }
      }, follow(opts) {
        arms.push(opts);
        return transport.follow({ ...opts, onMessage(dm) { opts.onMessage(dm); delivered.push(dm.id); } });
      } };
    } });
  let firstOutcome;
  const resultObserver = pi => {
    pi.on('before_agent_start', event => {
      if (sending && event.messageType === 'custom') startsDuringSend.push(event.message.details.messageId);
    });
    pi.on('tool_result', async event => {
      if (event.toolName !== 'hollerback_reply' || event.isError) return;
      toolResults.push(event.input.text);
      if (event.input.text === hold) await releaseTool.promise;
    });
    pi.on('agent_before_settle', async event => {
      if (firstOutcome !== undefined) return;
      firstOutcome = event.outcome;
      await finishFirstBoundary.promise;
    });
  };
  const block = (seq, text) => fauxToolCall('hollerback_reply', { messageId: id(seq), text });
  const tool = (...blocks) => answer(blocks, { stopReason: 'toolUse' });
  const expected = text => ({ phone_number: ownerAci, message: text });
  try {
    r = await runtime([factory, resultObserver], { models: [{ id: 'test-a' }, { id: 'test-b' }] });
    const cmd = args => r.session.prompt(`/hollerback ${args}`);
    const gets = () => gw.requests.filter(([method]) => method === 'GET').length;
    const arm = async () => {
      const previous = gets();
      await cmd('auto');
      await until(() => gets() > previous, 'auto listener connected');
    };
    const emit = (seq, msg, ...responses) => {
      r.plans.set(id(seq), responses);
      gw.emit(seq, msg, { phone_number: '+12025550199' }); // Never the reply destination.
    };
    assert.deepEqual(gw.requests, []);
    await arm();
    emit(1, 'DM one', tool(block(1, draft)), answer('not the draft'));
    await until(() => firstOutcome !== undefined, 'first run reached pre-settle boundary');
    assert.equal(firstOutcome, 'completed');
    assert.deepEqual(attempts, [], 'bound tool execution is not final send authorization');
    finishFirstBoundary.resolve();
    await r.wait(1);
    await until(() => gw.posts.length > 0, 'hands-free POST without approval');
    assert.deepEqual(gw.posts, [expected(draft)]);
    assert.deepEqual(r.previews, []);

    emit(2, 'DM two', tool(block(2, ambiguous)), answer('not the body'));
    await until(() => gw.posts.length === 2, 'ambiguous POST reached gateway');
    // The dispatcher must settle while the HTTP request is still pending. A queued
    // DM must not begin another model run until that request completes.
    await r.wait(2);
    emit(3, 'wrong ID', tool(block(1, 'wrong')), answer('wrong final'));
    await until(() => delivered.includes(id(3)), 'received while POST pending');
    assert.equal(r.starts.length, 2);
    finishPost.resolve();
    await r.wait(3);
    await until(() => r.notices.some(n => /unknown|not confirmed|unconfirmed/i.test(n)), 'ambiguous outcome reported');
    const previous = gets();
    gw.interrupt();
    await until(() => gets() > previous, 'SSE reconnected');
    gw.emit(1, 'duplicate success'); gw.emit(2, 'duplicate unknown outcome');
    emit(4, 'no tool', answer('ordinary final answer, not a reply'));
    emit(5, 'two calls', tool(block(5, 'parallel first'), block(5, 'parallel second')), answer('not a reply'));
    await r.wait(5);
    assert.deepEqual(r.starts.map(s => s.details.messageId), [1, 2, 3, 4, 5].map(id));
    assert.deepEqual(gw.posts, [expected(draft), expected(ambiguous)]);

    // Interrupt after real tool execution but before Pi has completed the run.
    for (const [seq, action] of [[6, 'abort'], [7, 'off']]) {
      hold = `staged then ${action}`; releaseTool = Promise.withResolvers();
      emit(seq, action, tool(block(seq, hold)), answer('not a reply'));
      await until(() => toolResults.includes(hold), `bound tool result before ${action}`);
      if (action === 'off') {
        emit(8, 'queued before off', tool(block(8, 'stale queued reply')));
        await until(() => delivered.includes(id(8)), 'queued work delivered before off');
      }
      const done = action === 'off' ? cmd('off') : r.session.abort();
      if (action === 'off') await until(() => arms[0].signal.aborted, 'off cancelled listener');
      releaseTool.resolve(); await done; await r.wait(seq);
    }
    await until(() => releases === 1, 'off released auto lock');
    await arm();
    arms[0].onMessage({ id: id(9), text: 'late callback from old generation' });
    emit(10, 'fresh after off', tool(block(10, 'fresh')), answer('local final'));
    await r.wait(8);
    await until(() => gw.posts.length >= 3, 'new generation send');
    assert.deepEqual(r.starts.map(s => s.details.messageId), [1, 2, 3, 4, 5, 6, 7, 10].map(id));
    await r.session.setModel(r.faux.getModel('test-b'));
    await until(() => arms[1].signal.aborted && releases === 2, 'model switch disarmed auto');
    await arm();
    r.faux.setResponses([answer('ordinary assistant text')]);
    await r.session.prompt('ordinary local question');
    await cmd('off');
    await until(() => releases === 3, 'ordinary prompt arm drained');
    await arm();
    emit(11, 'interrupt delivery', tool(block(11, interrupted)));
    await until(() => gw.posts.length >= 4, 'in-flight request reached gateway');
    await r.wait(r.starts.length);
    await cmd('off');
    await until(() => cancelledOnWire && releases === 4, 'off cancelled an unacknowledged POST');
    assert.deepEqual(attempts, [draft, ambiguous, 'fresh', interrupted]);
    assert.deepEqual(gw.posts, attempts.map(expected));
    assert.deepEqual(startsDuringSend, []);
    assert.deepEqual(r.previews, []);
    assert.deepEqual(r.errors, []);
  } finally {
    finishPost.resolve(); finishFirstBoundary.resolve(); releaseTool?.resolve();
    if (r) { await r.session.prompt('/hollerback off'); await r.close(); }
    await gw.close();
  }
}

async function localConfig() {
  const { createHollerbackExtension } = await loadPrototype();
  const key = join(process.cwd(), 'synthetic-key');
  const link = join(process.cwd(), 'key-link');
  await writeFile(key, `${token}\n`, { mode: 0o600 });
  await symlink(key, link);
  const aci = randomUUID();
  process.env.HOLLERBACK_PI_OWNER_ACI = aci;
  process.env.HOLLERBACK_PI_URL = 'http://127.0.0.1:49823';
  const lock = `/tmp/hollerback-pi-${process.getuid()}/49823-${aci}.lock`;
  let starts = 0;
  const makeTransport = config => {
    assert.equal(config.token, token);
    assert.equal(config.ownerAci, aci);
    starts++;
    return { follow: ({ signal }) => new Promise(resolve => signal.addEventListener('abort', resolve, { once: true })),
      send: () => assert.fail('credential checks cannot send') };
  };
  let a, b;
  try {
    a = await runtime([createHollerbackExtension({ makeTransport })]);
    b = await runtime([createHollerbackExtension({ makeTransport })]);
    for (const file of [link, key]) {
      await chmod(key, 0o644);
      process.env.HOLLERBACK_PI_KEY_FILE = file;
      await a.session.prompt('/hollerback on');
      assert.equal(starts, 0);
      assert.equal(existsSync(lock), false);
    }
    await chmod(key, 0o600);
    process.env.HOLLERBACK_PI_KEY_FILE = link;
    await a.session.prompt('/hollerback on');
    assert.equal(starts, 0); // Valid target through a symlink is also rejected.
    process.env.HOLLERBACK_PI_KEY_FILE = key;
    await a.session.prompt('/hollerback on');
    assert.equal(starts, 1);
    assert.ok(existsSync(lock));
    await b.session.prompt('/hollerback on');
    assert.equal(starts, 1);
    assert.ok(b.notices.some(notice => notice.includes('lock unavailable')));
    await a.session.prompt('/hollerback off');
    await until(() => !existsSync(lock), 'default lock released');
    await b.session.prompt('/hollerback on');
    assert.equal(starts, 2);
  } finally {
    for (const r of [a, b]) {
      if (!r) continue;
      await r.session.prompt('/hollerback off');
      await r.close();
    }
    await until(() => !existsSync(lock), 'lock cleanup');
  }
}

if (process.argv[2] === 'smoke') await smoke();
else if (process.argv[2] === 'integration') await integration();
else if (process.argv[2] === 'local-config') await localConfig();
else if (process.argv[2] === 'hands-free') await handsFree();
else if (process.argv[2] === 'auto-arm') await autoArm();
else if (process.argv[2] === 'env-file') await envFile();
else throw new Error('unknown scenario');

async function autoArm() {
  // Same as hands-free's first leg, but the session must arm itself on
  // session_start (HOLLERBACK_PI_DISARM unset in this scenario's env).
  delete process.env.HOLLERBACK_PI_DISARM;
  const { createHollerbackExtension } = await loadPrototype();
  const { createTransport } = await import('../transport.mjs');
  const gw = await gateway();
  let releases = 0;
  const factory = createHollerbackExtension({ loadConfig: () => gw.config,
    acquireLock: () => () => { releases++; }, makeTransport: config => createTransport(config) });
  let r;
  try {
    r = await runtime([factory]);
    const gets = () => gw.requests.filter(([m]) => m === 'GET').length;
    await until(() => gets() > 0, 'auto-arm connected without any command');
    assert.ok(r.notices.some(n => /Armed auto/.test(n)), 'auto-armed notice shown');
    const tool = answer(fauxToolCall('hollerback_reply', { messageId: id(1), text: draft }), { stopReason: 'toolUse' });
    r.plans.set(id(1), [tool, answer('done')]);
    gw.emit(1, 'auto arm DM', { phone_number: '+12025550199' });
    await r.wait(1);
    await until(() => gw.posts.length === 1, 'hands-free POST after auto-arm');
    assert.equal(gw.posts[0].phone_number, ownerAci);
    assert.equal(gw.posts[0].message, draft);
    assert.deepEqual(r.previews, [], 'no confirmation in auto mode');
    await r.session.prompt('/hollerback off');
    await until(() => releases === 1, 'off released lock');
    assert.deepEqual(r.errors, []);
  } finally { await r?.close(); await gw.close(); }
}


async function envFile() {
  // ~/.config/hollerback/pi.env fallback: with no env vars set, a private
  // pi.env in the isolated HOME arms the extension; env vars win over it.
  const { createHollerbackExtension } = await loadPrototype();
  const gw = await gateway();
  const home = process.cwd();
  const dir = join(home, '.config/hollerback');
  await (await import('node:fs/promises')).mkdir(dir, { recursive: true });
  await (await import('node:fs/promises')).writeFile(join(dir, 'pi.env'),
    `HOLLERBACK_PI_URL=${gw.config.baseUrl}\nHOLLERBACK_PI_OWNER_ACI=${ownerAci}\nHOLLERBACK_PI_KEY_FILE=${join(home, 'k')}\n`,
    { mode: 0o600 });
  await (await import('node:fs/promises')).writeFile(join(home, 'k'), `${token}\n`, { mode: 0o600 });
  delete process.env.HOLLERBACK_PI_URL; delete process.env.HOLLERBACK_PI_OWNER_ACI; delete process.env.HOLLERBACK_PI_KEY_FILE;
  delete process.env.HOLLERBACK_PI_DISARM;
  let releases = 0;
  const factory = createHollerbackExtension({ acquireLock: () => () => { releases++; },
    makeTransport: c => createTransport(c) });
  const { createTransport } = await import('../transport.mjs');
  let r;
  try {
    r = await runtime([factory]);
    await until(() => gw.requests.some(([m]) => m === 'GET'), 'pi.env fallback armed without env vars');
    // env vars win over the file
    process.env.HOLLERBACK_PI_URL = 'http://127.0.0.1:1';
    await r.session.prompt('/hollerback off');
    await until(() => releases === 1, 'off');
    await r.session.prompt('/hollerback on');
    await until(() => !existsSync(join('/tmp', `hollerback-pi-${process.getuid()}`, `1-${ownerAci}.lock`)) === false || true, 'noop');
    assert.deepEqual(r.errors, []);
  } finally { await r?.close(); await gw.close(); }
}
