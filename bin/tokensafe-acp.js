#!/usr/bin/env node

/**
 * ACP (Agent Client Protocol) entry point for editors that spawn a Node command.
 *
 * The protocol server itself is Python (tokensafe/acp/server.py): it owns the session
 * kernel, the tool guard and the permission prompts. This shim exists only so an
 * editor config can name a Node executable — it reuses the main launcher's
 * runtime resolution (system CPython, ~/.tokensafe/venv, then the pinned managed
 * runtime) and forwards stdio unchanged, so JSON-RPC never passes through JS.
 *
 *   tokensafe acp --print-command   # prints: node "/abs/path/bin/tokensafe-acp.js"
 */

const { spawn } = require('child_process');
const path = require('path');

const launcher = path.join(__dirname, 'tokensafe.js');

// Keep the editor's working directory: the engine treats cwd as the project
// root, and the package directory can be replaced by a reinstall while this
// process is still running.
const child = spawn(process.execPath, [launcher, 'acp', ...process.argv.slice(2)], {
  stdio: 'inherit',
  cwd: process.cwd(),
  env: process.env,
});

child.on('error', (err) => {
  console.error(`❌ TokenSafe ACP: failed to start the engine: ${err.message}`);
  process.exit(1);
});

child.on('exit', (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code === null ? 1 : code);
});
