"""Settings lessons for the user's own cameras: what is measured, what is sent, and what is kept of the answer."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from photosift import gear, pipeline
from photosift.jobs import Job
from photosift.server import create_app

from .conftest import make_photo
from .test_server import wait

BODY, LENS = ("SONY", "ILCE-7M4"), "FE 24-70mm F2.8 GM II"


@pytest.fixture
def shot(ctx, tmp_path, fakes):
    """A camera with one lens used in two ways, a phone, and a body seen too rarely to say anything about."""
    root = tmp_path / "work"
    t = datetime(2026, 5, 2, 10, 0)
    for i in range(8):  # landscapes stopped far down, in aperture priority
        make_photo(root / f"L{i}.jpg", 10 + i, t + timedelta(minutes=9 * i),
                   shot={"camera": BODY, "lens": LENS, "aperture": 22.0, "shutter": (1, 30), "iso": 100, "focal": 24, "focal35": 24, "program": 3})
    for i in range(4):  # the same lens wide open at the long end, too slow to hold
        make_photo(root / f"P{i}.jpg", 40 + i, t + timedelta(days=1, minutes=7 * i),
                   shot={"camera": BODY, "lens": LENS, "aperture": 2.8, "shutter": (1, 15), "iso": 3200, "focal": 70, "focal35": 70, "program": 1})
    for i in range(6):
        make_photo(root / f"I{i}.jpg", 60 + i, t + timedelta(days=2, minutes=5 * i),
                   shot={"camera": ("Apple", "iPhone 15 Pro"), "aperture": 1.8, "shutter": (1, 120), "iso": 80, "focal": 7, "focal35": 24})
    for i in range(2):
        make_photo(root / f"R{i}.jpg", 80 + i, t + timedelta(days=3, minutes=i), shot={"camera": ("RICOH", "GR III")})
    ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(root), time.time()))
    pipeline.analyze(ctx, Job(1, "a", "t"))
    ctx.db.run("UPDATE photos SET category=CASE WHEN filename LIKE 'L%' THEN 'landscape' WHEN filename LIKE 'P%' THEN 'portrait' ELSE 'city' END")
    return ctx


def test_what_is_owned_and_how_it_is_used_is_measured_from_the_files(shot):
    inv = gear.inventory(shot)
    names = [c["name"] for c in inv["cameras"]]
    assert names[0].endswith("ILCE-7M4") and any("iPhone" in n for n in names) and not any("GR III" in n for n in names)  # two photos say nothing
    cam = inv["cameras"][0]
    assert cam["n"] == 12 and cam["phone"] is False and cam["span"] == ["2026-05-02", "2026-05-03"]
    assert {x["name"] for x in cam["program"]} == {"光圈先決 (A/Av)", "手動 (M)"} and cam["categories"][0]["name"] == "風景"
    assert any(x["key"] == "diffraction" and x["n"] == 8 for x in cam["problems"])  # f/22 on every landscape
    lens = cam["lenses"][0]
    assert lens["name"] == LENS and lens["n"] == 12 and lens["focal"] == [24, 70] and lens["widest"] == 2.8
    assert lens["stopped_down"] == pytest.approx(8 / 12, abs=0.01) and lens["wide_open"] == pytest.approx(4 / 12, abs=0.01)
    assert lens["safe_shutter"] == "1/80s"
    phone = next(c for c in inv["cameras"] if "iPhone" in c["name"])
    assert phone["phone"] is True and phone["lenses"] == []

    text = gear.brief(cam, "我有腳架")
    assert "ILCE-7M4（相機）" in text and "12 張" in text and "光圈縮得太小（8 張" in text and LENS in text and "見過最大的光圈 f/2.8" in text
    assert "學生自己的補充：我有腳架" in text and "手持的安全快門約 1/80s" in text


def test_a_lesson_is_written_from_text_and_says_how_sure_it_is(shot, fakes):
    ctx = shot
    vlm, prov = fakes
    out = gear.outgoing(ctx)
    assert len(out["cameras"]) == 2 and out["est_tokens"] == 2 * gear.EST_TOKENS and "ILCE-7M4" in out["briefs"][0] and not prov.calls
    cam = out["cameras"][0]
    res = gear.write(ctx, [cam], notes="我想學拍星空")
    assert res["written"] == [cam] and res["failed"] == [] and res["tokens"] > 0
    sent = prov.calls[-1]
    assert sent["images"] == 0 and "光圈縮得太小" in sent["text"] and "我想學拍星空" in sent["text"] and "不要編造選單路徑" in gear.GUIDE_SYSTEM
    assert ctx.db.val("SELECT COUNT(*) FROM cloud_calls WHERE purpose='gear_guide' AND images=0") == 1
    g = gear.guides(ctx)[cam]
    assert g["notes"] == "我想學拍星空" and g["facts"]["n"] == 12 and g["provider"] == "fake"
    base = g["guide"]["base"]
    assert [x["sure"] for x in base] == ["high", "low", "low"]  # an answer that does not say how sure it is counts as not sure
    assert base[0]["setting"].startswith("ISO AUTO") and all(len(x["why"]) <= 300 for x in base)
    assert [x["lens"] for x in g["guide"]["lenses"]] == [LENS]  # nothing about a lens this body was never used with
    assert len(g["guide"]["fixes"]) == 1 and len(g["guide"]["fixes"][0]["steps"]) == 2 and g["guide"]["recipes"][0]["scene"] == "風景"

    # written again, the lesson for that body is replaced; another body's is kept beside it
    phone = out["cameras"][1]
    local = gear.write(ctx, [phone], mode="local")
    assert local["written"] == [phone] and local["tokens"] == 0 and set(gear.guides(ctx)) == {cam, phone}
    assert gear.guides(ctx)[phone]["provider"] == "local" and "內建相機 App" in vlm.systems[-1]
    gear.write(ctx, [cam])
    assert len(gear.guides(ctx)) == 2 and gear.guides(ctx)[cam]["notes"] == ""
    with pytest.raises(ValueError, match="沒有拍攝資訊足夠的機身"):
        gear.write(ctx, ["不存在的相機"])


def test_gear_over_http(shot, fakes):
    with TestClient(create_app(shot)) as client:
        s = client.get("/api/gear").json()
        assert len(s["cameras"]) == 2 and s["guides"] == {} and s["max_at_once"] == 3
        cam = s["cameras"][0]["name"]
        out = client.post("/api/gear/outgoing", json={"cameras": [cam], "notes": "腳架"}).json()
        assert out["cameras"] == [cam] and "腳架" in out["briefs"][0]
        assert client.post("/api/gear/write", json={"cameras": [cam], "mode": "telepathy"}).status_code == 400
        assert client.post("/api/gear/write", json={"cameras": [cam]}).status_code == 200
        done = wait(client)
        assert done["status"] == "done" and done["result"]["written"] == [cam]
        assert cam in client.get("/api/gear").json()["guides"]
