import {Browsers, DEFAULT_CONNECTION_CONFIG, DisconnectReason, makeWASocket} from '@whiskeysockets/baileys'
import QRCode from 'qrcode'
import {receiver} from './events.mjs'

// The dashboard sends the hash of its verified session. A poll never starts a socket.
export function client(db, make=makeWASocket, clock=Date.now) {
  let inbox=receiver(db), sock, attempt, retry, failures=0, closed=false
  let state='new', failedDelivery=false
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
    if (sock || closed || (!linked() && !attempt)) return
    state='connecting'
    const logger=DEFAULT_CONNECTION_CONFIG.logger.child({})
    logger.level='silent'
    const active=sock=make({auth:db.state,logger,browser:Browsers.windows('Desktop'),
      markOnlineOnConnect:false, emitOwnEvents:false, enableRecentMessageCache:false,
      getMessage:async()=>undefined, syncFullHistory:true, shouldSyncHistoryMessage:()=>true,
      shouldIgnoreJid:id=>/@(newsletter|broadcast)$/.test(id)})
    const on=(key,fn)=>active.ev.on(key,data=>{if(active===sock && !closed) fn(data)})
    on('creds.update',patch=>{
      Object.assign(db.state.creds,patch)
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
  if (linked()) connect()
  return {status,pairing,deliveryError:bad=>{failedDelivery=bad},
    close(){closed=true;finish();disconnect()}}
}
