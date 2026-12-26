import {createHash} from 'node:crypto'
import {downloadContentFromMessage} from '@whiskeysockets/baileys'

export async function deliver(row, transport=fetch) {
  const response=await transport('http://gateway:8000/event/whatsapp',{
    method:'POST',body:JSON.stringify(row),redirect:'error',signal:AbortSignal.timeout(20000),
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

// 410: the keys are gone, 404: WhatsApp has deleted the file, 502: worth another try.
export function refusal(error) {
  if (error.message==='missing') return 410
  return [404,410].includes(error.output?.statusCode) ? 404 : 502
}

export async function media(db, {id,account,index}, download=downloadContentFromMessage) {
  if (!/^wa:[a-f0-9]{64}$/.test(id) || index!==0 || !db.state.creds.me?.id) throw Error('missing')
  const ref=db.media(id)
  if (!ref || ref.account!==account) throw Error('missing')
  const stream=await download({directPath:ref.directPath,mediaKey:ref.mediaKey},ref.kind,
    {options:{timeout:40000,signal:AbortSignal.timeout(40000)}})
  const parts=[]
  let length=0
  for await (const chunk of stream) {
    length+=chunk.length
    if(length>25*1024*1024) throw Error('too_large')
    parts.push(chunk)
  }
  const data=Buffer.concat(parts)
  if(!length || (ref.sha && !createHash('sha256').update(data).digest().equals(ref.sha))) throw Error('corrupt')
  return data
}
