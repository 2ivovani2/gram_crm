import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';

const audit = spawnSync('npm', ['audit', '--audit-level=high', '--json'], {
  encoding: 'utf8',
  stdio: ['ignore', 'pipe', 'inherit'],
});
if (audit.error) throw audit.error;

const { error, metadata, vulnerabilities } = JSON.parse(audit.stdout);
if (error || !metadata?.vulnerabilities || !vulnerabilities) {
  throw new Error('npm audit did not return a complete report');
}
if (audit.status === 0) {
  console.log('npm audit passed');
  process.exit(0);
}

// Temporary build-only exception. Revisit when upstream publishes a fix.
const advisory = 'https://github.com/advisories/GHSA-fc5q-39xc-vjpf';
const expires = Date.parse('2026-12-02T00:00:00Z');
const chain = new Set(['picomatch', 'fdir', 'tinyglobby', 'vite']);
const { packages } = JSON.parse(readFileSync('package-lock.json', 'utf8'));
const high = Object.entries(vulnerabilities).filter(([, entry]) =>
  entry.severity === 'high' || entry.severity === 'critical'
);

function reportsOnlyKnownAdvisory(name, seen = new Set()) {
  const entry = vulnerabilities[name];
  if (!chain.has(name) || !entry || seen.has(name) || entry.severity === 'critical' ||
      !entry.nodes?.length || !entry.nodes.every(path => packages[path]?.dev === true) ||
      !entry.via?.length) return false;
  const path = new Set([...seen, name]);
  return entry.via.every(cause => typeof cause === 'string'
    ? reportsOnlyKnownAdvisory(cause, path)
    : name === 'picomatch' && cause.name === 'picomatch' &&
      cause.severity === 'high' && cause.url === advisory);
}

if (audit.status === 1 && Date.now() < expires && packages['node_modules/picomatch']?.version === '4.0.5' &&
    high.length > 0 && high.length === metadata.vulnerabilities.high &&
    metadata.vulnerabilities.critical === 0 && high.every(([name]) => reportsOnlyKnownAdvisory(name))) {
  console.log('Temporary build-only exception for GHSA-fc5q-39xc-vjpf (expires 2026-12-02 UTC).');
} else {
  console.error(audit.stdout);
  process.exitCode = 1;
}
