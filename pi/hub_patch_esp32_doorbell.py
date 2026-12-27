p="/opt/esp32cam-nvr/nvr_hub.py"; t=open(p).read()
a="def clean_dets(items,conf=0,classes=None):\n"
f='''def esp32_doorbell(cid,dets):
 # 2026-12-25: on-board person detections (ESP32-S3 + OV3660, engine "esp32") also feed the doorbell
 # alerts. A snapshot is fetched only for frames with a person, so an alert carries a photo.
 try:
  if not DOORBELL: return
  items=clean_dets(dets);photo=None
  if any(d["label"]=="person" for d in items):
   try:
    s,b,_=request_json(worker_url(cid,"/snapshot.jpg"),"GET",None,2);photo=b if s==200 else None
   except Exception:photo=None
  DOORBELL.observe(cid,items,photo)
 except Exception as e:print("esp32 doorbell:",e,flush=True)
'''
assert t.count(a)==1 and "esp32_doorbell" not in t; t=t.replace(a,f+a,1)
b='    conf=settings(cid)["engines"][engine];items=clean_dets(m.get("detections",[]),conf.get("confidence",0),conf.get("classes",[]))\n'
assert t.count(b)==1
t=t.replace(b,b+'    if engine=="esp32":esp32_doorbell(cid,m.get("detections",[]))\n',1)
open(p,"w").write(t)
print("patched")
