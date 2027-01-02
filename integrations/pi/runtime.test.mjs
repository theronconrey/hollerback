import test from 'node:test';
import { execFile } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const sdk = resolve(process.env.PI_SDK_ROOT ?? join(homedir(),
  '.pi/agent/install/releases/1.11.0/node_modules/@earendil-works/pi-coding-agent'));
const worker = fileURLToPath(new URL('./fixtures/runtime-worker.mjs', import.meta.url));

// Isolate HOME, cwd and environment *before* importing Pi (some paths are cached at import).
async function run(scenario) {
  const home = await mkdtemp(join(tmpdir(), 'pi-hollerback-test-'));
  try {
    await promisify(execFile)(process.execPath, [worker, scenario], {
      cwd: home, timeout: 25_000, killSignal: 'SIGKILL',
      env: { HOME: home, TMPDIR: home, PATH: '/usr/bin:/bin', PI_SDK_ROOT: sdk,
        PI_CODING_AGENT_DIR: join(home, 'agent'), PI_OFFLINE: '1', HOLLERBACK_PI_DISARM: '1' },
    });
  } finally { await rm(home, { recursive: true, force: true }); }
}

test('Pi SDK smoke: fake model receives distinct local and custom starters', () => run('smoke'));

test('real Hollerback factory: SSE attribution, routing rejection and local confirmation', () => run('integration'));
test('real Hollerback hands-free: one pinned POST per verified reply, no approval or stale retries', () => run('hands-free'));
test('default credentials reject insecure files; only one session owns a gateway/owner lock', () => run('local-config'));
test('extension auto-arms hands-free on load in a TUI session unless HOLLERBACK_PI_DISARM=1', () => run('auto-arm'));
test('whoami-answerer: arms and answers when hollerback made this key the answerer, asking again before each turn', () => run('whoami-answerer'));
test('whoami-not-answerer: stays disarmed when another agent answers or nobody is assigned', () => run('whoami-not-answerer'));
test('whoami-unreadable: stays disarmed, without another try, on 401, 404, redirect and bad JSON', () => run('whoami-unreadable'));
test('whoami-other-owner: never arms or answers when the configured account is not the owner of hollerback', () => run('whoami-other-owner'));
test('whoami-retry-arming: no answer is asked again with a growing pause and one notice; only a yes arms', () => run('whoami-retry-arming'));
test('whoami-retry-stops: off, a model change, a reload and shutdown end the tries', () => run('whoami-retry-stops'));
test('whoami-retry-before-turn: no answer before a turn drops what waits, and it arms again for new DMs', () => run('whoami-retry-before-turn'));
test('whoami-changed-before-turn: a DM after the answerer changed starts no model turn and disarms', () => run('whoami-changed-before-turn'));
test('whoami-in-flight: a check overtaken by off or local work starts no turn on its answer', () => run('whoami-in-flight'));
test('refused-send-disarms: a refused reply disarms and is not retried; other failures do not disarm', () => run('refused-send-disarms'));
test('auto-prompt-wording: in auto mode the prompt, reply tool and its result say the text will be sent, also after switching modes', () => run('auto-prompt-wording'));
test('draft-prompt-wording: in draft mode the prompt, reply tool and its result say nothing is sent, also after switching modes', () => run('draft-prompt-wording'));
test('reload-rearms: a reload ends the old connection, asks again and arms; the next DM gets one reply', () => run('reload-rearms'));
test('reload-not-answerer: a reload stays disarmed with one notice, and arms once this key is the answerer', () => run('reload-not-answerer'));
test('reload-after-off: a reload arms again after /hollerback off', () => run('reload-after-off'));
test('reload-disarm-env: with HOLLERBACK_PI_DISARM=1 a reload neither asks nor arms', () => run('reload-disarm-env'));
test('~/.config/hollerback/pi.env arms the extension when no env vars are set', () => run('env-file'));
