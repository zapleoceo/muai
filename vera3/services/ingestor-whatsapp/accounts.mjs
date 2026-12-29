import {createHmac,randomBytes} from 'node:crypto'
import {readdirSync,rmSync} from 'node:fs'
import {join} from 'node:path'
import {client} from './client.mjs'
import {drain,media} from './delivery.mjs'
import {identity} from './events.mjs'
import {store} from './store.mjs'

const validId=/^[a-f0-9]{16}$/
const validName=/^[\p{L}\p{M}\p{N} ._-]{1,40}$/u

// Slot IDs are opaque UI selectors. Only the original receiver uses the original key and path.
export function accounts(folder,key,make,clock=Date.now) {
  const slots=new Map()
  function open(id,name) {
    const primary=id==='primary'
    const file=join(folder,primary ? 'receiver.sqlite' : 'account-'+id+'.sqlite')
    const secret=primary ? key : createHmac('sha256',key).update('whatsapp:'+id).digest()
    const db=store(file,secret)
    const stored=db.profile()
    if (!primary && !stored && !name) {
      // A restart invalidates an unfinished QR. Never remove a linked vault.
      if (db.state.creds.me?.id) throw Error('missing profile')
      db.close()
      rmSync(file)
      return
    }
    const entry={id,name:stored?.name || name,db,file}
    slots.set(id,entry)
    function bind() {
      const account=identity(db.state.creds.me?.id)
      const previous=db.profile()
      if (!account || (previous && previous.account!==account)) return false
      for (const other of slots.values()) {
        if (other!==entry && other.db.profile()?.account===account) return false
      }
      if (!previous || !db.get('linked_at')) {
        db.bind({id,name:entry.name,account,revision:randomBytes(12).toString('hex')})
      }
      return true
    }
    entry.worker=client(db,make,clock,bind)
    return entry
  }
  open('primary','Основной')
  for (const file of readdirSync(folder).sort()) {
    const match=/^account-([a-f0-9]{16})\.sqlite$/.exec(file)
    if (match) open(match[1])
  }
  function status() {
    const list=Array.from(slots.values(),({id,name,worker,db})=>{
      const current=worker.status()
      return {id,name,...current,...(current.linked ? {revision:db.profile()?.revision} : {})}
    })
    const active=list.find(a=>a.state==='connected') || list.find(a=>a.linked) || list[0]
    return {state:active.state,linked:active.linked,
      earliest:list.map(a=>a.earliest).filter(Boolean).sort().at(0),
      latest:list.map(a=>a.latest).filter(Boolean).sort().at(-1),
      pending:list.reduce((n,a)=>n+a.pending,0),delivered:list.reduce((n,a)=>n+a.delivered,0),
      rejected:list.reduce((n,a)=>n+a.rejected,0),
      delivery_error:list.some(a=>a.delivery_error),accounts:list}
  }
  async function action(op,{session,id='primary',name,revision}) {
    if (!/^[a-f0-9]{64}$/.test(session) || (id!=='primary' && !validId.test(id))) throw Error('invalid')
    let entry=slots.get(id)
    if (op==='start' && name!==undefined) {
      if (typeof name!=='string' || !validName.test(name) || !name.trim()) throw Error('name')
      name=name.trim().normalize()
      if (entry && (entry.name!==name || entry.db.profile())) return {state:'busy'}
      if (!entry) {
        for (const other of slots.values()) {
          if (other.name.toLowerCase()===name.toLowerCase()) return {state:'name_taken'}
        }
        entry=open(id,name)
      }
    }
    if (!entry) throw Error('missing')
    if (op==='disconnect') {
      if (!revision || revision!==entry.db.profile()?.revision) throw Error('stale')
      return entry.worker.revoke()
    }
    const result=entry.worker.pairing(op,session)
    if (op==='cancel' && id!=='primary' && result.state==='new' && !entry.db.profile()) discard(entry)
    return result
  }
  function discard({id,worker,db,file}) {
    slots.delete(id)
    worker.close()
    db.close()
    rmSync(file)
  }
  function tick(send) {
    for (const entry of slots.values()) {
      const {db,worker,id}=entry
      if (entry.uploading) continue
      if (id!=='primary' && !db.profile()) {
        if (['new','duplicate','error','disconnected'].includes(worker.status().state)) {
          // Keep a failed attempt briefly so its browser can read the reason.
          if (!entry.expires) entry.expires=clock()+10000
          if (entry.expires<=clock()) discard(entry)
        } else entry.expires=null
        continue
      }
      entry.uploading=drain(db,send).then(ok=>worker.deliveryError(!ok)).finally(()=>{entry.uploading=null})
    }
  }
  async function download(body,fetcher) {
    return media(owner(body.account).db,body,fetcher)
  }
  function owner(account) {
    for (const entry of slots.values()) {
      if (account && entry.db.profile()?.account===account) return entry
    }
    throw Error('missing')
  }
  // For the MCP server: no QR, no revocation, no media keys.
  function linked() {
    return {accounts:Array.from(slots.values()).filter(e=>e.db.profile()).map(({name,worker,db})=>{
      const {state,linked,pending,latest}=worker.status()
      return {account:db.profile().account,name,state,linked,pending,latest}
    })}
  }
  const ready=({account})=>({ready:owner(account).worker.status().state==='connected'})
  const send=body=>owner(body.account).worker.send(body)
  function reactions({account,ids}) {
    if (!Array.isArray(ids) || ids.length>50 || ids.some(id=>typeof id!=='string')) throw Error('ids')
    return {reactions:owner(account).worker.reactions(ids)}
  }
  async function close() {
    for (const {worker} of slots.values()) worker.close()
    await Promise.all(Array.from(slots.values(),entry=>entry.uploading))
    for (const {db} of slots.values()) db.close()
  }
  return {status,action,tick,download,linked,ready,send,reactions,close}
}
