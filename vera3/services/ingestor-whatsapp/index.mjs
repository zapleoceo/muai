import {randomBytes} from 'node:crypto'
import {chmodSync,existsSync,readFileSync,rmSync,writeFileSync} from 'node:fs'
import {createServer} from 'node:http'
import {accounts} from './accounts.mjs'
import {refusal} from './delivery.mjs'

process.umask(0o077)
const fatal=()=>{process.stderr.write('Receiver failed\n');process.exit(1)}
process.on('uncaughtException',fatal)
process.on('unhandledRejection',fatal)
const keyfile='/key/vault.key'
const vault='/data/receiver.sqlite'
if (!process.env.INTERNAL_SECRET) fatal()
if (!existsSync(keyfile) && !existsSync(vault)) writeFileSync(keyfile,randomBytes(32),{flag:'wx',mode:0o600})
const key=readFileSync(keyfile)
if (key.length!==32) fatal()
const receiver=accounts('/data',key)
const pulse=setInterval(()=>receiver.tick(),1000)
async function download(body,res) {
  try {
    const data=await receiver.download(body)
    res.setHeader('Content-Type','application/octet-stream')
    res.end(data)
  } catch (error) {
    res.writeHead(refusal(error))
    res.end('{}')
  }
}

// Two sockets: the dashboard cannot send and the MCP server cannot link or unlink an account.
function listen(path,routes,limit) {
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
      const output=await route(JSON.parse(Buffer.concat(parts).toString()),res)
      if (!res.writableEnded) res.end(JSON.stringify(output))
    } catch {
      res.writeHead(404)
      res.end('{}')
    }
  })
  rmSync(path,{force:true})
  return server.listen(path,()=>chmodSync(path,0o600))
}
const act=op=>body=>receiver.action(op,body)
const servers=[
  listen('/run/wa/control.sock',{'/status':()=>receiver.status(),'/media':download,'/start':act('start'),
    '/poll':act('poll'),'/cancel':act('cancel'),'/disconnect':act('disconnect')},1024),
  listen('/run/wa-send/send.sock',{'/accounts':()=>receiver.linked(),'/ready':receiver.ready,
    '/send':receiver.send,'/reactions':receiver.reactions},131072),
]

async function stop() {
  clearInterval(pulse)
  for (const server of servers) server.close()
  await receiver.close()
  process.exit(0)
}
for (const sig of ['SIGTERM','SIGINT']) process.on(sig,stop)
