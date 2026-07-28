#!/usr/bin/env node
/** Zero-install launcher for the prebuilt Cash Burst binary. */
import { createRequire } from 'node:module';
import { existsSync, realpathSync, statSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const require = createRequire(import.meta.url);
export const SUPPORTED_TARGETS = Object.freeze([
  'darwin-arm64', 'darwin-x64', 'linux-arm64-gnu', 'linux-x64-gnu',
  'linux-x64-musl', 'win32-x64-msvc',
]);

export function binaryName(platform = process.platform) {
  return platform === 'win32' ? 'cash-burst.exe' : 'cash-burst';
}

/** Node has no public libc API. Prefer process.report, then conservative probes. */
export function detectLibc(report = process.report, env = process.env) {
  if (env.CASH_BURST_LIBC === 'gnu' || env.CASH_BURST_LIBC === 'musl') return env.CASH_BURST_LIBC;
  const header = report?.getReport?.()?.header;
  if (header?.glibcVersionRuntime) return 'gnu';
  // Alpine exposes musl in ldd output; this path deliberately never downloads or compiles.
  try {
    const result = spawnSync('ldd', ['--version'], { encoding: 'utf8', timeout: 1_000 });
    const text = `${result.stdout ?? ''}${result.stderr ?? ''}`.toLowerCase();
    if (text.includes('musl')) return 'musl';
    if (text.includes('glibc') || text.includes('gnu libc')) return 'gnu';
  } catch { /* selection below gives a useful missing-package error */ }
  return 'gnu';
}

export function target(platform = process.platform, arch = process.arch, libc = detectLibc()) {
  const key = `${platform}-${arch}`;
  if (key === 'darwin-arm64') return 'cash-burst-darwin-arm64';
  if (key === 'darwin-x64') return 'cash-burst-darwin-x64';
  if (key === 'win32-x64') return 'cash-burst-win32-x64-msvc';
  if (key === 'linux-arm64' && libc === 'gnu') return 'cash-burst-linux-arm64-gnu';
  if (key === 'linux-x64' && libc === 'gnu') return 'cash-burst-linux-x64-gnu';
  if (key === 'linux-x64' && libc === 'musl') return 'cash-burst-linux-x64-musl';
  return null;
}

function detected(platform, arch, libc) {
  return platform === 'linux' ? `${platform}-${arch}-${libc}` : `${platform}-${arch}`;
}
function fail(message, write = console.error) { write(`Cash Burst: ${message}`); return 1; }

export function run(argv = process.argv.slice(2), options = {}) {
  const platform = options.platform ?? process.platform;
  const arch = options.arch ?? process.arch;
  const libc = options.libc ?? detectLibc(options.report ?? process.report, options.env ?? process.env);
  const packageName = target(platform, arch, libc);
  const supported = SUPPORTED_TARGETS.join(', ');
  const write = options.stderr ?? console.error;
  if (!packageName) return fail(`unsupported target ${detected(platform, arch, libc)}. Supported targets: ${supported}. Reinstall with: npm install cash-burst`, write);
  const resolve = options.resolve ?? require.resolve;
  let root;
  try { root = path.dirname(resolve(`${packageName}/package.json`)); }
  catch { return fail(`platform package ${packageName} is missing for ${detected(platform, arch, libc)}. Reinstall with: npm install cash-burst`, write); }
  const binary = path.join(root, 'bin', binaryName(platform));
  const exists = options.exists ?? existsSync;
  const stat = options.stat ?? statSync;
  try {
    if (!exists(binary) || !stat(binary).isFile()) throw new Error('not a regular file');
  } catch { return fail(`binary is missing or invalid in ${packageName}. Reinstall with: npm install cash-burst`, write); }
  const spawn = options.spawn ?? spawnSync;
  const result = spawn(binary, argv, { stdio: 'inherit', windowsHide: false });
  if (result.error) return fail(`failed to start ${packageName}: ${result.error.message}`, write);
  // spawnSync reports a terminating signal without an exit status. Preserve the
  // non-zero failure contract without attempting unsafe signal emulation.
  return Number.isInteger(result.status) ? result.status : 1;
}

export function isMain(moduleUrl = import.meta.url, entry = process.argv[1], realpath = realpathSync) {
  if (!entry) return false;
  try { return realpath(fileURLToPath(moduleUrl)) === realpath(path.resolve(entry)); }
  catch { return false; }
}

if (isMain()) {
  process.exitCode = run();
}
