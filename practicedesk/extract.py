"""Extraction: PDF/PNG/JPEG -> per-page lines in reading order, with normalised bboxes.

Pipeline choice (see LLD/extraction.md):
  * text pages  -> `pdftotext -bbox` word boxes (exact, free, fast)
  * scanned pages / images -> render @200dpi, tesseract word boxes + confidences,
    auto-rotation (0/90/180/270) picked by recognised-word quality
Both paths converge on the same structure: lines -> segments (column cells) -> bbox in 0..1.
"""
import html
import os
import re
import subprocess

from PIL import Image
import pytesseract
from pytesseract import Output


class PermanentError(Exception):
    """Will never succeed on retry (corrupt / unsupported file)."""


class TransientError(Exception):
    """May succeed on retry (timeouts, flaky dependency)."""


GAP = 0.03          # normalised x-gap that starts a new column segment
OCR_MIN_CHARS = 40  # embedded text below this -> page is treated as scanned
LOW_CONF = 70       # mean line confidence below this is flagged for review
MAX_PAGES = int(os.environ.get("MAX_PAGES", "60"))


def sniff(data: bytes):
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    return None


def _run(cmd, timeout=120):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise TransientError(f"{cmd[0]} timed out") from e


def pdf_page_count(path):
    r = _run(["pdfinfo", path], 30)
    m = re.search(rb"Pages:\s+(\d+)", r.stdout)
    if r.returncode != 0 or not m:
        raise PermanentError("Unreadable PDF: " + r.stderr.decode("utf8", "ignore").strip().split("\n")[0][:200])
    return int(m.group(1))


def words_to_lines(words, W, H):
    """words: dicts with text,x0,y0,x1,y1 (page units), optional conf. -> lines."""
    if not words:
        return []
    for w in words:
        w["yc"] = (w["y0"] + w["y1"]) / 2
    hs = sorted(w["y1"] - w["y0"] for w in words)
    med = hs[len(hs) // 2] or 1
    words.sort(key=lambda w: (w["yc"], w["x0"]))
    rows, cur, cur_y = [], [], None
    for w in words:
        if cur and abs(w["yc"] - cur_y) > 0.6 * med:
            rows.append(cur)
            cur = []
        cur.append(w)
        cur_y = sum(x["yc"] for x in cur) / len(cur)
    if cur:
        rows.append(cur)
    lines = []
    for row in rows:
        row.sort(key=lambda w: w["x0"])
        segs, seg = [], [row[0]]
        for w in row[1:]:
            if (w["x0"] - seg[-1]["x1"]) / W > GAP:
                segs.append(seg)
                seg = []
            seg.append(w)
        segs.append(seg)
        segments = []
        for s in segs:
            confs = [w["conf"] for w in s if w.get("conf") is not None]
            segments.append({
                "text": " ".join(w["text"] for w in s),
                "bbox": [round(min(w["x0"] for w in s) / W, 4), round(min(w["y0"] for w in s) / H, 4),
                         round(max(w["x1"] for w in s) / W, 4), round(max(w["y1"] for w in s) / H, 4)],
                "conf": round(sum(confs) / len(confs), 1) if confs else None,
            })
        confs = [s["conf"] for s in segments if s["conf"] is not None]
        lines.append({
            "text": " | ".join(s["text"] for s in segments),
            "bbox": [min(s["bbox"][0] for s in segments), min(s["bbox"][1] for s in segments),
                     max(s["bbox"][2] for s in segments), max(s["bbox"][3] for s in segments)],
            "segments": segments,
            "conf": round(sum(confs) / len(confs), 1) if confs else None,
        })
    return lines


def _pdf_words(path):
    r = _run(["pdftotext", "-bbox", path, "-"], 180)
    if r.returncode != 0:
        raise PermanentError("pdftotext failed: " + r.stderr.decode("utf8", "ignore")[:200])
    out, pages = r.stdout.decode("utf8", "ignore"), []
    for pm in re.finditer(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', out, re.S):
        W, H = float(pm.group(1)), float(pm.group(2))
        ws = [{"text": html.unescape(m.group(5)), "x0": float(m.group(1)), "y0": float(m.group(2)),
               "x1": float(m.group(3)), "y1": float(m.group(4))}
              for m in re.finditer(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', pm.group(3))]
        pages.append((W, H, ws))
    return pages


def _data_words(im, psm="--psm 6"):
    d = pytesseract.image_to_data(im, config=psm, output_type=Output.DICT)
    ws = []
    for i, t in enumerate(d["text"]):
        if t.strip() and float(d["conf"][i]) >= 0:
            ws.append({"text": t.strip(), "x0": d["left"][i], "y0": d["top"][i],
                       "x1": d["left"][i] + d["width"][i], "y1": d["top"][i] + d["height"][i],
                       "conf": float(d["conf"][i])})
    return ws


def _quick_score(im):
    t = im.copy()
    t.thumbnail((1200, 1200))
    return sum(w["conf"] for w in _data_words(t) if w["conf"] > 70 and len(w["text"]) >= 3 and w["text"].isalpha())


def deskew(img, max_deg=4.0):
    """Projection-profile deskew (small angles). Returns (img, angle)."""
    import numpy as np
    g = img.convert("L")
    g.thumbnail((700, 700))
    ink = Image.fromarray(((255 - np.asarray(g)) > 60).astype("uint8") * 255)
    best, best_v = 0.0, -1.0
    for ang in np.arange(-max_deg, max_deg + 0.01, 0.25):
        r = ink.rotate(float(ang), resample=Image.BILINEAR, fillcolor=0)
        v = float(np.asarray(r, dtype="float32").sum(axis=1).var())
        if v > best_v:
            best, best_v = float(ang), v
    if abs(best) < 0.3:
        return img, 0.0
    return img.rotate(best, expand=True, resample=Image.BICUBIC, fillcolor=(255, 255, 255)), best


def ocr_image(img: Image.Image):
    """Orientation by quick scored passes, deskew, then full OCR. Returns (img_used, words, angle, skew)."""
    img = img.convert("RGB")
    scores = {a: _quick_score(img if a == 0 else img.rotate(a, expand=True)) for a in (0, 90, 180, 270)}
    angle = max(scores, key=scores.get)
    if scores[angle] <= scores[0] * 1.5:
        angle = 0
    im = img if angle == 0 else img.rotate(angle, expand=True)
    im, skew = deskew(im)
    return im, _data_words(im), angle, skew


def _ocr_page(img, page_no, pages_dir, source_label):
    im, words, angle, skew = ocr_image(img)
    W, H = im.size
    os.makedirs(pages_dir, exist_ok=True)
    im.save(os.path.join(pages_dir, f"{page_no}.png"))
    lines = words_to_lines(words, W, H)
    warns = []
    if angle:
        warns.append({"type": "rotated_page", "page": page_no, "severity": "info",
                      "message": f"Page auto-rotated by {angle} degrees before OCR."})
    if skew:
        warns.append({"type": "deskewed_page", "page": page_no, "severity": "info",
                      "message": f"Page deskewed by {skew:+.2f} degrees before OCR."})
    for ln in lines:
        if ln["conf"] is not None and ln["conf"] < LOW_CONF:
            warns.append({"type": "low_confidence_region", "page": page_no, "severity": "review",
                          "bbox": ln["bbox"], "text": ln["text"], "confidence": ln["conf"],
                          "message": "Ambiguous or handwritten region (OCR mean confidence "
                                     f"{ln['conf']}); text kept as read but NOT trusted - review against the image."})
    return {"page": page_no, "source": "ocr", "width": W, "height": H, "rotation": angle,
            "lines": lines}, warns


def extract(path: str, kind: str, pages_dir: str, progress=None):
    """Returns (pages, warnings). Raises PermanentError / TransientError."""
    pages, warnings = [], []
    if kind in ("png", "jpeg"):
        try:
            img = Image.open(path)
            img.load()
        except Exception as e:
            raise PermanentError(f"Unreadable image: {e}")
        if img.width * img.height > 40_000_000:
            raise PermanentError("Image too large (over 40 megapixels)")
        p, w = _ocr_page(img, 1, pages_dir, "image")
        return [p], w
    n = pdf_page_count(path)
    if n > MAX_PAGES:
        raise PermanentError(f"PDF has {n} pages; limit is {MAX_PAGES}")
    try:
        pw = _pdf_words(path)
    except PermanentError:
        raise
    for i in range(1, n + 1):
        W, H, ws = pw[i - 1] if i - 1 < len(pw) else (612, 792, [])
        text_chars = sum(len(w["text"]) for w in ws)
        if text_chars >= OCR_MIN_CHARS:
            pages.append({"page": i, "source": "text", "width": W, "height": H, "rotation": 0,
                          "lines": words_to_lines(ws, W, H)})
        else:
            prefix = os.path.join(pages_dir, f"raw{i}")
            os.makedirs(pages_dir, exist_ok=True)
            r = _run(["pdftoppm", "-r", "200", "-f", str(i), "-l", str(i), "-png", "-singlefile", path, prefix], 120)
            if r.returncode != 0 or not os.path.exists(prefix + ".png"):
                raise PermanentError(f"Could not rasterise page {i}")
            img = Image.open(prefix + ".png")
            img.load()
            os.remove(prefix + ".png")
            p, w = _ocr_page(img, i, pages_dir, "pdf-scan")
            pages.append(p)
            warnings += w
            if not p["lines"]:
                warnings.append({"type": "empty_page", "page": i, "severity": "review",
                                 "message": "No text recognised on this page."})
        if progress:
            progress(i, n)
    return pages, warnings
