"""A photobook: a curated series laid out on pages and handed to a printer as a PDF.

A book is an exhibition with a different end. Choosing a theme, curating, ordering
and writing work the same way. Only the last step changes. The works go onto pages
instead of walls:

    page        what a picture becomes on the page: placed inside the margins,
                printed to the edge (full bleed) or across two facing pages (spread)
    plan        the book page by page. It opens with a title page and the statement,
                has a page for each chapter, then the pictures in order, and ends
                with an index and the biography. The count is padded to a multiple of 4.
    print       an interior PDF with bleed on every page and a TrimBox the printer can
                read, plus the front cover as its own PDF

The spine and the back cover depend on the paper and the page count. Only the printer
knows those, so they are left to the printer's template.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

from . import editing, imaging, retouch, submission
from .context import Ctx

GOOD_DPI = 300           # what a book printer asks for
MIN_DPI = 200            # below this a page held in the hand looks soft
LAYOUTS = ("fit", "full", "spread")
LAYOUT_ZH = {"fit": "置中留白", "full": "滿版", "spread": "跨頁"}
CAPTIONS = ("index", "page", "none")
PANORAMA = 1.7           # a picture this much wider than a page goes across two pages by default
INDEX_ENTRY_CM = 2.5     # room one entry of the index takes
CAPTION_CM = 1.6         # room kept under a picture when its caption is printed on the page
PREVIEW_DPI = 72         # screen previews: sharp enough to read the text when a spread is opened large


# -------------------------------------------------------------------- geometry


def geometry(spec: dict) -> dict:
    """The page in centimetres: trim size, bleed on every side, margin, and the room kept for a caption."""
    return {"w": spec["book_w"], "h": spec["book_h"], "bleed": spec["bleed_mm"] / 10, "margin": spec["margin_mm"] / 10,
            "cap": CAPTION_CM if spec["captions"] == "page" else 0.0}  # fmt: skip


def _shape(width, height, recipe) -> tuple[float, float]:
    w, h = float(width or 0), float(height or 0)
    crop = (recipe or {}).get("crop") or {}
    if crop:
        w *= max(crop.get("right", 1) - crop.get("left", 0), 0.01)
        h *= max(crop.get("bottom", 1) - crop.get("top", 0), 0.01)
    return w, h


def auto_layout(w: float, h: float, spec: dict) -> str:
    """Inside the margins, unless it is a panorama with the pixels to cross the gutter."""
    if w <= 0 or h <= 0:
        return "fit"
    g = geometry(spec)
    if w / h >= PANORAMA * g["w"] / g["h"] and _cover_dpi(w, h, 2 * g["w"] + 2 * g["bleed"], g["h"] + 2 * g["bleed"])[0] >= MIN_DPI:
        return "spread"
    return "fit"


def _cover_dpi(w: float, h: float, area_w: float, area_h: float) -> tuple[float, float]:
    """Dots per inch and the share cut away when a picture fills an area (cm) completely."""
    s = max(area_w / w, area_h / h)  # centimetres per pixel
    return 2.54 / s, 1.0 - (area_w * area_h) / (w * h * s * s)


def fit_box(spec: dict, w: float, h: float) -> tuple[float, float, float, float]:
    """Where a picture placed inside the margins sits on the page: (left, top, width, height) in cm from the trim corner."""
    g = geometry(spec)
    bw, bh = g["w"] - 2 * g["margin"], g["h"] - 2 * g["margin"] - g["cap"]
    if w / h > bw / bh:
        pw, ph = bw, bw * h / w
    else:
        pw, ph = bh * w / h, bh
    return g["margin"] + (bw - pw) / 2, g["margin"] + (bh - ph) / 2, pw, ph


def print_info(width, height, recipe, spec: dict, layout: str | None = None) -> dict:
    """What a picture becomes on the page, in the same shape as a frame's print info."""
    w, h = _shape(width, height, recipe)
    if w <= 0 or h <= 0:
        return {"orientation": "landscape", "pixels": [0, 0], "dpi": 0, "trim": 0.0, "level": "low", "allowed": True, "layout": "fit", "auto": True}
    auto = layout not in LAYOUTS
    lay = auto_layout(w, h, spec) if auto else layout
    g = geometry(spec)
    if lay == "fit":
        _, _, pw, _ = fit_box(spec, w, h)
        dpi, trim = w / (pw / 2.54), 0.0
    else:
        span = 2 * g["w"] if lay == "spread" else g["w"]
        dpi, trim = _cover_dpi(w, h, span + 2 * g["bleed"], g["h"] + 2 * g["bleed"])
    return {
        "orientation": "portrait" if h > w * 1.02 else "landscape",
        "pixels": [round(w), round(h)],
        "dpi": round(dpi),
        "trim": round(max(trim, 0.0), 3),
        "level": "ok" if dpi >= GOOD_DPI else "soft" if dpi >= MIN_DPI else "low",
        "allowed": True,
        "layout": lay,
        "auto": auto,
    }


# ------------------------------------------------------------------------ plan


def _rows(ctx: Ctx, x: dict) -> list[dict]:
    """The works in reading order, with just what the pages need."""
    rows = ctx.db.all(
        "SELECT w.photo_id, w.chapter, w.title, w.description, w.use_edit, w.layout, p.path, p.filename, p.width, p.height, "
        "(SELECT e.recipe FROM edits e WHERE e.photo_id=p.id) recipe "
        "FROM exhibition_works w JOIN photos p ON p.id=w.photo_id WHERE w.exhibition_id=? AND w.role='work' "
        "ORDER BY w.chapter, w.position, w.photo_id",
        (x["id"],),
    )
    out = []
    for no, r in enumerate(rows, 1):
        d = dict(r)
        recipe = json.loads(d["recipe"]) if d["recipe"] else {}
        d["use_edit"] = bool(d["use_edit"]) and bool(recipe)
        d["recipe"] = recipe if d["use_edit"] else {}
        d["no"] = no
        d["print"] = print_info(d["width"], d["height"], d["recipe"], x["spec"], d["layout"])
        out.append(d)
    return out


def _words(x: dict) -> dict:
    cur, profile, spec = x["curation"] or {}, x["profile"] or {}, x["spec"]
    return {"title": cur.get("title") or (x["theme"] or {}).get("title") or x["name"], "name": x["name"], "author": spec["author"],
            "statement": profile.get("statement") or cur.get("statement", ""), "bio": profile.get("bio", ""),
            "chapters": cur.get("chapters") or []}  # fmt: skip


def per_index_page(spec: dict) -> int:
    g = geometry(spec)
    return max(int((g["h"] - 2 * g["margin"] - 1.2) // INDEX_ENTRY_CM), 1)


def plan(ctx: Ctx, x: dict, rows: list[dict] | None = None) -> dict:
    """The book page by page. Page 1 is a right-hand page; a spread starts on a left-hand (even) page."""
    spec = x["spec"]
    rows = _rows(ctx, x) if rows is None else rows
    words = _words(x)
    pages: list[dict] = [{"kind": "title"}, {"kind": "statement"} if words["statement"] else {"kind": "blank"}]
    used = sorted({r["chapter"] for r in rows})
    named = len(used) > 1 and words["chapters"]
    last, moved = None, []
    for r in rows:
        if named and r["chapter"] != last:
            ch = words["chapters"][r["chapter"]] if 0 <= r["chapter"] < len(words["chapters"]) else {}
            pages.append({"kind": "chapter", "chapter": r["chapter"], "ix": used.index(r["chapter"]) + 1,
                          "title": ch.get("title", ""), "idea": ch.get("idea", "")})  # fmt: skip
        last = r["chapter"]
        lay = r["print"]["layout"]
        if lay == "spread" and (len(pages) + 1) % 2 == 1:
            pages.append({"kind": "blank", "why": "spread", "before": r["no"]})
            moved.append(r["no"])
        r["page"] = len(pages) + 1
        pages.append({"kind": "photo", "photo_id": r["photo_id"], "no": r["no"], "layout": lay, "half": 0})
        if lay == "spread":
            pages.append({"kind": "photo", "photo_id": r["photo_id"], "no": r["no"], "layout": lay, "half": 1})
    if spec["captions"] == "index" and rows:
        per = per_index_page(spec)
        for k in range(0, len(rows), per):
            pages.append({"kind": "index", "from": k, "to": min(k + per, len(rows)), "first": k == 0})
    if words["bio"]:
        pages.append({"kind": "about"})
    padded = 0
    while len(pages) % 4:
        pages.append({"kind": "blank", "why": "pad"})
        padded += 1
    for n, p in enumerate(pages, 1):
        p["n"] = n
    cover = next((r for r in rows if r["photo_id"] == spec.get("cover_id")), rows[0] if rows else None)
    return {"pages": pages, "rows": rows, "words": words, "padded": padded, "moved": moved, "cover": cover}


def label(p: dict) -> str:
    k = p["kind"]
    if k == "photo":
        return f"第 {p['no']} 張・{LAYOUT_ZH[p['layout']]}" + ("（左半）" if p["layout"] == "spread" and p["half"] == 0 else "（右半）" if p["layout"] == "spread" else "")
    if k == "chapter":
        return f"章節：{p['title']}"
    if k == "blank":
        return "空白頁（讓跨頁從左頁開始）" if p.get("why") == "spread" else "空白頁（補成 4 的倍數）" if p.get("why") == "pad" else "空白頁"
    return {"title": "書名頁", "statement": "創作自述", "index": "作品索引", "about": "關於作者"}.get(k, k)


def summary(ctx: Ctx, x: dict) -> dict:
    """What the book page shows: every page in order, and a fingerprint so previews refresh when anything changes."""
    from . import poster

    b = plan(ctx, x)
    pages = [{"n": p["n"], "kind": p["kind"], "photo_id": p.get("photo_id"), "half": p.get("half"), "layout": p.get("layout"),
              "label": label(p)} for p in b["pages"]]  # fmt: skip
    rev_of = [b["pages"], x["spec"], b["words"], [(r["photo_id"], r["title"], r["description"], r["recipe"]) for r in b["rows"]]]
    rev = hashlib.sha1(json.dumps(rev_of, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:12]
    cover = b["cover"]
    g = geometry(x["spec"])
    return {"pages": pages, "count": len(pages), "padded": b["padded"], "moved": b["moved"], "rev": rev,
            "cover_id": cover["photo_id"] if cover else None, "size": [g["w"], g["h"]], "bleed_mm": x["spec"]["bleed_mm"],
            "fonts": poster.find_fonts()[0] is not None}  # fmt: skip


# ---------------------------------------------------------------------- render


def _picture(ctx: Ctx, r: dict, preview: bool) -> Image.Image:
    if preview:
        im, _ = imaging.load_image(ctx.preview(r["photo_id"], 1024))
    else:
        im, _ = imaging.load_image(Path(r["path"]))
    if r["use_edit"]:
        im = editing.render(im, retouch.load(ctx, r["photo_id"])["recipe"])
    return submission.to_srgb(im).convert("RGB")


def _fill(im: Image.Image, w: int, h: int) -> Image.Image:
    """Scaled to cover w×h completely, the same amount cut from both sides."""
    s = max(w / im.width, h / im.height)
    nw, nh = max(round(im.width * s), w), max(round(im.height * s), h)
    out = im.resize((nw, nh), Image.Resampling.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    return out.crop((left, top, left + w, top + h))


class _Page:
    """One page as pixels, with the trim corner as origin and measurements in centimetres."""

    def __init__(self, spec: dict, dpi: float, wide: float = 1.0):
        from . import poster

        self.g = geometry(spec)
        self.u = dpi / 2.54
        self.pal = poster.STYLES.get(spec["paper"], poster.STYLES["light"])
        self.size = (round((self.g["w"] * wide + 2 * self.g["bleed"]) * self.u), round((self.g["h"] + 2 * self.g["bleed"]) * self.u))
        self.im = Image.new("RGB", self.size, self.pal["paper"])
        self.draw = ImageDraw.Draw(self.im)
        self.regular, self.heavy = poster.find_fonts()

    def px(self, cm: float) -> int:
        return round(cm * self.u)

    def at(self, x: float, y: float) -> tuple[int, int]:
        return self.px(x + self.g["bleed"]), self.px(y + self.g["bleed"])

    def font(self, cm: float, heavy: bool = False):
        from . import poster

        face = self.heavy if heavy else self.regular
        return poster._font(face, cm * self.u) if face else None

    def text(self, x: float, y: float, s: str, cm: float, *, heavy=False, muted=False, width: float | None = None, lines=1, lead=1.7,
             anchor_right=False) -> float:  # fmt: skip
        """Writes wrapped text from (x, y); returns the y below it. Nothing is drawn without a Chinese font."""
        from . import poster

        f = self.font(cm, heavy)
        if f is None or not s:
            return y
        width = width if width is not None else self.g["w"] - x - self.g["margin"]
        colour = self.pal["muted"] if muted else self.pal["ink"]
        for t in poster.wrap(self.draw, s, f, width * self.u, lines):
            px, py = self.at(x, y)
            if anchor_right:
                px -= round(self.draw.textlength(t, font=f))
            self.draw.text((px, py), t, font=f, fill=colour)
            y += cm * lead
        return y

    def title_size(self, s: str, cm: float, width: float) -> float:
        f = self.font(cm, True)
        while f is not None and cm > 0.3 and self.draw.textlength(s, font=f) > width * self.u:
            cm *= 0.92
            f = self.font(cm, True)
        return cm

    def folio(self, n: int) -> None:
        g = self.g
        right = n % 2 == 1
        x = g["w"] - g["margin"] if right else g["margin"]
        self.text(x, g["h"] - g["margin"] * 0.55, str(n), 0.24, muted=True, width=3, anchor_right=right)


def _text_page(pg: _Page, p: dict, b: dict, spec: dict) -> None:
    g, words = pg.g, b["words"]
    m, inner = g["margin"], g["w"] - 2 * g["margin"]
    k = p["kind"]
    if k == "title":
        size = pg.title_size(words["title"], min(1.0, g["w"] / 22), inner)
        y = g["h"] * 0.38
        if words["name"] and words["name"] != words["title"]:
            pg.text(m, y - 0.9, words["name"], 0.32, muted=True, width=inner)
        y = pg.text(m, y, words["title"], size, heavy=True, width=inner, lead=1.4)
        pg.text(m, y + 0.3, words["author"], 0.42, width=inner)
    elif k == "statement":
        pg.text(m, g["h"] * 0.3, words["statement"], 0.36, width=inner * 0.86, lines=40, lead=1.9)
    elif k == "chapter":
        y = g["h"] * 0.55
        pg.text(m, y - 1.0, f"{p['ix']:02d}", 0.34, muted=True)
        y = pg.text(m, y, p["title"], pg.title_size(p["title"], 0.7, inner), heavy=True, width=inner, lead=1.5)
        pg.text(m, y + 0.2, p["idea"], 0.32, muted=True, width=inner * 0.8, lines=6, lead=1.8)
    elif k == "index":
        y = m
        if p["first"]:
            y = pg.text(m, y, "作品索引", 0.5, heavy=True) + 0.5
        page_of = {r["photo_id"]: r["page"] for r in b["rows"]}
        for r in b["rows"][p["from"] : p["to"]]:
            head = f"{r['no']:02d}　{r['title'] or '未命名'}"
            pg.text(g["w"] - m, y, f"p. {page_of[r['photo_id']]}", 0.3, muted=True, width=3, anchor_right=True)
            top = pg.text(m, y, head, 0.36, heavy=True, width=inner - 2.2, lead=1.6)
            bottom = pg.text(m, top + 0.05, r["description"] or "", 0.27, muted=True, width=inner - 2.2, lines=3, lead=1.7)
            y = max(bottom, top) + 0.45
        pg.folio(p["n"])
    elif k == "about":
        y = pg.text(m, m + 1.0, "關於作者", 0.5, heavy=True) + 0.5
        if words["author"]:
            y = pg.text(m, y, words["author"], 0.38, heavy=True) + 0.2
        pg.text(m, y, words["bio"], 0.32, width=inner * 0.86, lines=40, lead=1.9)


def render_page(ctx: Ctx, x: dict, b: dict, n: int, dpi: float, preview: bool, cache: dict | None = None) -> Image.Image:
    """Page n (1-based) with its bleed, at the given resolution. `cache` keeps a spread's picture for its second half."""
    spec = x["spec"]
    p = b["pages"][n - 1]
    pg = _Page(spec, dpi)
    g = pg.g
    if p["kind"] != "photo":
        _text_page(pg, p, b, spec)
        return pg.im
    r = next(r for r in b["rows"] if r["photo_id"] == p["photo_id"])
    cache = {} if cache is None else cache
    key = (r["photo_id"], preview)
    if key not in cache:
        cache.clear()
        cache[key] = _picture(ctx, r, preview)
    im = cache[key]
    if p["layout"] == "full":
        pg.im.paste(_fill(im, *pg.size), (0, 0))
    elif p["layout"] == "spread":
        whole = pg.px(g["w"]) + pg.size[0], pg.size[1]
        wide = _fill(im, *whole)
        left = 0 if p["half"] == 0 else pg.px(g["w"])  # the right half starts at the gutter, less its own bleed
        pg.im.paste(wide.crop((left, 0, left + pg.size[0], pg.size[1])), (0, 0))
    else:
        lx, ty, pw, ph = fit_box(spec, im.width, im.height)
        size = (max(pg.px(pw), 1), max(pg.px(ph), 1))
        pg.im.paste(im.resize(size, Image.Resampling.LANCZOS), pg.at(lx, ty))
        if spec["captions"] == "page":
            y = pg.text(lx, ty + ph + 0.35, r["title"] or "", 0.3, heavy=True, width=pw)
            pg.text(lx, y, r["description"] or "", 0.24, muted=True, width=pw, lines=2, lead=1.6)
        if spec["captions"] == "index":
            pg.folio(n)
    return pg.im


def render_cover(ctx: Ctx, x: dict, b: dict, dpi: float, preview: bool) -> Image.Image:
    """The front cover: the chosen picture inside the margins, the title and the author under it."""
    spec = x["spec"]
    pg = _Page(spec, dpi)
    g, words = pg.g, b["words"]
    m = g["margin"] * 1.3
    if b["cover"]:
        im = _picture(ctx, b["cover"], preview)
        bw, bh = g["w"] - 2 * m, g["h"] * 0.66 - m
        s = min(bw / im.width, bh / im.height)
        pw, ph = im.width * s, im.height * s
        pg.im.paste(im.resize((max(pg.px(pw), 1), max(pg.px(ph), 1)), Image.Resampling.LANCZOS), pg.at((g["w"] - pw) / 2, m + (bh - ph) / 2))
    inner = g["w"] - 2 * m
    size = pg.title_size(words["title"], min(1.1, g["w"] / 20), inner)
    y = pg.text(m, g["h"] * 0.72, words["title"], size, heavy=True, width=inner, lead=1.4)
    pg.text(m, y + 0.25, words["author"], 0.42, width=inner)
    return pg.im


def cover_info(x: dict, b: dict) -> dict | None:
    """How sharp the cover picture is at the size it is printed on the cover."""
    r = b["cover"]
    if not r:
        return None
    g = geometry(x["spec"])
    m = g["margin"] * 1.3
    w, h = _shape(r["width"], r["height"], r["recipe"])
    if w <= 0 or h <= 0:
        return None
    s = min((g["w"] - 2 * m) / w, (g["h"] * 0.66 - m) / h)
    return {"photo_id": r["photo_id"], "no": r["no"], "dpi": round(2.54 / s)}


def preview(ctx: Ctx, xid: int, n: int) -> bytes:
    """One page (0 is the cover) at screen size, from the cached previews."""
    from . import exhibition

    x = exhibition.get(ctx, xid)
    b = plan(ctx, x)
    if n == 0:
        im = render_cover(ctx, x, b, PREVIEW_DPI, True)
    elif 1 <= n <= len(b["pages"]):
        im = render_page(ctx, x, b, n, PREVIEW_DPI, True)
    else:
        raise KeyError(n)
    cut = round(geometry(x["spec"])["bleed"] * PREVIEW_DPI / 2.54)  # the reader never sees the bleed
    return imaging.jpeg_bytes(im.crop((cut, cut, im.width - cut, im.height - cut)), 84)


# ------------------------------------------------------------------------- PDF


def _pdf_text(s: str) -> bytes:
    return b"<FEFF" + s.encode("utf-16-be").hex().upper().encode() + b">"


class PdfWriter:
    """A PDF of full-page JPEGs, written page by page so a long book never sits in memory at once.

    Every page carries its bleed: MediaBox and BleedBox are the whole sheet, TrimBox is where it is cut.
    Pictures are tagged with the sRGB profile they were converted to.
    """

    def __init__(self, path: Path, title: str = ""):
        self.f = open(path, "wb")
        self.offsets: dict[int, int] = {}
        self.kids: list[int] = []
        self.next = 5  # 1 catalog, 2 pages, 3 colour profile, 4 document info
        self.title = title
        self.f.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        icc = submission._SRGB
        self._obj(3, b"<< /N 3 /Alternate /DeviceRGB /Length %d >>" % len(icc), icc)

    def _obj(self, num: int, body: bytes, stream: bytes | None = None) -> None:
        self.offsets[num] = self.f.tell()
        self.f.write(b"%d 0 obj\n" % num + body)
        if stream is not None:
            self.f.write(b"\nstream\n" + stream + b"\nendstream")
        self.f.write(b"\nendobj\n")

    def page(self, im: Image.Image, width_cm: float, height_cm: float, bleed_cm: float) -> None:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=92, subsampling=0, optimize=True)
        jpg = buf.getvalue()
        pt = lambda cm: cm / 2.54 * 72  # noqa: E731
        W, H, b = pt(width_cm + 2 * bleed_cm), pt(height_cm + 2 * bleed_cm), pt(bleed_cm)
        img, content, page = self.next, self.next + 1, self.next + 2
        self.next += 3
        self._obj(img, b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace [/ICCBased 3 0 R] /BitsPerComponent 8 "
                       b"/Filter /DCTDecode /Length %d >>" % (im.width, im.height, len(jpg)), jpg)  # fmt: skip
        draw = b"q %.3f 0 0 %.3f 0 0 cm /Im0 Do Q" % (W, H)
        self._obj(content, b"<< /Length %d >>" % len(draw), draw)
        box = b"[0 0 %.3f %.3f]" % (W, H)
        self._obj(page, b"<< /Type /Page /Parent 2 0 R /MediaBox " + box + b" /BleedBox " + box
                  + b" /TrimBox [%.3f %.3f %.3f %.3f]" % (b, b, W - b, H - b)
                  + b" /Resources << /XObject << /Im0 %d 0 R >> >> /Contents %d 0 R >>" % (img, content))  # fmt: skip
        self.kids.append(page)

    def close(self) -> None:
        kids = b" ".join(b"%d 0 R" % k for k in self.kids)
        self._obj(2, b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % len(self.kids))
        self._obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        self._obj(4, b"<< /Title " + _pdf_text(self.title) + b" /Producer (PhotoSift) >>")
        start = self.f.tell()
        size = self.next
        self.f.write(b"xref\n0 %d\n0000000000 65535 f \n" % size)
        for i in range(1, size):
            self.f.write(b"%010d 00000 n \n" % self.offsets[i])
        self.f.write(b"trailer\n<< /Size %d /Root 1 0 R /Info 4 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, start))
        self.f.close()


# --------------------------------------------------------------------- hand-in


def preflight(ctx: Ctx, x: dict, ws: list[dict]) -> list[dict]:
    """What would hold up printing, checked before the PDF is made."""
    from . import poster

    spec = x["spec"]
    ws = [w for w in ws if w["role"] == "work"]
    out: list[dict] = []

    def add(level, text):
        out.append({"level": level, "text": text})

    if not ws:
        return [{"level": "error", "text": "還沒有收錄的作品。請先選定主題並策展。"}]
    size = f"{spec['book_w']:g}×{spec['book_h']:g} 公分的書頁"
    if len(ws) != spec["count"]:
        add("warn", f"目前收錄 {len(ws)} 張，設定是 {spec['count']} 張。攝影集張數可以有彈性，確定就好。")
    if not spec["author"]:
        add("error", "還沒有填創作者姓名，封面和書名頁需要。")
    if poster.find_fonts()[0] is None:
        add("error", "這台電腦找不到中文字型，書名、章節和索引的文字會印不出來。可以用 PHOTOSIFT_FONT 指定字型檔。")
    for w in ws:
        name = f"第 {w['no']} 張「{w['title'] or w['filename']}」"
        if w["missing"]:
            add("error", f"{name}的原始檔已經不在原本的位置，無法輸出。")
            continue
        pr = w["print"]
        where = "排成跨頁" if pr["layout"] == "spread" else "排成滿版" if pr["layout"] == "full" else f"放在 {size}上"
        fix = "改成置中留白，或換一張像素較多的。" if pr["layout"] != "fit" else "換一張像素較多的，或選小一點的開本。"
        if pr["level"] == "low":
            add("error", f"{name}{where}只有 {pr['dpi']} dpi，低於印刷建議的 {MIN_DPI} dpi，會看得出模糊。{fix}")
        elif pr["level"] == "soft":
            add("warn", f"{name}{where}是 {pr['dpi']} dpi，書拿在手上看會略軟（建議 {GOOD_DPI} dpi）。")
        if pr["trim"] > 0.15:
            add("warn", f"{name}排成{LAYOUT_ZH[pr['layout']]}會裁掉 {round(pr['trim'] * 100)}%。")
        if pr["layout"] == "spread":
            add("warn", f"{name}是跨頁，中間會落在書的裝訂線上。請確認主體不在正中央。")
        if w["level"]["lean"]:
            add("warn", f"{name}的水平歪了約 {abs(w['level']['turn']):.1f} 度。在作品清單按「轉正」可以修正，原始檔不會被更動。")
        if spec["captions"] != "none":
            if not w["title"]:
                add("warn", f"{name}還沒有作品名稱。")
            if spec["captions"] == "page" and len(w["description"] or "") > spec["desc_max"]:
                add("warn", f"{name}的說明有 {len(w['description'])} 個字，排在照片下方只放得下前兩行。")
    b = plan(ctx, x)
    for no in b["moved"]:
        add("warn", f"第 {no} 張是跨頁，前面加了一頁空白，讓它從左頁開始。把它往前或往後移一張就不需要空白頁。")
    c = cover_info(x, b)
    if c and c["dpi"] < MIN_DPI:
        add("warn", f"封面用的第 {c['no']} 張在封面上只有 {c['dpi']} dpi。")
    if not (x["profile"] or {}).get("bio"):
        add("warn", "還沒有個人簡介，書末的「關於作者」會省略。")
    if not any(o["level"] in ("error", "warn") for o in out):
        add("ok", f"{len(ws)} 張作品排成 {len(b['pages'])} 頁，可以輸出印刷檔。")
    else:
        add("ok", f"共 {len(b['pages'])} 頁" + (f"，最後補了 {b['padded']} 頁空白湊成 4 的倍數（多數印刷廠的要求）。" if b["padded"] else "。"))
    return out


def build(ctx: Ctx, xid: int, dest: str, make_zip: bool = False, progress=lambda done, total, msg: None) -> dict:
    """The files a book printer asks for: the interior and the front cover as print PDFs, and a sheet of what they are."""
    from . import exhibition

    x = exhibition.get(ctx, xid)
    spec = x["spec"]
    b = plan(ctx, x)
    if not b["rows"]:
        raise ValueError("沒有可以輸出的作品。")
    missing = [r for r in b["rows"] if not Path(r["path"]).exists()]
    if missing:
        raise ValueError(f"第 {missing[0]['no']} 張的原始檔已經不在原本的位置。")
    g = geometry(spec)
    folder = submission._free(Path(dest).expanduser(), f"{submission._safe(x['name'])}_攝影集")
    folder.mkdir(parents=True)
    total = len(b["pages"]) + 2
    words = b["words"]
    inside = PdfWriter(folder / "內頁.pdf", words["title"])
    cache: dict = {}
    for n, p in enumerate(b["pages"], 1):
        progress(n - 1, total, f"排版第 {n} 頁：{label(p)}")
        inside.page(render_page(ctx, x, b, n, GOOD_DPI, False, cache), g["w"], g["h"], g["bleed"])
    inside.close()
    cache.clear()
    progress(len(b["pages"]), total, "製作封面")
    front = PdfWriter(folder / "封面.pdf", words["title"])
    front.page(render_cover(ctx, x, b, GOOD_DPI, False), g["w"], g["h"], g["bleed"])
    front.close()
    page_of = {r["photo_id"]: r["page"] for r in b["rows"]}
    text = [words["title"], f"創作者：{words['author']}", "",
            "【印刷規格】",
            f"開本：{g['w']:g} × {g['h']:g} 公分（寬 × 高）",
            f"內頁：{len(b['pages'])} 頁（內頁.pdf，每頁一張，第 1 頁是右頁）",
            f"出血：四邊各 {spec['bleed_mm']:g} 公釐，PDF 的 TrimBox 是裁切線",
            f"解析度：{GOOD_DPI} dpi，sRGB 色彩（檔案內含色彩描述檔）",
            "封面：封面.pdf 只有正面。書背寬度取決於紙張和頁數，請向印刷廠索取封面版型（含書背與封底）後再合成。", "",
            "【作品清單】"]  # fmt: skip
    text += [f"{r['no']:02d}　p.{page_of[r['photo_id']]}　{r['title'] or '未命名'}　{LAYOUT_ZH[r['print']['layout']]}　{r['print']['dpi']} dpi" for r in b["rows"]]
    (folder / "印刷說明.txt").write_text("\n".join(text), "utf-8")
    size = sum(f.stat().st_size for f in folder.iterdir() if f.is_file())
    out = {"kind": "book", "folder": str(folder), "zip": None, "count": len(b["rows"]), "pages": len(b["pages"]), "bytes": size, "at": time.time()}
    if make_zip:
        progress(total - 1, total, "壓縮中")
        archive = str(folder) + ".zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            for f in sorted(folder.rglob("*")):
                if f.is_file():
                    z.write(f, f"{folder.name}/{f.relative_to(folder)}")
        out["zip"] = archive
    exhibition._put(ctx, xid, packages=(x["packages"] or [])[-9:] + [out])
    progress(total, total, "完成")
    return out
