import { setTimeout as delay } from 'node:timers/promises';

const MAX_SSE_LINE = 64 * 1024;
const MAX_SSE_FRAME = 128 * 1024;
const MAX_SEND_BODY = 64 * 1024;
const MAX_JSON_RESULT = 16 * 1024; // Read at most this much of a /send or /whoami answer.
const MAX_EPOCHS = 64;
const ACI = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EVENT_ID = /^([0-9a-f]{1,32})-(0|[1-9][0-9]{0,17})$/;
// hollerback's two refusals of a send because of the key's rights (docs/mcp-clients.md,
// "Refusal codes"). 0.6.0 sends no code: only then its two fixed wordings tell them
// from a lint or signal-cli error.
const REFUSAL_CODES = new Set(['not_answered', 'not_the_answerer']);
const NOT_ANSWERED = 'This key may not send to that conversation.';
const ANSWERED_BY = 'That conversation is answered by ';
const DM_FIELDS = new Set(['aci', 'text', 'seq', 'timestamp', 'phone_number', 'group_id', 'group_name', 'role']);

export function isOwnerAci(value) {
  return typeof value === 'string' && ACI.test(value);
}

function gatewayOrigin(value) {
  // Check the raw authority too: URL silently canonicalizes alternate IPv4
  // spellings, backslashes, whitespace, dot segments and empty userinfo.
  if (typeof value !== 'string' ||
      !/^https?:\/\/(?:127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?\/?$/i.test(value)) {
    throw new TypeError('Expected a literal loopback HTTP(S) gateway origin');
  }
  try {
    const url = new URL(value);
    if (url.port !== '0') return url.origin;
  } catch {
    // Don't include the supplied URL in the error.
  }
  throw new TypeError('Invalid gateway port');
}

function milliseconds(value, label, minimum = 1) {
  if (!Number.isInteger(value) || value < minimum || value > 2_147_483_647) {
    throw new TypeError(`Invalid ${label}`);
  }
  return value;
}

function cancel(stream) {
  // Cancellation must not wait on the remote peer (or an injected stream).
  void stream?.cancel().catch(() => {});
}

function request(fetchImpl, url, options) {
  const { signal } = options;
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason);
    signal?.addEventListener('abort', abort, { once: true });
    let pending;
    try {
      pending = fetchImpl(url, options);
    } catch (error) {
      signal?.removeEventListener('abort', abort);
      reject(error);
      return;
    }
    void Promise.resolve(pending).then(response => {
      signal?.removeEventListener('abort', abort);
      if (signal?.aborted) cancel(response?.body);
      else resolve(response);
    }, error => {
      signal?.removeEventListener('abort', abort);
      reject(error);
    });
  });
}

async function* chunks(body, signal, { endOnReadError = false } = {}) {
  if (!body) return;
  const reader = body.getReader();
  const abort = () => cancel(reader);
  signal?.addEventListener('abort', abort, { once: true });
  let ended = false;
  try {
    while (!signal?.aborted) {
      let part;
      try {
        part = await reader.read();
      } catch (error) {
        if (endOnReadError) return;
        throw error;
      }
      if (part.done) {
        ended = true;
        return;
      }
      if (!signal?.aborted) yield part.value;
    }
  } finally {
    signal?.removeEventListener('abort', abort);
    if (!ended) cancel(reader);
    reader.releaseLock();
  }
}

async function* events(body, signal, onActivity) {
  const line = new Uint8Array(MAX_SSE_LINE);
  const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
  let length = 0, size = 0, bad, firstLine = true, skipLF = false;
  let type, id, data = [];
  for await (const chunk of chunks(body, signal, { endOnReadError: true })) {
    if (chunk.byteLength) onActivity(); // Heartbeat comments count as traffic.
    for (const byte of chunk) {
      if (skipLF) {
        skipLF = false;
        if (byte === 10) continue;
      }
      if (byte !== 10 && byte !== 13) {
        if (!bad) {
          if (length === line.length || size + length === MAX_SSE_FRAME) bad = 'event too large';
          else line[length++] = byte;
        }
        // Preserve nonblank-ness even while discarding an over-limit frame.
        if (bad) length = 1;
        continue;
      }
      skipLF = byte === 13;
      const bomOnly = firstLine && length === 3 && line[0] === 0xef && line[1] === 0xbb && line[2] === 0xbf;
      if (length === 0 || bomOnly) {
        if (bad) yield { warning: bad };
        else if (data.length || (type === 'ready' && id !== undefined)) {
          yield { type, id, data: data.join('\n') };
        }
        type = id = bad = undefined;
        data = [];
        size = 0;
      } else if (!bad) {
        size += length + 1;
        if (size > MAX_SSE_FRAME) {
          bad = 'event too large';
        } else {
          let value;
          try {
            value = decoder.decode(line.subarray(0, length));
          } catch {
            bad = 'invalid event encoding';
          }
          if (value !== undefined) {
            if (firstLine && value.startsWith('\uFEFF')) value = value.slice(1);
            const colon = value.indexOf(':');
            const field = colon < 0 ? value : value.slice(0, colon);
            let payload = colon < 0 ? '' : value.slice(colon + 1);
            if (payload.startsWith(' ')) payload = payload.slice(1);
            if (field === 'event') type = payload;
            else if (field === 'id') id = payload;
            else if (field === 'data') data.push(payload);
          }
        }
      }
      firstLine = false;
      length = 0;
    }
  }
  // No blank line: the final frame was interrupted and cannot move the cursor.
}

function object(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function ownerText(raw, owner, seq) {
  let msg;
  try {
    msg = JSON.parse(raw);
  } catch {
    return;
  }
  // /events emits flat DMs, with group routing and role fields absent (or null).
  if (!object(msg) || !Object.keys(msg).every(key => DM_FIELDS.has(key)) ||
      msg.group_id != null || msg.group_name != null || msg.role != null ||
      !isOwnerAci(msg.aci) || msg.aci.toLowerCase() !== owner ||
      typeof msg.text !== 'string' || msg.text.length === 0 ||
      (msg.phone_number != null && (typeof msg.phone_number !== 'string' || !/^\+[1-9][0-9]{6,14}$/.test(msg.phone_number))) ||
      !Number.isSafeInteger(msg.timestamp) ||
      !Number.isSafeInteger(msg.seq) || BigInt(msg.seq) !== seq) return;
  return msg.text;
}

function redirect(response) {
  return response.redirected || response.type === 'opaqueredirect' ||
    (response.status >= 300 && response.status < 400);
}

function refusedKey(result) {
  if (Object.hasOwn(result, 'code')) return REFUSAL_CODES.has(result.code);
  return result.error === NOT_ANSWERED || Boolean(result.error?.startsWith(ANSWERED_BY));
}

// What an answer to GET /whoami?conversation=<the configured owner> says: the values of whoami().
function ownerStanding(result) {
  if (!object(result) || typeof result.name !== 'string' || !result.name ||
      !Array.isArray(result.hears) || !Array.isArray(result.answers) ||
      !object(result.owner_dm) || !object(result.conversation)) return 'not answerer';
  const dm = result.owner_dm, asked = result.conversation;
  // One account's DM has one answer. hollerback doesn't say whether the two are the same
  // account, so a contact who gets exactly the owner's answer can't be told from the owner.
  if (['hears', 'may_answer', 'answerer'].some(field => dm[field] !== asked[field])) return 'other owner';
  // The answerer is this key: its own name, from the same answer. Being allowed to send
  // (may_answer with no answerer) is not enough.
  if (dm.may_answer !== true || dm.answerer !== result.name || typeof dm.hears !== 'boolean') return 'not answerer';
  return dm.hears ? 'answerer' : 'not heard';
}

// The whole answer arrived, or too much of it: asking again would not help.
class BadResult extends Error {}

async function jsonResult(response, signal) {
  const length = response.headers.get('content-length');
  if (length !== null && Number(length) > MAX_JSON_RESULT) {
    cancel(response.body);
    throw new BadResult('Result too large');
  }
  const bytes = new Uint8Array(MAX_JSON_RESULT);
  let size = 0;
  for await (const chunk of chunks(response.body, signal)) {
    if (size + chunk.byteLength > bytes.length) throw new BadResult('Result too large');
    bytes.set(chunk, size);
    size += chunk.byteLength;
  }
  signal.throwIfAborted();
  try {
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes.subarray(0, size)));
  } catch {
    throw new BadResult('Result is not JSON');
  }
}

export function createTransport({
  baseUrl, token, ownerAci, fetchImpl = globalThis.fetch, reconnectMs = 1_000, sendTimeoutMs = 30_000,
  streamIdleMs = 60_000, whoamiTimeoutMs = 5_000,
}) {
  const origin = gatewayOrigin(baseUrl);
  if (!isOwnerAci(ownerAci)) throw new TypeError('Invalid owner ACI');
  if (typeof token !== 'string' || token.length > 4096 || !/^[a-z0-9._~+/-]+=*$/i.test(token)) {
    throw new TypeError('Invalid gateway bearer token');
  }
  if (typeof fetchImpl !== 'function') throw new TypeError('Invalid fetch implementation');
  milliseconds(reconnectMs, 'reconnect interval', 0);
  milliseconds(sendTimeoutMs, 'send timeout');
  milliseconds(streamIdleMs, 'stream inactivity timeout');
  milliseconds(whoamiTimeoutMs, 'whoami timeout');
  const owner = ownerAci.toLowerCase();
  const authorization = `Bearer ${token}`;

  async function follow({ signal, onMessage, onStatus = () => {} }) {
    let cursor;
    // Sequences are ordered within an epoch. A watermark suppresses replay in
    // constant space per epoch, including across a rewind on the same epoch.
    const seen = new Map();
    while (!signal?.aborted) {
      const headers = { Authorization: authorization, Accept: 'text/event-stream' };
      if (cursor) headers['Last-Event-ID'] = cursor;
      const watchdog = new AbortController();
      const streamSignal = signal ? AbortSignal.any([signal, watchdog.signal]) : watchdog.signal;
      const inactivity = setTimeout(() => watchdog.abort(), streamIdleMs);
      try {
        let response;
        try {
          response = await request(fetchImpl, `${origin}/events`, { method: 'GET', headers, redirect: 'manual', signal: streamSignal });
          inactivity.refresh();
        } catch {
          // Network failures use the same abort-aware retry as an interrupted read.
        }
        if (signal?.aborted) {
          cancel(response?.body);
          return;
        }
        if (response) {
          if (redirect(response)) {
            cancel(response.body);
            onStatus('redirect blocked');
            return;
          }
          if (response.status === 200) {
            if (!response.body || !/^text\/event-stream(?:\s*;|\s*$)/i.test(response.headers.get('content-type') ?? '')) {
              cancel(response.body);
              onStatus('invalid event stream');
              return;
            }
            let epoch, position;
            for await (const frame of events(response.body, streamSignal, () => inactivity.refresh())) {
              if (signal?.aborted) return;
              if (frame.warning) {
                onStatus(frame.warning);
                continue;
              }
              const match = typeof frame.id === 'string' && EVENT_ID.exec(frame.id);
              if (frame.type === 'ready' && epoch === undefined && match) {
                epoch = match[1];
                position = BigInt(match[2]);
                if (!seen.has(epoch) && seen.size === MAX_EPOCHS) {
                  onStatus('too many gateway restarts');
                  return;
                }
                if (!seen.has(epoch) || seen.get(epoch) < position) seen.set(epoch, position);
                // On a restart the new ready cursor precedes reset and replay.
                // Keep it even if EOF arrives before the id-less reset frame.
                cursor = frame.id;
              } else if (epoch !== undefined) {
                if (frame.id === undefined) {
                  if (frame.type === 'live' || frame.type === 'reset' || frame.type === 'overflow') {
                    onStatus(frame.type);
                    if (frame.type === 'overflow') break;
                  }
                } else if (frame.type === 'message' && match && match[1] === epoch) {
                  const seq = BigInt(match[2]);
                  if (seq <= position) continue;
                  position = seq;
                  cursor = frame.id; // Includes filtered messages, not just owner DMs.
                  if (seq <= seen.get(epoch)) continue;
                  seen.set(epoch, seq);
                  const text = ownerText(frame.data, owner, seq);
                  if (text !== undefined) onMessage({ id: frame.id, text });
                }
              }
            }
          } else {
            cancel(response.body);
            if (response.status === 401 || response.status === 403) {
              onStatus('unauthorized');
              return;
            }
            if (response.status < 500 && response.status !== 408 && response.status !== 429) {
              onStatus('event stream rejected');
              return;
            }
          }
        }
      } finally {
        clearTimeout(inactivity);
      }
      if (signal?.aborted) return;
      if (watchdog.signal.aborted) onStatus('stream stalled');
      onStatus('disconnected');
      try {
        await delay(reconnectMs, undefined, { signal });
      } catch (error) {
        if (!signal?.aborted) throw error;
      }
    }
  }

  // GET /whoami, once, about the configured owner's DM. Only 'answerer' is a yes: hollerback
  // made this key the answerer of the owner's DM, and this is that DM. 'failed' (no answer, or
  // 408, 429 or 5xx) may be asked again; 'not answerer', 'other owner' (the configured account
  // is not hollerback's owner) and 'not heard' (the key isn't shown that DM) are a definite no.
  // Never throws, retries or follows a redirect.
  async function whoami({ signal } = {}) {
    const timeout = new AbortController();
    const attempt = signal ? AbortSignal.any([signal, timeout.signal]) : timeout.signal;
    const timer = setTimeout(() => timeout.abort(), whoamiTimeoutMs);
    try {
      const response = await request(fetchImpl, `${origin}/whoami?conversation=${owner}`, {
        method: 'GET', redirect: 'manual', signal: attempt,
        headers: { Authorization: authorization, Accept: 'application/json' },
      });
      if (redirect(response) || response.status !== 200) {
        cancel(response.body);
        const { status } = response;
        return status >= 500 || status === 408 || status === 429 ? 'failed' : 'not answerer';
      }
      return ownerStanding(await jsonResult(response, attempt));
    } catch (error) {
      return error instanceof BadResult ? 'not answerer' : 'failed';
    } finally {
      clearTimeout(timer);
    }
  }

  async function send(text, { signal } = {}) {
    if (signal?.aborted) return { status: 'rejected', error: 'Send cancelled before request' };
    if (typeof text !== 'string' || !text.length || text.length > MAX_SEND_BODY) {
      return { status: 'rejected', error: 'Invalid message size or type' };
    }
    const body = JSON.stringify({ phone_number: owner, message: text });
    if (Buffer.byteLength(body) > MAX_SEND_BODY) return { status: 'rejected', error: 'Message too large' };

    const timeout = new AbortController();
    const attempt = signal ? AbortSignal.any([signal, timeout.signal]) : timeout.signal;
    const timer = setTimeout(() => timeout.abort(), sendTimeoutMs);
    const unknown = error => ({ status: 'unknown', error });
    try {
      const response = await request(fetchImpl, `${origin}/send`, {
        method: 'POST', redirect: 'manual', signal: attempt,
        headers: { Authorization: authorization, 'Content-Type': 'application/json', Accept: 'application/json' },
        body,
      });
      if (attempt.aborted || redirect(response)) {
        cancel(response.body);
        if (attempt.aborted) attempt.throwIfAborted();
        return unknown('Gateway redirect blocked; delivery not confirmed');
      }
      if (response.status !== 200) {
        cancel(response.body);
        const code = response.status;
        if (code === 401 || code === 403) return { status: 'refused', error: 'Gateway refused this key' };
        if (code >= 400 && code < 500 && code !== 408 && code !== 499) {
          return { status: 'rejected', error: 'Gateway rejected the send request' };
        }
        return unknown('Gateway did not confirm delivery');
      }
      const result = await jsonResult(response, attempt);
      if (!object(result) || typeof result.success !== 'boolean' ||
          (result.error !== null && typeof result.error !== 'string') ||
          (result.success && result.error !== null)) return unknown('Invalid gateway send result');
      if (result.success) return { status: 'sent' };
      // Refused before dispatch: this key may not answer the owner's DM (any more).
      if (refusedKey(result)) {
        return { status: 'refused', error: 'Gateway refused this key' };
      }
      // HTTP 200 / success:false also wraps arbitrary signal-cli errors after
      // dispatch. Conservatively report unconfirmed delivery; never retry.
      return unknown('Gateway did not confirm delivery');
    } catch {
      if (timeout.signal.aborted) return unknown('Send timed out; delivery not confirmed');
      if (signal?.aborted) return unknown('Send cancelled; delivery not confirmed');
      return unknown('Could not confirm delivery');
    } finally {
      clearTimeout(timer);
    }
  }

  return { follow, whoami, send };
}
