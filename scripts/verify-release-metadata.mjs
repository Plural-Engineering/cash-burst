#!/usr/bin/env node
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const platforms = ['darwin-arm64', 'darwin-x64', 'linux-arm64-gnu', 'linux-x64-gnu', 'linux-x64-musl', 'win32-x64-msvc'];
const json = (file) => JSON.parse(readFileSync(file, 'utf8'));
export function verifyReleaseMetadata(tag, root = process.cwd()) {
  if (!/^v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(tag)) throw new Error(`release ref must be an exact v<version> tag: ${tag}`);
  const cargoToml = readFileSync(path.join(root, 'Cargo.toml'), 'utf8');
  const cargo = cargoToml.match(/^version\s*=\s*"([^"]+)"$/m)?.[1];
  const cargoLicense = cargoToml.match(/^license\s*=\s*"([^"]+)"$/m)?.[1];
  const launcher = json(path.join(root, 'packages/cash-burst/package.json'));
  if (!cargo || launcher.name !== 'cash-burst' || tag.slice(1) !== cargo || launcher.version !== cargo) throw new Error(`tag/Cargo/npm version mismatch: ${tag}/${cargo}/${launcher.version}`);
  if (cargoLicense !== 'MIT' || launcher.license !== 'MIT') throw new Error('Cargo and npm licenses must be MIT');
  if (Object.keys(launcher.optionalDependencies ?? {}).length !== platforms.length) throw new Error('root optional dependencies are incomplete');
  for (const platform of platforms) {
    const packageJson = json(path.join(root, 'packages/platform', platform, 'package.json'));
    if (packageJson.name !== `cash-burst-${platform}` || packageJson.version !== cargo || packageJson.license !== 'MIT' || launcher.optionalDependencies[packageJson.name] !== cargo) throw new Error(`platform metadata mismatch: ${platform}`);
  }
  return cargo;
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try { console.log(verifyReleaseMetadata(process.argv[2] ?? '', process.cwd())); }
  catch (error) { console.error(`cash-burst release metadata: ${error.message}`); process.exitCode = 1; }
}
