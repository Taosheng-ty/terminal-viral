"""Episode trajectory log: one JSON object per line; images are saved beside it as files."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._\-]+", "_", str(s)).strip("._") or "x"


class Trajectory:
    def __init__(self, run_dir: Path, model_key: str, instance_id: str):
        d = Path(run_dir) / "trajectories" / safe_name(model_key)
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / f"{safe_name(instance_id)}.jsonl"
        self.image_dir = d / f"{safe_name(instance_id)}_images"
        self.t0 = time.time()
        self._n_img = 0
        self._fh = open(self.path, "w", encoding="utf-8")

    def log(self, type_: str, **fields) -> None:
        rec = {"type": type_, "t": round(time.time() - self.t0, 3), **fields}
        try:
            self._fh.write(json.dumps(rec, ensure_ascii=False, default=_default) + "\n")
            self._fh.flush()
        except Exception:
            pass

    def save_image(self, data: bytes, fmt: str, step: int) -> str:
        self.image_dir.mkdir(parents=True, exist_ok=True)
        self._n_img += 1
        name = f"step{step:03d}_{self._n_img:03d}.{'jpg' if fmt == 'jpeg' else fmt}"
        (self.image_dir / name).write_bytes(data)
        return f"{self.image_dir.name}/{name}"

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


def _default(o):
    if isinstance(o, (bytes, bytearray)):
        return f"<{len(o)} bytes>"
    if isinstance(o, Path):
        return str(o)
    return repr(o)
