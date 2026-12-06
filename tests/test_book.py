from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import book, exhibition
from photosift.server import create_app

from .test_exhibition import curated, ready, show  # noqa: F401  (fixtures)
from .test_server import wait

SMALL = {"kind": "book", "book_w": 9, "book_h": 6, "margin_mm": 5, "bleed_mm": 3}  # the test files are small, so is the book


def test_what_a_picture_becomes_on_the_page():
    spec = exhibition.clean_spec({**exhibition.DEFAULT_SPEC, "kind": "book"})  # 28 x 21 cm, 15 mm margin, 3 mm bleed
    assert (spec["book_w"], spec["book_h"], spec["captions"]) == (28.0, 21.0, "index")
    fit = book.print_info(6000, 4000, None, spec)
    assert fit["layout"] == "fit" and fit["auto"] and fit["trim"] == 0  # inside the margins: 25 cm wide
    assert fit["dpi"] == round(6000 / (25 / 2.54)) and fit["level"] == "ok"
    full = book.print_info(6000, 4000, None, spec, "full")  # to the edge: 28.6 x 21.6 cm with the bleed, sides cut away
    assert full["layout"] == "full" and not full["auto"] and full["dpi"] == round(4000 / (21.6 / 2.54)) and 0.1 < full["trim"] < 0.15
    assert book.print_info(2400, 1600, None, spec, "full")["level"] == "low"
    pano = book.print_info(12000, 3000, None, spec)  # a panorama crosses the gutter on its own when it has the pixels
    assert pano["layout"] == "spread" and pano["dpi"] >= book.MIN_DPI
    assert book.print_info(3000, 750, None, spec)["layout"] == "fit"  # not enough pixels to cross two pages
    crop = book.print_info(6000, 4000, {"crop": {"left": 0, "top": 0, "right": 0.5, "bottom": 1}}, spec)  # a saved crop counts
    assert crop["pixels"] == [3000, 4000] and crop["orientation"] == "portrait"
    # the exhibition's own check hands a book to the page, and every orientation is allowed
    assert exhibition.print_info(6000, 4000, None, {**spec, "orientation": "portrait"})["allowed"]
    assert exhibition.clean_spec({**spec, "kind": "poster", "captions": "?", "cover_id": "x"})["kind"] == "exhibition"


@pytest.fixture
def bound(ready):  # noqa: F811
    ctx, xid, ids, root = ready
    exhibition.update(ctx, xid, spec=SMALL)
    return ctx, xid, ids, root


def test_the_book_page_by_page(bound):
    ctx, xid, ids, _ = bound
    x = exhibition.get(ctx, xid)
    b = book.plan(ctx, x)
    kinds = [p["kind"] for p in b["pages"]]
    chapters = len({r["chapter"] for r in b["rows"]})
    assert kinds[:2] == ["title", "statement"] and kinds.count("photo") == 6 and kinds.count("chapter") == (chapters if chapters > 1 else 0)
    assert kinds.count("index") >= 1 and "about" in kinds and len(kinds) % 4 == 0
    assert [p["no"] for p in b["pages"] if p["kind"] == "photo"] == [1, 2, 3, 4, 5, 6]  # reading order is the wall's order
    for r in b["rows"]:
        assert b["pages"][r["page"] - 1]["photo_id"] == r["photo_id"]
    # a spread starts on a left-hand page; a blank page is put before it when needed, and the check says how to avoid it
    third = b["rows"][2]["photo_id"]
    exhibition.update_work(ctx, xid, third, {"layout": "spread"})
    b = book.plan(ctx, exhibition.get(ctx, xid))
    start = next(r["page"] for r in b["rows"] if r["photo_id"] == third)
    assert start % 2 == 0 and [p["half"] for p in b["pages"] if p.get("photo_id") == third] == [0, 1]
    if b["moved"]:
        assert b["pages"][start - 2]["kind"] == "blank" and b["pages"][start - 2]["why"] == "spread"
        assert any("前面加了一頁空白" in c["text"] for c in exhibition.state(ctx, xid)["checks"])
    exhibition.update_work(ctx, xid, third, {"layout": "auto"})
    assert exhibition.state(ctx, xid)["works"][2]["layout"] is None
    # captions under the pictures instead of an index, and no index pages
    exhibition.update(ctx, xid, spec={"captions": "page"})
    assert "index" not in [p["kind"] for p in book.plan(ctx, exhibition.get(ctx, xid))["pages"]]
    s = exhibition.state(ctx, xid)
    assert s["book"]["count"] % 4 == 0 and s["book"]["pages"][0]["label"] == "書名頁" and s["book"]["cover_id"] == s["works"][0]["photo_id"]
    rev = s["book"]["rev"]
    exhibition.update_work(ctx, xid, s["works"][0]["photo_id"], {"title": "新的名字"})
    assert exhibition.state(ctx, xid)["book"]["rev"] != rev  # previews refresh when the words change


def test_book_checks(bound):
    ctx, xid, _, _ = bound
    s = exhibition.state(ctx, xid)
    assert not [c for c in s["checks"] if c["level"] == "error"], s["checks"]
    assert any(re.search(r"[0-9]+ 頁", c["text"]) for c in s["checks"] if c["level"] == "ok"), s["checks"]
    exhibition.update(ctx, xid, spec={"book_w": 30, "book_h": 30, "author": ""})  # far too big for these files
    texts = [c["text"] for c in exhibition.state(ctx, xid)["checks"]]
    assert sum("會看得出模糊" in t for t in texts) == 6 and any("創作者姓名" in t for t in texts)
    assert not any("畫框" in t for t in texts)


def _pdf_pages(data: bytes) -> list[list[float]]:
    """Trim boxes of every page, after checking that the cross-reference table points at the right objects."""
    start = int(re.search(rb"startxref\n(\d+)", data).group(1))
    table = data[start:].split(b"trailer")[0].split(b"\n")[2:]
    for num, row in enumerate(table[1:], 1):
        if row.strip():
            off = int(row[:10])
            assert data[off : off + 20].startswith(b"%d 0 obj" % num)
    return [[float(v) for v in m.split()] for m in re.findall(rb"/TrimBox \[([^\]]+)\]", data)]


def test_print_files(bound, tmp_path):
    ctx, xid, ids, root = bound
    before = {p: p.read_bytes() for p in root.iterdir()}
    exhibition.update_work(ctx, xid, exhibition.state(ctx, xid)["works"][1]["photo_id"], {"layout": "full"})
    b = book.plan(ctx, exhibition.get(ctx, xid))
    out = exhibition.build(ctx, xid, str(tmp_path / "out"), make_zip=True)
    folder = Path(out["folder"])
    assert folder.name == "2026_員工攝影展_攝影集" and out["kind"] == "book" and out["pages"] == len(b["pages"]) and out["count"] == 6
    inside = (folder / "內頁.pdf").read_bytes()
    trims = _pdf_pages(inside)
    pt = lambda cm: cm / 2.54 * 72  # noqa: E731
    assert len(trims) == out["pages"]
    assert all(t == pytest.approx([pt(0.3), pt(0.3), pt(9.3), pt(6.3)], abs=0.01) for t in trims)  # cut 3 mm in from every edge
    assert inside.count(b"/ICCBased 3 0 R") == out["pages"] and b"/DCTDecode" in inside
    jpgs = [m.start() for m in re.finditer(rb"stream\n\xff\xd8", inside)]
    page = Image.open(io.BytesIO(inside[jpgs[0] + 7 :]))
    assert page.size == (round(9.6 / 2.54 * 300), round(6.6 / 2.54 * 300))  # 300 dpi with the bleed
    assert len(_pdf_pages((folder / "封面.pdf").read_bytes())) == 1
    sheet = (folder / "印刷說明.txt").read_text("utf-8")
    assert "9 × 6 公分" in sheet and "封底" in sheet and "滿版" in sheet and f"{out['pages']} 頁" in sheet
    assert Path(out["zip"]).exists()
    assert {p: p.read_bytes() for p in root.iterdir()} == before  # originals untouched
    assert exhibition.state(ctx, xid)["packages"][-1]["kind"] == "book"


def test_photobook_over_http(bound):
    ctx, xid, _, _ = bound
    with TestClient(create_app(ctx)) as client:
        s = client.get(f"/api/exhibitions/{xid}").json()
        assert s["spec"]["kind"] == "book" and s["book"]["count"] >= 12
        assert [x["kind"] for x in client.get("/api/exhibitions").json()] == ["book"]
        pid = s["works"][0]["photo_id"]
        s = client.patch(f"/api/exhibitions/{xid}/works/{pid}", json={"layout": "full"}).json()
        assert s["works"][0]["layout"] == "full" and s["works"][0]["print"]["layout"] == "full"
        s = client.put(f"/api/exhibitions/{xid}", json={"spec": {"cover_id": s["works"][2]["photo_id"]}}).json()
        assert s["book"]["cover_id"] == s["works"][2]["photo_id"]
        for n in (0, 1, s["book"]["count"]):
            r = client.get(f"/api/exhibitions/{xid}/book/page/{n}")
            assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
            w, h = Image.open(io.BytesIO(r.content)).size  # the trimmed page, without the bleed
            assert abs(w - 9 / 2.54 * book.PREVIEW_DPI) <= 2 and abs(h - 6 / 2.54 * book.PREVIEW_DPI) <= 2
        assert client.get(f"/api/exhibitions/{xid}/book/page/{s['book']['count'] + 1}").status_code == 404
        client.post(f"/api/exhibitions/{xid}/package", json={"dest": str(Path(ctx.home) / "x")})
        j = wait(client)
        assert j["status"] == "done" and j["title"] == "攝影集印刷檔" and j["result"]["pages"] == s["book"]["count"]
