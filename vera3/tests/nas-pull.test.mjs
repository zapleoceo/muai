import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readdir, readFile, rm, unlink } from 'node:fs/promises';
import { join } from 'node:path';
import test from 'node:test';
import { deliver } from '../scripts/nas-pull.mjs';

test('partial transfer, lost receipt and consumed inbox never publish twice', async t => {
  const root = await mkdtemp(join(process.env.TMP, 'nas-test-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const state = join(root, 'state'), inbox = join(root, 'inbox');
  await mkdir(state);
  await mkdir(inbox);
  const job = { id: 5, torrent_url: 'https://releases.ubuntu.com/24.04/ubuntu-24.04-live-server-amd64.iso.torrent' };
  const broken = async function* () { yield Buffer.from('d'); throw Error('offline'); };
  await assert.rejects(deliver(job, state, inbox, async () => ({status: 200, body: broken()})));
  assert.deepEqual(await readdir(inbox), []);
  const body = Buffer.from('d4:infodee');
  assert.equal(await deliver(job, state, inbox, async () => new Response(body)), null);
  const target = join(inbox, 'vera-5.torrent');
  assert.deepEqual(await readFile(target), body);
  await unlink(target);
  assert.equal(await deliver(job, state, inbox, assert.fail), null);
  assert.deepEqual(await readdir(inbox), []);
  await unlink(join(state, '5.done'));
  assert.equal(await deliver(job, state, inbox, assert.fail), 'publication_uncertain');
});

test('official magnet uses local DS once even after a lost response', async t => {
  const state = await mkdtemp(join(process.env.TMP, 'nas-magnet-'));
  t.after(() => rm(state, { recursive: true, force: true }));
  const job = {id: 6, torrent_url: 'magnet:?xt=urn:btih:' + 'a'.repeat(40)};
  const previous = process.env.NAS_DS_SID_FILE;
  t.after(() => {
    if (previous === undefined) delete process.env.NAS_DS_SID_FILE;
    else process.env.NAS_DS_SID_FILE = previous;
  });
  delete process.env.NAS_DS_SID_FILE;
  assert.equal(await deliver(job, state, state, assert.fail), 'ds_unavailable');
  const { writeFile } = await import('node:fs/promises');
  process.env.NAS_DS_SID_FILE = join(state, 'session');
  await writeFile(process.env.NAS_DS_SID_FILE, 'fixture');
  const create = t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, 'https://localhost:5001/webapi/DownloadStation/task.cgi');
    assert.equal(options.body.get('method'), 'create');
    throw Error('lost response');
  });
  for (let i = 0; i < 2; i++)
    assert.equal(await deliver(job, state, state, assert.fail), 'publication_uncertain');
  assert.equal(create.mock.callCount(), 1);
  create.mock.mockImplementation(async () => Response.json({success: true}));
  const second = {...job, id: 7};
  for (let i = 0; i < 2; i++)
    assert.equal(await deliver(second, state, state, assert.fail), null);
  assert.equal(create.mock.callCount(), 2);
});
