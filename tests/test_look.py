"""An edited photo is what is shown, what is judged and what is entered. The original stays what editing works from."""

from __future__ import annotations

import io

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import contest, retouch, submission
from photosift.server import create_app

from .test_contest import SIZES
from .test_server import analyse


def brightness(data: bytes) -> float:
    return float(np.asarray(Image.open(io.BytesIO(data)).convert("L")).mean())


def test_the_look_of_a_photo_follows_its_edit(analysed):
    ctx, _ = analysed
    pid = ctx.db.val("SELECT id FROM photos WHERE error IS NULL ORDER BY id")
    plain = ctx.preview(pid, 1024)
    assert ctx.look_key(pid) == "" and ctx.look(pid, 1024) == plain and ctx.look_thumb(pid) == ctx.thumb_path(pid)

    retouch.save_recipe(ctx, pid, {"exposure": 1.0, "crop": {"left": 0.25, "top": 0.0, "right": 0.75, "bottom": 1.0}})
    key = ctx.look_key(pid)
    look, small = ctx.look(pid, 1024), ctx.look_thumb(pid)
    assert key and look != plain and key in look.name and small != ctx.thumb_path(pid)
    with Image.open(plain) as a, Image.open(look) as b, Image.open(small) as c:
        assert abs(b.width / b.height - (a.width / a.height) / 2) < 0.02  # half the width was cropped away
        assert max(c.size) <= 512 and abs(c.width / c.height - b.width / b.height) < 0.03
    assert brightness(look.read_bytes()) > brightness(plain.read_bytes()) + 10  # and it is brighter
    assert ctx.look(pid, 1024) == look  # made once, then kept
    assert brightness(ctx.preview_bytes(pid, 1024)) == brightness(plain.read_bytes())  # the original is still there to edit from

    retouch.save_recipe(ctx, pid, {"exposure": -1.0})
    again = ctx.look(pid, 1024)
    assert ctx.look_key(pid) != key and again != look and not look.exists()  # the earlier look is not left lying around
    retouch.save_recipe(ctx, pid, {})
    assert ctx.look_key(pid) == "" and ctx.look(pid, 1024) == plain
    # an edit that cannot be drawn, or a photo whose original has moved, still shows something
    retouch.save_recipe(ctx, pid, {"exposure": 0.5})
    ctx.drop_cached(pid)
    ctx.db.run("UPDATE photos SET path='/nonexistent/gone.jpg' WHERE id=?", (pid,))
    with pytest.raises(Exception):
        ctx.look(pid, 1024)
    assert ctx.look_thumb(pid) == ctx.thumb_path(pid) or ctx.look_thumb(pid).exists()


def test_an_edit_on_top_of_an_edit_is_one_recipe():
    first = {"exposure": 0.4, "contrast": 10, "crop": {"left": 0.2, "top": 0.0, "right": 1.0, "bottom": 0.8}}
    more = {"exposure": 0.3, "shadows": 15, "bw": True, "rotate": 1.5, "crop": {"left": 0.25, "top": 0.25, "right": 1.0, "bottom": 1.0}}
    out = retouch.compose(first, more)
    assert out["exposure"] == pytest.approx(0.7) and out["contrast"] == 10 and out["shadows"] == 15 and out["bw"] and out["rotate"] == 1.5
    assert out["crop"] == pytest.approx({"left": 0.4, "top": 0.2, "right": 1.0, "bottom": 0.8})  # a crop of what the first crop kept
    assert retouch.compose(first, {"exposure": 5})["exposure"] == retouch.LIMITS["exposure"]  # still within what a model may ask
    assert retouch.compose({}, more) == retouch.capped(more) and retouch.compose(first, {}) == retouch.capped(first)


def test_the_judges_see_the_edit_and_judge_again_after_one(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    cid = contest.create(ctx, "t", "主題", sizes=SIZES)
    contest.coach(ctx, cid, use_cloud=False)
    assert contest.score_local(ctx, cid)["scored"] == 10
    before = {r["photo_id"]: r for r in contest.results(ctx, cid)}
    assert not any(r["stale"] for r in before.values())
    pid = min(before, key=lambda p: before[p]["local_total"])  # the darkest one: the stand-in judge scores by brightness
    retouch.save_recipe(ctx, pid, {"exposure": 1.2, "shadows": 60})
    now = {r["photo_id"]: r for r in contest.results(ctx, cid)}
    assert now[pid]["stale"] and sum(r["stale"] for r in now.values()) == 1  # its score is for how it used to look

    out = contest.score_local(ctx, cid)  # an ordinary run: only the photo that changed is judged again
    assert out["scored"] == 1
    after = {r["photo_id"]: r for r in contest.results(ctx, cid)}
    assert not after[pid]["stale"] and after[pid]["local_total"] > before[pid]["local_total"]  # the judge saw the brighter version
    assert all(after[p]["local_total"] == before[p]["local_total"] for p in before if p != pid)
    assert contest.score_local(ctx, cid)["scored"] == 0

    # the external judge is sent the same look, and a critique from before a later edit is not reused
    contest.calibrate(ctx, cid)
    taught = [r["photo_id"] for r in contest.results(ctx, cid) if r["teacher"]]
    assert taught
    victim = taught[0]
    retouch.save_recipe(ctx, victim, {"contrast": 20})
    calls = len(prov.calls)
    contest.finals(ctx, cid)
    final = {r["photo_id"]: r for r in contest.results(ctx, cid) if r["final"]}
    uploaded = [i for c in prov.calls[calls:] for i in c["ids"]]
    if victim in final:
        assert victim in uploaded and not final[victim]["stale"]  # judged again as it looks now, not carried over
    others = [p for p in final if p != victim and p in taught]
    assert all(p not in uploaded for p in others)  # the rest, unchanged since their critique, are not uploaded twice


def test_an_entry_means_the_edited_photo(analysed, fakes):
    ctx, _ = analysed
    cid = contest.create(ctx, "t", "主題", sizes=SIZES)
    a, b = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE error IS NULL ORDER BY id LIMIT 2")]
    submission.set_entries(ctx, cid, [a, b])
    assert [e["use_edit"] for e in submission.entries(ctx, cid)] == [False, False]  # nothing to use yet
    retouch.save_recipe(ctx, a, {"exposure": 0.5})
    es = {e["photo_id"]: e for e in submission.entries(ctx, cid)}
    assert es[a]["use_edit"] and es[a]["edited"] and not es[b]["use_edit"]  # edited after it was entered: the edit goes in
    submission.update_entry(ctx, cid, a, {"use_edit": False})  # the user's own choice of the original is kept
    retouch.save_recipe(ctx, a, {"exposure": 0.8})
    assert not {e["photo_id"]: e for e in submission.entries(ctx, cid)}[a]["use_edit"]


def test_pictures_over_http_show_the_edit(ctx, library, fakes):
    with TestClient(create_app(ctx)) as client:
        client.library = library
        analyse(client)
        pid = client.get("/api/photos").json()["items"][0]["id"]
        plain = client.get(f"/api/thumb/{pid}")
        assert plain.status_code == 200 and plain.headers["cache-control"] == "private, no-cache"
        assert client.get(f"/api/thumb/{pid}", headers={"If-None-Match": plain.headers["etag"]}).status_code == 304
        client.put(f"/api/edit/{pid}", json={"recipe": {"exposure": 1.0}})
        item = [p for p in client.get("/api/photos").json()["items"] if p["id"] == pid][0]
        assert item["edited"] and item["edit_at"]
        edited = client.get(f"/api/thumb/{pid}", headers={"If-None-Match": plain.headers["etag"]})
        assert edited.status_code == 200 and edited.headers["etag"] != plain.headers["etag"]  # the same address, a new picture
        assert brightness(edited.content) > brightness(plain.content) + 10
        assert client.get(f"/api/thumb/{pid}", params={"original": 1}).content == plain.content
        big, untouched = client.get(f"/api/preview/{pid}"), client.get(f"/api/preview/{pid}", params={"original": 1})
        assert brightness(big.content) > brightness(untouched.content) + 10 and big.headers["etag"] != untouched.headers["etag"]
        assert client.get("/api/thumb/99999").status_code == 404 and client.get("/api/preview/99999").status_code == 404
