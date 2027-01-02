const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const cli = path.resolve(__dirname, '../bin/drap.js');
function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'drap-local-config-fixture-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const home = path.join(root, 'home');
  fs.mkdirSync(home);
  const configDir = path.join(home, '.config', 'drap');
  const configFile = path.join(configDir, 'config.json');
  // Reject any attempt to execute processes or make network requests, even
  // if the application's exception handlers would otherwise swallow errors.
  const guard = path.join(root, 'readonly-guard.cjs');
  fs.writeFileSync(guard, `
    const forbidden = () => { process.stderr.write('Unexpected side effect in read-only fixture\\n'); process.exit(91); };
    for (const [name, methods] of [
      ['node:child_process', ['spawn','spawnSync','exec','execSync','execFile','execFileSync','fork']],
      ['node:http', ['request','get','createServer']], ['node:https', ['request','get','createServer']],
      ['node:net', ['connect','createConnection','createServer']], ['node:dgram', ['createSocket']],
    ]) for (const method of methods) require(name)[method] = forbidden;
    globalThis.fetch = forbidden;
  `);
  const queries = [['config'], ['config', 'liquid_glass'], ['config', 'water']];
  const query = args => {
    assert(queries.some(safe => JSON.stringify(safe) === JSON.stringify(args)));
    const result = spawnSync(process.execPath, ['--require', guard, cli, ...args], {
      cwd: home, env: { HOME: home, PATH: process.env.PATH || '/usr/bin:/bin' },
      encoding: 'utf8', timeout: 5000,
    });
    assert.equal(result.error, undefined);
    assert.notEqual(result.status, 91, result.stderr);
    return result;
  };
  const seed = raw => {
    fs.mkdirSync(configDir, { recursive: true });
    fs.writeFileSync(configFile, raw);
  };
  return { home, configDir, configFile, query, seed, queries };
}

test('inspection of missing configuration reports default off without creating files or directories', t => {
  const f = fixture(t);
  for (const args of f.queries) {
    const r = f.query(args);
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /DISABLED/);
    assert.deepEqual(fs.readdirSync(f.home), []);
  }
  fs.mkdirSync(path.join(f.home, '.config'));
  const sentinel = path.join(f.home, '.config', 'unrelated');
  fs.writeFileSync(sentinel, 'fictional unrelated data');
  assert.equal(f.query(['config']).status, 0);
  assert.equal(fs.existsSync(f.configDir), false);
  assert.equal(fs.readFileSync(sentinel, 'utf8'), 'fictional unrelated data');
});

test('read-only config reports explicit valid boolean and preserves unknown fields and source bytes', t => {
  const f = fixture(t);
  for (const [data, expected] of [[{liquid_glass:true,other:'fictional'},'ENABLED'], [{liquid_glass:false},'DISABLED'], [{other:'fictional'},'DISABLED']]) {
    const raw = JSON.stringify(data, null, 2) + '\n';
    f.seed(raw);
    for (const args of f.queries) {
      const r = f.query(args);
      assert.equal(r.status, 0, r.stderr);
      assert(r.stdout.includes(expected), r.stdout);
      assert.equal(fs.readFileSync(f.configFile, 'utf8'), raw);
      assert.deepEqual(fs.readdirSync(f.configDir), ['config.json']);
    }
  }
});

test('malformed JSON, invalid top-level shape and ambiguous non-boolean settings fail explicitly without writes', t => {
  const f = fixture(t);
  for (const raw of ['{broken', 'null', '[]', 'true', '"string"', '{"liquid_glass":"false"}', '{"liquid_glass":1}', '{"liquid_glass":null}', '{"liquid_glass":{}}']) {
    f.seed(raw);
    for (const args of f.queries) {
      const r = f.query(args);
      assert.equal(r.status, 1, r.stdout + r.stderr);
      assert.match(r.stderr, /invalid.*configuration|could not read.*configuration/i);
      assert.doesNotMatch(r.stderr, /TypeError|SyntaxError:\s|\n\s+at /);
      assert.doesNotMatch(r.stdout, /ENABLED|DISABLED/);
      assert.equal(fs.readFileSync(f.configFile, 'utf8'), raw);
      assert.deepEqual(fs.readdirSync(f.configDir), ['config.json']);
    }
  }
});
