import {CloseReason,LoginQRCallbackEventType as QR,ThreadType,Zalo} from 'zca-js'
import {inbox} from './inbox.mjs'

const MINUTE=60000, PAIRING=2*MINUTE, CODE=100000, STABLE=30000, LOGOUT=10000, HOUR=60*MINUTE, REFUSALS=4
// Each return to Zalo signs the owner out of Zalo Web, so never sooner than YIELD, and at most YIELD_MAX apart.
const YIELD=15*MINUTE, YIELD_MAX=30*MINUTE
const language='vi'
// The library is pinned, so its version check at npm is off.
const library=()=>new Zalo({selfListen:true,checkUpdate:false,logging:false})
const refusedLogin=error=>error?.name==='ZcaApiError' && !/^Failed to fetch/.test(error.message)

// The dashboard sends the hash of its verified session. Without a scanned QR nothing contacts Zalo.
export function client(db, make=library, clock=Date.now) {
  let session=db.session(), state=session ? 'connecting' : 'new'
  let api, attempt, retry, saver, logging=false, closed=false, failedDelivery=false
  let failures=0, refusals=0, replaced=0, since=0, retryAt=0

  function drop() {
    const old=api
    api=null
    clearTimeout(retry)
    clearInterval(saver)
    try {old?.listener.stop()} catch {}
  }
  function finish() {
    const old=attempt
    attempt=null
    clearTimeout(old?.timer)
    try {old?.abort?.()} catch {}
  }
  const rest=next=>{finish(); state=session ? 'expired' : next}

  function remember(live) {
    const {imei,userAgent,cookie}=live.getContext()
    session={...session,imei,userAgent,language,cookie:cookie.toJSON().cookies}
    db.save(session)
  }
  function later(delay) {
    clearTimeout(retry)
    retryAt=clock()+delay
    retry=setTimeout(connect,delay)
  }
  // Zalo keeps one web client per account. Back off so that Vera does not fight the owner's own Zalo Web.
  function reconnect(code) {
    if (code===CloseReason.DuplicateConnection) {
      state='replaced'
      return later(Math.min(YIELD_MAX,YIELD*2**Math.min(8,replaced++)))
    }
    state='connecting'
    later(Math.min(15*MINUTE,5000*2**Math.min(8,failures++)))
  }
  function attach(live) {
    api=live
    const self=String(live.getOwnId())
    // A new code after a lost session is the same link: messages missed in between are still new.
    if (session?.self!==self) session={...session,self,linkedAt:clock()}
    remember(live)
    const box=inbox(db,live,{self,linkedAt:session.linkedAt,clock})
    const on=(name,fn)=>live.listener.on(name,(...args)=>{if (api===live && !closed) fn(...args)})
    on('connected',()=>{state='connected'; since=clock(); refusals=0})
    on('cipher_key',()=>box.history())
    on('message',message=>box.live(message))
    on('old_messages',(messages,type)=>box.page(messages,type))
    on('closed',code=>{
      const lasted=since ? clock()-since : 0
      since=0
      if (lasted>=STABLE) failures=0
      if (lasted>=HOUR) replaced=0
      drop()
      reconnect(code)
    })
    live.listener.on('error',()=>{}) // The close event that follows schedules the retry.
    clearInterval(saver)
    saver=setInterval(()=>{if (api===live) remember(live)},HOUR)
    state='connecting'
    live.listener.start({retryOnClose:false})
  }
  async function connect() {
    if (closed || api || logging || !session) return
    clearTimeout(retry)
    logging=true
    state='connecting'
    const mine=session
    try {
      const live=await make().login({imei:mine.imei,userAgent:mine.userAgent,language,cookie:mine.cookie})
      logging=false
      if (!session) live.logout().catch(()=>{}) // Unlinked while this login was on its way.
      if (closed || session!==mine) return
      attach(live)
    } catch (error) {
      logging=false
      if (closed || session!==mine) return
      if (refusedLogin(error)) {
        if (++refusals>=REFUSALS) {state='expired'; return}
        return later(refusals*MINUTE)
      }
      reconnect()
    }
  }
  // Zalo keeps a code for 100 seconds from its birth, confirmation on the phone included.
  function expire(mine, delay) {
    clearTimeout(mine.timer)
    mine.until=clock()+delay
    mine.timer=setTimeout(()=>rest('new'),delay)
  }
  function pair(owner) {
    const mine=attempt={session:owner}
    expire(mine,PAIRING)
    state='connecting'
    const current=()=>attempt===mine && !closed
    make().loginQR({language},({type,data,actions})=>{
      if (actions?.abort) mine.abort=actions.abort
      if (!current()) return mine.abort?.()
      if (type===QR.QRCodeGenerated) {mine.image=data.image; state='pairing'; expire(mine,CODE)}
      if (type===QR.QRCodeScanned) {mine.image=null; state='scanned'}
      if (type===QR.QRCodeExpired) rest('new')
      if (type===QR.QRCodeDeclined) rest('declined')
    }).then(live=>{
      // A code confirmed after cancelling must not leave a stray device on the account.
      if (!current()) return live.logout().catch(()=>{})
      mine.abort=null
      finish()
      failures=refusals=replaced=0
      attach(live)
    }).catch(()=>{if (current()) rest('error')})
  }

  function status() {
    const next=state==='replaced' ? {retry_at:new Date(retryAt).toISOString()} : {}
    return {state,linked:Boolean(session),...db.stats(),delivery_error:failedDelivery,...next}
  }
  function pairing(action,{session:owner}) {
    if (!/^[a-f0-9]{64}$/.test(owner)) throw Error('session')
    if (attempt && attempt.session!==owner) return {state:'busy'}
    if (action==='cancel' && attempt) rest('new')
    if (action==='start' && !attempt) {
      if (!session || state==='expired') pair(owner)
      else connect()
    }
    return {...status(),pairing:Boolean(attempt),image:attempt?.image || undefined,
      remaining:attempt ? Math.max(0,Math.ceil((attempt.until-clock())/1000)) : 0}
  }
  async function revoke() {
    if (!session) throw Error('inactive')
    finish()
    const live=api
    api=null
    let timer, check_phone=true
    try {
      if (live && state==='connected') {
        await Promise.race([live.logout(),new Promise((_,reject)=>{timer=setTimeout(reject,LOGOUT)})])
        check_phone=false
      }
    } catch {
      // The local copy is erased even when Zalo does not answer.
    }
    clearTimeout(timer)
    try {live?.listener.stop()} catch {}
    drop()
    session=null
    db.wipe()
    state='new'
    return {...status(),check_phone}
  }
  // "rejected" and "offline" mean nothing was sent. Anything unclear is "unknown": never repeat it blindly.
  async function send({kind,id,text}) {
    if (!['user','group'].includes(kind) || !/^\d{1,30}$/.test(id) || typeof text!=='string' || !text.trim()) throw Error('invalid')
    if (!api || state!=='connected') return {result:'offline'}
    try {
      const {message}=await api.sendMessage({msg:text},id,kind==='group' ? ThreadType.Group : ThreadType.User)
      return message?.msgId ? {result:'sent',message_id:String(message.msgId)} : {result:'unknown'}
    } catch (error) {
      return error?.name==='ZcaApiError' && Number.isInteger(error.code) ? {result:'rejected',code:error.code} : {result:'unknown'}
    }
  }
  if (session) connect()
  return {status,pairing,revoke,send,deliveryError:bad=>{failedDelivery=bad},
    close(){closed=true; finish(); drop()}}
}
