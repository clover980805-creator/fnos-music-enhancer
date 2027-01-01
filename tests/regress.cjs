const {chromium}=require('playwright')
const fs=require('fs'), path=require('path'), base='',read=f=>fs.readFileSync(path.join(__dirname,'..',f==='overlay.js'?'nas':'mac',f),'utf8')
;(async()=>{
const browser=await chromium.launch({executablePath:process.env.CHROME_PATH || undefined})
try{
const p=await browser.newPage();await p.route('**/*',r=>r.abort());p.on('pageerror',e=>{console.error(e.message);process.exitCode=1})
await p.setContent(read(base+'mini.html'))
console.log(await p.evaluate(()=>{
const events=[], result={}, apply=window.__fnosMiniApplyState
window.webkit={messageHandlers:{fnosMini:{postMessage:m=>events.push(m)}}}
const st={hasTrack:true,trackId:'A',duration:200,isPlaying:true,queue:[{id:'A',index:0,title:'A'}],queueTotal:200}
const lyric=(text,time)=>apply({...st,lyrics:{kind:'synced',lines:[{time,text}]}})
lyric('Old',1);lyric('New',4)
result.lyric=[document.querySelector('#lyricsScroll').innerText,document.querySelector('.lyric-line').dataset.time,document.querySelector('#liveLyricText').textContent]
const line=document.querySelector('.lyric-line'), row=document.querySelector('[data-qid]')
apply({...st,lyrics:{lines:[{text:'New',time:4}],kind:'synced'},queue:[{title:'A',index:0,id:'A'}]})
if(!line.isConnected || !row.isConnected)throw Error('unstable lyrics or queue')
apply({...st,queueTotal:201});result.count=document.querySelector('#queueHeaderTitle').textContent
const bar=document.querySelector('#progressWrap'),r=bar.getBoundingClientRect(), mouse=t=>bar.dispatchEvent(new MouseEvent(t,{bubbles:true,clientX:r.left+r.width/2}))
mouse('mousedown');apply({...st,trackId:'B',duration:400});mouse('mouseup');result.cross=events.at(-1)
const group=(ids,vols)=>apply({...st,audioPanel:{outputs:ids.map((id,i)=>({id,name:id,selected:true,volume:vols[i]}))}})
group(['A','B'],[60,30]);document.querySelector('#apMasterMuteBtn').click()
group(['B','C'],[0,0]);document.querySelector('#apMasterMuteBtn').click();result.group=events.at(-1).value
if(result.cross?.cmd==='seek'||result.lyric.join()!=='New,4,New'||!result.count.includes('201')||result.group.map(x=>x.id+x.volume).join()!=='B30,C0')throw Error(JSON.stringify(result))
return result
}))
await p.route("https://test.invalid/**",r=>r.fulfill({contentType:"text/html",body:'<div class="music-player-glass"></div>'}))
await p.goto('https://test.invalid/')
await p.evaluate(()=>{
window.events=[];window.st={queue:Array.from({length:300},(_,i)=>({id:String(i+1)})),currentIndex:299,currentTrack:{id:'300'},addAndPlayTrack(){},setCurrentTime:t=>events.push(['time',t]),updateTrackMetadata:(id,v)=>events.push(['metadata',id,v]),updateCurrentTrackMetadata:e=>{let{currentTrack:n,updateTrackMetadata:r}=st;n&&r(n.id,e)}}
document.querySelector('div').__reactFiber$test={memoizedProps:{value:{getState:()=>st}}}
window.webkit={messageHandlers:{fnosMiniHost:{postMessage:m=>window.payload=m.payload}}}
window.fetch=async(url,opt)=>{if(url.includes('lyric')){events.push('lyric');throw Error('offline')}if(url.includes('favorite'))return {ok:true,json:async()=>({code:99999})};return {ok:false}}
})
await p.addScriptTag({content:read('overlay.js').replace('const origPause =','let origPause =').replace('  function boot() {','  window.run={mockPause:f=>{origPause=f},attach:el=>{currentAudioEl=el;bindAudioAirPlaySync(el)},playChannelList,quickResolveAndPlay,quickResolveAndDownload,ensureTrimStoreSubscription,outputs:o=>{airplayState.outputs=o;relayEnabled=o.length>0}};function boot() {')})
await p.addScriptTag({content:read(base+'main.swift').split('static let miniBridgeJS: String = #"""')[1].split('"""#')[0].replace('function tick()','window.testPush=pushState;function tick()')})
console.log(await p.evaluate(async()=>{
testPush(true);await Promise.resolve();testPush(true);__fnosMiniAction('toggleFavorite');__fnosMiniAction('seek',{instance:payload.instance,seconds:88});await new Promise(r=>setTimeout(r,100))
if(events.some(x=>Array.isArray(x))||payload.isFavorite||payload.queue.length!==60 || payload.queue[0].index!==240)throw Error(JSON.stringify(events))
__fnosMiniAction('queuePage',0);if(payload.queue[0].id!=='1')throw Error('paging')
window.dispatchEvent(new Event("online"));await Promise.resolve()
if(events.filter(x=>x==='lyric').length!==2)throw Error('lyrics offline')
const played=[]
Object.assign(st,{queue:[{id:'A'},{id:'A'}],playTrackById:()=>{played.push(0);return true},playTrack:i=>played.push(i)})
__fnosMiniAction('playQueueItem',{id:'A',index:1})
__fnosMiniAction('playQueueItem',{id:'A',index:3})
if(played.join()!=='1')throw Error('duplicate queue selection '+played)
let log=[],pending={}
Object.assign(st,{currentTrack:{id:'A'},queue:[{id:'A'},{id:'X'}],toggleCurrentTrackPlayback:()=>log.push('toggle'),setQueueAndPlay:q=>log.push(q.map(x=>x.id)),addAndPlayTrack:t=>log.push(t.title)})
const resp=obj=>({ok:true,json:async()=>obj})
window.fetch=async (url,o)=>url.endsWith("quick-resolve")?new Promise(r=>pending[JSON.parse(o.body).title]=r):resp({indexed:false,dir:"test"})
run.playChannelList([{vguid:'A'},{vguid:'B'}])
let a=run.quickResolveAndPlay('A','x'),b=run.quickResolveAndPlay('B','x')
for(const t of ['B','A']){pending[t](resp({best:{tid:t,song_name:t,ext:'flac'}}));await (t==='B'?b:a)}
if(log.join()!=='A,B,B')throw Error('preview '+JSON.stringify(log))
let btn=document.createElement('button');let d=run.quickResolveAndDownload('C','x',btn);pending.C(resp({best:{tid:'C',song_name:'C',ext:'flac',is_lossless:true}}));await d
if(!btn.title.includes('等待'))throw Error(btn.title)
let sends=[]
window.webkit.messageHandlers.fnosMacAudio={postMessage:m=>sends.push(m)}
window.__fnosMacAudio={ok:true,defaultOutput:{canSetVolume:true,volume:40,uid:'hw'}}
st.volume=1;st.setVolume=n=>{st.volume=n;sends.push(n)}
window.dispatchEvent(new Event("fnos-mac-audio-change"))
__fnosMiniAction("volDown")
if(sends[0].volume!==35||__fnosMacAudio.defaultOutput.volume!==40)throw Error("hardware")
__fnosMacAudio.defaultOutput={uid:'dp',canSetVolume:false}
window.dispatchEvent(new Event("fnos-mac-audio-change"))
if(st.volume!==0.30)throw Error('software gain '+st.volume)
__fnosMiniAction("setVolume",18)
__fnosMacAudio.defaultOutput.uid="dp2";window.dispatchEvent(new Event("fnos-mac-audio-change"))
__fnosMiniAction("setVolume",21)
__fnosMacAudio.defaultOutput.uid="dp";window.dispatchEvent(new Event("fnos-mac-audio-change"))
if(st.volume!==.18)throw Error("restore")
const outputs=[{id:"X",selected:true,volume:0},{id:"Y",selected:true,volume:30}]
run.outputs(outputs)
__fnosMiniAction("remoteToggleMute")
__fnosMiniAction("remoteToggleMute")
if(outputs.map(x=>x.volume).join()!=="0,30")throw Error("group")
outputs[0].is_mac_bridge=true
__fnosMiniAction("setVolume",17)
if(outputs[0].volume!==17||st.volume!==.18)throw Error("bridge")
let sub
document.querySelector(".music-player-glass").__reactFiber$test.memoizedProps.value.subscribe=fn=>{sub=fn}
run.ensureTrimStoreSubscription()
Object.defineProperty(document,"hidden",{get:()=>true,configurable:true})
let pause=0
window.fetch=async (url,o)=>{if(url.endsWith("/cmd")&&JSON.parse(o.body).cmd==="pause")pause++;return resp({code:0})}
sub({...st,isPlaying:false},{...st,isPlaying:true})
if(!pause)throw Error('hidden')
const el=document.createElement('audio')
let paused=false,n=0;run.mockPause(()=>{paused=true;n++})
Object.defineProperty(el,'paused',{get:()=>paused})
run.attach(el)
st.isPlaying=false
sub(st,{...st,isPlaying:true})
if(n!==1)throw Error('hidden relay pause')
paused=false;el.dispatchEvent(new Event('playing'))
if(n!==2)throw Error('late playing')
const prev={...st};st.isPlaying=true;sub(st,prev)
paused=false;el.dispatchEvent(new Event('playing'))
if(n!==2)throw Error('resume suppressed')
run.outputs([])
st.isPlaying=false;sub(st,{...st,isPlaying:true})
if(n!==3)throw Error('local pause')
return {events,log,index:btn.title,sends,outputs,pause}
}))
console.log(await p.evaluate(async code=>{let root=document.createElement("div"),payload,msg;root.innerHTML='<input id="ol-trash-old" type=checkbox><button id="cmp-del-old">仅删除</button>';let loc={guid:"fake",file_name:"demo.flac"},confirm=m=>(msg=m,true),api=async(u,o)=>{if(o)payload=JSON.parse(o.body)},toast=()=>{},loadQualityMap=()=>{},renderFullPage=()=>{},auditCache,compareState;eval(code);root.querySelector("button").click();if(payload.permanent!==false||!msg.includes('回收站'))throw Error('unsafe delete');return {msg,payload}},read('overlay.js').split('root.querySelector("#cmp-del-old")')[1].split('root.querySelector("#cmp-play-local")')[0].replace('?.addEventListener','root.querySelector("#cmp-del-old")?.addEventListener')))
}finally{await browser.close()}
})()
