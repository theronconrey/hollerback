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
test('~/.config/hollerback/pi.env arms the extension when no env vars are set', () => run('env-file'));
