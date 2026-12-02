"""A place in words for every photo: from the position and the picture, on this machine, asking when unsure."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from photosift import pipeline, places, submission
from photosift.jobs import Job
from photosift.server import create_app

from .conftest import make_photo
from .test_server import wait


@pytest.fixture
def trip(ctx, tmp_path, fakes):
    """Five photos at one spot in Kyoto, two at another spot nearby, and three with no position at all."""
    root = tmp_path / "work"
    t = datetime(2026, 4, 3, 9, 0)
    for i in range(5):
        make_photo(root / f"A{i}.jpg", 10 + i, t + timedelta(minutes=3 * i), (35.0394, 135.7292))
    for i in range(2):
        make_photo(root / f"B{i}.jpg", 20 + i, t + timedelta(minutes=40 + 3 * i), (35.0270, 135.7980))
    for i in range(3):
        make_photo(root / f"C{i}.jpg", 30 + i, t + timedelta(minutes=90 + 3 * i))
    ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(root), time.time()))
    pipeline.analyze(ctx, Job(1, "a", "t"))
    ctx.db.run("UPDATE photos SET flag='pick'")
    return ctx


def test_photos_taken_together_are_described_once(trip, fakes):
    ctx = trip
    vlm, prov = fakes
    gs = places.groups(ctx)
    assert sorted(len(g["best"]) for g in gs) == [2, 3, 5]  # by outing and spot; the ones with no position together
    assert places.plan(ctx) == {"groups": 3, "todo": 3, "photos": 10, "described": 0, "no_gps": 3, "questions": 0}

    seen = len(vlm.systems)
    out = places.describe(ctx, Job(2, "p", "t"))
    assert out["groups"] == 3 and out["asked"] == 3 and out["left"] == 0 and prov.calls == []  # all on this machine
    assert len(vlm.systems) - seen == 3  # one look per group, not per photo
    rows = {r["filename"][0]: r for r in ctx.db.all("SELECT filename, place_desc, place_by, place_sure FROM photos")}
    assert rows["A"]["place_desc"] == "日本京都 寺院庭園" and rows["A"]["place_by"] == "model" and rows["A"]["place_sure"] == "medium"
    assert rows["C"]["place_desc"] == "海邊的木棧道" and rows["C"]["place_sure"] == "medium"  # no position: never taken as certain

    qs = places.questions(ctx)
    kyoto = next(q for q in qs if len(q["photo_ids"]) == 5)
    assert kyoto["question"] == "這是京都的哪一間寺院？" and kyoto["options"] == ["金閣寺", "銀閣寺", "天龍寺"] and "京都" in kyoto["near"]
    blank = next(q for q in qs if len(q["photo_ids"]) == 3)
    assert blank["near"] is None and blank["question"] == "這組照片是在哪裡拍的？"  # the model was "sure" with nothing to go on: asked anyway

    # the photographer answers: every photo of that spot takes it, and the model never writes over it
    assert places.answer(ctx, kyoto["id"], "京都 金閣寺 鏡湖池畔")["photos"] == 5
    assert places.answer(ctx, blank["id"], None)["place"] == "海邊的木棧道"  # skipped: the guess stands
    assert places.questions(ctx) == [q for q in places.questions(ctx) if q["id"] not in (kyoto["id"], blank["id"])] and len(places.questions(ctx)) == 1
    places.describe(ctx, Job(3, "p", "t"), redo=True)
    a = ctx.db.all("SELECT DISTINCT place_desc, place_by FROM photos WHERE filename LIKE 'A%'")
    assert [tuple(r) for r in a] == [("京都 金閣寺 鏡湖池畔", "user")]
    assert len(places.questions(ctx)) == 2  # the other two spots are asked about again; the answered one is not

    # one photo can be set by hand, and cleared
    pid = ctx.db.val("SELECT id FROM photos WHERE filename='B0.jpg'")
    places.set_place(ctx, pid, "  京都  銀閣寺  ")
    assert ctx.db.one("SELECT place_desc, place_by FROM photos WHERE id=?", (pid,))["place_desc"] == "京都 銀閣寺"
    places.set_place(ctx, pid, "")
    assert ctx.db.one("SELECT place_desc, place_by FROM photos WHERE id=?", (pid,))["place_by"] is None


def test_the_place_reaches_captions_only_when_it_can_be_trusted(trip, fakes):
    ctx = trip
    places.describe(ctx, Job(2, "p", "t"))
    p = lambda name: dict(ctx.db.one("SELECT id photo_id, event_id, taken_at, time_source, light FROM photos WHERE filename=?", (name,)))
    assert ("拍攝地點", "日本京都 寺院庭園") in submission.facts(ctx, p("A0.jpg"))  # the model was fairly sure
    ctx.db.run("UPDATE photos SET place_sure='low' WHERE filename='A0.jpg'")
    assert ("拍攝地點", "日本京都 寺院庭園") not in submission.facts(ctx, p("A0.jpg"))  # a low guess gives way to the town
    places.set_place(ctx, p("A0.jpg")["photo_id"], "金閣寺")
    assert ("拍攝地點", "金閣寺") in submission.facts(ctx, p("A0.jpg"))


def test_places_over_http(trip, fakes):
    with TestClient(create_app(trip)) as client:
        s = client.get("/api/places").json()
        assert s["plan"]["todo"] == 3 and s["questions"] == []
        assert client.post("/api/places/describe", json={"limit": 2}).status_code == 200
        done = wait(client)["result"]
        assert done["groups"] == 2 and done["left"] == 1
        s = client.get("/api/places").json()
        q = s["questions"][0]
        assert client.post(f"/api/places/questions/{q['id']}", json={"text": "金閣寺"}).json()["photos"] == len(q["photo_ids"])
        assert client.post("/api/places/questions/99999", json={}).status_code == 404
        pid = q["photo_ids"][0]
        assert client.patch(f"/api/photos/{pid}", json={"place": "金閣寺 鏡湖池"}).json()["place_desc"] == "金閣寺 鏡湖池"
        assert client.get(f"/api/photos/{pid}").json()["place_desc"] == "金閣寺 鏡湖池"
        assert pid in [x["id"] for x in client.get("/api/photos", params={"q": "鏡湖池"}).json()["items"]]
        assert any(r["place_desc"] == "金閣寺" for r in client.get("/api/places").json()["recent"])
