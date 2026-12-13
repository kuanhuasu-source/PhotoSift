from __future__ import annotations

import hashlib
import io
import json
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import faces, imaging, party, pipeline
from photosift.jobs import Job
from photosift.server import create_app

from .conftest import make_photo
from .test_server import wait

# who is in which photo of the evening, by its place in time. A is the host, C came late and stood at the back
CAST = {"A": range(0, 16), "B": [2, 5, 9, 14, 20], "C": [21, 23], "D": [10]}
SMALL = [3]          # a face too small to tell who it is
CLOSED = 7           # someone blinked
GROUP = 4            # everyone together
SHAKEN = 12          # the model sees the close-up is blurred
SOFT_FACE = {6: "soft", 8: "sharp"}  # faces measured blurred; what the model said about each


class FakeEngine:
    """Stands in for YuNet and SFace: knows each photo by its pixels and returns the faces the cast puts there."""

    def __init__(self):
        self.by_key: dict[float, list[dict]] = {}
        self.calls = 0

    @staticmethod
    def key(rgb: np.ndarray) -> float:
        return round(float(rgb.mean()), 4)

    def look(self, rgb):
        self.calls += 1
        return [dict(f) for f in self.by_key.get(self.key(rgb), [])]


def _unit(v):
    return (v / np.linalg.norm(v)).astype(np.float32)


@pytest.fixture
def evening(ctx, tmp_path, fakes, monkeypatch):
    """Twenty-four photos of one evening in three parts, a blurred one and a second frame of a burst."""
    vlm, prov = fakes
    root = tmp_path / "party"
    t = datetime(2026, 11, 28, 18, 0)
    when = [t + timedelta(minutes=5 * i) for i in range(8)]
    when += [t + timedelta(minutes=90 + 5 * i) for i in range(8)]
    when += [t + timedelta(minutes=210 + 5 * i) for i in range(8)]
    for i, w in enumerate(when):
        make_photo(root / f"P{i:02d}.jpg", 400 + i, w, (25.04, 121.53))
    make_photo(root / "PX.jpg", 470, t + timedelta(minutes=7), (25.04, 121.53), blur=8)
    make_photo(root / "PB.jpg", 400, t + timedelta(seconds=2), (25.04, 121.53), variant=2)
    ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(root), time.time()))
    pipeline.analyze(ctx, Job(1, "a", "t"))
    ctx.db.run("UPDATE photos SET category='people'")  # the stand-in embedder takes some noise for documents
    ids = {r["filename"]: r["id"] for r in ctx.db.all("SELECT id, filename FROM photos")}
    order = [ids[f"P{i:02d}.jpg"] for i in range(24)]

    eng = FakeEngine()
    rng = np.random.default_rng(7)
    base = {k: _unit(rng.normal(size=128)) for k in CAST}
    for i, ph in enumerate(order):
        im, _ = imaging.load_image(ctx.preview(ph, faces.PREVIEW))
        fs = []
        for k, where in CAST.items():
            if i in where:
                fs.append({"box": (0.1 + 0.2 * len(fs), 0.2, 0.1, 0.15), "score": 0.95, "px": 90, "sharp": 20.0 if i in SOFT_FACE else 120.0,
                           "emb": _unit(base[k] + rng.normal(scale=0.03, size=128))})  # fmt: skip
        if i in SMALL:
            fs.append({"box": (0.8, 0.8, 0.03, 0.04), "score": 0.85, "px": 28, "sharp": 40.0, "emb": None})
        eng.by_key[FakeEngine.key(np.asarray(im.convert("RGB")))] = fs
        if i == 0:  # the second frame of the burst shows the same faces
            burst, _ = imaging.load_image(ctx.preview(ids["PB.jpg"], faces.PREVIEW))
            eng.by_key[FakeEngine.key(np.asarray(burst.convert("RGB")))] = [{**f, "emb": _unit(f["emb"] + rng.normal(scale=0.03, size=128))} for f in fs]
    monkeypatch.setitem(faces._engines, str(faces.model_dir(ctx)), eng)
    monkeypatch.setattr(faces, "ensure_models", lambda *a, **k: None)

    # the on-device model's reading of each photo, known by the bytes it is shown
    by_bytes = {hashlib.sha1(ctx.look_bytes(ph, ctx.settings.local.image_px)).hexdigest(): i for i, ph in enumerate(order)}
    for name, i in (("PB.jpg", "burst"), ("PX.jpg", "shaken")):  # the burst's other frame: someone blinked; and a blurred one
        by_bytes[hashlib.sha1(ctx.look_bytes(ids[name], ctx.settings.local.image_px)).hexdigest()] = i
    seen = {"looks": 0, "texts": []}
    plain = vlm.chat_json  # retouching and the rest: the ordinary stand-in

    def chat_json(system, user, images=None, schema=None, max_tokens=0, temperature=0.2):
        props = (schema or {}).get("properties", {})
        if "kind" in props:
            seen["looks"] += 1
            assert len(images) == 2  # the photo and a close-up for judging focus and eyes
            i = by_bytes[hashlib.sha1(images[0]).hexdigest()]
            if i == "burst":
                return {"people": 2, "focus": "sharp", "kind": "people", "eyes_closed": True, "faces": 3, "moment": 4, "share": 2,
                        "flaws": ["閉眼"], "caption": "連拍的另一張"}  # fmt: skip
            if i == "shaken":
                return {"people": 2, "focus": "blurry", "kind": "people", "eyes_closed": False, "faces": 4, "moment": 5, "share": 5,
                        "flaws": [], "caption": "大家在笑"}  # fmt: skip
            focus = "blurry" if i == SHAKEN else SOFT_FACE.get(i, "sharp")
            share, faces_, moment = (3, 3, 2) if i in CAST["C"] else ((5, 5, 4) if i % 2 == 0 else (3, 4, 3))
            return {"people": 8 if i == GROUP else 2, "focus": focus, "kind": "group" if i == GROUP else "people", "eyes_closed": i == CLOSED,
                    "faces": faces_, "moment": moment, "share": share, "flaws": ["閉眼"] if i == CLOSED else ["不存在的缺點"],
                    "caption": f"第 {i} 張：大家在聊天"}  # fmt: skip
        if "titles" in props:
            seen["texts"].append(user)
            return {"titles": ["到場", "開動", "切蛋糕", "多出來的"]}
        if "message" in props:
            return {"message": "地端寫的群組訊息", "parts": [{"title": "x", "line": "地端的一句"}], "thanks": "謝謝"}
        return plain(system, user, images, schema, max_tokens, temperature)

    monkeypatch.setattr(vlm, "chat_json", chat_json)
    events = [r["id"] for r in ctx.db.all("SELECT id FROM events")]
    gid = party.create(ctx, "阿明的生日", events, {"count": 10})
    return ctx, gid, order, ids, eng, seen, prov


def _who(ctx, gid):
    return {c["id"]: c for c in party.coverage(ctx, gid)}


def _name_everyone(ctx, gid, order):
    """Names the groups the way the user would, by looking at whose faces they are."""
    names = {}
    for pe in faces.people(ctx, order):
        first = min(order.index(p) for p in pe["photos"])
        names[pe["id"]] = "阿明" if first == 0 else ("小美" if first == 2 else "阿傑")
    for k, v in names.items():
        faces.name(ctx, k, v)
    return {v: k for k, v in names.items()}


# ---------------------------------------------------------------------- pieces


def test_the_evening_breaks_where_the_camera_went_quiet():
    m = 60
    every5 = [i * 5 * m for i in range(8)]
    times = every5 + [90 * m + t for t in every5] + [210 * m + t for t in every5]
    assert party.split(times) == [0, 8, 16]
    assert party.split(times[:6]) == [0]  # too few photos to cut
    two_alone = every5 + [80 * m, 81 * m] + [200 * m + t for t in every5]  # a part of two photos joins a neighbour
    b = party.split(two_alone)
    assert len(b) == 2 and all(e - s >= 4 for s, e in zip(b, b[1:] + [len(two_alone)]))
    steady = [i * 20 * m for i in range(20)]  # a photo every twenty minutes all night: no quiet spell stands out
    assert party.split(steady) == [0]


def test_a_share_score_puts_open_eyes_and_moments_first():
    row = {"vlm_score": None, "aesthetic": 60}
    look = {"people": 3, "kind": "people", "eyes_closed": False, "faces": 5, "moment": 4, "share": 5, "flaws": []}
    good = party.score({**row, "look": look})
    assert party.score({**row, "look": {**look, "eyes_closed": True}}) == pytest.approx(good - 25)
    assert party.score({**row, "look": {**look, "flaws": ["表情尷尬", "人被切到", "太暗"]}}) == pytest.approx(good - 16)  # at most two count
    assert party.score({**row, "look": None}) < good  # unread: the photo's own quality stands in, modestly
    assert party._clean_look({"kind": "selfie", "faces": 9, "flaws": ["模糊", "亂寫"], "caption": "x" * 99})["kind"] == "other"


def test_only_the_time_a_photo_was_taken_is_kept(tmp_path):
    src = tmp_path / "a.jpg"
    make_photo(src, 1, datetime(2026, 11, 28, 19, 5), (25.04, 121.53))
    ex = Image.Exif()
    ex.load(party._taken_exif(src))
    assert ex.get_ifd(0x8769).get(0x9003) == "2026:11:28 19:05:00"
    assert 0x8825 not in ex and 0x010F not in ex  # no location, no camera
    plain = tmp_path / "b.jpg"
    Image.new("RGB", (10, 10)).save(plain)
    assert party._taken_exif(plain) is None


# -------------------------------------------------------------------- the flow


def test_every_photo_of_the_evening_is_a_candidate(evening):
    ctx, gid, order, ids, *_ = evening
    have = {r["photo_id"] for r in party._rows(ctx, gid)}
    assert have == set(order) | {ids["PB.jpg"], ids["PX.jpg"]}  # burst frames and the blurred one too: the reading decides
    segs = party.get(ctx, gid)["segments"]
    assert [s["n"] for s in segs] == [10, 8, 8] and segs[1]["title"].startswith("第 2 段　19:30")
    st = {p["photo_id"]: p for p in party.state(ctx, gid)["photos"]}
    assert st[ids["PX.jpg"]]["blur"] == "blurry"  # measured, before any model has looked
    assert party.state(ctx, gid)["left_out"] == {"total": 26, "rejected": 0, "documents": 0, "unreadable": 0}
    ctx.db.run("UPDATE photos SET flag='reject' WHERE id=?", (order[3],))
    party.refresh(ctx, gid)
    assert order[3] not in {r["photo_id"] for r in party._rows(ctx, gid)} and party.state(ctx, gid)["left_out"]["rejected"] == 1


def test_preparing_finds_people_reads_photos_and_chooses(evening):
    ctx, gid, order, ids, eng, seen, prov = evening
    out = party.prepare(ctx, gid, Job(1, "p", "t"))
    assert out["faces"]["scanned"] == 26 and out["people"]["new_people"] == 3  # A, B, C; D was seen once
    assert seen["looks"] == 26 and out["parts"]["named"] == 3
    assert [s["title"] for s in party.get(ctx, gid)["segments"]] == ["到場", "開動", "切蛋糕"]
    assert prov.calls == []  # nothing about the evening, not even text, left the computer
    unknown = faces.unknown_faces(ctx, order)
    assert unknown == {"small": 1, "single": 1}

    chosen = party.chosen_ids(ctx, gid)
    assert len(chosen) == 10 and order[CLOSED] not in chosen and order[GROUP] in chosen
    assert ids["PB.jpg"] not in chosen and ids["PX.jpg"] not in chosen  # the blink in the burst, and the blurred one
    st = party.state(ctx, gid)
    per_part = [sum(1 for p in st["photos"] if p["shared"] and p["part"] == k) for k in range(3)]
    assert min(per_part) >= 2  # every part of the evening is in it
    c = next(c for c in party.coverage(ctx, gid) if c["photos"] == 2)
    assert c["shared_good"] == 2  # the late guest, whose photos were not among the best, is still given theirs
    why = {p["photo_id"]: p["why"] for p in st["photos"] if p["shared"]}
    assert all(why[order[i]].startswith("補上") for i in CAST["C"]) and why[order[GROUP]] == "這一段的合照"

    again = eng.calls
    party.prepare(ctx, gid, Job(2, "p", "t"))  # nothing new: no face is looked for twice, no photo read twice
    assert eng.calls == again and seen["looks"] == 26


def test_names_and_the_users_choices_are_kept(evening):
    ctx, gid, order, *_ = evening
    party.prepare(ctx, gid, Job(1, "p", "t"))
    who = _name_everyone(ctx, gid, order)
    assert set(who) == {"阿明", "小美", "阿傑"}
    faces.cluster(ctx, order)  # grouping again keeps what the user named
    assert {c["name"] for c in party.coverage(ctx, gid)} == {"阿明", "小美", "阿傑"}

    drop = party.chosen_ids(ctx, gid)[0]
    keep = order[CLOSED]
    party.decide(ctx, gid, drop, "drop")
    party.decide(ctx, gid, keep, "keep")
    party.choose(ctx, gid)
    chosen = party.chosen_ids(ctx, gid)
    assert drop not in chosen and keep in chosen and len(chosen) == 10
    party.rename_part(ctx, gid, 0, "  大家到了 ")
    party.prepare(ctx, gid, Job(2, "p", "t"), redo=True)  # the model reads everything again; the user's title stays
    assert party.get(ctx, gid)["segments"][0]["title"] == "大家到了"
    assert keep in party.chosen_ids(ctx, gid)

    # someone wrongly grouped: the face goes, and is never put back with them
    ming = who["阿明"]
    face = faces.people(ctx, order)[0]["face_ids"][-1]
    pe = next(p for p in faces.people(ctx, order) if face in p["face_ids"])
    faces.not_them(ctx, face)
    faces.cluster(ctx, order)
    assert all(face not in p["face_ids"] for p in faces.people(ctx, order) if p["id"] == pe["id"])
    assert ming in {p["id"] for p in faces.people(ctx, order)}


def test_without_the_local_model_a_selection_still_comes(evening):
    ctx, gid, order, ids, eng, seen, prov = evening
    from photosift import local_vlm

    def down(*a, **k):
        raise local_vlm.LocalModelError("Ollama 沒有在執行")

    local_vlm.LocalVLM(None).chat_json = down  # the stand-in every caller gets
    out = party.prepare(ctx, gid, Job(1, "p", "t"))
    assert "Ollama" in out["look_error"] and out["choose"]["chosen"] == 10
    assert seen["looks"] == 0


def test_the_words_come_from_text_and_leave_names_out_unless_asked(evening):
    ctx, gid, order, ids, eng, seen, prov = evening
    party.prepare(ctx, gid, Job(1, "p", "t"))
    _name_everyone(ctx, gid, order)
    party.update(ctx, gid, spec={"notes": "謝謝小美訂位", "tone": "溫馨"})
    w = party.write_words(ctx, gid)
    sent = prov.calls[-1]
    assert sent["images"] == 0 and "照片裡有" not in sent["text"] and "不要寫任何人名" in sent["text"]
    assert "謝謝小美訂位" in sent["text"] and "溫暖" in sent["text"] and "「切蛋糕」" in sent["text"]
    assert [p["title"] for p in w["parts"]] == ["到場", "開動", "切蛋糕"] and w["parts"][2]["line"] == "切蛋糕的時候"
    plain = party.words_plain(party.get(ctx, gid))
    assert plain.startswith("照片整理好了") and "【開動】開動的時候" in plain and plain.endswith("下次再聚！")
    assert ctx.db.val("SELECT COUNT(*) FROM cloud_calls WHERE purpose='party_words' AND images=0") == 1

    party.update(ctx, gid, spec={"names": True})
    party.write_words(ctx, gid)
    assert "照片裡有：" in prov.calls[-1]["text"] and "阿傑" in prov.calls[-1]["text"]

    n = len(prov.calls)
    local = party.write_words(ctx, gid, use_cloud=False)  # written on the computer instead
    assert len(prov.calls) == n and local["message"] == "地端寫的群組訊息" and local["parts"][1]["line"] == ""
    party.set_words(ctx, gid, {"message": "我自己改的", "parts": [{"title": "到場", "line": "陸續到了"}]})
    assert party.words_plain(party.get(ctx, gid)).startswith("我自己改的\n\n【到場】陸續到了")


def test_the_folder_for_the_group_chat(evening, tmp_path):
    ctx, gid, order, *_ = evening
    party.prepare(ctx, gid, Job(1, "p", "t"))
    party.write_words(ctx, gid)
    party.update(ctx, gid, spec={"px": 600, "quality": 80})
    assert party.get(ctx, gid)["spec"]["px"] == 1600  # sizes come from a short list
    party.update(ctx, gid, spec={"px": 2048})
    est = party.estimate(ctx, gid)
    out = party.build(ctx, gid, str(tmp_path / "out"), make_zip=True)
    folder = Path(out["folder"])
    files = sorted((folder / "照片").iterdir())
    assert len(files) == 10 and files[0].name.startswith("001_到場") and out["count"] == 10
    for f in files:
        with Image.open(f) as im:
            assert max(im.size) <= 2048 and im.info.get("icc_profile")
            ex = im.getexif()
            assert 0x8825 not in ex and 0x010F not in ex and ex.get_ifd(0x8769).get(0x9003, "").startswith("2026:11:28")
    assert (folder / "封面拼圖.jpg").exists() and (folder / "分享文案.txt").read_text("utf-8").startswith("照片整理好了")
    with Image.open(folder / "封面拼圖.jpg") as im:
        assert im.size == (2048, 2048)
    assert out["bytes"] == sum(f.stat().st_size for f in folder.rglob("*.jpg"))
    assert 0.3 < est["bytes"] / sum(f.stat().st_size for f in files) < 3
    with zipfile.ZipFile(out["zip"]) as z:
        assert len([n for n in z.namelist() if n.endswith(".jpg")]) == 11
    assert party.package_folder(ctx, gid, out["at"]) == folder

    party.update(ctx, gid, spec={"cap_mb": 0.4, "exif": "none"})  # the whole folder must fit in 0.4 MB
    small = party.build(ctx, gid, str(tmp_path / "out"))
    assert small["bytes"] <= 0.4e6 and Path(small["folder"]).name.endswith("_2")
    with Image.open(next((Path(small["folder"]) / "照片").iterdir())) as im:
        assert not len(im.getexif()) or 0x9003 not in im.getexif().get_ifd(0x8769)


def test_the_collage_and_its_highlights():
    tiles = [Image.new("RGB", (300, 200), (200, 50 * i, 50)) for i in range(5)] + [Image.new("RGB", (200, 300), "white")]
    im = party.collage(tiles, "阿明的生日", "2026/11/28　24 張", side=900)
    assert im.size == (900, 900)
    a = np.asarray(im)
    assert (a[400:860, 40:860] != (250, 249, 246)).any(axis=2).mean() > 0.6  # photos fill the space below the title
    look = {"people": 3, "eyes_closed": False, "faces": 4, "moment": 4, "share": 4, "flaws": []}
    rows = [{"photo_id": i, "taken_ts": i, "look": {**look, "kind": "group" if i == 7 else "people"}, "vlm_score": None, "aesthetic": 90 - i}
            for i in range(12)]  # fmt: skip
    part = {i: i // 4 for i in range(12)}
    pick = party.highlights(rows, list(range(12)), part, n=5)
    assert 7 in pick and {0, 4, 8} <= set(pick) and pick == sorted(pick) and len(pick) == 5


# ------------------------------------------------------------------- over http


def test_a_gathering_over_http(evening, tmp_path):
    ctx, gid, order, ids, eng, seen, prov = evening
    with TestClient(create_app(ctx)) as client:
        assert client.post("/api/parties", json={"name": "x", "events": [999]}).status_code == 400
        assert client.get("/api/parties/999").status_code == 404
        lst = client.get("/api/parties").json()
        assert lst[0]["name"] == "阿明的生日" and lst[0]["photos"] == 26
        client.post(f"/api/parties/{gid}/prepare", json={})
        j = wait(client)
        assert j["status"] == "done" and j["result"]["choose"]["chosen"] == 10
        s = client.get(f"/api/parties/{gid}").json()
        assert s["shared"] == 10 and len(s["people"]) == 3 and s["faces"]["scanned"] == 26 and s["looked"] == 26
        person = s["people"][0]
        assert client.get(f"/api/faces/{person['cover_face']}.jpg").headers["content-type"] == "image/jpeg"
        assert client.get(f"/api/people/{person['id']}", params={"party_id": gid}).json()["photos"]
        client.put(f"/api/people/{person['id']}", json={"name": "阿明"})
        s = client.get(f"/api/parties/{gid}").json()
        assert s["people"][0]["name"] == "阿明"
        dropped = next(p["photo_id"] for p in s["photos"] if p["shared"])
        s = client.patch(f"/api/parties/{gid}/photos/{dropped}", json={"mine": "drop"}).json()
        assert s["shared"] == 9
        s = client.post(f"/api/parties/{gid}/choose").json()
        assert s["shared"] == 10 and dropped not in [p["photo_id"] for p in s["photos"] if p["shared"]]
        assert client.put(f"/api/parties/{gid}/parts/9", json={"title": "x"}).status_code == 404
        s = client.put(f"/api/parties/{gid}/parts/2", json={"title": "吹蠟燭"}).json()
        assert s["segments"][2]["title"] == "吹蠟燭"

        text = client.get(f"/api/parties/{gid}/words/text").json()["text"]
        assert "吹蠟燭" in text and "照片裡有" not in text
        s = client.post(f"/api/parties/{gid}/words", json={"use_cloud": True}).json()
        assert s["words"]["message"] and "【吹蠟燭】" in s["words_plain"]
        s = client.put(f"/api/parties/{gid}/words", json={"thanks": "改過的結尾"}).json()
        assert s["words_plain"].endswith("改過的結尾")

        client.post(f"/api/parties/{gid}/retouch")
        j = wait(client)
        assert j["status"] == "done" and j["result"]["looked"] == 10  # only the photos to be shared
        s = client.get(f"/api/parties/{gid}").json()
        pending = len(s["retouch"]["pending"])
        assert pending + s["retouch"]["none"] == 10
        s = client.post(f"/api/parties/{gid}/retouch/decide", json={"action": "accept"}).json()
        assert s["retouch"]["edited"] == pending and s["retouch"]["pending"] == []

        assert client.get(f"/api/parties/{gid}/estimate").json()["bytes"] > 0
        cover = client.get(f"/api/parties/{gid}/cover")
        assert Image.open(io.BytesIO(cover.content)).size == (1200, 1200)
        client.post(f"/api/parties/{gid}/package", json={"dest": str(tmp_path / "share"), "zip": False})
        j = wait(client)
        assert j["status"] == "done" and j["result"]["count"] == 10
        s = client.get(f"/api/parties/{gid}").json()
        assert s["packages"][-1]["exists"]
        assert client.post(f"/api/parties/{gid}/reveal", json={"at": 1.0}).status_code == 404
        assert client.delete(f"/api/parties/{gid}").json()["ok"] and client.get("/api/parties").json() == []


def test_blurred_and_unread_photos_are_not_chosen(evening):
    ctx, gid, order, *_ = evening
    party.prepare(ctx, gid, Job(1, "p", "t"))
    st = {p["photo_id"]: p for p in party.state(ctx, gid)["photos"]}
    assert st[order[SHAKEN]]["blur"] == "blurry"      # the model saw it in the close-up
    assert st[order[6]]["blur"] == "blurry"           # measured soft, and the model did not call it sharp
    assert st[order[8]]["blur"] == "soft" and st[order[8]]["measured_soft"]  # the model saw it sharp: only marked down
    assert st[order[0]]["blur"] == "sharp" and st[order[0]]["read"]
    chosen = set(party.chosen_ids(ctx, gid))
    assert not {order[SHAKEN], order[6], order[CLOSED]} & chosen and len(chosen) == 10

    again = party.choose(ctx, gid)  # nothing changed: the same photos, and it says so
    assert again["added"] == again["removed"] == 0 and again["held_back"] >= 3

    party.decide(ctx, gid, order[SHAKEN], "keep")  # the user's word still wins
    assert order[SHAKEN] in party.chosen_ids(ctx, gid)

    # a reading from before close-ups were used does not choose on its own; it is read again
    ph = order[2]
    old = party._rows(ctx, gid)[2]["look"]
    ctx.db.run("UPDATE party_photos SET look=? WHERE party_id=? AND photo_id=?", (json.dumps({**old, "v": 1}), gid, ph))
    out = party.choose(ctx, gid)
    assert out["unread"] == 1 and ph not in party.chosen_ids(ctx, gid)
    assert party.look(ctx, gid)["looked"] == 1
    assert party.choose(ctx, gid)["unread"] == 0


def test_the_close_up_is_the_largest_face(evening):
    ctx, gid, order, *_ = evening
    data = party.close_up(ctx, order[0], (0.4, 0.4, 0.1, 0.15))
    im = Image.open(io.BytesIO(data))
    assert im.width == im.height and im.width <= 768
    assert Image.open(io.BytesIO(party.close_up(ctx, order[0], None))).width <= 768
