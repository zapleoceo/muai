import {createHash} from 'node:crypto'
import {getContentType, jidNormalizedUser, normalizeMessageContent} from '@whiskeysockets/baileys'

const hash = text => createHash('sha256').update(text).digest('hex')
const clean = text => typeof text === 'string' ? text.replaceAll('\0','').trim() : ''
const label = text => clean(text).replace(/[\r\n]+/g,' ').slice(0,180)
const types = {imageMessage:'image', videoMessage:'video', documentMessage:'document',
  stickerMessage:'sticker', audioMessage:'audio'}
const oneTime = msg => msg?.viewOnceMessage || msg?.viewOnceMessageV2 ||
  msg?.viewOnceMessageV2Extension || msg?.ephemeralMessage?.message?.viewOnceMessageV2

export function jid(value) {
  return typeof value === 'string' && /^[-\d:]+@(s\.whatsapp\.net|lid|g\.us)$/.test(value)
    ? jidNormalizedUser(value) : ''
}

export function identity(raw) {
  const self=jid(raw)
  return self ? 'wa:'+hash(self).slice(0,24) : null
}

// Keep the first observed chat identity stable across LID/phone replays and restarts.
export function receiver(db) {
  const titles = new Map()
  function peer(raw, alt) {
    const a = jid(raw), b = jid(alt)
    if (!a || a.endsWith('@g.us')) return a
    if (!b || b.endsWith('@g.us') || b.endsWith('@lid') === a.endsWith('@lid')) {
      const known=db.alias(a)
      if (!known) db.link(a,a)
      return known || a
    }
    const chosen = db.alias(a) || db.alias(b) || (a.endsWith('@lid') ? b : a)
    db.link(a, chosen)
    db.link(b, chosen)
    return chosen
  }
  function remember({chats=[], lidPnMappings=[]}) {
    for (const {lid,pn} of lidPnMappings) peer(lid,pn)
    for (const chat of chats) {
      const id = peer(chat.id)
      const title = label(chat.name || chat.subject || chat.displayName)
      if (id && title) titles.set(id,title)
    }
  }
  function event(row, history, now) {
    const key = row?.key
    const self = jid(db.state.creds.me?.id)
    if (!self || !key?.id || typeof key.fromMe !== 'boolean') return
    const at = Number(row.messageTimestamp)*1000
    if (!Number.isFinite(at) || at <= 0 || at > now+300000) return
    const chat = peer(key.remoteJid,key.remoteJidAlt)
    if (!chat) return
    const group = chat.endsWith('@g.us')
    const author = group ? peer(key.participant || row.participant,key.participantAlt) : chat
    if (!author && !key.fromMe) return
    const mine = key.fromMe || author === self || author === jid(db.state.creds.me?.lid)
    const original = row.message
    if (oneTime(original)) return
    const content = normalizeMessageContent(original)
    const type = content && getContentType(content)
    const part = content?.[type]
    if (!part || part.viewOnce) return
    const kind = types[type]
    const text = clean(type === 'conversation' ? part : type === 'extendedTextMessage'
      ? part.text : kind ? part.caption || part.fileName : part.name || part.displayName || part.address)
    if (!text && !kind) return
    const direction = mine ? 'sent' : 'received'
    const role = mine ? 'self' : 'counterparty'
    const sender = mine ? 'Я' : label(row.pushName) || author
    const title = titles.get(chat) || (group || mine ? chat : sender)
    const category = group ? 'group' : 'private'
    const account = identity(self)
    const profile = db.profile()
    if (profile && account !== profile.account) return
    const id = 'wa:'+hash(JSON.stringify([account,chat,key.id]))
    const meta = {...(profile ? {whatsapp_slot:profile.id,whatsapp_label:profile.name} : {}),
      author_role:role, author_label:sender, direction, from_me:mine,
      sender_id:mine ? self : author, sender_name:sender, chat_id:chat, chat_title:title,
      chat_type:category, chat_kind:category, is_group:group, message_id:key.id,
      history:history || at < Number(db.get('linked_at') || now)-1000, media_kind:kind || null}
    let file
    if (kind) {
      const size = Number(part.fileLength)
      const mime = label(part.mimetype).split(';')[0].toLowerCase()
      meta.media_meta = {name:label(part.fileName),mime: mime || (kind==='image'?'image/jpeg':''),
        size:Number.isSafeInteger(size) && size>0 ? size : null}
      // Neither a decryption key nor a provider URL belongs in Vera's event stream.
      if (part.mediaKey?.length === 32 && /^\/[^/\\]/.test(part.directPath || '')) {
        file = {account,kind,directPath:part.directPath,mediaKey:part.mediaKey,sha:part.fileSha256}
        meta.server_media = true
      }
    }
    return {file, data:{source:'whatsapp',source_event_id:id,account,category,
      occurred_at:new Date(at).toISOString(), metadata:meta,
      content_text:['Author: '+sender+' ['+role+']','Chat: '+title,'Direction: '+direction,
        '---',text || '['+kind+']'].join('\n')}}
  }
  function collect(rows=[], history=true, now=Date.now()) {
    let count=0
    for (let i=0;i<rows.length;i+=200) {
      count+=db.ingest(rows.slice(i,i+200).map(row=>event(row,history,now)))
    }
    return count
  }
  return {remember,collect}
}
