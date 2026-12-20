"""Download model weights at image build time. Every step is optional; prints one status line per model."""
import os, sys, traceback, urllib.request

ROOT = os.environ.get("WOWBENCH_MODELS", "/opt/models")
STATUS = "/opt/wowbench/optional_status.txt"

def note(line):
    print(line, flush=True)
    with open(STATUS, "a") as f:
        f.write(line + "\n")

def step(name, fn):
    try:
        fn()
        note(f"model {name}: baked")
    except Exception:
        traceback.print_exc()
        note(f"model {name}: NOT available")

def whisper(size):
    def f():
        from faster_whisper import WhisperModel
        d = os.path.join(ROOT, "whisper")
        WhisperModel(size, device="cpu", compute_type="int8", download_root=d)
    return f

def easyocr_models():
    import easyocr
    easyocr.Reader(["ch_sim", "en"], gpu=False, verbose=False)

def yolo():
    from ultralytics import YOLO
    d = os.path.join(ROOT, "yolo"); os.makedirs(d, exist_ok=True)
    os.chdir(d)
    for w in ("yolo11n.pt", "yolo11s.pt", "yolo11n-pose.pt", "yolo11n-seg.pt"):
        YOLO(w)

def mediapipe_tasks():
    d = os.path.join(ROOT, "mediapipe"); os.makedirs(d, exist_ok=True)
    base = "https://storage.googleapis.com/mediapipe-models/"
    for rel in ("pose_landmarker/pose_landmarker_full/float16/latest/pose_landmarker_full.task",
                "hand_landmarker/hand_landmarker/float16/latest/hand_landmarker.task",
                "face_landmarker/face_landmarker/float16/latest/face_landmarker.task",
                "object_detector/efficientdet_lite0/float16/latest/efficientdet_lite0.tflite"):
        urllib.request.urlretrieve(base + rel, os.path.join(d, os.path.basename(rel)))

step("faster-whisper small (multilingual)", whisper("small"))
step("faster-whisper base (multilingual)", whisper("base"))
step("easyocr ch_sim+en", easyocr_models)
step("ultralytics yolo11 n/s/pose/seg", yolo)
step("mediapipe task files", mediapipe_tasks)
