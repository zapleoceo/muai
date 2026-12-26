import {createHash} from 'node:crypto'
import {downloadContentFromMessage} from '@whiskeysockets/baileys'
import {drain as outbox,post} from './outbox.mjs'

export function deliver(row, transport=fetch) {
  return post('http://gateway:8000/event/whatsapp',row,transport)
}

export function drain(db, send=deliver, log) {
  return outbox(db,send,log)
}

// 410: the keys are gone, 404: WhatsApp no longer gives the file, 502: worth another try.
export function refusal(error) {
  if (error.message==='missing') return 410
  return [403,404,410].includes(error.output?.statusCode) ? 404 : 502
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
