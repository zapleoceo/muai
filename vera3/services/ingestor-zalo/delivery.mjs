export async function deliver(event, transport=fetch) {
  const response=await transport('http://gateway:8000/event/zalo',{
    method:'POST',body:JSON.stringify(event),redirect:'error',signal:AbortSignal.timeout(20000),
    headers:{'content-type':'application/json','x-internal-secret':process.env.INTERNAL_SECRET}
  })
  if (!response.ok) {
    await response.body?.cancel()
    throw Error('gateway')
  }
  const ack=await response.json()
  if (ack.ok!==true || !Number.isSafeInteger(ack.event_id) || ack.event_id<1) throw Error('ack')
}

export async function drain(db, send=deliver) {
  let ok=true
  for (let i=0;i<100;i++) {
    const item=db.next()
    if (!item) break
    try {
      await send(item.event)
      db.sent(item.id)
    } catch {
      ok=false
      db.retry(item.id,Date.now()+Math.min(300000,3000*2**Math.min(7,item.retry)))
    }
  }
  return ok
}
