// The setup page and the live page in a browser against a pretend board: node test_portal_page.js (needs Playwright)
const {chromium}=require('playwright'),fs=require('fs'),http=require('http');
const root=require('path').join(__dirname,'../camera_starter/');
const page=(f,n)=>{const s=fs.readFileSync(root+f,'utf8');const i=s.indexOf('R"rawliteral(',s.indexOf(n))+13;return s.slice(i,s.indexOf(')rawliteral"',i))};
const setup=page('setup_page.h','PORTAL_HTML'),live=page('starter.h','LIVE_HTML');
let st='idle',gone=false,type='esp32-starter',nopic=false,moved=false;
const srv=http.createServer((q,r)=>{const u=q.url.split('?')[0];
 if(gone){q.socket.destroy();return}
 const J=o=>{r.setHeader('content-type','application/json');r.end(JSON.stringify(o))};
 if(u=='/'){r.setHeader('content-type','text/html');return r.end(moved?'<title>Pi page</title>':setup)}
 if(u=='/live'){r.setHeader('content-type','text/html');return r.end(moved?'<title>Pi page</title>':live)}
 if(u=='/scan')return J({n:[{s:'Home 2.4',r:-50,o:true}]});
 if(u=='/save'){st='trying';return r.end('ok')}
 if(u=='/state')return J(st=='ok'?{state:'ok',ip:'192.168.1.23',ssid:'Home 2.4'}:{state:st});
 if(u=='/info')return J({type});
 if(u=='/snap'){if(nopic){r.statusCode=503;return r.end()}r.setHeader('content-type','image/svg+xml');return r.end('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600"><rect width="800" height="600" fill="#457"/></svg>')}
 r.statusCode=404;r.end()});
srv.listen(0,async()=>{const base='http://127.0.0.1:'+srv.address().port;
 const b=await chromium.launch(),p=await b.newPage({viewport:{width:390,height:844}});const errs=[];p.on('pageerror',e=>errs.push(e.message));
 const ok=(w,c)=>console.log(c?'ok   ':'FAIL ',w);
 const join=async()=>{st='idle';await p.goto(base+'/');await p.click('.r');await p.click('#c');await p.fill('#p','x'.repeat(8));await p.click('#j')};
 await join();await p.waitForTimeout(1500);st='ok';await p.waitForSelector('#a:not([hidden])');
 ok('address shown as a link',await p.getAttribute('#a','href')=='http://192.168.1.23/');
 await p.reload();await p.waitForSelector('#a:not([hidden])');ok('address shown when the page is opened again',true);
 await join();gone=true;await p.waitForFunction(()=>document.getElementById('d').textContent.includes('left'),null,{timeout:25000});
 gone=false;st='ok';await p.waitForSelector('#a:not([hidden])',{timeout:9000});ok('address shown when the phone comes back',true);
 await p.goto(base+'/live');await p.waitForFunction(()=>document.getElementById('t').textContent=='Live picture');ok('live picture',true);
 nopic=true;moved=true;type='esp32cam';await p.waitForFunction(()=>document.title=='Pi page',null,{timeout:15000});ok('live page moves on to the Pi page after the install',true);
 ok('no script errors '+errs,!errs.length);await b.close();srv.close()});
