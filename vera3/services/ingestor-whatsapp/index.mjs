import {randomBytes} from 'node:crypto'
import {chmodSync,existsSync,readFileSync,rmSync,writeFileSync} from 'node:fs'
import {createServer} from 'node:http'
import {client} from './client.mjs'
import {drain,media} from './delivery.mjs'
import {store} from './store.mjs'

process.umask(0o077)
const fatal=()=>{process.stderr.write('Receiver failed\n');process.exit(1)}
process.on('uncaughtException',fatal)
process.on('unhandledRejection',fatal)
const path='/run/wa/control.sock'
const keyfile='/key/vault.key'
const vault='/data/receiver.sqlite'
if (!process.env.INTERNAL_SECRET) fatal()
if (!existsSync(keyfile) && !existsSync(vault)) writeFileSync(keyfile,randomBytes(32),{flag:'wx',mode:0o600})
const key=readFileSync(keyfile)
if (key.length!==32) fatal()
const db=store(vault,key)
const worker=client(db)
let uploading
const pulse=setInterval(()=>{
  if(uploading) return
  uploading=drain(db).then(ok=>worker.deliveryError(!ok)).finally(()=>{uploading=null})
},1000)
const server=createServer(async(req,res)=>{
  res.setHeader('Cache-Control','no-store')
  res.setHeader('Content-Type','application/json')
  try {
    if (req.method!=='POST') throw Error('method')
    let raw=''
    for await (const chunk of req) {
      raw+=chunk
      if (raw.length>1024) throw Error('size')
    }
    const body=JSON.parse(raw)
    let output
    switch (req.url) {
      case '/status': output=worker.status(); break
      case '/media':
        res.setHeader('Content-Type','application/octet-stream')
        res.end(await media(db,body))
        return
      case '/start': case '/poll': case '/cancel':
        output=worker.pairing(req.url.slice(1),body.session)
        break
      default: throw Error('path')
    }
    res.end(JSON.stringify(output))
  } catch {
    res.writeHead(404)
    res.end('{}')
  }
})
rmSync(path,{force:true})
server.listen(path,()=>chmodSync(path,0o600))

async function stop() {
  clearInterval(pulse)
  worker.close()
  server.close()
  await uploading
  db.close()
  process.exit(0)
}
for (const sig of ['SIGTERM','SIGINT']) process.on(sig,stop)
