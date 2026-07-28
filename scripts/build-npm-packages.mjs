#!/usr/bin/env node
/** Assemble reproducible npm platform tarballs from prebuilt release binaries. */
import { createHash } from 'node:crypto';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

export const TARGETS = Object.freeze({
  'aarch64-apple-darwin': 'darwin-arm64', 'x86_64-apple-darwin': 'darwin-x64',
  'aarch64-unknown-linux-gnu': 'linux-arm64-gnu', 'x86_64-unknown-linux-gnu': 'linux-x64-gnu',
  'x86_64-unknown-linux-musl': 'linux-x64-musl', 'x86_64-pc-windows-msvc': 'win32-x64-msvc',
});
const EPOCH = new Date(0);
const pkg = (platform) => `cash-burst-${platform}`;
const binaryName = (platform) => platform.startsWith('win32') ? 'cash-burst.exe' : 'cash-burst';
function usage() { return 'Usage: node scripts/build-npm-packages.mjs --target <triple> --binary <path> [--target <triple> --binary <path> ...] [--out <directory>]'; }
function args(argv) {
  const pairs = []; let out = 'dist';
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--out') { out = argv[++i]; continue; }
    if (argv[i] !== '--target' || !argv[i + 1] || argv[i + 2] !== '--binary' || !argv[i + 3]) throw new Error(usage());
    pairs.push({ triple: argv[++i], binary: argv[++i + 1] });
  }
  if (!pairs.length) throw new Error(usage());
  return { pairs, out };
}
function assertFormat(file, triple) {
  const b = readFileSync(file); const windows = triple.endsWith('windows-msvc');
  if (windows && !(b[0] === 0x4d && b[1] === 0x5a)) throw new Error(`${file} is not a Windows PE binary`);
  if (!windows && !(b[0] === 0x7f && b.subarray(1, 4).toString() === 'ELF') && !(b.readUInt32BE(0) === 0xcffaedfe || b.readUInt32BE(0) === 0xcafebabe)) throw new Error(`${file} is not an ELF or Mach-O binary`);
}
function npmPack(dir, out) {
  const result = spawnSync('npm', ['pack', '--json', '--pack-destination', out], { cwd: dir, encoding: 'utf8' });
  if (result.status !== 0) throw new Error(result.stderr || result.stdout || 'npm pack failed');
  return JSON.parse(result.stdout)[0].filename;
}
export function assemble({ pairs, out, root = process.cwd() }) {
  const seen = new Set(); const stage = mkdtempSync(path.join(tmpdir(), 'cash-burst-npm-'));
  mkdirSync(out, { recursive: true });
  try {
    const artifacts = pairs.map(({ triple, binary }) => {
      const platform = TARGETS[triple];
      if (!platform || seen.has(triple)) throw new Error(`unsupported or duplicate target: ${triple}`);
      seen.add(triple); if (!existsSync(binary) || !statSync(binary).isFile()) throw new Error(`binary must be a regular file: ${binary}`);
      assertFormat(binary, triple);
      const source = path.join(root, 'packages/platform', platform);
      if (!existsSync(path.join(source, 'package.json'))) throw new Error(`missing platform package metadata: ${source}`);
      const destination = path.join(stage, platform); cpSync(source, destination, { recursive: true, filter: (p) => !p.includes(`${path.sep}bin${path.sep}`) });
      const bin = path.join(destination, 'bin', binaryName(platform)); mkdirSync(path.dirname(bin), { recursive: true }); cpSync(binary, bin); utimesSync(bin, EPOCH, EPOCH);
      const tarball = npmPack(destination, out); const tarPath = path.join(out, tarball);
      return { target: triple, platform, package: pkg(platform), tarball, sha256: createHash('sha256').update(readFileSync(tarPath)).digest('hex') };
    });
    artifacts.sort((a, b) => a.target.localeCompare(b.target));
    const manifest = { schema_version: 1, version: '0.1.0', artifacts };
    writeFileSync(path.join(out, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
    writeFileSync(path.join(out, 'SHA256SUMS'), artifacts.map((a) => `${a.sha256}  ${a.tarball}`).join('\n') + '\n');
    return manifest;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (process.argv.includes('--help')) console.log(usage());
  else { try { console.log(JSON.stringify(assemble(args(process.argv.slice(2))), null, 2)); } catch (error) { console.error(`cash-burst package assembly: ${error.message}`); process.exitCode = 1; } }
}
