"""The retouching seminar: every model edits the same photos, the versions are judged blind, and the on-device one keeps notes."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from photosift import notebook, retouch, retouch_seminar, seminar
from photosift.cloud import CloudError
from photosift.server import create_app

from .conftest import FakeProvider
from .test_seminar import panel, pick
from .test_server import analyse, wait


def test_framing_is_asked_of_everyone_and_crops_are_counted(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    pick(ctx, 4)
    prov.model = "cropper"  # this teacher leaves the light alone and crops a fifth off the left of every photo
    asked = []
    real = vlm.chat_json

    def listen(system, user, images=None, schema=None, **k):
        asked.append(user)
        return real(system, user, images, schema, **k)

    vlm.chat_json = listen
    res = retouch_seminar.run(ctx)
    s = retouch_seminar.get(ctx, res["id"])
    mine = [u for u in asked if "決定後製的方向" in u]
    assert len(mine) == 8 and all(retouch_seminar.FRAMING in u for u in mine)  # the on-device model is asked about framing too, both times
    assert res["crops"]["teachers"] == 4 and s["summary"]["crops"]["teachers"] == 4 and res["crops"]["local"] == 0
    one = s["photos"][str(s["photo_ids"][0])]
    assert one["versions"]["t0"]["recipe"] == {"crop": {"left": 0.2, "top": 0.0, "right": 1.0, "bottom": 1.0}} and "裁切" in one["versions"]["t0"]["words"]
    assert s["summary"]["crops"]["best"] == sum(1 for p in s["photos"].values() if p["best"] == "t0")
    advice = prov.calls[-1]["text"]
    assert "評審的版本裡有 4 個裁切過" in advice and "它在 0 張照片提出裁切" in advice  # the one who writes the advice is told who cropped

    # outside a seminar the everyday suggestion is asked as before
    pid = s["photo_ids"][0]
    asked.clear()
    retouch.suggest_local(ctx, pid, rounds=0)
    assert len(asked) == 1 and "決定後製的方向" in asked[0] and retouch_seminar.FRAMING not in asked[0]


def test_two_edits_are_measured_by_how_far_apart_they_are():
    assert retouch.distance({}, {}) == 0 and retouch.distance({"exposure": 0.6}, {"exposure": 0.6}) == 0
    near, far = retouch.distance({"exposure": 0.3}, {"exposure": 0.6}), retouch.distance({"exposure": -1.2}, {"exposure": 1.2})
    assert 0 < near < far and retouch.distance({"exposure": 0.6}, {}) == retouch.distance({}, {"exposure": 0.6})
    assert retouch.distance({"bw": True}, {}) > 0 and retouch.distance({"rotate": 2.0}, {}) > 0
    assert retouch.distance({"crop": {"left": 0.2, "top": 0, "right": 1, "bottom": 1}}, {}) > 0
    assert retouch.distance({"exposure": 99}, {}) == retouch.distance({"exposure": retouch.LIMITS["exposure"]}, {})  # capped like any edit


def test_a_retouching_seminar_judges_every_version_blind(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    pick(ctx, 4)
    out = retouch_seminar.outgoing(ctx)
    k = len(out["photo_ids"])
    assert k == 4 and out["fresh"] == 4 and out["est_tokens"] == 0 and out["eval_px"] == 768  # no key stored in this test
    seminar.save_knowledge(ctx, ["評審用的原則"], "", "user")

    steps = []
    res = retouch_seminar.run(ctx, progress=lambda done, total, msg: steps.append((done, total, msg)))
    assert res["photos"] == k and res["teachers"] == 1 and res["written_by"] == "local" and res["added"] == 2
    assert steps[-1][0] == steps[-1][1] and all(d <= t for d, t, _ in steps)
    s = retouch_seminar.get(ctx, res["id"])

    # the teacher saw the untouched photos, then every version without being told whose it was, then no photos at all
    propose, judge, advice = prov.calls
    assert propose["images"] == k and "量測" in propose["text"] and "exposure" in propose["text"]
    assert retouch_seminar.FRAMING in propose["text"] and "裁掉了邊緣的路人或雜物" in judge["text"] and "不是每張都要裁" in advice["text"]
    assert "不必為了裁而裁" in retouch_seminar.FRAMING and "路人" in retouch_seminar.FRAMING  # asked about, never demanded
    assert s["summary"]["crops"] == {"local": 0, "teachers": 0, "best": 0} and res["crops"]["teachers"] == 0  # nobody cropped, and that is on record
    assert judge["images"] == 3 * k and "順序是隨機的" in judge["text"]
    assert not any(word in judge["text"] for word in ("地端", "原圖", "評審甲", "小模型"))  # nothing gives a version away
    assert advice["images"] == 0 and "它的後製" in advice["text"] and "你的後製" in advice["text"] and "不後製" in advice["text"]
    purposes = [r["purpose"] for r in ctx.db.all("SELECT purpose FROM cloud_calls ORDER BY id")]
    assert purposes == ["retouch_propose", "retouch_judge", "retouch_advice"]

    one = s["photos"][str(s["photo_ids"][0])]
    assert set(one["versions"]) == {"orig", "local", "t0"} and one["versions"]["orig"]["recipe"] == {}
    assert one["versions"]["t0"]["recipe"]["exposure"] == pytest.approx(0.4) and one["versions"]["t0"]["words"].startswith("曝光")
    assert sorted(one["numbers"].values()) == ["local", "orig", "t0"] and len({n for p in s["photos"].values() for n in p["numbers"]}) == 3 * k
    orders = {tuple(p["numbers"].values()) for p in s["photos"].values()}
    assert len(orders) > 1  # the order differs from photo to photo, so position gives nothing away either
    for p in s["photos"].values():
        o = p["scores"]["orig"]["panel"]["overall"]
        assert p["versions"]["orig"]["gain"] == 0 and p["versions"]["t0"]["gain"] == round(p["scores"]["t0"]["panel"]["overall"] - o, 2)
        assert p["best"] in p["versions"] and p["scores"][p["best"]]["panel"]["overall"] == max(v["panel"]["overall"] for v in p["scores"].values())
        assert p["scores"]["local"]["local"] and p["local_best"] in p["versions"]  # the on-device model judged them too
        assert p["retest"]["before"] == retouch.distance(p["versions"]["local"]["recipe"], p["versions"][p["best"]]["recipe"])
    sm = s["summary"]
    assert sm["local_n"] == k and sm["local_better"] + sm["local_worse"] <= k and sm["judged_n"] == k and 0 <= sm["judged_alike"] <= k
    assert s["teachers"][0]["lead"] and s["teachers"][0]["gain"] > 0 and s["teachers"][0]["calls"] == 3  # brightening helped these dark photos
    assert res["local_gain"] == sm["local_gain"]

    # its retouching notebook is a separate one, and it is in front of it the next time it edits
    notes = notebook.current(ctx, "retouch")
    assert notes["seminar_id"] == res["id"] and len(notes["rules"]) == 2 and notes["rules"] == s["rules_after"] == s["added"]
    assert [r["text"] for r in seminar.knowledge(ctx)["rules"]] == ["評審用的原則"]  # the judging notebook was not touched
    guide = notebook.guide(ctx, kind="retouch")
    assert "修圖師" in guide and any(guide in x for x in vlm.systems) and s["retest"]["verdict"] in ("better", "same", "worse")
    vlm.systems.clear()
    retouch.suggest_local(ctx, s["photo_ids"][0], rounds=0)
    assert guide in vlm.systems[0]  # an ordinary edit suggestion in the editor uses what it learned

    # nothing was applied to any photo: a version becomes the photo's edit only when the user says so
    pid = s["photo_ids"][0]
    assert all(retouch.load(ctx, p)["recipe"] == {} for p in s["photo_ids"]) and ctx.look_key(pid) == ""
    after = retouch_seminar.adopt(ctx, res["id"], pid, "t0")
    assert retouch.load(ctx, pid)["recipe"] == one["versions"]["t0"]["recipe"] and after["applied"] == {str(pid): "t0"} and ctx.look_key(pid)
    assert retouch_seminar.adopt(ctx, res["id"], pid, "orig")["applied"] == {str(pid): "orig"} and retouch.load(ctx, pid)["recipe"] == {}
    with pytest.raises(KeyError):
        retouch_seminar.adopt(ctx, res["id"], pid, "t9")

    o = retouch_seminar.overview(ctx)
    assert len(o["sessions"]) == 1 and o["sessions"][0]["summary"] == sm and o["knowledge"]["rules"] == notes["rules"]
    assert retouch_seminar.studied(ctx) == {p: 1 for p in s["photo_ids"]} and retouch_seminar.outgoing(ctx)["fresh"] == 0


def test_leaving_a_photo_alone_is_a_version_too(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    pick(ctx, 3)
    calm, bright, gone = FakeProvider("restraint"), FakeProvider("bright", bias=3), FakeProvider("offline", fail="always")
    panel(ctx, monkeypatch, calm, gone, bright)
    res = retouch_seminar.run(ctx)
    assert res["teachers"] == 2 and res["dropped"] == 1
    s = retouch_seminar.get(ctx, res["id"])
    k = len(s["photo_ids"])
    assert len(calm.calls) == 3 and len(bright.calls) == 2 and len(gone.calls) == 1  # asked once, failed, left out; the first one left writes the advice
    for p in s["photos"].values():
        assert set(p["versions"]) == {"orig", "local", "t0", "t2"}
        assert p["versions"]["t0"]["unchanged"] and p["versions"]["t0"]["gain"] == 0  # judged as the untouched photo, not twice
        assert "t0" not in p["numbers"].values() and p["scores"]["t0"]["same_as"] == "orig" and len(p["numbers"]) == 3
        assert set(p["scores"]["orig"]["by"]) == {"0", "2"}  # both teachers scored every version
        assert p["best"] != "t0"  # with a tie, the version that is the untouched photo is recorded as the untouched photo
    assert calm.calls[1]["images"] == 3 * k and "另一位評審的後製" in calm.calls[2]["text"]
    assert s["teachers"][0]["gain"] == 0 and s["teachers"][2]["gain"] is not None and s["teachers"][1]["error"]

    panel(ctx, monkeypatch, FakeProvider("gone", fail="always"))
    with pytest.raises(CloudError, match="沒有任何一個外部模型"):
        retouch_seminar.run(ctx)
    assert ctx.db.val("SELECT COUNT(*) FROM retouch_sessions") == 1


def test_retouch_photos_prefer_unedited_and_undiscussed(analysed, fakes):
    ctx, _ = analysed
    ids = pick(ctx, 4)
    retouch.save_recipe(ctx, ids[0], {"exposure": 0.4})
    got = retouch_seminar.candidates(ctx, 4)
    assert got[-1] == ids[0] and set(got) == set(ids)  # the one already edited by hand comes last
    with pytest.raises(ValueError, match="至少要兩張"):
        retouch_seminar.run(ctx, photo_ids=[ids[0]])
    first = retouch_seminar.run(ctx, n=2)
    used = retouch_seminar.get(ctx, first["id"])["photo_ids"]
    assert ids[0] not in used and not set(retouch_seminar.candidates(ctx, 2)) & set(used)
    listed = retouch_seminar.choices(ctx)
    assert [p["studied"] > 0 for p in listed] == sorted(p["studied"] > 0 for p in listed)
    assert {p["photo_id"]: p["edited"] for p in listed}[ids[0]] is True and len(retouch_seminar.choices(ctx, "all")) > len(listed)
    assert seminar.studied(ctx) == {}  # the two kinds of seminar keep separate counts


def test_a_cancelled_retouching_seminar_leaves_nothing_behind(analysed, fakes):
    ctx, _ = analysed
    pick(ctx, 3)
    seen = []
    res = retouch_seminar.run(ctx, progress=lambda *a: seen.append(a), cancelled=lambda: len(seen) >= 5)
    assert res == {"cancelled": True} and ctx.db.val("SELECT COUNT(*) FROM retouch_sessions") == 0
    assert notebook.current(ctx, "retouch")["rules"] == []


@pytest.fixture
def client(ctx, library, fakes):
    app = create_app(ctx)
    with TestClient(app) as c:
        c.app_ctx, c.library = ctx, library
        yield c


def test_retouching_seminar_over_http(client):
    analyse(client)
    ctx = client.app_ctx
    o = client.get("/api/retouch-seminar").json()
    assert o["sessions"] == [] and o["knowledge"]["rules"] == [] and o["outgoing"]["photo_ids"] == []
    ids = pick(ctx, 3)
    assert len(client.get("/api/retouch-seminar/choices").json()) == 3
    assert client.get("/api/retouch-seminar", params={"ids": f"{ids[1]},{ids[0]}"}).json()["outgoing"]["photo_ids"] == [ids[1], ids[0]]
    client.post("/api/retouch-seminar/run", json={"n": 3})
    j = wait(client)
    assert j["status"] == "done" and j["result"]["photos"] == 3 and j["result"]["added"] == 2
    sid = j["result"]["id"]
    s = client.get(f"/api/retouch-seminar/{sid}").json()
    assert len(s["photos"]) == 3 and s["advice"]["summary"] and client.get("/api/retouch-seminar/99").status_code == 404
    done = client.post(f"/api/retouch-seminar/{sid}/adopt", json={"photo_id": ids[0], "version": "local"}).json()
    assert done["applied"] == {str(ids[0]): "local"}
    assert [p for p in client.get("/api/photos").json()["items"] if p["id"] == ids[0]][0]["edited"]
    assert client.post(f"/api/retouch-seminar/{sid}/adopt", json={"photo_id": ids[0], "version": "nope"}).status_code == 404

    # the retouching notebook is edited and restored through the same doors as the judging one, by kind
    k = client.put("/api/seminar/knowledge", params={"kind": "retouch"}, json={"rules": ["我自己的後製原則"]}).json()
    assert [r["text"] for r in k["rules"]] == ["我自己的後製原則"] and client.get("/api/seminar").json()["knowledge"]["rules"] == []
    o = client.get("/api/retouch-seminar").json()
    assert [v["source"] for v in o["versions"]] == ["user", "seminar"] and o["sessions"][0]["summary"]["local_n"] == 3
    back = client.post(f"/api/seminar/knowledge/{o['versions'][1]['id']}/restore", params={"kind": "retouch"}).json()
    assert len(back["rules"]) == 2
    assert client.post(f"/api/seminar/knowledge/{o['versions'][1]['id']}/restore").status_code == 404  # not a judging notebook version
    assert client.put("/api/seminar/knowledge", params={"kind": "nope"}, json={"rules": []}).status_code == 400
