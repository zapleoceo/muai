import {Browsers, DEFAULT_CONNECTION_CONFIG, DisconnectReason, makeWASocket} from '@whiskeysockets/baileys'
import QRCode from 'qrcode'
import {eventId,identity,receiver} from './events.mjs'
import {send as transmit} from './send.mjs'

// The dashboard sends the hash of its verified session. A poll never starts a socket.
export function client(db, make=makeWASocket, clock=Date.now, bind=()=>true) {
  let inbox=receiver(db), sock, attempt, retry, failures=0, closed=false
  let state='new', failedDelivery=false, revoking=false
  const linked=()=>Boolean(db.state.creds.me?.id)
  function disconnect() {
    const old=sock
    sock=null
    clearTimeout(retry)
    try {old?.end()} catch {}
  }
  function finish() {
    clearTimeout(attempt?.timer)
    attempt=null
  }
  function unlink(next) {
    disconnect()
    finish()
    db.reset()
    inbox=receiver(db)
    state=next
    failedDelivery=false
  }
  function connect() {
    if (sock || closed || revoking || (!linked() && !attempt)) return
    state='connecting'
    const logger=DEFAULT_CONNECTION_CONFIG.logger.child({})
    logger.level='silent'
    // A late key update from a closed socket must not modify a new pairing.
    let active
    const current=()=>!closed && !revoking && (!active || active===sock)
    const keys=Object.fromEntries(Object.entries(db.state.keys).map(([name,fn])=>[name,(...args)=>{
      if (current()) return fn(...args)
      if (name==='list' || name==='listIds') return []
      return Promise.resolve(name==='get' ? {} : undefined)
    }]))
    active=sock=make({auth:{creds:db.state.creds,keys},logger,browser:Browsers.windows('Desktop'),
      markOnlineOnConnect:false, emitOwnEvents:false, enableRecentMessageCache:false,
      getMessage:async()=>undefined, syncFullHistory:true, shouldSyncHistoryMessage:()=>true,
      shouldIgnoreJid:id=>/@(newsletter|broadcast)$/.test(id)})
    const on=(key,fn)=>active.ev.on(key,data=>{if(current()) fn(data)})
    on('creds.update',patch=>{
      Object.assign(db.state.creds,patch)
      if (linked() && !bind()) return unlink('duplicate')
      if (linked() && !db.get('linked_at')) db.remember('linked_at',String(clock()))
      db.save()
      if (linked()) finish()
    })
    on('messaging-history.set',batch=>{
      inbox.remember(batch)
      inbox.collect(batch.messages,true,clock())
    })
    on('lid-mapping.update',row=>inbox.remember({lidPnMappings:[row]}))
    for (const name of ['chats.upsert','groups.upsert']) on(name,chats=>inbox.remember({chats}))
    on('messages.upsert',batch=>inbox.collect(batch.messages,batch.type!=='notify',clock()))
    on('messages.reaction',rows=>inbox.react(rows))
    on('connection.update',({connection,qr,lastDisconnect})=>{
      if (qr) {
        if (!attempt || linked() || attempt.until<=clock()) {
          disconnect()
          finish()
          state='disconnected'
          return
        }
        // Only the raster stays in RAM, never the original pairing string.
        const {size,data}=QRCode.create(qr).modules
        attempt.image={size,pixels:Buffer.from(data).toString('base64')}
        state='pairing'
      }
      if (connection==='open') {
        if (!linked() || !bind()) return unlink('duplicate')
        finish()
        failures=0
        if (!db.get('linked_at')) db.remember('linked_at',String(clock()))
        db.save()
        state='connected'
      }
      if (connection!=='close') return
      sock=null
      if (attempt) attempt.image=null
      const code=lastDisconnect?.error?.output?.statusCode
      if (code===DisconnectReason.loggedOut) return unlink('new')
      if (code===DisconnectReason.connectionReplaced) {
        finish()
        state='error'
        return
      }
      state='connecting'
      const delay=code===DisconnectReason.restartRequired ? 500 : Math.min(60000,1500*2**Math.min(6,failures++))
      retry=setTimeout(connect,delay)
    })
  }
  function status() {
    return {state,linked:linked(),...db.stats(),delivery_error:failedDelivery}
  }
  function pairing(action,session) {
    if (!/^[a-f0-9]{64}$/.test(session)) throw Error('session')
    if (attempt && attempt.until<=clock() && !linked()) unlink('new')
    if (linked()) return status()
    if (attempt && attempt.session!==session) return {state:'busy'}
    if (action==='cancel' && attempt) unlink('new')
    if (action==='start' && !attempt) {
      attempt={session,until:clock()+120000,timer:setTimeout(()=>{
        if (!linked()) unlink('new')
      },120000)}
      failures=0
      connect()
    }
    return {...status(), image:attempt?.image, remaining:attempt ? Math.ceil((attempt.until-clock())/1000) : 0}
  }
  async function revoke() {
    if (!linked() || revoking) throw Error('inactive')
    revoking=true
    clearTimeout(retry)
    let check_phone=true, timer
    try {
      if (sock && state==='connected') {
        await Promise.race([sock.logout(),new Promise((_,reject)=>{timer=setTimeout(reject,1200)})])
        check_phone=false
      }
    } catch {
      // Local revocation must also work while WhatsApp is offline.
    } finally {
      clearTimeout(timer)
      unlink('new')
      revoking=false
    }
    return {...status(),check_phone}
  }
  async function send(body) {
    if (!sock || state!=='connected') return {result:'offline'}
    const used=sock, account=identity(db.state.creds.me.id)
    const {message,...outcome}=await transmit(used,db,account,body)
    // A pairing changed during the wait must not receive the old account's record.
    if (outcome.result!=='sent' || used!==sock) return outcome
    if (body.mode!=='react') {
      // The library does not report our own sends, so the history learns about them here.
      inbox.collect([message],false,clock())
      return outcome
    }
    const id=eventId(account,body.chat,body.target.id)
    inbox.own(id,body.text)
    return {...outcome,reaction:inbox.reactions([id])[id].find(r=>r.from_me)?.emoji || ''}
  }
  if (linked() && bind()) connect()
  return {status,pairing,revoke,send,reactions:ids=>inbox.reactions(ids),deliveryError:bad=>{failedDelivery=bad},
    close(){closed=true;finish();disconnect()}}
}
