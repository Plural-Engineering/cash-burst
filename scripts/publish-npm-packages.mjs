#!/usr/bin/env node
/** Publish a verified manifest with explicit, resumable per-package state. */
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
import { verify } from './build-npm-packages.mjs';

const runNpm = (args) => spawnSync('npm', args, { encoding: 'utf8' });
const metadata = (name, version, runner = runNpm) => {
  const result = runner(['view', `${name}@${version}`, 'dist.integrity', '--json']);
  if (result.status === 1 && /\bE404\b|404 Not Found/.test(`${result.stderr}\n${result.stdout}`)) return null;
  if (result.status !== 0) throw new Error(`registry lookup failed for ${name}@${version}: ${result.stderr || result.stdout}`.trim());
  try { return JSON.parse(result.stdout); } catch { throw new Error(`registry returned invalid metadata for ${name}@${version}`); }
};
const same = (artifact, published) => published === artifact.integrity;
export function publish({ out = 'dist', runner = runNpm, recovery = path.join(out, 'publish-recovery.json') } = {}) {
  const manifest = verify(out);
  const artifacts = [...manifest.artifacts].sort((a, b) => Number(a.package === 'cash-burst') - Number(b.package === 'cash-burst') || a.package.localeCompare(b.package));
  const recoveryState = existsSync(recovery) ? JSON.parse(readFileSync(recovery, 'utf8')) : { schema_version: 1, version: manifest.version, packages: {} };
  if (recoveryState.version !== manifest.version) throw new Error('recovery manifest version differs from release manifest');
  const state = (artifact, status) => { recoveryState.packages[artifact.package] = { version: manifest.version, tarball: artifact.tarball, integrity: artifact.integrity, status }; writeFileSync(recovery, `${JSON.stringify(recoveryState, null, 2)}\n`); };

  // Preflight every package before any registry mutation.
  const existing = new Map(artifacts.map((artifact) => [artifact.package, metadata(artifact.package, manifest.version, runner)]));
  for (const artifact of artifacts) if (existing.get(artifact.package) !== null && !same(artifact, existing.get(artifact.package))) throw new Error(`registry conflict for ${artifact.package}@${manifest.version}: integrity differs`);
  for (const artifact of artifacts) state(artifact, existing.get(artifact.package) === null ? 'pending' : 'verified-existing');
  for (const artifact of artifacts) {
    if (existing.get(artifact.package) !== null) continue;
    const result = runner(['publish', path.join(out, artifact.tarball), '--provenance', '--access', 'public']);
    if (result.status !== 0) throw new Error(`publish failed for ${artifact.package}: ${result.stderr || result.stdout}`.trim());
    const published = metadata(artifact.package, manifest.version, runner);
    if (published === null || !same(artifact, published)) throw new Error(`post-publish integrity verification failed for ${artifact.package}@${manifest.version}`);
    state(artifact, 'published-and-verified');
  }
  return recoveryState;
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try { console.log(JSON.stringify(publish({ out: process.argv[2] ?? 'dist' }), null, 2)); }
  catch (error) { console.error(`cash-burst npm publish: ${error.message}`); process.exitCode = 1; }
}
