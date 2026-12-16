import {test} from 'node:test'
import assert from 'node:assert/strict'
import {randomBytes,createHash} from 'node:crypto'
import {EventEmitter} from 'node:events'
import {mkdtempSync,readFileSync,rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {proto, DisconnectReason} from '@whiskeysockets/baileys'
import {store} from '../store.mjs'
import {receiver} from '../events.mjs'
import {client} from '../client.mjs'
import {drain,deliver,media} from '../delivery.mjs'

const now=1800000000000
const self='101:2@s.whatsapp.net', peer='202@s.whatsapp.net'
function row(id, keys={}, message={conversation:'fixture-only'}, days=90) {
  const item=proto.WebMessageInfo.fromObject({key:{id,remoteJid:peer,fromMe:false,...keys},
    messageTimestamp:now/1000-86400*days,message})
  // Baileys adds the alternate address after decoding the wire protobuf.
  if(keys.remoteJidAlt) item.key.remoteJidAlt=keys.remoteJidAlt
  return item
}
function setup(t) {
  const db=store(':memory:',randomBytes(32))
  t.after(()=>db.close())
  db.state.creds.me={id:self}
  db.remember('linked_at',String(now))
  return db
}

test('no cutoff, roles, live and append, replay across restarts and known LID aliases',async t=>{
  const db=setup(t), rx=receiver(db)
  rx.remember({chats:[{id:'77@g.us',subject:'Sample'}],lidPnMappings:[{lid:'900@lid',pn:peer}]})
  assert.equal(rx.collect([row('same'),row('same',{remoteJid:'900@lid'}),row('same',{remoteJid:'303@s.whatsapp.net'}),
    row('group',{remoteJid:'77@g.us',participant:peer}),row('out',{fromMe:true,remoteJid:'77@g.us'})],true,now),4)
  assert.equal(rx.collect([row('live',{},undefined,0),row('old')],false,now),2)
  const sent=[]
  await drain(db,async e=>sent.push(e))
  assert.equal(sent.length,6)
  assert.equal(new Set(sent.map(e=>e.source_event_id)).size,6)
  assert.equal(sent[2].metadata.chat_title,'Sample')
  assert.equal(sent[2].metadata.author_role,'counterparty')
  assert.equal(sent[3].metadata.author_role,'self')
  assert.equal(sent[3].metadata.direction,'sent')
  assert.deepEqual(sent.map(e=>e.metadata.history),[true,true,true,true,false,true])
  assert.equal(receiver(db).collect([row('same',{remoteJid:'900@lid'}),row('same')],false,now),0)
  assert.equal(db.stats().earliest,sent[0].occurred_at)
  assert.equal(db.stats().delivered,6)
})

test('no status, newsletters, malformed, control or view-once messages',t=>{
  const rx=receiver(setup(t))
  assert.equal(rx.collect([row('a',{remoteJid:'status@broadcast'}),row('b',{remoteJid:'123@newsletter'}),
    row('c',{}, {protocolMessage:{}}),row('d',{}, {viewOnceMessage:{message:{imageMessage:{caption:'x'}}}}),
    row('e',{}, {imageMessage:{viewOnce:true,caption:'x'}}),row('f',{},undefined,-1)],true,now),0)
})

test('encrypted queue survives restart; invalid ack retries, valid one persists',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'receiver-test-'))
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const path=join(folder,'test.sqlite'), key=randomBytes(32)
  let db=store(path,key)
  db.state.creds.me={id:self}
  db.save()
  receiver(db).collect([row('one',{remoteJidAlt:'809@lid'})])
  await db.state.keys.set({'test':{x:Buffer.from('fixture-key')}})
  db.close()
  assert.equal(readFileSync(path).includes('fixture-'),false)
  db=store(path,key)
  assert.equal((await db.state.keys.get('test',['x'])).x.toString(),'fixture-key')
  assert.equal(receiver(db).collect([row('one',{remoteJid:'809@lid'})]),0)
  const send=body=>e=>deliver(e,async (url,options)=>{
    assert.equal(url,'http://gateway:8000/event/whatsapp')
    assert.equal(options.redirect,'error')
    return Response.json(body)
  })
  assert.equal(await drain(db,send({ok:true})),false)
  assert.equal(db.stats().pending,1)
  const retry=db.next(Date.now()+5000)
  assert.equal(retry.retry,1)
  db.retry(retry.id,0)
  assert.equal(await drain(db,send({ok:true,event_id:7,deduped:true})),true)
  db.close()
  db=store(path,key)
  assert.equal(db.next(),undefined)
  assert.equal(receiver(db).collect([row('one')]),0)
  db.close()
})

test('media by event/account and position, authenticated bytes, withheld for strangers',async t=>{
  const db=setup(t), rx=receiver(db)
  const data=Buffer.from('synthetic-file')
  for (const kind of ['image','document','audio','video','sticker']) {
    const part={caption:'test-caption',fileName:'test.bin',mediaKey:randomBytes(32),url:'https://invalid.example/path',
      directPath:'/media/fixture',fileLength:data.length,fileSha256:createHash('sha256').update(data).digest()}
    rx.collect([row(kind,{},{[kind+'Message']:part})])
    const {event,id}=db.next()
    assert.equal(event.metadata.server_media,true)
    assert.equal(event.metadata.media_meta.size,data.length)
    assert.doesNotMatch(JSON.stringify(event),/directPath|mediaKey|invalid\.example|media\/fixture/)
    db.sent(id)
    const request={account:event.account,id,index:0}
    const download=async (ref,type)=>{
      assert.equal(ref.url,undefined)
      assert.equal(type,kind)
      return [data]
    }
    assert.equal((await media(db,request,download)).b64,data.toString('base64'))
    await assert.rejects(media(db,{...request,account:'other'},download))
    await assert.rejects(media(db,{...request,index:1},download))
    await assert.rejects(media(db,request,async()=>[Buffer.from('bad')]))
    await assert.rejects(media(db,request,async()=>[Buffer.alloc(25*1024*1024+1)]))
  }
})

test('explicit short-lived QR, bound to initiating login, cancellation and logout',t=>{
  const db=store(':memory:',randomBytes(32))
  let made=0, end=0, time=now, ev
  const session='a'.repeat(64), other='b'.repeat(64)
  const wa=client(db,opts=>{
    assert.equal(opts.syncFullHistory,true)
    assert.equal(opts.markOnlineOnConnect,false)
    made++
    ev=new EventEmitter()
    return {ev,end(){end++}}
  },()=>time)
  t.after(()=>{wa.close();db.close()})
  assert.equal(wa.status().state,'new')
  assert.equal(wa.pairing('poll',session).image,undefined)
  assert.equal(made,0)
  assert.throws(()=>wa.pairing('start',''))
  wa.pairing('start',session)
  ev.emit('connection.update',{qr:'fake-not-a-link'})
  assert.equal(wa.status().image,undefined)
  assert.equal(wa.pairing('poll',other).state,'busy')
  assert.ok(wa.pairing('poll',session).image.size>0)
  assert.equal(wa.pairing('cancel',other).state,'busy')
  wa.pairing('start',session)
  assert.equal(made,1)
  time+=121000
  assert.equal(wa.pairing('poll',session).state,'new')
  assert.equal(end,1)
  wa.pairing('start',session)
  wa.pairing('cancel',session)
  ev.emit('connection.update',{qr:'late'})
  assert.equal(wa.status().state,'new')
  wa.pairing('start',session)
  ev.emit('creds.update',{me:{id:self}})
  ev.emit('connection.update',{connection:'open'})
  assert.equal(wa.pairing('start',other).state,'connected')
  assert.equal(made,3)
  ev.emit('messaging-history.set',{messages:[row('x')]})
  ev.emit('messages.upsert',{type:'notify',messages:[row('x'),row('z')]})
  assert.equal(wa.status().pending,2)
  ev.emit('connection.update',{connection:'close',lastDisconnect:{error:{output:{statusCode:DisconnectReason.loggedOut}}}})
  assert.equal(wa.status().linked,false)
  assert.equal(wa.status().pending,0)
})
