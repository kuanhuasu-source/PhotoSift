"""The colour master: grading in the engine, looks learned from the user's photos, and applying them only with the user."""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import editing, exhibition, retouch, tone
from photosift.jobs import Job
from photosift.server import create_app

from .test_seminar import pick
from .test_server import wait


def chart() -> Image.Image:
    return tone._chart().resize((540, 360))


def test_the_engine_grades_tone_and_colour():
    r = editing.clean({"blacks": 30, "sh_amt": 40, "sh_hue": 395, "mid_hue": 50, "hsl": {"green": [30, -140, 0], "blue": [0, 0, 0], "nope": [1, 2, 3]},
                       "grain": 0, "midtones": "x"})  # fmt: skip
    assert r == {"blacks": 30, "sh_amt": 40, "sh_hue": 35, "hsl": {"green": [30, -100, 0]}}  # a hue without its amount is dropped
    im = chart()
    a = lambda x: np.asarray(x, dtype=np.float32) / 255.0
    lifted = a(editing.render(im, {"blacks": 50}))
    assert lifted[:180].min() > a(im)[:180].min() + 0.04  # the black point comes up: a faded look
    warm = a(editing.render(im, {"sh_amt": 60, "sh_hue": 30}))
    dark = (slice(0, 180), slice(0, 60))  # the dark end of the grey ramp
    assert warm[dark][..., 0].mean() > warm[dark][..., 2].mean() + 0.02 and abs(editing._luma(warm[dark]).mean() - editing._luma(a(im)[dark]).mean()) < 0.03
    greens = a(editing.render(im, {"hsl": {"green": [0, -100, 0]}}))
    h, s, v = editing._hsv(a(im)[180:])
    g = editing.band_weight(h, 120) > 0.8
    assert editing._hsv(greens[180:])[1][g].mean() < s[g].mean() * 0.3  # green is drained...
    r_ = editing.band_weight(h, 0) > 0.8
    assert abs(editing._hsv(greens[180:])[1][r_].mean() - s[r_].mean()) < 0.02  # ...and red is not touched
    grain = editing.render(im, {"grain": 50})
    assert np.array_equal(np.asarray(grain), np.asarray(editing.render(im, {"grain": 50})))  # the same grain every time
    assert editing.render(im, {}) is im


def test_a_look_learned_from_an_edit_carries_to_other_photos(analysed, fakes):
    ctx, _ = analysed
    ids = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE error IS NULL AND is_best=1 ORDER BY id")]
    look = tone.BUILTIN["teal_orange"]["recipe"]
    retouch.save_recipe(ctx, ids[0], {**look, "exposure": 0.3})
    t = tone.create(ctx, "  我的  青橙 ", [ids[0], 99999], "城市夜景用")
    assert t["name"] == "我的 青橙" and t["photo_ids"] == [ids[0]] and t["features"]["learned"] == "edits"
    assert t["copy"]["sh_amt"] == look["sh_amt"] and "exposure" not in t["copy"]  # copied like a preset, but not the exposure

    target = ids[3]
    retouch.save_recipe(ctx, target, {"crop": {"left": 0.1, "top": 0, "right": 1, "bottom": 1}, "rotate": 1.5, "temperature": 12, "saturation": 30})
    p = tone.propose(ctx, target, t["key"], strength=1.0)
    rec = p["recipe"]
    assert rec["crop"] == {"left": 0.1, "top": 0.0, "right": 1.0, "bottom": 1.0} and rec["rotate"] == 1.5 and rec["temperature"] == 12  # its own stays
    assert set(rec) & set(tone.STYLE_KEYS) and rec.get("saturation") != 30 and p["how"] == "style"  # its old look is replaced by the template's
    assert retouch.load(ctx, target)["recipe"]["saturation"] == 30  # nothing was saved

    original = retouch.base_image(ctx, target)
    base = editing.render(original, {k: v for k, v in rec.items() if k not in tone.STYLE_KEYS})
    truth = tone.features(editing.render(base, look))
    assert tone._gap(tone.features(editing.render(base, tone.scaled({k: v for k, v in rec.items() if k in tone.STYLE_KEYS}, 1.0))), truth) \
        < tone._gap(tone.features(base), truth)  # closer to what the look really does to this photo than leaving it alone

    half = tone.propose(ctx, target, t["key"], strength=0.5)["recipe"]
    assert abs(half.get("blacks", 0)) <= abs(rec.get("blacks", 0))  # amounts scale
    assert tone.scaled({"sh_amt": 40, "sh_hue": 200, "hsl": {"green": [20, -40, 10]}}, 0.5) == {"sh_amt": 20, "sh_hue": 200, "hsl": {"green": [10, -20, 5]}}
    copied = tone.propose(ctx, target, t["key"], mode="copy")
    assert copied["how"] == "copy" and copied["recipe"]["sh_hue"] == look["sh_hue"]
    built = tone.propose(ctx, target, "b:bw_contrast", strength=1.0)
    assert built["recipe"]["bw"] is True and built["how"] == "builtin" and "黑位" in built["words"]
    with pytest.raises(KeyError):
        tone.propose(ctx, target, "b:nope")


def test_how_sure_a_template_is_depends_on_what_it_was_learned_from(analysed, fakes):
    ctx, _ = analysed
    ids = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE error IS NULL AND is_best=1 ORDER BY id")]
    one = tone.public(tone.create(ctx, "一張", ids[:1]))
    three = tone.public(tone.create(ctx, "三張", ids[:3]))
    assert one["learned"] == "few" and three["learned"] == "library" and "不準" in one["learned_zh"]
    assert abs(tone.get(ctx, one["key"])["features"]["change"]["p1"]) <= abs(tone.delta(tone.typical(ctx, {ids[0]}), tone.features(tone.look_of(ctx, ids[0])))["p1"]) + 1e-6
    assert set(three["card"]) == {"tints", "tone", "sat", "bw", "bands"} and three["card"]["tints"]["mid"].startswith("#")
    tone.update(ctx, three["id"] if "id" in three else int(three["key"][1:]), name="改名", note="註記")
    assert tone.get(ctx, three["key"])["name"] == "改名"
    keys = [t["key"] for t in tone.templates(ctx)]
    assert keys[:2] == [three["key"], one["key"]] and len([k for k in keys if k.startswith("b:")]) == len(tone.BUILTIN) >= 6
    tone.delete(ctx, int(one["key"][1:]))
    with pytest.raises(KeyError):
        tone.get(ctx, one["key"])


def test_recommendations_learn_from_what_the_user_chose(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    pid = ctx.db.val("SELECT id FROM photos WHERE error IS NULL AND is_best=1 ORDER BY id LIMIT 1")
    first = tone.recommend(ctx, pid, use_model=True)
    assert len(first["candidates"]) == 3 and all(c["recipe"] and c["key"] for c in first["candidates"]) and prov.calls == []  # free
    assert first["pick"] is None or first["pick"]["key"] in {c["key"] for c in first["candidates"]} | {None}
    least = min(tone.templates(ctx), key=lambda t: tone._scores(ctx, pid, tone.templates(ctx))[t["key"]])["key"]
    for _ in range(3):
        tone.record(ctx, pid, least)
    assert least in [c["key"] for c in tone.recommend(ctx, pid, use_model=False)["candidates"]] or tone._scores(ctx, pid, tone.templates(ctx))[least] > 0.14

    out = tone.judge(ctx, pid, [c["key"] for c in first["candidates"][:2]])
    sent = prov.calls[-1]
    assert sent["images"] == 3 and "順序是隨機的" in sent["text"] and not any(c["name"] in sent["text"] for c in first["candidates"])  # blind
    assert set(out["scores"]) == {"now", *[c["key"] for c in first["candidates"][:2]]} and out["best"] in out["scores"] and out["tokens"] > 0


def test_many_photos_are_proposed_for_and_nothing_happens_until_taken(analysed, fakes):
    ctx, _ = analysed
    ids = pick(ctx, 3)
    retouch.save_recipe(ctx, ids[0], {"rotate": 2.0})
    res = tone.batch(ctx, Job(1, "t", "t"), "b:matte", tone.scope_ids(ctx, "picks"))
    assert res["proposed"] == 3 and all(retouch.load(ctx, i)["recipe"] == ({"rotate": 2.0} if i == ids[0] else {}) for i in ids)
    pend = tone.listing(ctx)["pending"]
    assert len(pend) == 3 and next(p for p in pend if p["id"] == ids[0])["recipe"]["rotate"] == 2.0  # laid over the edit it had
    out = tone.decide(ctx, ids[:2], "accept")
    assert out["done"] == 2 and retouch.load(ctx, ids[0])["recipe"]["rotate"] == 2.0 and retouch.load(ctx, ids[1])["recipe"]["blacks"] > 0
    assert ctx.db.val("SELECT COUNT(*) FROM tone_uses WHERE template='b:matte'") == 2  # recommendations learn from this
    retouch.save_recipe(ctx, ids[2], {"exposure": 0.5})  # changed after the proposal was made
    assert tone.decide(ctx, [ids[2]], "accept") ["skipped"] == 1 and retouch.load(ctx, ids[2])["recipe"] == {"exposure": 0.5}
    assert tone.decide(ctx, [ids[0]], "revert")["done"] == 1 and retouch.load(ctx, ids[0])["recipe"] == {"rotate": 2.0}  # back to what it was
    with pytest.raises(ValueError):
        tone.decide(ctx, ids, "burn")


def test_a_series_that_strays_is_pointed_out(analysed, fakes):
    ctx, _ = analysed
    # five frames of one walk, alike in tone (ids follow the order the files were read in, which is not fixed)
    ids = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE filename LIKE 'A%' ORDER BY filename")][:5]
    xid = exhibition.create(ctx, "系列", {"count": 5})
    for i, pid in enumerate(ids):
        ctx.db.run("INSERT INTO exhibition_works(exhibition_id, photo_id, role, chapter, position) VALUES (?,?,?,?,?)", (xid, pid, "work", 0, i))
    retouch.save_recipe(ctx, ids[2], {"temperature": 100, "midtones": 100, "exposure": 0.6})  # one of them made far warmer and brighter
    c = tone.consistency(ctx, xid)
    odd = next(w for w in c["works"] if w["photo_id"] == ids[2])
    assert odd["stray"] and "偏暖" in odd["notes"] and "偏亮" in odd["notes"] and odd["off"] == max(w["off"] for w in c["works"])
    assert tone.scope_ids(ctx, "exhibition", xid) == ids


def test_colour_master_over_http(analysed, fakes):
    ctx, _ = analysed
    with TestClient(create_app(ctx)) as client:
        s = client.get("/api/tone").json()
        assert len(s["templates"]) == len(tone.BUILTIN) and s["pending"] == []
        pid = ctx.db.val("SELECT id FROM photos WHERE error IS NULL AND is_best=1 ORDER BY id LIMIT 1")
        t = client.post("/api/tone/templates", json={"name": "我的", "photo_ids": [pid]}).json()
        assert t["key"].startswith("u") and t["learned"] == "few"
        assert client.post("/api/tone/templates", json={"name": "空", "photo_ids": []}).status_code == 400
        p = client.post("/api/tone/apply", json={"photo_id": pid, "key": "b:golden", "current": {"rotate": 1.0}}).json()
        assert p["recipe"]["rotate"] == 1.0 and "hi_amt" in p["recipe"]
        assert client.post("/api/tone/apply", json={"photo_id": pid, "key": "u999"}).status_code == 404
        r = client.post("/api/tone/recommend", json={"photo_id": pid, "use_model": False}).json()
        assert len(r["candidates"]) == 3
        assert client.post("/api/tone/batch", json={"key": "b:airy", "scope": "all"}).status_code == 200
        assert wait(client)["result"]["proposed"] > 3
        ids = [x["id"] for x in client.get("/api/tone").json()["pending"]]
        assert client.post("/api/tone/decide", json={"ids": ids[:1], "action": "accept"}).json()["done"] == 1
        assert client.delete(f"/api/tone/templates/{t['key'][1:]}").json() == {"ok": True}
