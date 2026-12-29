"""OpenCV Darknet adapter for the trained YOLOv4-tiny cfg/weights pair."""
from pathlib import Path
from types import SimpleNamespace
import cv2
import numpy as np


class TensorView:
    """Minimal array interface shared with the existing detector result consumer."""
    def __init__(self, values):self.values=np.asarray(values)
    def cpu(self):return self
    def tolist(self):return self.values.tolist()
    def max(self):return TensorView(self.values.max())
    def item(self):return self.values.item()


class DetectionBoxes:
    def __init__(self, boxes, scores):
        self.xyxy=TensorView(np.asarray(boxes,dtype=float).reshape(-1,4))
        self.conf=TensorView(np.asarray(scores,dtype=float))
    def __len__(self):return len(self.conf.values)


class DarknetModel:
    def __init__(self, weights, cfg=None, names=None):
        weights=Path(weights)
        cfg=Path(cfg) if cfg else weights.with_suffix('.cfg')
        names=Path(names) if names else weights.parent/'obj.names'
        if not hasattr(cv2.dnn,'readNetFromDarknet'):
            raise RuntimeError('Darknet needs OpenCV 4.x. Install opencv-python>=4.10,<5 with this Python interpreter.')
        for file in [weights,cfg,names]:
            if not file.is_file():raise ValueError(f'Model file missing: {file}')
        self.names={i:name.strip() for i,name in enumerate(names.read_text(encoding='utf-8-sig').splitlines()) if name.strip()}
        self.net=cv2.dnn.readNetFromDarknet(str(cfg),str(weights))
        self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        self.detector=cv2.dnn_DetectionModel(self.net)
        print(f'Loaded Darknet model: {weights.name} (OpenCV {cv2.__version__}, CPU)')

    def predict(self, image, conf=.5, classes=None, imgsz=416, device='cpu', verbose=False):
        if str(device)!='cpu':raise ValueError('This Darknet adapter uses CPU. Use --device cpu.')
        self.detector.setInputParams(size=(int(imgsz),int(imgsz)),scale=1/255.0,swapRB=True,crop=False)
        ids,scores,boxes=self.detector.detect(image,confThreshold=float(conf),nmsThreshold=.45)
        accepted,saved=[],[]
        for cls,score,box in zip(np.asarray(ids).reshape(-1),np.asarray(scores).reshape(-1),boxes):
            if classes is not None and int(cls) not in classes:continue
            x,y,w,h=[float(v) for v in box]
            x0,y0=max(0,x),max(0,y)
            x1,y1=min(image.shape[1],x+w),min(image.shape[0],y+h)
            if x1<=x0 or y1<=y0:continue
            accepted.append([x0,y0,x1,y1]);saved.append(float(score))
        return [SimpleNamespace(boxes=DetectionBoxes(accepted,saved))]
