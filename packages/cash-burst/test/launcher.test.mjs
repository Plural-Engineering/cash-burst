import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { appendFileSync, chmodSync, cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
import { binaryName, detectLibc, isMain, run, SUPPORTED_TARGETS, target } from '../bin/cash-burst.js';
import { args, assemble, assertFormat, verify } from '../../../scripts/build-npm-packages.mjs';
import { publish } from '../../../scripts/publish-npm-packages.mjs';
import { verifyReleaseMetadata } from '../../../scripts/verify-release-metadata.mjs';

function elf(machine) { const b = Buffer.alloc(120); b.write('\x7fELF'); b[4] = 2; b[5] = 1; b[6] = 1; b.writeUInt16LE(3, 16); b.writeUInt16LE(machine, 18); b.writeUInt32LE(1, 20); b.writeBigUInt64LE(64n, 32); b.writeUInt16LE(64, 52); b.writeUInt16LE(56, 54); b.writeUInt16LE(1, 56); return b; }
function mach(cpu) { const b = Buffer.alloc(32); b.writeUInt32BE(0xcffaedfe); b.writeUInt32LE(cpu, 4); b.writeUInt32LE(2, 12); b.writeUInt32LE(0, 16); b.writeUInt32LE(0, 20); return b; }
function fatMach(slices) { const header = 8 + slices.length * 20; const size = Math.max(header, ...slices.map(({ offset, data }) => offset + data.length)); const b = Buffer.alloc(size); b.writeUInt32BE(0xcafebabe); b.writeUInt32BE(slices.length, 4); for (const [i, slice] of slices.entries()) { const at = 8 + i * 20; b.writeUInt32BE(slice.cpu, at); b.writeUInt32BE(0, at + 4); b.writeUInt32BE(slice.offset, at + 8); b.writeUInt32BE(slice.data.length, at + 12); b.writeUInt32BE(slice.align, at + 16); slice.data.copy(b, slice.offset); } return b; }
function pe(machine = 0x8664) { const b = Buffer.alloc(0x400); const offset = 0x80; const optional = offset + 24; const section = optional + 112; b.write('MZ'); b.writeUInt32LE(offset, 0x3c); b.write('PE\0\0', offset); b.writeUInt16LE(machine, offset + 4); b.writeUInt16LE(1, offset + 6); b.writeUInt16LE(112, offset + 20); b.writeUInt16LE(0x0002, offset + 22); b.writeUInt16LE(0x20b, optional); b.writeUInt32LE(0x1000, optional + 16); b.writeUInt32LE(0x2000, optional + 56); b.writeUInt32LE(0x200, optional + 60); b.writeUInt32LE(0x200, section + 16); b.writeUInt32LE(0x200, section + 20); return b; }
function binary(temp, name, contents) { const file = path.join(temp, name); writeFileSync(file, contents); return file; }
function command(command, args, options = {}) {
  const result = spawnSync(command, args, { encoding: 'utf8', ...options });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim();
}
function commandAsync(command, args, options = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { ...options }); let stdout = ''; let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; }); child.stderr.on('data', (chunk) => { stderr += chunk; });
    child.on('error', reject);
    child.on('close', (status) => status === 0 ? resolve(stdout.trim()) : reject(new Error(stderr || `${command} exited ${status}`)));
  });
}
async function localRegistry(packages) {
  const entries = Object.values(packages);
  const server = createServer((request, response) => {
    const pathname = decodeURIComponent(new URL(request.url, 'http://localhost').pathname);
    const found = entries.find(({ name, tarball }) => pathname === `/${name}` || pathname === `/${name}/-/${tarball.name}`);
    if (!found) { response.writeHead(404).end(); return; }
    if (pathname === `/${found.name}`) {
      const port = server.address().port;
      const version = found.manifest.version;
      response.setHeader('content-type', 'application/json');
      response.end(JSON.stringify({ name: found.name, 'dist-tags': { latest: version }, versions: { [version]: { ...found.manifest, dist: { tarball: `http://127.0.0.1:${port}/${found.name}/-/${found.tarball.name}`, integrity: `sha512-${createHash('sha512').update(readFileSync(found.tarball.path)).digest('base64')}` } } } }));
      return;
    }
    response.setHeader('content-type', 'application/octet-stream'); response.end(readFileSync(found.tarball.path));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  return { url: `http://127.0.0.1:${server.address().port}`, close: () => new Promise((resolve) => server.close(resolve)) };
}

test('maps every supported OS, CPU, and libc combination', () => {
  assert.equal(target('darwin', 'arm64'), 'cash-burst-darwin-arm64');
  assert.equal(target('darwin', 'x64'), 'cash-burst-darwin-x64');
  assert.equal(target('win32', 'x64'), 'cash-burst-win32-x64-msvc');
  assert.equal(target('linux', 'arm64', 'gnu'), 'cash-burst-linux-arm64-gnu');
  assert.equal(target('linux', 'x64', 'gnu'), 'cash-burst-linux-x64-gnu');
  assert.equal(target('linux', 'x64', 'musl'), 'cash-burst-linux-x64-musl');
  assert.equal(target('linux', 'arm64', 'musl'), null);
  assert.equal(target('freebsd', 'x64'), null);
  assert.equal(binaryName('win32'), 'cash-burst.exe');
  assert.deepEqual(SUPPORTED_TARGETS, ['darwin-arm64', 'darwin-x64', 'linux-arm64-gnu', 'linux-x64-gnu', 'linux-x64-musl', 'win32-x64-msvc']);
});

test('selects libc from explicit environment or Node diagnostic report', () => {
  assert.equal(detectLibc(undefined, { CASH_BURST_LIBC: 'musl' }), 'musl');
  assert.equal(detectLibc({ getReport: () => ({ header: { glibcVersionRuntime: '2.39' } }) }, {}), 'gnu');
});

test('reports missing platform packages with a reinstall command', () => {
  const messages = [];
  assert.equal(run([], { platform: 'linux', arch: 'x64', libc: 'gnu', resolve: () => { throw new Error('missing'); }, stderr: (s) => messages.push(s) }), 1);
  assert.match(messages[0], /cash-burst-linux-x64-gnu/);
  assert.match(messages[0], /npm install cash-burst/);
});

test('hands argv and inherited stdio to a regular binary path containing spaces', () => {
  const root = path.join(mkdtempSync(path.join(tmpdir(), 'cash burst ')), 'package with spaces');
  const packageJson = path.join(root, 'package.json');
  const calls = [];
  assert.equal(run(['doctor', '--json'], { platform: 'darwin', arch: 'arm64', libc: 'gnu', resolve: () => packageJson, exists: () => true, stat: () => ({ isFile: () => true }), spawn: (...args) => { calls.push(args); return { status: 17 }; }, stderr: () => {} }), 17);
  assert.match(calls[0][0], /package with spaces/);
  assert.deepEqual(calls[0][1], ['doctor', '--json']);
  assert.equal(calls[0][2].stdio, 'inherit');
});

test('returns nonzero on a signal or launch error', () => {
  const resolve = () => '/tmp/platform/package.json'; const common = { platform: 'darwin', arch: 'x64', libc: 'gnu', resolve, exists: () => true, stat: () => ({ isFile: () => true }), stderr: () => {} };
  assert.equal(run([], { ...common, spawn: () => ({ signal: 'SIGTERM', status: null }) }), 1);
  assert.equal(run([], { ...common, spawn: () => ({ error: new Error('nope') }) }), 1);
});

test('detects direct and symlinked ES module entrypoints without running on import', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash burst main '));
  const module = path.join(temp, 'cash-burst.js'); const link = path.join(temp, 'cash-burst-link.js');
  writeFileSync(module, 'export {};'); symlinkSync(module, link);
  assert.equal(isMain(pathToFileURL(module), module), true);
  assert.equal(isMain(pathToFileURL(module), link), true);
  assert.equal(isMain(pathToFileURL(module), path.join(temp, 'importer.js')), false);
});

test('packed install executes direct, npm-bin, and npx launchers from paths with spaces', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash burst packed '));
  const source = path.resolve(new URL('..', import.meta.url).pathname);
  const launcher = path.join(temp, 'launcher'); cpSync(source, launcher, { recursive: true });
  const platform = path.join(temp, 'platform'); const bin = path.join(platform, 'bin'); mkdirSync(bin, { recursive: true });
  writeFileSync(path.join(platform, 'package.json'), JSON.stringify({ name: `cash-burst-${process.platform}-${process.arch}${process.platform === 'linux' ? '-gnu' : process.platform === 'win32' ? '-msvc' : ''}`, version: '0.1.0', files: ['bin'] }));
  writeFileSync(path.join(bin, binaryName()), '#!/usr/bin/env node\nconst a=process.argv.slice(2); if(a[0]==="--version"){console.log("cash-burst 0.1.0");}else if(a[0]==="exit"){process.exit(Number(a[1]));}else{console.log(JSON.stringify(a));}\n');
  chmodSync(path.join(bin, binaryName()), 0o755);
  const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm';
  const npx = process.platform === 'win32' ? 'npx.cmd' : 'npx';
  const launcherTarball = command(npm, ['pack', '--pack-destination', temp], { cwd: launcher });
  const platformTarball = command(npm, ['pack', '--pack-destination', temp], { cwd: platform });
  const work = path.join(temp, 'work with spaces'); mkdirSync(work); command(npm, ['init', '--yes'], { cwd: temp });
  command(npm, ['install', path.join(temp, launcherTarball), path.join(temp, platformTarball)], { cwd: temp });
  const direct = path.join(temp, 'node_modules', 'cash-burst', 'bin', 'cash-burst.js');
  const linked = path.join(temp, 'node_modules', '.bin', 'cash-burst');
  assert.equal(command(process.execPath, [direct, '--version'], { cwd: work }), 'cash-burst 0.1.0');
  assert.equal(command(process.execPath, [linked, '--version'], { cwd: work }), 'cash-burst 0.1.0');
  assert.equal(command(npx, ['--no-install', 'cash-burst', 'doctor', '--json'], { cwd: work }), '["doctor","--json"]');
  const failed = spawnSync(process.execPath, [linked, 'exit', '17'], { cwd: work, encoding: 'utf8' });
  assert.equal(failed.status, 17);
});

test('npx -y resolves the optional native package from a clean cache', { skip: process.platform === 'win32' }, async () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash burst npx registry '));
  let registry;
  try {
    const source = path.resolve(new URL('..', import.meta.url).pathname);
    const tarballs = path.join(temp, 'tarballs'); mkdirSync(tarballs);
    const npm = 'npm'; const npx = 'npx';
    const packageManifest = JSON.parse(readFileSync(path.join(source, 'package.json')));
    const launcherTarball = command(npm, ['pack', '--pack-destination', tarballs], { cwd: source });
    const packages = {
      'cash-burst': { name: 'cash-burst', manifest: packageManifest, tarball: { name: launcherTarball, path: path.join(tarballs, launcherTarball) } },
    };
    const native = target(); assert.ok(native);
    for (const name of Object.keys(packageManifest.optionalDependencies)) {
      const platform = name.slice('cash-burst-'.length);
      const directory = path.join(temp, platform); cpSync(path.resolve(new URL(`../../platform/${platform}`, import.meta.url).pathname), directory, { recursive: true });
      if (name === native) {
        const bin = path.join(directory, 'bin'); mkdirSync(bin, { recursive: true });
        writeFileSync(path.join(bin, binaryName()), '#!/usr/bin/env node\nconsole.log(JSON.stringify(process.argv.slice(2)));\n'); chmodSync(path.join(bin, binaryName()), 0o755);
      }
      const tarball = command(npm, ['pack', '--pack-destination', tarballs], { cwd: directory });
      packages[name] = { name, manifest: JSON.parse(readFileSync(path.join(directory, 'package.json'))), tarball: { name: tarball, path: path.join(tarballs, tarball) } };
    }
    registry = await localRegistry(packages);
    const work = path.join(temp, 'empty work'); mkdirSync(work);
    const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.toLowerCase().startsWith('npm_')));
    Object.assign(env, { npm_config_registry: registry.url, npm_config_cache: path.join(temp, 'cache'), npm_config_userconfig: path.join(temp, 'npmrc'), npm_config_audit: 'false', npm_config_fund: 'false' });
    assert.equal(await commandAsync(npx, ['-y', 'cash-burst', 'install', '--client', 'codex'], { cwd: work, env }), '["install","--client","codex"]');
  } finally {
    if (registry) await registry.close();
    rmSync(temp, { recursive: true, force: true });
  }
});

test('package metadata, plugin, and skill have the public contract', () => {
  const root = new URL('..', import.meta.url);
  const packageJson = JSON.parse(readFileSync(new URL('package.json', root)));
  assert.equal(packageJson.engines.node, '>=20');
  assert.equal(packageJson.license, 'MIT');
  assert.equal(packageJson.files.includes('LICENSE'), true);
  assert.deepEqual(Object.keys(packageJson.scripts), ['test']);
  assert.equal(Object.values(packageJson.optionalDependencies).every((v) => v === packageJson.version), true);
  const plugin = JSON.parse(readFileSync(new URL('.codex-plugin/plugin.json', root)));
  assert.equal(plugin.version, packageJson.version); assert.deepEqual(plugin.hooks, {}); assert.equal(plugin.skills, './skills/');
  assert.match(readFileSync(new URL('skills/cash-burst-setup/SKILL.md', root), 'utf8'), /^---\nname: cash-burst-setup\n/m);
});

test('assembler writes stable manifest and checksums from an explicit binary', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash-burst assembler '));
  const binary = path.join(temp, 'cash-burst'); writeFileSync(binary, elf(62));
  const root = path.resolve(new URL('../../..', import.meta.url).pathname);
  const first = assemble({ pairs: [{ triple: 'x86_64-unknown-linux-gnu', binary }], out: path.join(temp, 'one'), root });
  const second = assemble({ pairs: [{ triple: 'x86_64-unknown-linux-gnu', binary }], out: path.join(temp, 'two'), root });
  assert.deepEqual(first, second);
  assert.equal(verify(path.join(temp, 'one')).version, '0.1.0');
  assert.match(readFileSync(path.join(temp, 'one', 'SHA256SUMS'), 'utf8'), /^\w{64}  cash-burst-linux-x64-gnu-0\.1\.0\.tgz\n\w{64}  cash-burst-0\.1\.0\.tgz\n$/);
});

test('assembler parses repeated target/binary pairs and rejects incomplete pairs', () => {
  assert.deepEqual(args(['--target', 'x86_64-unknown-linux-gnu', '--binary', '/a path/bin', '--out', 'out dir']), { pairs: [{ triple: 'x86_64-unknown-linux-gnu', binary: '/a path/bin' }], out: 'out dir' });
  assert.throws(() => args(['--target', 'x86_64-unknown-linux-gnu', '--binary']), /Usage/);
});

test('checksum verification rejects modified tarballs', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash-burst checksum '));
  const binary = path.join(temp, 'cash-burst'); writeFileSync(binary, elf(62));
  const root = path.resolve(new URL('../../..', import.meta.url).pathname);
  const out = path.join(temp, 'out'); const manifest = assemble({ pairs: [{ triple: 'x86_64-unknown-linux-gnu', binary }], out, root });
  appendFileSync(path.join(out, manifest.artifacts[0].tarball), 'corrupt');
  assert.throws(() => verify(out), /checksum mismatch/);
});

test('assembler structurally validates Mach-O, ELF, and PE fixtures', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash-burst formats '));
  const cases = [
    ['aarch64-apple-darwin', mach(0x0100000c), mach(0x01000007)],
    ['x86_64-apple-darwin', mach(0x01000007), mach(0x0100000c)],
    ['aarch64-unknown-linux-gnu', elf(183), elf(62)],
    ['x86_64-unknown-linux-gnu', elf(62), elf(183)],
    ['x86_64-unknown-linux-musl', elf(62), elf(183)],
    ['x86_64-pc-windows-msvc', pe(), pe(0xaa64)],
  ];
  for (const [triple, good, bad] of cases) {
    assert.doesNotThrow(() => assertFormat(binary(temp, `${triple}-good`, good), triple));
    assert.throws(() => assertFormat(binary(temp, `${triple}-wrong`, bad), triple), /does not match/);
    assert.throws(() => assertFormat(binary(temp, `${triple}-corrupt`, Buffer.alloc(1)), triple), /truncated|not a/);
  }
  const fat = fatMach([{ cpu: 0x0100000c, offset: 0x100, data: mach(0x0100000c), align: 8 }]);
  assert.doesNotThrow(() => assertFormat(binary(temp, 'fat-arm', fat), 'aarch64-apple-darwin'));
  assert.throws(() => assertFormat(binary(temp, 'fat-missing', fat), 'x86_64-apple-darwin'), /lacks CPU/);

  const truncatedMach = mach(0x0100000c).subarray(0, 31);
  const badCommands = mach(0x0100000c); badCommands.writeUInt32LE(1, 20);
  const truncatedElf = elf(62).subarray(0, 63);
  const badElfTable = elf(62); badElfTable.writeBigUInt64LE(100n, 32);
  const truncatedPe = pe().subarray(0, 0x80 + 24 + 111);
  const badPeSection = pe(); badPeSection.writeUInt32LE(0x300, 0x80 + 24 + 112 + 16);
  const badFatRange = fatMach([{ cpu: 0x0100000c, offset: 0x100, data: mach(0x0100000c), align: 8 }]); badFatRange.writeUInt32BE(0x1000, 8 + 12);
  const badFatAlignment = fatMach([{ cpu: 0x0100000c, offset: 0x100, data: mach(0x0100000c), align: 8 }]); badFatAlignment.writeUInt32BE(9, 8 + 16);
  const overlappingFat = fatMach([{ cpu: 0x0100000c, offset: 0x100, data: mach(0x0100000c), align: 8 }, { cpu: 0x0100000c, offset: 0x100, data: mach(0x0100000c), align: 8 }]);
  for (const [name, contents, triple] of [
    ['truncated-mach', truncatedMach, 'aarch64-apple-darwin'], ['bad-mach-commands', badCommands, 'aarch64-apple-darwin'],
    ['truncated-elf', truncatedElf, 'x86_64-unknown-linux-gnu'], ['bad-elf-table', badElfTable, 'x86_64-unknown-linux-gnu'],
    ['truncated-pe', truncatedPe, 'x86_64-pc-windows-msvc'], ['bad-pe-section', badPeSection, 'x86_64-pc-windows-msvc'],
    ['bad-fat-range', badFatRange, 'aarch64-apple-darwin'], ['bad-fat-alignment', badFatAlignment, 'aarch64-apple-darwin'], ['overlapping-fat', overlappingFat, 'aarch64-apple-darwin'],
  ]) assert.throws(() => assertFormat(binary(temp, name, contents), triple), /truncated|invalid|out-of-range|overlapping/);
});

test('publish preflight rejects conflicts and retry skips exact existing packages', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash-burst publish '));
  const out = path.join(temp, 'out'); const root = path.resolve(new URL('../../..', import.meta.url).pathname);
  const manifest = assemble({ pairs: [{ triple: 'x86_64-unknown-linux-gnu', binary: binary(temp, 'cash burst', elf(62)) }], out, root });
  const registry = new Map(); const calls = [];
  const runner = (argv) => {
    calls.push(argv); const [command, spec] = argv;
    if (command === 'view') { const [name] = spec.split('@'); return registry.has(name) ? { status: 0, stdout: JSON.stringify(registry.get(name)) } : { status: 1, stderr: 'E404' }; }
    if (command === 'publish') { const artifact = manifest.artifacts.find((a) => argv[1].endsWith(a.tarball)); registry.set(artifact.package, artifact.integrity); return { status: 0, stdout: '' }; }
    throw new Error(`unexpected npm command ${command}`);
  };
  registry.set(manifest.artifacts[0].package, 'sha512-not-the-local-tarball');
  assert.throws(() => publish({ out, runner }), /registry conflict/);
  assert.equal(calls.some((call) => call[0] === 'publish'), false);
  calls.length = 0; registry.clear();
  for (const artifact of manifest.artifacts) registry.set(artifact.package, artifact.integrity);
  const state = publish({ out, runner });
  assert.equal(calls.some((call) => call[0] === 'publish'), false);
  assert.equal(Object.values(state.packages).every((entry) => entry.status === 'verified-existing'), true);
});

test('release metadata requires an exact tag matching every package version', () => {
  const root = path.resolve(new URL('../../..', import.meta.url).pathname);
  assert.equal(verifyReleaseMetadata('v0.1.0', root), '0.1.0');
  assert.throws(() => verifyReleaseMetadata('v0.1.1', root), /tag\/Cargo\/npm version mismatch/);
  assert.throws(() => verifyReleaseMetadata('release-0.1.0', root), /exact v<version> tag/);
});
