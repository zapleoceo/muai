import {DatabaseSync} from 'node:sqlite'
import {createCipheriv,createDecipheriv,createHmac,randomBytes} from 'node:crypto'

// The session, names and undelivered events are encrypted. Replay IDs and times stay readable.
export function store(file, key) {
  const db=new DatabaseSync(file)
  db.exec('PRAGMA locking_mode=EXCLUSIVE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=300; PRAGMA secure_delete=ON;')
  db.exec(`
    CREATE TABLE IF NOT EXISTS vault (kind TEXT, code TEXT, value BLOB, PRIMARY KEY(kind,code));
    CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, payload BLOB, at TEXT, retry INTEGER DEFAULT 0, due INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS pending_queue ON queue(due) WHERE payload IS NOT NULL;
  `)
  // An event the gateway refused keeps its payload and records the HTTP code and time instead.
  if (!db.prepare('PRAGMA table_info(queue)').all().some(column=>column.name==='rejected')) {
    db.exec('ALTER TABLE queue ADD COLUMN rejected INTEGER; ALTER TABLE queue ADD COLUMN rejected_at INTEGER')
  }
  const code=id=>createHmac('sha256',key).update(id).digest('hex')
  function seal(context,value) {
    const iv=randomBytes(12), cipher=createCipheriv('aes-256-gcm',key,iv)
    cipher.setAAD(Buffer.from(context))
    return Buffer.concat([iv,cipher.update(JSON.stringify(value),'utf8'),cipher.final(),cipher.getAuthTag()])
  }
  function open(context,encrypted) {
    const data=Buffer.from(encrypted), cipher=createDecipheriv('aes-256-gcm',key,data.subarray(0,12))
    cipher.setAAD(Buffer.from(context))
    cipher.setAuthTag(data.subarray(-16))
    return JSON.parse(Buffer.concat([cipher.update(data.subarray(12,-16)),cipher.final()]).toString())
  }
  const write=db.prepare('INSERT OR REPLACE INTO vault VALUES(?,?,?)')
  const lookup=db.prepare('SELECT value FROM vault WHERE kind=? AND code=?')
  const enqueue=db.prepare('INSERT OR IGNORE INTO queue(id,payload,at) VALUES(?,?,?)')
  function put(kind,id,value) {
    const tag=code(id)
    write.run(kind,tag,seal(kind+':'+tag,value))
  }
  function read(kind,id) {
    const tag=code(id), row=lookup.get(kind,tag)
    return row && open(kind+':'+tag,row.value)
  }
  return {
    session(){return read('session','main')},
    save(session){put('session','main',session)},
    name(id){return read('name',id)},
    rename(id,title){if(title && read('name',id)!==title) put('name',id,title)},
    // Received but undelivered events stay encrypted in the queue and still reach Vera.
    wipe(){db.exec('DELETE FROM vault')},
    ingest(events) {
      let added=0
      db.exec('BEGIN IMMEDIATE')
      try {
        for (const e of events) {
          added+=Number(enqueue.run(e.source_event_id,seal(e.source_event_id,e),e.occurred_at).changes)
        }
        db.exec('COMMIT')
      } catch (error) {db.exec('ROLLBACK'); throw error}
      return added
    },
    next(now=Date.now()) {
      const row=db.prepare('SELECT id,payload,retry FROM queue WHERE payload IS NOT NULL AND rejected IS NULL AND due<=? ORDER BY due,rowid LIMIT 1').get(now)
      return row && {id:row.id,retry:row.retry,event:open(row.id,row.payload)}
    },
    sent(id){db.prepare('UPDATE queue SET payload=NULL WHERE id=?').run(id)},
    retry(id,at){db.prepare('UPDATE queue SET retry=retry+1,due=? WHERE id=?').run(at,id)},
    reject(id,status,at){db.prepare('UPDATE queue SET rejected=?,rejected_at=? WHERE id=?').run(status,at,id)},
    refusal(id){
      const row=db.prepare('SELECT rejected,rejected_at FROM queue WHERE id=? AND rejected IS NOT NULL').get(id)
      return row && {status:row.rejected,at:row.rejected_at}
    },
    stats(){
      return {...db.prepare('SELECT count(payload)-count(rejected) pending, count(rejected) rejected, count(*)-count(payload) delivered, min(at) earliest, max(at) latest FROM queue').get()}
    },
    close(){db.close()},
  }
}
