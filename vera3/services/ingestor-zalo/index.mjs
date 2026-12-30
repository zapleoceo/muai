import {randomBytes} from 'node:crypto'
import {chmodSync,existsSync,readFileSync,rmSync,writeFileSync} from 'node:fs'
import {createServer} from 'node:http'
import {client} from './client.mjs'
import {drain} from './delivery.mjs'
import {store} from './store.mjs'

process.umask(0o077)
const fatal=()=>{process.stderr.write('Receiver failed\n');process.exit(1)}
process.on('uncaughtException',fatal)
process.on('unhandledRejection',fatal)
const keyfile='/key/vault.key', vault='/data/receiver.sqlite'
if (!process.env.INTERNAL_SECRET) fatal()
if (!existsSync(keyfile) && !existsSync(vault)) writeFileSync(keyfile,randomBytes(32),{flag:'wx',mode:0o600})
const key=readFileSync(keyfile)
if (key.length!==32) fatal()
const db=store(vault,key), zalo=client(db)
let uploading
const pulse=setInterval(()=>{
  uploading??=drain(db).then(ok=>zalo.deliveryError(!ok)).finally(()=>{uploading=null})
},1000)

// Two sockets: the dashboard cannot send and the MCP server cannot link or unlink the account.
function listen(path, routes, limit) {
  const server=createServer(async(req,res)=>{
    res.setHeader('Cache-Control','no-store')
    res.setHeader('Content-Type','application/json')
    try {
      const route=req.method==='POST' && Object.hasOwn(routes,req.url) && routes[req.url]
      if (!route) throw Error('path')
      const parts=[]
      let size=0
      for await (const chunk of req) {
        size+=chunk.length
        if (size>limit) throw Error('size')
        parts.push(chunk)
      }
      res.end(JSON.stringify(await route(JSON.parse(Buffer.concat(parts).toString()))))
    } catch {
      res.writeHead(404)
      res.end('{}')
    }
  })
  rmSync(path,{force:true})
  return server.listen(path,()=>chmodSync(path,0o600))
}
const pairing=action=>body=>zalo.pairing(action,body)
const servers=[
  listen('/run/zalo/control.sock',{'/status':()=>zalo.status(),'/start':pairing('start'),'/poll':pairing('poll'),
    '/cancel':pairing('cancel'),'/disconnect':()=>zalo.revoke()},1024),
  listen('/run/zalo-send/send.sock',{'/status':()=>zalo.status(),'/ready':()=>({ready:zalo.status().state==='connected'}),
    '/send':body=>zalo.send(body)},131072),
]

async function stop() {
  clearInterval(pulse)
  for (const server of servers) server.close()
  zalo.close()
  await uploading
  db.close()
  process.exit(0)
}
for (const signal of ['SIGTERM','SIGINT']) process.on(signal,stop)
