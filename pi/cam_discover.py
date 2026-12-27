#!/usr/bin/env python3
"""Discover ESP32-CAMs, submit first-seen cameras for Pi approval, and provision trusted workers."""
import concurrent.futures
import ipaddress
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

CONF_DIR = Path(os.environ.get("CONF_DIR", "/etc/esp32cam-nvr.d"))
BASE_ENV = Path(os.environ.get("BASE_ENV", "/etc/esp32cam-nvr.env"))
STORAGE_ROOT = os.environ.get("STORAGE_ROOT", "/storage/cam")
RUN_USER = os.environ.get("RUN_USER", "pi")
FIRST_PORT = int(os.environ.get("FIRST_PORT", "8082"))
INFO_PORT = int(os.environ.get("INFO_PORT", "80"))
HUB = os.environ.get("HUB_URL", "http://127.0.0.1:8080")
DRY = os.environ.get("DRY_RUN") == "1"
SKIP_KEYS = ("CAM_URL", "STORAGE_DIR", "STREAM_PORT", "CAM_ID", "PUSH_MODE")

def local_net():
 s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
 try:s.connect(("10.255.255.255",1));ip=s.getsockname()[0]
 finally:s.close()
 return ipaddress.ip_network(ip+"/24",strict=False)

def probe(ip):
 try:
  with urllib.request.urlopen("http://%s:%d/info"%(ip,INFO_PORT),timeout=1) as r:d=json.loads(r.read(400).decode(errors="replace"))
  if d.get("type")=="esp32cam" and re.fullmatch(r"[a-z0-9-]{3,40}",d.get("id","")):
   d["ip"]=d.get("ip",ip);return d
 except Exception:pass
 return None

def post_json(url,obj,method="POST"):
 req=urllib.request.Request(url,data=json.dumps(obj).encode(),headers={"Content-Type":"application/json"},method=method)
 with urllib.request.urlopen(req,timeout=2) as r:return json.loads(r.read(4096).decode())

def request_status(camera,ip):
 try:
  post_json(HUB+"/api/v1/pair-requests",{"camera":camera,"ip":ip,"type":"esp32cam"})
  req=urllib.request.Request(HUB+"/api/v1/pair-requests")
  with urllib.request.urlopen(req,timeout=2) as r:rows=json.loads(r.read(65536).decode())
  return next((x.get("status") for x in rows if x.get("camera")==camera),"pending")
 except Exception as e:
  print("hub approval check unavailable for %s: %s"%(camera,e))
  return "pending"

def main():
 hosts=os.environ.get("SCAN_HOSTS")
 hosts=hosts.split(",") if hosts else [str(h) for h in local_net().hosts()]
 with concurrent.futures.ThreadPoolExecutor(48) as pool: found=[d for d in pool.map(probe,hosts) if d]
 CONF_DIR.mkdir(parents=True,exist_ok=True)
 used=set()
 for f in CONF_DIR.glob("*.env"):
  m=re.search(r"^STREAM_PORT=(\d+)",f.read_text(errors="ignore"),re.M)
  if m:used.add(int(m.group(1)))
 base="".join(line for line in BASE_ENV.read_text().splitlines(True) if line.split("=")[0].strip() not in SKIP_KEYS) if BASE_ENV.exists() else ""
 created=0
 for d in found:
  cid=d["id"];conf=CONF_DIR/(cid+".env")
  if conf.exists():continue
  state="pending" if DRY else request_status(cid,d["ip"])
  # A previously trusted ID may be provisioned again if its worker config is absent.
  if state not in ("approved","trusted"): 
   print("%s at %s requires approval (status=%s)"%(cid,d["ip"],state))
   continue
  port=next(p for p in range(FIRST_PORT,FIRST_PORT+200) if p not in used);used.add(port)
  storage="%s/%s"%(STORAGE_ROOT,cid)
  text=("# approved camera %s\nCAM_ID=%s\nCAM_URL=http://%s:81/stream\nSTORAGE_DIR=%s\nSTREAM_PORT=%d\n%s"%(cid,cid,d["ip"],storage,port,base))
  print("approved camera %s at %s; private worker port %d"%(cid,d["ip"],port))
  if DRY:continue
  conf.write_text(text);os.chmod(conf,0o644)
  os.makedirs(storage,exist_ok=True);u=pwd.getpwnam(RUN_USER);os.chown(storage,u.pw_uid,u.pw_gid)
  if not os.environ.get("NO_SYSTEMD"):subprocess.run(["systemctl","enable","--now","esp32cam-nvr@%s.service"%cid],check=False)
  created+=1
 print("discovered %d ESP32-CAM(s); provisioned %d after approval"%(len(found),created) if found else "no cameras answered")

if __name__=="__main__":sys.exit(main())
