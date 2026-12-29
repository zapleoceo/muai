import {generateMessageIDV2} from '@whiskeysockets/baileys'
import {eventId,jid} from './events.mjs'

const ACK_MS=45000, MAX_TEXT=20000
const validId=/^[\w.-]{1,128}$/
const emoji=/^(\p{RGI_Emoji}|\p{Extended_Pictographic})$/v

function valid({chat,text,mode,target}) {
  if (!chat || jid(chat)!==chat || typeof text!=='string') return false
  if (mode==='message') return Boolean(text.trim()) && text.length<=MAX_TEXT
  if (!target || !validId.test(target.id) || typeof target.from_me!=='boolean') return false
  return mode==='react' ? text==='' || emoji.test(text) : mode==='reply' && Boolean(text.trim()) && text.length<=MAX_TEXT
}

// A group names its members either by phone or by LID; a key in the other form points at nobody.
async function author(sock, chat, sender) {
  const {addressingMode}=await sock.groupMetadata(chat)
  const lid=addressingMode==='lid', known=jid(sender)
  if (!known) throw Error('sender')
  if (known.endsWith('@lid')===lid) return known
  const map=sock.signalRepository.lidMapping
  const found=jid(await (lid ? map.getLIDForPN(known) : map.getPNForLID(known)))
  if (!found) throw Error('sender')
  return found
}

// One attempt. "sent" needs the server's own acknowledgement; anything unclear stays "unknown".
export async function send(sock, db, account, body, wait=ACK_MS) {
  if (!valid(body)) return {result:'rejected'}
  const {chat,text,mode,target}=body
  let content={text,linkPreview:null}, quoted
  if (mode!=='message') {
    if (!db.knows(eventId(account,chat,target.id))) return {result:'rejected'}
    const key={remoteJid:chat,fromMe:target.from_me,id:target.id}
    try {
      if (chat.endsWith('@g.us')) key.participant=await author(sock,chat,target.sender)
    } catch {
      return {result:'rejected'}
    }
    if (mode==='react') content={react:{text,key}}
    else quoted={key,message:{conversation:String(target.text || '')}}
  }
  const messageId=generateMessageIDV2(sock.user?.id)
  // The listener goes first: the acknowledgement can arrive before sendMessage returns.
  const receipt=sock.waitForMessage(messageId,wait).then(node=>node?.attrs?.error ? 'rejected' : 'sent',()=>'unknown')
  let message
  try {
    message=await sock.sendMessage(chat,content,{messageId,quoted})
  } catch {
    return {result:'unknown',message_id:messageId}
  }
  return {result:await receipt,message_id:messageId,message}
}
