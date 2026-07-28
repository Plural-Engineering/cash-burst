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
function usage() { return 'Usage: node scripts/build-npm-packages.mjs --target <triple> --binary <path> [--target <triple> --binary <path> ...] [--out <directory>] | --verify <directory>'; }
export function args(argv) {
  const pairs = []; let out = 'dist';
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--out') { out = argv[++i]; continue; }
    if (argv[i] !== '--target' || !argv[i + 1] || argv[i + 2] !== '--binary' || !argv[i + 3]) throw new Error(usage());
    pairs.push({ triple: argv[i + 1], binary: argv[i + 3] }); i += 3;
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
function packageJson(file) { return JSON.parse(readFileSync(file, 'utf8')); }
function sha256(file) { return createHash('sha256').update(readFileSync(file)).digest('hex'); }
function cargoVersion(root) {
  const match = readFileSync(path.join(root, 'Cargo.toml'), 'utf8').match(/^version\s*=\s*"([^"]+)"$/m);
  if (!match) throw new Error('missing Cargo package version');
  return match[1];
}
export function assemble({ pairs, out, root = process.cwd() }) {
  const seen = new Set(); const stage = mkdtempSync(path.join(tmpdir(), 'cash-burst-npm-'));
  mkdirSync(out, { recursive: true });
  try {
    const rootPackage = packageJson(path.join(root, 'packages/cash-burst/package.json'));
    const version = rootPackage.version;
    if (version !== cargoVersion(root)) throw new Error(`Cargo and npm versions differ: ${cargoVersion(root)} != ${version}`);
    const artifacts = pairs.map(({ triple, binary }) => {
      const platform = TARGETS[triple];
      if (!platform || seen.has(triple)) throw new Error(`unsupported or duplicate target: ${triple}`);
      seen.add(triple); if (!existsSync(binary) || !statSync(binary).isFile()) throw new Error(`binary must be a regular file: ${binary}`);
      assertFormat(binary, triple);
      const source = path.join(root, 'packages/platform', platform);
      if (!existsSync(path.join(source, 'package.json'))) throw new Error(`missing platform package metadata: ${source}`);
      if (packageJson(path.join(source, 'package.json')).version !== version) throw new Error(`platform package version differs: ${platform}`);
      const destination = path.join(stage, platform); cpSync(source, destination, { recursive: true, filter: (p) => !p.includes(`${path.sep}bin${path.sep}`) });
      const bin = path.join(destination, 'bin', binaryName(platform)); mkdirSync(path.dirname(bin), { recursive: true }); cpSync(binary, bin); utimesSync(bin, EPOCH, EPOCH);
      const tarball = npmPack(destination, out); const tarPath = path.join(out, tarball);
      return { target: triple, platform, package: pkg(platform), tarball, sha256: sha256(tarPath) };
    });
    artifacts.sort((a, b) => a.target.localeCompare(b.target));
    const rootTarball = npmPack(path.join(root, 'packages/cash-burst'), out);
    const rootPath = path.join(out, rootTarball);
    artifacts.push({ package: rootPackage.name, tarball: rootTarball, sha256: sha256(rootPath) });
    const manifest = { schema_version: 1, version, artifacts };
    writeFileSync(path.join(out, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
    writeFileSync(path.join(out, 'SHA256SUMS'), artifacts.map((a) => `${a.sha256}  ${a.tarball}`).join('\n') + '\n');
    return manifest;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}
export function verify(out) {
  const manifest = packageJson(path.join(out, 'manifest.json'));
  if (!Array.isArray(manifest.artifacts) || !manifest.version) throw new Error('invalid manifest');
  const sums = manifest.artifacts.map((artifact) => {
    if (!artifact.tarball || !/^[a-f0-9]{64}$/.test(artifact.sha256) || sha256(path.join(out, artifact.tarball)) !== artifact.sha256) throw new Error(`checksum mismatch: ${artifact.tarball}`);
    return `${artifact.sha256}  ${artifact.tarball}`;
  }).join('\n') + '\n';
  if (readFileSync(path.join(out, 'SHA256SUMS'), 'utf8') !== sums) throw new Error('SHA256SUMS does not match manifest');
  return manifest;
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (process.argv.includes('--help')) console.log(usage());
  else { try {
    const argv = process.argv.slice(2);
    console.log(JSON.stringify(argv[0] === '--verify' && argv.length === 2 ? verify(argv[1]) : assemble(args(argv)), null, 2));
  } catch (error) { console.error(`cash-burst package assembly: ${error.message}`); process.exitCode = 1; } }
}
