import { link, open, readFile, stat, unlink } from 'node:fs/promises';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const ubuntu = /^https:\/\/releases\.ubuntu\.com\/(\d{2}\.\d{2})\/ubuntu-\1(?:\.\d+)?-live-server-amd64\.iso\.torrent$/;
const debian = /^https:\/\/cdimage\.debian\.org\/debian-cd\/current\/amd64\/bt-cd\/debian-\d+(?:\.\d+)*-amd64-netinst\.iso\.torrent$/;

async function syncDirectory(path) {
  const dir = await open(path, 'r');
  try { await dir.sync(); } finally { await dir.close(); }
}

async function exists(path) {
  try { return await stat(path); } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
}

async function magnetDelivery(url, base, state) {
  if (await exists(base + '.done')) return null;
  if (await exists(base)) return 'publication_uncertain';
  const sidFile = process.env.NAS_DS_SID_FILE;
  if (!sidFile) return 'ds_unavailable';
  let sid;
  try { sid = (await readFile(sidFile, 'utf8')).trim(); } catch { return 'ds_unavailable'; }
  if (!sid) return 'ds_unavailable';
  const intent = await open(base, 'wx', 0o600);
  await intent.close();
  await syncDirectory(state);
  // A lost response can mean DS already created the task. Never repeat create.
  try {
    const response = await fetch('https://localhost:5001/webapi/DownloadStation/task.cgi', {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
      body: new URLSearchParams({api: 'SYNO.DownloadStation.Task', version: '1',
        method: 'create', uri: url, _sid: sid}),
    });
    if (!response.ok) return 'publication_uncertain';
    if (!(await response.json()).success) return 'ds_unavailable';
  } catch { return 'publication_uncertain'; }
  await link(base, base + '.done');
  await syncDirectory(state);
  return null;
}

export async function deliver(job, state, inbox, fetchTorrent) {
  if (!Number.isSafeInteger(job.id) || job.id <= 0) throw Error('Invalid job ID');
  const url = job.torrent_url;
  const base = join(state, String(job.id));
  if (/^magnet:\?xt=urn:btih:[0-9a-f]{40}$/.test(url)) return magnetDelivery(url, base, state);
  if (!ubuntu.test(url) && !debian.test(url)) return 'publisher_rejected';
  const target = join(inbox, `vera-${job.id}.torrent`);
  if (await exists(base + '.done')) return null;
  const intent = await exists(base);
  if (intent) {
    const published = await exists(target);
    if (!published || published.dev !== intent.dev || published.ino !== intent.ino)
      return 'publication_uncertain';
  } else {
    const response = await fetchTorrent(url);
    if (response.status === 404 || response.status === 410) return 'publisher_rejected';
    if (response.status !== 200) throw Error('Publisher unavailable');
    const parts = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > 4 * 1024 * 1024) return 'publisher_rejected';
      parts.push(chunk);
    }
    const data = Buffer.concat(parts);
    if (data[0] !== 100 || data.at(-1) !== 101) return 'publisher_rejected';
    const tmp = base + '.partial';
    const file = await open(tmp, 'w', 0o600);
    try { await file.writeFile(data); await file.sync(); } finally { await file.close(); }
    await link(tmp, base);
    await syncDirectory(state);
    await unlink(tmp);
    try { await link(base, target); } catch (error) {
      if (error.code === 'EEXIST') return 'publication_uncertain';
      throw error;
    }
  }
  await syncDirectory(inbox);
  await link(base, base + '.done');
  await syncDirectory(state);
  return null;
}

async function main() {
  const { NAS_QUEUE_STATE: state, NAS_QUEUE_INBOX: inbox, NAS_QUEUE_TOKEN_FILE } = process.env;
  const token = (await readFile(NAS_QUEUE_TOKEN_FILE, 'utf8')).trim();
  if (!token) throw Error('Missing worker credential');
  const request = async (path, body) => {
    const response = await fetch('https://dima.veranda.my/v1/nas-queue/' + path, {
      method: body ? 'POST' : 'GET', redirect: 'error', signal: AbortSignal.timeout(20000),
      headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
      body: body && JSON.stringify(body),
    });
    if (!response.ok) throw Error('Queue HTTP ' + response.status);
    return response.json();
  };
  const job = await request('next');
  if (!job) return;
  const error = await deliver(job, state, inbox, url =>
    fetch(url, { redirect: 'error', signal: AbortSignal.timeout(30000) }));
  await request(`jobs/${job.id}/receipt`, { error });
  if (error) throw Error('Job ' + job.id + ': ' + error);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href)
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
