"""Creative inspection inputs: timestamped video contact sheets and downscaled still images."""
from __future__ import annotations

import base64
import io
import re
import subprocess
from functools import lru_cache

from PIL import Image, ImageDraw

from .data import DATASET, media_paths


@lru_cache(maxsize=1)
def ffmpeg() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


@lru_cache(maxsize=None)
def video_duration_ms(rel: str) -> int:
    p = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(DATASET / rel)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr)
    if not m:
        return 0
    h, mi, s = m.groups()
    return int((int(h) * 3600 + int(mi) * 60 + float(s)) * 1000)


def _frame(rel: str, t_ms: int, width: int = 220) -> Image.Image | None:
    p = subprocess.run(
        [ffmpeg(), "-v", "error", "-ss", f"{t_ms / 1000:.3f}", "-i", str(DATASET / rel), "-frames:v", "1",
         "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
        capture_output=True,
    )
    if p.returncode != 0 or not p.stdout:
        return None
    return Image.open(io.BytesIO(p.stdout)).convert("RGB")


def fmt_ms(ms: int) -> str:
    s = ms / 1000
    m, sec = divmod(s, 60)
    return f"{int(m):02d}:{sec:04.1f}"


def _grid(tiles: list[tuple[str, Image.Image]], cols: int = 6) -> bytes:
    w = max(t.width for _, t in tiles)
    h = max(t.height for _, t in tiles) + 18
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w, rows * h), "white")
    d = ImageDraw.Draw(sheet)
    for i, (label, im) in enumerate(tiles):
        x, y = (i % cols) * w, (i // cols) * h
        sheet.paste(im, (x, y + 18))
        d.text((x + 3, y + 3), label, fill="black")
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=72)
    return buf.getvalue()


def video_sheet(rel: str, extra_ms: list[int] | None = None, max_frames: int = 18) -> tuple[bytes, list[int]]:
    """Contact sheet with a timestamp label per tile: 1 fps (thinned for long videos) + segment bounds."""
    dur = video_duration_ms(rel)
    step = 1000 if dur <= max_frames * 1000 else int(dur / max_frames)
    times = set(range(0, max(dur - 100, 1), step))
    for t in extra_ms or []:
        if 0 <= t < dur:
            times.add(min(t + 150, dur - 50))  # just inside the window start
    times = sorted(times)[: max_frames + 8]
    tiles = [(fmt_ms(t), f) for t in times if (f := _frame(rel, t)) is not None]
    cols = 6 if len(tiles) > 12 else 5
    return _grid(tiles, cols=cols), times


def image_sheet(rels: list[str]) -> bytes:
    ims = []
    for i, r in enumerate(rels):
        im = Image.open(DATASET / r).convert("RGB")
        im.thumbnail((420, 420) if len(rels) > 1 else (640, 640))
        ims.append((f"image {i + 1}", im))
    if len(ims) == 1:
        buf = io.BytesIO()
        ims[0][1].save(buf, "JPEG", quality=80)
        return buf.getvalue()
    return _grid(ims, cols=4 if len(ims) > 4 else len(ims))


def ad_media_block(ad: dict, segment_bounds_ms: list[int]) -> tuple[list[dict], dict] | None:
    """Return Claude image content blocks + a description of what they show, or None for text-only ads."""
    rels = media_paths(ad.get("media_path"))
    if not rels:
        return None
    if rels[0].lower().endswith((".mp4", ".mov", ".webm")):
        data, times = video_sheet(rels[0], segment_bounds_ms)
        info = {"kind": "video", "file": rels[0], "duration": fmt_ms(video_duration_ms(rels[0])),
                "frames_at": [fmt_ms(t) for t in times]}
    else:
        data = image_sheet(rels)
        info = {"kind": "image" if len(rels) == 1 else f"carousel of {len(rels)} images", "files": rels}
    blk = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(data).decode()}}
    return [blk], info
