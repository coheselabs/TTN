#!/usr/bin/env python3
"""Issue #362: live stacking must keep frames whose field has rotated."""

from __future__ import annotations

import math
import unittest

import numpy as np

from src.stacking import LiveStacker

H, W = 1080, 1920


def _stars(seed: int, n: int = 120):
    rng = np.random.default_rng(seed)
    xy = rng.uniform((-100, -100), (W + 100, H + 100), size=(n, 2))
    return xy, rng.uniform(300, 5000, size=n)


def _frame(xy, flux, angle_deg=0.0, shift=(0.0, 0.0), noise_seed=0):
    """Render the star field rotated about the image centre, then shifted."""
    centre = np.array([(W - 1) / 2, (H - 1) / 2])
    a = math.radians(angle_deg)
    rot = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
    moved = (xy - centre) @ rot.T + centre + shift
    img = np.random.default_rng(noise_seed).normal(100.0, 5.0, (H, W))
    yy, xx = np.mgrid[-6:7, -6:7]
    for (x, y), f in zip(moved, flux):
        ix, iy = int(round(x)), int(round(y))
        if 6 <= ix < W - 6 and 6 <= iy < H - 6:
            r2 = (xx + ix - x) ** 2 + (yy + iy - y) ** 2
            img[iy - 6:iy + 7, ix - 6:ix + 7] += f * np.exp(-r2 / (2 * 1.7 ** 2))
    return img.astype(np.float32), moved


class StackRotationTest(unittest.TestCase):
    def test_rotated_and_drifted_frames_are_kept_and_registered(self):
        xy, flux = _stars(1)
        st = LiveStacker()
        ref, ref_xy = _frame(xy, flux)
        self.assertTrue(st.add_frame(ref)["accepted"])
        for i, angle in enumerate((0.75, -1.5, 3.0, 12.0), start=1):
            img, _ = _frame(xy, flux, angle, shift=(7.3 * i, -4.6 * i), noise_seed=i)
            info = st.add_frame(img)
            self.assertTrue(info["accepted"], info["reason"])
            self.assertAlmostEqual(info["rotation_deg"], -angle, delta=0.05)
            # The drift is undone in the reference's (un-rotated) axes.
            a = math.radians(-angle)
            sx, sy = 7.3 * i, -4.6 * i
            self.assertAlmostEqual(
                info["offset"][0], -(math.cos(a) * sx - math.sin(a) * sy), delta=0.5)
            self.assertAlmostEqual(
                info["offset"][1], -(math.sin(a) * sx + math.cos(a) * sy), delta=0.5)

        # Stars near the middle stay sharp in the coadd, where all frames overlap.
        out = st.stacked_image()
        checked = 0
        for (x, y), f in zip(ref_xy, flux):
            if 500 < x < W - 500 and 300 < y < H - 300 and f > 1500:
                ix, iy = int(round(x)), int(round(y))
                self.assertGreater(out[iy, ix] - 100, 0.6 * (ref[iy, ix] - 100))
                checked += 1
        self.assertGreater(checked, 3)

    def test_unrelated_field_is_rejected_with_counts(self):
        st = LiveStacker()
        self.assertTrue(st.add_frame(_frame(*_stars(1))[0])["accepted"])
        for seed in (2, 3, 4):
            info = st.add_frame(_frame(*_stars(seed), noise_seed=seed)[0])
            self.assertFalse(info["accepted"], info)
            self.assertIn("too few matching stars", info["reason"])
            self.assertIn("detected", info["reason"])
        self.assertEqual(st.frames_stacked, 1)


if __name__ == "__main__":
    unittest.main()
