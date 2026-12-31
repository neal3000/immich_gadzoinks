"""Splits a character sheet into front, back, left and right views.

Finds the full-body figures wherever they are on the sheet, skips close-ups, tells front,
back and side apart, picks the front and back that agree, and cuts each one out onto a
square image at the same scale. No network and no Immich in here; see gz_sheet_api.py.

Expects a plain backdrop. Telling front from back relies on visible skin on the face, so
masked or non-human characters may need their figures picked by hand.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

VIEWS = ("front", "back", "left", "right")


# ---------------------------------------------------------------------------
# Ids and names
# ---------------------------------------------------------------------------

# What ComfyUI appends to every file: "sheetB_6296_00001_". It starts over in each
# folder, so it identifies nothing. The " 2" is from a file manager's copy.
_COUNTER = re.compile(r"_\d{5}_(?: ?\(?\d+\)?)?$")
_ID_PART = re.compile(r"\d{3,}")


def split_name(file_name: str) -> tuple[str, str | None]:
    """("sheetB", "6296") from "sheetB_6296_00001_.png". The id is None if there isn't one."""
    stem = _COUNTER.sub("", Path(file_name).stem)
    parts = [p for p in stem.split("_") if p]
    for i in range(len(parts) - 1, -1, -1):
        if _ID_PART.fullmatch(parts[i]):
            return "_".join(parts[:i] + parts[i + 1:]) or "sheet", parts[i]
    return "_".join(parts) or "sheet", None


def generated_id(asset_id: str) -> str:
    """For a sheet without an id. From the asset, so splitting it again gives the same one."""
    return hashlib.sha1(asset_id.encode()).hexdigest()[:8]


def clean_id(value: str) -> str:
    """An id given by the user, made safe for a file name and a tag ("/" would nest the tag)."""
    value = re.sub(r"\s+", "-", value.strip())
    value = "".join(c for c in value if c.isalnum() or c in "-_")
    value = value.strip("-_")[:64]
    if not value:
        raise ValueError("the id needs at least one letter or digit")
    return value


# ---------------------------------------------------------------------------
# Finding the figures
# ---------------------------------------------------------------------------


@dataclass
class Figure:
    index: int
    box: tuple[int, int, int, int]  # x, y, w, h on the sheet
    mask: np.ndarray  # full-sheet uint8 mask, 0/255
    others: list = field(default_factory=list)  # boxes of everything else on the sheet
    torso: float = 0.0  # torso width / figure height
    face: float = 0.0  # share of the head that is skin coloured
    facing: str = ""  # which way the nose points in the picture
    kind: str = ""  # front, back or side
    uneven: float = 0.0  # share of a front view's upper body with no match on its other side


def decode(data: bytes) -> np.ndarray:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError("this file can't be read as an image (PNG, JPEG and WebP work)")
    if img.dtype != np.uint8:
        img = (img / 257).astype(np.uint8)
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        a = img[:, :, 3:].astype(np.float32) / 255
        img = (img[:, :, :3] * a + 245 * (1 - a)).astype(np.uint8)
    return img


def encode(img: np.ndarray) -> bytes:
    return cv2.imencode(".png", img)[1].tobytes()


def _fill_holes(mask):
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    out = np.zeros_like(mask)
    cv2.drawContours(out, contours, -1, 255, -1)
    return out


def _seed_mask(img, sensitivity=1.0):
    """Pixels clearly unlike the plain backdrop. Soft grey shadows are left out."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    h = img.shape[0]
    b = max(4, h // 100)
    border = np.concatenate([
        lab[:b].reshape(-1, 3), lab[-b:].reshape(-1, 3),
        lab[:, :b].reshape(-1, 3), lab[:, -b:].reshape(-1, 3),
    ])
    bg = np.median(border, axis=0)
    chroma = np.hypot(lab[:, :, 1] - bg[1], lab[:, :, 2] - bg[2])
    light = np.abs(lab[:, :, 0] - bg[0])
    # On a dark backdrop shadows hardly show, and dark clothes and hair are only a little different.
    min_chroma, min_light = (6, 12) if bg[0] < 100 else (11, 85)
    fg = (chroma > min_chroma / sensitivity) | (light > min_light / sensitivity)
    return fg.astype(np.uint8) * 255


def _joined(img, sensitivity):
    h = img.shape[0]
    seed = cv2.morphologyEx(_seed_mask(img, sensitivity), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    k = max(3, h // 140) | 1
    return cv2.morphologyEx(seed, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))


def find_figures(img, sensitivity=1.0, min_height=0.7) -> list[Figure]:
    """Every full-body figure, measured and classified, numbered from 1 in reading order."""
    h = img.shape[0]
    n, labels, stats, _ = cv2.connectedComponentsWithStats(_joined(img, sensitivity))
    parts = [(i, *(int(v) for v in stats[i])) for i in range(1, n) if stats[i][3] > h * 0.15]
    whole = []
    for i, x, y, bw, bh, _ in parts:
        comp = labels[y:y + bh, x:x + bw] == i
        # A bust or limb close-up ends in a straight, wide cut at a panel edge.
        band = max(2, bh // 200)
        cut = max(comp[-band:].any(axis=0).mean(), comp[:band].any(axis=0).mean())
        # Shoes seen from the side are most of a narrow figure's width too, but little next to its height.
        if bh / bw > 0.9 and (cut < 0.55 or cut * bw < bh * 0.2):
            whole.append((i, x, y, bw, bh))
    if not whole:
        return []
    tallest = max(p[4] for p in whole)
    whole = [p for p in whole if p[4] >= tallest * min_height]
    whole.sort(key=lambda p: (round((p[2] + p[4] / 2) / (tallest * 0.6)), p[1]))
    figs = []
    for idx, (i, x, y, bw, bh) in enumerate(whole, 1):
        mask = _fill_holes(((labels == i) * 255).astype(np.uint8))
        figs.append(Figure(idx, (x, y, bw, bh), mask, [p[1:5] for p in parts if p[0] != i]))
    for f in figs:
        _measure(img, f)
    _classify(figs)
    for f in figs:
        if f.kind == "front":
            f.uneven = _unevenness(img, f)
        elif f.kind == "side":
            f.facing = _toes(f) or f.facing
    return figs


def figure_from_box(img, box, figs: list[Figure]) -> Figure:
    """A figure the user outlined, for when it wasn't found or was cut wrongly."""
    H, W = img.shape[:2]
    x, y, w, h = (int(round(v)) for v in box)
    x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
    if x1 - x0 < 16 or y1 - y0 < 16:
        raise ValueError("a box is too small or outside the image")
    inside = np.zeros((H, W), np.uint8)
    inside[y0:y1, x0:x1] = _fill_holes(_joined(img, 1.0)[y0:y1, x0:x1].copy())
    if not inside.any():
        inside[y0:y1, x0:x1] = 255
    return Figure(0, (x0, y0, x1 - x0, y1 - y0), inside)


def _skin(img):
    ycc = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
    return cv2.inRange(ycc, (50, 134, 77), (255, 180, 130)) > 0


def _measure(img, fig):
    x, y, w, h = fig.box
    m = fig.mask[y:y + h, x:x + w] > 0
    s = _skin(img[y:y + h, x:x + w]) & m
    rows = m[int(h * .20):int(h * .48)].sum(axis=1)
    fig.torso = float(np.median(rows)) / h
    head, hs = m[:int(h * .13)], s[:int(h * .13)]
    fig.face = float(hs.sum() / max(1, head.sum()))
    if hs.any() and head.any():
        fig.facing = "right" if np.nonzero(hs)[1].mean() > np.nonzero(head)[1].mean() else "left"


def _toes(fig) -> str:
    """Which way the feet point in a side view, or "" if they don't show, as under a long dress.
    Works when skin and hair are the same colour, such as on a wooden figure."""
    x, y, w, h = fig.box
    m = fig.mask[y:y + h, x:x + w] > 0
    legs = np.nonzero(m[int(h * .80):int(h * .88)].any(axis=0))[0]
    feet = np.nonzero(m[int(h * .93):].any(axis=0))[0]
    if not legs.size or not feet.size:
        return ""
    lean = ((legs.min() - feet.min()) - (feet.max() - legs.max())) / h
    return "" if abs(lean) < 0.02 else "left" if lean > 0 else "right"


def _unevenness(img, fig):
    """How much of the head and chest has nothing of a similar colour at about the same
    place on the other side. Finds what the outline can't show, such as a braid lying in
    front of one shoulder. Allowing for small shifts ignores shading and a tilted head."""
    x, y, w, h = fig.box
    W, top, reach = max(8, round(w * 400 / h)), 133, 8
    small = cv2.resize(img[y:y + h, x:x + w], (W, 400), interpolation=cv2.INTER_AREA)[:top]
    m = cv2.resize(fig.mask[y:y + h, x:x + w], (W, 400), interpolation=cv2.INTER_AREA)[:top] > 127
    lab = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32), (0, 0), 2)
    lab[:, :, 0] *= 0.5  # light from one side is not a difference
    pad = ((reach, reach), (W, W))
    other, other_m = np.pad(lab[:, ::-1], (*pad, (0, 0))), np.pad(m[:, ::-1], pad)
    steps = range(-reach, reach + 1, 2)
    scores = []
    # The body is rarely centred in its box, so try each way of laying one half on the other.
    for off in range(-int(W * .3), int(W * .3) + 1, 2):
        if (m & other_m[reach:reach + top, W + off:2 * W + off]).sum() < m.sum() * 0.8:
            continue
        nearest = np.full(m.shape, np.inf, np.float32)
        for dy in steps:
            for dx in steps:
                at = (slice(reach + dy, reach + dy + top), slice(W + off + dx, 2 * W + off + dx))
                d = np.linalg.norm(lab - other[at], axis=2)
                nearest = np.minimum(nearest, np.where(other_m[at], d, np.inf))
        both = m & np.isfinite(nearest)
        scores.append(float((nearest[both] > 24).mean()))
    return min(scores, default=0.0)


def _classify(figs):
    widest = max(f.torso for f in figs)
    for f in figs:
        if f.torso < widest * 0.78:
            f.kind = "side"
    flat = sorted((f for f in figs if not f.kind), key=lambda f: f.face)
    if not flat:
        return
    cut = 0.2
    if len(flat) > 1:  # split at the biggest jump in visible face
        gaps = [b.face - a.face for a, b in zip(flat, flat[1:])]
        g = int(np.argmax(gaps))
        if gaps[g] > 0.08:
            cut = (flat[g].face + flat[g + 1].face) / 2
    for f in flat:
        f.kind = "front" if f.face > cut else "back"


def _shape(fig, flip=False):
    x, y, w, h = fig.box
    H = 256
    m = cv2.resize(fig.mask[y:y + h, x:x + w], (max(1, round(w * H / h)), H), interpolation=cv2.INTER_AREA) > 127
    if flip:
        m = m[:, ::-1]
    m = m[:, :768]
    legs = np.nonzero(m[int(H * .5):])[1]  # align on the lower body, not on the hair
    out = np.zeros((H, 768), bool)
    left = 384 - int(round((legs.min() + legs.max()) / 2)) if legs.size else 384 - m.shape[1] // 2
    left = min(max(left, 0), 768 - m.shape[1])
    out[:, left:left + m.shape[1]] = m
    return out


def _iou(a, b):
    return float((a & b).sum() / max(1, (a | b).sum()))


def is_asymmetric(front: Figure) -> bool:
    """Hair or a prop on one side: a flipped side view would contradict the others."""
    top = 256 // 3
    return front.uneven > 0.05 or _iou(_shape(front)[:top], _shape(front, True)[:top]) < 0.85


@dataclass
class View:
    figure: Figure
    mirrored: bool = False


def choose_views(figs: list[Figure], mirror=True) -> tuple[dict[str, View], list[str]]:
    """The best figure for each view, and anything worth telling the user."""
    warnings: list[str] = []
    fronts, backs, sides = ([f for f in figs if f.kind == k] for k in ("front", "back", "side"))
    front, back = (fronts or [None])[0], (backs or [None])[0]
    if fronts and backs:
        # Seen from behind, the outline is the mirror image of the front. Comparing them
        # avoids pairing, say, a left-ponytail front with a right-ponytail back.
        _, front, back = max(((_iou(_shape(f), _shape(b, True)), f, b) for f in fronts for b in backs),
                             key=lambda t: t[0])
    views: dict[str, View] = {}
    if front:
        views["front"] = View(front)
    if back:
        views["back"] = View(back)
    # Facing picture-right shows the character's own right side.
    # The narrowest is the truest profile; a wider one is turned partly to or from the viewer.
    for s in sorted(sides, key=lambda f: f.torso):
        views.setdefault("right" if s.facing == "right" else "left", View(s))
    for name, other in (("left", "right"), ("right", "left")):
        if name in views or other not in views or views[other].mirrored:
            continue
        if not mirror:
            continue
        if front and is_asymmetric(front):
            warnings.append(f"There is no {name} view, and the character isn't symmetrical, so none was made by flipping. "
                            f"To flip the {other} one anyway, choose the figures with views.")
        else:
            views[name] = View(views[other].figure, mirrored=True)
            warnings.append(f"The {name} view is a flipped copy of the {other} one.")
    for name in ("front", "back"):
        if name not in views:
            warnings.append(f"No {name} view was found.")
    if not sides:
        warnings.append("No side view was found.")
    return {v: views[v] for v in VIEWS if v in views}, warnings


# ---------------------------------------------------------------------------
# Cutting them out
# ---------------------------------------------------------------------------


class Matte:
    """Background removal with IS-Net on the CPU. The GPU is left to ComfyUI."""

    URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/isnet-general-use.onnx"
    SHA256 = "60920e99c45464f2ba57bee2ad08c919a52bbf852739e96947fbb4358c0d964a"
    PASSES = 8

    def __init__(self, log=print):
        import onnxruntime as ort

        options = ort.SessionOptions()
        # Half the cores, so Immich stays responsive while a sheet is being cut.
        options.intra_op_num_threads = int(os.environ.get("GZ_SHEET_THREADS") or max(1, (os.cpu_count() or 2) // 2))
        self.session = ort.InferenceSession(str(self._model(log)), options, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name

    @classmethod
    def _model(cls, log) -> Path:
        import requests

        path = Path(os.environ.get("HF_HOME", "/models")) / "isnet-general-use.onnx"
        if path.exists():
            return path
        log("sheet: downloading the background removal model (170 MB, first time only)")
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        digest = hashlib.sha256()
        with requests.get(cls.URL, stream=True, timeout=60) as r, open(part, "wb") as out:
            r.raise_for_status()
            for chunk in r.iter_content(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != cls.SHA256:
            part.unlink()
            raise RuntimeError("the background removal model didn't download correctly")
        part.replace(path)
        return path

    def _once(self, bgr):
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        x = cv2.resize(rgb, (1024, 1024), interpolation=cv2.INTER_AREA).astype(np.float32)
        x = (x / max(float(x.max()), 1e-6) - 0.5).transpose(2, 0, 1)[None]
        y = self.session.run(None, {self.input: x})[0][0, 0]
        y = (y - y.min()) / max(float(y.max() - y.min()), 1e-6)
        return (cv2.resize(y, (bgr.shape[1], bgr.shape[0]), interpolation=cv2.INTER_LINEAR) * 255).astype(np.uint8)

    def __call__(self, crop, step=lambda: None):
        """White clothes on a white backdrop are often missed in a single pass, and what is
        missed changes with contrast and framing. Merge several passes."""
        h, w = crop.shape[:2]
        edges = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]])
        # Darker brings out white on white, lighter brings out black on black.
        gamma = 0.45 if np.median(edges) < 100 else 5
        toned = ((crop.astype(np.float32) / 255) ** gamma * 255).astype(np.uint8)
        side = max(0, (h - w) // 6)
        passes = []
        for src in (crop, toned):
            for pad in (0, side):
                for flip in (False, True):
                    x = cv2.copyMakeBorder(src, 0, 0, pad, pad, cv2.BORDER_REPLICATE)
                    m = self._once(x[:, ::-1].copy() if flip else x)
                    m = m[:, ::-1] if flip else m
                    passes.append(m[:, pad:pad + w])
                    step()
        total, tight = np.max(passes, axis=0), np.percentile(passes, 25, axis=0)
        # Merging also widens the outline, which shows as a pale halo around dark hair.
        # Where the nearest coloured pixel is dark, trust the tighter passes instead.
        seed = _seed_mask(crop)
        if seed.any() and not seed.all():
            _, near = cv2.distanceTransformWithLabels(255 - seed, cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
            light = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)[:, :, 0]
            table = np.full(near.max() + 1, 255, np.uint8)
            table[near[seed > 0]] = cv2.erode(light, np.ones((21, 21), np.uint8))[seed > 0]
            pale = (seed == 0) & (light > 150)
            total = np.where(pale & (table[near] < 85), np.minimum(total, tight), total)
        # Steepen the edge so faint haze (floor shadow) goes and half-found cloth stays.
        return np.clip((total.astype(np.float32) - 60) * 255 / 120, 0, 255).astype(np.uint8)


def _crop_area(img, fig):
    """Pad generously (pale shoes or clothes can fall outside the box), but stop halfway
    to the next thing on the sheet."""
    x, y, w, h = fig.box
    p = int(h * (0.12 if fig.index else 0.04))  # a box the user drew is where they want it
    x0, y0, x1, y1 = x - p, y - p, x + w + p, y + h + p
    for ox, oy, ow, oh in fig.others:
        if oy < y + h and oy + oh > y:
            if ox >= x + w:
                x1 = min(x1, (x + w + ox) // 2)
            elif ox + ow <= x:
                x0 = max(x0, (ox + ow + x) // 2)
        elif ox < x + w and ox + ow > x:
            if oy >= y + h:
                y1 = min(y1, (y + h + oy) // 2)
            else:
                y0 = max(y0, (oy + oh + y) // 2)
    return max(0, x0), max(0, y0), min(img.shape[1], x1), min(img.shape[0], y1)


def _cut_out(img, fig, matte, step):
    """The figure and its alpha, trimmed to it."""
    x0, y0, x1, y1 = _crop_area(img, fig)
    crop, rough = img[y0:y1, x0:x1], fig.mask[y0:y1, x0:x1]
    alpha = matte(crop, step)
    # Keep only the piece that is this figure, not slivers of a neighbour.
    n, lab = cv2.connectedComponents((alpha > 40).astype(np.uint8))
    if n > 1:
        overlap = np.bincount(lab[rough > 0], minlength=n)
        overlap[0] = 0
        keep = cv2.dilate((lab == overlap.argmax()).astype(np.uint8), np.ones((5, 5), np.uint8))
        alpha = np.where(keep > 0, alpha, 0).astype(np.uint8)
    ys, xs = np.nonzero(alpha > 100)
    if not ys.size:
        raise ValueError("nothing was left after removing the background")
    area = (slice(ys.min(), ys.max() + 1), slice(xs.min(), xs.max() + 1))
    return crop[area], alpha[area]


def _compose(crop, alpha, scale, canvas, background):
    c, a = crop.astype(np.float32), alpha.astype(np.float32) / 255
    if scale != 1:
        size = (max(1, round(c.shape[1] * scale)), max(1, round(c.shape[0] * scale)))
        interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
        c = np.clip(cv2.resize(c, size, interpolation=interp), 0, 255)
        a = np.clip(cv2.resize(a, size, interpolation=interp), 0, 1)
    h, w = a.shape
    top, left = (canvas - h) // 2, (canvas - w) // 2
    area = (slice(top, top + h), slice(left, left + w))
    if background == "transparent":
        out = np.zeros((canvas, canvas, 4), np.uint8)
        out[area] = np.dstack([c, a * 255]).round().astype(np.uint8)
        return out
    out = np.full((canvas, canvas, 3), {"white": 255, "gray": 200}[background], np.float32)
    out[area] = c * a[..., None] + out[area] * (1 - a[..., None])
    return out.round().astype(np.uint8)


def render(img, views: dict[str, View], matte, background="gray", size: int | None = None,
           step=lambda: None) -> dict[str, np.ndarray]:
    """Each view on a square canvas, all at one scale. `size` is in pixels; None keeps the
    sheet's own resolution. `step` is called Matte.PASSES times per different figure."""
    cut: dict[tuple, tuple] = {}
    for v in views.values():
        if v.figure.box not in cut:
            cut[v.figure.box] = _cut_out(img, v.figure, matte, step)
    # Views normally share one scale already. Only even them out if clearly different.
    top = max(a.shape[0] for _, a in cut.values())
    even = {k: top / a.shape[0] if a.shape[0] < top * 0.9 else 1.0 for k, (_, a) in cut.items()}
    span = max(max(a.shape) * even[k] for k, (_, a) in cut.items()) * 1.1
    canvas = size or int(np.ceil(span))
    fit = canvas / span if size else 1.0
    out = {}
    for name, v in views.items():
        picture = _compose(*cut[v.figure.box], even[v.figure.box] * fit, canvas, background)
        out[name] = picture[:, ::-1].copy() if v.mirrored else picture
    return out


def distinct_figures(views: dict[str, View]) -> int:
    return len({v.figure.box for v in views.values()})


_matte: Matte | None = None
_matte_lock = threading.Lock()


def get_matte(log=print) -> Matte:
    global _matte
    with _matte_lock:
        if _matte is None:
            _matte = Matte(log)
        return _matte


def release_matte():
    """The loaded model takes several hundred MB, so it isn't kept between jobs."""
    global _matte
    with _matte_lock:
        _matte = None
