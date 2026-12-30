import assert from 'node:assert/strict';
import test from 'node:test';
import { run, signal } from './worker.js';

const at = (text) => Date.parse(text);
const releases = ['2027-01-08T13:30:00Z'];

test('発表のあとの決まった分だけに送る', () => {
  assert.equal(signal(at('2027-01-08T13:30:00Z'), releases), null);
  assert.deepEqual(signal(at('2027-01-08T13:31:00Z'), releases), { results: 'true' });
  assert.deepEqual(signal(at('2027-01-08T13:33:20Z'), releases), { results: 'true' });
  assert.equal(signal(at('2027-01-08T13:32:00Z'), releases), null);
  assert.equal(signal(at('2027-01-08T13:29:00Z'), releases), null);
  assert.deepEqual(signal(at('2027-01-09T21:17:00Z'), releases), {}, '毎日の確認');
});

async function withFetch(list, dispatch, body) {
  const original = globalThis.fetch, sent = [];
  globalThis.fetch = async (url, options) => {
    if (url.endsWith('releases.json')) return list();
    sent.push(options);
    return new Response(null, { status: dispatch });
  };
  try { await body(sent); } finally { globalThis.fetch = original; }
}

test('GitHub に合図を送る', () => withFetch(() => Response.json({ releases }), 204, async (sent) => {
  await run(at('2027-01-08T13:32:00Z'), { GITHUB_TOKEN: 't' });
  assert.equal(sent.length, 0);
  await run(at('2027-01-08T13:31:00Z'), { GITHUB_TOKEN: 't' });
  assert.equal(sent[0].headers.Authorization, 'Bearer t');
  assert.deepEqual(JSON.parse(sent[0].body), { ref: 'main', inputs: { results: 'true' } });
}));

test('一覧が読めなくても毎日の確認は送り、失敗を記録に残す', () => withFetch(() => new Response('', { status: 500 }), 204, async (sent) => {
  await assert.rejects(run(at('2027-01-09T21:17:00Z'), { GITHUB_TOKEN: 't' }), /500/);
  assert.equal(sent.length, 1);
}));

test('断られたら失敗にする。キーは出さない', () => withFetch(() => Response.json({ releases }), 401, async () => {
  await assert.rejects(run(at('2027-01-08T13:31:00Z'), { GITHUB_TOKEN: 'secret' }), (e) => /401/.test(e.message) && !/secret/.test(e.message));
}));
