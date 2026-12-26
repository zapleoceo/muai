import {test} from 'node:test'
import assert from 'node:assert/strict'
import {EventEmitter} from 'node:events'
import {randomBytes} from 'node:crypto'
import {mkdtempSync,readFileSync,rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {GroupMessage,UserMessage} from 'zca-js'
import {client} from '../client.mjs'
import {deliver,drain} from '../delivery.mjs'
import {refused,upgrade} from '../outbox.mjs'
import {store} from '../store.mjs'

const NOW=1800000000000, SELF='100', PEER='202', GROUP='777', owner='a'.repeat(64)
const settle=async()=>{for (let i=0;i<30;i++) await Promise.resolve(); await new Promise(setImmediate)}
const raw=(msgId,extra={})=>({msgId:String(msgId),msgType:'webchat',uidFrom:PEER,idTo:'0',dName:'Lan',ts:String(NOW),
  content:'fixture-text',...extra})
const direct=(id,extra)=>new UserMessage(SELF,raw(id,extra))
const group=(id,extra)=>new GroupMessage(SELF,raw(id,{idTo:GROUP,...extra}))

// Stands for zca-js: records every contact with Zalo, sends nothing anywhere.
function fake({refuse=()=>false,own=()=>SELF}={}) {
  const log=[], apis=[], codes=[]
  function api() {
    const listener=new EventEmitter()
    listener.start=()=>log.push('listen')
    listener.stop=()=>log.push('stop')
    listener.requestOldMessages=(type,last)=>log.push(['old',type,last])
    const live={listener,getOwnId:own,
      getContext:()=>({imei:'fixture-imei',userAgent:'fixture-agent',cookie:{toJSON:()=>({cookies:[{key:'fixture-cookie'}]})}}),
      getGroupInfo:async ids=>{log.push(['groups',ids]); return {gridInfoMap:{[GROUP]:{name:'Family'}}}},
      getUserInfo:async()=>({changed_profiles:{x:{userId:'303',displayName:'Minh'}}}),
      logout:async()=>{log.push('logout')},
      sendMessage:async(...args)=>{log.push(['send',...args]); return {message:{msgId:9},attachment:[]}}}
    apis.push(live)
    return live
  }
  const make=()=>({
    login:async saved=>{
      log.push(['login',saved.imei])
      const error=refuse()
      if (error) throw error
      return api()
    },
    loginQR:(_,callback)=>new Promise((resolve,reject)=>{
      log.push('qr')
      codes.push({
        show:()=>callback({type:0,data:{image:'cG5n'},actions:{abort(){log.push('abort'); reject(Error('aborted'))}}}),
        scan:()=>callback({type:2,data:{display_name:'fixture'},actions:{}}),
        expire:()=>callback({type:1,data:null,actions:{}}),
        decline:()=>callback({type:3,data:{},actions:{}}),
        confirm:()=>resolve(api()),
      })
    }),
  })
  return {make,log,apis,codes}
}
function setup(t, zalo=fake(), db=store(':memory:',randomBytes(32))) {
  t.mock.timers.enable({apis:['setTimeout','setInterval','Date'],now:NOW})
  const receiver=client(db,zalo.make)
  t.after(()=>{receiver.close(); db.close()})
  return {...zalo,db,receiver}
}
async function link(t, zalo) {
  const all=setup(t,zalo)
  all.receiver.pairing('start',{session:owner})
  all.codes[0].show()
  all.codes[0].confirm()
  await settle()
  all.apis[0].listener.emit('connected')
  return all
}
async function events(db) {
  const sent=[]
  await drain(db,async e=>sent.push(e))
  return sent
}

test('nothing contacts Zalo until the owner asks for a code',async t=>{
  const {log,receiver}=setup(t)
  receiver.pairing('poll',{session:owner})
  receiver.pairing('cancel',{session:owner})
  t.mock.timers.tick(3600000)
  await settle()
  assert.deepEqual(log,[])
  assert.equal(receiver.status().state,'new')
  assert.deepEqual(await receiver.send({kind:'user',id:PEER,text:'x'}),{result:'offline'})
  await assert.rejects(receiver.revoke())
})

test('code, scan and confirmation; another console session waits',async t=>{
  const {receiver,codes,apis,log}=setup(t)
  assert.equal(receiver.pairing('start',{session:owner}).state,'connecting')
  codes[0].show()
  const shown=receiver.pairing('poll',{session:owner})
  assert.deepEqual([shown.state,shown.image,shown.remaining],['pairing','cG5n',100])
  assert.deepEqual(receiver.pairing('poll',{session:'b'.repeat(64)}),{state:'busy'})
  assert.equal('image' in receiver.status(),false)
  codes[0].scan()
  const scanned=receiver.pairing('poll',{session:owner})
  assert.deepEqual([scanned.state,scanned.image],['scanned',undefined])
  codes[0].confirm()
  await settle()
  apis[0].listener.emit('connected')
  assert.deepEqual([receiver.status().state,receiver.status().linked],['connected',true])
  assert.deepEqual(log,['qr','listen'])
  assert.throws(()=>receiver.pairing('poll',{session:'x'}))
})

for (const [name,act,state] of [['cancelled',a=>a.receiver.pairing('cancel',{session:owner}),'new'],
  ['expired',a=>a.codes[0].expire(),'new'],['declined',a=>a.codes[0].decline(),'declined'],
  ['timed out',(a,t)=>t.mock.timers.tick(100000),'new']]) {
  test('a code '+name+' leaves no login behind',async t=>{
    const all=setup(t)
    all.receiver.pairing('start',{session:owner})
    all.codes[0].show()
    act(all,t)
    await settle()
    assert.equal(all.receiver.status().state,state)
    assert.equal(all.receiver.status().linked,false)
    assert.deepEqual(all.log,['qr','abort'])
  })
}

test('messages become events with authors, chats and replay protection',async t=>{
  const {db,apis,log}=await link(t)
  const {listener}=apis[0]
  listener.emit('message',direct(1))
  listener.emit('message',direct(1))
  listener.emit('message',direct(2,{uidFrom:'0',idTo:'303'}))
  listener.emit('message',group(3))
  listener.emit('message',group(4,{uidFrom:'0'}))
  listener.emit('message',direct(5,{msgType:'chat.photo',content:{title:'',href:'https://fixture.invalid/p'}}))
  listener.emit('message',direct(6,{msgType:'share.file',content:{title:'plan.pdf',href:'https://fixture.invalid/f'}}))
  listener.emit('message',direct(7,{msgType:'chat.recommended',content:{title:'News',href:'https://example.org/'}}))
  listener.emit('message',direct(8,{msgType:'chat.new',content:{}}))
  for (const bad of [{msgType:'chat.undo'},{ts:'x'},{ts:String(NOW+900000)},{content:''},{content:{deleteMsg:1}}]) {
    listener.emit('message',direct(9,bad))
  }
  await settle()
  const sent=await events(db)
  assert.equal(sent.length,8)
  const [first,mine,inGroup,ours,photo,file,link_,unknown]=sent
  assert.equal(first.source,'zalo')
  assert.equal(first.content_text,'Author: Lan [counterparty]\nChat: Lan\nDirection: received\n---\nfixture-text')
  assert.deepEqual([first.metadata.sender_id,first.metadata.chat_id,first.metadata.is_group],[PEER,PEER,false])
  assert.deepEqual([mine.metadata.author_role,mine.metadata.direction,mine.metadata.chat_id,mine.metadata.chat_title],
    ['self','sent','303','Minh'])
  assert.deepEqual([inGroup.category,inGroup.metadata.chat_title,inGroup.metadata.author_role],['group','Family','counterparty'])
  assert.deepEqual([ours.metadata.from_me,ours.metadata.chat_id],[true,GROUP])
  assert.match(photo.content_text,/\[фото\]$/)
  assert.equal(JSON.stringify([photo,file]).includes('fixture.invalid'),false)
  assert.deepEqual([file.metadata.media_kind,file.metadata.media_meta.name],['document','plan.pdf'])
  assert.match(link_.content_text,/\[ссылка\]\nNews\nhttps:\/\/example\.org\/$/)
  assert.match(unknown.content_text,/\[сообщение Zalo: chat\.new\]$/)
  assert.equal(new Set(sent.map(e=>e.account)).size,1)
  assert.equal(JSON.stringify(sent.map(e=>e.account)).includes(SELF),false)
  assert.equal(log.filter(row=>row[0]==='groups').length,1)
})

test('history pages back until Zalo repeats itself',async t=>{
  const {db,apis,log}=await link(t)
  const {listener}=apis[0], old=String(NOW-86400000)
  listener.emit('cipher_key','k')
  listener.emit('old_messages',[direct(50,{ts:old}),direct(40,{ts:old,uidFrom:SELF,idTo:PEER})],0)
  await settle()
  listener.emit('old_messages',[direct(30,{ts:old}),direct(40,{ts:old,uidFrom:SELF,idTo:PEER})],0)
  await settle()
  listener.emit('old_messages',[direct(30,{ts:old})],0)
  listener.emit('old_messages',[],1)
  await settle()
  assert.deepEqual(log.filter(row=>row[0]==='old'),[['old',0,null],['old',1,null],['old',0,'40'],['old',0,'30']])
  const sent=await events(db)
  assert.deepEqual(sent.map(e=>e.metadata.history),[true,true,true])
  assert.deepEqual([sent[1].metadata.author_role,sent[1].metadata.chat_id],['self',PEER])
})

test('messages missed while offline are new, not history; the link date survives',async t=>{
  const errors=[], refused=Object.assign(Error('no'),{name:'ZcaApiError'})
  const {db,apis,codes,receiver}=await link(t,fake({refuse:()=>errors.shift()}))
  const linked=db.session().linkedAt, at=minutes=>({ts:String(NOW+minutes*60000)})
  t.mock.timers.tick(3600000)
  apis[0].listener.emit('closed',1006,'')
  t.mock.timers.tick(5000)
  await settle()
  assert.equal(db.session().linkedAt,linked)
  apis[1].listener.emit('connected')
  apis[1].listener.emit('old_messages',[direct(20,at(30)),direct(10,at(-30))],0)
  apis[1].listener.emit('old_messages',[group(30,at(31))],1)
  await settle()
  // The session dies, the owner scans a new code: what came in between is not history either.
  errors.push(...Array(4).fill(refused))
  apis[1].listener.emit('closed',1006,'')
  for (const wait of [10000,60000,120000,180000]) {
    t.mock.timers.tick(wait)
    await settle()
  }
  assert.equal(receiver.status().state,'expired')
  receiver.pairing('start',{session:owner})
  codes[1].confirm()
  await settle()
  assert.equal(db.session().linkedAt,linked)
  apis[2].listener.emit('old_messages',[direct(40,at(65))],0)
  await settle()
  assert.deepEqual((await events(db)).map(e=>[e.metadata.message_id,e.metadata.history]),
    [['20',false],['10',true],['30',false],['40',false]])
})

test('another account starts its own link date',async t=>{
  const errors=[], refused=Object.assign(Error('no'),{name:'ZcaApiError'})
  let uid=SELF
  const {db,apis,codes,receiver}=await link(t,fake({refuse:()=>errors.shift(),own:()=>uid}))
  errors.push(...Array(4).fill(refused))
  apis[0].listener.emit('closed',1006,'')
  for (const wait of [5000,60000,120000,180000]) {
    t.mock.timers.tick(wait)
    await settle()
  }
  assert.equal(receiver.status().state,'expired')
  uid='909'
  receiver.pairing('start',{session:owner})
  codes[1].confirm()
  await settle()
  assert.deepEqual([db.session().self,db.session().linkedAt],['909',NOW+365000])
  apis[1].listener.emit('old_messages',[direct(1,{ts:String(NOW+60000)})],0)
  await settle()
  assert.equal((await events(db))[0].metadata.history,true)
})

test('a login confirmed after cancelling is signed out at Zalo',async t=>{
  const {receiver,codes,log,db}=setup(t)
  receiver.pairing('start',{session:owner})
  receiver.pairing('cancel',{session:owner}) // before Zalo has given a code: nothing to abort yet
  codes[0].confirm()
  await settle()
  assert.deepEqual(log,['qr','logout'])
  assert.deepEqual([receiver.status().state,receiver.status().linked,db.session()],['new',false,undefined])
})

test('a failed name lookup does not lose the message',async t=>{
  const {db,apis}=await link(t)
  apis[0].getGroupInfo=async()=>{throw Error('down')}
  apis[0].listener.emit('message',group(1))
  await settle()
  assert.equal((await events(db))[0].metadata.chat_title,GROUP)
})

test('a lost connection returns, the owner’s Zalo Web is left alone',async t=>{
  const {receiver,apis,log}=await link(t)
  const logins=()=>log.filter(row=>row[0]==='login').length
  apis[0].listener.emit('closed',1006,'')
  assert.equal(receiver.status().state,'connecting')
  t.mock.timers.tick(5000)
  await settle()
  assert.equal(logins(),1)
  apis[1].listener.emit('connected')
  apis[0].listener.emit('closed',1006,'') // a late event of the old connection
  assert.equal(receiver.status().state,'connected')
  apis[1].listener.emit('closed',3000,'')
  assert.equal(receiver.status().state,'replaced')
  t.mock.timers.tick(14*60000)
  await settle()
  assert.equal(logins(),1)
  receiver.pairing('start',{session:owner}) // «Подключить снова» does not ask for a new code
  await settle()
  assert.equal(logins(),2)
  assert.equal(log.filter(row=>row==='qr').length,1)
})

// Zalo Web taking the connection (close code 3000) and the wait before Vera takes it back.
const MIN=60000, TAKEN=3000
async function waits(t, all, minutes) {
  const logins=()=>all.log.filter(row=>row[0]==='login').length, before=logins()
  t.mock.timers.tick(minutes*MIN-1)
  await settle()
  assert.equal(logins(),before,'not before '+minutes+' min')
  t.mock.timers.tick(1)
  await settle()
  assert.equal(logins(),before+1,'after '+minutes+' min')
  all.apis.at(-1).listener.emit('connected')
}

test('Zalo Web: the wait is 15, then 30 minutes, never longer, and the status says when',async t=>{
  const all=await link(t), {receiver,apis}=all
  assert.equal('retry_at' in receiver.status(),false)
  for (const [i,minutes] of [[0,15],[1,30],[2,30],[3,30]]) {
    const at=Date.now()
    apis[i].listener.emit('closed',TAKEN,'')
    const status=receiver.status()
    assert.deepEqual([status.state,status.retry_at],['replaced',new Date(at+minutes*MIN).toISOString()])
    await waits(t,all,minutes)
    assert.equal('retry_at' in receiver.status(),false)
  }
})

test('Zalo Web: an hour of steady connection starts the waits over',async t=>{
  const all=await link(t), {apis}=all
  apis[0].listener.emit('closed',TAKEN,'')
  await waits(t,all,15)
  apis[1].listener.emit('closed',TAKEN,'')
  await waits(t,all,30)
  t.mock.timers.tick(59*MIN)
  apis[2].listener.emit('closed',TAKEN,'') // 59 minutes are not enough
  await waits(t,all,30)
  t.mock.timers.tick(60*MIN)
  apis[3].listener.emit('closed',TAKEN,'')
  await waits(t,all,15)
})

test('Zalo Web: ordinary drops keep their own short ladder and do not lengthen the wait',async t=>{
  const all=await link(t), {receiver,apis,log}=all
  const logins=()=>log.filter(row=>row[0]==='login').length
  for (const [i,wait] of [[0,5000],[1,10000],[2,20000]]) {
    apis[i].listener.emit('closed',1006,'')
    assert.equal(receiver.status().state,'connecting')
    t.mock.timers.tick(wait-1)
    await settle()
    assert.equal(logins(),i)
    t.mock.timers.tick(1)
    await settle()
    assert.equal(logins(),i+1)
    apis[i+1].listener.emit('connected')
  }
  apis[3].listener.emit('closed',TAKEN,'')
  await waits(t,all,15)
  apis[4].listener.emit('closed',1006,'') // the ladder goes on from where it was
  t.mock.timers.tick(40000)
  await settle()
  assert.equal(logins(),5)
})

test('Zalo Web: closing the receiver during the wait cancels the return',async t=>{
  const {receiver,apis,log}=await link(t)
  apis[0].listener.emit('closed',TAKEN,'')
  receiver.close()
  t.mock.timers.tick(3*3600000)
  await settle()
  assert.equal(log.filter(row=>row[0]==='login').length,0)
})

test('network trouble slows down, a refused session stops and asks for a new code',async t=>{
  const errors=[], refused=Object.assign(Error('no'),{name:'ZcaApiError'})
  const {receiver,apis,log,codes}=await link(t,fake({refuse:()=>errors.shift()}))
  const logins=()=>log.filter(row=>row[0]==='login').length
  errors.push(...Array(3).fill(TypeError('fetch failed')),...Array(4).fill(refused))
  apis[0].listener.emit('closed',1006,'')
  for (const [wait,count] of [[5000,1],[5000,1],[5000,2],[20000,3]]) {
    t.mock.timers.tick(wait)
    await settle()
    assert.equal(logins(),count)
  }
  t.mock.timers.tick(40000)
  await settle()
  for (const minutes of [1,2,3]) {
    t.mock.timers.tick(minutes*60000)
    await settle()
  }
  assert.equal(receiver.status().state,'expired')
  t.mock.timers.tick(24*3600000)
  await settle()
  assert.equal(logins(),7)
  receiver.pairing('start',{session:owner})
  codes[1].show()
  receiver.pairing('cancel',{session:owner})
  assert.equal(receiver.status().state,'expired')
})

test('disconnect signs out at Zalo and erases the session',async t=>{
  const {receiver,db,log,apis}=await link(t)
  apis[0].listener.emit('message',direct(1))
  await settle()
  assert.equal(db.name('user:'+PEER),'Lan')
  const done=await receiver.revoke()
  assert.deepEqual([done.state,done.linked,done.check_phone,done.pending],['new',false,false,1])
  assert.ok(log.includes('logout'))
  assert.equal(db.session(),undefined)
  assert.equal(db.name('user:'+PEER),undefined)
  apis[0].listener.emit('closed',1000,'')
  t.mock.timers.tick(3600000)
  await settle()
  assert.equal(log.filter(row=>row[0]==='login').length,0)
})

test('disconnect without an answer still erases and warns',async t=>{
  const {receiver,db,apis}=await link(t)
  apis[0].logout=()=>new Promise(()=>{})
  const done=receiver.revoke()
  t.mock.timers.tick(10000)
  assert.equal((await done).check_phone,true)
  assert.equal(db.session(),undefined)
})

test('sending: one call, clear outcomes, no retries',async t=>{
  const {receiver,log,apis}=await link(t)
  assert.deepEqual(await receiver.send({kind:'group',id:GROUP,text:'hi'}),{result:'sent',message_id:'9'})
  assert.deepEqual(log.at(-1),['send',{msg:'hi'},GROUP,1])
  for (const [error,result] of [[Object.assign(Error('x'),{name:'ZcaApiError',code:-201}),{result:'rejected',code:-201}],
    [Object.assign(Error('x'),{name:'ZcaApiError',code:null}),{result:'unknown'}],[TypeError('fetch failed'),{result:'unknown'}]]) {
    apis[0].sendMessage=async()=>{throw error}
    assert.deepEqual(await receiver.send({kind:'user',id:PEER,text:'hi'}),result)
  }
  for (const bad of [{kind:'all',id:PEER,text:'x'},{kind:'user',id:'../x',text:'x'},{kind:'user',id:PEER,text:' '}]) {
    await assert.rejects(receiver.send(bad))
  }
})

test('the vault is encrypted and a restart resumes without a code',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'zalo-test-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  t.mock.timers.enable({apis:['setTimeout','setInterval','Date'],now:NOW})
  let db=store(path,key)
  const one=fake(), first=client(db,one.make)
  first.pairing('start',{session:owner})
  one.codes[0].confirm()
  await settle()
  one.apis[0].listener.emit('message',direct(1))
  await settle()
  first.close()
  db.close()
  const bytes=readFileSync(path).toString('latin1')
  for (const word of ['fixture-','Lan']) assert.equal(bytes.includes(word),false)
  db=store(path,key)
  const two=fake(), second=client(db,two.make)
  await settle()
  assert.deepEqual(two.log,[['login','fixture-imei'],'listen'])
  assert.equal(second.status().pending,1)
  second.close()
  db.close()
})

test('an event leaves the queue only after a valid answer of the gateway',async t=>{
  const {db,apis}=await link(t)
  apis[0].listener.emit('message',direct(1))
  await settle()
  const send=body=>e=>deliver(e,async(url,options)=>{
    assert.equal(url,'http://gateway:8000/event/zalo')
    assert.equal(options.redirect,'error')
    return Response.json(body)
  })
  assert.equal(await drain(db,send({ok:true})),false)
  assert.equal(db.stats().pending,1)
  t.mock.timers.tick(5000)
  assert.equal(await drain(db,send({ok:true,event_id:5})),true)
  assert.equal(db.stats().pending,0)
})

// The gateway is a fake: a status per event id, or a thrown error for a broken network.
const REFUSED=[400,402,405,409,410,413,415,422,451,499]
const TRANSIENT=[401,403,404,408,429,500,502,503,504]
function queue(t, ids, file=':memory:', key=randomBytes(32)) {
  t.mock.timers.enable({apis:['Date'],now:NOW})
  const db=store(file,key)
  t.after(()=>{try {db.close()} catch {}})
  db.ingest(ids.map(id=>({source_event_id:'zalo:'+id,occurred_at:new Date(NOW).toISOString(),content_text:'fixture-text '+id})))
  return db
}
function gateway(answer) {
  const calls=[]
  const send=e=>deliver(e,async(url,options)=>{
    const id=JSON.parse(options.body).source_event_id.slice(5)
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
    assert.deepEqual(db.refusal('zalo:1'),{status,at:NOW})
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
    assert.deepEqual([db.stats().pending,db.stats().rejected,db.refusal('zalo:1')],[1,0,undefined])
    const ok=gateway(()=>200)
    assert.equal(await drain(db,ok.send),true)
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

test('the status counts refusals apart and keeps the error flag for faults only',async t=>{
  const {db,receiver,apis}=await link(t)
  apis[0].listener.emit('message',direct(1))
  apis[0].listener.emit('message',direct(2))
  await settle()
  let answer=422
  const send=e=>deliver(e,async()=>new Response(null,{status:answer}))
  const pass=async()=>receiver.deliveryError(!(await drain(db,send,()=>{})))
  await pass()
  let status=receiver.status()
  assert.deepEqual([status.rejected,status.pending,status.delivery_error],[2,0,false])
  apis[0].listener.emit('message',direct(3))
  await settle()
  answer=500
  await pass()
  status=receiver.status()
  assert.deepEqual([status.rejected,status.pending,status.delivery_error],[2,1,true])
})

test('a refused event survives a restart encrypted and stays out of the line',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'zalo-refused-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  let db=queue(t,['1'],path,key)
  await drain(db,gateway(()=>422).send,()=>{})
  db.close()
  assert.equal(readFileSync(path).toString('latin1').includes('fixture-text'),false)
  db=store(path,key)
  assert.deepEqual([db.stats().rejected,db.stats().delivered,db.next()],[1,0,undefined])
  assert.deepEqual(db.refusal('zalo:1'),{status:422,at:NOW})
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

test('a store from before refusals gains the new columns and keeps its line',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'zalo-old-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const old=await oldStore(path)
  old.db.close()
  const db=queue(t,['1'],path,key)
  assert.deepEqual([db.stats().pending,db.stats().rejected],[1,0])
  db.close()
})

test('the upgrade is one transaction: a crash between the two columns leaves the old table',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'zalo-upgrade-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const old=await oldStore(path)
  assert.throws(()=>upgrade(old.broken),/fixture-crash/)
  assert.deepEqual(old.columns(),['id','payload','at','retry','due'])
  old.db.close()
  const db=queue(t,['1'],path,key)
  await drain(db,gateway(()=>422).send,()=>{})
  assert.deepEqual([db.refusal('zalo:1'),db.stats().rejected],[{status:422,at:NOW},1])
  db.close()
})

test('a store half-upgraded by the earlier version gets the missing column',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'zalo-half-')), path=join(folder,'t.sqlite'), key=randomBytes(32)
  t.after(()=>rmSync(folder,{recursive:true,force:true}))
  const old=await oldStore(path,', rejected INTEGER')
  old.db.close()
  const db=queue(t,['1'],path,key)
  await drain(db,gateway(()=>422).send,()=>{})
  assert.deepEqual([db.refusal('zalo:1'),db.stats().pending],[{status:422,at:NOW},0])
  db.close()
})
