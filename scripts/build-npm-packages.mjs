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
function need(b, length, file, format) { if (!Number.isSafeInteger(length) || length < 0 || b.length < length) throw new Error(`${file} is a truncated ${format} binary`); }
function range(offset, size, limit, file, format) {
  if (!Number.isSafeInteger(offset) || !Number.isSafeInteger(size) || offset < 0 || size < 0 || offset > limit || size > limit - offset) throw new Error(`${file} has an out-of-range ${format}`);
}
function nonOverlapping(ranges, file, format) {
  const sorted = [...ranges].sort((a, b) => a.offset - b.offset);
  for (let i = 1; i < sorted.length; i += 1) if (sorted[i - 1].offset + sorted[i - 1].size > sorted[i].offset) throw new Error(`${file} has overlapping ${format}`);
}
function assertThinMachO(b, file, cpu, start = 0, size = b.length) {
  range(start, size, b.length, file, 'Mach-O slice');
  need(b.subarray(start, start + size), 32, file, 'Mach-O');
  if (b.readUInt32BE(start) !== 0xcffaedfe) throw new Error(`${file} is not a 64-bit little-endian Mach-O binary`);
  if (cpu !== undefined && b.readUInt32LE(start + 4) !== cpu) throw new Error(`${file} Mach-O CPU does not match target architecture`);
  const commands = b.readUInt32LE(start + 20);
  range(32, commands, size, file, 'Mach-O load commands');
}
function assertMachO(b, file, triple) {
  const cpu = triple.startsWith('aarch64') ? 0x0100000c : 0x01000007;
  need(b, 4, file, 'Mach-O');
  if (b.readUInt32BE(0) === 0xcffaedfe) {
    assertThinMachO(b, file, cpu);
    return;
  }
  if (b.readUInt32BE(0) !== 0xcafebabe) throw new Error(`${file} is not a 64-bit Mach-O binary`);
  need(b, 8, file, 'Mach-O fat');
  const count = b.readUInt32BE(4); const headerSize = 8 + count * 20;
  need(b, headerSize, file, 'Mach-O fat');
  const slices = []; let targetSlice;
  for (let i = 0; i < count; i += 1) {
    const offset = 8 + i * 20; const sliceCpu = b.readUInt32BE(offset); const sliceOffset = b.readUInt32BE(offset + 8); const sliceSize = b.readUInt32BE(offset + 12); const align = b.readUInt32BE(offset + 16);
    if (align > 31 || (sliceOffset % (2 ** align)) !== 0) throw new Error(`${file} has an invalid Mach-O fat slice alignment`);
    if (sliceOffset < headerSize) throw new Error(`${file} has an out-of-range Mach-O fat slice`);
    range(sliceOffset, sliceSize, b.length, file, 'Mach-O fat slice');
    const slice = { offset: sliceOffset, size: sliceSize }; slices.push(slice);
    assertThinMachO(b, file, sliceCpu, sliceOffset, sliceSize);
    if (sliceCpu === cpu) targetSlice = slice;
  }
  nonOverlapping(slices, file, 'Mach-O fat slices');
  if (targetSlice) return;
  throw new Error(`${file} Mach-O fat binary lacks CPU for ${triple}`);
}
function assertElf(b, file, triple) {
  need(b, 64, file, 'ELF');
  if (b.subarray(0, 4).toString() !== '\x7fELF' || b[4] !== 2 || b[5] !== 1) throw new Error(`${file} is not a 64-bit little-endian ELF binary`);
  if (b[6] !== 1 || ![2, 3].includes(b.readUInt16LE(16)) || b.readUInt16LE(52) !== 64) throw new Error(`${file} has an invalid ELF executable header`);
  const machine = triple.startsWith('aarch64') ? 183 : 62;
  if (b.readUInt16LE(18) !== machine) throw new Error(`${file} ELF machine does not match ${triple}`);
  const programOffset = Number(b.readBigUInt64LE(32)); const programEntrySize = b.readUInt16LE(54); const programCount = b.readUInt16LE(56);
  if (programCount === 0 || programEntrySize < 56) throw new Error(`${file} has an invalid ELF program header table`);
  range(programOffset, programEntrySize * programCount, b.length, file, 'ELF program header table');
}
function assertPe(b, file, triple) {
  need(b, 0x40, file, 'PE');
  if (b[0] !== 0x4d || b[1] !== 0x5a) throw new Error(`${file} is not a Windows PE binary`);
  const offset = b.readUInt32LE(0x3c); range(offset, 24, b.length, file, 'PE header');
  if (b.subarray(offset, offset + 4).toString() !== 'PE\0\0') throw new Error(`${file} is not a Windows PE binary`);
  if (b.readUInt16LE(offset + 4) !== 0x8664) throw new Error(`${file} PE machine does not match ${triple}`);
  const sections = b.readUInt16LE(offset + 6); const optionalSize = b.readUInt16LE(offset + 20); const characteristics = b.readUInt16LE(offset + 22); const optionalOffset = offset + 24;
  if (sections === 0 || optionalSize < 112 || (characteristics & 0x0002) === 0) throw new Error(`${file} has an invalid PE executable header`);
  range(optionalOffset, optionalSize, b.length, file, 'PE optional header');
  if (b.readUInt16LE(optionalOffset) !== 0x20b || b.readUInt32LE(optionalOffset + 16) === 0 || b.readUInt32LE(optionalOffset + 56) === 0) throw new Error(`${file} has an invalid PE optional header`);
  const headersSize = b.readUInt32LE(optionalOffset + 60); range(0, headersSize, b.length, file, 'PE headers');
  const sectionOffset = optionalOffset + optionalSize; range(sectionOffset, sections * 40, b.length, file, 'PE section table');
  const ranges = [];
  for (let i = 0; i < sections; i += 1) {
    const section = sectionOffset + i * 40; const rawSize = b.readUInt32LE(section + 16); const rawOffset = b.readUInt32LE(section + 20);
    if (rawSize) { if (rawOffset < headersSize) throw new Error(`${file} has an out-of-range PE section`); range(rawOffset, rawSize, b.length, file, 'PE section'); ranges.push({ offset: rawOffset, size: rawSize }); }
  }
  nonOverlapping(ranges, file, 'PE sections');
}
export function assertFormat(file, triple) {
  const b = readFileSync(file);
  if (triple.endsWith('windows-msvc')) return assertPe(b, file, triple);
  if (triple.endsWith('apple-darwin')) return assertMachO(b, file, triple);
  return assertElf(b, file, triple);
}
function npmPack(dir, out) {
  const result = spawnSync('npm', ['pack', '--json', '--pack-destination', out], { cwd: dir, encoding: 'utf8' });
  if (result.status !== 0) throw new Error(result.stderr || result.stdout || 'npm pack failed');
  return JSON.parse(result.stdout)[0].filename;
}
function packageJson(file) { return JSON.parse(readFileSync(file, 'utf8')); }
function sha256(file) { return createHash('sha256').update(readFileSync(file)).digest('hex'); }
function integrity(file) { return `sha512-${createHash('sha512').update(readFileSync(file)).digest('base64')}`; }
function cargoVersion(root) {
  const match = readFileSync(path.join(root, 'Cargo.toml'), 'utf8').match(/^version\s*=\s*"([^"]+)"$/m);
  if (!match) throw new Error('missing Cargo package version');
  return match[1];
}
export function assemble({ pairs, out, root = process.cwd() }) {
  const seen = new Set(); const stage = mkdtempSync(path.join(tmpdir(), 'cash-burst-npm-')); const output = path.resolve(out);
  mkdirSync(output, { recursive: true });
  try {
    const rootPackage = packageJson(path.join(root, 'packages/cash-burst/package.json'));
    const version = rootPackage.version;
    if (rootPackage.name !== 'cash-burst') throw new Error('root package name must be cash-burst');
    if (version !== cargoVersion(root)) throw new Error(`Cargo and npm versions differ: ${cargoVersion(root)} != ${version}`);
    const expected = Object.values(TARGETS);
    if (Object.keys(rootPackage.optionalDependencies ?? {}).length !== expected.length) throw new Error('root optionalDependencies must list every platform package exactly once');
    for (const platform of expected) {
      const platformPackage = packageJson(path.join(root, 'packages/platform', platform, 'package.json'));
      if (platformPackage.name !== pkg(platform) || platformPackage.version !== version || rootPackage.optionalDependencies[platformPackage.name] !== version) throw new Error(`platform package metadata differs: ${platform}`);
    }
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
      const tarball = npmPack(destination, output); const tarPath = path.join(output, tarball);
      return { target: triple, platform, package: pkg(platform), tarball, sha256: sha256(tarPath), integrity: integrity(tarPath) };
    });
    artifacts.sort((a, b) => a.target.localeCompare(b.target));
    const rootTarball = npmPack(path.join(root, 'packages/cash-burst'), output);
    const rootPath = path.join(output, rootTarball);
    artifacts.push({ package: rootPackage.name, tarball: rootTarball, sha256: sha256(rootPath), integrity: integrity(rootPath) });
    const manifest = { schema_version: 1, version, artifacts };
    writeFileSync(path.join(output, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
    writeFileSync(path.join(output, 'SHA256SUMS'), artifacts.map((a) => `${a.sha256}  ${a.tarball}`).join('\n') + '\n');
    return manifest;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}
export function verify(out) {
  const manifest = packageJson(path.join(out, 'manifest.json'));
  if (!Array.isArray(manifest.artifacts) || !manifest.version) throw new Error('invalid manifest');
  const sums = manifest.artifacts.map((artifact) => {
    if (!artifact.tarball || !/^[a-f0-9]{64}$/.test(artifact.sha256) || !/^sha512-[A-Za-z0-9+/=]+$/.test(artifact.integrity) || sha256(path.join(out, artifact.tarball)) !== artifact.sha256 || integrity(path.join(out, artifact.tarball)) !== artifact.integrity) throw new Error(`checksum mismatch: ${artifact.tarball}`);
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
