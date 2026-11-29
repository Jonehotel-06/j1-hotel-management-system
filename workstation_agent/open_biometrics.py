"""Pure-Python standard-library fingerprint biometric engine (ISO/IEC 19794-2:2005).

Zero third-party dependencies — runs inside Windows' embeddable Python 3.12
runtime without numpy, scipy, OpenCV, or paid DigitalPersona SDK DLLs
(``dpfj.dll``). Designed for 500 DPI grayscale captures (384x290 on the
DigitalPersona U.are.U 4500 / 4000B, or arbitrary >=160x160 500 DPI sensors).

Pipeline:
  1. 8x8 blockwise structure-tensor segmentation, ridge orientation, and
     quality/area validation (rejects blank glass, smudges, tiny partial touches).
  2. Local blockwise contrast normalization + separable 16-orientation
     ridge-contextual smoothing & bandpass enhancement.
  3. Active-set LUT Zhang-Suen thinning + diagonal L-corner cleanup.
  4. Rutovitz Crossing Number minutiae extraction + topological spur/bridge/
     broken-ridge pruning + ridge-trace orientation estimation.
  5. Canonical ISO/IEC 19794-2:2005 FMR encoding/decoding (compatible with
     ``dpfj.dll`` and ``workstation_bridge/iso19794_2.py``, >=100 bytes).
  6. Translation- and rotation-invariant pairwise geometric hashing + Hough
     alignment + bipartite minutiae verification producing dissimilarity scores
     on the ``0 .. 0x7FFFFFFF`` (``DPFJ_PROBABILITY_ONE``) scale.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import math
import struct
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

DPFJ_PROBABILITY_ONE = 0x7FFFFFFF
DEFAULT_IMAGE_WIDTH = 384
DEFAULT_IMAGE_HEIGHT = 290
DEFAULT_DPI = 500

MIN_FOREGROUND_BLOCKS = 120       # ~7,680 px^2 minimum fingertip contact area
MIN_MEAN_COHERENCE = 0.25         # rejects flat glass / random sensor noise
MIN_MINUTIAE_COUNT = 12           # 24 + 4 + 12*6 + 2 = 102 bytes (>= 100-byte API min)
MAX_TEMPLATE_MINUTIAE = 64
MAX_ENROLL_MINUTIAE = 72
ENROLL_CONSISTENCY_MAX_SCORE = 12_000_000  # loose intra-finger enrollment check

_FMR_MAGIC = b"FMR\x00"
_ISO_VERSION = b" 20\x00"
_ANSI_VERSION = b" 30\x00"
_ISO_HEADER_BYTES = 24
_ANSI_HEADER_BYTES = 26
_VIEW_HEADER_BYTES = 4
_MINUTIA_BYTES = 6

# Clockwise 8-neighbor bit order:
# bit0=N(0,-1), bit1=NE(1,-1), bit2=E(1,0), bit3=SE(1,1),
# bit4=S(0,1),  bit5=SW(-1,1), bit6=W(-1,0), bit7=NW(-1,-1)
_NUM_ORIENTS = 16


class BiometricCaptureError(RuntimeError):
    """Raised when a captured frame or template cannot produce valid minutiae."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Minutia:
    x: int
    y: int
    angle: float       # degrees in [0, 360), mathematical CCW from +X (image Y down -> atan2(-dy, dx))
    mtype: int         # 1 = ridge ending, 2 = bifurcation, 0 = other
    quality: int       # 1..100


# ---------------------------------------------------------------------------
# Precomputed Lookup Tables (Zhang-Suen thinning, corner cleanup, Crossing Number)
# ---------------------------------------------------------------------------
def _build_luts() -> Tuple[Tuple[bool, ...], Tuple[bool, ...], Tuple[bool, ...], Tuple[int, ...]]:
    p1 = [False] * 256
    p2 = [False] * 256
    corners = [False] * 256
    cn = [0] * 256
    for mask in range(256):
        n = [(mask >> k) & 1 for k in range(8)]
        pop = sum(n)
        transitions = 0
        for k in range(8):
            if n[k] == 0 and n[(k + 1) & 7] == 1:
                transitions += 1
        cn_val = 0
        for k in range(8):
            cn_val += abs(n[k] - n[(k + 1) & 7])
        cn[mask] = cn_val >> 1

        n0, n1, n2, n3, n4, n5, n6, n7 = n  # N, NE, E, SE, S, SW, W, NW
        if 2 <= pop <= 6 and transitions == 1:
            if (n0 * n2 * n4 == 0) and (n2 * n4 * n6 == 0):
                p1[mask] = True
            if (n0 * n2 * n6 == 0) and (n0 * n4 * n6 == 0):
                p2[mask] = True

        # Remove only pure 2-neighbor 90-degree L-corners (e.g., N & E only):
        # N and E are already 8-neighbors, so removing center strictly preserves
        # 8-connectivity and never alters 3-way junctions.
        if pop == 2 and transitions == 1 and (
            (n0 and n2) or (n2 and n4) or (n4 and n6) or (n6 and n0)
        ):
            corners[mask] = True
    return tuple(p1), tuple(p2), tuple(corners), tuple(cn)


_ZS_PASS1_LUT, _ZS_PASS2_LUT, _CORNER_LUT, _CN_LUT = _build_luts()


def _build_oriented_kernels() -> Tuple[
    Tuple[Tuple[Tuple[int, int, int], ...], ...],
    Tuple[Tuple[Tuple[int, int, float], ...], ...],
]:
    """Precompute 16 quantized ridge smoothing + orthogonal bandpass tap offsets."""
    along_all = []
    across_all = []
    # Ridge spacing at 500 DPI is ~9-11 px -> ridge half-width ~2.5 px, valley ~4.5 px
    along_weights = (1, 2, 3, 4, 3, 2, 1)  # sum = 16
    across_weights = (-0.24, -0.34, -0.22, 0.25, 0.90, 0.25, -0.22, -0.34, -0.24)
    # Zero DC sum check: -0.24*2 -0.34*2 -0.22*2 + 0.25*2 + 0.90 = -1.60 + 1.40 -> normalize DC=0
    dc = sum(across_weights) / len(across_weights)
    across_weights = tuple(w - dc for w in across_weights)

    for k in range(_NUM_ORIENTS):
        theta = k * math.pi / _NUM_ORIENTS
        ct = math.cos(theta)
        st = math.sin(theta)
        # Image y goes downward; ridge orientation theta is in image coords (cos, sin)
        along_taps = []
        for idx, step in enumerate((-3, -2, -1, 0, 1, 2, 3)):
            dx = int(round(step * ct))
            dy = int(round(step * st))
            along_taps.append((dx, dy, along_weights[idx]))
        along_all.append(tuple(along_taps))

        # Orthogonal normal (-sin, cos)
        nx = -st
        ny = ct
        across_taps = []
        for idx, step in enumerate((-4, -3, -2, -1, 0, 1, 2, 3, 4)):
            dx = int(round(step * nx))
            dy = int(round(step * ny))
            across_taps.append((dx, dy, across_weights[idx]))
        across_all.append(tuple(across_taps))

    return tuple(along_all), tuple(across_all)


_ALONG_KERNELS, _ACROSS_KERNELS = _build_oriented_kernels()


# ---------------------------------------------------------------------------
# Feature Extraction Pipeline
# ---------------------------------------------------------------------------
def _compute_block_field(
    pixels: Sequence[int],
    width: int,
    height: int,
    block_size: int = 8,
) -> Tuple[int, int, List[float], List[float], List[float], List[float], List[int]]:
    bw = width // block_size
    bh = height // block_size
    nb = bw * bh

    mean_b = [0.0] * nb
    var_b = [0.0] * nb
    jxx_b = [0.0] * nb
    jyy_b = [0.0] * nb
    jxy_b = [0.0] * nb

    inv_n = 1.0 / (block_size * block_size)
    for by in range(bh):
        y0 = by * block_size
        y_start = max(1, y0)
        y_end = min(height - 1, y0 + block_size)
        for bx in range(bw):
            x0 = bx * block_size
            x_start = max(1, x0)
            x_end = min(width - 1, x0 + block_size)
            idx_b = by * bw + bx

            s1 = 0
            s2 = 0
            jxx = 0
            jyy = 0
            jxy = 0
            for y in range(y0, y0 + block_size):
                row = y * width
                for x in range(x0, x0 + block_size):
                    v = pixels[row + x]
                    s1 += v
                    s2 += v * v
            for y in range(y_start, y_end):
                row = y * width
                row_up = row - width
                row_dn = row + width
                for x in range(x_start, x_end):
                    gx = pixels[row + x + 1] - pixels[row + x - 1]
                    gy = pixels[row_dn + x] - pixels[row_up + x]
                    jxx += gx * gx
                    jyy += gy * gy
                    jxy += gx * gy

            m = s1 * inv_n
            mean_b[idx_b] = m
            var_b[idx_b] = max(0.0, s2 * inv_n - m * m)
            jxx_b[idx_b] = float(jxx)
            jyy_b[idx_b] = float(jyy)
            jxy_b[idx_b] = float(jxy)

    # Smooth structure tensor across 3x3 block window to stabilize ridge angles
    theta_b = [0.0] * nb
    coh_b = [0.0] * nb
    orient_idx_b = [0] * nb
    for by in range(bh):
        y_lo = max(0, by - 1)
        y_hi = min(bh - 1, by + 1)
        for bx in range(bw):
            x_lo = max(0, bx - 1)
            x_hi = min(bw - 1, bx + 1)
            idx_b = by * bw + bx
            s_diff = 0.0
            s_2xy = 0.0
            s_sum = 0.0
            for yy in range(y_lo, y_hi + 1):
                w_row = yy * bw
                wy = 2.0 if yy == by else 1.0
                for xx in range(x_lo, x_hi + 1):
                    w = wy * (2.0 if xx == bx else 1.0)
                    ii = w_row + xx
                    s_diff += w * (jxx_b[ii] - jyy_b[ii])
                    s_2xy += w * (2.0 * jxy_b[ii])
                    s_sum += w * (jxx_b[ii] + jyy_b[ii])
            mag = math.hypot(s_diff, s_2xy)
            coh = (mag / s_sum) if s_sum > 1e-6 else 0.0
            coh_b[idx_b] = min(1.0, coh)
            # Gradient direction phi = 0.5 * atan2(2*Jxy, Jxx - Jyy); ridge is phi + pi/2
            phi = 0.5 * math.atan2(s_2xy, s_diff)
            theta = (phi + (math.pi * 0.5)) % math.pi
            theta_b[idx_b] = theta
            orient_idx_b[idx_b] = int(round(theta * _NUM_ORIENTS / math.pi)) % _NUM_ORIENTS

    return bw, bh, mean_b, var_b, coh_b, theta_b, orient_idx_b


def _segment_foreground(
    bw: int,
    bh: int,
    var_b: Sequence[float],
    coh_b: Sequence[float],
) -> Tuple[List[int], List[int]]:
    """Return foreground block mask (0/1) and block distance-to-background map."""
    nb = bw * bh
    sorted_vars = sorted(var_b)
    # Use top quartile variance as contrast anchor so dry/low-contrast prints adapt
    top_var = sorted_vars[int(nb * 0.78)] if nb else 0.0
    var_thresh = max(45.0, min(260.0, 0.14 * top_var))

    mask = [
        1 if (var_b[i] >= var_thresh and coh_b[i] >= 0.16) else 0
        for i in range(nb)
    ]

    # Morphological closing (dilate then erode) on block mask to bridge pores/cores
    def dilate(src: List[int]) -> List[int]:
        out = [0] * nb
        for by in range(bh):
            for bx in range(bw):
                idx = by * bw + bx
                if src[idx]:
                    out[idx] = 1
                    continue
                cnt = 0
                for dy in (-1, 0, 1):
                    yy = by + dy
                    if 0 <= yy < bh:
                        row = yy * bw
                        for dx in (-1, 0, 1):
                            xx = bx + dx
                            if 0 <= xx < bw and src[row + xx]:
                                cnt += 1
                if cnt >= 4:
                    out[idx] = 1
        return out

    def erode(src: List[int]) -> List[int]:
        out = [0] * nb
        for by in range(1, bh - 1):
            row = by * bw
            for bx in range(1, bw - 1):
                idx = row + bx
                if not src[idx]:
                    continue
                cnt = 0
                for dy in (-1, 0, 1):
                    r2 = (by + dy) * bw
                    for dx in (-1, 0, 1):
                        cnt += src[r2 + bx + dx]
                if cnt >= 6:
                    out[idx] = 1
        return out

    mask = dilate(mask)
    mask = erode(mask)

    # Keep only the largest 4-connected foreground component
    visited = [False] * nb
    best_comp: List[int] = []
    for start in range(nb):
        if not mask[start] or visited[start]:
            continue
        stack = [start]
        visited[start] = True
        comp = []
        while stack:
            cur = stack.pop()
            comp.append(cur)
            cy, cx = divmod(cur, bw)
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < bh and 0 <= nx < bw:
                    ni = ny * bw + nx
                    if mask[ni] and not visited[ni]:
                        visited[ni] = True
                        stack.append(ni)
        if len(comp) > len(best_comp):
            best_comp = comp

    clean_mask = [0] * nb
    for idx in best_comp:
        clean_mask[idx] = 1

    # Compute distance-to-background (in blocks) for border pruning
    dist = [0] * nb
    for by in range(bh):
        for bx in range(bw):
            idx = by * bw + bx
            if not clean_mask[idx]:
                dist[idx] = 0
            elif by == 0 or bx == 0 or by == bh - 1 or bx == bw - 1:
                dist[idx] = 1
            else:
                dist[idx] = 1 + min(dist[(by - 1) * bw + bx], dist[by * bw + (bx - 1)])
    for by in range(bh - 1, -1, -1):
        for bx in range(bw - 1, -1, -1):
            idx = by * bw + bx
            if clean_mask[idx] and by < bh - 1 and bx < bw - 1:
                d2 = 1 + min(dist[(by + 1) * bw + bx], dist[by * bw + (bx + 1)])
                if d2 < dist[idx]:
                    dist[idx] = d2

    return clean_mask, dist


def _enhance_and_binarize(
    pixels: Sequence[int],
    width: int,
    height: int,
    bw: int,
    bh: int,
    mean_b: Sequence[float],
    var_b: Sequence[float],
    orient_idx_b: Sequence[int],
    fg_mask: Sequence[int],
    block_size: int = 8,
) -> bytearray:
    """Normalize local contrast, apply separable oriented ridge filter, and binarize."""
    total = width * height
    norm = [0.0] * total

    # Precompute inverse std per foreground block
    inv_std_b = [
        (1.0 / max(12.0, math.sqrt(var_b[i]))) if fg_mask[i] else 0.0
        for i in range(bw * bh)
    ]

    # Step 1: zero-mean unit-variance ridge polarity (dark ridge -> positive value)
    fg_pixels: List[Tuple[int, int, int, int]] = []  # (idx, x, y, orient_idx)
    margin = 4
    for by in range(bh):
        y0 = by * block_size
        y1 = min(height, y0 + block_size)
        for bx in range(bw):
            b_idx = by * bw + bx
            if not fg_mask[b_idx]:
                continue
            m = mean_b[b_idx]
            inv_s = inv_std_b[b_idx]
            oi = orient_idx_b[b_idx]
            x0 = bx * block_size
            x1 = min(width, x0 + block_size)
            for y in range(y0, y1):
                row = y * width
                in_inner = margin <= y < height - margin
                for x in range(x0, x1):
                    p = row + x
                    # Standard dark ridges on bright valleys -> ridge gives positive signal
                    v = (m - pixels[p]) * inv_s
                    if v > 2.5:
                        v = 2.5
                    elif v < -2.5:
                        v = -2.5
                    norm[p] = v
                    if in_inner and margin <= x < width - margin:
                        fg_pixels.append((p, x, y, oi))

    # Step 2: smooth along local ridge tangent
    along = [0.0] * total
    kernels_along = _ALONG_KERNELS
    for p, _x, _y, oi in fg_pixels:
        acc = 0.0
        for dx, dy, w in kernels_along[oi]:
            acc += w * norm[p + dy * width + dx]
        along[p] = acc * 0.0625

    # Step 3: orthogonal bandpass across ridge normal + binarize (> 0)
    binary = bytearray(total)
    kernels_across = _ACROSS_KERNELS
    for p, _x, _y, oi in fg_pixels:
        acc = 0.0
        for dx, dy, w in kernels_across[oi]:
            acc += w * along[p + dy * width + dx]
        if acc > 0.05:
            binary[p] = 1

    # Step 4: fast despeckle / hole-fill (3x3 majority cleanup)
    cleaned = bytearray(binary)
    for p, _x, _y, _oi in fg_pixels:
        s = (
            binary[p - width - 1] + binary[p - width] + binary[p - width + 1]
            + binary[p - 1] + binary[p + 1]
            + binary[p + width - 1] + binary[p + width] + binary[p + width + 1]
        )
        if binary[p]:
            if s <= 1:
                cleaned[p] = 0
        else:
            if s >= 7:
                cleaned[p] = 1

    return cleaned


def _thin_zhang_suen(binary: bytearray, width: int, height: int) -> bytearray:
    """Fast LUT-accelerated active-set Zhang-Suen skeletonization + corner cleanup."""
    skel = bytearray(binary)
    p1_lut = _ZS_PASS1_LUT
    p2_lut = _ZS_PASS2_LUT

    # Build active list of foreground pixels strictly inside 1-px border
    active = [
        y * width + x
        for y in range(1, height - 1)
        for x in range(1, width - 1)
        if skel[y * width + x]
    ]

    w = width
    for _iteration in range(32):
        removed_any = False

        # Sub-iteration 1
        to_del: List[int] = []
        next_active: List[int] = []
        for p in active:
            mask = (
                skel[p - w]
                | (skel[p - w + 1] << 1)
                | (skel[p + 1] << 2)
                | (skel[p + w + 1] << 3)
                | (skel[p + w] << 4)
                | (skel[p + w - 1] << 5)
                | (skel[p - 1] << 6)
                | (skel[p - w - 1] << 7)
            )
            if p1_lut[mask]:
                to_del.append(p)
            else:
                next_active.append(p)
        if to_del:
            removed_any = True
            for p in to_del:
                skel[p] = 0
        active = next_active

        # Sub-iteration 2
        to_del = []
        next_active = []
        for p in active:
            mask = (
                skel[p - w]
                | (skel[p - w + 1] << 1)
                | (skel[p + 1] << 2)
                | (skel[p + w + 1] << 3)
                | (skel[p + w] << 4)
                | (skel[p + w - 1] << 5)
                | (skel[p - 1] << 6)
                | (skel[p - w - 1] << 7)
            )
            if p2_lut[mask]:
                to_del.append(p)
            else:
                next_active.append(p)
        if to_del:
            removed_any = True
            for p in to_del:
                skel[p] = 0
        active = next_active

        if not removed_any:
            break

    # Remove diagonal staircase L-corners so CN avoids spurious 4-neighbor bifurcations
    corner_lut = _CORNER_LUT
    for p in active:
        if not skel[p]:
            continue
        mask = (
            skel[p - w]
            | (skel[p - w + 1] << 1)
            | (skel[p + 1] << 2)
            | (skel[p + w + 1] << 3)
            | (skel[p + w] << 4)
            | (skel[p + w - 1] << 5)
            | (skel[p - 1] << 6)
            | (skel[p - w - 1] << 7)
        )
        if corner_lut[mask]:
            skel[p] = 0

    return skel


def _neighbor_offsets(width: int) -> Tuple[Tuple[int, int, int], ...]:
    return (
        (-width, 0, -1),
        (-width + 1, 1, -1),
        (1, 1, 0),
        (width + 1, 1, 1),
        (width, 0, 1),
        (width - 1, -1, 1),
        (-1, -1, 0),
        (-width - 1, -1, -1),
    )


def _trace_branch_angle(
    skel: bytearray,
    width: int,
    start_p: int,
    step_p: int,
    max_steps: int = 10,
    ignore_initial: Iterable[int] = (),
) -> Tuple[float, int, bool]:
    """Trace along a skeleton branch and return (angle_deg, traced_steps, hit_dead_end)."""
    offsets = (-width, -width + 1, 1, width + 1, width, width - 1, -1, -width - 1)
    visited = {start_p, step_p}
    visited.update(ignore_initial)
    cur = step_p
    sx = start_p % width
    sy = start_p // width
    cx = cur % width
    cy = cur // width
    px, py = sx, sy
    steps = 1
    hit_dead_end = False

    for _ in range(max_steps - 1):
        nbrs = []
        for off in offsets:
            np = cur + off
            if np not in visited and skel[np]:
                nbrs.append(np)
        if not nbrs:
            hit_dead_end = True
            break
        if len(nbrs) == 1:
            nxt = nbrs[0]
        else:
            # Follow the neighbor most aligned with current travel direction
            vx, vy = cx - px, cy - py
            nxt = max(
                nbrs,
                key=lambda q: ((q % width) - cx) * vx + ((q // width) - cy) * vy,
            )
        visited.add(nxt)
        px, py = cx, cy
        cur = nxt
        cx = cur % width
        cy = cur // width
        steps += 1

    dx = cx - sx
    dy = cy - sy
    if dx == 0 and dy == 0:
        return 0.0, 0, hit_dead_end
    # ISO/IEC 19794-2 angle: CCW from +X axis (image +Y is down -> -dy)
    angle = (math.degrees(math.atan2(-dy, dx))) % 360.0
    return angle, steps, hit_dead_end


def _ang_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return 360.0 - d if d > 180.0 else d


def _extract_minutiae_from_skeleton(
    skel: bytearray,
    width: int,
    height: int,
    bw: int,
    bh: int,
    block_dist: Sequence[int],
    coh_b: Sequence[float],
    theta_b: Sequence[float],
    block_size: int = 8,
) -> List[Minutia]:
    cn_lut = _CN_LUT
    offsets = (-width, -width + 1, 1, width + 1, width, width - 1, -1, -width - 1)

    raw_candidates: List[Tuple[int, int, int, float, int]] = []  # (x, y, type, angle, quality)
    for y in range(10, height - 10):
        by = y // block_size
        row_b = by * bw
        row = y * width
        for x in range(10, width - 10):
            p = row + x
            if not skel[p]:
                continue
            bx = x // block_size
            b_idx = row_b + bx
            # Prune foreground-edge boundary artifacts (must be >= 2 blocks = 16 px inside)
            if b_idx >= len(block_dist) or block_dist[b_idx] < 2:
                continue
            mask = (
                skel[p - width]
                | (skel[p - width + 1] << 1)
                | (skel[p + 1] << 2)
                | (skel[p + width + 1] << 3)
                | (skel[p + width] << 4)
                | (skel[p + width - 1] << 5)
                | (skel[p - 1] << 6)
                | (skel[p - width - 1] << 7)
            )
            cn = cn_lut[mask]
            if cn != 1 and cn != 3:
                continue

            nbr_pts = [p + offsets[k] for k in range(8) if (mask >> k) & 1]
            if cn == 1 and len(nbr_pts) >= 1:
                angle, steps, _dead = _trace_branch_angle(skel, width, p, nbr_pts[0], max_steps=11)
                if steps < 4:
                    continue  # micro-island / 1-3 px noise dot
                mtype = 1
            elif cn == 3 and len(nbr_pts) >= 3:
                # Trace all 3 branches ignoring sibling pixels directly adjacent to p
                branches = [
                    _trace_branch_angle(skel, width, p, np, max_steps=11, ignore_initial=nbr_pts)
                    for np in nbr_pts
                ]
                # Reject genuine short spurs (a branch that dead-ends within <= 4 steps)
                if any(dead and st <= 4 for _a, st, dead in branches):
                    continue
                if min(st for _a, st, _dead in branches) < 2:
                    continue
                # Pair of closest-aligned branches (valley side) vs opposing stem
                best_pair = (0, 1)
                best_diff = 999.0
                for i in range(3):
                    for j in range(i + 1, 3):
                        d = _ang_diff(branches[i][0], branches[j][0])
                        if d < best_diff:
                            best_diff = d
                            best_pair = (i, j)
                stem_idx = 3 - best_pair[0] - best_pair[1]
                # Bifurcation direction points into the valley between the two fork branches
                # (opposite to the stem, matching standard ridge-following convention)
                angle = (branches[stem_idx][0] + 180.0) % 360.0
                mtype = 2
            else:
                continue

            # Quantize angle to 2-deg ISO 19794-2 grid so matching aligns with stored template
            q_angle = (round(angle / 2.0) % 180) * 2.0
            qual = int(round(max(20.0, min(99.0, coh_b[b_idx] * 92.0 + min(3, block_dist[b_idx]) * 4.0))))
            raw_candidates.append((x, y, mtype, q_angle, qual))

    # Topological pruning pass:
    # 1. Remove opposite-facing ridge-ending pairs within 13 px (broken ridges across creases/pores)
    n_cand = len(raw_candidates)
    alive = [True] * n_cand
    for i in range(n_cand):
        if not alive[i] or raw_candidates[i][2] != 1:
            continue
        xi, yi, _ti, ai, _qi = raw_candidates[i]
        for j in range(i + 1, n_cand):
            if not alive[j] or raw_candidates[j][2] != 1:
                continue
            xj, yj, _tj, aj, _qj = raw_candidates[j]
            dx = xj - xi
            dy = yj - yi
            if dx * dx + dy * dy <= 13 * 13:
                if abs(_ang_diff(ai, aj) - 180.0) <= 38.0:
                    alive[i] = False
                    alive[j] = False
                    break

    # 2. Non-maximum suppression within 8 px radius (keep highest quality)
    filtered = [raw_candidates[i] for i in range(n_cand) if alive[i]]
    filtered.sort(key=lambda c: c[4], reverse=True)
    kept: List[Minutia] = []
    for x, y, mtype, angle, qual in filtered:
        too_close = False
        for m in kept:
            if (x - m.x) ** 2 + (y - m.y) ** 2 < 8 * 8:
                too_close = True
                break
        if not too_close:
            kept.append(Minutia(x=x, y=y, angle=angle, mtype=mtype, quality=qual))
            if len(kept) >= MAX_TEMPLATE_MINUTIAE:
                break

    return kept


def extract_minutiae(
    raw: bytes,
    width: int = DEFAULT_IMAGE_WIDTH,
    height: int = DEFAULT_IMAGE_HEIGHT,
) -> List[Minutia]:
    """Extract ridge endings and bifurcations from an 8-bit grayscale fingerprint."""
    expected = width * height
    if not raw or len(raw) < expected:
        raise BiometricCaptureError(
            "CAPTURE_FAILED",
            f"Fingerprint image too short ({len(raw) if raw else 0} bytes, expected {expected}).",
        )
    if width < 96 or height < 96:
        raise BiometricCaptureError("CAPTURE_FAILED", "Fingerprint image dimensions are too small.")

    pixels = memoryview(raw)[:expected]
    bw, bh, mean_b, var_b, coh_b, theta_b, orient_idx_b = _compute_block_field(pixels, width, height)
    fg_mask, block_dist = _segment_foreground(bw, bh, var_b, coh_b)

    fg_blocks = [i for i, v in enumerate(fg_mask) if v]
    if len(fg_blocks) < MIN_FOREGROUND_BLOCKS:
        raise BiometricCaptureError(
            "CAPTURE_QUALITY",
            "Fingerprint contact area is too small. Press the fingertip flat onto the sensor.",
        )

    mean_coh = sum(coh_b[i] for i in fg_blocks) / len(fg_blocks)
    if mean_coh < MIN_MEAN_COHERENCE:
        raise BiometricCaptureError(
            "CAPTURE_QUALITY",
            "No clear ridge pattern detected. Clean the sensor glass and press the finger flat.",
        )

    binary = _enhance_and_binarize(
        pixels, width, height, bw, bh, mean_b, var_b, orient_idx_b, fg_mask
    )
    skel = _thin_zhang_suen(binary, width, height)
    minutiae = _extract_minutiae_from_skeleton(
        skel, width, height, bw, bh, block_dist, coh_b, theta_b
    )
    if len(minutiae) < MIN_MINUTIAE_COUNT:
        raise BiometricCaptureError(
            "FMD_FAILED",
            f"Only {len(minutiae)} fingerprint minutiae detected (minimum {MIN_MINUTIAE_COUNT}). Press the finger flat and hold still.",
        )
    return minutiae


# ---------------------------------------------------------------------------
# ISO/IEC 19794-2:2005 FMR Serialization & Deserialization
# ---------------------------------------------------------------------------
def encode_iso19794_2_fmd(
    minutiae: Sequence[Minutia],
    width: int = DEFAULT_IMAGE_WIDTH,
    height: int = DEFAULT_IMAGE_HEIGHT,
    dpi: int = DEFAULT_DPI,
    finger_position: int = 0,
) -> bytes:
    """Encode minutiae into canonical ISO/IEC 19794-2:2005 FMR bytes."""
    pts = list(minutiae)[:250]
    if len(pts) < MIN_MINUTIAE_COUNT:
        raise BiometricCaptureError(
            "FMD_FAILED",
            f"Insufficient minutiae ({len(pts)}) for a valid ISO 19794-2 template.",
        )
    res_ppcm = max(1, int(round(dpi / 2.54)))  # 500 DPI -> 197 px/cm
    total_len = _ISO_HEADER_BYTES + _VIEW_HEADER_BYTES + len(pts) * _MINUTIA_BYTES + 2
    avg_q = max(1, min(100, int(round(sum(m.quality for m in pts) / len(pts)))))

    out = bytearray()
    out.extend(_FMR_MAGIC)
    out.extend(_ISO_VERSION)
    out.extend(struct.pack(">IHHHHHBB", total_len, 0, width, height, res_ppcm, res_ppcm, 1, 0))
    out.extend(struct.pack(">BBBB", finger_position & 0xFF, 0, avg_q, len(pts)))
    for m in pts:
        mtype = m.mtype if m.mtype in (0, 1, 2) else 0
        x = max(0, min(0x3FFF, int(round(m.x))))
        y = max(0, min(0x3FFF, int(round(m.y))))
        first = (mtype << 14) | x
        second = y
        raw_angle = int(round((m.angle % 360.0) / 2.0)) % 180
        raw_qual = max(1, min(100, int(round(m.quality))))
        out.extend(struct.pack(">HHBB", first, second, raw_angle, raw_qual))
    out.extend(struct.pack(">H", 0))  # extended data length = 0
    return bytes(out)


def decode_fmd(fmd_bytes: bytes) -> List[Minutia]:
    """Decode an ISO/IEC 19794-2:2005 or ANSI INCITS 378-2004 FMR blob."""
    if not isinstance(fmd_bytes, (bytes, bytearray)) or len(fmd_bytes) < _ISO_HEADER_BYTES + _VIEW_HEADER_BYTES:
        raise BiometricCaptureError("COMPARE_FAILED", "Template is empty or truncated.")
    blob = bytes(fmd_bytes)
    if blob[:4] != _FMR_MAGIC:
        raise BiometricCaptureError("COMPARE_FAILED", "Unsupported biometric template header.")

    version = blob[4:8]
    if version == _ISO_VERSION:
        offset = _ISO_HEADER_BYTES
        view_count = blob[22]
        angle_scale = 2.0
    elif version == _ANSI_VERSION:
        if len(blob) < _ANSI_HEADER_BYTES + _VIEW_HEADER_BYTES:
            raise BiometricCaptureError("COMPARE_FAILED", "ANSI 378 template truncated.")
        short_len = struct.unpack_from(">H", blob, 8)[0]
        if short_len == 0:
            offset = 30
            view_count = blob[28]
        else:
            offset = _ANSI_HEADER_BYTES
            view_count = blob[24]
        angle_scale = 360.0 / 256.0
    else:
        raise BiometricCaptureError("COMPARE_FAILED", "Unsupported FMR version.")

    if view_count < 1 or view_count > 16:
        raise BiometricCaptureError("COMPARE_FAILED", "Invalid view count in FMR template.")

    pos = offset
    out: List[Minutia] = []
    for _ in range(view_count):
        if pos + _VIEW_HEADER_BYTES > len(blob):
            raise BiometricCaptureError("COMPARE_FAILED", "Truncated view header in FMR.")
        count = blob[pos + 3]
        pos += _VIEW_HEADER_BYTES
        needed = count * _MINUTIA_BYTES
        if pos + needed > len(blob):
            raise BiometricCaptureError("COMPARE_FAILED", "Truncated minutiae block in FMR.")
        for idx in range(count):
            first, second, raw_ang, raw_q = struct.unpack_from(">HHBB", blob, pos + idx * _MINUTIA_BYTES)
            mtype = (first >> 14) & 0x03
            x = first & 0x3FFF
            y = second & 0x3FFF
            ang = (raw_ang * angle_scale) % 360.0
            qual = 50 if raw_q == 0 else max(1, min(100, int(raw_q)))
            out.append(Minutia(x=x, y=y, angle=ang, mtype=mtype, quality=qual))
        pos += needed
        # Match view 0 only when multiple views exist unless empty
        if out:
            break
    return out


def create_fmd_from_raw(
    raw: bytes,
    width: int = DEFAULT_IMAGE_WIDTH,
    height: int = DEFAULT_IMAGE_HEIGHT,
    dpi: int = DEFAULT_DPI,
) -> bytes:
    """Drop-in open-source counterpart to ``dpfj_create_fmd_from_raw``."""
    minutiae = extract_minutiae(raw, width=width, height=height)
    return encode_iso19794_2_fmd(minutiae, width=width, height=height, dpi=dpi)


# ---------------------------------------------------------------------------
# Rotation- & Translation-Invariant Minutiae Matching + Multi-Scan Enrollment
# ---------------------------------------------------------------------------
def _wrap_signed_deg(deg: float) -> float:
    return ((deg + 180.0) % 360.0) - 180.0


def _build_local_edges(pts: Sequence[Minutia], k_neighbors: int = 9) -> List[Tuple[int, int, float, float, float, float]]:
    """Return (i, j, dist, seg_angle_deg, rel_i_deg, rel_j_deg) invariant pairs."""
    n = len(pts)
    edges: List[Tuple[int, int, float, float, float, float]] = []
    for i in range(n):
        mi = pts[i]
        nbrs = []
        for j in range(n):
            if i == j:
                continue
            mj = pts[j]
            dx = mj.x - mi.x
            dy = mj.y - mi.y
            d2 = dx * dx + dy * dy
            if 18 * 18 <= d2 <= 165 * 165:
                nbrs.append((d2, j, dx, dy))
        nbrs.sort(key=lambda t: t[0])
        for d2, j, dx, dy in nbrs[:k_neighbors]:
            dist = math.sqrt(d2)
            seg_ang = math.degrees(math.atan2(-dy, dx)) % 360.0
            rel_i = _wrap_signed_deg(mi.angle - seg_ang)
            rel_j = _wrap_signed_deg(pts[j].angle - seg_ang)
            edges.append((i, j, dist, seg_ang, rel_i, rel_j))
    return edges


def _align_and_match(
    probe: Sequence[Minutia],
    gallery: Sequence[Minutia],
    max_rotation_deg: float = 55.0,
) -> Tuple[float, float, float, float, List[Tuple[int, int]]]:
    """Find best rigid alignment (dtheta, dx, dy) and return (similarity_0_1, dtheta, dx, dy, pairs)."""
    np_count = len(probe)
    ng_count = len(gallery)
    if np_count < 6 or ng_count < 6:
        return 0.0, 0.0, 0.0, 0.0, []

    p_edges = _build_local_edges(probe, k_neighbors=9)
    g_edges = _build_local_edges(gallery, k_neighbors=9)

    # Index gallery edges by length bin (5 px bins)
    g_bins: Dict[int, List[Tuple[int, int, float, float, float, float]]] = {}
    for ge in g_edges:
        b = int(ge[2] / 5.0)
        g_bins.setdefault(b, []).append(ge)

    # Hough accumulator in (dtheta_bin_8deg, dx_bin_12px, dy_bin_12px)
    votes: Counter[Tuple[int, int, int]] = Counter()
    hypo_sums: Dict[Tuple[int, int, int], List[float]] = {}

    for pi, pj, pdist, pseg, preli, prelj in p_edges:
        pm = probe[pi]
        pb = int(pdist / 5.0)
        for gb in (pb - 1, pb, pb + 1):
            for gi, gj, gdist, gseg, greli, grelj in g_bins.get(gb, ()):
                if abs(pdist - gdist) > 6.5:
                    continue
                if abs(_wrap_signed_deg(preli - greli)) > 24.0:
                    continue
                if abs(_wrap_signed_deg(prelj - grelj)) > 24.0:
                    continue
                dtheta = _wrap_signed_deg(gseg - pseg)
                if abs(dtheta) > max_rotation_deg:
                    continue
                rad = math.radians(dtheta)
                c = math.cos(rad)
                s = math.sin(rad)
                # Image coords: Y down, CCW math angle -> rotated vector:
                # x' = x*cos + y*sin, y' = -x*sin + y*cos
                rx = pm.x * c + pm.y * s
                ry = -pm.x * s + pm.y * c
                gm = gallery[gi]
                dx = gm.x - rx
                dy = gm.y - ry
                key = (int(round(dtheta / 8.0)), int(round(dx / 12.0)), int(round(dy / 12.0)))
                votes[key] += 1
                acc = hypo_sums.get(key)
                if acc is None:
                    hypo_sums[key] = [dtheta, dx, dy, 1.0]
                else:
                    acc[0] += dtheta
                    acc[1] += dx
                    acc[2] += dy
                    acc[3] += 1.0

    # Seed candidate alignments with top Hough peaks plus identity alignment
    candidates: List[Tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
    for key, _cnt in votes.most_common(6):
        s0, s1, s2, n = hypo_sums[key]
        candidates.append((s0 / n, s1 / n, s2 / n))

    best_sim = 0.0
    best_pose = (0.0, 0.0, 0.0)
    best_pairs: List[Tuple[int, int]] = []

    p_xs = [m.x for m in probe]
    p_ys = [m.y for m in probe]
    g_xs = [m.x for m in gallery]
    g_ys = [m.y for m in gallery]
    g_x0, g_x1 = min(g_xs) - 18, max(g_xs) + 18
    g_y0, g_y1 = min(g_ys) - 18, max(g_ys) + 18

    for dtheta, dx, dy in candidates:
        # Two-pass evaluation: refine pose using initial correspondences
        for refine_pass in range(2):
            rad = math.radians(dtheta)
            c = math.cos(rad)
            s = math.sin(rad)
            tx = [0.0] * np_count
            ty = [0.0] * np_count
            ta = [0.0] * np_count
            p_in_ov = 0
            for i in range(np_count):
                x_r = p_xs[i] * c + p_ys[i] * s + dx
                y_r = -p_xs[i] * s + p_ys[i] * c + dy
                tx[i] = x_r
                ty[i] = y_r
                ta[i] = (probe[i].angle + dtheta) % 360.0
                if g_x0 <= x_r <= g_x1 and g_y0 <= y_r <= g_y1:
                    p_in_ov += 1

            edges_match: List[Tuple[float, int, int, float]] = []
            for i in range(np_count):
                xi, yi, ai, ti = tx[i], ty[i], ta[i], probe[i].mtype
                for j in range(ng_count):
                    ddx = gallery[j].x - xi
                    ddy = gallery[j].y - yi
                    d2 = ddx * ddx + ddy * ddy
                    if d2 > 16.0 * 16.0:
                        continue
                    adiff = abs(_wrap_signed_deg(gallery[j].angle - ai))
                    if adiff > 26.0:
                        continue
                    dist = math.sqrt(d2)
                    cost = dist + 0.45 * adiff
                    # Quality weight of pair match
                    type_w = 1.0 if (ti == gallery[j].mtype or ti == 0 or gallery[j].mtype == 0) else 0.78
                    spatial_w = max(0.35, 1.0 - (dist / 22.0) - (adiff / 55.0))
                    edges_match.append((cost, i, j, type_w * spatial_w))

            edges_match.sort(key=lambda t: t[0])
            used_p = [False] * np_count
            used_g = [False] * ng_count
            matched_pairs: List[Tuple[int, int]] = []
            eff_score = 0.0
            for _cost, i, j, pw in edges_match:
                if not used_p[i] and not used_g[j]:
                    used_p[i] = True
                    used_g[j] = True
                    matched_pairs.append((i, j))
                    eff_score += pw

            if refine_pass == 0 and len(matched_pairs) >= 3:
                # Least-squares 2D rigid refinement (Procrustes / Kabsch on matched pairs)
                mx_p = sum(probe[i].x for i, _ in matched_pairs) / len(matched_pairs)
                my_p = sum(probe[i].y for i, _ in matched_pairs) / len(matched_pairs)
                mx_g = sum(gallery[j].x for _, j in matched_pairs) / len(matched_pairs)
                my_g = sum(gallery[j].y for _, j in matched_pairs) / len(matched_pairs)
                # Note Y-down coordinate rotation: x' = x*cos + y*sin, y' = -x*sin + y*cos
                # Maximize sum(x'_i*gx_i + y'_i*gy_i) => cos coeff = sum(px*gx + py*gy), sin coeff = sum(py*gx - px*gy)
                a_num = 0.0
                b_num = 0.0
                for i, j in matched_pairs:
                    px = probe[i].x - mx_p
                    py = probe[i].y - my_p
                    gx = gallery[j].x - mx_g
                    gy = gallery[j].y - my_g
                    a_num += px * gx + py * gy
                    b_num += py * gx - px * gy
                if abs(a_num) > 1e-6 or abs(b_num) > 1e-6:
                    new_theta = math.degrees(math.atan2(b_num, a_num))
                    if abs(new_theta) <= max_rotation_deg + 8.0:
                        dtheta = new_theta
                        rad2 = math.radians(dtheta)
                        c2, s2 = math.cos(rad2), math.sin(rad2)
                        dx = mx_g - (mx_p * c2 + my_p * s2)
                        dy = my_g - (-mx_p * s2 + my_p * c2)
                continue

            # Finalize similarity score for this alignment
            # Count gallery minutiae inside transformed probe bounding box
            p_x0, p_x1 = min(tx) - 18, max(tx) + 18
            p_y0, p_y1 = min(ty) - 18, max(ty) + 18
            g_in_ov = sum(
                1 for j in range(ng_count)
                if p_x0 <= g_xs[j] <= p_x1 and p_y0 <= g_ys[j] <= p_y1
            )
            ov_p = max(len(matched_pairs), p_in_ov)
            ov_g = max(len(matched_pairs), g_in_ov)
            m_cnt = len(matched_pairs)
            # Balance overlap ratio with absolute count confidence so small overlaps never over-score
            overlap_ratio = (2.0 * eff_score) / max(1.0, ov_p + ov_g + 4.0)
            total_ratio = (2.0 * eff_score) / max(1.0, np_count + ng_count)
            count_conf = min(1.0, m_cnt / 11.0)
            sim = (0.65 * overlap_ratio + 0.35 * total_ratio) * count_conf
            if sim > best_sim:
                best_sim = sim
                best_pose = (dtheta, dx, dy)
                best_pairs = matched_pairs

    return best_sim, best_pose[0], best_pose[1], best_pose[2], best_pairs


def similarity_to_dpfj_score(similarity: float) -> int:
    """Map similarity in [0, 1] onto dpfj's 0..0x7FFFFFFF dissimilarity scale.

    Calibrated so ``similarity >= 0.36`` (strong genuine match) maps cleanly
    below ``DEFAULT_MATCH_THRESHOLD = 2_147_483`` (~0.001 * DPFJ_PROBABILITY_ONE),
    while random/impostor similarity (< 0.24) stays well above ``5_000_000``.
    """
    s = max(0.0, min(1.0, float(similarity)))
    if s <= 0.02:
        return DPFJ_PROBABILITY_ONE
    if s >= 0.36:
        # Map [0.36, 1.0] -> [1_900_000, 0] smoothly
        frac = (1.0 - s) / (1.0 - 0.36)
        return max(0, int(round(1_900_000 * (frac ** 1.4))))
    # Map [0.02, 0.36) -> [DPFJ_PROBABILITY_ONE, 2_200_000] steeply above threshold
    frac = (0.36 - s) / (0.36 - 0.02)
    return min(DPFJ_PROBABILITY_ONE, int(round(2_200_000 + (DPFJ_PROBABILITY_ONE - 2_200_000) * (frac ** 2.6))))


def compare_fmds(fmd_a: bytes, fmd_b: bytes) -> int:
    """Return dissimilarity score in 0..DPFJ_PROBABILITY_ONE (lower = closer)."""
    pts_a = decode_fmd(fmd_a)
    pts_b = decode_fmd(fmd_b)
    sim, _dt, _dx, _dy, _pairs = _align_and_match(pts_a, pts_b)
    return similarity_to_dpfj_score(sim)


def identify_fmd(
    probe_fmd: bytes,
    gallery_fmds: Sequence[bytes],
    max_threshold: int = 2_147_483,
) -> List[Tuple[int, int]]:
    """Compare probe against gallery, returning [(index, score), ...] sorted ascending."""
    probe_pts = decode_fmd(probe_fmd)
    candidates: List[Tuple[int, int]] = []
    for idx, gfmd in enumerate(gallery_fmds):
        try:
            gpts = decode_fmd(gfmd)
        except BiometricCaptureError:
            continue
        sim, _dt, _dx, _dy, _pairs = _align_and_match(probe_pts, gpts)
        score = similarity_to_dpfj_score(sim)
        if score <= max_threshold:
            candidates.append((idx, score))
    candidates.sort(key=lambda item: item[1])
    return candidates


def merge_enrollment_fmds(
    fmds: Sequence[bytes],
    width: int = DEFAULT_IMAGE_WIDTH,
    height: int = DEFAULT_IMAGE_HEIGHT,
    dpi: int = DEFAULT_DPI,
    finger_position: int = 0,
) -> bytes:
    """Align 2..4 same-finger impressions and build a consensus ISO 19794-2 FMR."""
    decoded = [decode_fmd(blob) for blob in fmds]
    if len(decoded) < 2:
        raise BiometricCaptureError("ENROLL_NOT_READY", "At least two impressions are required for enrollment.")

    # Choose the anchor impression that maximizes total pairwise consistency with the rest
    best_anchor = 0
    best_total_sim = -1.0
    for a_idx in range(len(decoded)):
        total_sim = 0.0
        for b_idx in range(len(decoded)):
            if a_idx == b_idx:
                continue
            sim, *_ = _align_and_match(decoded[b_idx], decoded[a_idx])
            total_sim += sim
        if total_sim > best_total_sim:
            best_total_sim = total_sim
            best_anchor = a_idx

    anchor = decoded[best_anchor]
    # Cluster minutiae in anchor coordinate frame
    clusters: List[List[Minutia]] = [[m] for m in anchor]
    consistent_count = 1

    for idx, pts in enumerate(decoded):
        if idx == best_anchor:
            continue
        sim, dtheta, dx, dy, _pairs = _align_and_match(pts, anchor)
        score = similarity_to_dpfj_score(sim)
        if score > ENROLL_CONSISTENCY_MAX_SCORE:
            continue
        consistent_count += 1
        rad = math.radians(dtheta)
        c, s = math.cos(rad), math.sin(rad)
        for m in pts:
            tx = m.x * c + m.y * s + dx
            ty = -m.x * s + m.y * c + dy
            ta = (m.angle + dtheta) % 360.0
            if not (0 <= tx < width and 0 <= ty < height):
                continue
            # Match to nearest existing cluster within 10 px and 24 deg
            best_ci = -1
            best_d2 = 10.0 * 10.0
            for ci, cl in enumerate(clusters):
                cx = sum(p.x for p in cl) / len(cl)
                cy = sum(p.y for p in cl) / len(cl)
                ca = cl[0].angle
                d2 = (tx - cx) ** 2 + (ty - cy) ** 2
                if d2 <= best_d2 and _ang_diff(ta, ca) <= 24.0:
                    best_d2 = d2
                    best_ci = ci
            moved = Minutia(x=int(round(tx)), y=int(round(ty)), angle=ta, mtype=m.mtype, quality=m.quality)
            if best_ci >= 0:
                clusters[best_ci].append(moved)
            else:
                clusters.append([moved])

    min_consistent = (
        2 if len(decoded) == 2
        else (3 if len(decoded) == 3 else max(3, (len(decoded) * 2 + 2) // 3))
    )
    if consistent_count < min_consistent:
        raise BiometricCaptureError(
            "ENROLL_NOT_READY",
            "The enrollment scans did not match the same finger consistently. Place the same finger flat on each scan.",
        )

    fused: List[Minutia] = []
    for cl in clusters:
        n = len(cl)
        avg_x = int(round(sum(p.x for p in cl) / n))
        avg_y = int(round(sum(p.y for p in cl) / n))
        # Circular mean for angles
        sin_s = sum(math.sin(math.radians(p.angle)) for p in cl)
        cos_s = sum(math.cos(math.radians(p.angle)) for p in cl)
        avg_ang = (math.degrees(math.atan2(sin_s, cos_s))) % 360.0
        # Majority vote for minutia type
        types = Counter(p.mtype for p in cl)
        mtype = types.most_common(1)[0][0]
        base_q = sum(p.quality for p in cl) / n
        # Boost quality when seen in multiple scans
        boosted_q = int(round(min(100.0, base_q * (0.65 if n == 1 else 1.0) + (n - 1) * 14.0)))
        fused.append((n, boosted_q, Minutia(x=avg_x, y=avg_y, angle=avg_ang, mtype=mtype, quality=boosted_q)))

    # Prioritize multi-scan persistent minutiae, then highest quality
    fused.sort(key=lambda item: (item[0], item[1]), reverse=True)
    kept: List[Minutia] = []
    for _n, _q, m in fused:
        if any((m.x - k.x) ** 2 + (m.y - k.y) ** 2 < 7 * 7 for k in kept):
            continue
        kept.append(m)
        if len(kept) >= MAX_ENROLL_MINUTIAE:
            break

    if len(kept) < MIN_MINUTIAE_COUNT:
        raise BiometricCaptureError(
            "ENROLL_NOT_READY",
            "Not enough consistent minutiae across scans. Press the finger flat and center it on the glass.",
        )
    return encode_iso19794_2_fmd(kept, width=width, height=height, dpi=dpi, finger_position=finger_position)
