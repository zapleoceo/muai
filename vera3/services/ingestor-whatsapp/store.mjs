import {DatabaseSync} from 'node:sqlite'
import {randomBytes, createCipheriv, createDecipheriv, createHmac} from 'node:crypto'
import {BufferJSON, initAuthCreds, proto} from '@whiskeysockets/baileys'
import {upgrade} from './outbox.mjs'

export function store(file, key) {
  const db = new DatabaseSync(file)
  db.exec('PRAGMA locking_mode=EXCLUSIVE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=300;')
  db.exec(`
    CREATE TABLE IF NOT EXISTS vault (kind TEXT, code TEXT, value BLOB, PRIMARY KEY(kind,code));
    CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, payload BLOB, at TEXT, retry INTEGER DEFAULT 0, due INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS info (id TEXT PRIMARY KEY, value TEXT);
    CREATE INDEX IF NOT EXISTS pending_queue ON queue(due) WHERE payload IS NOT NULL;
  `)
  // An event the gateway refused keeps its payload and records the HTTP code and time instead.
  upgrade(db)
  const code = id => createHmac('sha256',key).update(id).digest('hex')
  const seal = (context, value) => {
    const iv=randomBytes(12)
    const cipher=createCipheriv('aes-256-gcm',key,iv)
    cipher.setAAD(Buffer.from(context))
    const bytes=cipher.update(JSON.stringify(value,BufferJSON.replacer),'utf8')
    return Buffer.concat([iv,bytes,cipher.final(),cipher.getAuthTag()])
  }
  const open = (context, encrypted) => {
    const data=Buffer.from(encrypted)
    const cipher=createDecipheriv('aes-256-gcm',key,data.subarray(0,12))
    cipher.setAAD(Buffer.from(context))
    cipher.setAuthTag(data.subarray(-16))
    return JSON.parse(Buffer.concat([cipher.update(data.subarray(12,-16)),cipher.final()]).toString(),BufferJSON.reviver)
  }
  const transaction = fn => {
    db.exec('BEGIN IMMEDIATE')
    try {const out=fn(); db.exec('COMMIT'); return out}
    catch (error) {db.exec('ROLLBACK'); throw error}
  }
  const write = db.prepare('INSERT OR REPLACE INTO vault VALUES(?,?,?)')
  const lookup = db.prepare('SELECT value FROM vault WHERE kind=? AND code=?')
  const remove = db.prepare('DELETE FROM vault WHERE kind=? AND code=?')
  const put = (type,id,value) => {
    const tag=code(id)
    if (value==null) remove.run(type,tag)
    else write.run(type,tag,seal(type+':'+tag,{id,value}))
  }
  const decode = (type,tag,raw) => {
    const entry=open(type+':'+tag,raw)
    if(type==='app-state-sync-key') entry.value=proto.Message.AppStateSyncKeyData.fromObject(entry.value)
    return entry
  }
  const read = (type,id) => {
    const tag=code(id)
    const row=lookup.get(type,tag)
    return row && decode(type,tag,row.value).value
  }
  function *entries(type) {
    for(const row of db.prepare('SELECT code,value FROM vault WHERE kind=?').all(type)) {
      const {id,value}=decode(type,row.code,row.value)
      yield [id,value]
    }
  }
  const keys = {
    async get(type,ids) {return Object.fromEntries(ids.map(id=>[id,read(type,id)]).filter(([,v])=>v!=null))},
    async set(data) {transaction(()=>{
      for(const [type,bucket] of Object.entries(data)) {
        for(const [id,value] of Object.entries(bucket || {})) put(type,id,value)
      }
    })},
    async clear(){db.exec("DELETE FROM vault WHERE kind NOT IN ('creds','media','chat-alias','profile','reaction')")},
    async *list(type){yield* entries(type)},
    async *listIds(type){for(const [id] of entries(type)) yield id}
  }
  const creds=read('creds','primary') || initAuthCreds()
  const enqueue=db.prepare('INSERT OR IGNORE INTO queue(id,payload,at) VALUES(?,?,?)')
  const known=db.prepare('SELECT 1 FROM queue WHERE id=?')
  const detail=db.prepare('SELECT value FROM info WHERE id=?')
  const setInfo=db.prepare('INSERT OR REPLACE INTO info VALUES(?,?)')
  return {
    state:{creds,keys}, save(){put('creds','primary',this.state.creds)},
    profile(){return read('profile','slot')},
    bind(profile){put('profile','slot',profile)},
    reset(){
      // Revoke media and auth keys, retaining the encrypted backlog, replay IDs and stable chat aliases.
      transaction(()=>{
        if (this.profile()) db.exec("DELETE FROM vault WHERE kind NOT IN ('profile','chat-alias'); DELETE FROM info")
        else db.exec('DELETE FROM vault; DELETE FROM info; DELETE FROM queue')
      })
      this.state.creds=initAuthCreds()
    },
    alias(id){return read('chat-alias',id)},
    link(id,canonical){put('chat-alias',id,canonical)},
    knows(id){return Boolean(known.get(id))},
    reactions(id){return read('reaction',id)},
    react(id,all){put('reaction',id,all)},
    media(id){return read('media',id)},
    close(){db.close()},
    remember(id,value){setInfo.run(id,value)},
    get(id){return detail.get(id)?.value || null},
    ingest(events) {
      return transaction(()=>{
        let count=0
        for(const e of events){
          if(!e) continue
          const {file,data}=e
          const id=data.source_event_id
          if(file) put('media',id,file)
          count+=Number(enqueue.run(id,seal(id,data),data.occurred_at).changes)
        }
        return count
      })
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
      return db.prepare('SELECT count(payload)-count(rejected) pending, count(rejected) rejected, count(*)-count(payload) delivered, min(at) earliest, max(at) latest FROM queue').get()
    }
  }
}
