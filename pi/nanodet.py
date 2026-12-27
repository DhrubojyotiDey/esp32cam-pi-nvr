# OpenCV Zoo NanoDet post-processing, Apache-2.0.
# Model: NanoDet-Plus-1.5x 416, trained on COCO 2017.
import cv2
import numpy as np

CLASSES = (
 "person","bicycle","car","motorcycle","airplane","bus","train","truck","boat","traffic light",
 "fire hydrant","stop sign","parking meter","bench","bird","cat","dog","horse","sheep","cow",
 "elephant","bear","zebra","giraffe","backpack","umbrella","handbag","tie","suitcase","frisbee",
 "skis","snowboard","sports ball","kite","baseball bat","baseball glove","skateboard","surfboard",
 "tennis racket","bottle","wine glass","cup","fork","knife","spoon","bowl","banana","apple",
 "sandwich","orange","broccoli","carrot","hot dog","pizza","donut","cake","chair","couch",
 "potted plant","bed","dining table","toilet","tv","laptop","mouse","remote","keyboard",
 "cell phone","microwave","oven","toaster","sink","refrigerator","book","clock","vase",
 "scissors","teddy bear","hair drier","toothbrush")

class NanoDet:
 def __init__(self,path,confidence=0.35,nms=0.6):
  self.strides=(8,16,32,64);self.shape=(416,416);self.reg_max=7
  self.confidence=confidence;self.nms=nms;self.project=np.arange(8,dtype=np.float32)
  self.mean=np.array([103.53,116.28,123.675],np.float32).reshape(1,1,3)
  self.std=np.array([57.375,57.12,58.395],np.float32).reshape(1,1,3)
  self.net=cv2.dnn.readNet(str(path))
  self.anchors=[]
  for stride in self.strides:
   h=w=416//stride
   x,y=np.meshgrid(np.arange(w)*stride,np.arange(h)*stride)
   self.anchors.append(np.column_stack((x.reshape(-1)+.5*(stride-1),y.reshape(-1)+.5*(stride-1))))
 def infer(self,img):
  x=img.astype(np.float32);x=(x-self.mean)/self.std
  self.net.setInput(cv2.dnn.blobFromImage(x))
  return self.post(self.net.forward(self.net.getUnconnectedOutLayersNames()))
 def post(self,preds):
  boxes=[];scores=[]
  for stride,cs,bp,anchors in zip(self.strides,preds[::2],preds[1::2],self.anchors):
   if cs.ndim==3:cs=cs.squeeze(0)
   if bp.ndim==3:bp=bp.squeeze(0)
   z=np.exp(bp.reshape(-1,8));dist=(z/z.sum(axis=1,keepdims=True))@self.project
   dist=dist.reshape(-1,4)*stride
   if len(cs)>1000:
    top=np.argsort(cs.max(axis=1))[::-1][:1000];anchors=anchors[top];dist=dist[top];cs=cs[top]
   box=np.column_stack((anchors[:,0]-dist[:,0],anchors[:,1]-dist[:,1],anchors[:,0]+dist[:,2],anchors[:,1]+dist[:,3]))
   box[:,[0,2]]=np.clip(box[:,[0,2]],0,416);box[:,[1,3]]=np.clip(box[:,[1,3]],0,416)
   boxes.append(box);scores.append(cs)
  boxes=np.concatenate(boxes);scores=np.concatenate(scores);ids=np.argmax(scores,axis=1);conf=np.max(scores,axis=1)
  wh=boxes.copy();wh[:,2:4]-=wh[:,0:2]
  ix=cv2.dnn.NMSBoxes(wh.tolist(),conf.tolist(),self.confidence,self.nms)
  if len(ix)==0:return np.empty((0,6),dtype=np.float32)
  ix=np.asarray(ix).reshape(-1)
  return np.column_stack((boxes[ix],conf[ix],ids[ix]))

def letterbox(img):
 h,w=img.shape[:2];scale=min(416.0/w,416.0/h);nw,nh=int(round(w*scale)),int(round(h*scale))
 small=cv2.resize(img,(nw,nh),interpolation=cv2.INTER_AREA)
 left=(416-nw)//2;top=(416-nh)//2
 out=np.zeros((416,416,3),dtype=np.uint8);out[top:top+nh,left:left+nw]=small
 return out,(w,h,scale,left,top)

def detect(model,bgr,confidence=0.35,classes=None):
 rgb=cv2.cvtColor(bgr,cv2.COLOR_BGR2RGB);sample,meta=letterbox(rgb)
 pred=model.infer(sample);w,h,scale,left,top=meta;allow=set(classes or []);out=[]
 for x1,y1,x2,y2,score,cid in pred:
  cid=int(cid);label=CLASSES[cid]
  if float(score)<confidence or (allow and label not in allow):continue
  x=max(0,int((x1-left)/scale));y=max(0,int((y1-top)/scale))
  r=min(w,int((x2-left)/scale));b=min(h,int((y2-top)/scale))
  if r>x and b>y:out.append({"label":label,"conf":float(score),"x":x,"y":y,"w":r-x,"h":b-y})
 return out
