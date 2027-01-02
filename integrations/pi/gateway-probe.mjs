// Used only by test_gateway_contract.py; endpoint and credential are synthetic.
import assert from 'node:assert/strict';
import { createTransport } from './transport.mjs';

const transport = createTransport({
  baseUrl: process.env.PI_TEST_GATEWAY_URL,
  ownerAci: process.env.PI_TEST_OWNER ?? '11111111-1111-4111-8111-111111111111',
  token: 'synthetic-probe-key-123456789',
});
// The /whoami tests: print what the client makes of the gateway's answer, and of a send.
if (process.env.PI_TEST_SEND !== undefined) {
  const whoami = await transport.whoami({ signal: AbortSignal.timeout(5000) });
  const { status } = await transport.send(process.env.PI_TEST_SEND);
  process.stdout.write(JSON.stringify({ whoami, status }));
  process.exit();
}
const stop = new AbortController();
let complete;
const message = new Promise((resolve) => { complete = resolve; });
const stream = transport.follow({
  signal: AbortSignal.any([stop.signal, AbortSignal.timeout(5000)]),
  onMessage: complete,
  onStatus: () => {},
});
try {
  const accepted = await Promise.race([message, stream.then(() => { throw new Error('No owner event'); })]);
  assert.match(accepted.id, /-\d+$/);
  assert.equal(accepted.text, 'synthetic owner DM');
  assert.equal((await transport.send('synthetic owner reply')).status, 'sent');
} finally {
  stop.abort();
  await stream;
}
