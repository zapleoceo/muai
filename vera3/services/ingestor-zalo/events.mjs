import {createHash} from 'node:crypto'

const hash=text=>createHash('sha256').update(text).digest('hex')
const clean=text=>typeof text==='string' ? text.replaceAll('\0','').trim() : ''
export const label=text=>clean(text).replace(/[\r\n]+/g,' ').slice(0,180)
const media={'chat.photo':['image','фото'],'chat.gif':['image','GIF'],'chat.doodle':['image','рисунок'],
  'chat.video.msg':['video','видео'],'chat.voice':['audio','голосовое сообщение'],
  'share.file':['document','файл'],'chat.sticker':['sticker','стикер']}
const others={'chat.location.new':'геопозиция','group.poll':'опрос','chat.todo':'задача',
  'chat.recommended':'ссылка','chat.link':'ссылка'}
const service=new Set(['chat.delete','chat.undo'])

export const identity=uid=>'zalo:'+hash(String(uid)).slice(0,24)
export const nameKey=(group,id)=>(group ? 'group:' : 'user:')+id

// Old messages may carry our own id where live ones carry "0".
export function place(message, self) {
  const {data={},type,threadId}=message, group=type===1
  const mine=message.isSelf===true || String(data.uidFrom)===self
  const chat=String(!group && mine ? data.idTo : threadId)
  return {group,mine,chat,author:mine ? self : String(data.uidFrom)}
}

function body(type, content) {
  if (typeof content==='string') return clean(content)
  const title=clean(content?.title), about=clean(content?.description)
  if (media[type]) return title || '['+media[type][1]+']'
  const parts=['['+(others[type] || 'сообщение Zalo: '+label(type))+']',title,about]
  if (type==='chat.recommended' || type==='chat.link') parts.push(clean(content?.href))
  return [...new Set(parts.filter(Boolean))].join('\n')
}

export function event(message, {self,history=false,linkedAt=0,name=()=>undefined,now=Date.now()}) {
  const data=message?.data
  if (!data?.msgId || !data.uidFrom || service.has(data.msgType) || data.content?.deleteMsg) return
  const at=Number(data.ts)
  if (!Number.isFinite(at) || at<=0 || at>now+300000) return
  const text=body(data.msgType,data.content)
  if (!text) return
  const {group,mine,chat,author}=place(message,self)
  if (!/^\d+$/.test(chat)) return
  const sender=mine ? 'Я' : label(data.dName) || name(nameKey(false,author)) || author
  const title=name(nameKey(group,chat)) || (group || mine ? chat : sender)
  const role=mine ? 'self' : 'counterparty', direction=mine ? 'sent' : 'received'
  const category=group ? 'group' : 'private', account=identity(self)
  const kind=media[data.msgType]?.[0] || null
  const meta={author_role:role,author_label:sender,direction,from_me:mine,sender_id:author,sender_name:sender,
    chat_id:chat,chat_title:title,chat_type:category,chat_kind:category,is_group:group,
    message_id:String(data.msgId),history:history || at<linkedAt-1000,media_kind:kind}
  if (kind) meta.media_meta={name:data.msgType==='share.file' ? label(data.content?.title) : ''}
  return {source:'zalo',source_event_id:'zalo:'+hash(JSON.stringify([account,category,chat,String(data.msgId)])),
    account,category,occurred_at:new Date(at).toISOString(),metadata:meta,
    content_text:['Author: '+sender+' ['+role+']','Chat: '+title,'Direction: '+direction,'---',text].join('\n')}
}
