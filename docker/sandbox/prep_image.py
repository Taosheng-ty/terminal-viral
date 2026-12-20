"""Harness helper (not for the model): re-encode an image for view_image.
usage: prep_image.py <path> <max_side> <max_bytes>   -> writes PNG or JPEG bytes to stdout.
Errors go to stderr with exit code 2."""
import io, sys

def main():
    path, max_side, max_bytes = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 400_000_000
    try:
        im = Image.open(path)
        im.seek(0)
        im = ImageOps.exif_transpose(im)
    except Exception as e:
        try:  # fall back to OpenCV for formats Pillow cannot read
            import cv2
            arr = cv2.imread(path, cv2.IMREAD_COLOR)
            if arr is None:
                raise RuntimeError("cv2 could not decode")
            im = Image.fromarray(arr[:, :, ::-1])
        except Exception:
            sys.stderr.write(f"cannot open as image: {type(e).__name__}: {e}\n"); sys.exit(2)
    ow, oh = im.size
    if im.mode not in ("RGB", "L"):
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
            im = Image.alpha_composite(bg, im).convert("RGB")
        elif im.mode.startswith("I") or im.mode == "F":
            import numpy as np
            a = np.asarray(im).astype("float64"); lo, hi = float(a.min()), float(a.max())
            a = (a - lo) / (hi - lo) * 255 if hi > lo else a * 0
            im = Image.fromarray(a.astype("uint8"))
        else:
            im = im.convert("RGB")
    if max(im.size) > max_side:
        s = max_side / max(im.size)
        im = im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))), Image.LANCZOS)
    def enc(img, fmt, **kw):
        b = io.BytesIO(); img.save(b, fmt, **kw); return b.getvalue()
    # PNG for small/synthetic images (lossless text and plots); JPEG for photo-like content to keep requests small.
    data = enc(im, "PNG", optimize=False)
    if len(data) > min(max_bytes, 1_500_000):
        for q in (93, 88, 80, 70):
            data = enc(im.convert("RGB"), "JPEG", quality=q)
            if len(data) <= max_bytes:
                break
        while len(data) > max_bytes and max(im.size) > 256:
            im = im.resize((max(1, im.width * 4 // 5), max(1, im.height * 4 // 5)), Image.LANCZOS)
            data = enc(im.convert("RGB"), "JPEG", quality=85)
    sys.stderr.write(f"WBMETA {ow} {oh} {im.width} {im.height}\n")
    sys.stdout.buffer.write(data)

main()
