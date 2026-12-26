// The same file lives in ingestor-whatsapp and ingestor-zalo; tests/unit/test_messenger_outbox.py
// keeps the copies equal. Each image is built from its own folder only, so one shared module
// would mean changing both Dockerfiles.

// 401/403/404 follow a key change or a Cloudflare fault, 408/429 ask to wait: repeat them.
const TRANSIENT=new Set([401,403,404,408,429])

export class GatewayStatus extends Error {
  constructor(status) {
    super('gateway '+status)
    this.status=status
  }
}

// A store from before refusals gains the code and the time of a refusal in one transaction:
// a crash in between leaves the old table, and the next start repeats the whole step.
// A store left half-upgraded by an earlier, non-transactional version gets the missing column.
export function upgrade(db) {
  db.exec('BEGIN IMMEDIATE')
  try {
    const columns=new Set(db.prepare('PRAGMA table_info(queue)').all().map(column=>column.name))
    for (const name of ['rejected','rejected_at']) {
      if (!columns.has(name)) db.exec('ALTER TABLE queue ADD COLUMN '+name+' INTEGER')
    }
    db.exec('COMMIT')
  } catch (error) {
    db.exec('ROLLBACK')
    throw error
  }
}

// Any other 4xx is the gateway's final word on this event: repeating it changes nothing.
export function refused(status) {
  return Number.isInteger(status) && status>=400 && status<500 && !TRANSIENT.has(status)
}

export async function post(url, event, transport=fetch) {
  const response=await transport(url,{
    method:'POST',body:JSON.stringify(event),redirect:'error',signal:AbortSignal.timeout(20000),
    headers:{'content-type':'application/json','x-internal-secret':process.env.INTERNAL_SECRET}
  })
  if (!response.ok) {
    await response.body?.cancel()
    throw new GatewayStatus(response.status)
  }
  const ack=await response.json()
  if (ack.ok!==true || !Number.isSafeInteger(ack.event_id) || ack.event_id<1) throw Error('ack')
}

// True when nothing is left waiting for a retry. A refused event stays encrypted on disk,
// leaves the line and does not raise the delivery error. The log carries the HTTP code only.
export async function drain(db, send, log=line=>process.stderr.write(line+'\n')) {
  let ok=true
  for (let i=0;i<100;i++) {
    const item=db.next()
    if (!item) break
    try {
      await send(item.event)
      db.sent(item.id)
    } catch (error) {
      if (error instanceof GatewayStatus && refused(error.status)) {
        db.reject(item.id,error.status,Date.now())
        log('Gateway refused an event: HTTP '+error.status)
        continue
      }
      ok=false
      db.retry(item.id,Date.now()+Math.min(300000,3000*2**Math.min(7,item.retry)))
    }
  }
  return ok
}
