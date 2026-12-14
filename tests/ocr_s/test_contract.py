import hashlib
import json
from pathlib import Path
import unittest

import numpy as np

from vce_core.ocr_s import MODEL, decisions, probabilities


class OCRSContract(unittest.TestCase):
    def test_exact_frozen_dispatch(self):
        raw = MODEL.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "e22be64ee4fffa7f520063d73814f853557dc43e742c91263edc875559e6c9aa")
        model = json.loads(raw)
        fixtures = json.loads(Path(__file__).with_name("fixtures.json").read_bytes())
        scores = probabilities([r["features"] for r in fixtures], model)
        np.testing.assert_allclose(scores, [r["expected_score"] for r in fixtures], atol=1e-12, rtol=0)
        actions = decisions(scores, fixtures, model["default_threshold"], None)
        self.assertEqual([r["send_to_vlm"] for r in actions], [r["expected_dispatch"] for r in fixtures])

    def test_bad_dimensions_fail(self):
        with self.assertRaises(ValueError):
            probabilities([[1, 2]], json.loads(MODEL.read_bytes()))


if __name__ == "__main__":
    unittest.main()
