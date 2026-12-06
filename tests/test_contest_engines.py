"""Who judges each step of a contest: the on-device model, one external model, or the panel."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from photosift import cloud, contest
from photosift.server import create_app

from .conftest import FakeProvider
from .test_server import wait

SIZES = {"pool": 8, "calibration": 6, "triage": 0, "finals": 4, "picks": 2}


def scored(ctx, **engines):
    cid = contest.create(ctx, "t", "寧靜", sizes=SIZES)
    if engines:
        contest.set_engines(ctx, cid, engines)
    contest.coach(ctx, cid, engine=contest.engines(contest.get(ctx, cid))["rubric"])
    contest.score_local(ctx, cid)
    return cid


def panel(ctx, monkeypatch, *teachers):
    ctx.settings.cloud.panel = [{"provider": "gemini", "access": "api", "model": t.model, "effort": ""} for t in teachers]
    by = {t.model: t for t in teachers}
    monkeypatch.setattr(cloud, "build", lambda s, spec=None: by[spec["model"]])


def test_engines_default_to_the_external_model_and_are_checked(analysed, fakes):
    ctx, _ = analysed
    cid = contest.create(ctx, "t", "寧靜", sizes=SIZES)
    assert contest.engines(contest.get(ctx, cid)) == {"rubric": "cloud", "calibrate": "cloud", "finals": "cloud"}
    assert contest.set_engines(ctx, cid, {"finals": "local"})["finals"] == "local"
    with pytest.raises(ValueError):
        contest.set_engines(ctx, cid, {"finals": "nobody"})
    with pytest.raises(ValueError):
        contest.set_engines(ctx, cid, {"calibrate": "local"})  # the on-device model cannot check itself


def test_the_on_device_model_writes_the_rubric_with_its_notebook(analysed, fakes):
    from photosift import seminar

    ctx, _ = analysed
    vlm, prov = fakes
    seminar.save_knowledge(ctx, ["主體要清楚"], "", "user")
    cid = scored(ctx, rubric="local")
    r = contest.get(ctx, cid)["rubric"]
    assert r["source"] == "local:fake-vlm" and len(r["criteria"]) >= 2 and sum(c["weight"] for c in r["criteria"]) == 100
    assert any("主體要清楚" in s and "比賽" in s or "主體要清楚" in s for s in vlm.systems)
    assert prov.calls == []  # nothing left the machine


def test_a_contest_can_be_judged_entirely_on_device(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    cid = scored(ctx, rubric="local", calibrate="skip", finals="local")
    with pytest.raises(ValueError, match="不校準"):
        contest.calibrate(ctx, cid)
    out = contest.outgoing(ctx, cid, "finals")
    assert out["mode"] == "local" and out["est_tokens"] == 0 and out["judges"] == ["地端 fake-vlm"]
    s = contest.finals(ctx, cid)
    assert prov.calls == [] and not ctx.db.val("SELECT COUNT(*) FROM cloud_calls")
    assert s["engine"] == "local" and s["ranking"] == [] and s["overall"] and len(s["picks"]) == 2
    finals = [r for r in contest.results(ctx, cid) if r["final"]]
    assert len(finals) == 4 and all(r["final"]["by"] == "地端 fake-vlm" for r in finals)
    assert [r["final_rank"] for r in finals] == [1, 2, 3, 4]  # by its own scores, highest first
    assert finals[0]["final_total"] >= finals[-1]["final_total"]


def test_a_panel_calibrates_and_judges_the_finals_together(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    a, b = FakeProvider("teacher-a"), FakeProvider("teacher-b")
    panel(ctx, monkeypatch, a, b)
    cid = scored(ctx, calibrate="panel", finals="panel")
    names = contest.outgoing(ctx, cid, "calibrate")["judges"]
    assert len(names) == 2 and "teacher-a" in names[0] and "teacher-b" in names[1]
    cal = contest.calibrate(ctx, cid)
    assert cal["engine"] == "panel" and "teacher-a" in cal["provider"] and "teacher-b" in cal["provider"]
    t = [r for r in contest.results(ctx, cid) if r["teacher"]][0]
    assert len(t["teacher"]["panel"]) == 2 and t["teacher_total"] == round(sum(x["total"] for x in t["teacher"]["panel"]) / 2, 1)
    assert sum("coach_notes" in str(c["props"]) or c["props"] == ["notes", "observations"] for c in a.calls + b.calls) == 1  # the lead alone coaches

    s = contest.finals(ctx, cid)
    assert s["engine"] == "panel" and s["voters"] == [x["name"] for x in contest.Jury(ctx, "panel", cid).members]
    assert len(s["ranking"]) == 4 and s["overall"] == "總評"
    assert any("ranking" in c["props"] for c in a.calls) and any("ranking" in c["props"] for c in b.calls)
    logged = {r["contest_id"] for r in ctx.db.all("SELECT contest_id FROM cloud_calls")}
    assert logged == {cid}  # every call is counted against this contest


def test_finals_reuse_calibration_only_from_the_same_judges(analysed, fakes):
    ctx, _ = analysed
    vlm, prov = fakes
    cid = scored(ctx)
    contest.calibrate(ctx, cid)
    sent = len(prov.calls)
    contest.set_engines(ctx, cid, {"finals": "local"})
    contest.finals(ctx, cid)
    assert len(prov.calls) == sent  # judged on device: nothing more sent, and the cloud critiques were not passed off as its own
    assert all(r["final"]["by"] == "地端 fake-vlm" for r in contest.results(ctx, cid) if r["final"])


def test_borda_makes_one_order_from_several():
    top = [{"photo_id": 10 + i, "final_total": 80 - i} for i in range(4)]
    one = [{"no": 4, "why": "a"}, {"no": 3, "why": ""}, {"no": 2, "why": ""}, {"no": 1, "why": ""}]
    two = [{"no": 4, "why": "b"}, {"no": 1, "why": ""}]  # leaves some out: they follow in score order
    got = contest._borda(top, [one, two])
    assert got[0] == {"id": 13, "why": "a"} and [x["id"] for x in got] == [13, 10, 11, 12]  # 10, 11, 12 tie on points: score decides
    assert contest._borda(top, []) == []


def test_engines_over_http(analysed, fakes):
    ctx, _ = analysed
    with TestClient(create_app(ctx)) as client:
        cid = client.post("/api/contests", json={"name": "t", "theme": "寧靜", "sizes": SIZES}).json()["id"]
        c = client.put(f"/api/contests/{cid}/engines", json={"finals": "local", "calibrate": "skip"}).json()
        assert c["engines"] == {"rubric": "cloud", "calibrate": "skip", "finals": "local"}
        assert client.put(f"/api/contests/{cid}/engines", json={"finals": "x"}).status_code == 400
        c = client.post(f"/api/contests/{cid}/coach", json={"engine": "local"}).json()
        assert c["rubric"]["source"].startswith("local:") and c["engines"]["rubric"] == "local"
        c = client.put(f"/api/contests/{cid}", json={"name": "t2", "theme": "寧靜", "sizes": SIZES}).json()
        assert c["engines"]["finals"] == "local"  # an edit to the definition keeps the choice
        assert client.post(f"/api/contests/{cid}/calibrate").status_code == 400
        client.post(f"/api/contests/{cid}/local")
        assert wait(client)["status"] == "done"
        job = client.post(f"/api/contests/{cid}/finals").json()
        assert job["title"] == "地端決選"
        assert wait(client)["status"] == "done"
