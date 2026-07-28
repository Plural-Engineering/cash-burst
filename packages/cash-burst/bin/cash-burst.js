#!/usr/bin/env node
import { createRequire } from 'node:module';
import { existsSync, statSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
const require = createRequire(import.meta.url);
export function target(platform=process.platform, arch=process.arch, libc=process.env.CASH_BURST_LIBC || 'gnu') {
  const key = `${platform}-${arch}`;
  if (key === 'darwin-arm64') return 'cash-burst-darwin-arm64';
  if (key === 'darwin-x64') return 'cash-burst-darwin-x64';
  if (key === 'win32-x64') return 'cash-burst-win32-x64-msvc';
  if (key === 'linux-arm64' && libc === 'gnu') return 'cash-burst-linux-arm64-gnu';
  if (key === 'linux-x64' && libc === 'gnu') return 'cash-burst-linux-x64-gnu';
  if (key === 'linux-x64' && libc === 'musl') return 'cash-burst-linux-x64-musl';
  return null;
}
export function binaryName(platform=process.platform) { return platform === 'win32' ? 'cash-burst.exe' : 'cash-burst'; }
export function main(argv=process.argv.slice(2)) {
  const pkg=target(); const supported='darwin-arm64, darwin-x64, linux-arm64-gnu, linux-x64-gnu, linux-x64-musl, win32-x64-msvc';
  if (!pkg) { console.error(`Cash Burst does not support ${process.platform}-${process.arch}. Supported: ${supported}. Reinstall with npm.`); return 1; }
  let root; try { root=path.dirname(require.resolve(`${pkg}/package.json`)); } catch { console.error(`Cash Burst platform package ${pkg} is missing. Reinstall with: npm install cash-burst`); return 1; }
  const binary=path.join(root, 'bin', binaryName());
  if (!existsSync(binary) || !statSync(binary).isFile()) { console.error(`Cash Burst binary is missing from ${pkg}. Reinstall with: npm install cash-burst`); return 1; }
  const result=spawnSync(binary, argv, {stdio:'inherit'}); if(result.error){console.error(`Cash Burst failed to start: ${result.error.message}`);return 1;} return result.status ?? (result.signal ? 1 : 0);
}
if (process.argv[1] && import.meta.url === new URL(`file://${process.argv[1]}`).href) process.exitCode=main();
