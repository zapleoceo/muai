import {event,label,nameKey,place} from './events.mjs'

const LOOKUP=8000
const within=(ms,promise)=>{
  let timer
  return Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(reject,ms)})]).finally(()=>clearTimeout(timer))
}
const older=(a,b)=>b===null || BigInt(a)<BigInt(b)

// One connected account: names of chats and the way back through the history Zalo still gives out.
export function inbox(db, api, {self,linkedAt,clock=Date.now}) {
  const asked=new Set(), oldest=new Map()
  let line=Promise.resolve()

  async function learn(messages) {
    const wanted={group:new Set(),user:new Set()}
    for (const message of messages) {
      const {group,mine,chat,author}=place(message,self)
      if (!mine) db.rename(nameKey(false,author),label(message.data?.dName))
      const key=nameKey(group,chat)
      if (!/^\d+$/.test(chat) || asked.has(key) || db.name(key)) continue
      asked.add(key)
      wanted[group ? 'group' : 'user'].add(chat)
    }
    // Without a name the chat keeps its number: a failed lookup must not lose a message.
    if (wanted.group.size) {
      const info=await within(LOOKUP,api.getGroupInfo([...wanted.group])).catch(()=>null)
      for (const [id,group] of Object.entries(info?.gridInfoMap || {})) db.rename(nameKey(true,id),label(group?.name))
    }
    if (wanted.user.size) {
      const info=await within(LOOKUP,api.getUserInfo([...wanted.user])).catch(()=>null)
      for (const user of Object.values(info?.changed_profiles || {})) {
        if (user?.userId) db.rename(nameKey(false,user.userId),label(user.displayName || user.zaloName))
      }
    }
  }
  // Only what is older than the link is history: a message missed while offline is still a new one.
  async function take(messages) {
    await learn(messages)
    const events=messages.map(m=>event(m,{self,linkedAt,name:id=>db.name(id),now:clock()})).filter(Boolean)
    return {found:events.length,added:db.ingest(events)}
  }
  // Pages go back until Zalo has nothing older or the page is already known.
  async function page(messages, type) {
    const {found,added}=await take(messages)
    const previous=oldest.get(type) ?? null
    let first=previous
    for (const {data} of messages) if (/^\d+$/.test(data?.msgId) && older(data.msgId,first)) first=data.msgId
    if (first===previous || (found && !added)) return
    oldest.set(type,first)
    api.listener.requestOldMessages(type,first)
  }
  const queued=job=>(line=line.then(job))
  return {
    live:message=>queued(()=>take([message])),
    page:(messages,type)=>queued(()=>page(messages,type)),
    history(){for (const type of [0,1]) api.listener.requestOldMessages(type,null)},
  }
}
