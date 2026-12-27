// The Wi-Fi setup page of the starter: the board opens the network "ESP32CAM-Setup" and a phone picks the Wi-Fi.
//
// It started as the setup page of the ESP32-CAM sketch. Differences:
//   * After joining the router there is no restart. The setup network stays on for a while next to the router, so a
//     phone that lost it for a moment (it moves to the router's channel) comes back and still sees the address.
//   * The page shows the board's address on the router as a link. The camera's live picture is already there.
//   * "Finish setup" copies the address and closes the setup network if the camera is on the router. A page can't close
//     the phone's sign-in window; the phone does that itself when the network is gone.
#pragma once
#define SETUP_KEEP_MS   300000UL     // without "Finish setup" the network closes this long after the page has shown the address

// ======================= captive portal (port 80, setup mode only) =======================
static DNSServer g_dns;
static bool     g_portal = false;
static bool     g_has_creds = false;
static uint32_t g_portal_start = 0;
static uint32_t g_portal_close = 0;

// True when the caller is on the setup network, not on the router's.
static bool on_setup_net(httpd_req_t* req) {
  struct sockaddr_in6 a; socklen_t l = sizeof(a);
  if (!g_portal || getsockname(httpd_req_to_sockfd(req), (struct sockaddr*)&a, &l)) return false;
  const uint8_t* b = a.sin6_family == AF_INET6 ? (const uint8_t*)&a.sin6_addr + 12 : (const uint8_t*)&((struct sockaddr_in*)&a)->sin_addr;
  return IPAddress(b[0], b[1], b[2], b[3]) == WiFi.softAPIP();
}

static const char PORTAL_HTML[] PROGMEM = R"rawliteral(<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=color-scheme content=dark><title>Camera Wi-Fi</title><link rel=icon href="data:,">
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}[hidden]{display:none!important}
body{margin:0;min-height:100vh;min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:12px;
 color:#f6f6f8;font:500 17px/1.3 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,Helvetica,Arial,sans-serif;
 background:radial-gradient(circle at 50% 50%,#5f6668 30%,#7b7e85 75%) fixed}
main{width:634px;max-width:100%;min-height:738px;background:#1c1c1e;border-radius:38px;padding:35px 90px 39px;
 display:flex;flex-direction:column;box-shadow:0 0 90px #0005}
main>svg{display:block;margin:0 auto;flex:none}
h1{font-size:22px;font-weight:700;margin:52px 0 0;line-height:32px;overflow-wrap:anywhere}
section{display:flex;flex-direction:column;flex:1}
.g{background:#2c2c2e;border-radius:27px;margin-top:36px;overflow:hidden}
#l{max-height:315px;overflow-y:auto}
.r{display:flex;align-items:center;width:100%;height:63px;padding:0 29px;background:none;border:0;color:inherit;
 font:inherit;text-align:left;cursor:pointer;position:relative}
.r:after{content:"";position:absolute;left:29px;right:0;bottom:0;height:1px;background:#3c3c3e}
.r[aria-checked=true],.r:active{background:#34609c}
.r>span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.r>svg{flex:none;margin-left:13px}
.k{color:#408ff8;background:none;border:0;font:inherit;cursor:pointer;padding:0 29px;height:68px;text-align:left;width:100%}
.b{width:365px;max-width:100%;height:52px;border-radius:26px;border:1px solid #6db2e9;background:#408ff8;color:#acffff;
 font:inherit;font-weight:600;margin:auto auto 0;flex:none;cursor:pointer}
.b:disabled{opacity:.4}
.t{text-align:center;height:auto;padding:14px 0 0}
.a{display:block;margin:22px 0 0;padding:18px 20px;background:#2c2c2e;border-radius:20px;color:#6aa9ff;font-size:21px;font-weight:600;text-align:center;
 text-decoration:none;overflow-wrap:anywhere;-webkit-user-select:all;user-select:all}
.n{color:#98989f;font-size:14px;font-weight:400;margin:12px 0 20px}
.p{color:#c7c7cc;font-weight:400;margin:14px 0 0;overflow-wrap:anywhere}.p b{color:#f6f6f8}
.e{color:#ff6961;font-size:15px;margin:14px 0}
.f{display:flex;align-items:center;height:63px;padding:0 24px;position:relative}
.f+.f:before{content:"";position:absolute;left:24px;right:0;top:0;height:1px;background:#3c3c3e}
.f input{flex:1;min-width:0;height:100%;background:none;border:0;outline:0;color:inherit;font:inherit}
.f input::placeholder{color:#98989f}.f button{color:#408ff8;background:none;border:0;font:inherit;padding:12px 0 12px 12px;cursor:pointer}
.g:focus-within,button:focus-visible{outline:2px solid #408ff8;outline-offset:2px}#s1 .g:focus-within{outline:0}
.r:focus-visible,.k:focus-visible{outline-offset:-3px;border-radius:20px}
.w{width:44px;height:44px;margin:70px auto 0;border-radius:50%;border:4px solid #3c3c3e;border-top-color:#408ff8;animation:a 1s linear infinite}
@keyframes a{to{transform:rotate(1turn)}}
@media(max-width:600px){main{padding:30px 20px 24px;min-height:min(738px,calc(100dvh - 24px))}h1{margin-top:28px}.g{margin-top:22px}
 .r{padding:0 20px}.r:after{left:20px}.r>svg{margin-left:9px}.k{padding:0 0 0 20px;white-space:nowrap}.k.t{padding:14px 0 0}}
@media(max-width:380px){body{font-size:16px}}
@media(max-height:760px){main{min-height:0}h1{margin-top:24px}.g{margin-top:20px}#l{max-height:max(126px,calc(100vh - 420px))}}
</style>
<main>
<svg width=62 height=45 viewBox="0 0 62 45" fill=none stroke=#3776f9 stroke-width=8.6 aria-hidden=true><path d="M3.4 16.4a39 39 0 0 1 55.2 0"/><path d="M13.3 26.3a25 25 0 0 1 35.4 0"/><path d="M31 44l-9.2-9.2a13 13 0 0 1 18.4 0z" fill=#3776f9 stroke=none /></svg>
<section id=s1><h1>Wi-Fi Network</h1>
<div class=g><div id=l role=radiogroup aria-label="Wi-Fi networks"></div><button class=k id=o>Choose Another Network</button></div>
<p class=n id=m role=status>Looking for networks…</p><button class=b id=c disabled>Continue</button></section>
<form id=s2 hidden autocomplete=off><section><h1 id=h></h1>
<div class=g><label class=f id=q><input id=s aria-label="Network name" placeholder="Network name" maxlength=32 autocomplete=off autocapitalize=none autocorrect=off spellcheck=false></label>
<div class=f id=z><input id=p type=password aria-label=Password placeholder=Password maxlength=63 autocomplete=new-password autocapitalize=none autocorrect=off spellcheck=false><button type=button id=v>Show</button></div></div>
<p class=e id=e role=alert></p><button class=b id=j>Join</button><button type=button class="k t" id=x>Back</button></section></form>
<section id=s3 hidden role=status><h1 id=d></h1><p class=p id=u></p><a class=a id=a hidden></a><p class=p id=y></p><p class=e id=g role=alert></p><div class=w id=w></div><button class=b id=k hidden>Finish setup</button></section>
</main>
<script>
const $=i=>document.getElementById(i);let nets=[],sel=null,other=false,open=false,timer;
const wifi=n=>'<svg width=16 height=12 viewBox="0 0 62 45" fill=none stroke=#fff stroke-width=8.6><path d="M3.4 16.4a39 39 0 0 1 55.2 0"'+(n<3?' opacity=".3"':'')+'/><path d="M13.3 26.3a25 25 0 0 1 35.4 0"'+(n<2?' opacity=".3"':'')+'/><path d="M31 44l-9.2-9.2a13 13 0 0 1 18.4 0z" fill=#fff stroke=none /></svg>';
const lock='<svg width=11 height=15 viewBox="0 0 11 15"><path d="M2.6 7V4.2a2.9 2.9 0 0 1 5.8 0V7" fill=none stroke=#fff stroke-width=1.6 /><rect y=6.2 width=11 height=8.6 rx=1.8 fill=#fff /></svg>';
function show(n){for(const i of[1,2,3])$('s'+i).hidden=i!=n}
function draw(){
 const l=$('l');l.innerHTML='';
 if(!nets.some(n=>n.s==sel))sel=null;
 for(const n of nets){const b=document.createElement('button');b.className='r';b.setAttribute('role','radio');
  b.setAttribute('aria-checked',n.s==sel);
  b.innerHTML='<span></span>'+(n.o?lock:'')+wifi(n.r>-62?3:n.r>-74?2:1);
  b.firstChild.textContent=n.s;
  b.onclick=()=>{sel=n.s;$('c').disabled=false;for(const x of l.children)x.setAttribute('aria-checked',x==b)};l.append(b)}
 $('c').disabled=!sel;
 $('m').textContent=nets.length?'This camera can only use 2.4 GHz networks.':'No networks found. Looking again…'}
async function load(){clearTimeout(timer);
 try{const j=await(await fetch('/state')).json();if(j.state=='ok')return joined(j)}catch(e){}
 try{const j=await(await fetch('/scan')).json();
  if(j.n){nets=j.n;draw();if(nets.length)return;await fetch('/rescan')}}catch(e){}
 timer=setTimeout(load,1500)}
function ask(o,msg){other=o;const n=nets.find(n=>n.s==sel);open=!o&&n&&!n.o;
 $('h').textContent=o?'Other Network':'Enter the password for “'+sel+'”';
 $('q').hidden=!o;$('z').hidden=open;$('e').textContent=msg||'';show(2);(o&&!$('s').value?$('s'):$('p')).focus()}
$('o').onclick=()=>{$('s').value=$('p').value='';ask(true)};
$('c').onclick=()=>{const n=nets.find(n=>n.s==sel);$('p').value='';other=false;if(n&&!n.o)join(sel,'');else ask(false)};
$('v').onclick=()=>{const h=$('p').type=='password';$('p').type=h?'text':'password';$('v').textContent=h?'Hide':'Show'};
$('x').onclick=()=>{show(1);load()};
$('s2').onsubmit=e=>{e.preventDefault();const s=other?$('s').value:sel;
 if(!s){$('e').textContent='Type the network name.';return}
 if(!other&&!open&&!$('p').value){$('e').textContent='Type the password.';return}
 join(s,$('p').value)};
function say(t,x,busy){$('d').textContent=t;$('u').innerHTML='';$('u').append(...x);$('w').hidden=!busy;$('a').hidden=$('k').hidden=true;$('y').textContent=$('g').textContent='';show(3)}
let addr='',warned=false;
function joined(j,msg){say('Connected',['The camera has joined ',bold(j.ssid),'. Its live picture is at this address:'],false);
 const a=$('a');a.href=a.textContent=addr='http://'+j.ip+'/';a.hidden=$('k').hidden=false;$('g').textContent=msg||'';
 $('y').textContent='The button copies the address and closes this setup network. Then paste the address into your browser, or tap “Add camera assets” on the camera page of your Pi.';
 $('k').onclick=()=>finish(j)}
function copy(t){const x=document.createElement('textarea');x.value=t;x.readOnly=true;x.style='position:fixed;top:0;opacity:0;font-size:16px';
 document.body.append(x);x.select();x.setSelectionRange(0,t.length);let ok=false;try{ok=document.execCommand('copy')}catch(e){}x.remove();return ok}
async function finish(j){
 const copied=copy(addr);
 if(!copied&&!warned){warned=true;$('g').textContent='Your phone did not allow copying. Write the address down, then tap “Finish setup” again.';return}
 say('Checking the connection',['Is the camera still on ',bold(j.ssid),'? This can take up to 20 seconds.'],true);
 let r=null;
 for(let i=0;i<4&&!r;i++){if(i)await new Promise(f=>setTimeout(f,2000));
  try{const c=new AbortController();setTimeout(()=>c.abort(),20000);r=await(await fetch('/finish?ip='+j.ip,{method:'POST',signal:c.signal})).json()}catch(e){}}
 if(!r)return joined(j,'The camera did not answer. Check that your phone is still on the Wi-Fi “ESP32CAM-Setup”, then tap again.');
 if(!r.ok)return joined(j,'The camera lost its connection to “'+j.ssid+'” and keeps trying. Move it closer to the router, then tap again.');
 if(r.ip!=j.ip){j.ip=r.ip;return joined(j,'The router gave the camera a new address. Tap again to copy it.')}
 say('Setup finished',[copied?'Copied: ':'The address: ',bold(addr)],false);
 $('y').textContent='This window closes by itself and your phone goes back to your normal Wi-Fi. If it stays open, close it.'}
const bold=t=>{const b=document.createElement('b');b.textContent=t;return b};
async function join(s,p){
 document.activeElement&&document.activeElement.blur();
 say('Joining “'+s+'”',['This can take up to 20 seconds.'],true);
 let ok=false,seen=Date.now();
 try{ok=(await fetch('/save',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'ssid='+encodeURIComponent(s)+'&pass='+encodeURIComponent(p)})).ok}catch(e){}
 if(!ok)return ask(other,'The camera did not accept that. Check the name and password.');
 for(;;){await new Promise(r=>setTimeout(r,1000));let j=null;
  try{const a=new AbortController();setTimeout(()=>a.abort(),4000);j=await(await fetch('/state',{signal:a.signal})).json();seen=Date.now()}catch(e){}
  if(j&&j.state=='ok')return joined(j);
  if(j&&j.state=='failed'){if(open)$('s').value=s;return ask(other||open,j.why=='password'?'Wrong password, or the signal is too weak. Nothing was saved.':j.why=='missing'?'“'+s+'” was not found. It may be out of range or 5 GHz only. Nothing was saved.':'Could not join “'+s+'”. Nothing was saved.')}
  if(Date.now()-seen>15000)say('Your phone left the setup network',['The camera has probably joined ',bold(s),'. Join the Wi-Fi ',bold('ESP32CAM-Setup'),' again to see its address here. The camera page of your Pi shows it too, under “Add camera assets”.'],true)}}
load()
</script></html>)rawliteral";

static String jsonEscape(const String& s) {
  String o; o.reserve(s.length() + 8);
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '"' || c == '\\') { o += '\\'; o += c; }
    else if ((uint8_t)c < 0x20) { o += ' '; }
    else o += c;
  }
  return o;
}

static String urlDecode(const String& s) {
  String o; o.reserve(s.length());
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '+') o += ' ';
    else if (c == '%' && i + 2 < s.length()) {
      o += (char)strtol(s.substring(i + 1, i + 3).c_str(), NULL, 16);
      i += 2;
    } else o += c;
  }
  return o;
}

static String formField(const String& body, const char* key) {
  String k = String(key) + "=";
  int st;
  if (body.startsWith(k)) st = k.length();
  else {
    int j = body.indexOf("&" + k);
    if (j < 0) return "";
    st = j + 1 + k.length();
  }
  int e = body.indexOf('&', st);
  return urlDecode(body.substring(st, e < 0 ? body.length() : e));
}

static esp_err_t portal_root(httpd_req_t* req) {
  httpd_resp_set_type(req, "text/html");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, PORTAL_HTML, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_scan(httpd_req_t* req) {
  if (!on_setup_net(req)) return httpd_resp_send_404(req);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  int n = WiFi.scanComplete();
  if (n == WIFI_SCAN_FAILED) { WiFi.scanNetworks(true); n = WIFI_SCAN_RUNNING; }
  if (n == WIFI_SCAN_RUNNING) return httpd_resp_send(req, "{\"scanning\":true}", HTTPD_RESP_USE_STRLEN);

  String j = "{\"n\":[";
  bool first = true;
  for (int i = 0; i < n; i++) {
    String s = WiFi.SSID(i);
    if (s.length() == 0) continue;
    bool dup = false;
    for (int k = 0; k < i; k++) if (WiFi.SSID(k) == s) { dup = true; break; }
    if (dup) continue;
    if (!first) j += ',';
    first = false;
    j += "{\"s\":\"" + jsonEscape(s) + "\",\"r\":" + String(WiFi.RSSI(i)) +
         ",\"o\":" + (WiFi.encryptionType(i) == WIFI_AUTH_OPEN ? "false" : "true") + "}";
  }
  j += "]}";
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_rescan(httpd_req_t* req) {
  if (!on_setup_net(req)) return httpd_resp_send_404(req);
  WiFi.scanDelete();
  WiFi.scanNetworks(true);
  return httpd_resp_send(req, "ok", HTTPD_RESP_USE_STRLEN);
}

// Joining runs in the background so the page can keep asking /state: when the camera joins a router on another
// channel its own network moves there too, and the phone can lose it for a moment.
enum { JOIN_IDLE, JOIN_TRYING, JOIN_OK, JOIN_FAILED };
static volatile int      g_join = JOIN_IDLE;
static volatile int      g_join_auth_fails = 0;
static volatile uint8_t  g_join_reason = 0;
static volatile bool     g_join_seen = false;     // the page has shown the result
static uint32_t          g_join_start = 0;
static String            g_join_ssid, g_join_pass, g_join_ip;

static bool is_password_reason(uint8_t r) {
  return r == WIFI_REASON_AUTH_FAIL || r == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
         r == WIFI_REASON_HANDSHAKE_TIMEOUT || r == WIFI_REASON_MIC_FAILURE;
}

static void portal_wifi_event(arduino_event_id_t, arduino_event_info_t info) {
  uint8_t r = info.wifi_sta_disconnected.reason;
  if (g_join != JOIN_TRYING || r == WIFI_REASON_ASSOC_LEAVE) return;
  g_join_reason = r;
  if (is_password_reason(r)) g_join_auth_fails = g_join_auth_fails + 1;
}

static esp_err_t portal_save(httpd_req_t* req) {
  if (!on_setup_net(req)) return httpd_resp_send_404(req);
  char buf[400];     // name and password can triple in length when encoded
  int len = req->content_len;
  if (len <= 0 || len >= (int)sizeof(buf) || g_join == JOIN_TRYING || g_join == JOIN_OK) {
    httpd_resp_set_status(req, "400 Bad Request");
    return httpd_resp_send(req, "bad request", HTTPD_RESP_USE_STRLEN);
  }
  int got = 0;
  while (got < len) {
    int r = httpd_req_recv(req, buf + got, len - got);
    if (r <= 0) return ESP_FAIL;
    got += r;
  }
  buf[len] = 0;
  String body(buf);
  String ssid = formField(body, "ssid");
  String pass = formField(body, "pass");
  if (ssid.length() == 0 || ssid.length() > 32 || pass.length() > 63) {
    httpd_resp_set_status(req, "400 Bad Request");
    return httpd_resp_send(req, "bad name or password", HTTPD_RESP_USE_STRLEN);
  }
  g_join_ssid = ssid;
  g_join_pass = pass;
  g_join_auth_fails = 0;
  g_join_reason = 0;
  g_join_start = g_portal_start = millis();
  g_join = JOIN_TRYING;
  esp_err_t e = httpd_resp_send(req, "ok", HTTPD_RESP_USE_STRLEN);   // answer first: joining can move the channel
  delay(200);
  WiFi.begin(ssid.c_str(), pass.c_str());
  return e;
}

static esp_err_t portal_state(httpd_req_t* req) {
  if (!on_setup_net(req)) return httpd_resp_send_404(req);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  String j;
  if (g_join == JOIN_OK) {
    j = "{\"state\":\"ok\",\"ip\":\"" + g_join_ip + "\",\"ssid\":\"" + jsonEscape(g_join_ssid) + "\"}";
    if (!g_join_seen) { g_join_seen = true; g_portal_close = (millis() + SETUP_KEEP_MS) | 1; }
  } else if (g_join == JOIN_FAILED) {
    const char* why = is_password_reason(g_join_reason) ? "password" :
                      g_join_reason == WIFI_REASON_NO_AP_FOUND ? "missing" : "other";
    j = String("{\"state\":\"failed\",\"why\":\"") + why + "\"}";
  } else j = g_join == JOIN_TRYING ? "{\"state\":\"trying\"}" : "{\"state\":\"idle\"}";
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

// "Finish setup": closes the setup network if the camera is on the router with the address that the page has copied.
// Waits for a lost connection; loop() is reconnecting meanwhile.
static esp_err_t portal_finish(httpd_req_t* req) {
  if (!on_setup_net(req) || g_join != JOIN_OK) return httpd_resp_send_404(req);
  char q[32] = "", ip[16] = "";
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK) httpd_query_key_value(q, "ip", ip, sizeof(ip));
  g_portal_close = (millis() + SETUP_KEEP_MS) | 1;
  for (int i = 0; i < 60 && WiFi.status() != WL_CONNECTED; i++) delay(250);
  const bool ok = WiFi.status() == WL_CONNECTED;
  if (ok) g_join_ip = WiFi.localIP().toString();
  if (ok && g_join_ip == ip) g_portal_close = (millis() + 3000) | 1;       // the answer has to get through first
  httpd_resp_set_type(req, "application/json");
  const String j = String("{\"ok\":") + (ok ? "true" : "false") + ",\"ip\":\"" + g_join_ip + "\"}";
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

// Called from loop(). Saves the network only after the camera has really joined it.
static void portal_poll() {
  if (g_portal_close && (int32_t)(millis() - g_portal_close) > 0) {
    g_portal = false; g_portal_close = 0;
    g_dns.stop();
    WiFi.softAPdisconnect(true);
    Serial.println("Setup network closed");
    return;
  }
  if (g_join != JOIN_TRYING) return;
  if (WiFi.status() == WL_CONNECTED) {
    Preferences p;
    p.begin("wifi", false);
    p.putString("ssid", g_join_ssid);
    p.putString("pass", g_join_pass);
    p.end();
    g_join_ip = WiFi.localIP().toString();
    Serial.println("Saved Wi-Fi '" + g_join_ssid + "', IP " + g_join_ip);
    g_portal_close = (millis() + SETUP_KEEP_MS) | 1;      // sooner once the page has shown the address
    g_join_pass = "";
    g_has_creds = true;
    WiFi.setSleep(false);
    g_join = JOIN_OK;
  } else if (g_join_auth_fails >= 2 || millis() - g_join_start > 20000) {
    WiFi.disconnect(false);
    Serial.printf("Could not join '%s' (reason %u), nothing saved\n", g_join_ssid.c_str(), g_join_reason);
    g_join_pass = "";
    g_join = JOIN_FAILED;
  }
}

// Anything else on the setup network (phone/PC captive-portal probes, random URLs) -> setup page
static esp_err_t portal_redirect(httpd_req_t* req) {
  if (!on_setup_net(req)) return httpd_resp_send_404(req);
  httpd_resp_set_status(req, "302 Found");
  httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
  return httpd_resp_send(req, NULL, 0);
}

static void start_portal() {
  g_portal = true;
  g_portal_start = millis();
  WiFi.disconnect(true);
  WiFi.setHostname(g_host.c_str());
  WiFi.mode(WIFI_AP_STA);
  WiFi.setAutoReconnect(false);
  WiFi.onEvent(portal_wifi_event, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
  WiFi.softAP(AP_SSID);   // open network: no password
  delay(300);
  g_dns.start(53, "*", WiFi.softAPIP());
  WiFi.scanNetworks(true);

  Serial.println();
  Serial.println("=== Wi-Fi SETUP MODE ===");
  Serial.println("Join Wi-Fi: " AP_SSID "   (open, no password)");
  Serial.println("Then open http://192.168.4.1 (it should open by itself)");
}

// Needs httpd_uri_match_wildcard. Call it last: it takes every address that has no handler yet.
static void portal_register(httpd_handle_t h) {
  static const httpd_uri_t uris[] = {
    {"/scan",   HTTP_GET,  portal_scan,     NULL},
    {"/rescan", HTTP_GET,  portal_rescan,   NULL},
    {"/save",   HTTP_POST, portal_save,     NULL},
    {"/state",  HTTP_GET,  portal_state,    NULL},
    {"/finish", HTTP_POST, portal_finish,   NULL},
    {"/*",      HTTP_GET,  portal_redirect, NULL}};
  for (const httpd_uri_t& u : uris) httpd_register_uri_handler(h, &u);
}
