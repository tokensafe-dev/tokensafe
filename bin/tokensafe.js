#!/usr/bin/env node

/**
 * TokenSafe - Universal Node.js CLI & MCP Launcher
 * Works with `npx tokensafe [command]` or global `tokensafe [command]`
 */

const { spawn, spawnSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');
const crypto = require('crypto');
const https = require('https');

const ROOT_DIR = path.resolve(__dirname, '..');
const args = process.argv.slice(2);

const TOKENSAFE_HOME = process.env.TOKENSAFE_HOME
  ? path.resolve(process.env.TOKENSAFE_HOME)
  : path.join(os.homedir(), '.tokensafe');
const VENV_DIR = path.join(TOKENSAFE_HOME, 'venv');
const RUNTIME_ROOT = path.join(TOKENSAFE_HOME, 'runtime');
const MANIFEST_PATH = path.join(__dirname, 'python-runtime.json');
const MIN_PYTHON = [3, 10];

// Only `cryptography` is required: license verification imports it on every
// guarded call. tree-sitter grammars and Pillow are accelerators - the AST
// backend falls back to stdlib heuristics when they are missing.
const REQUIRED_DEPS = ['cryptography>=49.0.0'];
const OPTIONAL_DEPS = [
  'tree-sitter>=0.23',
  'tree-sitter-python',
  'tree-sitter-javascript',
  'tree-sitter-typescript',
  'tree-sitter-go',
  'tree-sitter-rust',
  'tree-sitter-java',
  'tree-sitter-php',
  'tree-sitter-kotlin',
  'tree-sitter-c-sharp',
  'tree-sitter-c',
  'tree-sitter-cpp',
  'tree-sitter-ruby',
  'tree-sitter-swift',
  'Pillow>=13.0.0; python_version >= "3.11"',
  'tomli>=2.0.1; python_version < "3.11"'
];

/** The manifest is the single source of truth; the array above is the fallback
 * for an older runtime pin that has no optional_deps. */
function optionalDeps() {
  try {
    const manifest = loadManifest();
    if (Array.isArray(manifest.optional_deps) && manifest.optional_deps.length) {
      return manifest.optional_deps;
    }
  } catch (_) {
    /* fall back to the pinned copy */
  }
  return OPTIONAL_DEPS;
}

function note(message) {
  console.error(`⚡ TokenSafe: ${message}`);
}

function fail(message) {
  console.error(`\n❌ ${message}\n`);
  process.exit(1);
}

function loadManifest() {
  try {
    return JSON.parse(fs.readFileSync(MANIFEST_PATH, 'utf8'));
  } catch (_) {
    return null;
  }
}

function venvPythonPath() {
  return process.platform === 'win32'
    ? path.join(VENV_DIR, 'Scripts', 'python.exe')
    : path.join(VENV_DIR, 'bin', 'python3');
}

/**
 * Returns the interpreter's own path when it is a usable CPython >= 3.10,
 * optionally requiring importable runtime dependencies. null otherwise.
 *
 * `command` is a name, a path, or an argv prefix for the Windows `py` launcher.
 */
function probePython(command, requireDeps) {
  const argv = Array.isArray(command) ? command : [command];
  const imports = requireDeps ? 'import sys, cryptography' : 'import sys';
  const probe = `${imports}; assert sys.version_info >= (${MIN_PYTHON[0]}, ${MIN_PYTHON[1]}); print(sys.executable)`;
  try {
    const res = spawnSync(argv[0], [...argv.slice(1), '-c', probe], { encoding: 'utf-8', stdio: 'pipe', timeout: 20000 });
    if (res.status !== 0) return null;
    return (res.stdout || '').trim() || argv[0];
  } catch (_) {
    return null;
  }
}

/**
 * Interpreters to try, most specific first.
 *
 * The venv this launcher owns comes first, then the PATH names. On Windows the
 * python.org installer can leave python.exe off PATH while `py` (the launcher)
 * lands in C:\Windows regardless, so `py -3` is probed too: without it a
 * perfectly good CPython is skipped and the 47 MB managed runtime downloads for
 * nothing.
 */
function pythonCandidates() {
  const candidates = [];
  const venvPy = venvPythonPath();
  if (fs.existsSync(venvPy)) candidates.push([venvPy]);
  candidates.push(['python3'], ['python']);
  if (process.platform === 'win32') candidates.push(['py', '-3']);
  return candidates;
}

function moduleAvailable(cmd, name) {
  try {
    return spawnSync(cmd, ['-c', `import ${name}`], { stdio: 'pipe', timeout: 20000 }).status === 0;
  } catch (_) {
    return false;
  }
}

function pipInstall(python, packages, extraArgs) {
  if (!packages.length) return true;
  const res = spawnSync(
    python,
    ['-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', '--no-warn-script-location', ...(extraArgs || []), ...packages],
    { encoding: 'utf-8', stdio: 'pipe', timeout: 900000 }
  );
  return res.status === 0;
}

/**
 * Installs dependencies for an interpreter that exists but lacks them.
 * `isolated` targets the interpreter's own prefix (managed runtime / venv),
 * otherwise pip --user keeps the system interpreter untouched.
 */
function installDeps(python, isolated) {
  const scope = isolated ? [] : ['--user'];
  if (!pipInstall(python, REQUIRED_DEPS, scope)) {
    if (!probePython(python, true)) return false;
  }
  if (!pipInstall(python, optionalDeps(), scope)) {
    // One unsatisfiable spec used to take the whole batch with it: every
    // grammar listed after it was skipped even though it would have
    // installed. Retry per package so a bad marker costs one accelerator.
    const failed = optionalDeps().filter((pkg) => !pipInstall(python, [pkg], scope));
    note(
      failed.length
        ? `optional accelerators not installed (${failed.join(', ')}) — stdlib fallbacks stay active`
        : 'optional accelerators installed after a per-package retry'
    );
  }
  return probePython(python, true) !== null;
}

function bootstrapDependencies(basePython) {
  note('installing Python dependencies (cryptography, tree-sitter grammars)...');
  if (installDeps(basePython, false)) return basePython;

  // PEP 668 externally-managed environments (macOS Homebrew, modern Ubuntu)
  // reject --user installs; fall back to a private venv.
  fs.mkdirSync(path.dirname(VENV_DIR), { recursive: true });
  const venvPy = venvPythonPath();
  if (!fs.existsSync(venvPy)) {
    const mk = spawnSync(basePython, ['-m', 'venv', VENV_DIR], { encoding: 'utf-8', stdio: 'pipe', timeout: 300000 });
    if (mk.status !== 0) return null;
  }
  return installDeps(venvPy, true) ? venvPy : null;
}

function platformKey() {
  const arch = process.arch === 'arm64' ? 'arm64' : process.arch === 'x64' ? 'x64' : null;
  if (!arch) return null;
  if (process.platform === 'darwin') return `darwin-${arch}`;
  if (process.platform === 'win32') return arch === 'x64' ? 'win32-x64' : arch === 'arm64' ? 'win32-arm64' : null;
  if (process.platform === 'linux') {
    if (!hasGlibc()) return null; // Alpine/musl: no compatible build pinned
    return arch === 'x64' ? 'linux-x64' : arch === 'arm64' ? 'linux-arm64' : null;
  }
  return null;
}

function hasGlibc() {
  try {
    const report = process.report && process.report.getReport ? process.report.getReport() : null;
    if (report && report.header) return Boolean(report.header.glibcVersionRuntime);
  } catch (_) {
    /* fall through */
  }
  try {
    return fs.existsSync('/lib/ld-linux-x86-64.so.2') || fs.existsSync('/lib/ld-linux-aarch64.so.1');
  } catch (_) {
    return false;
  }
}

const RUNTIME_PYTHON_LAYOUT = [
  ['python', 'bin', 'python3'],
  ['python', 'bin', 'python'],
  ['python', 'python.exe'],
  ['bin', 'python3'],
  ['python3']
];

/** Removes runtime directories this launcher created for an older pin.
 *
 * Opt-in: a running MCP server may still execute from an older runtime, and
 * agent configs embed its absolute interpreter path until the next repair.
 * Deleting it under a live session is how an upgrade breaks a working host.
 */
function pruneStaleRuntimes(keepDir) {
  if (process.env.TOKENSAFE_PRUNE_RUNTIMES !== '1') return;
  try {
    for (const entry of fs.readdirSync(RUNTIME_ROOT)) {
      const candidate = path.join(RUNTIME_ROOT, entry);
      if (candidate === keepDir) continue;
      if (!fs.existsSync(path.join(candidate, '.complete'))) continue;
      if (fs.statSync(candidate).isDirectory()) fs.rmSync(candidate, { recursive: true, force: true });
    }
  } catch (_) {
    /* best effort */
  }
}

function findRuntimePython(dir) {
  for (const parts of RUNTIME_PYTHON_LAYOUT) {
    const candidate = path.join(dir, ...parts);
    if (fs.existsSync(candidate)) return candidate;
  }
  return null;
}

function sha256File(file) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha256');
    const stream = fs.createReadStream(file);
    stream.on('error', reject);
    stream.on('data', (chunk) => hash.update(chunk));
    stream.on('end', () => resolve(hash.digest('hex')));
  });
}

function download(url, dest, expectedSize, redirects) {
  const hops = redirects || 0;
  return new Promise((resolve, reject) => {
    const request = https.get(url, { headers: { 'user-agent': 'tokensafe-launcher' }, timeout: 120000 }, (res) => {
      if ([301, 302, 303, 307, 308].includes(res.statusCode)) {
        res.resume();
        if (hops >= 6 || !res.headers.location) return reject(new Error('too many redirects'));
        return download(res.headers.location, dest, expectedSize, hops + 1).then(resolve, reject);
      }
      if (res.statusCode !== 200) {
        res.resume();
        return reject(new Error(`HTTP ${res.statusCode} for ${url}`));
      }

      const total = Number(res.headers['content-length'] || expectedSize || 0);
      let received = 0;
      let lastReported = -1;
      const out = fs.createWriteStream(dest);

      res.on('data', (chunk) => {
        received += chunk.length;
        if (total > 0 && process.stderr.isTTY) {
          const pct = Math.floor((received / total) * 100);
          if (pct >= lastReported + 10) {
            lastReported = pct;
            const mb = (n) => Math.round(n / 1048576);
            process.stderr.write(`\r⚡ TokenSafe: downloading managed CPython... ${pct}% (${mb(received)}/${mb(total)} MB)`);
          }
        }
      });
      res.pipe(out);
      res.on('error', reject);
      out.on('error', reject);
      out.on('finish', () => {
        if (process.stderr.isTTY && total > 0) process.stderr.write('\r\x1b[K');
        resolve(received);
      });
    });
    request.on('timeout', () => request.destroy(new Error('download timed out')));
    request.on('error', reject);
  });
}

function ensurePrivateDir(dirPath) {
  const absDir = path.resolve(dirPath);
  if (fs.existsSync(absDir)) {
    const st = fs.lstatSync(absDir);
    if (st.isSymbolicLink()) {
      throw new Error(`tools_directory_not_private: directory must not be a symlink (${absDir})`);
    }
    if (!st.isDirectory()) {
      throw new Error(`tools_directory_not_private: path exists and is not a directory (${absDir})`);
    }
    if (process.platform !== 'win32' && typeof process.getuid === 'function') {
      if (st.uid !== process.getuid()) {
        throw new Error(`tools_directory_not_private: directory owned by uid ${st.uid}, expected ${process.getuid()} (${absDir})`);
      }
      if ((st.mode & 0o022) !== 0) {
        throw new Error(`tools_directory_not_private: directory is writable by group/others (${absDir})`);
      }
    }
    return absDir;
  }
  const parent = path.dirname(absDir);
  if (parent && parent !== absDir && !fs.existsSync(parent)) {
    fs.mkdirSync(parent, { recursive: true });
  }
  if (parent && fs.existsSync(parent) && fs.lstatSync(parent).isSymbolicLink()) {
    throw new Error(`tools_directory_not_private: parent directory must not be a symlink (${parent})`);
  }
  fs.mkdirSync(absDir, { recursive: true, mode: 0o700 });
  if (process.platform !== 'win32') {
    fs.chmodSync(absDir, 0o700);
  }
  return absDir;
}

function validateTarArchive(archivePath, maxFiles, maxBytes) {
  const fileCap = maxFiles || 20000;
  const byteCap = maxBytes || 1073741824;
  const dir = path.dirname(archivePath);
  const res = spawnSync('tar', ['-tvzf', path.basename(archivePath)], {
    cwd: dir,
    encoding: 'utf-8',
    stdio: 'pipe',
    timeout: 120000,
    maxBuffer: 32 * 1024 * 1024,
  });
  if (res.status !== 0) {
    const detail = ((res.stderr || '') || (res.error && res.error.message) || '').trim();
    throw new Error(`archive_unsafe: cannot inspect archive${detail ? `: ${detail}` : ''}`);
  }
  const lines = (res.stdout || '').split(/\r?\n/).filter((l) => l.trim().length > 0);
  if (lines.length > fileCap) {
    throw new Error(`archive_unsafe: archive contains ${lines.length} entries (limit ${fileCap})`);
  }
  let totalBytes = 0;
  for (const line of lines) {
    const typeChar = line[0];
    if (typeChar === 'c' || typeChar === 'b' || typeChar === 'p' || typeChar === 'h') {
      throw new Error(`archive_unsafe: disallowed device/fifo/hardlink entry (${line.slice(0, 80)})`);
    }
    // Extract member path preserving spaces (skip metadata columns through timestamp/time).
    const arrowIdx = typeChar === 'l' ? line.lastIndexOf(' -> ') : -1;
    const beforeArrow = arrowIdx >= 0 ? line.slice(0, arrowIdx) : line;
    const parts = beforeArrow.trim().split(/\s+/);
    const timeMatch = beforeArrow.match(/\s\d{1,2}:\d{2}(?::\d{2})?\s+(.*)$/);
    const memberName = (timeMatch ? timeMatch[1] : (parts[parts.length - 1] || '')).trim();
    const norm = memberName.replace(/\\/g, '/');
    if (norm.startsWith('/') || /^[A-Za-z]:/.test(norm) || norm.split('/').includes('..')) {
      throw new Error(`archive_unsafe: unsafe archive path (${memberName})`);
    }
    if (typeChar === 'l' && arrowIdx >= 0) {
      const target = line.slice(arrowIdx + 4).trim().replace(/\\/g, '/');
      if (!target || target.startsWith('/') || /^[A-Za-z]:/.test(target)) {
        throw new Error(`archive_unsafe: symlink points to absolute target (${memberName} -> ${target})`);
      }
      const joined = path.posix.normalize(path.posix.join(path.posix.dirname(norm), target));
      if (joined === '..' || joined.startsWith('../')) {
        throw new Error(`archive_unsafe: symlink escapes archive root (${memberName} -> ${target})`);
      }
    }
    if (typeChar === '-') {
      // Standard ls-like tar -tv output puts size in digits before date/name.
      for (let i = 2; i < parts.length - 1; i++) {
        if (/^\d+$/.test(parts[i])) {
          totalBytes += Number(parts[i]);
          break;
        }
      }
      if (totalBytes > byteCap) {
        throw new Error(`archive_unsafe: archive uncompressed size exceeds ${byteCap} bytes`);
      }
    }
  }
}

function extractArchive(archive, destDir) {
  ensurePrivateDir(path.dirname(destDir));
  if (fs.existsSync(destDir) && fs.lstatSync(destDir).isSymbolicLink()) {
    throw new Error(`tools_directory_not_private: destination must not be a symlink (${destDir})`);
  }
  fs.mkdirSync(destDir, { recursive: true, mode: 0o700 });
  // Windows: GNU tar (the one Git for Windows ships) reads `D:\...` as a remote
  // host and fails with "Cannot connect to D:". Copying the archive next to the
  // target and extracting it by relative name keeps the drive letter out of the
  // argument list, which works for both GNU tar and bsdtar.
  const localArchive = path.join(destDir, `.runtime${path.extname(archive) || '.tgz'}`);
  fs.copyFileSync(archive, localArchive);
  try {
    validateTarArchive(localArchive, 20000, 1073741824);
    const res = spawnSync('tar', ['-xzf', path.basename(localArchive)], {
      cwd: destDir,
      encoding: 'utf-8',
      stdio: 'pipe',
      timeout: 600000,
    });
    if (res.status !== 0) {
      const detail = ((res.stderr || '') || (res.error && res.error.message) || '').trim();
      throw new Error(`failed to extract the runtime archive${detail ? `: ${detail}` : ''}`);
    }
  } finally {
    try {
      fs.rmSync(localArchive, { force: true });
    } catch (_) {
      /* the extraction verdict matters more than the leftover */
    }
  }
}

async function provisionManagedRuntime(manifest, target, dir) {
  ensurePrivateDir(TOKENSAFE_HOME);
  ensurePrivateDir(RUNTIME_ROOT);
  const url = `${manifest.base_url}/${manifest.release}/${encodeURIComponent(target.asset)}`;
  const archive = path.join(RUNTIME_ROOT, `.${target.asset}.part`);

  note(`no Python 3.10+ found — provisioning managed CPython ${manifest.python} (~${Math.round((target.size || 0) / 1048576)} MB, one time)`);

  try {
    const received = await download(url, archive, target.size);
    if (target.size && received !== target.size) {
      throw new Error(`truncated download (${received} of ${target.size} bytes)`);
    }
    const digest = await sha256File(archive);
    if (digest.toLowerCase() !== target.sha256.toLowerCase()) {
      throw new Error(`SHA-256 mismatch for ${target.asset} (got ${digest}, expected ${target.sha256})`);
    }

    if (fs.existsSync(dir) && dir.startsWith(RUNTIME_ROOT + path.sep)) {
      fs.rmSync(dir, { recursive: true, force: true });
    }
    extractArchive(archive, dir);
    fs.writeFileSync(path.join(dir, '.complete'), `${target.sha256}\n${target.asset}\n`);

    const python = findRuntimePython(dir);
    if (!python) throw new Error('runtime archive did not contain a python interpreter');

    if (!probePython(python, false)) {
      throw new Error(`the downloaded interpreter does not run on this system (${platformKey()})`);
    }

    if (!probePython(python, true) && !installDeps(python, true)) {
      throw new Error('could not install cryptography into the managed runtime');
    }

    const grammars = moduleAvailable(python, 'tree_sitter')
      ? 'with tree-sitter grammars'
      : 'stdlib fallbacks only (tree-sitter unavailable)';
    pruneStaleRuntimes(dir);
    note(`managed CPython ${manifest.python} ready at ${python} — ${grammars}`);
    return python;
  } finally {
    try {
      if (fs.existsSync(archive)) fs.unlinkSync(archive);
    } catch (_) {
      /* best effort */
    }
  }
}

async function ensureManagedRuntime() {
  const manifest = loadManifest();
  if (!manifest) return null;

  const key = platformKey();
  const target = key && manifest.targets ? manifest.targets[key] : null;
  if (!target) {
    note(`no pinned CPython build for ${process.platform}-${process.arch}`);
    return null;
  }

  const dir = path.join(RUNTIME_ROOT, `${manifest.python}-${manifest.release}`);
  const marker = path.join(dir, '.complete');
  const existing = findRuntimePython(dir);
  if (existing && fs.existsSync(marker)) {
    let markerOk = false;
    try {
      markerOk = fs.readFileSync(marker, 'utf8').trim().split('\n')[0].toLowerCase() === target.sha256.toLowerCase();
    } catch (_) {
      markerOk = false;
    }
    if (markerOk && probePython(existing, false)) {
      if (!probePython(existing, true) && !installDeps(existing, true)) return null;
      return existing;
    }
  }

  if (String(process.env.TOKENSAFE_NO_DOWNLOAD || '').trim() === '1') {
    note('TOKENSAFE_NO_DOWNLOAD=1 — skipping the managed CPython download');
    return null;
  }

  try {
    return await provisionManagedRuntime(manifest, target, dir);
  } catch (err) {
    note(`managed runtime provisioning failed: ${err.message}`);
    return null;
  }
}

function printInstallGuidance() {
  console.error('\n❌ TokenSafe requires CPython 3.10+ and no managed runtime could be provisioned.');
  console.error('Install Python once, then re-run `tokensafe`:');
  console.error('  macOS:          brew install python3');
  console.error('  Debian/Ubuntu:  sudo apt-get install python3 python3-venv');
  console.error('  Fedora:         sudo dnf install python3');
  console.error('  Windows:        winget install Python.Python.3.12');
  console.error('  Any platform:   https://www.python.org/downloads/\n');
  console.error('Or point TokenSafe at an existing interpreter:');
  console.error('  TOKENSAFE_PYTHON=/path/to/python3 tokensafe\n');
  console.error('Managed runtime downloads can be disabled: TOKENSAFE_NO_DOWNLOAD=1\n');
}

async function findPython(options = {}) {
  const { allowProvision = true, requireDeps = true } = options;
  const pinned = (process.env.TOKENSAFE_PYTHON || '').trim();
  if (pinned) {
    const withDeps = probePython(pinned, true);
    if (withDeps) return withDeps;
    const bare = probePython(pinned, false);
    if (requireDeps && bare) {
      const bootstrapped = bootstrapDependencies(bare);
      if (bootstrapped) return bootstrapped;
    }
    if (!requireDeps && bare) return bare;
    fail(`TOKENSAFE_PYTHON=${pinned} is not a usable CPython ${MIN_PYTHON[0]}.${MIN_PYTHON[1]}+ with 'cryptography'.`);
  }

  // CI and support repros need the managed path even when the machine happens to
  // have a suitable CPython: without this the provisioner is never exercised on
  // the runners, which is exactly how a broken Linux/Windows archive ships.
  if ((process.env.TOKENSAFE_FORCE_MANAGED_RUNTIME || '').trim() === '1') {
    return allowProvision ? await ensureManagedRuntime() : null;
  }

  const candidates = pythonCandidates();

  if (!requireDeps) {
    // `help` only prints: a bare interpreter is enough, and a dependency
    // bootstrap there would turn a two-line reference into a pip install.
    for (const cmd of candidates) {
      const resolved = probePython(cmd, false);
      if (resolved) return resolved;
    }
    return allowProvision ? await ensureManagedRuntime() : null;
  }

  for (const cmd of candidates) {
    const resolved = probePython(cmd, true);
    if (resolved) return resolved;
  }
  for (const cmd of candidates) {
    const resolved = probePython(cmd, false);
    if (!resolved) continue;
    const bootstrapped = bootstrapDependencies(resolved);
    if (bootstrapped) return bootstrapped;
  }

  return allowProvision ? await ensureManagedRuntime() : null;
}

const firstArg = args[0] || '';
const wantsHelp = firstArg === 'help' || firstArg === '--help' || firstArg === '-h';

// The command reference lives in tokensafe/cli.py:_print_help(). This launcher used
// to carry its own copy and fell behind: `dev`, `inject`, `adapters` and
// `bench-oumv` were missing, so `tokensafe help` advertised a subset of the
// real dispatcher. Help is forwarded to the Python CLI now, so one list feeds
// both entrypoints. This fallback only prints when no interpreter exists yet.
function printHelpFallback() {
  console.log(`
⚡ TokenSafe - Local-First AI Coding Guardrails & Context Optimizer
Website: https://tokensafe.dev
Docs:    https://tokensafe.dev/docs

The command reference is printed by the Python CLI, which is not available yet.
Install CPython ${MIN_PYTHON[0]}.${MIN_PYTHON[1]}+ once and rerun 'tokensafe help':
  macOS:          brew install python3
  Debian/Ubuntu:  sudo apt-get install python3 python3-venv
  Fedora:         sudo dnf install python3
  Windows:        winget install Python.Python.3.12

No interpreter at hand? The launcher can provision a pinned build on the first
real command (network required), or accept an existing one:
  TOKENSAFE_PYTHON=/path/to/python3 tokensafe help
`);
}

async function main() {
  // Help must never trigger the managed-runtime download: it is a print, not a
  // run. Probe what is already installed; the fallback covers the rest.
  const python = await findPython({ allowProvision: !wantsHelp, requireDeps: !wantsHelp });
  if (!python) {
    if (wantsHelp) {
      printHelpFallback();
      process.exit(0);
    }
    printInstallGuidance();
    process.exit(1);
  }

  const candidateTokensafe = path.join(ROOT_DIR, 'bin', 'tokensafe');
const candidateAgy = path.join(ROOT_DIR, 'bin', 'agy-tokens');
const scriptPath = fs.existsSync(candidateTokensafe) ? candidateTokensafe : candidateAgy;
if (!fs.existsSync(scriptPath)) {
  console.error(`Error: TokenSafe script not found at ${scriptPath}`);
  process.exit(1);
}

const scriptArgs = args.length === 0 ? ['install'] : args;

const child = spawn(python, [scriptPath, ...scriptArgs], {
  stdio: 'inherit',
  cwd: process.cwd(),
  env: {
    ...process.env,
    PYTHONPATH: ROOT_DIR + (process.env.PYTHONPATH ? path.delimiter + process.env.PYTHONPATH : '')
  }
});

child.on('error', (err) => {
  console.error(`TokenSafe: failed to launch Python CLI: ${err.message}`);
  process.exit(1);
});

  child.on('exit', (code, signal) => {
    if (signal) {
      process.kill(process.pid, signal);
    } else {
      process.exit(code || 0);
    }
  });
}

if (require.main === module) {
  main().catch((err) => {
    console.error(`TokenSafe: ${err && err.message ? err.message : err}`);
    process.exit(1);
  });
} else {
  module.exports = {
    TOKENSAFE_HOME,
    RUNTIME_ROOT,
    REQUIRED_DEPS,
    OPTIONAL_DEPS,
    loadManifest,
    platformKey,
    probePython,
    pythonCandidates,
    findRuntimePython,
    sha256File,
    installDeps,
    ensureManagedRuntime,
    findPython
  };
}
