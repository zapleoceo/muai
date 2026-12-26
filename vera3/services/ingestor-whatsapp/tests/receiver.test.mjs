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
import {accounts} from '../accounts.mjs'
import {drain,deliver,media,refusal} from '../delivery.mjs'
import {refused,upgrade} from '../outbox.mjs'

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

test('a deleted file, lost keys and a failed download have different answers',()=>{
  const cdn=statusCode=>Object.assign(Error('x'),{output:{statusCode}})
  assert.deepEqual([Error('missing'),cdn(410),cdn(404),cdn(403),cdn(503),Error('corrupt')].map(refusal),[410,404,404,404,502,502])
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
    assert.deepEqual(await media(db,request,download),data)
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

test('separate slots preserve the original vault, route media and deduplicate across restart and revoke',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-slots-'))
  const key=randomBytes(32), session='a'.repeat(64), other='b'.repeat(64)
  const old=store(join(folder,'receiver.sqlite'),key)
  old.state.creds.me={id:self}
  old.save()
  receiver(old).collect([row('prior')],true,now)
  old.close()
  let time=now
  const sockets=[]
  function make({auth}) {
    const ev=new EventEmitter()
    const sock={ev,auth,ended:false,logoutCount:0,end(){this.ended=true},async logout(){this.logoutCount++}}
    sockets.push(sock)
    return sock
  }
  let hub=accounts(folder,key,make,()=>time)
  t.after(async()=>{await hub.close();rmSync(folder,{recursive:true,force:true})})
  const second={session,id:'2'.repeat(16)}, third={session,id:'3'.repeat(16)}
  const pair=(sock,id)=>{
    sock.ev.emit('creds.update',{me:{id}})
    sock.ev.emit('connection.update',{connection:'open'})
  }
  const a=sockets[0]
  assert.equal(a.auth.creds.me.id,self)
  a.ev.emit('connection.update',{connection:'open'})
  const primary=hub.status().accounts[0]
  assert.equal(primary.pending,1)
  assert.equal(primary.linked,true)
  assert.equal(sockets.length,1)
  await assert.rejects(hub.action('start',{session,id:'../other',name:'bad'}))
  await assert.rejects(hub.action('start',{...second,name:'   '}))
  await hub.action('start',{...second,name:'Второй'})
  await hub.action('start',{...second,name:'Второй'})
  assert.equal((await hub.action('start',{...third,name:'второй'})).state,'name_taken')
  await hub.action('start',{...third,name:'Третий'})
  assert.equal(sockets.length,3)
  const [,b,c]=sockets
  b.ev.emit('connection.update',{qr:'synthetic-2'})
  c.ev.emit('connection.update',{qr:'synthetic-3'})
  assert.notEqual((await hub.action('poll',second)).image.pixels,(await hub.action('poll',third)).image.pixels)
  assert.equal((await hub.action('cancel',{...second,session:other})).state,'busy')
  assert.equal((await hub.action('poll',{...second,session:other})).image,undefined)
  assert.doesNotMatch(JSON.stringify(hub.status()),/pixels|@|synthetic|wa:/)
  await hub.action('cancel',third)
  assert.equal(c.ended,true)
  assert.equal(hub.status().accounts.length,2)
  assert.equal(b.ended,false)
  assert.deepEqual(hub.status().accounts[0],primary)
  await hub.action('start',{...third,name:'Третий'})
  pair(sockets[3],'101:8@s.whatsapp.net')
  assert.equal((await hub.action('poll',third)).state,'duplicate')
  assert.equal(a.ended,false)
  pair(b,'303:4@s.whatsapp.net')
  await hub.action('start',{...third,name:'Третий'})
  pair(sockets[4],'404:2@s.whatsapp.net')
  const batch={messages:[row('same'),row('same')]}
  for (const sock of [a,b,sockets[4]]) sock.ev.emit('messaging-history.set',batch)
  b.ev.emit('messages.upsert',{type:'notify',messages:[row('img',{},{imageMessage:{
    directPath:'/test',mediaKey:randomBytes(32)}})]})
  assert.equal(hub.status().pending,5)
  const before=hub.status().accounts
  assert.deepEqual(before.map(s=>s.pending),[2,2,1])
  await hub.close()
  assert.equal(readFileSync(join(folder,'account-'+second.id+'.sqlite')).includes('Второй'),false)
  hub=accounts(folder,key,make,()=>time)
  const [one,two,three]=sockets.slice(5)
  for (const sock of [one,two,three]) {
    sock.ev.emit('connection.update',{connection:'open'})
    sock.ev.emit('messaging-history.set',batch)
  }
  assert.deepEqual(hub.status().accounts,before)
  const messages=[]
  hub.tick(async event=>{messages.push(event)})
  await new Promise(resolve=>setImmediate(resolve))
  assert.equal(messages.length,5)
  assert.equal(new Set(messages.map(e=>e.source_event_id)).size,5)
  assert.equal(new Set(messages.map(e=>e.account)).size,3)
  const photo=messages.find(e=>e.metadata.media_kind)
  assert.equal(photo.metadata.whatsapp_label,'Второй')
  assert.equal(photo.metadata.whatsapp_slot,second.id)
  const request={id:photo.source_event_id,account:photo.account,index:0}
  const download=async()=>[Buffer.from('fixture')]
  assert.equal((await hub.download(request,download)).toString(),'fixture')
  await assert.rejects(hub.download({...request,account:messages[0].account},download))
  await assert.rejects(hub.action('disconnect',{...second,revision:primary.revision}))
  two.ev.emit('messaging-history.set',{messages:[row('pending')]})
  const original=hub.status().accounts[0]
  const revoke={...second,revision:before[1].revision}
  assert.equal((await hub.action('disconnect',revoke)).check_phone,false)
  assert.equal(two.logoutCount,1)
  await two.auth.keys.set({test:{late:'stale'}})
  assert.equal(one.ended || three.ended,false)
  assert.equal(hub.status().accounts[1].pending,1)
  assert.deepEqual(hub.status().accounts[0],original)
  await assert.rejects(hub.download(request,download))
  await hub.action('start',second)
  pair(sockets.at(-1),'303:9@s.whatsapp.net')
  assert.deepEqual(await sockets.at(-1).auth.keys.get('test',['late']),{})
  await assert.rejects(hub.action('disconnect',revoke))
  sockets.at(-1).ev.emit('messaging-history.set',batch)
  assert.equal(hub.status().accounts[1].pending,1)
  assert.deepEqual(hub.status().accounts.map(s=>s.delivered),[2,2,1])
  assert.deepEqual(hub.status().accounts[0],original)
})

test('a cancelled or replaced QR is dead: late events of the old socket change nothing',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-qr-'))
  const key=randomBytes(32), session='a'.repeat(64)
  const sockets=[]
  const make=({auth})=>{
    const ev=new EventEmitter()
    const sock={ev,auth,ended:false,end(){this.ended=true},async logout(){}}
    sockets.push(sock)
    return sock
  }
  const hub=accounts(folder,key,make)
  t.after(async()=>{await hub.close();rmSync(folder,{recursive:true,force:true})})
  const id='4'.repeat(16)
  await hub.action('start',{session,id,name:'Второй'})
  const first=sockets.at(-1)
  first.ev.emit('connection.update',{qr:'old-qr'})
  const oldImage=(await hub.action('poll',{session,id})).image.pixels
  await hub.action('cancel',{session,id})
  assert.equal(first.ended,true)
  assert.equal(hub.status().accounts.length,1)
  await hub.action('start',{session,id,name:'Второй'})
  const second=sockets.at(-1)
  assert.notEqual(second,first)
  // The old socket keeps talking: neither its QR nor a late login may reach the new attempt.
  first.ev.emit('connection.update',{qr:'old-qr'})
  first.ev.emit('creds.update',{me:{id:'909:1@s.whatsapp.net'}})
  first.ev.emit('connection.update',{connection:'open'})
  assert.equal((await hub.action('poll',{session,id})).image,undefined)
  second.ev.emit('connection.update',{qr:'new-qr'})
  const next=await hub.action('poll',{session,id})
  assert.notEqual(next.image.pixels,oldImage)
  assert.equal(next.linked,false)
  assert.equal(hub.status().accounts[1].linked,false)
})

// The gateway is a fake: a status per event id, or a thrown error for a broken network.
const REFUSED=[400,402,405,409,410,413,415,422,451,499]
const TRANSIENT=[401,403,404,408,429,500,502,503,504]
const fill=(db,ids)=>db.ingest(ids.map(id=>({data:{source_event_id:'wa:'+id,occurred_at:new Date(now).toISOString(),
  content_text:'fixture-text '+id}})))
function queue(t, ids, file=':memory:', key=randomBytes(32)) {
  t.mock.timers.enable({apis:['Date'],now})
  const db=store(file,key)
  t.after(()=>{try {db.close()} catch {}})
  fill(db,ids)
  return db
}
function gateway(answer) {
  const calls=[]
  const send=e=>deliver(e,async(url,options)=>{
    assert.equal(url,'http://gateway:8000/event/whatsapp')
    const id=JSON.parse(options.body).source_event_id.slice(3)
    calls.push(id)
    const status=answer(id)
    if (typeof status!=='number') throw status
    return status===200 ? Response.json({ok:true,event_id:1}) : new Response('fixture-body',{status})
  })
  return {send,calls}
}

test('the gateway codes are sorted into final refusals and passing faults',()=>{
  for (const status of REFUSED) assert.equal(refused(status),true,String(status))
  for (const status of [...TRANSIENT,200,undefined]) assert.equal(refused(status),false,String(status))
})

for (const status of REFUSED) {
  test(`HTTP ${status}: refused once, kept on disk, not repeated, no delivery error`,async t=>{
    const db=queue(t,['1']), lines=[], {send,calls}=gateway(()=>status)
    assert.equal(await drain(db,send,line=>lines.push(line)),true)
    assert.deepEqual([db.stats().pending,db.stats().rejected,db.stats().delivered],[0,1,0])
    assert.deepEqual(db.refusal('wa:1'),{status,at:now})
    t.mock.timers.tick(24*3600000)
    assert.equal(await drain(db,send,line=>lines.push(line)),true)
    assert.deepEqual(calls,['1'])
    assert.deepEqual(lines,['Gateway refused an event: HTTP '+status])
  })
}

for (const [name,answer] of [...TRANSIENT.map(status=>['HTTP '+status,status]),
  ['a broken network',TypeError('fetch failed')],['a timeout',new DOMException('fixture','TimeoutError')]]) {
  test(name+': repeated with a growing pause, never lost, delivery error raised',async t=>{
    const db=queue(t,['1']), {send,calls}=gateway(()=>answer)
    for (const wait of [3000,6000,12000,24000,48000,96000,192000,300000,300000]) {
      assert.equal(await drain(db,send),false)
      t.mock.timers.tick(wait-1)
      assert.equal(await drain(db,send),true) // not due yet: nothing is sent
      t.mock.timers.tick(1)
    }
    assert.equal(calls.length,9)
    assert.deepEqual([db.stats().pending,db.stats().rejected,db.refusal('wa:1')],[1,0,undefined])
    assert.equal(await drain(db,gateway(()=>200).send),true)
    assert.deepEqual([db.stats().pending,db.stats().delivered],[0,1])
  })
}

test('a refused and a delayed event do not hold up the rest of the line',async t=>{
  const db=queue(t,['1','2','3','4']), answers={1:422,2:503,3:200,4:200}
  const {send,calls}=gateway(id=>answers[id])
  assert.equal(await drain(db,send,()=>{}),false)
  assert.deepEqual(calls,['1','2','3','4'])
  assert.deepEqual([db.stats().pending,db.stats().rejected,db.stats().delivered],[1,1,2])
  answers[2]=200
  t.mock.timers.tick(3000)
  assert.equal(await drain(db,send,()=>{}),true)
  assert.deepEqual(calls,['1','2','3','4','2'])
  assert.deepEqual([db.stats().pending,db.stats().rejected,db.stats().delivered],[0,1,3])
})

test('the account status counts refusals apart and keeps the error flag for faults only',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-refused-')), key=randomBytes(32)
  const seed=store(join(folder,'receiver.sqlite'),key)
  fill(seed,['1','2'])
  seed.close()
  const hub=accounts(folder,key,()=>{throw Error('no WhatsApp in tests')})
  t.after(async()=>{await hub.close();rmSync(folder,{recursive:true,force:true})})
  let answer=422
  const pass=async()=>{
    hub.tick(e=>deliver(e,async()=>new Response(null,{status:answer})))
    for (let i=0;i<30;i++) await new Promise(setImmediate)
  }
  await pass()
  let status=hub.status()
  assert.deepEqual([status.rejected,status.pending,status.delivery_error,status.accounts[0].rejected],[2,0,false,2])
  answer=503
  await pass()
  assert.equal(hub.status().delivery_error,false) // nothing is waiting: refusals are not retried
})

test('a refused event survives a restart encrypted and stays out of the line',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-refused-disk-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  let db=queue(t,['1'],path,key)
  await drain(db,gateway(()=>422).send,()=>{})
  db.close()
  assert.equal(readFileSync(path).toString('latin1').includes('fixture-text'),false)
  db=store(path,key)
  assert.deepEqual([db.stats().rejected,db.stats().delivered,db.next()],[1,0,undefined])
  assert.deepEqual(db.refusal('wa:1'),{status:422,at:now})
  db.close()
})

test('a store from before refusals gains the new columns and keeps its line',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-old-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const {DatabaseSync}=await import('node:sqlite')
  const old=new DatabaseSync(path)
  old.exec('CREATE TABLE queue (id TEXT PRIMARY KEY, payload BLOB, at TEXT, retry INTEGER DEFAULT 0, due INTEGER DEFAULT 0)')
  old.close()
  const db=queue(t,['1'],path,key)
  assert.deepEqual([db.stats().pending,db.stats().rejected],[1,0])
  db.close()
})

// An old table on disk; `broken` makes the step that adds rejected_at fail, as a crash would.
async function oldStore(path, extra='') {
  const {DatabaseSync}=await import('node:sqlite')
  const db=new DatabaseSync(path)
  db.exec('CREATE TABLE queue (id TEXT PRIMARY KEY, payload BLOB, at TEXT, retry INTEGER DEFAULT 0, due INTEGER DEFAULT 0'+extra+')')
  const broken=new Proxy(db,{get(target,name) {
    if (name==='exec') return sql=>{if (sql.includes('rejected_at')) throw Error('fixture-crash'); return target.exec(sql)}
    const value=target[name]
    return typeof value==='function' ? value.bind(target) : value
  }})
  const columns=()=>db.prepare('PRAGMA table_info(queue)').all().map(column=>column.name)
  return {db,broken,columns}
}

test('the upgrade is one transaction: a crash between the two columns leaves the old table',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-upgrade-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const old=await oldStore(path)
  assert.throws(()=>upgrade(old.broken),/fixture-crash/)
  assert.deepEqual(old.columns(),['id','payload','at','retry','due'])
  old.db.close()
  const db=queue(t,['1'],path,key)
  await drain(db,gateway(()=>422).send,()=>{})
  assert.deepEqual([db.refusal('wa:1'),db.stats().rejected],[{status:422,at:now},1])
  db.close()
})

test('a store half-upgraded by the earlier version gets the missing column',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'wa-half-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const old=await oldStore(path,', rejected INTEGER')
  old.db.close()
  const db=queue(t,['1'],path,key)
  await drain(db,gateway(()=>422).send,()=>{})
  assert.deepEqual([db.refusal('wa:1'),db.stats().pending],[{status:422,at:now},0])
  db.close()
})
