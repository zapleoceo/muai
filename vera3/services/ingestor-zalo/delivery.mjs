import {drain as outbox,post} from './outbox.mjs'

export function deliver(event, transport=fetch) {
  return post('http://gateway:8000/event/zalo',event,transport)
}

export function drain(db, send=deliver, log) {
  return outbox(db,send,log)
}
