import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdtempSync, writeFileSync, appendFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { binaryName, detectLibc, run, SUPPORTED_TARGETS, target } from '../bin/cash-burst.js';
import { args, assemble, verify } from '../../../scripts/build-npm-packages.mjs';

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

test('package metadata, plugin, and skill have the public contract', () => {
  const root = new URL('..', import.meta.url);
  const packageJson = JSON.parse(readFileSync(new URL('package.json', root)));
  assert.equal(packageJson.engines.node, '>=20');
  assert.deepEqual(Object.keys(packageJson.scripts), ['test']);
  assert.equal(Object.values(packageJson.optionalDependencies).every((v) => v === packageJson.version), true);
  const plugin = JSON.parse(readFileSync(new URL('.codex-plugin/plugin.json', root)));
  assert.equal(plugin.version, packageJson.version); assert.deepEqual(plugin.hooks, {}); assert.equal(plugin.skills, './skills/');
  assert.match(readFileSync(new URL('skills/cash-burst-setup/SKILL.md', root), 'utf8'), /^---\nname: cash-burst-setup\n/m);
});

test('assembler writes stable manifest and checksums from an explicit binary', () => {
  const temp = mkdtempSync(path.join(tmpdir(), 'cash-burst assembler '));
  const binary = path.join(temp, 'cash-burst'); writeFileSync(binary, Buffer.from([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1, 0]));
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
  const binary = path.join(temp, 'cash-burst'); writeFileSync(binary, Buffer.from([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1, 0]));
  const root = path.resolve(new URL('../../..', import.meta.url).pathname);
  const out = path.join(temp, 'out'); const manifest = assemble({ pairs: [{ triple: 'x86_64-unknown-linux-gnu', binary }], out, root });
  appendFileSync(path.join(out, manifest.artifacts[0].tarball), 'corrupt');
  assert.throws(() => verify(out), /checksum mismatch/);
});
