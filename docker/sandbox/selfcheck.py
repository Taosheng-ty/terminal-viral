"""Build-time self check: every baked model must load and run without network."""
import numpy as np, soundfile as sf, cv2, av
print("av", av.__version__)
sr=16000
sf.write('/tmp/a.wav', (0.1*np.sin(2*np.pi*440*np.arange(sr*2)/sr)).astype('float32'), sr)
from faster_whisper import WhisperModel
m=WhisperModel('base',device='cpu',compute_type='int8',download_root='/opt/models/whisper')
segs,info=m.transcribe('/tmp/a.wav'); print('whisper ok', info.language, len(list(segs)))
import easyocr
img=np.full((80,300,3),255,np.uint8); cv2.putText(img,'HELLO 42',(10,55),cv2.FONT_HERSHEY_SIMPLEX,1.5,(0,0,0),3); cv2.imwrite('/tmp/t.png',img)
r=easyocr.Reader(['ch_sim','en'],gpu=False,verbose=False); print("easyocr", r.readtext('/tmp/t.png',detail=0))
from ultralytics import YOLO
print("yolo", len(YOLO('/opt/models/yolo/yolo11n.pt')(img,verbose=False)))
import pytesseract; print("tess", pytesseract.image_to_string('/tmp/t.png').strip())
import mediapipe as mp
from mediapipe.tasks import python as mpp
from mediapipe.tasks.python import vision
det = vision.PoseLandmarker.create_from_options(vision.PoseLandmarkerOptions(base_options=mpp.BaseOptions(model_asset_path='/opt/models/mediapipe/pose_landmarker_full.task')))
print("mediapipe ok"); det.close()
import librosa; y,s=librosa.load('/tmp/a.wav',sr=None); print("librosa", s, float(librosa.yin(y,fmin=100,fmax=1000,sr=s).mean()))
import decord, moviepy; print("decord/moviepy ok")
