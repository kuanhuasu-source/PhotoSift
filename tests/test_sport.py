from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from photosift import faces, imaging, party, pipeline, sport
from photosift.jobs import Job
from photosift.server import create_app

from .conftest import make_photo
from .test_party import FakeEngine, _unit
from .test_server import wait

# Three races, bursts of a few frames each a tenth of a second apart. The subject runs in the last race.
RACES = [  # (minutes after nine, bursts, frames per burst)
    (0, 6, 3),
    (20, 3, 4),
    (45, 4, 5),
]
NO_FACE = {(0, 2), (0, 3)}      # runners too far away for a face
PANNED = (0, 0)                 # the background streaked by panning: the frame measures soft, the runner is sharp
SUBJECT_HIDDEN = (2, 3)         # the subject is in it, but no face was found: the model, shown what they look like, sees them
SHAKEN = (2, 1)                 # the model sees the sharpest-faced frame has the runner smeared
BLINK = (1, 1)                  # the best frame of this burst has eyes closed
REVERSED = (1, 0)               # file names run against the order the frames were shot in


def _subsec(path, digits: str) -> None:
    with Image.open(path) as im:
        ex = im.getexif()
        ex.get_ifd(0x8769)[0x9291] = digits
        im.load()
        data = im.copy()
    data.save(path, "JPEG", quality=92, exif=ex.tobytes())


@pytest.fixture
def raceday(ctx, tmp_path, fakes, monkeypatch):
    vlm, prov = fakes
    root = tmp_path / "relay"
    t0 = datetime(2026, 12, 19, 9, 0)
    where: dict[str, tuple[int, int, int]] = {}
    seed = 0
    for race, (start, nb, nf) in enumerate(RACES):
        for b in range(nb):
            shot = t0 + timedelta(minutes=start, seconds=30 * b)
            for f in range(nf):
                seed += 1
                name = f"R{race}B{b}F{(nf - 1 - f) if (race, b) == REVERSED else f}.jpg"
                make_photo(root / name, 600 + seed, shot, (25.03, 121.56), blur=5 if (race, b) == PANNED else 0, size=(720, 480))
                _subsec(root / name, f"{10 + 20 * f:02d}")
                where[name] = (race, b, f)
    ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(root), time.time()))
    pipeline.analyze(ctx, Job(1, "a", "t"))
    ctx.db.run("UPDATE photos SET category='people'")
    ids = {r["filename"]: r["id"] for r in ctx.db.all("SELECT id, filename FROM photos")}
    at = {where[n]: ids[n] for n in where}  # (race, burst, frame shot) -> photo id

    eng = FakeEngine()
    rng = np.random.default_rng(3)
    kid, other = _unit(rng.normal(size=128)), _unit(rng.normal(size=128))
    for (race, b, f), ph in at.items():
        im, _ = imaging.load_image(ctx.preview(ph, faces.PREVIEW))
        fs = []
        if (race, b) not in NO_FACE and (race, b) != SUBJECT_HIDDEN:
            who = kid if race == 2 else other
            sharp = {1: 160.0, 0: 90.0}.get(f, 70.0) if f != 2 else 30.0  # the second frame is the sharpest; the third soft
            px = 110 if (race, b) != (0, 5) else 60
            fs.append({"box": (0.45, 0.25, 0.08, 0.12), "score": 0.95, "px": px, "sharp": sharp, "emb": _unit(who + rng.normal(scale=0.03, size=128))})
        eng.by_key[FakeEngine.key(np.asarray(im.convert("RGB")))] = fs
    monkeypatch.setitem(faces._engines, str(faces.model_dir(ctx)), eng)
    monkeypatch.setattr(faces, "ensure_models", lambda *a, **k: None)

    by_bytes = {hashlib.sha1(ctx.look_bytes(ph, ctx.settings.local.image_px)).hexdigest(): key for key, ph in at.items()}
    seen = {"bursts": [], "refs": 0}
    plain = vlm.chat_json

    def chat_json(system, user, images=None, schema=None, max_tokens=0, temperature=0.2):
        props = (schema or {}).get("properties", {})
        if "frames" not in props:
            return plain(system, user, images, schema, max_tokens, temperature)
        race, b, f = by_bytes[hashlib.sha1(images[0]).hexdigest()]
        with_ref = "最後一張是" in user
        n = len(images) - 1 - with_ref
        assert n == min(sport.TOP, RACES[race][2])  # the scene, then a close-up of each of the best few frames
        seen["bursts"].append((race, b))
        seen["refs"] += with_ref
        frames = [{"no": k, "focus": "sharp", "eyes_closed": False, "moment": 4 - (k > 1), "flaws": []} for k in range(1, n + 1)]
        if (race, b) == SHAKEN:
            frames[0] = {**frames[0], "focus": "blurry", "flaws": ["模糊"]}
        if (race, b) == BLINK:
            frames[0] = {**frames[0], "eyes_closed": True}
        subject = "unknown" if not with_ref else ("main" if race == 2 else "absent")
        return {"frames": frames, "best": 1, "subject": subject, "caption": "跑者衝過彎道"}

    monkeypatch.setattr(vlm, "chat_json", chat_json)
    events = [r["id"] for r in ctx.db.all("SELECT id FROM events")]
    gid = party.create(ctx, "校慶大隊接力", events, {"kind": "sport", "others": 1})
    return ctx, gid, at, seen, prov


def _burst_of(ctx, gid, at, race, b):
    rows = party._rows(ctx, gid)
    bs, where = sport.index(rows)
    return [r["photo_id"] for r in bs[where[at[(race, b, 0)]]]]


def test_bursts_and_races(raceday):
    ctx, gid, at, *_ = raceday
    p = party.get(ctx, gid)
    assert p["spec"]["px"] == 0 and p["spec"]["quality"] == 95 and p["spec"]["exif"] == "camera"  # full size, the camera's record
    rows = party._rows(ctx, gid)
    assert all(r["ts"] is not None and r["ts"] % 1 > 0 for r in rows)  # the fraction of a second was read
    bs = sport.bursts(rows)
    assert [len(b) for b in bs] == [3] * 6 + [4] * 3 + [5] * 4
    first = bs[6]  # file names run backwards here; the frames are still in the order they were shot
    assert [r["photo_id"] for r in first] == [at[(1, 0, f)] for f in range(4)]
    segs = p["segments"]
    assert [s["n"] for s in segs] == [18, 12, 20] and segs[0]["title"].startswith("第 1 場")
    assert sport.bursts([{"photo_id": 1, "ts": 0.0}, {"photo_id": 2, "ts": 1.0}, {"photo_id": 3, "ts": 2.0}, {"photo_id": 4, "ts": 3.5}]) \
        and len(sport.bursts([{"photo_id": i, "ts": i * 1.0} for i in range(6)])) == 2  # a burst longer than a runner takes is cut


def test_a_race_day_is_sorted_to_the_subject(raceday):
    ctx, gid, at, seen, prov = raceday
    out = party.prepare(ctx, gid, Job(1, "p", "t"), do_look=False)  # first the faces, so the user can say who the subject is
    assert out["faces"]["scanned"] == 50 and not seen["bursts"]
    # the user picks two photos and clicks: on the face in one, on the body where no face was found in the other
    party.update(ctx, gid, spec={"who": "弟弟", "refs": [{"photo_id": at[(2, 0, 1)], "x": 0.49, "y": 0.45},
                                                         {"photo_id": at[(2, 3, 0)], "x": 0.5, "y": 0.4}]})
    spec = party.get(ctx, gid)["spec"]
    assert sport.resolve(ctx, spec["refs"][0]) and sport.resolve(ctx, spec["refs"][1]) is None
    found = sport.subject_faces(ctx, spec, list(at.values()))
    assert {ph for (race, b, f), ph in at.items() if race == 2 and (race, b) != SUBJECT_HIDDEN} == \
        {ctx.db.val("SELECT photo_id FROM faces WHERE id=?", (fid,)) for fid in found}  # every face of the subject, and no one else's
    assert sport.reference(ctx, spec) is not None

    out = party.prepare(ctx, gid, Job(2, "p", "t"))
    # the subject's race read in full and first; the others, only their most promising bursts
    assert seen["bursts"][:4] == [(2, b) for b in range(4)] and len(seen["bursts"]) == 4 + 4 + 3
    assert {b for r, b in seen["bursts"] if r == 0} == {0, 1, 4, 5}  # the faraway bursts were not worth a call
    assert seen["refs"] == 11 and prov.calls == []  # shown what the subject looks like each time; nothing left the computer
    assert out["choose"]["subject"] == 4

    chosen = set(party.chosen_ids(ctx, gid))
    for b in range(4):  # every burst with the subject gives one frame
        assert len(chosen & set(_burst_of(ctx, gid, at, 2, b))) == 1
    assert at[(2, 0, 1)] in chosen  # the sharpest runner
    assert at[(2, 1, 1)] not in chosen  # the model saw it smeared: the next best instead
    assert at[(1, 1, 1)] not in chosen  # eyes closed
    st = party.state(ctx, gid)
    per_race = [sum(1 for p in st["photos"] if p["shared"] and p["part"] == k) for k in range(3)]
    assert per_race == [1, 1, 4]
    panned = {p["photo_id"]: p for p in st["photos"]}[at[(0, 0, 1)]]
    assert panned["blur"] == "sharp"  # the streaked background is not held against it
    bursts = st["sport"]["bursts"]
    assert len(bursts) == 13 and sum(b["subject"] for b in bursts) == 4 and st["sport"]["who"] == "弟弟"
    assert st["sport"]["found"] == {"faces": 15, "photos": 15, "bursts": 4} and st["sport"]["refs"][0]["known"]

    # the user prefers another frame of a burst, and wants nothing from another
    other = at[(2, 0, 3)]
    sport.pick(ctx, gid, other, "pick")
    first_race = next(iter(chosen & set(sum((_burst_of(ctx, gid, at, 0, b) for b in range(6)), []))))
    sport.pick(ctx, gid, first_race, "none")
    party.choose(ctx, gid)
    now = set(party.chosen_ids(ctx, gid))
    assert other in now and at[(2, 0, 1)] not in now
    assert first_race not in now and sum(1 for p in party.state(ctx, gid)["photos"] if p["shared"] and p["part"] == 0) == 1  # another burst instead
    sport.pick(ctx, gid, first_race, "reset")
    party.choose(ctx, gid)
    assert first_race in party.chosen_ids(ctx, gid)

    again = len(seen["bursts"])
    party.prepare(ctx, gid, Job(3, "p", "t"))  # nothing new: no burst read twice
    assert len(seen["bursts"]) == again


def test_kept_at_full_size_with_the_cameras_record_but_no_location(raceday, tmp_path):
    ctx, gid, at, *_ = raceday
    party.prepare(ctx, gid, Job(1, "p", "t"), do_look=False)
    party.update(ctx, gid, spec={"who": "弟弟", "refs": [{"photo_id": at[(2, 0, 1)], "x": 0.49, "y": 0.31}]})
    party.choose(ctx, gid)
    out = party.build(ctx, gid, str(tmp_path / "out"))
    files = sorted((tmp_path / "out").rglob("照片/*.jpg"))
    assert len(files) == out["count"] and out["px"] == 720
    assert any("_弟弟" in f.name for f in files) and any("第1場" in f.name for f in files)
    with Image.open(files[0]) as im:
        assert im.size == (720, 480)
        ex = im.getexif()
        assert ex.get(0x010F) == "TestCam" and ex.get_ifd(0x8769).get(0x9003)  # camera and time kept
        assert 0x8825 not in ex and not ex.get_ifd(0x8825)  # the location is not
    assert not list((tmp_path / "out").rglob("分享文案.txt"))  # no words for a race day kept for oneself


def test_the_subject_is_matched_to_the_faces_clicked_and_not_to_the_ones_refused():
    rng = np.random.default_rng(5)
    kid, twin = _unit(rng.normal(size=128)), None
    twin = _unit(kid + 0.9 * _unit(rng.normal(size=128)))  # another child who looks a bit alike
    cands = [(1, _unit(kid + rng.normal(scale=0.05, size=128))), (2, twin), (3, _unit(rng.normal(size=128)))]
    assert set(sport.match(cands, [kid], [])) == {1, 2}  # close enough to pass on its own
    assert set(sport.match(cands, [kid], [twin])) == {1}  # the user said that one is not him: faces like it go too
    assert sport.match(cands, [], []) == {}


def test_close_up_follows_the_runner(raceday):
    ctx, gid, at, *_ = raceday
    party.prepare(ctx, gid, Job(1, "p", "t"), do_look=False)
    p = party.get(ctx, gid)
    rows = party._rows(ctx, gid)
    sport.measure(ctx, p, rows)
    r = next(r for r in rows if r["photo_id"] == at[(2, 0, 1)])
    assert r["_face"] and r["_pre"] == 1.0
    im = Image.open(__import__("io").BytesIO(sport.close_up(r)))
    assert im.size[0] == im.size[1] and im.size[0] <= 640


def test_http(raceday):
    ctx, gid, at, *_ = raceday
    c = TestClient(create_app(ctx))
    st = c.get(f"/api/parties/{gid}").json()
    assert st["kind"] == "sport" and st["sizes"][0] == 0 and len(st["sport"]["bursts"]) == 13
    assert c.put(f"/api/parties/{gid}", json={"spec": {"kind": "party"}}).json()["kind"] == "sport"  # a race day stays one
    job = c.post(f"/api/parties/{gid}/prepare", json={"faces": True, "look": True}).json()
    wait(c, job["id"])
    st = c.get(f"/api/parties/{gid}").json()
    assert st["shared"] > 0
    faces_in = c.get(f"/api/photos/{at[(2, 0, 1)]}/faces").json()
    assert len(faces_in) == 1 and faces_in[0]["known"] and 0 < faces_in[0]["x"] < 1
    ph = st["sport"]["bursts"][12]["frames"][0]
    st = c.post(f"/api/parties/{gid}/bursts", json={"photo_id": ph, "action": "pick"}).json()
    assert next(p for p in st["photos"] if p["photo_id"] == ph)["mine"] == "keep"
    assert c.post(f"/api/parties/{gid}/bursts", json={"photo_id": ph, "action": "nope"}).status_code == 400
    assert c.post(f"/api/parties/{gid}/bursts", json={"photo_id": 999999, "action": "pick"}).status_code == 404
    assert c.get("/api/parties").json()[0]["kind"] == "sport"
