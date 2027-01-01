const {chromium}=require('playwright');
const fs=require('node:fs');
const path=require('node:path');
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  try {
    const page=await browser.newPage({viewport:{width:436,height:340},deviceScaleFactor:2});
    await page.route('**/*',route=>route.abort());
    await page.setContent(fs.readFileSync(path.join(__dirname,'../mac/mini.html'),'utf8'));
    await page.evaluate(()=>{
      const art='<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="#191232"/><circle cx="67" cy="34" r="20" fill="#ff967b"/><path fill="#965ad9" d="M0 34L100 78V100H0Z"/><path fill="#f04d80" d="M0 80L100 47V100H0Z"/><path fill="#291939" d="M0 59L100 89V100H0Z"/></svg>';
      window.__fnosMiniApplyState({hasTrack:true,isPlaying:true,trackId:'demo',title:'风吹过天台',artist:'NAS Sessions',
        theme:'dark',coverUrl:'data:image/svg+xml,'+encodeURIComponent(art),isFavorite:true,
        duration:216,currentTime:94,quality:{text:'FLAC 24/96'},volume:3,airplay:{active:true},
        audioPanel:{local:{name:'本机 Mac',volume:0,selected:false},outputs:[
          {id:'room',name:'HomePod Mini',selected:true,volume:3},{id:'bar',name:'JBL BAR 500',selected:false,volume:3}]},
        lyrics:{kind:'synced',lines:['站在天台等一盏灯','屋檐接住一滴雨','风吹过天台，吹亮远处的海','城市的窗一扇扇醒来','晚归的人走过站牌'].map((text,i)=>({text,time:85+i*4}))}});
      document.getElementById('lyricsBtn').click();
    });
    for(const name of ['lyrics','airplay']){
      if(name==='airplay'){
        await page.setViewportSize({width:436,height:322});
        await page.locator('#volBtn').click();
      }
      await page.waitForTimeout(500);
      await page.screenshot({path:path.join(__dirname,'../docs',name+'.png'),omitBackground:true});
    }
  } finally {await browser.close()}
})();
