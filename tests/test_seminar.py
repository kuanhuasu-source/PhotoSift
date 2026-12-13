"""The seminar: on-device and external models critique the same photos twice, and the on-device one keeps notes."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from photosift import cloud, config, contest, notebook, seminar
from photosift.cloud import CloudError
from photosift.server import create_app

from .conftest import FakeProvider
from .test_server import analyse, wait


def pick(ctx, n: int) -> list[int]:
    alone = "group_id IN (SELECT group_id FROM photos GROUP BY group_id HAVING COUNT(*) = 1)"  # not part of a burst
    ids = [r["id"] for r in ctx.db.all(f"SELECT id FROM photos WHERE error IS NULL AND {alone} ORDER BY id")][:n]
    ctx.db.run(f"UPDATE photos SET flag='pick' WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
    return ids


def panel(ctx, monkeypatch, *teachers: FakeProvider):
    """A panel of stand-in teachers, told apart by model name."""
    ctx.settings.cloud.panel = [{"provider": "gemini", "access": "api", "model": t.model, "effort": ""} for t in teachers]
    by = {t.model: t for t in teachers}
    monkeypatch.setattr(cloud, "build", lambda s, spec=None: by[spec["model"]])


# ------------------------------------------------------------------ notebook


def test_the_notebook_grows_and_is_versioned(ctx):
    assert seminar.knowledge(ctx)["rules"] == [] and seminar.guide(ctx) == ""
    messy = ["1. 先看主體", "- 先看主體", "", "  光線   平淡時照實給分 ", "長" * 300, *[f"原則 {i}" for i in range(20)]]
    k = seminar.save_knowledge(ctx, messy, "學到了", "user")
    texts = [r["text"] for r in k["rules"]]
    assert texts[:2] == ["先看主體", "光線 平淡時照實給分"]  # numbering and bullets go, duplicates merge
    assert len(texts) == 23 and max(len(t) for t in texts) <= notebook.RULE_LEN  # nothing is dropped for being the eleventh
    assert [r["id"] for r in k["rules"]] == list(range(1, 24)) and not any(r["when_en"] for r in k["rules"])
    # a prompt carries only so many general rules: pinned ones first, then the most recent
    pinned = [{**r, "pin": r["text"] == "先看主體"} for r in k["rules"]]
    in_prompt = notebook.general(pinned)
    assert len(in_prompt) == notebook.GENERAL_IN_PROMPT and in_prompt[0]["text"] == "先看主體" and in_prompt[1]["text"] == "原則 19"
    assert seminar.guide(ctx).count("\n- ") == notebook.GENERAL_IN_PROMPT and seminar.guide(ctx).startswith("\n\n")
    first = k["id"]
    seminar.save_knowledge(ctx, ["只留這一條"], "", "user")
    assert [r["text"] for r in seminar.knowledge(ctx)["rules"]] == ["只留這一條"] and [v["active"] for v in seminar.versions(ctx)] == [True, False]
    back = seminar.restore(ctx, first)  # going back only moves the marker: every version stays on file
    assert back["rules"][0]["text"] == "先看主體" and back["id"] == first and [v["active"] for v in seminar.versions(ctx)] == [False, True]
    with pytest.raises(KeyError):
        seminar.restore(ctx, 999)
    assert seminar.knowledge(ctx)["id"] == first  # a version that does not exist changes nothing
    assert seminar.restore(ctx, None)["rules"] == [] and seminar.guide(ctx) == ""  # back to before there was a notebook
    seminar.restore(ctx, first)
    seminar.save_knowledge(ctx, [], "", "user")  # emptied by hand: nothing is put in front of the model any more
    assert seminar.guide(ctx) == "" and len(seminar.versions(ctx)) == 3
    # the retouching notebook is a separate library
    notebook.save(ctx, ["暗部先提亮再看"], kind="retouch")
    assert seminar.knowledge(ctx)["rules"] == [] and "暗部先提亮" in notebook.guide(ctx, kind="retouch") and "修圖師" in notebook.guide(ctx, kind="retouch")


def test_a_seminar_adds_to_the_notebook_and_never_rewrites_it():
    old = notebook.clean(["舊的第一條", {"text": "舊的第二條", "when": "夜景", "when_en": "a night scene"}])
    add = [{"text": "新的一條", "when": "逆光的照片", "when_en": "a backlit photo"}, {"text": "舊的第一條"}, {"text": "對所有照片", "when": "所有照片", "when_en": "any"},
           {"text": "沒有英文描述就比對不了", "when": "某種照片", "when_en": ""}]  # fmt: skip
    rules, added, revised = notebook.amend(old, add, [{"no": 2, "rule": "第二條改寫了"}, {"no": 9, "rule": "沒有這一條"}, {"no": 1, "rule": ""}], 7)
    assert [r["text"] for r in rules] == ["舊的第一條", "第二條改寫了", "新的一條", "對所有照片", "沒有英文描述就比對不了"]
    assert [r["id"] for r in rules] == [1, 2, 3, 4, 5] and rules[1]["when_en"] == "a night scene"  # a reworded rule keeps what it is for
    assert [a["text"] for a in added] == ["新的一條", "對所有照片", "沒有英文描述就比對不了"] and all(a["from"] == 7 for a in added)
    assert revised == [{"id": 2, "before": "舊的第二條", "after": "第二條改寫了"}]
    assert (rules[2]["when"], rules[2]["when_en"]) == ("逆光的照片", "a backlit photo")
    assert (rules[3]["when"], rules[3]["when_en"]) == ("", "") and rules[4]["when_en"] == ""  # for every photo, or unmatchable: general
    assert notebook.lines(rules[1:3]) == "- （夜景）第二條改寫了\n- （逆光的照片）新的一條"
    leaked = notebook.clean(['rule":"針對人物抓拍，先看頭部後面有沒有搶眼的東西', '"text": "「先看主體」"', "規則：這一條本來就以規則兩個字開頭"])
    assert [r["text"] for r in leaked] == ["針對人物抓拍，先看頭部後面有沒有搶眼的東西", "先看主體", "規則：這一條本來就以規則兩個字開頭"]
    many, _, _ = notebook.amend([f"原則 {i}" for i in range(notebook.MAX_LIBRARY)], [{"text": "最新的"}], [], 1)
    assert len(many) == notebook.MAX_LIBRARY and many[-1]["text"] == "最新的" and "原則 0" not in [r["text"] for r in many]


def test_a_photo_is_shown_the_rules_that_fit_it(analysed):
    ctx, _ = analysed
    ids = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE error IS NULL ORDER BY id")]
    seminar.save_knowledge(ctx, ["通用的一條", *[{"text": f"特定 {i}", "when": f"情況 {i}", "when_en": f"a photo of situation {i}"} for i in range(12)]])
    rules = seminar.knowledge(ctx)["rules"]
    shown = {pid: notebook.for_photo(ctx, rules, pid) for pid in ids}
    assert all(got[0]["text"] == "通用的一條" for got in shown.values())  # the general rule goes with every photo
    counts = [len(got) - 1 for got in shown.values()]
    assert max(counts) <= notebook.SPECIFIC_IN_PROMPT and 0 < sum(counts) < len(ids) * 12  # some fit, never all of them
    assert len({tuple(r["id"] for r in got) for got in shown.values()}) > 1  # different photos, different rules
    assert notebook.for_photo(ctx, rules, None) == notebook.for_photo(ctx, rules, 99999) == rules[:1]  # no photo: general only
    one = next(pid for pid, got in shown.items() if len(got) > 1)
    assert f"- （{shown[one][1]['when']}）{shown[one][1]['text']}" in seminar.guide(ctx, one)


def test_agreement_figures():
    def e(overall, other=5):
        return {"scores": {k: (overall if k == "overall" else other) for k, _ in seminar.DIMS}}

    same = seminar.agreement([(e(3), e(3)), (e(5), e(5)), (e(8), e(8))])
    assert same["rank"] == 1.0 and same["gap"] == 0 and same["bias"]["overall"] == 0
    high = seminar.agreement([(e(5, 7), e(3)), (e(7, 7), e(5)), (e(10, 7), e(8))])  # same order, two points generous
    assert high["rank"] == 1.0 and high["gap"] == 2.0 and high["bias"]["overall"] == 2.0 and high["bias"]["color"] == 2.0
    assert seminar.agreement([(e(3), e(8)), (e(5), e(5)), (e(8), e(3))])["rank"] == -1.0
    assert seminar.agreement([])["rank"] is None
    assert seminar._verdict({"gap": 2.0, "rank": 0.2}, {"gap": 1.2, "rank": 0.5}) == "better"
    assert seminar._verdict({"gap": 1.0, "rank": 0.6}, {"gap": 1.6, "rank": 0.3}) == "worse"
    assert seminar._verdict({"gap": 1.0, "rank": 0.6}, {"gap": 1.05, "rank": 0.62}) == "same"  # small moves are noise
    # sorting the photos better while scoring every one of them too high is not an improvement (a real run did this)
    assert seminar._verdict({"gap": 0.36, "rank": 0.907}, {"gap": 0.83, "rank": 1.0}) == "worse"
    assert seminar._verdict({"gap": 0.6, "rank": 0.78}, {"gap": 1.0, "rank": 0.57}) == "worse"
    assert seminar._verdict({"gap": 0.9, "rank": None}, {"gap": 0.5, "rank": None}) == "better"  # too few photos to rank
    assert seminar._verdict({"gap": None, "rank": None}, {"gap": 0.5, "rank": 0.2}) == "same"


# --------------------------------------------------------------- one teacher


def test_a_seminar_follows_the_protocol(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, prov = fakes
    ids = pick(ctx, 5)
    out = seminar.outgoing(ctx)
    assert out["photo_ids"] and set(out["photo_ids"]) <= set(ids) and out["picks"] == 5
    assert len(out["teachers"]) == 1 and out["teachers"][0]["label"] == "評審甲"
    assert out["teachers"][0]["ready"] is False and not out["teachers"][0]["lead"] and out["est_tokens"] == 0  # no key stored in this test
    monkeypatch.setenv("GEMINI_API_KEY", "k")  # an environment variable, so no real keychain is touched
    out = seminar.outgoing(ctx)
    assert out["teachers"][0]["ready"] and out["teachers"][0]["lead"] and out["est_tokens"] > 0
    k = len(out["photo_ids"])

    steps = []
    res = seminar.run(ctx, progress=lambda done, total, msg: steps.append((done, total, msg)))
    assert res["photos"] == k and res["teachers"] == 1 and res["dropped"] == 0 and res["written_by"] == "local"
    assert steps[-1][0] == steps[-1][1] and [s[0] for s in steps] == sorted(s[0] for s in steps)

    # the external model: photos alone; then the small model's first round; then, without photos, its second round
    r1, r2, advice = prov.calls
    assert r1["images"] == k and "小模型" not in r1["text"] and "比賽" not in r1["text"].replace("不考慮任何比賽", "")
    assert r2["images"] == 1 and "小模型的第一輪" in r2["text"] and "你的第一輪" in r2["text"] and "stance" in r2["text"]
    assert advice["images"] == 0 and "它的第二輪" in advice["text"] and "對對方的評價" in advice["text"]
    purposes = [r["purpose"] for r in ctx.db.all("SELECT purpose FROM cloud_calls ORDER BY id")]
    assert purposes == ["seminar_r1", "seminar_r2", "seminar_advice"]
    assert res["tokens"] == ctx.db.val("SELECT SUM(input_tokens + output_tokens) FROM cloud_calls")

    # the on-device model: alone, then having read the teacher, then the notebook, then alone again
    assert vlm.calls == k * 3 + 1
    s = seminar.get(ctx, res["id"])
    one = s["photos"][str(s["photo_ids"][0])]
    assert set(one) >= {"local1", "local2", "local3", "t", "panel1", "panel2"} and one["local2"]["stance"] == "同意"
    assert one["t"]["0"]["r2"]["stance"] == "部分同意" and one["t"]["0"]["r2"]["scores"]["overall"] == one["t"]["0"]["r1"]["scores"]["overall"] + 1
    assert one["panel1"] == {k_: float(v) for k_, v in one["t"]["0"]["r1"]["scores"].items()}  # one teacher: the panel is that teacher
    assert s["r1"]["n"] == k and s["r1"]["gap"] is not None and set(s["r1"]["bias"]) == {d for d, _ in seminar.DIMS}
    t = s["teachers"][0]
    assert t["lead"] and t["error"] is None and t["calls"] == 3 and t["peers"] is None and t["moved"] == 1.0
    assert t["lo"] <= t["mean"] <= t["hi"] and t["local"]["n"] == k

    # the advice is tidied: each rule says which photos it is for, and duplicates are dropped
    offered = s["advice"]["rules"]
    assert [r["text"][:6] for r in offered] == ["先找出主體；", "逆光時先判斷", "光線平淡時，"] and s["advice"]["habits"][0]["pattern"] == "分數缺乏鑑別度"
    assert (offered[0]["when"], offered[0]["when_en"]) == ("", "") and offered[1]["when_en"] == "a backlit photo with subjects in silhouette"
    # the notebook gets the rules it chose, in its own words, each keeping the teacher's word on which photos it is for
    now = seminar.knowledge(ctx)
    assert now["seminar_id"] == res["id"] and now["source"] == "seminar" and now["rules"] == s["rules_after"] == s["added"]
    assert [r["text"][-5:] for r in now["rules"]] == ["第 1 條", "第 2 條"] and now["rules"][1]["when"] == "逆光或剪影的照片" and res["added"] == 2
    assert all(r["from"] == res["id"] for r in now["rules"]) and s["revised"] == [] and s["first_try"] is None
    assert s["rules_before"] == [] and s["reflection"].startswith("測試文字")
    assert s["retest"]["verdict"] == "same" and s["retest"]["after"]["n"] == k and s["adopted"] and res["adopted"]
    assert s["knowledge_before"] is None and s["knowledge_after"] == now["id"]

    # from now on the notebook is in front of the on-device model: the retest, a contest's first cut, the next seminar
    guide = seminar.guide(ctx)  # with no photo in hand: the general rules
    assert guide and guide.count("\n- ") == 1 and guide in vlm.systems[-1] and guide not in vlm.systems[0]
    c = {"id": 1, "rubric": {"judge_brief": "評審須知", "criteria": []}, "brief": {"theme": "旅途"}, "calibration": {"notes": "技術打嚴一點"}}
    system, _ = contest.local_prompt(c, ctx)
    assert guide in system and system.index(guide) < system.index("技術打嚴一點")  # general principles first, this contest's notes after
    assert seminar.guide(ctx) not in contest.local_prompt(c, None)[0]

    o = seminar.overview(ctx)
    assert len(o["sessions"]) == 1 and o["sessions"][0]["had_rules"] == 0 and o["knowledge"]["rules"] == now["rules"]
    vlm.systems.clear()
    again = seminar.run(ctx)
    assert guide in vlm.systems[0]  # the next seminar's first round is the exam
    second = seminar.get(ctx, again["id"])
    assert seminar.overview(ctx)["sessions"][1]["had_rules"] == 2 and second["rules_before"] == now["rules"]
    # the second seminar added its two rules to the first one's two: nothing learned earlier was lost
    assert [r["text"] for r in second["rules_after"]][:2] == [r["text"] for r in now["rules"]] and len(second["rules_after"]) == 4
    assert [r["from"] for r in second["rules_after"]] == [res["id"], res["id"], again["id"], again["id"]] and again["rules"] == 4


def test_photos_come_from_the_users_picks(analysed, fakes):
    ctx, _ = analysed
    with pytest.raises(ValueError, match="至少要兩張"):
        seminar.run(ctx)
    burst = [r["id"] for r in ctx.db.all(
        "SELECT id FROM photos WHERE group_id IN (SELECT group_id FROM photos GROUP BY group_id HAVING COUNT(*) > 1) ORDER BY id")]
    assert len(burst) == 3
    ctx.db.run(f"UPDATE photos SET flag='pick' WHERE id IN ({','.join('?' * len(burst))})", tuple(burst))
    singles = pick(ctx, 4)
    got = seminar.candidates(ctx, 12)
    assert len([i for i in got if i in burst]) == 1 and len(got) == 5  # three frames of one burst count once
    first = seminar.run(ctx, n=2)
    used = seminar.get(ctx, first["id"])["photo_ids"]
    assert not set(seminar.candidates(ctx, 2)) & set(used)  # ones not yet discussed come first
    explicit = seminar.run(ctx, photo_ids=[singles[0], singles[1], singles[0], 99999])
    assert seminar.get(ctx, explicit["id"])["photo_ids"] == singles[:2]

    # every photo carries how often it has been discussed, and the ones discussed least are offered first
    seen = seminar.studied(ctx)
    assert sum(seen.values()) == 4 and max(seen.values()) <= 2
    nxt = seminar.outgoing(ctx, 3)
    assert nxt["studied"] == {str(i): seen.get(i, 0) for i in nxt["photo_ids"]} and not nxt["chosen"]
    assert nxt["fresh"] == sum(1 for i in nxt["photo_ids"] if i not in seen) and nxt["picks_fresh"] == len(burst) + len(singles) - len(seen)
    counts = [seen.get(i, 0) for i in seminar.candidates(ctx, 12)]
    assert counts == sorted(counts)  # never discussed, then once, then twice
    mine = seminar.outgoing(ctx, 3, [singles[0], singles[1]])
    assert mine["chosen"] and mine["photo_ids"] == singles[:2] and mine["fresh"] == sum(1 for i in singles[:2] if i not in seen)
    picks = seminar.choices(ctx)
    assert {p["photo_id"] for p in picks} == set(burst) | set(singles) and all(p["picked"] for p in picks)
    order = [p["studied"] > 0 for p in picks]
    assert order == sorted(order) and {p["photo_id"]: p["studied"] for p in picks} == {i: seen.get(i, 0) for i in set(burst) | set(singles)}
    everything = seminar.choices(ctx, "all")
    assert len(everything) > len(singles) and not all(p["picked"] for p in everything)  # the library, one frame per burst
    assert len([p for p in everything if p["photo_id"] in burst]) == 1


def test_the_notebook_survives_a_model_that_writes_nothing(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 3)
    seminar.save_knowledge(ctx, ["舊的原則"], "", "user")
    real = vlm.chat_json
    monkeypatch.setattr(vlm, "chat_json", lambda system, user, images=None, schema=None, **k: (
        {"reflection": "", "adopt": [], "revise": []} if "adopt" in schema["properties"] else real(system, user, images, schema, **k)))  # fmt: skip
    res = seminar.run(ctx)
    assert res["written_by"] == "teacher" and res["added"] == 3
    rules = seminar.knowledge(ctx)["rules"]
    # the advice as the teacher gave it, after the old rule, which is still there
    assert [r["text"][:4] for r in rules] == ["舊的原則", "先找出主", "逆光時先", "光線平淡"] and seminar.knowledge(ctx)["source"] == "teacher"


def test_a_notebook_that_makes_it_worse_is_not_put_to_use(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 4)
    old = seminar.save_knowledge(ctx, ["原本的原則"], "", "user")
    real = vlm.chat_json

    def harsh_after_notes(system, user, images=None, schema=None, **k):
        d = real(system, user, images, schema, **k)
        if ("我的話" in system or "修正過" in system) and "overall" in d:  # with the new rules it marks everything down hard
            d = {**d, **{dim: 1 for dim, _ in seminar.DIMS}}
        return d

    monkeypatch.setattr(vlm, "chat_json", harsh_after_notes)
    res = seminar.run(ctx)
    s = seminar.get(ctx, res["id"])
    assert res["verdict"] == "worse" and res["adopted"] is False and s["adopted"] is False
    assert s["retest"]["after"]["gap"] > s["retest"]["before"]["gap"]
    # it was told which way it had gone wrong and reworded what it had added, and that did not help either
    assert s["first_try"]["retest"]["verdict"] == "worse" and [a["text"][:3] for a in s["first_try"]["added"]] == ["我的話", "我的話"]
    assert [a["text"][:3] for a in s["added"]] == ["修正過", "修正過"] and s["added"][1]["when"] == "逆光或剪影的照片"
    assert seminar.knowledge(ctx)["id"] == old["id"] and seminar.guide(ctx).endswith("原本的原則")  # still judging by the old notebook
    kept = [v for v in seminar.versions(ctx) if v["id"] == s["knowledge_after"]][0]
    assert kept["active"] is False and kept["rules"] == s["rules_after"] and kept["seminar_id"] == res["id"]  # on file, to adopt by hand
    assert kept["rules"][0]["text"] == "原本的原則" and len(kept["rules"]) == 3  # what was held back is this session's additions
    assert seminar.overview(ctx)["sessions"][0]["adopted"] is False
    assert seminar.restore(ctx, s["knowledge_after"])["rules"] == s["rules_after"]


def test_a_rule_applied_too_widely_is_put_right_by_the_model_itself(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 4)
    real = vlm.chat_json

    def generous_until_mended(system, user, images=None, schema=None, **k):
        d = real(system, user, images, schema, **k)
        if "我的話" in system and "overall" in d:  # the first wording makes it mark everything up
            d = {**d, **{dim: 10 for dim, _ in seminar.DIMS}}
        return d

    monkeypatch.setattr(vlm, "chat_json", generous_until_mended)
    steps = []
    res = seminar.run(ctx, progress=lambda done, total, msg: steps.append((done, total, msg)))
    s = seminar.get(ctx, res["id"])
    assert s["first_try"]["retest"]["verdict"] == "worse" and s["first_try"]["retest"]["after"]["bias"]["overall"] > 0
    assert res["verdict"] == "same" and res["adopted"] and [a["text"][:3] for a in s["added"]] == ["修正過", "修正過"]
    now = seminar.knowledge(ctx)
    assert now["id"] == s["knowledge_after"] and [r["text"][:3] for r in now["rules"]] == ["修正過", "修正過"]
    assert len(seminar.versions(ctx)) == 2 and steps[-1][0] == steps[-1][1] and all(d <= t for d, t, _ in steps)  # the extra retest is counted
    fix = [c for c in steps if "修正筆記" in c[2]]
    assert len(fix) == res["photos"]


def test_one_bad_local_answer_does_not_waste_the_seminar(analysed, fakes, monkeypatch):
    from photosift import local_vlm

    ctx, _ = analysed
    vlm, prov = fakes
    pick(ctx, 4)
    real, n = vlm.chat_json, {"k": 0}

    def flaky(system, user, images=None, schema=None, **k):
        n["k"] += 1
        if n["k"] in (2, 6, 11):  # one photo in the first round, one in the second, one in the retest
            raise local_vlm.LocalModelError("沒有回應")
        return real(system, user, images, schema, **k)

    monkeypatch.setattr(vlm, "chat_json", flaky)
    res = seminar.run(ctx)
    s = seminar.get(ctx, res["id"])
    assert res["photos"] == 3 and prov.calls[0]["images"] == 3  # the photo it could not judge was never sent out
    stuck = [p for p in s["photos"].values() if "沒有回應" in p["local2"]["changed"]]
    assert len(stuck) == 1 and stuck[0]["local2"]["scores"] == stuck[0]["local1"]["scores"]
    assert s["retest"] is None and res["verdict"] is None and seminar.knowledge(ctx)["rules"]  # notebook kept, retest skipped

    monkeypatch.setattr(vlm, "chat_json", lambda *a, **k: (_ for _ in ()).throw(local_vlm.LocalModelError("連不上")))
    calls = len(prov.calls)
    with pytest.raises(local_vlm.LocalModelError):
        seminar.run(ctx)
    assert len(prov.calls) == calls  # the model is not there: nothing was sent to anyone


# -------------------------------------------------------------------- a panel


def test_a_panel_of_teachers_reads_each_other(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    vlm, _ = fakes
    pick(ctx, 5)
    a, b, c = FakeProvider("strict"), FakeProvider("generous", bias=3), FakeProvider("offline", fail="always")
    panel(ctx, monkeypatch, a, c, b)
    assert [t["label"] for t in seminar.outgoing(ctx)["teachers"]] == ["評審甲", "評審乙", "評審丙"]
    res = seminar.run(ctx)
    assert res["teachers"] == 2 and res["dropped"] == 1  # one could not be reached; the seminar went on
    s = seminar.get(ctx, res["id"])
    strict, offline, generous = s["teachers"]
    assert offline["error"] == "這位評審連不上" and offline["calls"] == 0 and offline["peers"] is None and offline["mean"] is None
    assert strict["lead"] and not generous["lead"] and len(a.calls) == 3 and len(b.calls) == 2  # only the lead writes the advice
    assert strict["peers"]["rank"] > 0.9 and strict["peers"]["bias"]["overall"] < 0 < generous["peers"]["bias"]["overall"]
    assert generous["mean"] > strict["mean"] and strict["name"] == "Gemini・strict"

    # round 2: each teacher is shown the small model and the other teacher, by letter, never by vendor
    r2 = a.calls[1]["text"]
    assert "小模型的第一輪" in r2 and "評審丙的第一輪" in r2 and "generous 對" in r2 and "評審乙" not in r2 and "另外 1 位評審" in r2
    assert "Gemini" not in r2
    # the on-device model was shown both, and the panel's view is their mean
    one = s["photos"][str(s["photo_ids"][0])]
    assert set(one["t"]) == {"0", "2"}
    assert one["panel1"]["overall"] == (one["t"]["0"]["r1"]["scores"]["overall"] + one["t"]["2"]["r1"]["scores"]["overall"]) / 2
    assert "評審團的平均" in a.calls[2]["text"] and "另外 1 位評審" in a.calls[2]["text"]
    assert s["local"]["model"] == "fake-vlm" and seminar.overview(ctx)["sessions"][0]["teachers"] == ["Gemini・strict", "Gemini・generous"]
    usage = ctx.db.all("SELECT purpose, COUNT(*) n FROM cloud_calls GROUP BY purpose ORDER BY purpose")
    assert [(r["purpose"], r["n"]) for r in usage] == [("seminar_advice", 1), ("seminar_r1", 2), ("seminar_r2", 2)]


def test_the_advice_passes_to_the_next_teacher(analysed, fakes, monkeypatch):
    ctx, _ = analysed
    pick(ctx, 4)
    lead, second = FakeProvider("lead", fail="round2"), FakeProvider("second")
    panel(ctx, monkeypatch, lead, second)
    res = seminar.run(ctx)
    s = seminar.get(ctx, res["id"])
    assert res["teachers"] == 1 and s["teachers"][0]["error"] and s["teachers"][1]["lead"] and s["model"] == "second"
    assert set(s["photos"][str(s["photo_ids"][0])]["panel2"]) == {d for d, _ in seminar.DIMS}

    # a teacher who skips most of the photos is left out; nobody left means the seminar stops with the reasons
    panel(ctx, monkeypatch, FakeProvider("lazy", cover=1), FakeProvider("gone", fail="always"))
    before = ctx.db.val("SELECT COUNT(*) FROM seminars")
    with pytest.raises(CloudError, match="沒有任何一個外部模型完成評價.*lazy.*沒有評完.*gone.*連不上"):
        seminar.run(ctx)
    assert ctx.db.val("SELECT COUNT(*) FROM seminars") == before


def test_a_cancelled_seminar_leaves_nothing_behind(analysed, fakes):
    ctx, _ = analysed
    pick(ctx, 3)
    seen = []
    res = seminar.run(ctx, progress=lambda *a: seen.append(a), cancelled=lambda: len(seen) >= 4)
    assert res == {"cancelled": True} and ctx.db.val("SELECT COUNT(*) FROM seminars") == 0 and seminar.knowledge(ctx)["rules"] == []


# ------------------------------------------------------------ specs and effort


def test_specs_fill_in_from_settings():
    s = config.Settings()
    s.cloud.models["claude"], s.cloud.efforts["claude"] = "claude-opus-5-5", "high"
    assert cloud.spec_of(s, {"provider": "claude"}) == {"provider": "claude", "access": "api", "model": "claude-opus-5-5", "effort": "high"}
    assert cloud.spec_of(s, {"provider": "claude", "effort": ""})["effort"] == ""  # an explicit "vendor default" wins
    assert cloud.spec_of(s, {"provider": "gemini", "effort": "max"})["effort"] == ""  # a level this vendor does not have
    assert cloud.spec_of(s, {"provider": "gemini", "access": "cli", "effort": "high"}) == {"provider": "gemini", "access": "cli", "model": "", "effort": ""}
    assert cloud.spec_of(s)["provider"] == s.cloud.provider
    with pytest.raises(CloudError):
        cloud.spec_of(s, {"provider": "nope"})
    assert cloud.describe({"provider": "openai", "access": "cli", "model": "", "effort": "high"}) == "GPT・預設模型・命令列・effort high"

    assert cloud.panel_specs(s) == [cloud.spec_of(s)]  # no panel: the provider in use
    same = {"provider": "gemini", "model": "gemini-4-argon", "effort": "low"}
    s.cloud.panel = [same, dict(same), {"provider": "bogus"}, "junk", *[{"provider": "gemini", "model": f"m{i}"} for i in range(6)]]
    specs = cloud.panel_specs(s)
    assert len(specs) == cloud.MAX_PANEL and specs[0]["effort"] == "low" and specs[1]["model"] == "m0"
    assert set(cloud.SUGGESTED) == {"as_of", *cloud.PROVIDERS}
    for (name, access), levels in cloud.EFFORTS.items():
        assert access in cloud.ACCESS[name] and (not levels or cloud.SUGGESTED[name]["effort"] in levels)
    # every way of reaching a provider has effort levels (maybe none) and a list of models to offer
    ways = {(name, access) for name, accesses in cloud.ACCESS.items() for access in accesses}
    assert set(cloud.EFFORTS) == ways == set(cloud.MODELS) and all(len(v) >= 3 for v in cloud.MODELS.values())
    for name in cloud.PROVIDERS:  # the suggestions are among the candidates offered for the API
        offered = [m for m, _ in cloud.MODELS[(name, "api")]]
        assert cloud.SUGGESTED[name]["model"] == offered[0] and cloud.SUGGESTED[name]["saver"] in offered


def test_effort_reaches_each_vendor(monkeypatch):
    sent = {}
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}

    from photosift.cloud import gemini, openai

    def post(url, body, headers, label, **k):
        sent[label] = body
        if label == "GPT":
            return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}], "usage": {}}
        return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}, "finishReason": "STOP"}], "usageMetadata": {}}

    monkeypatch.setattr(openai, "post_json", post)
    monkeypatch.setattr(gemini, "post_json", post)
    s = config.Settings()
    monkeypatch.setattr(config, "get_api_key", lambda name: "k")
    cloud.build(s, {"provider": "openai", "model": "gpt-x", "effort": "xhigh"}).generate(system="s", parts=["x"], schema=schema)
    assert sent["GPT"]["reasoning_effort"] == "xhigh"
    cloud.build(s, {"provider": "openai", "model": "gpt-x", "effort": ""}).generate(system="s", parts=["x"], schema=schema)
    assert "reasoning_effort" not in sent["GPT"]  # empty leaves the vendor's default alone
    cloud.build(s, {"provider": "gemini", "model": "g", "effort": "low"}).generate(system="s", parts=["x"], schema=schema)
    assert sent["Gemini"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    cloud.build(s, {"provider": "gemini", "model": "g", "effort": ""}).generate(system="s", parts=["x"], schema=schema)
    assert "thinkingConfig" not in sent["Gemini"]["generationConfig"]

    claude = cloud.build(s, {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "high"})

    class Messages:
        def create(self, **kw):
            sent["claude"] = kw
            raise RuntimeError("stop here")

    monkeypatch.setattr(claude.client, "messages", Messages())
    monkeypatch.setattr(claude.client.beta, "messages", Messages())
    with pytest.raises(RuntimeError):
        claude.generate(system="s", parts=["x"], schema=schema)
    assert sent["claude"]["output_config"] == {"format": {"type": "json_schema", "schema": schema}, "effort": "high"}


# --------------------------------------------------------------------- server


@pytest.fixture
def client(ctx, library, fakes):
    app = create_app(ctx)
    with TestClient(app) as c:
        c.app_ctx, c.library = ctx, library
        yield c


def test_seminar_over_http(client):
    analyse(client)
    ctx = client.app_ctx
    o = client.get("/api/seminar").json()
    assert o["sessions"] == [] and o["knowledge"]["rules"] == [] and o["outgoing"]["photo_ids"] == [] and o["picks"] == 0
    assert client.post("/api/seminar/run", json={}).status_code == 200
    j = wait(client)
    assert j["status"] == "error" and "至少要兩張" in j["error"]
    pick(ctx, 4)
    o = client.get("/api/seminar", params={"n": 3}).json()
    assert len(o["outgoing"]["photo_ids"]) == 3 and o["outgoing"]["teachers"][0]["name"] and o["outgoing"]["fresh"] == 3
    offered = client.get("/api/seminar/choices").json()
    assert len(offered) == 4 and all(p["studied"] == 0 and p["picked"] for p in offered)
    assert len(client.get("/api/seminar/choices", params={"source": "all"}).json()) > 4
    two = [offered[3]["photo_id"], offered[0]["photo_id"]]
    mine = client.get("/api/seminar", params={"ids": ",".join(map(str, two))}).json()["outgoing"]
    assert mine["photo_ids"] == two and mine["chosen"]  # the user's own choice, in the user's order
    client.post("/api/seminar/run", json={"n": 3})
    j = wait(client)
    assert j["status"] == "done" and j["result"]["photos"] == 3 and j["result"]["rules"] == 2 and j["result"]["added"] == 2
    s = client.get(f"/api/seminar/{j['result']['id']}").json()
    j_rules = s["rules_after"]
    assert s["advice"]["summary"] and len(s["photos"]) == 3 and s["dims"][0] == ["composition", "構圖"]
    assert client.get("/api/seminar/999").status_code == 404

    mine = [*j_rules, "我自己加的原則", "我自己加的原則"]
    mine[0] = {**mine[0], "pin": True, "text": "我改過的第一條"}
    k = client.put("/api/seminar/knowledge", json={"rules": mine}).json()
    assert [r["text"] for r in k["rules"]] == ["我改過的第一條", j_rules[1]["text"], "我自己加的原則"] and k["source"] == "user"
    assert k["rules"][0]["pin"] and k["rules"][0]["id"] == j_rules[0]["id"] and k["rules"][1]["when"] == "逆光或剪影的照片"
    o = client.get("/api/seminar").json()
    assert [v["source"] for v in o["versions"]] == ["user", "seminar"] and o["sessions"][0]["teachers"]
    assert o["in_prompt"] == [k["rules"][0]["id"], k["rules"][2]["id"]] and o["general_in_prompt"] == notebook.GENERAL_IN_PROMPT  # the general ones
    back = client.post(f"/api/seminar/knowledge/{o['versions'][1]['id']}/restore").json()
    assert [r["text"] for r in back["rules"]] == [r["text"] for r in j_rules] and client.post("/api/seminar/knowledge/999/restore").status_code == 404
    assert client.post("/api/seminar/knowledge/0/restore").json()["rules"] == []  # 0: back to having no notebook
    assert len(client.get("/api/seminar").json()["versions"]) == 2  # nothing was lost by going back
    client.post(f"/api/seminar/knowledge/{o['versions'][1]['id']}/restore")

    st = client.get("/api/settings").json()
    assert st["efforts"]["claude/api"][-1] == "max" and st["efforts"]["gemini/cli"] == [] and st["suggested"]["as_of"]
    assert st["models"]["claude/api"][0] == {"id": "claude-opus-5-5", "note": "建議：判斷力和價格的平衡"} and "gemini/agy" in st["models"]
    assert client.get("/api/models/cloud/gemini", params={"access": "agy"}).json() == {"models": ["fake-cloud"]}  # asked of the provider itself
    assert st["panel"][0]["name"] and st["cli_capable"] == ["claude", "openai", "gemini"]
    body = st["settings"]
    body["cloud"]["panel"] = [{"provider": "gemini", "access": "api", "model": "gemini-4-argon", "effort": "medium"},
                              {"provider": "claude", "access": "cli", "model": "", "effort": "high"}]  # fmt: skip
    assert client.put("/api/settings", json=body).status_code == 200
    assert [p["name"] for p in client.get("/api/settings").json()["panel"]] == ["Gemini・gemini-4-argon・effort medium", "Claude・預設模型・命令列・effort high"]
    assert json.dumps(client.get("/api/seminar").json()["outgoing"]["teachers"][1]["label"], ensure_ascii=False) == '"評審乙"'


def test_retired_models_point_to_ones_still_offered(ctx):
    offered = {m for v in cloud.MODELS.values() for m, _ in v}
    for name, r in cloud.RETIRED.items():
        assert r["use"] in offered and name not in offered and r["what"]
    assert cloud.SUGGESTED["gemini"]["model"] not in cloud.RETIRED
    with TestClient(create_app(ctx)) as client:
        assert client.get("/api/settings").json()["retired"]["gemini-4-argon"]["use"] == "gemini-4-carbon"
