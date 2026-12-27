# Continuous MaixDuino YOLOv2 coprocessor.
# Pi serves the only NVR UI. The board asks its fair K210 queue for one fresh
# 320x240 sample at a time, then also services its onboard GC0328 camera.
import gc
GC_HEAP_TARGET = 448 * 1024
# Temporary controlled benchmark: isolate the onboard camera + resident YOLO + LCD.
LOCAL_BENCHMARK_ONLY = False
LOCAL_SENSOR_DUAL_BUFFER = False
LOCAL_BENCHMARK_ENCODE_ONLY = False
LOCAL_BENCHMARK_RAW_ONLY = False
LOCAL_SKIP_REMOTE_K210 = True
try:
 import Maix
 current_gc_heap = Maix.utils.gc_heap_size()
 if current_gc_heap != GC_HEAP_TARGET:
  print("Changing MaixPy GC heap",current_gc_heap,"->",GC_HEAP_TARGET)
  Maix.utils.gc_heap_size(GC_HEAP_TARGET)
  import machine
  machine.reset()
 else:
  print("MaixPy GC heap confirmed",current_gc_heap)
 gc.collect()
except Exception as e:
 print("MaixPy GC heap configuration failed:",e)
import sys
import time
import socket
import ujson
import os
import aiwatch

PI_HOST=aiwatch.PI_HOST
PI_PORT=8080
MAIX_ID="maixduino-gc0328"
SENSOR_JPEG="/ram/maix.jpg"
MAX_JPEG=60000
MAX_RAW_FRAME=200*1024
LOCAL_PUBLISH_WIDTH=320
LOCAL_PUBLISH_HEIGHT=240
LOCAL_SENSOR_RETRY_MS=5000
local_sensor_unavailable=False
local_sensor_retry_at=0
local_sensor_stage='idle'
remote_stage='idle'
LOCAL_BATCH=1
REMOTE_POLL_INTERVAL_MS=1000
last_remote_poll_at=None
GC0328_AEC_TARGET=0x30  # auto-exposure luminance target; lower = darker, fewer blown highlights
LOCAL_JPEG_QUALITY=80
LOCAL_MIN_JPEG_QUALITY=55
local_dets=[]
local_frames=0
local_last_frame_start=None
local_measured_fps=0.0
local_sensor_module=None
local_sensor_ready=False
RAMDISK_READY=False
local_post_socket=None

def send_all(sock,data):
 pos=0
 while pos<len(data):
  n=sock.send(data[pos:pos+4096])
  if n<=0:raise OSError("socket send failed")
  pos+=n

def post_local_jpeg(path,items,frame_id,inference_ms,k210_enabled):
 f=None;sock=socket.socket()
 try:
  f=open(path,"rb");data=f.read();f.close();f=None
  if not data or len(data)>MAX_JPEG:return -2
  k210_id=str(frame_id) if k210_enabled else ""
  head=("POST /api/v1/local-frame HTTP/1.0\r\nHost: "+PI_HOST+
        "\r\nContent-Type: image/jpeg\r\nX-Camera-Id: "+MAIX_ID+
        "\r\nX-Image-Width: "+str(LOCAL_PUBLISH_WIDTH)+
        "\r\nX-Image-Height: "+str(LOCAL_PUBLISH_HEIGHT)+
        "\r\nX-Frame-Id: "+str(frame_id)+
        "\r\nX-K210-Frame-Id: "+k210_id+
        "\r\nX-K210-Enabled: "+("1" if k210_enabled else "0")+
        "\r\nX-K210-Inference-Ms: "+str(inference_ms)+
        "\r\nX-Detections: "+ujson.dumps(items)+
        "\r\nContent-Length: "+str(len(data))+"\r\n\r\n").encode()
  try:sock.settimeout(2)
  except Exception:pass
  sock.connect((PI_HOST,PI_PORT));send_all(sock,head);send_all(sock,data)
  try:sock.shutdown(socket.SHUT_WR)
  except Exception:pass
  return 202
 except Exception:return -1
 finally:
  if f is not None:f.close()
  sock.close()

def read_http_status(sock):
 data=b""
 while b"\r\n\r\n" not in data and len(data)<2048:
  part=sock.recv(512)
  if not part:raise OSError("Pi closed raw-frame response")
  data+=part
 sep=data.find(b"\r\n\r\n")
 if sep<0:raise OSError("invalid Pi raw-frame response")
 lines=data[:sep].split(b"\r\n")
 status=lines[0].split(b" ")
 if len(status)<2:raise OSError("invalid Pi HTTP status")
 code=int(status[1]);need=0
 for line in lines[1:]:
  if line.lower().startswith(b"content-length:"):
   need=int(line.split(b":",1)[1].strip());break
 body=data[sep+4:]
 while len(body)<need:
  part=sock.recv(min(512,need-len(body)))
  if not part:raise OSError("short Pi raw-frame response")
  body+=part
 return code

def close_local_post_socket():
 global local_post_socket
 if local_post_socket is not None:
  try:local_post_socket.close()
  except Exception:pass
  local_post_socket=None

def post_local_rgb565(data,items,frame_id,inference_ms,k210_enabled):
 global local_post_socket
 expected=LOCAL_PUBLISH_WIDTH*LOCAL_PUBLISH_HEIGHT*2
 if len(data)!=expected or len(data)>MAX_RAW_FRAME:return -2
 try:
  if local_post_socket is None:
   local_post_socket=socket.socket()
   try:local_post_socket.settimeout(2)
   except Exception:pass
   local_post_socket.connect((PI_HOST,PI_PORT))
  k210_id=str(frame_id) if k210_enabled else ""
  head=("POST /api/v1/local-frame HTTP/1.1\r\nHost: "+PI_HOST+
        "\r\nConnection: keep-alive\r\nContent-Type: application/x-rgb565le"+
        "\r\nX-Camera-Id: "+MAIX_ID+
        "\r\nX-Image-Width: "+str(LOCAL_PUBLISH_WIDTH)+
        "\r\nX-Image-Height: "+str(LOCAL_PUBLISH_HEIGHT)+
        "\r\nX-Frame-Id: "+str(frame_id)+
        "\r\nX-K210-Frame-Id: "+k210_id+
        "\r\nX-K210-Enabled: "+("1" if k210_enabled else "0")+
        "\r\nX-K210-Inference-Ms: "+str(inference_ms)+
        "\r\nX-Detections: "+ujson.dumps(items)+
        "\r\nContent-Length: "+str(len(data))+"\r\n\r\n").encode()
  send_all(local_post_socket,head);send_all(local_post_socket,data)
  return read_http_status(local_post_socket)
 except Exception as e:
  aiwatch.ui_log("Pi raw stream reconnect",e)
  close_local_post_socket()
  return -1

def process_hub_camera():
 global remote_stage
 if not RAMDISK_READY:
  remote_stage='RAM disk unavailable'
  return False
 remote_stage='request frame'
 hub_t0=time.ticks_ms();fetch_t0=time.ticks_ms()
 info=aiwatch.fetch_next_frame()
 fetch_ms=time.ticks_diff(time.ticks_ms(),fetch_t0)
 if not info:return False
 if info["bytes"]>MAX_JPEG:
  print("K210 sample too large; dropped",info["camera"],info["bytes"])
  return False
 im=None;rc=-1
 try:
  remote_stage='JPEG decode %dB'%info['bytes'];gc.collect()
  im=aiwatch.image.Image(aiwatch.TMP)
  remote_stage='AI pixel conversion';im.pix_to_ai()
  remote_stage='KPU model load'
  load_t0=time.ticks_ms();task=aiwatch._load_task()
  load_ms=time.ticks_diff(time.ticks_ms(),load_t0);t0=time.ticks_ms()
  remote_stage='YOLO inference'
  items=aiwatch._dets(aiwatch.kpu.run_yolo2(task,im))
  elapsed=time.ticks_diff(time.ticks_ms(),t0)
  im=None;gc.collect()
  rc=aiwatch.post_detections(info["camera"],info["token"],items,elapsed,info["queue_wait_ms"])
  hub_total_ms=time.ticks_diff(time.ticks_ms(),hub_t0)
  remote_stage='post detections'
  aiwatch.ui_log("K210",info["camera"],"labels",len(items),"FETCH",fetch_ms,"LOAD",load_ms,"AI",elapsed,"TOTAL",hub_total_ms,"POST",rc)
  return rc==200
 except Exception as e:
  failed_stage=remote_stage
  if failed_stage=='KPU model load' or failed_stage=='YOLO inference':
   aiwatch.free_task()
  aiwatch.ui_log("K210 sample error at",failed_stage,e)
  try:sys.print_exception(e)
  except Exception:pass
  return False
 finally:
  im=None;gc.collect()

def stop_local_sensor():
 global local_sensor_ready
 if local_sensor_module is None:
  local_sensor_ready=False
  return
 try:
  local_sensor_module.deinit()
 except Exception as e:
  aiwatch.ui_log("LOCAL sensor deinit error",e)
 local_sensor_ready=False
 gc.collect()

def ensure_local_sensor():
 global local_sensor_module,local_sensor_ready,local_sensor_stage
 if local_sensor_module is None:
  import sensor as sensor_mod
  local_sensor_module=sensor_mod
 sensor_mod=local_sensor_module
 if local_sensor_ready:
  local_sensor_stage='camera resume';sensor_mod.run(1)
  return sensor_mod
 try:
  local_sensor_stage='reset';gc.collect()
  if LOCAL_SENSOR_DUAL_BUFFER:
   try:
    sensor_mod.reset(dual_buff=True)
    aiwatch.ui_log("LOCAL dual-buffer camera enabled")
   except Exception as dual_error:
    aiwatch.ui_log("LOCAL dual-buffer unavailable; fallback",dual_error)
    gc.collect()
    try:sensor_mod.deinit()
    except Exception:pass
    gc.collect();sensor_mod.reset()
  else:
   sensor_mod.reset()
  local_sensor_stage='pixel format';sensor_mod.set_pixformat(sensor_mod.RGB565)
  local_sensor_stage='frame size';sensor_mod.set_framesize(sensor_mod.QVGA)
  # Backlight fix. This scene has a bright light source, and at the GC0328's
  # default AEC luminance target (reg 0xd3 = 0x40) ~28%% of every frame was
  # clipped to pure white, i.e. that data was gone before it ever reached the
  # Pi. MaixPy's set_brightness/set_auto_exposure/set_auto_gain are all no-ops
  # on this sensor (measured: identical histograms), so the AEC target has to
  # be written directly. Measured blown-out pixels: 0x40 -> 27.6%%,
  # 0x30 -> 2.0%%, 0x24 -> 0.0%%. Leave auto whitebal ON; disabling it was worse.
  local_sensor_stage='AEC target'
  try:
   sensor_mod.__write_reg(0xfe,0x00);sensor_mod.__write_reg(0xd3,GC0328_AEC_TARGET)
  except Exception as exc:
   aiwatch.ui_log('LOCAL AEC target write failed',exc)
  local_sensor_stage='camera run';sensor_mod.run(1)
  local_sensor_stage='skip frames';sensor_mod.skip_frames(2)
  local_sensor_ready=True
  aiwatch.ui_log("LOCAL sensor ready GC=%dK SYS=%dK"%(gc.mem_free()//1024,aiwatch.native_heap_free()//1024))
  return sensor_mod
 except Exception:
  # A failed reset can leave partial sensor allocations; always ask the driver
  # to release them before the bounded retry path runs again.
  stop_local_sensor()
  raise

def process_local_camera(post_to_pi=True):
 global local_dets,local_frames,local_sensor_stage,local_last_frame_start,local_measured_fps,local_sensor_ready
 im=None;rc=-1;task=None;sensor_mod=None
 local_t0=time.ticks_ms()
 try:
  cfg=({"enabled":True,"confidence":aiwatch.CONF_THR,"classes":[],"overlay":True}
       if LOCAL_BENCHMARK_ONLY else aiwatch.local_k210_settings())
  k210_enabled=bool(cfg.get("enabled",True))
  confidence=float(cfg.get("confidence",aiwatch.CONF_THR))
  classes=cfg.get("classes") or []
  overlay=bool(cfg.get("overlay",True))
  sensor_mod=ensure_local_sensor()
  load_ms=0
  if k210_enabled:
   local_sensor_stage='KPU model load';was_loaded=aiwatch._task is not None
   if not was_loaded:gc.collect()
   load_t0=time.ticks_ms();task=aiwatch._load_task()
   load_ms=time.ticks_diff(time.ticks_ms(),load_t0)
   if not was_loaded:
    aiwatch.ui_log("LOCAL KPU ready GC=%dK SYS=%dK"%(gc.mem_free()//1024,aiwatch.native_heap_free()//1024))
  for i in range(LOCAL_BATCH):
   local_sensor_stage='snapshot %d'%i
   frame_started=time.ticks_ms()
   if local_last_frame_start is not None:
    interval=max(1,time.ticks_diff(frame_started,local_last_frame_start))
    local_measured_fps=1000.0/interval
   local_last_frame_start=frame_started
   capture_t0=time.ticks_ms()
   im=sensor_mod.snapshot()
   capture_ms=time.ticks_diff(time.ticks_ms(),capture_t0)
   local_frames+=1
   inference_ms=0;items=[]
   if k210_enabled:
    if aiwatch._task is None:
     local_sensor_stage='KPU model load %d'%i
     task=aiwatch._load_task()
    local_sensor_stage='YOLO inference %d'%i
    t0=time.ticks_ms()
    items=aiwatch._dets(aiwatch.kpu.run_yolo2(task,im))
    inference_ms=time.ticks_diff(time.ticks_ms(),t0)
    items=[d for d in items if float(d.get('conf',0))>=confidence and
           (not classes or d.get('label') in classes)]
   local_dets=items
  fps=local_measured_fps
  show_items=items if overlay else []
  status=("LOCAL #%d | K210 %dms | %.1f fps"%(local_frames,inference_ms,fps)
          if k210_enabled else "LOCAL #%d | K210 OFF | %.1f fps"%(local_frames,fps))
  jpeg_bytes=0;jpeg_ms=0;post_ms=0
  # LCD preview is deliberately NOT done here. aiwatch.ui_show() draws the
  # status text and boxes INTO the frame buffer, and the JPEG below is
  # encoded from that same buffer, so previewing first burned the debug
  # overlay into the footage sent to the Pi. Preview happens after encode.
  lcd_ms=0
  if post_to_pi or LOCAL_BENCHMARK_ENCODE_ONLY or LOCAL_BENCHMARK_RAW_ONLY:
   # Exercise JPEG compression with resident KPU model in encode-only mode.
   # Production streaming frees it only when this experiment is disabled.
   if post_to_pi and not LOCAL_BENCHMARK_ENCODE_ONLY and not LOCAL_BENCHMARK_RAW_ONLY and aiwatch._task is not None:
    aiwatch.free_task();task=None;gc.collect()
   if LOCAL_BENCHMARK_RAW_ONLY:
    local_sensor_stage="Raw frame copy %d"%i
    raw_t0=time.ticks_ms()
    try:raw_data=im.to_bytes(False)
    except TypeError:raw_data=im.to_bytes()
    jpeg_bytes=len(raw_data)
    jpeg_ms=time.ticks_diff(time.ticks_ms(),raw_t0)
   else:
    local_sensor_stage="JPEG encode %d"%i
    jpeg_t0=time.ticks_ms()
    quality=LOCAL_JPEG_QUALITY
    im.save(SENSOR_JPEG,quality=quality)
    jpeg_bytes=os.stat(SENSOR_JPEG)[6]
    while jpeg_bytes>MAX_JPEG and quality>LOCAL_MIN_JPEG_QUALITY:
     quality=max(LOCAL_MIN_JPEG_QUALITY,quality-5)
     im.save(SENSOR_JPEG,quality=quality)
     jpeg_bytes=os.stat(SENSOR_JPEG)[6]
    jpeg_ms=time.ticks_diff(time.ticks_ms(),jpeg_t0)
  local_sensor_stage="LCD preview %d"%i
  lcd_t0=time.ticks_ms()
  aiwatch.ui_show(im,show_items,status)
  lcd_ms=time.ticks_diff(time.ticks_ms(),lcd_t0)
  if not post_to_pi:
   rc=0
  elif LOCAL_BENCHMARK_RAW_ONLY:
   local_sensor_stage="Pi raw frame send %d"%i
   post_t0=time.ticks_ms()
   rc=post_local_rgb565(raw_data,items,local_frames,inference_ms,k210_enabled)
   post_ms=time.ticks_diff(time.ticks_ms(),post_t0)
   raw_data=None
  elif jpeg_bytes>MAX_JPEG:
   rc=-2
   aiwatch.ui_log("LOCAL JPEG too large",jpeg_bytes)
  else:
   local_sensor_stage="Pi frame send %d"%i
   post_t0=time.ticks_ms()
   rc=post_local_jpeg(SENSOR_JPEG,items,local_frames,inference_ms,k210_enabled)
   post_ms=time.ticks_diff(time.ticks_ms(),post_t0)
  if local_frames%8==0:
    total_ms=time.ticks_diff(time.ticks_ms(),local_t0)
    aiwatch.ui_log("LOCAL seq",local_frames,"CAP",capture_ms,"LOAD",load_ms,"AI",inference_ms,"JPEG",jpeg_ms,"LCD",lcd_ms,"NET",post_ms,"TOTAL",total_ms,"B",jpeg_bytes,"POST",rc,
                   "GC",gc.mem_free()//1024,"SYS",aiwatch.native_heap_free()//1024)
  im=None;gc.collect()
  return rc
 finally:
  im=None

  gc.collect()

def service_local_camera(post_to_pi=True):
 global local_sensor_unavailable,local_sensor_retry_at,LOCAL_BENCHMARK_ENCODE_ONLY,LOCAL_BENCHMARK_RAW_ONLY
 now=time.ticks_ms()
 if local_sensor_unavailable and time.ticks_diff(now,local_sensor_retry_at)<LOCAL_SENSOR_RETRY_MS:
  return -3
 try:
  rc=process_local_camera(post_to_pi=post_to_pi)
  local_sensor_unavailable=False
  return rc
 except Exception as e:
  failed_stage=local_sensor_stage
  local_sensor_retry_at=time.ticks_ms()
  local_sensor_unavailable=True
  if failed_stage.startswith('JPEG encode') and LOCAL_BENCHMARK_ENCODE_ONLY:
   LOCAL_BENCHMARK_ENCODE_ONLY=False
   aiwatch.ui_log("JPEG trial stopped after allocation failure; YOLO remains resident")
  if failed_stage.startswith('Raw frame copy') and LOCAL_BENCHMARK_RAW_ONLY:
   LOCAL_BENCHMARK_RAW_ONLY=False
   aiwatch.ui_log("Raw-copy trial stopped after allocation failure; YOLO remains resident")
  if failed_stage in ('reset','pixel format','frame size','camera run','skip frames','camera resume') or failed_stage.startswith('snapshot'):
   stop_local_sensor()
  if failed_stage=='KPU model load' or failed_stage.startswith('YOLO inference'):
   aiwatch.free_task()
  aiwatch.ui_log("LOCAL failure at",failed_stage,e)
  try:sys.print_exception(e)
  except Exception:pass
  aiwatch.ui_terminal("GC0328 CAMERA ERROR")
  return -1
try:
 aiwatch.ramdisk.mount(num_blocks=224)  # 224*512 = 114688 raw, ~96KB usable.
                                       # 96 blocks gave only 31744 usable bytes and
                                       # silently TRUNCATED every VGA JPEG to exactly
                                       # that size (bottom ~40%% of each frame lost).
 RAMDISK_READY=True
except Exception as e:
 aiwatch.ui_log("RAM disk unavailable",e)
 aiwatch.ui_terminal("RAM DISK ERROR")
aiwatch.ui_init()
aiwatch.ui_log("MaixDuino boot GC=%dK SYS=%dK"%(gc.mem_free()//1024,aiwatch.native_heap_free()//1024))
aiwatch.ui_terminal("MAIX K210 BOOT")
cycles=0
while True:
 try:
  if LOCAL_BENCHMARK_ONLY:
   local_rc=service_local_camera(post_to_pi=False)
   cycles+=1
   if cycles%8==0:
    aiwatch.ui_log("BENCH cycles=%d local=%s ENC=%s RAW=%s GC=%dK SYS=%dK"%(cycles,local_rc,LOCAL_BENCHMARK_ENCODE_ONLY,LOCAL_BENCHMARK_RAW_ONLY,gc.mem_free()//1024,aiwatch.native_heap_free()//1024))
   continue
  ip=aiwatch.wifi_up(timeout=8)
  if ip is None:
   aiwatch.ui_log("Wi-Fi unavailable; retrying")
   aiwatch.ui_terminal("WIFI OFFLINE")
   local_rc=service_local_camera(post_to_pi=False)
   cycles+=1
   if cycles%20==0:
    aiwatch.ui_log("HEALTH offline cycles=%d local=%s GC=%dK SYS=%dK"%(cycles,local_rc,gc.mem_free()//1024,aiwatch.native_heap_free()//1024))
   gc.collect();time.sleep(0.25);continue
  local_rc=service_local_camera()
  cycles+=1
  now=time.ticks_ms()
  remote_due=(not LOCAL_SKIP_REMOTE_K210 and
              (local_rc<0 or last_remote_poll_at is None or
               time.ticks_diff(now,last_remote_poll_at)>=REMOTE_POLL_INTERVAL_MS))
  if remote_due:
   pi_posted=process_hub_camera()
   last_remote_poll_at=time.ticks_ms()
  else:
   pi_posted=False
  if cycles%20==0:
   aiwatch.ui_log("HEALTH cycles=%d K210=%s local=%s GC=%dK SYS=%dK"%(cycles,pi_posted,local_rc,gc.mem_free()//1024,aiwatch.native_heap_free()//1024))
  gc.collect()
  if not pi_posted and local_rc not in (200,202):time.sleep(0.25)
 except KeyboardInterrupt:
  aiwatch.free_task();aiwatch.ui_log("surveillance stopped at console");aiwatch.ui_terminal("STOPPED AT CONSOLE");break
 except Exception as e:
  aiwatch.free_task();gc.collect();aiwatch.ui_log("surveillance error:",e);aiwatch.ui_terminal("SURVEILLANCE ERROR");time.sleep(5)
