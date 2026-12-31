#!/usr/bin/env python3
"""Single LAN front door for the per-camera ESP32-CAM NVR workers."""
import json, os, re, sqlite3, threading, time, urllib.error, urllib.parse
import urllib.request, uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONF_DIR = Path(os.environ.get("CONF_DIR", "/etc/esp32cam-nvr.d"))
DB_PATH = Path(os.environ.get("HUB_DB", "/var/lib/esp32cam-nvr/hub.sqlite3"))
PORT = int(os.environ.get("HUB_PORT", "8080"))
MODEL_PATH = Path(os.environ.get("NANODET_MODEL", "/opt/esp32cam-nvr/models/object_detection_nanodet_2022nov.onnx"))
K210_TTL = 18.0
ID_RE = re.compile(r"^[a-z0-9-]{3,40}$")
# Operator-maintained camera catalogue. Annotates workers with a display name,
# board type and the board's own control URL; see cameras_json() for why it can
# never add or remove a camera.
CAMERAS_JSON = Path(os.environ.get("CAMERAS_JSON", "/etc/esp32cam-nvr.d/cameras.json"))
BOARD_TIMEOUT = float(os.environ.get("BOARD_AI_TIMEOUT", "2.0"))
BOARD_AI, BOARD_LOCK = {}, threading.Lock()
_CAMS_CACHE = {"mtime": None, "data": {}}
DB_LOCK, SCHED_LOCK = threading.Lock(), threading.Lock()
LAST_CAMERA, LAST_SERVED, TOKENS = "", {}, {}
K210_LAST_SEEN = 0.0
# Doorbell person alerts (doorbell.py next to this file). Optional: if the module
# is missing or broken the hub still serves video, it just has no alerts.
try:
 from doorbell import Doorbell
 DOORBELL = Doorbell()
except Exception as _e:  # noqa: BLE001
 print("doorbell disabled:", _e, flush=True); DOORBELL = None

DEFAULTS = {
 "esp32":{"enabled":False,"confidence":0.45,"classes":[],"overlay":True},
 "k210":{"enabled":True,"confidence":0.60,"classes":[],"overlay":True},
 "pi":{"enabled":False,"confidence":0.35,"classes":[],"overlay":True}}
CLASSES_K210 = ["aeroplane","bicycle","bird","boat","bottle","bus","car","cat","chair","cow","diningtable","dog","horse","motorbike","person","pottedplant","sheep","sofa","train","tvmonitor"]
CLASSES_PI = ["person","bicycle","car","motorcycle","airplane","bus","train","truck","boat","traffic light","fire hydrant","stop sign","parking meter","bench","bird","cat","dog","horse","sheep","cow","elephant","bear","zebra","giraffe","backpack","umbrella","handbag","tie","suitcase","frisbee","skis","snowboard","sports ball","kite","baseball bat","baseball glove","skateboard","surfboard","tennis racket","bottle","wine glass","cup","fork","knife","spoon","bowl","banana","apple","sandwich","orange","broccoli","carrot","hot dog","pizza","donut","cake","chair","couch","potted plant","bed","dining table","toilet","tv","laptop","mouse","remote","keyboard","cell phone","microwave","oven","toaster","sink","refrigerator","book","clock","vase","scissors","teddy bear","hair drier","toothbrush"]
ENGINE_INFO = {
 "esp32":{"name":"ESP32 face","model":"face detection","classes":["face"],"available":False,"note":"The current classic ESP32-CAM firmware has no compatible on-device face model."},
 "k210":{"name":"MaixDuino K210","model":"YOLOv2 VOC20","classes":CLASSES_K210},
 "pi":{"name":"Pi NanoDet (fallback)","model":"OpenCV Zoo NanoDet","classes":CLASSES_PI,"fallback_only":True,"note":"Runs on the Pi CPU, not on a camera board. Off by default; intended only as an automatic fallback when the board's own AI is unavailable."}}

def db():
 DB_PATH.parent.mkdir(parents=True,exist_ok=True)
 c=sqlite3.connect(str(DB_PATH),timeout=10); c.row_factory=sqlite3.Row
 c.execute("PRAGMA synchronous=NORMAL")     # with WAL a power cut can lose the last change, but not damage the file
 return c

# One connection stays open. It tells cheaply whether another one has changed the database.
WATCH,WATCH_LOCK=None,threading.Lock()
def db_version():
 global WATCH
 with WATCH_LOCK:
  if WATCH is None: WATCH=sqlite3.connect(str(DB_PATH),timeout=10,check_same_thread=False)
  return WATCH.execute("PRAGMA data_version").fetchone()[0]

def init_db():
 with DB_LOCK:
  c=db(); c.execute("PRAGMA journal_mode=WAL"); c.executescript("""
  CREATE TABLE IF NOT EXISTS pair_requests(camera TEXT PRIMARY KEY,ip TEXT NOT NULL,status TEXT NOT NULL,requested REAL NOT NULL,updated REAL NOT NULL,detail TEXT NOT NULL DEFAULT '{}');
  CREATE TABLE IF NOT EXISTS ai_settings(camera TEXT NOT NULL,engine TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(camera,engine));
  CREATE TABLE IF NOT EXISTS camera_settings(camera TEXT PRIMARY KEY,value TEXT NOT NULL);
  CREATE TABLE IF NOT EXISTS metric_events(camera TEXT NOT NULL,engine TEXT NOT NULL,ts REAL NOT NULL,latency REAL,inference REAL,queue_wait REAL,skipped INTEGER NOT NULL DEFAULT 0);
  CREATE INDEX IF NOT EXISTS metric_events_ts ON metric_events(ts);
  CREATE TABLE IF NOT EXISTS metric_totals(camera TEXT NOT NULL,engine TEXT NOT NULL,skipped INTEGER NOT NULL DEFAULT 0,errors INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(camera,engine));
  """); c.commit(); c.close()

def envfile(path):
 out={}
 try:
  for line in path.read_text(encoding="utf-8").splitlines():
   if line and not line.lstrip().startswith("#") and "=" in line:
    k,v=line.split("=",1); out[k.strip()]=v.strip().strip('"').strip("'")
 except OSError: pass
 return out

def workers():
 out={}
 cams=cameras_json()
 for f in CONF_DIR.glob("*.env"):
  e=envfile(f); cid=e.get("CAM_ID",f.stem)
  try: port=int(e.get("STREAM_PORT","0"))
  except ValueError: continue
  if ID_RE.fullmatch(cid) and 1<=port<=65535:
   m=cams.get(cid,{})
   out[cid]={"camera":cid,"port":port,"push_mode":e.get("PUSH_MODE")=="1","person_check":e.get("PERSON_CHECK")=="1","cam_url":e.get("CAM_URL",""),
             "name":m.get("name",cid),"board_type":m.get("board_type",""),
             "stream_url":m.get("stream_url",""),"control_url":m.get("control_url","")}
 return out

def cameras_json():
 """Operator-maintained camera catalogue, cached on mtime.

 It only ANNOTATES the workers discovered from CONF_DIR/*.env with a display
 name, board type and the board's own control URL. It deliberately cannot add
 or remove a camera: recording is driven by the env files and the systemd
 template, so a missing, malformed or half-written cameras.json must never be
 able to take a camera off the air. Parse errors are logged and ignored.
 """
 try: st=CAMERAS_JSON.stat()
 except OSError:
  _CAMS_CACHE["data"]={}; _CAMS_CACHE["mtime"]=None; return {}
 if st.st_mtime!=_CAMS_CACHE["mtime"]:
  try:
   raw=json.loads(CAMERAS_JSON.read_text(encoding="utf-8"))
   items=raw.get("cameras",[]) if isinstance(raw,dict) else raw
   out={}
   for it in items if isinstance(items,list) else []:
    if not isinstance(it,dict): continue
    cid=str(it.get("id","")).strip().lower()
    if not ID_RE.fullmatch(cid): continue
    out[cid]={"name":str(it.get("name",cid))[:64],
              "board_type":str(it.get("board_type","")).strip().lower()[:32],
              "stream_url":str(it.get("stream_url",""))[:200],
              "control_url":str(it.get("control_url","")).strip().rstrip("/")[:200],
              "ai_enabled":bool(it.get("ai_enabled",False))}
   _CAMS_CACHE["data"]=out
  except (OSError,ValueError) as e:
   print("cameras.json ignored (%s): %s"%(CAMERAS_JSON,str(e)[:160]),flush=True)
  _CAMS_CACHE["mtime"]=st.st_mtime
 return _CAMS_CACHE["data"]

def meta(cid):
 m=cameras_json().get(cid,{})
 return {"name":m.get("name",cid),"board_type":m.get("board_type",""),
         "stream_url":m.get("stream_url",""),"control_url":m.get("control_url","")}

# Which per-board engine a given board_type owns. The dashboard checkbox for
# that engine is what drives the board's own /ai endpoint.
BOARD_ENGINE={"esp32cam":"esp32","esp32-cam":"esp32","esp32":"esp32","esp32s3":"esp32",
              "esp32-s3":"esp32","maixduino":"k210","k210":"k210"}

def board_engine(cid): return BOARD_ENGINE.get(meta(cid)["board_type"],"")

def board_ai(cid,enabled=None):
 """Read (enabled=None) or set the AI flag ON THE BOARD via the shared contract.

 GET {control_url}/ai            -> {"ai_enabled":bool}
 GET {control_url}/ai?state=1|0  -> set, same JSON back
 Never raises: the result is recorded for the dashboard so a dead board shows
 as a failed sync instead of breaking the request that triggered it.
 """
 url=meta(cid)["control_url"]
 if not url: return {"ok":False,"error":"no control_url in cameras.json","ts":time.time()}
 target=url+"/ai"+("" if enabled is None else "?state=%d"%(1 if enabled else 0))
 rec={"ok":False,"url":target,"requested":enabled,"ts":time.time()}
 try:
  status,raw,_=request_json(target,"GET",None,BOARD_TIMEOUT)
  rec["http"]=status; rec["ok"]=200<=status<300
  try: rec["ai_enabled"]=bool(json.loads(raw.decode())["ai_enabled"])
  except Exception: rec["ai_enabled"]=None
 except Exception as e:
  rec["error"]=str(e)[:160]
 with BOARD_LOCK: BOARD_AI[cid]=rec
 return rec

def push_board_ai(cid):
 """Mirror the dashboard checkbox onto the board, off the request thread.

 Done in a daemon thread so a slow or absent board cannot stall the UI save;
 the outcome lands in BOARD_AI and is reported by /api/v1/cameras.
 """
 e=board_engine(cid)
 if not e or not meta(cid)["control_url"]: return
 want=bool(settings(cid)["engines"][e].get("enabled",False))
 threading.Thread(target=board_ai,args=(cid,want),daemon=True).start()

def board_state(cid):
 with BOARD_LOCK: last=dict(BOARD_AI.get(cid,{}))
 m=meta(cid)
 return {"name":m["name"],"board_type":m["board_type"],"control_url":m["control_url"],
         "stream_url":m["stream_url"],"engine":board_engine(cid),
         "controllable":bool(m["control_url"] and board_engine(cid)),"last_sync":last or None}

ENSURED,SETTINGS=set(),{}
def ensure_camera(cid):
 if cid in ENSURED: return
 c=db()
 for e,v in DEFAULTS.items():
  c.execute("INSERT OR IGNORE INTO ai_settings(camera,engine,value) VALUES(?,?,?)",(cid,e,json.dumps(v)))
 c.execute("INSERT OR IGNORE INTO camera_settings(camera,value) VALUES(?,?)",(cid,json.dumps({"video":{}})))
 c.commit(); c.close(); ENSURED.add(cid)

def settings(cid):
 ensure_camera(cid); ver=db_version(); hit=SETTINGS.get(cid)
 if hit and hit[0]==ver: return json.loads(hit[1])      # a copy, callers may change it
 c=db()
 es={r["engine"]:json.loads(r["value"]) for r in c.execute("SELECT engine,value FROM ai_settings WHERE camera=?",(cid,))}
 row=c.execute("SELECT value FROM camera_settings WHERE camera=?",(cid,)).fetchone(); c.close()
 for k,v in DEFAULTS.items(): es.setdefault(k,dict(v))
 out={"engines":es,"camera":json.loads(row[0]) if row else {"video":{}}}
 SETTINGS[cid]=(ver,json.dumps(out)); return out

def request_json(url,method="GET",obj=None,timeout=1,headers=None):
 body=None if obj is None else json.dumps(obj).encode()
 h={"Content-Type":"application/json"}
 if headers: h.update(headers)
 req=urllib.request.Request(url,data=body,headers=h,method=method)
 with urllib.request.urlopen(req,timeout=timeout) as r: return r.status,r.read(2*1024*1024),dict(r.headers.items())

def worker_url(cid,path):
 w=workers().get(cid)
 if not w: raise KeyError(cid)
 return "http://127.0.0.1:%d%s"%(w["port"],path)

def k210_online(): return bool(K210_LAST_SEEN and time.time()-K210_LAST_SEEN<K210_TTL)

def effective(cid):
 s=settings(cid); fallback=s["engines"]["k210"].get("enabled",False) and not k210_online()
 es={k:dict(v) for k,v in s["engines"].items()}
 es["pi"]["effective_enabled"]=bool(es["pi"].get("enabled") or fallback)
 es["pi"]["fallback"]=bool(fallback and not es["pi"].get("enabled"))
 return {"engines":es,"pi_fallback":bool(fallback)}

def sync_worker(cid):
 try: request_json(worker_url(cid,"/ai"),"POST",effective(cid),0.4)
 except Exception: pass

def sync_all():
 for cid in workers(): sync_worker(cid)

METRICS,SKIPPED,METRIC_LOCK={},{},threading.Lock()      # results of the last minute; skipped pictures not saved yet
def add_metric(cid,engine,lat=None,infer=None,wait=None,skipped=0):
 now=time.time()
 with METRIC_LOCK:
  q=METRICS.setdefault((cid,engine),deque()); q.append({"ts":now,"latency":lat,"inference":infer,"queue_wait":wait})
  while q[0]["ts"]<now-60: q.popleft()
  if skipped: SKIPPED[(cid,engine)]=SKIPPED.get((cid,engine),0)+skipped

def save_metrics():
 """Every 30 s, by its own thread. metric_events is no longer filled; its old rows go after a day, as before."""
 while True:
  time.sleep(30)
  try:
   with METRIC_LOCK: todo=dict(SKIPPED); SKIPPED.clear()
   with DB_LOCK:
    c=db()
    for (cid,engine),n in todo.items():
     c.execute("INSERT INTO metric_totals(camera,engine,skipped,errors) VALUES(?,?,?,0) ON CONFLICT(camera,engine) DO UPDATE SET skipped=skipped+excluded.skipped",(cid,engine,n))
    c.execute("DELETE FROM metric_events WHERE ts<?",(time.time()-86400,)); c.commit(); c.close()
  except sqlite3.Error as e:print("metrics not saved:",e,flush=True)

def metric(cid,engine):
 now=time.time(); c=db()
 with METRIC_LOCK: q=list(METRICS.get((cid,engine),())); more=SKIPPED.get((cid,engine),0)
 rows=[r for r in q if r["ts"]>now-60]; last=q[-1] if q else None
 total=c.execute("SELECT skipped,errors FROM metric_totals WHERE camera=? AND engine=?",(cid,engine)).fetchone(); c.close()
 avg=lambda k: round(sum(r[k] for r in rows if r[k] is not None)/len([r for r in rows if r[k] is not None]),1) if any(r[k] is not None for r in rows) else None
 return {"rate_fps":round(len(rows)/60,3),"results_60s":len(rows),"avg_latency_ms":avg("latency"),"avg_inference_ms":avg("inference"),"avg_queue_wait_ms":avg("queue_wait"),"last_result_age_s":round(now-last["ts"],1) if last else None,"skipped_frames":(int(total["skipped"]) if total else 0)+more,"errors":int(total["errors"]) if total else 0,"busy_estimate_pct":round(sum(r["inference"] or 0 for r in rows)/600,1)}

def camera_payload(cid,w):
 ensure_camera(cid); s=settings(cid)
 try: _,raw,_=request_json("http://127.0.0.1:%d/health"%w["port"],timeout=.4); health=json.loads(raw.decode())
 except Exception: health={"online":False,"recording":False}
 health.setdefault("online",health.get("last_frame_age_s") is not None and health["last_frame_age_s"]<10)
 es=effective(cid)["engines"]; metrics={}
 for engine in DEFAULTS:
  m=metric(cid,engine); m.update(es[engine]); m["model"]=ENGINE_INFO[engine]["model"]; m["classes_supported"]=ENGINE_INFO[engine]["classes"]
  m["available"]=MODEL_PATH.exists() if engine=="pi" else (k210_online() if engine=="k210" else False)
  metrics[engine]=m
 mks=[metric(c,"k210") for c,x in workers().items() if not x["push_mode"] and effective(c)["engines"]["k210"].get("enabled")]
 rates=[m["avg_inference_ms"] for m in mks if m["avg_inference_ms"]]
 metrics["k210"]["fair_share_fps_estimate"]=round(1000/(sum(rates)/len(rates))/max(len(mks),1),2) if rates else None
 metrics["k210"]["queue_wait_ms"]=metrics["k210"]["avg_queue_wait_ms"]
 metrics["pi"]["fallback"]=es["pi"].get("fallback",False)
 return {"id":cid,"name":w.get("name",cid),"board_type":w.get("board_type",""),"board":board_state(cid),
         "push_mode":w["push_mode"],"path":"/cameras/"+cid,"health":health,"engines":metrics,"settings":s["camera"],"video":s["camera"].get("video",{})}

def camera_list(): return [camera_payload(cid,w) for cid,w in sorted(workers().items())]

def esp32_doorbell(cid,dets):
 # 2026-12-25: on-board person detections (ESP32-S3 + OV3660, engine "esp32") also feed the doorbell
 # alerts. A snapshot is fetched only for frames with a person, so an alert carries a photo.
 try:
  if not DOORBELL: return
  # 2026-12-31: where the recorder looks for people itself (PERSON_CHECK=1), the board's finds only make it look at once:
  # of the board's 258 alerts of 28 December, the Pi's detector confirmed none.
  if workers().get(cid,{}).get("person_check") and MODEL_PATH.exists(): return
  items=clean_dets(dets);photo=None
  if any(d["label"]=="person" for d in items):
   try:
    s,b,_=request_json(worker_url(cid,"/snapshot.jpg"),"GET",None,2);photo=b if s==200 else None
   except Exception:photo=None
  DOORBELL.observe(cid,items,photo)
 except Exception as e:print("esp32 doorbell:",e,flush=True)
def clean_dets(items,conf=0,classes=None):
 allow=set(classes or []); out=[]
 if not isinstance(items,list): return out
 for d in items[:32]:
  if not isinstance(d,dict): continue
  try:
   label=str(d.get("label","?"))[:32]; score=max(0,min(1,float(d.get("conf",0))))
   if score<float(conf) or (allow and label not in allow): continue
   out.append({"label":label,"conf":score,"x":int(d.get("x",0)),"y":int(d.get("y",0)),"w":max(1,int(d.get("w",1))),"h":max(1,int(d.get("h",1)))})
  except (ValueError,TypeError): pass
 return out

def choose_camera():
 global LAST_CAMERA
 cands=[(cid,w) for cid,w in sorted(workers().items()) if not w["push_mode"] and settings(cid)["engines"]["k210"].get("enabled")]
 if not cands:return None
 with SCHED_LOCK:
  ids=[c for c,w in cands]
  try:i=(ids.index(LAST_CAMERA)+1)%len(ids)
  except ValueError:i=0
  LAST_CAMERA=cands[i][0];return cands[i]

def ingest_frame(cid,h,raw):
 """One MaixDuino frame -> doorbell + camera worker. h: header-like mapping (.get).
 Returns (http code, reply body). Shared by /local-frame and /local-stream."""
 global K210_LAST_SEEN
 k210_enabled=bool(settings(cid)["engines"]["k210"].get("enabled",False))
 frame_id=str(h.get("X-Frame-Id",""))
 k210_frame_id=str(h.get("X-K210-Frame-Id",""))
 if k210_enabled and (not frame_id or frame_id!=k210_frame_id):
  return 409,{"error":"fresh K210 inference required for each MaixDuino frame"}
 try:infer=max(0,float(h.get("X-K210-Inference-Ms","0")))
 except ValueError:infer=0
 ctype=str(h.get("Content-Type","image/jpeg")).split(";",1)[0].strip().lower()
 hdr={"Content-Type":ctype,"X-Source":"k210" if k210_enabled else "maix",
      "X-Image-Width":str(h.get("X-Image-Width","320")),
      "X-Image-Height":str(h.get("X-Image-Height","240")),
      "X-Frame-Id":frame_id,"X-K210-Frame-Id":k210_frame_id,
      "X-K210-Enabled":"1" if k210_enabled else "0",
      "X-K210-Inference-Ms":str(infer),
      "X-Detections":str(h.get("X-Detections","[]"))}
 # X-K210-Ran: 1 = YOLO ran on this very frame; 0 = the board re-sent the previous
 # frame's boxes for display only. Older boards send no header: every frame counts.
 ran=str(h.get("X-K210-Ran","1")).strip()!="0"
 hdr["X-K210-Ran"]="1" if ran else "0"
 if ran and DOORBELL:DOORBELL.observe(cid,hdr["X-Detections"],raw,ctype)
 req=urllib.request.Request(worker_url(cid,"/frame.jpg"),data=raw,headers=hdr,method="POST")
 try:
  with urllib.request.urlopen(req,timeout=2) as r:out=r.read(2048)
 except urllib.error.HTTPError as e:return e.code,e.read(2048)
 if k210_enabled and ran:
  K210_LAST_SEEN=time.time();add_metric(cid,"k210",None,infer,None,0)
 return 200,out

# /api/v1/local-stream: one long-lived POST from the MaixDuino carrying every frame,
# like the ESP32-CAM's single MJPEG connection. A new TCP connection per frame cost
# the board ~130 ms (measured 2026-12-19); one open connection costs ~14 ms/frame.
# Body: repeated  b"MXF1" + uint32 BE meta_len + uint32 BE jpeg_len + meta JSON + JPEG.
# meta keys are the same names as the /local-frame headers (X-Frame-Id, X-Detections ...).
STREAM_MAGIC=b"MXF1"

class Handler(BaseHTTPRequestHandler):
 protocol_version="HTTP/1.0"
 def log_message(self,*a):pass
 def reply(self,code,data,ctype="application/json"):
  if isinstance(data,(dict,list)):data=json.dumps(data).encode()
  elif isinstance(data,str):data=data.encode()
  self.send_response(code);self.send_header("Content-Type",ctype);self.send_header("Content-Length",str(len(data)));self.send_header("Cache-Control","no-store");self.end_headers()
  if data:self.wfile.write(data)
 def body(self,limit=65536):
  try:n=int(self.headers.get("Content-Length","0"))
  except ValueError:n=0
  if n<0 or n>limit:raise ValueError("request body too large")
  return self.rfile.read(n)
 def obj(self,limit=65536):
  v=json.loads(self.body(limit).decode())
  if not isinstance(v,dict):raise ValueError("expected JSON object")
  return v
 def do_GET(self):
  global K210_LAST_SEEN
  u=urllib.parse.urlsplit(self.path); p=u.path
  if p=="/" or p=="/index.html":return self.reply(200,INDEX,"text/html; charset=utf-8")
  if p in ("/health","/api/v1/health"):return self.reply(200,{"ok":True,"port":PORT,"cameras":len(workers()),"k210_online":k210_online(),"k210_last_seen_s":round(time.time()-K210_LAST_SEEN,1) if K210_LAST_SEEN else None})
  if p=="/api/v1/cameras":return self.reply(200,{"cameras":camera_list(),"engines":ENGINE_INFO,"k210_online":k210_online()})
  if p=="/cameras":return self.reply(200,[{"camera":c["id"],"port":PORT,"path":c["path"],"push_mode":c["push_mode"]} for c in camera_list()])
  if p=="/api/v1/pair-requests":
   c=db();rows=c.execute("SELECT camera,ip,status,requested,updated,detail FROM pair_requests ORDER BY requested DESC").fetchall();c.close()
   return self.reply(200,[{"camera":r["camera"],"ip":r["ip"],"status":r["status"],"requested":r["requested"],"updated":r["updated"],"detail":json.loads(r["detail"])} for r in rows])
  if p=="/api/v1/engines":return self.reply(200,ENGINE_INFO)
  if p.startswith("/api/v1/cameras/") and p.endswith("/ai"):
   cid=p.split("/")[4]
   if cid not in workers():return self.reply(404,{"error":"camera not found"})
   e=board_engine(cid); s=settings(cid)["engines"]
   # NEVER contact the board from this handler by default. The MaixDuino polls
   # this endpoint every ~5s with a ~1.5s budget to learn its own K210 toggle;
   # a synchronous probe of an unreachable board added 1-2s here and made the
   # board log "hub AI settings unavailable". Report the cached sync result and
   # only probe when a human explicitly asks with ?probe=1.
   live=board_ai(cid) if urllib.parse.parse_qs(u.query).get("probe",["0"])[0] in ("1","true") else None
   return self.reply(200,dict(s["k210"],engines=s,board_engine=e,
                              enabled=bool(s[e]["enabled"]) if e else None,
                              board=board_state(cid),board_live=live))
  if p=="/api/v1/k210/next-frame":
   K210_LAST_SEEN=time.time(); chosen=choose_camera()
   if not chosen:return self.reply(204,b"","application/octet-stream")
   cid,w=chosen
   try:
    _,jpg,_=request_json("http://127.0.0.1:%d/small.jpg?w=320&h=240&q=35"%w["port"],timeout=.9)
    if not jpg:return self.reply(204,b"","application/octet-stream")
    token=uuid.uuid4().hex[:16];now=time.time();TOKENS[token]=(cid,now)
    for t,v in list(TOKENS.items()):
     if now-v[1]>60:TOKENS.pop(t,None)
    wait=max(0,(now-LAST_SERVED.get(cid,now))*1000);LAST_SERVED[cid]=now
    self.send_response(200);self.send_header("Content-Type","image/jpeg");self.send_header("Content-Length",str(len(jpg)));self.send_header("Cache-Control","no-store");self.send_header("X-Camera-Id",cid);self.send_header("X-Frame-Token",token);self.send_header("X-Image-Width","320");self.send_header("X-Image-Height","240");self.send_header("X-Queue-Wait-Ms",str(int(wait)));self.end_headers();self.wfile.write(jpg)
   except Exception:self.reply(204,b"","application/octet-stream")
   return
  if p=="/api/v1/doorbell/alerts":
   if not DOORBELL:return self.reply(503,{"error":"doorbell module not loaded"})
   try:since=int(urllib.parse.parse_qs(u.query).get("since",["0"])[0])
   except ValueError:since=0
   return self.reply(200,{"alerts":DOORBELL.recent(since),"status":DOORBELL.status()})
  if p.startswith("/api/v1/doorbell/photo/"):
   parts=p.split("/")
   if not DOORBELL or len(parts)!=7:return self.reply(404,{"error":"not found"})
   f=DOORBELL.photo_path(urllib.parse.unquote(parts[5]),urllib.parse.unquote(parts[6]))
   if not f:return self.reply(404,{"error":"photo not found"})
   return self.reply(200,f.read_bytes(),"image/jpeg")
  if p.startswith("/cameras/"):return self.proxy(p,u.query)
  return self.reply(404,{"error":"not found"})
 def do_POST(self):
  global K210_LAST_SEEN
  p=urllib.parse.urlsplit(self.path).path
  try:
   if p=="/api/v1/pair-requests":
    m=self.obj(8192);cid=str(m.get("camera",m.get("id",""))).lower();ip=str(m.get("ip",""))
    if not ID_RE.fullmatch(cid) or not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}",ip):return self.reply(400,{"error":"invalid camera id or IPv4 address"})
    now=time.time();c=db()
    old=c.execute("SELECT status FROM pair_requests WHERE camera=?",(cid,)).fetchone()
    # Repeated subnet scans must not erase a user's approval before discovery
    # creates the worker config. Approval is trust for this stable camera ID.
    if old and old[0] in ("approved","trusted","rejected"):
     state=old[0]
    else:
     state="trusted" if cid in workers() else "pending"
    c.execute("INSERT INTO pair_requests(camera,ip,status,requested,updated,detail) VALUES(?,?,?,?,?,?) ON CONFLICT(camera) DO UPDATE SET ip=excluded.ip,status=CASE WHEN pair_requests.status IN ('approved','trusted','rejected') THEN pair_requests.status ELSE excluded.status END,updated=excluded.updated,detail=excluded.detail",(cid,ip,state,now,now,json.dumps(m)))
    final=c.execute("SELECT status FROM pair_requests WHERE camera=?",(cid,)).fetchone()[0]
    c.commit();c.close()
    return self.reply(202,{"camera":cid,"status":final})
   if p.startswith("/api/v1/pair-requests/"):
    cid=p.rsplit("/",1)[1];m=self.obj(4096);decision=m.get("status")
    if not ID_RE.fullmatch(cid) or decision not in ("approved","rejected"):return self.reply(400,{"error":"invalid camera or status"})
    c=db();row=c.execute("SELECT camera FROM pair_requests WHERE camera=?",(cid,)).fetchone()
    if not row:c.close();return self.reply(404,{"error":"pair request not found"})
    c.execute("UPDATE pair_requests SET status=?,updated=? WHERE camera=?",(decision,time.time(),cid));c.commit();c.close()
    return self.reply(200,{"camera":cid,"status":decision})
   if p.startswith("/api/v1/cameras/") and p.endswith("/ai"):
    # Simple per-camera toggle: {"enabled":true|false}. Flips the checkbox for
    # whichever engine this board owns (esp32 or k210) and pushes it to the
    # board. The richer per-engine form stays on PUT/PATCH.
    cid=p.split("/")[4]
    if cid not in workers():return self.reply(404,{"error":"camera not found"})
    e=board_engine(cid)
    if not e:return self.reply(409,{"error":"camera has no board_type in cameras.json","camera":cid})
    m=self.obj(4096)
    if "enabled" not in m:return self.reply(400,{"error":"body must be {\"enabled\":true|false}"})
    want=bool(m["enabled"])
    v=dict(settings(cid)["engines"][e]);v["enabled"]=want
    c=db();c.execute("INSERT INTO ai_settings VALUES(?,?,?) ON CONFLICT(camera,engine) DO UPDATE SET value=excluded.value",(cid,e,json.dumps(v)));c.commit();c.close()
    sync_worker(cid)
    res=board_ai(cid,want)   # synchronous here so the caller learns if the board refused
    return self.reply(200,{"ok":True,"camera":cid,"engine":e,"enabled":want,"board":res})
   if p=="/api/v1/k210/heartbeat":K210_LAST_SEEN=time.time();return self.reply(200,{"ok":True})
   if p=="/api/v1/detections":
    m=self.obj(8192);cid=str(m.get("camera",""));engine=str(m.get("engine","k210"))
    if cid not in workers() or engine not in ("k210","esp32","pi"):return self.reply(400,{"error":"invalid camera or engine"})
    if engine=="k210":K210_LAST_SEEN=time.time()
    token=str(m.get("token",""));issued=TOKENS.pop(token,None) if token else None
    if issued and issued[0]!=cid:return self.reply(400,{"error":"token camera mismatch"})
    conf=settings(cid)["engines"][engine];items=clean_dets(m.get("detections",[]),conf.get("confidence",0),conf.get("classes",[]))
    if engine=="esp32":esp32_doorbell(cid,m.get("detections",[]))
    latency=(time.time()-issued[1])*1000 if issued else m.get("latency_ms")
    infer=max(0,float(m.get("inference_ms",0)));wait=max(0,float(m.get("queue_wait_ms",0)));skipped=int(m.get("skipped_frames",0))
    payload={"engine":engine,"iw":int(m.get("iw",320)),"ih":int(m.get("ih",240)),"detections":items,"inference_ms":infer,"latency_ms":latency,"queue_wait_ms":wait,"skipped_frames":skipped}
    try:request_json(worker_url(cid,"/detections"),"POST",payload,1)
    except Exception as e:return self.reply(502,{"error":"worker unavailable","detail":str(e)[:100]})
    add_metric(cid,engine,latency,infer,wait,skipped);return self.reply(200,{"ok":True,"camera":cid,"engine":engine,"accepted":len(items)})
   if p=="/api/v1/person":
    # A recorder on this Pi found a person with the Pi's own detector (PERSON_CHECK=1). The picture comes with it.
    if self.client_address[0] not in ("127.0.0.1","::1"):return self.reply(403,{"error":"only for the recorders on this Pi"})
    jpg=self.body(2<<20);cid=str(self.headers.get("X-Camera-Id",""));score=max(0,min(1,float(self.headers.get("X-Score","0"))))
    if cid not in workers():return self.reply(400,{"error":"invalid camera"})
    return self.reply(200,{"alert":bool(DOORBELL and DOORBELL.person(cid,score,jpg))})
   if p=="/api/v1/local-stream":return self.local_stream()
   if p=="/api/v1/local-frame":
    cid=self.headers.get("X-Camera-Id","maixduino-gc0328")
    if cid not in workers():return self.reply(404,{"error":"local camera is not registered"})
    raw=self.body(200*1024)
    code,out=ingest_frame(cid,self.headers,raw)
    return self.reply(code,out)
   return self.reply(404,{"error":"not found"})
  except (ValueError,json.JSONDecodeError) as e:return self.reply(400,{"error":str(e)})
  except urllib.error.HTTPError as e:return self.reply(e.code,e.read(2048))
  except Exception as e:return self.reply(502,{"error":str(e)[:160]})
 def do_PUT(self):return self.mutate()
 def do_PATCH(self):return self.mutate()
 def mutate(self):
  p=urllib.parse.urlsplit(self.path).path
  try:
   if p.startswith("/api/v1/cameras/") and p.endswith("/ai"):
    cid=p.split("/")[4]
    if cid not in workers():return self.reply(404,{"error":"camera not found"})
    m=self.obj(8192);es=m.get("engines",m)
    if not isinstance(es,dict):return self.reply(400,{"error":"engines must be an object"})
    c=db()
    for engine in DEFAULTS:
     if engine not in es or not isinstance(es[engine],dict):continue
     x=es[engine];v={"enabled":bool(x.get("enabled",False)),"confidence":max(0,min(1,float(x.get("confidence",DEFAULTS[engine]["confidence"])))),"classes":[str(a)[:32] for a in x.get("classes",[])[:80]],"overlay":bool(x.get("overlay",True))}
     c.execute("INSERT INTO ai_settings VALUES(?,?,?) ON CONFLICT(camera,engine) DO UPDATE SET value=excluded.value",(cid,engine,json.dumps(v)))
    c.commit();c.close();sync_worker(cid);push_board_ai(cid);return self.reply(200,{"ok":True,"settings":settings(cid),"board":board_state(cid)})
   if p.startswith("/api/v1/cameras/") and p.endswith("/settings"):
    cid=p.split("/")[4]
    if cid not in workers():return self.reply(404,{"error":"camera not found"})
    m=self.obj(8192);old=settings(cid)["camera"];old.setdefault("video",{}).update(m.get("video",{}))
    c=db();c.execute("INSERT INTO camera_settings VALUES(?,?) ON CONFLICT(camera) DO UPDATE SET value=excluded.value",(cid,json.dumps(old)));c.commit();c.close()
    try:_,raw,_=request_json(worker_url(cid,"/settings"),"POST",m.get("video",{}),3);device=json.loads(raw.decode()) if raw else {"ok":True}
    except Exception as e:device={"ok":False,"error":str(e)}
    return self.reply(200,{"ok":device.get("ok",False),"saved":True,"device":device,"settings":old})
   return self.reply(404,{"error":"not found"})
  except (ValueError,json.JSONDecodeError) as e:return self.reply(400,{"error":str(e)})
 def local_stream(self):
  cid=self.headers.get("X-Camera-Id","maixduino-gc0328")
  if cid not in workers():return self.reply(404,{"error":"local camera is not registered"})
  self.connection.settimeout(15)   # a board that vanishes must not hold a thread forever
  n=ok=bad=resync=0;err=""
  def readn(k):
   b=b""
   while len(b)<k:
    c=self.rfile.read(k-len(b))
    if not c:raise EOFError
    b+=c
   return b
  try:
   while True:
    head=readn(12)
    if head[:4]!=STREAM_MAGIC:
     # The board's socket occasionally mis-reports a partial send and the stream loses
     # its framing (seen 2026-12-19). Skip forward to the next frame marker instead of
     # dropping the connection; give up after 256 KB of garbage.
     resync+=1;skipped=0
     while head[:4]!=STREAM_MAGIC:
      head=head[1:]+readn(1);skipped+=1
      if skipped>256*1024:raise ValueError("no frame marker in 256 KB")
     head=head[:4]+readn(8) if len(head)<12 else head
    ml=int.from_bytes(head[4:8],"big");jl=int.from_bytes(head[8:12],"big")
    if ml>8192 or jl>200*1024:err="frame too large";break
    mb=readn(ml);raw=readn(jl);n+=1
    try:meta=json.loads(mb.decode()) if ml else {}
    except ValueError:bad+=1;continue
    if not isinstance(meta,dict):meta={}
    if isinstance(meta.get("X-Detections"),list):meta["X-Detections"]=json.dumps(meta["X-Detections"])
    try:
     code,_=ingest_frame(cid,meta,raw)
     if code==200:
      ok+=1
      if ok==1:   # where real pictures come from (not just anyone naming the camera): fw_update.py asks its ESP32 there
       try:
        import camera_address;camera_address.put(cid,self.client_address[0])
       except Exception:pass
     else:bad+=1
    except Exception as e:  # noqa: BLE001 - keep the stream alive
     bad+=1;err=str(e)[:120]
  except (EOFError,OSError,ValueError) as e:err=err or type(e).__name__
  print("local-stream %s closed: %d frames, %d ok, %d rejected, %d resyncs %s"%(cid,n,ok,bad,resync,err),flush=True)
  try:self.reply(200,{"frames":n,"ok":ok,"rejected":bad,"resyncs":resync,"error":err})
  except OSError:pass
 def proxy(self,p,query):
  b=p.split("/",3)
  if len(b)<3 or not ID_RE.fullmatch(b[2]):return self.reply(404,{"error":"camera not found"})
  cid=b[2];w=workers().get(cid)
  if not w:return self.reply(404,{"error":"camera not found"})
  tail=b[3] if len(b)>3 else "";routes={"":" /","live":"/stream","snapshot":"/snapshot.jpg","small":"/small.jpg","health":"/health","settings":"/settings","recordings":"/recordings"}
  route=routes.get(tail,"/"+tail)
  if route.startswith(" /"):route=route[1:]
  if ".." in route:return self.reply(400,{"error":"invalid path"})
  url="http://127.0.0.1:%d%s%s"%(w["port"],route,("?"+query) if query else "")
  body=self.body(2*1024*1024) if self.command in ("POST","PUT","PATCH") else None
  try:up=urllib.request.urlopen(urllib.request.Request(url,data=body,method=self.command),timeout=3)
  except urllib.error.HTTPError as e:up=e
  except Exception as e:return self.reply(503,{"error":"camera worker unavailable","detail":str(e)[:120]})
  ctype=up.headers.get("Content-Type","application/octet-stream");self.send_response(getattr(up,"status",200));self.send_header("Content-Type",ctype);self.send_header("Cache-Control","no-store")
  if "multipart/" not in ctype:
   data=up.read(4*1024*1024);self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
  else:
   self.end_headers()
   try:
    while True:
     chunk=up.read1(4096)
     if not chunk:break
     self.wfile.write(chunk)
   except (BrokenPipeError,ConnectionResetError,OSError):pass
  up.close()

def background():
 old=None;last=0
 while True:
  state=k210_online()
  # also every 30 s, so a restarted worker gets its AI settings back (2026-12-26)
  if state!=old or time.time()-last>30:sync_all();old=state;last=time.time()
  time.sleep(2)

INDEX = r'''<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Pi NVR</title>
<style>
:root{color-scheme:dark;--bg:#101419;--p:#192129;--l:#2b3945;--m:#aab8c2;--a:#86d6ff}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:#e9f0f4;font:14px system-ui,Segoe UI,sans-serif}header{padding:16px 22px;background:#151c22;border-bottom:1px solid var(--l);position:sticky;top:0;z-index:2}h1{margin:0;font-size:20px}small,.muted{color:var(--m)}main{max-width:1440px;margin:auto;padding:18px}.notice{padding:12px;background:#302515;border:1px solid #765621;border-radius:9px;margin-bottom:14px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}.card{border:1px solid var(--l);border-radius:12px;background:var(--p);overflow:hidden}.bar{padding:12px 14px;display:flex;justify-content:space-between;border-bottom:1px solid var(--l)}.bar h2{margin:0;font-size:16px}.live-wrap{position:relative}.live{width:100%;aspect-ratio:16/9;object-fit:contain;background:#050709;display:block}.no-signal{position:absolute;inset:0;display:grid;place-items:center;padding:20px;text-align:center;background:#050709;color:#ffae9e;font-weight:600}.body{padding:12px 14px}.status{color:#8de0a6}.bad{color:#ffae9e}.engines{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin:10px 0}.engine{border:1px solid var(--l);border-radius:8px;padding:8px;font-size:12px}.engine label{display:flex;gap:5px;align-items:center}.engine small{display:block;margin:4px 0}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}button,select,input{background:#0f151a;color:#eef5fa;border:1px solid #43535f;border-radius:6px;padding:6px 8px}button{cursor:pointer}button:hover{border-color:var(--a)}details{margin-top:8px;border-top:1px solid var(--l);padding-top:8px}details summary{cursor:pointer;color:var(--a)}.video{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin:8px 0}.video label{font-size:11px;color:var(--m)}.video input,.video select{width:100%}.pending{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px}.pair{padding:10px;border:1px solid #765621;border-radius:8px}.pill{border:1px solid var(--l);border-radius:99px;padding:2px 7px;color:var(--m)}@media(max-width:500px){main{padding:10px}.grid,.engines{grid-template-columns:1fr}}</style>
<style>#bell{max-width:1440px;margin:0 auto;padding:0 18px}#bell .notice{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:14px 0 0}#bell ul{list-style:none;margin:6px 0 0;padding:0;display:flex;gap:8px;flex-wrap:wrap}#bell li{border:1px solid var(--l);border-radius:8px;padding:4px;background:var(--p);font-size:12px;text-align:center}#bell li img{display:block;width:96px;height:72px;object-fit:cover;border-radius:5px}#toast{position:fixed;right:16px;bottom:16px;z-index:9;display:none;background:#3a1717;border:2px solid #ff7a6b;border-radius:12px;padding:10px;box-shadow:0 6px 30px #000a;max-width:340px;cursor:pointer}#toast b{font-size:17px;color:#ffd2cc}#toast img{display:block;width:320px;max-width:100%;margin-top:8px;border-radius:7px}</style>
<header><h1>ESP32-CAM + Pi 4 NVR</h1><small>192.168.0.196:8080 · Pi records the full-resolution stream</small><span id=hub style="float:right"></span></header><div id=toast onclick="this.style.display='none'"></div><section id=bell></section><main><section id=pending></section><section id=cams class=grid>Loading cameras…</section></main>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function api(url,method="GET",body){let r=await fetch(url,{method,headers:body?{"Content-Type":"application/json"}:{},body:body?JSON.stringify(body):undefined});let t=await r.text(),x={};try{x=JSON.parse(t)}catch{}if(!r.ok)throw Error(x.error||r.status);return x}
async function pending(){let a=await api("/api/v1/pair-requests"),p=a.filter(x=>x.status==="pending");$("#pending").innerHTML=p.length?'<div class=notice><b>New camera approval required</b><div class=pending>'+p.map(x=>'<div class=pair><b>'+esc(x.camera)+'</b> · '+esc(x.ip)+'<div class=row><button onclick="decide(\''+esc(x.camera)+'\',\'approved\')">Approve & trust</button><button onclick="decide(\''+esc(x.camera)+'\',\'rejected\')">Reject</button></div></div>').join("")+"</div></div>":""}
async function decide(id,status){await api("/api/v1/pair-requests/"+encodeURIComponent(id),"POST",{status});await refresh()}
function engine(cid,key,label,e){return '<div class=engine><label><input id="'+cid+"-"+key+'-enabled" type=checkbox '+(e.enabled?"checked":"")+'> <b>'+label+'</b></label><small>'+esc(e.model)+(e.fallback?" · automatic fallback":"")+'<br>'+e.rate_fps+' fps · '+(e.avg_latency_ms??"—")+' ms · age '+(e.last_result_age_s??"—")+' s</small><div class=row>conf <input id="'+cid+"-"+key+'-conf" type=number min=0 max=1 step=.05 value="'+(e.confidence??.45)+'" style="width:62px"> boxes <input id="'+cid+"-"+key+'-overlay" type=checkbox '+(e.overlay!==false?"checked":"")+'></div><input id="'+cid+"-"+key+'-classes" placeholder="all classes" value="'+esc((e.classes||[]).join(", "))+'" style="width:100%" title="Comma-separated class filter"></div>'}
function video(c){let v=c.video||{},keys=[["brightness",-2,2],["contrast",-2,2],["sharpness",-2,2],["hmirror",0,1],["vflip",0,1]];return '<div class=video><label>Resolution<select data-v=framesize><option value="">device default</option>'+["QQVGA","QVGA","VGA","SVGA","XGA","SXGA","UXGA"].map(x=>'<option '+(v.framesize===x?"selected":"")+'>'+x+'</option>').join("")+'</select></label><label>JPEG quality<input data-v=quality type=number min=10 max=63 value="'+(v.quality??12)+'"></label><label>FPS<input data-v=fps type=number min=1 max=20 value="'+(v.fps??8)+'"></label>'+keys.map(x=>'<label>'+x[0]+'<input data-v='+x[0]+' type=number min='+x[1]+' max='+x[2]+' value="'+(v[x[0]]??0)+'"></label>').join("")+'</div>'}
function card(c){let h=c.health||{},live=h.last_frame_age_s!=null&&h.last_frame_age_s<10,e=c.engines,b=c.board||{},bs=b.last_sync||null,btxt=!b.controllable?"no board control (set board_type + control_url in cameras.json)":(bs?(bs.ok?"board AI synced"+(bs.ai_enabled!=null?" · board reports "+(bs.ai_enabled?"on":"off"):""):"board sync FAILED: "+esc(String(bs.error||bs.http||"")) ):"board not contacted yet");return '<article class=card><div class=bar><h2>'+esc(c.id)+'</h2><span class="'+(live?"status":"bad")+'">'+(live?"LIVE":"NO SIGNAL")+(h.recording?" · REC":"")+'</span></div>'+(c.name&&c.name!==c.id?'<div class=muted style="padding:0 10px">'+esc(c.name)+(b.board_type?" · "+esc(b.board_type):"")+'</div>':"")+'<div class=live-wrap><img class=live src="'+c.path+'/live" loading=lazy onload="liveFrame(this)" onerror="retryLive(this)"><div class=no-signal style="display:'+(live?"none":"grid")+'">'+(c.push_mode?"MaixDuino has no recent camera frames. Check the GC0328 sensor and ribbon.":"Camera feed is unavailable.")+'</div></div><div class=body><div class=muted title="Rolling 10-second receive rate">'+Number(h.capture_fps??0).toFixed(1)+' FPS | '+Number(h.frames||0).toLocaleString()+' total frames | motion '+(h.motion?"yes":"no")+' | '+(c.push_mode?"MaixDuino":"ESP32-CAM")+'</div><div class="muted" title="State of the on-board AI toggle pushed to this board">'+btxt+'</div><div class=engines>'+engine(c.id,"esp32","ESP32 face",e.esp32)+engine(c.id,"k210","Label by K210",e.k210)+engine(c.id,"pi","Pi NanoDet (fallback)",e.pi)+'</div><div class=row><button onclick="saveAI(\''+c.id+'\')">Save AI settings</button><button onclick="enableK(\''+c.id+'\')">Label by K210</button><a href="'+c.path+'/snapshot.jpg" target=_blank>snapshot</a><a href="'+c.path+'/recordings" target=_blank>recordings</a></div><div class=muted>K210 fair share '+(e.k210.fair_share_fps_estimate??"—")+' fps · wait '+(e.k210.queue_wait_ms??"—")+' ms · estimated busy '+e.k210.busy_estimate_pct+'% · skipped '+e.k210.skipped_frames+'<br>Pi NanoDet '+(e.pi.available?"ready":"model unavailable")+' · fallback '+(e.pi.fallback?"active":"idle")+' · skipped '+e.pi.skipped_frames+'<br>ESP face '+(e.esp32.available?"ready":"unsupported on this classic ESP32-CAM")+'</div><details><summary>Camera settings</summary>'+video(c)+'<button onclick="saveVideo(\''+c.id+'\')">Apply and save settings</button><p class=muted>NanoDet: COCO80 · K210 YOLOv2: VOC20 · ESP model: face only</p></details></div></article>'}
function cardById(id){return [...document.querySelectorAll(".card")].find(c=>c.querySelector("h2")?.textContent===id)}
function uiKey(el){return el.id||(el.dataset.v?"v:"+el.dataset.v:null)}
function controlValue(el){return el.type==="checkbox"?el.checked:el.value}
function captureUiState(){let out={},active=document.activeElement;for(const c of document.querySelectorAll(".card")){let id=c.querySelector("h2")?.textContent,values={};if(!id)continue;c.querySelectorAll("input,select").forEach(el=>{let key=uiKey(el);if(key&&el.dataset.dirty==="1")values[key]=controlValue(el)});let focused=c.contains(active)?uiKey(active):null;out[id]={open:c.querySelector("details")?.open,values,focused}}return out}
function restoreUiState(saved){let focus=null;for(const c of document.querySelectorAll(".card")){let id=c.querySelector("h2")?.textContent,state=saved[id];if(!state)continue;let details=c.querySelector("details");if(details)details.open=!!state.open;for(const el of c.querySelectorAll("input,select")){let key=uiKey(el);if(key&&Object.prototype.hasOwnProperty.call(state.values,key)){let value=state.values[key];if(el.type==="checkbox")el.checked=!!value;else el.value=value;el.dataset.dirty="1"}if(key&&key===state.focused)focus=el}}if(focus)focus.focus({preventScroll:true})}
const aiSaveQueues=new Map();
async function saveAI(id){let previous=aiSaveQueues.get(id)||Promise.resolve();let job=previous.catch(()=>{}).then(async()=>{let c=cardById(id);if(!c)return;let es={},sent={};for(let k of ["esp32","k210","pi"]){for(let suffix of ["enabled","conf","overlay","classes"]){let el=document.getElementById(id+"-"+k+"-"+suffix);sent[el.id]=controlValue(el)}es[k]={enabled:sent[id+"-"+k+"-enabled"],confidence:Number(sent[id+"-"+k+"-conf"]),overlay:sent[id+"-"+k+"-overlay"],classes:String(sent[id+"-"+k+"-classes"]).split(",").map(x=>x.trim()).filter(Boolean)}}await api("/api/v1/cameras/"+encodeURIComponent(id)+"/ai","PUT",{engines:es});for(const [key,value] of Object.entries(sent)){let el=document.getElementById(key);if(el&&controlValue(el)===value)delete el.dataset.dirty}await refresh()});aiSaveQueues.set(id,job);try{return await job}finally{if(aiSaveQueues.get(id)===job)aiSaveQueues.delete(id)}}
async function enableK(id){let el=document.getElementById(id+"-k210-enabled");el.checked=true;el.dataset.dirty="1";await saveAI(id)}
async function saveVideo(id){let c=cardById(id);if(!c)return;let v={},sent={};c.querySelectorAll("[data-v]").forEach(x=>{let raw=x.value;sent["v:"+x.dataset.v]=x.dataset.v==="framesize"?raw:Number(raw);v[x.dataset.v]=sent["v:"+x.dataset.v]});await api("/api/v1/cameras/"+encodeURIComponent(id)+"/settings","PATCH",{video:v});for(const el of c.querySelectorAll("[data-v]")){let value=sent["v:"+el.dataset.v];if(el.value===(el.dataset.v==="framesize"?value:String(value)))delete el.dataset.dirty}await refresh()}
$("#cams").addEventListener("input",ev=>{if(ev.target.matches("input,select"))ev.target.dataset.dirty="1"});
$("#cams").addEventListener("change",ev=>{let el=ev.target;if(!el.matches('input[type=checkbox][id$="-enabled"],input[type=checkbox][id$="-overlay"]'))return;el.dataset.dirty="1";let id=el.closest(".card")?.querySelector("h2")?.textContent;if(id)saveAI(id).catch(e=>{$("#hub").textContent="AI settings save failed: "+e})});
let refreshBusy=false;
function liveFrame(img){img.dataset.lastFrame=String(Date.now());img.dataset.retryCount="0";img.dataset.retryPending="0"}
function retryLive(img){if(!img.isConnected||img.dataset.retryPending==="1")return;let n=Number(img.dataset.retryCount||0),delay=Math.min(30000,1000*Math.pow(2,Math.min(n,5)));img.dataset.retryCount=String(n+1);img.dataset.retryPending="1";setTimeout(()=>{if(!img.isConnected)return;img.dataset.lastFrame=String(Date.now());img.dataset.retryPending="0";img.src=img.src.split("?")[0]+"?retry="+Date.now()},delay)}
async function refresh(){if(refreshBusy)return;refreshBusy=true;try{let [a,h]=await Promise.all([api("/api/v1/cameras"),api("/health")]);$("#hub").innerHTML='<span class=pill>K210 '+(h.k210_online?"online":"offline")+'</span>';let ids=a.cameras.map(c=>c.id).join("|");if($("#cams").dataset.cameraRoster!==ids||(a.cameras.length&&!$("#cams").querySelector(".card"))){let ui=captureUiState();$("#cams").innerHTML=a.cameras.map(card).join("")||"No active cameras yet.";$("#cams").dataset.cameraRoster=ids;restoreUiState(ui)}else{for(let c of a.cameras){let n=[...document.querySelectorAll(".card")].find(x=>x.querySelector("h2")?.textContent===c.id);if(!n)continue;let v=c.health||{},live=v.last_frame_age_s!=null&&v.last_frame_age_s<10,b=n.querySelector(".bar span");if(b){b.className=live?"status":"bad";b.textContent=(live?"LIVE":"NO SIGNAL")+(v.recording?" · REC":"")}let ns=n.querySelector(".no-signal");if(ns)ns.style.display=live?"none":"grid";let im=n.querySelector(".live");if(im&&Date.now()-Number(im.dataset.lastFrame||0)>12000)retryLive(im);let m=n.querySelector(".body > .muted");if(m)m.textContent=Number(v.capture_fps??0).toFixed(1)+" FPS | "+Number(v.frames||0).toLocaleString()+" total frames | motion "+(v.motion?"yes":"no")+" | "+(c.push_mode?"MaixDuino":"ESP32-CAM")}}await pending().catch(()=>{})}catch(e){$("#hub").textContent="NVR unavailable: "+e}finally{refreshBusy=false}}
refresh();setInterval(refresh,5000);
// Doorbell: poll the hub every 2 s; show a toast + beep for each new alert and keep the last 10.
// Plain-http LAN pages cannot use system notifications, so this is all in-page.
let bellSince=-1,bellList=[],bellAudio=null,bellTimer=null,bellStatus=null;
document.addEventListener("click",()=>{if(!bellAudio)try{bellAudio=new (window.AudioContext||window.webkitAudioContext)();bellRender(bellStatus)}catch{}},{once:true});
function bellBeep(){if(!bellAudio)return;try{bellAudio.resume();let t=bellAudio.currentTime;[0,.25].forEach((d,i)=>{let o=bellAudio.createOscillator(),g=bellAudio.createGain();o.frequency.value=i?660:880;g.gain.setValueAtTime(.25,t+d);g.gain.exponentialRampToValueAtTime(.001,t+d+.22);o.connect(g).connect(bellAudio.destination);o.start(t+d);o.stop(t+d+.23)})}catch{}}
function bellPhoto(a){return a.photo?"/api/v1/doorbell/photo/"+encodeURIComponent(a.camera)+"/"+encodeURIComponent(a.photo):""}
function bellHM(a){return String(a.t||"").slice(11,16)}
function bellRender(st){let h='<div class=notice><b>Doorbell</b><span class=muted>'+(st?("watching "+esc((st.cameras||[]).join(", "))+" · "+st.alerts+" alerts since hub start"):"")+(bellAudio?"":" · click anywhere to enable the alert sound")+'</span></div>';if(bellList.length)h+='<ul>'+bellList.slice(-10).reverse().map(a=>'<li>'+(a.photo?'<a href="'+bellPhoto(a)+'" target=_blank><img src="'+bellPhoto(a)+'" loading=lazy></a>':'')+'Person '+esc(bellHM(a))+'<br><small>'+esc(a.camera)+' · '+Number(a.conf).toFixed(2)+'</small></li>').join("")+'</ul>';$("#bell").innerHTML=h}
function bellToast(a){let el=$("#toast");el.innerHTML='<b>Person at the door '+esc(bellHM(a))+'</b><br><small>'+esc(a.camera)+' · confidence '+Number(a.conf).toFixed(2)+' · click to close</small>'+(a.photo?'<img src="'+bellPhoto(a)+'">':'');el.style.display="block";clearTimeout(bellTimer);bellTimer=setTimeout(()=>el.style.display="none",30000);bellBeep();document.title="\u{1F514} Person at the door";setTimeout(()=>document.title="Pi NVR",30000)}
async function bellPoll(){try{let r=await api("/api/v1/doorbell/alerts?since="+Math.max(0,bellSince));let fresh=r.alerts||[];bellStatus=r.status;if(fresh.length){bellList=bellList.concat(fresh).slice(-50);if(bellSince>=0)bellToast(fresh[fresh.length-1]);bellSince=fresh[fresh.length-1].id}else if(bellSince<0)bellSince=0;bellRender(r.status)}catch(e){$("#bell").innerHTML=""}}
bellPoll();setInterval(bellPoll,2000);
</script>
'''

def main():
 init_db(); c=db(); now=time.time()
 for cid,w in workers().items():
  c.execute("INSERT OR IGNORE INTO pair_requests(camera,ip,status,requested,updated,detail) VALUES(?,?,?,?,?,?)",(cid,"0.0.0.0","trusted",now,now,"{}"))
 c.commit();c.close()
 threading.Thread(target=background,daemon=True).start();threading.Thread(target=save_metrics,daemon=True).start();sync_all()
 srv=ThreadingHTTPServer(("0.0.0.0",PORT),Handler);srv.daemon_threads=True
 print("NVR hub listening on 0.0.0.0:%d (%d workers)"%(PORT,len(workers())),flush=True);srv.serve_forever()

if __name__=="__main__":main()