"""Generate /opt/TOOLS.md from what is actually installed in the image."""
import importlib.metadata as md, os, shutil, subprocess

def ver(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return (out.stdout or out.stderr).strip().splitlines()[0]
    except Exception:
        return None

print("# Sandbox tools\n")
print("Offline Linux container (Debian bookworm). No network access: `pip install`, `apt`, and model downloads will fail.")
print("Only what is listed here (plus the Python standard library and coreutils) is available.\n")
print("- Input media (read-only): `/work/input/`")
print("- Writable working directory: `/work/scratch/` (also `/tmp`)")
print("- Each bash call is a fresh shell; files persist, shell variables and background processes do not.\n")
print("## Command-line programs\n")
clis = [("python3", ["python3", "--version"]), ("ffmpeg", ["ffmpeg", "-version"]), ("ffprobe", ["ffprobe", "-version"]),
        ("tesseract", ["tesseract", "--version"]), ("sox", ["sox", "--version"]), ("mediainfo", ["mediainfo", "--Version"]),
        ("exiftool", ["exiftool", "-ver"]), ("zbarimg", ["zbarimg", "--version"]), ("convert / identify (ImageMagick)", ["convert", "-version"]),
        ("pdftotext / pdftoppm (poppler)", ["pdftotext", "-v"]), ("gs (ghostscript)", ["gs", "--version"]),
        ("fluidsynth", ["fluidsynth", "--version"]), ("gcc", ["gcc", "--version"]), ("git", ["git", "--version"]), ("jq", ["jq", "--version"])]
for name, cmd in clis:
    if shutil.which(cmd[0]):
        print(f"- `{name}` — {ver(cmd)}")
langs = ver(["tesseract", "--list-langs"])
try:
    l = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True).stdout.split("\n")[1:]
    print(f"\nTesseract languages: {', '.join(x for x in l if x)} (e.g. `tesseract img.png - -l chi_sim+eng`)")
except Exception:
    pass
print("\nSoundFont for MIDI rendering: `/usr/share/sounds/sf2/FluidR3_GM.sf2`" if os.path.exists("/usr/share/sounds/sf2/FluidR3_GM.sf2") else "")
print("\n## Python packages (python 3.12)\n")
groups = {
 "Numerics / data": ["numpy", "scipy", "pandas", "sympy", "networkx", "numba", "scikit-learn"],
 "Images / video": ["opencv-contrib-python-headless", "scikit-image", "pillow", "matplotlib", "seaborn", "imageio", "imageio-ffmpeg", "moviepy", "av", "decord", "ffmpeg-python", "scenedetect", "mediapipe", "ultralytics", "filterpy", "lap", "shapely"],
 "Audio / music": ["librosa", "soundfile", "pydub", "audioread", "resampy", "pyloudnorm", "noisereduce", "faster-whisper", "mido", "pretty_midi", "music21", "torchaudio"],
 "OCR / codes / documents": ["pytesseract", "easyocr", "pyzbar", "qrcode", "pymupdf", "pdfplumber", "pypdf", "python-docx", "openpyxl"],
 "Deep learning (CPU only)": ["torch", "torchvision"],
 "Other": ["python-chess", "trimesh", "tqdm", "requests", "pyyaml", "ipython"],
}
for g, pkgs in groups.items():
    items = []
    for p in pkgs:
        try:
            items.append(f"{p} {md.version(p)}")
        except md.PackageNotFoundError:
            pass
    print(f"- **{g}**: " + ", ".join(items))
print("\nImport names that differ from package names: `cv2` (opencv), `skimage`, `sklearn`, `PIL`, `fitz` (pymupdf), `chess`, `docx`, `yaml`.")
print("NOT installed (do not try): openai-whisper (`import whisper`; use `faster_whisper`), speech_recognition, pocketsphinx, "
      "tesserocr (use pytesseract), transformers, paddleocr, nltk, rapidfuzz, pdf2image (use pymupdf).")
print("\n## Pre-downloaded model weights (usable offline)\n")
R = "/opt/models"
def has(p): return os.path.exists(os.path.join(R, p))
if has("whisper"):
    sizes = sorted({d.split("faster-whisper-")[-1] for d in os.listdir(os.path.join(R, "whisper")) if "faster-whisper-" in d})
    print(f"- Speech recognition: faster-whisper, sizes {sizes}. "
          "`from faster_whisper import WhisperModel; m = WhisperModel('small', device='cpu', compute_type='int8', download_root='/opt/models/whisper'); segs, info = m.transcribe('a.wav', word_timestamps=True)`")
if has("easyocr"):
    print("- EasyOCR (Simplified Chinese + English): `import easyocr; r = easyocr.Reader(['ch_sim','en'], gpu=False); r.readtext('img.png')`")
if has("yolo"):
    print(f"- Ultralytics YOLO weights in `/opt/models/yolo/`: {sorted(f for f in os.listdir(os.path.join(R,'yolo')) if f.endswith('.pt'))}. `from ultralytics import YOLO; YOLO('/opt/models/yolo/yolo11n.pt')(frame)`")
if has("mediapipe") and os.listdir(os.path.join(R, "mediapipe")):
    print(f"- MediaPipe task files in `/opt/models/mediapipe/`: {sorted(os.listdir(os.path.join(R,'mediapipe')))}")
print("- Tesseract OCR data (see languages above). OpenCV built-ins (Haar cascades in `cv2.data.haarcascades`, ArUco, QR detector, optical flow, trackers).")
print("\nNo other pretrained weights are available; torchvision/torch hub downloads will fail (no network).")
print("\n## Build status of optional components\n")
try:
    print("```\n" + open("/opt/wowbench/optional_status.txt").read().strip() + "\n```")
except Exception:
    pass
