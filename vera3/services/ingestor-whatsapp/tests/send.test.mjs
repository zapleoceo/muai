import {test} from 'node:test'
import assert from 'node:assert/strict'
import {randomBytes} from 'node:crypto'
import {EventEmitter} from 'node:events'
import {mkdtempSync,rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {proto} from '@whiskeysockets/baileys'
import {accounts} from '../accounts.mjs'
import {client} from '../client.mjs'
import {eventId,identity,receiver} from '../events.mjs'
import {send} from '../send.mjs'
import {store} from '../store.mjs'

const now=1800000000000
const self='101:2@s.whatsapp.net', peer='202@s.whatsapp.net', group='77@g.us', account=identity(self)
const row=(id,keys={})=>proto.WebMessageInfo.fromObject({key:{id,remoteJid:peer,fromMe:false,...keys},
  messageTimestamp:now/1000-60,message:{conversation:'fixture-only'}})
const target=(id,extra={})=>({id,from_me:false,sender:peer,text:'fixture-only',...extra})

// A fake library socket: nothing here reaches WhatsApp.
function fake(ack=async()=>({attrs:{}})) {
  const calls=[]
  return {calls,ev:new EventEmitter(),end(){},user:{id:self},waitForMessage:ack,
    groupMetadata:async()=>({addressingMode:'lid'}),
    signalRepository:{lidMapping:{getLIDForPN:async pn=>pn===peer ? '900:0@lid' : null,getPNForLID:async()=>null}},
    async sendMessage(chat,content,options) {
      calls.push({chat,content,options})
      return proto.WebMessageInfo.fromObject({key:{id:options.messageId,remoteJid:chat,fromMe:true},
        messageTimestamp:now/1000,message:{conversation:content.text || 'x'}})
    }}
}
function setup(t,rows=[row('one'),row('two',{remoteJid:group,participant:peer})]) {
  const db=store(':memory:',randomBytes(32))
  t.after(()=>db.close())
  db.state.creds.me={id:self}
  db.remember('linked_at',String(now))
  receiver(db).collect(rows,true,now)
  return db
}

test('text, reply and reaction carry the exact chat and message',async t=>{
  const db=setup(t), sock=fake()
  const go=body=>send(sock,db,account,body)
  assert.equal((await go({chat:peer,mode:'message',text:' hello '})).result,'sent')
  assert.deepEqual(sock.calls[0].content,{text:' hello ',linkPreview:null})
  await go({chat:peer,mode:'reply',text:'yes',target:target('one')})
  assert.deepEqual(sock.calls[1].options.quoted,{key:{remoteJid:peer,fromMe:false,id:'one'},message:{conversation:'fixture-only'}})
  await go({chat:peer,mode:'react',text:'❤️',target:target('one')})
  assert.deepEqual(sock.calls[2].content,{react:{text:'❤️',key:{remoteJid:peer,fromMe:false,id:'one'}}})
  await go({chat:group,mode:'react',text:'',target:target('two')})
  assert.deepEqual(sock.calls[3].content.react,{text:'',key:{remoteJid:group,fromMe:false,id:'two',participant:'900@lid'}})
})

test('unknown messages, foreign accounts and malformed requests send nothing',async t=>{
  const db=setup(t), sock=fake()
  const react={chat:peer,mode:'react',text:'❤️',target:target('one')}
  for (const [owner,body] of [[account,{...react,target:target('missing')}],[account,{...react,chat:'303@s.whatsapp.net'}],
    ['wa:other',react],[account,{...react,text:'love'}],[account,{...react,text:'❤️👍'}],[account,{...react,target:undefined}],
    [account,{chat:'status@broadcast',mode:'message',text:'x'}],[account,{chat:peer,mode:'message',text:' '}],
    [account,{chat:peer,mode:'delete',text:'x',target:target('one')}],
    [account,{chat:group,mode:'react',text:'👍',target:target('two',{sender:'404@s.whatsapp.net'})}]]) {
    assert.deepEqual(await send(sock,db,owner,body),{result:'rejected'})
  }
  assert.equal(sock.calls.length,0)
})

test('only a server acknowledgement is a success, and nothing is repeated',async t=>{
  const db=setup(t), body={chat:peer,mode:'message',text:'x'}
  const refused=fake(async()=>({attrs:{error:'463'}})), silent=fake(async()=>{throw Error('timeout')}), broken=fake()
  broken.sendMessage=async()=>{throw Error('closed')}
  assert.equal((await send(refused,db,account,body)).result,'rejected')
  assert.equal((await send(silent,db,account,body)).result,'unknown')
  assert.equal((await send(broken,db,account,body)).result,'unknown')
  assert.deepEqual([refused.calls.length,silent.calls.length],[1,1])
})

test('reaction set, changed and removed is read back; own text joins the history once',async t=>{
  const db=setup(t), sock=fake(), wa=client(db,()=>sock,()=>now), id=eventId(account,peer,'one')
  t.after(()=>wa.close())
  const react=text=>wa.send({chat:peer,mode:'react',text,target:target('one')})
  assert.deepEqual(await react('❤️'),{result:'offline'})
  sock.ev.emit('connection.update',{connection:'open'})
  for (const text of ['❤️','👍']) {
    assert.equal((await react(text)).reaction,text)
    assert.deepEqual(wa.reactions([id])[id],[{sender_id:'101@s.whatsapp.net',emoji:text,from_me:true}])
  }
  assert.equal((await react('')).reaction,'')
  assert.deepEqual(wa.reactions([id])[id],[])
  sock.waitForMessage=async()=>{throw Error('timeout')}
  assert.equal((await react('❤️')).result,'unknown')
  assert.deepEqual(wa.reactions([id])[id],[])
  sock.waitForMessage=async()=>({attrs:{}})
  const before=db.stats().pending
  assert.equal((await wa.send({chat:peer,mode:'message',text:'hello'})).result,'sent')
  assert.equal(db.stats().pending,before+1)
  sock.ev.emit('connection.update',{connection:'close'})
  assert.deepEqual(await react('❤️'),{result:'offline'})
  assert.equal(sock.calls.length,5)
})

test('incoming reactions are kept per person and only for known messages',t=>{
  const db=setup(t), rx=receiver(db), one=eventId(account,peer,'one'), two=eventId(account,group,'two')
  const from=(target,text,key)=>({key:{id:target},reaction:{text,key:{id:'r',fromMe:false,...key}}})
  rx.react([from('one','👍',{remoteJid:peer}),from('ghost','👍',{remoteJid:peer}),
    from('two','🔥',{remoteJid:group,participant:peer}),from('two','❤️',{remoteJid:group,participant:'303@s.whatsapp.net'})])
  assert.deepEqual(rx.reactions([one])[one],[{sender_id:peer,emoji:'👍',from_me:false}])
  assert.equal(rx.reactions([two])[two].length,2)
  assert.equal(db.reactions(eventId(account,peer,'ghost')),undefined)
  rx.react([from('two','',{remoteJid:group,participant:peer})])
  assert.deepEqual(rx.reactions([two])[two].map(r=>r.emoji),['❤️'])
})

test('several accounts: each request reaches only its own one',async t=>{
  const folder=mkdtempSync(join(tmpdir(),'send-test-')), key=randomBytes(32), socks=[]
  const all=accounts(folder,key,()=>{const s=fake();socks.push(s);return s},()=>now)
  t.after(async()=>{await all.close();rmSync(folder,{recursive:true,force:true})})
  const session='a'.repeat(64)
  for (const [i,[id,name,me]] of [['primary',undefined,self],['b'.repeat(16),'Second','505@s.whatsapp.net']].entries()) {
    await all.action('start',{session,id,name})
    socks[i].ev.emit('creds.update',{me:{id:me}})
    socks[i].ev.emit('connection.update',{connection:'open'})
  }
  const second=identity('505@s.whatsapp.net')
  assert.deepEqual(all.linked().accounts.map(a=>a.account),[account,second])
  assert.deepEqual(all.ready({account:second}),{ready:true})
  assert.equal((await all.send({account:second,chat:peer,mode:'message',text:'x'})).result,'sent')
  assert.deepEqual(socks.map(s=>s.calls.length),[0,1])
  for (const call of [()=>all.ready({account:'wa:none'}),()=>all.ready({}),()=>all.send({account:'wa:none'}),
    ()=>all.reactions({account:'wa:none',ids:[]}),()=>all.reactions({account,ids:Array(51).fill('x')})]) assert.throws(call)
})
