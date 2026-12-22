#!/usr/bin/env python3
"""
Live stacking for the The Telescope Net node.

This is the Seestar app's signature feature: as each sub-frame arrives it is
star-aligned to a reference and added to a running accumulator, so the displayed
image grows cleaner (SNR ∝ √N) in real time.

``LiveStacker`` is self-contained and hardware-free — feed it raw image arrays
(nested lists from ALPACA, or ndarrays). Alignment fits a rotation plus a
translation with a RANSAC-style vote over pairs of detected stars, which handles
both the frame-to-frame drift and the field rotation of an unguided alt-az mount.

Typical use::

    st = LiveStacker()
    for frame in frames:
        info = st.add_frame(frame)         # {accepted, frames_stacked, offset, ...}
    avg = st.stacked_image()               # float32 average, ready to save/stretch
    png = st.preview_png_b64()             # stretched 8-bit preview for the UI
"""

import base64
import io
import logging
import math
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


def _to_2d(image_array) -> np.ndarray:
    """Coerce an ALPACA image (nested list / ndarray, mono or colour) to 2-D float32."""
    data = np.asarray(image_array, dtype=np.float32)
    if data.ndim == 3:
        # ALPACA colour responses come as (plane, x, y) or (x, y, plane); collapse
        # to luminance for alignment + stacking by averaging the smallest axis.
        caxis = int(np.argmin(data.shape))
        data = data.mean(axis=caxis)
    if data.ndim != 2:
        raise ValueError(f"Expected a 2-D image, got shape {data.shape}")
    return data


def _detect_stars(data: np.ndarray, fwhm: float, threshold_sigma: float,
                  max_stars: int) -> np.ndarray:
    """Return an (N, 3) array of (x, y, flux) for the brightest detected stars."""
    from photutils.detection import DAOStarFinder
    from astropy.stats import sigma_clipped_stats

    _, median, std = sigma_clipped_stats(data, sigma=3.0)
    if std <= 0:
        return np.empty((0, 3), dtype=np.float32)
    finder = DAOStarFinder(fwhm=fwhm, threshold=threshold_sigma * std, exclude_border=True)
    sources = finder(data - median)
    if sources is None or len(sources) == 0:
        return np.empty((0, 3), dtype=np.float32)

    x_col = "x_centroid" if "x_centroid" in sources.colnames else "xcentroid"
    y_col = "y_centroid" if "y_centroid" in sources.colnames else "ycentroid"
    flux = np.asarray(sources["flux"], dtype=np.float32)
    xs = np.asarray(sources[x_col], dtype=np.float32)
    ys = np.asarray(sources[y_col], dtype=np.float32)
    order = np.argsort(flux)[::-1][:max_stars]
    return np.column_stack([xs[order], ys[order], flux[order]]).astype(np.float32)


# A rotation below this is indistinguishable from pure drift. Above it the fit
# has an extra free parameter, so it takes one more matching star to trust it.
_ROTATION_FREE_DEG = 0.1


def _match(ref: np.ndarray, moved: np.ndarray, tolerance_px: float) -> tuple:
    """Indices (into ``moved``, into ``ref``) of stars within tolerance."""
    d2 = ((moved[:, None, :] - ref[None, :, :]) ** 2).sum(axis=2)
    nearest = d2.argmin(axis=1)
    keep = np.flatnonzero(d2[np.arange(len(moved)), nearest] <= tolerance_px ** 2)
    return keep, nearest[keep]


def _fit_rigid(src: np.ndarray, dst: np.ndarray) -> tuple:
    """Least-squares (angle_rad, translation) mapping ``src`` points onto ``dst``."""
    src_mid, dst_mid = src.mean(axis=0), dst.mean(axis=0)
    a, b = src - src_mid, dst - dst_mid
    angle = math.atan2(float((a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]).sum()),
                       float((a * b).sum()))
    return angle, dst_mid - _rotation(angle) @ src_mid


def _rotation(angle: float) -> np.ndarray:
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, -s], [s, c]])


def estimate_transform(ref: np.ndarray, cur: np.ndarray,
                       tolerance_px: float = 2.0,
                       max_candidates: int = 40,
                       min_baseline_px: float = 50.0) -> Optional[tuple]:
    """
    Estimate the rotation + translation that maps ``cur`` stars onto ``ref``.

    Each pair of bright current stars matched to an equally separated pair of
    reference stars proposes a transform; the one most stars agree with wins and
    is then refined by least squares. Returns (angle_rad, (tx, ty), n_inliers)
    with ``ref = R(angle) @ cur + t``, or None if nothing can be proposed.
    """
    r = np.asarray(ref[:max_candidates, :2], dtype=np.float64)
    c = np.asarray(cur[:max_candidates, :2], dtype=np.float64)
    if len(r) < 2 or len(c) < 2:
        return None

    ri, rj = np.triu_indices(len(r), 1)
    ci, cj = np.triu_indices(len(c), 1)
    # Either end of a reference pair may correspond to the first current star.
    ri, rj = np.concatenate([ri, rj]), np.concatenate([rj, ri])
    r_vec, c_vec = r[rj] - r[ri], c[cj] - c[ci]
    r_len = np.hypot(r_vec[:, 0], r_vec[:, 1])
    c_len = np.hypot(c_vec[:, 0], c_vec[:, 1])
    order = np.argsort(r_len)
    lo = np.searchsorted(r_len[order], c_len - 2 * tolerance_px, side="left")
    hi = np.searchsorted(r_len[order], c_len + 2 * tolerance_px, side="right")
    counts = np.where(c_len >= min_baseline_px, hi - lo, 0)
    if not counts.sum():
        return None
    c_pair = np.repeat(np.arange(len(c_len)), counts)
    r_pair = order[np.concatenate([np.arange(a, b) for a, b, n in
                                   zip(lo, hi, counts) if n])]

    angle = (np.arctan2(r_vec[r_pair, 1], r_vec[r_pair, 0])
             - np.arctan2(c_vec[c_pair, 1], c_vec[c_pair, 0]))
    cos, sin = np.cos(angle), np.sin(angle)
    # Anchor on the pair midpoints, which halves the centroid noise.
    c_mid = (c[ci] + c[cj])[c_pair] / 2
    r_mid = (r[ri[r_pair]] + r[rj[r_pair]]) / 2
    tx = r_mid[:, 0] - (cos * c_mid[:, 0] - sin * c_mid[:, 1])
    ty = r_mid[:, 1] - (sin * c_mid[:, 0] + cos * c_mid[:, 1])

    scores = np.empty(len(angle), dtype=np.int64)
    for k in range(0, len(angle), 1024):
        part = slice(k, k + 1024)
        x = (np.outer(cos[part], c[:, 0]) - np.outer(sin[part], c[:, 1])
             + tx[part, None])
        y = (np.outer(sin[part], c[:, 0]) + np.outer(cos[part], c[:, 1])
             + ty[part, None])
        d2 = (x[:, :, None] - r[:, 0]) ** 2 + (y[:, :, None] - r[:, 1]) ** 2
        scores[part] = (d2.min(axis=2) <= tolerance_px ** 2).sum(axis=1)

    best = int(scores.argmax())
    theta, shift = float(angle[best]), np.array([tx[best], ty[best]])
    for _ in range(2):
        cur_idx, ref_idx = _match(r, c @ _rotation(theta).T + shift, tolerance_px)
        if len(cur_idx) < 2:
            break
        theta, shift = _fit_rigid(c[cur_idx], r[ref_idx])
    n_in = len(_match(r, c @ _rotation(theta).T + shift, tolerance_px)[0])
    theta = math.atan2(math.sin(theta), math.cos(theta))
    return theta, (float(shift[0]), float(shift[1])), n_in


def _align(data: np.ndarray, angle: float, shift: tuple) -> np.ndarray:
    """Resample ``data`` into the reference frame (``ref = R @ cur + shift``)."""
    from scipy.ndimage import affine_transform
    # ndimage wants the output→input map in (row, col) = (y, x) ordering.
    c, s = math.cos(angle), math.sin(angle)
    matrix = np.array([[c, -s], [s, c]])
    offset = -matrix @ np.array([shift[1], shift[0]])
    return affine_transform(data, matrix, offset=offset, order=1,
                            mode="constant", cval=0.0)


class LiveStacker:
    def __init__(
        self,
        detection_fwhm: float = 4.0,
        detection_threshold: float = 5.0,
        max_stars: int = 60,
        match_tolerance_px: float = 2.0,
        min_inliers: int = 4,
        max_offset_px: float = 300.0,
    ):
        self.detection_fwhm = detection_fwhm
        self.detection_threshold = detection_threshold
        self.max_stars = max_stars
        self.match_tolerance_px = match_tolerance_px
        self.min_inliers = min_inliers
        self.max_offset_px = max_offset_px

        self._ref_stars: Optional[np.ndarray] = None
        self._accum: Optional[np.ndarray] = None   # float64 running sum (aligned)
        self.frames_stacked = 0
        self.frames_total = 0
        self.frames_rejected = 0
        self.last_offset = (0.0, 0.0)
        self.last_rotation_deg = 0.0
        self.last_inliers = 0
        # (start, exposure_s) of every stacked frame, unix seconds; None for a
        # frame whose caller did not say.
        self._frame_times: list = []

    def reset(self) -> None:
        self._ref_stars = None
        self._accum = None
        self.frames_stacked = 0
        self.frames_total = 0
        self.frames_rejected = 0
        self.last_offset = (0.0, 0.0)
        self.last_rotation_deg = 0.0
        self.last_inliers = 0
        self._frame_times = []

    def add_frame(self, image_array, started_at: Optional[float] = None,
                  exposure_s: Optional[float] = None) -> dict:
        """
        Align ``image_array`` to the reference and add it to the stack.

        Returns a status dict: {accepted, reason, frames_stacked, frames_total,
        offset, rotation_deg, inliers, snr_gain}. ``offset`` is how far the
        image centre moved. ``started_at`` (unix seconds) and ``exposure_s``
        time the frame; only frames that make it into the stack count.
        """
        info = self._add_frame(image_array)
        if info["accepted"]:
            self._frame_times.append(
                (float(started_at), float(exposure_s))
                if started_at is not None and exposure_s else None)
        return info

    def timing_cards(self) -> dict:
        """FITS time cards for the stack, or {} unless every frame was timed.

        DATE-AVG is the mean of the stacked frames' own mid-points. Half the
        summed exposure is not: readout, alignment failures and waits sit
        between the frames (issue #366).
        """
        times = self._frame_times
        if not times or any(t is None for t in times):
            return {}
        from datetime import datetime, timezone

        def iso(t: float) -> str:
            return datetime.fromtimestamp(t, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f")[:-3]

        return {
            "DATE-OBS": iso(min(start for start, _ in times)),
            "DATE-AVG": iso(sum(start + exp / 2 for start, exp in times) / len(times)),
            "DATE-END": iso(max(start + exp for start, exp in times)),
            "EXPTIME": round(sum(exp for _, exp in times), 3),
            "SUBEXP": round(times[0][1], 3),
        }

    def _add_frame(self, image_array) -> dict:
        self.frames_total += 1
        try:
            data = _to_2d(image_array)
        except ValueError as exc:
            self.frames_rejected += 1
            return self._status(False, f"bad frame: {exc}")

        stars = _detect_stars(data, self.detection_fwhm,
                              self.detection_threshold, self.max_stars)

        # First usable frame becomes the reference.
        if self._accum is None:
            if len(stars) < self.min_inliers:
                self.frames_rejected += 1
                return self._status(False, "reference frame has too few stars")
            self._ref_stars = stars
            self._accum = data.astype(np.float64)
            self.frames_stacked = 1
            self.last_offset = (0.0, 0.0)
            self.last_rotation_deg = 0.0
            self.last_inliers = len(stars)
            return self._status(True, "reference frame")

        if data.shape != self._accum.shape:
            self.frames_rejected += 1
            return self._status(False, "frame size differs from reference")

        est = estimate_transform(self._ref_stars, stars,
                                 tolerance_px=self.match_tolerance_px)
        angle, shift, inliers = est if est else (0.0, (0.0, 0.0), 0)
        needed = self.min_inliers
        if abs(math.degrees(angle)) > _ROTATION_FREE_DEG:
            needed += 1
        if inliers < needed:
            self.frames_rejected += 1
            return self._status(
                False,
                f"alignment failed (too few matching stars: {len(stars)} detected, "
                f"best {inliers} matched, need {needed})",
            )

        centre = np.array([data.shape[1] - 1, data.shape[0] - 1]) / 2.0
        dx, dy = (float(v) for v in _rotation(angle) @ centre + shift - centre)
        if not (math.isfinite(dx) and math.isfinite(dy)) or \
                abs(dx) > self.max_offset_px or abs(dy) > self.max_offset_px:
            self.frames_rejected += 1
            return self._status(False, f"offset out of range ({dx:.1f},{dy:.1f})")

        self._accum += _align(data, angle, shift)
        self.frames_stacked += 1
        self.last_offset = (round(dx, 2), round(dy, 2))
        self.last_rotation_deg = round(math.degrees(angle), 3)
        self.last_inliers = inliers
        return self._status(True, "stacked")

    def stacked_image(self) -> Optional[np.ndarray]:
        """Return the current average stack as float32, or None if empty."""
        if self._accum is None or self.frames_stacked == 0:
            return None
        return (self._accum / self.frames_stacked).astype(np.float32)

    def snr_gain(self) -> float:
        """Approximate SNR improvement over a single frame (√N for shot-noise-limited)."""
        return math.sqrt(self.frames_stacked) if self.frames_stacked else 0.0

    def write_fits(
        self,
        dest_dir: str,
        filename: str = "coadd.fits",
        *,
        header_cards: Optional[dict] = None,
        overwrite: bool = True,
    ) -> bool:
        """Write the current coadd as a float32 FITS under *dest_dir* (#132).

        Live stacking was preview-only; this path produces a fits_export-ready
        coadd so photometry can gain ≈√N SNR on faint targets (e.g. SS Cyg).

        *filename* is a basename only (CodeQL py/path-injection): ``os.path.basename``
        plus a non-regex ``[A-Za-z0-9._-]`` + ``.fits`` whitelist. The directory
        is never taken from request input — callers pass a config/export dir.
        """
        import os
        from datetime import datetime, timezone

        img = self.stacked_image()
        if img is None:
            return False
        try:
            from astropy.io import fits
        except Exception as exc:
            logger.error("write_fits: astropy unavailable: %s", exc)
            return False
        try:
            raw = str(filename)
            # Reject path components before basename (e.g. "../escape.fits").
            if raw != os.path.basename(raw) or "/" in raw or "\\" in raw:
                logger.error("write_fits: refusing path-like filename %r", filename)
                return False
            name = raw
            # Non-regex whitelist (CodeQL py/polynomial-redos on re.fullmatch).
            lower = name.lower()
            if (
                not lower.endswith(".fits")
                or len(name) < 6
                or len(name) > 120
                or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-" for c in name[:-5])
                or name[:-5] == ""
            ):
                logger.error("write_fits: refusing unsafe filename %r", filename)
                return False
            root = os.path.realpath(os.path.abspath(str(dest_dir)))
            # Caller creates dest_dir (fits_export/<night>/). Avoid makedirs on
            # any path that CodeQL may associate with request-derived names.
            if not os.path.isdir(root):
                logger.error("write_fits: dest_dir does not exist: %s", dest_dir)
                return False
            path = os.path.join(root, name)
            hdr = fits.Header()
            hdr["SIMPLE"] = True
            hdr["BITPIX"] = -32
            hdr["NAXIS"] = 2
            hdr["NAXIS1"] = int(img.shape[1])
            hdr["NAXIS2"] = int(img.shape[0])
            hdr["IMAGETYP"] = "LIGHT"
            hdr["BSCALE"] = 1.0
            hdr["BZERO"] = 0.0
            hdr["STACKN"] = (int(self.frames_stacked), "frames coadded")
            hdr["SNRGN"] = (round(self.snr_gain(), 3), "approx SNR gain vs single frame")
            # DATE is when the file was written. DATE-OBS is only ever when the
            # light was collected; without it the cloud keeps the stack from AAVSO.
            hdr["DATE"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            for key, value in self.timing_cards().items():
                hdr[key] = value
            hdr["HISTORY"] = (
                f"TTN LiveStacker coadd of {self.frames_stacked} frames "
                f"(issue #132 science export)"
            )
            if header_cards:
                for key, value in header_cards.items():
                    if value is None:
                        continue
                    try:
                        hdr[str(key)[:8]] = value
                    except Exception:
                        pass
            fits.PrimaryHDU(data=img.astype(np.float32), header=hdr).writeto(
                path, overwrite=overwrite,
            )
            logger.info(
                "Wrote science coadd FITS %s (%d frames, SNR gain ~%.2f×)",
                path, self.frames_stacked, self.snr_gain(),
            )
            return True
        except Exception as exc:
            logger.error("write_fits failed for %s: %s", path, exc)
            return False

    def preview_png_b64(self, max_px: int = 720) -> Optional[str]:
        """Return a percentile-stretched 8-bit PNG preview of the stack, base64-encoded."""
        img = self.stacked_image()
        if img is None:
            return None
        from PIL import Image

        lo, hi = np.percentile(img, (1.0, 99.5))
        if hi <= lo:
            hi = lo + 1.0
        stretched = np.clip((img - lo) / (hi - lo), 0.0, 1.0)
        # Mild asinh stretch to lift faint structure, as Seestar's live view does.
        stretched = np.arcsinh(stretched * 10.0) / math.asinh(10.0)
        u8 = (stretched * 255.0).astype(np.uint8)

        im = Image.fromarray(u8, mode="L")
        if max(im.size) > max_px:
            scale = max_px / max(im.size)
            im = im.resize((max(1, int(im.size[0] * scale)),
                            max(1, int(im.size[1] * scale))))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _status(self, accepted: bool, reason: str) -> dict:
        return {
            "accepted": accepted,
            "reason": reason,
            "frames_stacked": self.frames_stacked,
            "frames_total": self.frames_total,
            "frames_rejected": self.frames_rejected,
            "offset": self.last_offset,
            "rotation_deg": self.last_rotation_deg,
            "inliers": self.last_inliers,
            "snr_gain": round(self.snr_gain(), 2),
        }
