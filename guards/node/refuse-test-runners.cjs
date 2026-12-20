const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const runners = new Set(['jest', 'jest.js', 'vitest', 'vitest.mjs', 'mocha', '_mocha', 'playwright']);
const packagePath = /\/node_modules\/(?:jest|jest-cli|vitest|mocha|@playwright\/test)\//;

function realpathOrOriginal(filename) {
  try {
    return fs.realpathSync.native(filename);
  } catch {
    return filename;
  }
}

function isTestRunner(entry) {
  const script = path.resolve(entry);
  const resolved = realpathOrOriginal(script);
  if (resolved.includes('/node_modules/jest-worker/')) {
    return false;
  }
  return runners.has(path.basename(script)) || runners.has(path.basename(resolved)) ||
    packagePath.test(script) || packagePath.test(resolved);
}

function locallyAllowed() {
  try {
    // Worker jails can replace HOME. Use the account home for both exceptions.
    const home = os.userInfo().homedir;
    const crm = realpathOrOriginal(path.join(home, 'develop', 'NeolaDental', 'call-crm'));
    const cwd = realpathOrOriginal(process.cwd());
    if (cwd === crm || cwd.startsWith(crm + path.sep)) {
      return true;
    }

    const marker = fs.statSync(path.join(home, '.claude', 'mini-heavy-ok'));
    const ageMs = Date.now() - marker.mtimeMs;
    return marker.isFile() && ageMs >= 0 && ageMs < 4 * 60 * 60 * 1000;
  } catch {
    return false;
  }
}

if (process.argv[1] && os.hostname().split('.')[0].toLowerCase().startsWith('mac-mini-2') &&
    isTestRunner(process.argv[1]) && !locallyAllowed()) {
  try {
    fs.writeSync(2, 'mini-suite-guard: test suites do not run on the Mac mini. ' +
      'Use: suite-dispatch --mem 12G <repo> -- <command>  (or CI). ' +
      'Override only by Felix: touch ~/.claude/mini-heavy-ok\n');
  } finally {
    process.exit(3);
  }
}
