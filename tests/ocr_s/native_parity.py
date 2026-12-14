"""Compare the live extractor to an exact, completed native benchmark video."""
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
from zipfile import ZipFile

import numpy as np
from PIL import Image

from vce_core import ocr_s

root, exe, *ids = sys.argv[1:]
root = Path(root)
ocr = root / "apple-ocr-full32"
with ZipFile(ocr / "SELECTOR-FEATURES.zip") as z:
    for key in ids:
        with np.load(root / "features-vision" / f"{key}.npz", allow_pickle=False) as data:
            x, meta = data["x"], [json.loads(line) for line in data["meta"]]
        rows = json.loads(z.read(f"{key}.json"))["rows"]
        model = json.loads(ocr_s.MODEL.read_bytes())
        last = gray = None
        actual = []
        with subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as p:
            for i, (record, row) in enumerate(zip(meta, rows, strict=True), 1):
                file = ocr / "stage" / key / f"{key}-{i:04}.png"
                with Image.open(file) as image:
                    rgb = image.convert("RGB")
                assert hashlib.sha256(rgb.tobytes()).hexdigest() == record["pixels"]
                pts = Fraction(record["pts"])
                p.stdin.write((json.dumps(str(file))+"\n").encode())
                result = ocr_s._read_json(p.stdout, threading.Event())
                v, gray = ocr_s._vector(rgb, gray, float(pts-last) if last is not None else None, result)
                actual.append(v)
                last = pts
            p.stdin.close()
        expected = np.concatenate([x, np.array([r["ordinary"] + r["structured"] for r in rows])], axis=1)
        actual = np.array(actual)
        ds = float(np.max(np.abs(actual-expected)))
        score = ocr_s.probabilities(actual, model)
        baseline = ocr_s.probabilities(expected, model)
        score_delta = float(np.max(np.abs(score-baseline)))
        assert ds <= 1e-6 and score_delta <= 1e-6 and list(score>=model["default_threshold"]) == list(baseline>=model["default_threshold"]), (key, ds, score_delta)
        print(key, len(rows), "max feature difference", ds, "max score difference", score_delta)
