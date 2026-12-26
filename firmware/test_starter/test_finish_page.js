// "Finish setup" in a browser against a pretend board: node test_finish_page.js (needs Playwright)
const {chromium}=require('playwright'),fs=require('fs'),http=require('http');
const root=require('path').join(__dirname,'../camera_starter/');
const page=(f,n)=>{const s=fs.readFileSync(root+f,'utf8');const i=s.indexOf('R"rawliteral(',s.indexOf(n))+13;return s.slice(i,s.indexOf(')rawliteral"',i))};
const setup=page('setup_page.h','PORTAL_HTML'),live=page('starter.h','LIVE_HTML');
let st='idle',ip='192.168.1.23',fin='ok',calls=0;
const srv=http.createServer((q,r)=>{const u=q.url.split('?')[0];const J=o=>{r.setHeader('content-type','application/json');r.end(JSON.stringify(o))};
 if(u=='/'){r.setHeader('content-type','text/html');return r.end(setup)}
 if(u=='/state')return J({state:'ok',ip,ssid:'Home 2.4'});
 if(u=='/finish'){calls++;if(fin=='drop'){q.socket.destroy();return}if(fin=='lost')return setTimeout(()=>J({ok:false,ip}),500);if(fin=='new')ip='192.168.1.77';return J({ok:true,ip})}
 r.statusCode=404;r.end()});
srv.listen(0,'0.0.0.0',async()=>{const os=require('os');const host=Object.values(os.networkInterfaces()).flat().find(a=>a.family=='IPv4'&&!a.internal).address;
 const base='http://'+host+':'+srv.address().port;                 // not localhost: like the phone, an insecure page
 const b=await chromium.launch({args:['--no-proxy-server']}),c=await b.newContext({viewport:{width:412,height:780},isMobile:true,hasTouch:true}),p=await c.newPage();const errs=[];p.on('pageerror',e=>errs.push(e.message));
 let bad=0;const ok=(w,x)=>{if(!x)bad++;console.log(x?'ok   ':'FAIL ',w)};const txt=i=>p.textContent('#'+i);
 const until=(i,t,ms=12000)=>p.waitForFunction(([i,t])=>document.getElementById(i).textContent.includes(t),[i,t],{timeout:ms}).then(()=>true,()=>false);
 const pasted=async()=>{const q=await c.newPage();await q.goto(base+'/none');await q.setContent('<textarea id=z autofocus></textarea>');await q.focus('#z');await q.keyboard.press('Control+V');const v=await q.inputValue('#z');await q.close();return v};
 await p.goto(base+'/');await p.waitForSelector('#k:not([hidden])');
 ok('insecure page, no modern clipboard',await p.evaluate(()=>!isSecureContext&&!navigator.clipboard));
 fin='lost';await p.tap('#k');ok('connection lost: stays open and says so',await until('g','lost its connection')&&await p.isVisible('#k'));
 fin='new';await p.tap('#k');ok('new address: shown, not closed',await until('g','new address')&&await txt('a')=='http://192.168.1.77/');
 fin='ok';await p.tap('#k');ok('finished',await until('d','Setup finished')&&(await txt('u')).includes('Copied: http://192.168.1.77/'));
 ok('the address is in the clipboard',await pasted()=='http://192.168.1.77/');
 await p.bringToFront();await p.reload();await p.waitForSelector('#k:not([hidden])');await p.evaluate(()=>{document.execCommand=()=>false});calls=0;
 await p.tap('#k');ok('copying refused: says so, does not close',(await txt('g')).includes('did not allow')&&!calls);
 await p.tap('#k');ok('second tap finishes anyway',await until('d','Setup finished')&&(await txt('u')).includes('The address:'));
 await p.reload();await p.waitForSelector('#k:not([hidden])');fin='drop';await p.tap('#k');ok('no answer: button comes back',await until('g','did not answer',15000)&&await p.isVisible('#k'));
 ok('no script errors '+errs,!errs.length);console.log(bad?'FAILED':'ALL PASSED');await b.close();srv.close()});
