#!/usr/bin/env python3
"""Keeps the hub's database from holding up the pictures of the MaixDuino.

  python3 hub_patch_database.py nvr_hub.py     changes the file in place, or says why not and leaves it alone

Before: every detection result was written to the database at once, by the same thread that receives the MaixDuino's
pictures, and every picture also asked for a write lock just to read its settings. The camera list went through a day of
results for every camera. When that took more than 5 seconds, requests failed with "database is locked" and the
MaixDuino gave up its connection, which cost about 20 seconds of video.
Now: results stay in memory (only the last minute was ever shown), settings are read again only after a change, and
readers no longer wait for writers (WAL).
"""
import sys

CHANGES = [
    ('''import urllib.request, uuid
''', '''import urllib.request, uuid
from collections import deque
'''),
    (''' c=sqlite3.connect(str(DB_PATH),timeout=5); c.row_factory=sqlite3.Row
 return c
''', ''' c=sqlite3.connect(str(DB_PATH),timeout=10); c.row_factory=sqlite3.Row
 c.execute("PRAGMA synchronous=NORMAL")     # with WAL a power cut can lose the last change, but not damage the file
 return c

# One connection stays open. It tells cheaply whether another one has changed the database.
WATCH,WATCH_LOCK=None,threading.Lock()
def db_version():
 global WATCH
 with WATCH_LOCK:
  if WATCH is None: WATCH=sqlite3.connect(str(DB_PATH),timeout=10,check_same_thread=False)
  return WATCH.execute("PRAGMA data_version").fetchone()[0]
'''),
    ('''  c=db(); c.executescript("""
''', '''  c=db(); c.execute("PRAGMA journal_mode=WAL"); c.executescript("""
'''),
    ('''def ensure_camera(cid):
 c=db()
''', '''ENSURED,SETTINGS=set(),{}
def ensure_camera(cid):
 if cid in ENSURED: return
 c=db()
'''),
    ('''VALUES(?,?)",(cid,json.dumps({"video":{}})))
 c.commit(); c.close()
''', '''VALUES(?,?)",(cid,json.dumps({"video":{}})))
 c.commit(); c.close(); ENSURED.add(cid)
'''),
    (''' ensure_camera(cid); c=db()
 es={r["engine"]''', ''' ensure_camera(cid); ver=db_version(); hit=SETTINGS.get(cid)
 if hit and hit[0]==ver: return json.loads(hit[1])      # a copy, callers may change it
 c=db()
 es={r["engine"]'''),
    (''' return {"engines":es,"camera":json.loads(row[0]) if row else {"video":{}}}
''', ''' out={"engines":es,"camera":json.loads(row[0]) if row else {"video":{}}}
 SETTINGS[cid]=(ver,json.dumps(out)); return out
'''),
    ('''def add_metric(cid,engine,lat=None,infer=None,wait=None,skipped=0):
 now=time.time()
 with DB_LOCK:
  c=db(); c.execute("INSERT INTO metric_events VALUES(?,?,?,?,?,?,?)",(cid,engine,now,lat,infer,wait,skipped))
  c.execute("INSERT INTO metric_totals(camera,engine,skipped,errors) VALUES(?,?,?,0) ON CONFLICT(camera,engine) DO UPDATE SET skipped=skipped+excluded.skipped",(cid,engine,skipped))
  c.execute("DELETE FROM metric_events WHERE ts<?",(now-86400,)); c.commit(); c.close()
''', '''METRICS,SKIPPED,METRIC_LOCK={},{},threading.Lock()      # results of the last minute; skipped pictures not saved yet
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
'''),
    (''' rows=c.execute("SELECT ts,latency,inference,queue_wait FROM metric_events WHERE camera=? AND engine=? AND ts>?",(cid,engine,now-60)).fetchall()
 last=c.execute("SELECT ts,latency,inference,queue_wait FROM metric_events WHERE camera=? AND engine=? ORDER BY ts DESC LIMIT 1",(cid,engine)).fetchone()
''', ''' with METRIC_LOCK: q=list(METRICS.get((cid,engine),())); more=SKIPPED.get((cid,engine),0)
 rows=[r for r in q if r["ts"]>now-60]; last=q[-1] if q else None
'''),
    ('''"skipped_frames":int(total["skipped"]) if total else 0''', '''"skipped_frames":(int(total["skipped"]) if total else 0)+more'''),
    (''' threading.Thread(target=background,daemon=True).start();sync_all()
''', ''' threading.Thread(target=background,daemon=True).start();threading.Thread(target=save_metrics,daemon=True).start();sync_all()
'''),
]


def patch(text):
    for old, new in CHANGES:
        if text.count(old) != 1:
            raise SystemExit(f"Not changed: this hub is different from the one the change was made for, near: {old.strip()[:70]!r}")
        text = text.replace(old, new)
    compile(text, "nvr_hub.py", "exec")
    return text


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8", newline="") as f:
        code = f.read()
    if "def save_metrics" in code:
        raise SystemExit("Already changed")
    code = patch(code)
    with open(sys.argv[1], "w", encoding="utf-8", newline="") as f:
        f.write(code)
    print("changed")
