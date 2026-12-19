from __future__ import annotations

import time

import numpy as np

from photosift import faces


def _unit(v):
    return (v / np.linalg.norm(v)).astype(np.float32)


def _photos(ctx, n):
    k = ctx.db.val("SELECT COUNT(*) FROM folders")
    fid = ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (f"/x{k}", time.time())).lastrowid
    return [ctx.db.run("INSERT INTO photos(folder_id, path, filename, size, mtime) VALUES (?,?,?,?,?)",
                       (fid, f"/x{k}/{i}.jpg", f"{i}.jpg", 1, 0.0)).lastrowid for i in range(n)]  # fmt: skip


def _face(ctx, photo, emb, px=90, person=None, by_user=0):
    return ctx.db.run("INSERT INTO faces(photo_id, x, y, w, h, score, px, sharp, emb, person_id, by_user) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (photo, 0.4, 0.3, 0.1, 0.15, 0.95, px, 100.0, emb.astype(np.float32).tobytes(), person, by_user)).lastrowid  # fmt: skip


def test_a_name_from_another_event_needs_a_close_face(ctx):
    """Names are shared across the library; a stranger who only roughly resembles a friend does not get the friend's name."""
    rng = np.random.default_rng(1)
    friend = _unit(rng.normal(size=128))
    before, now = _photos(ctx, 3), _photos(ctx, 6)
    pid = ctx.db.run("INSERT INTO people(name, created_at) VALUES ('Emma', ?)", (time.time(),)).lastrowid
    for ph in before:  # named at last month's party: confirmed, a few different looks
        _face(ctx, ph, _unit(friend + rng.normal(scale=0.08, size=128)), person=pid, by_user=1)
    r = rng.normal(size=128)
    r = _unit(r - (r @ friend) * friend)
    stranger = _unit(0.56 * friend + np.sqrt(1 - 0.56**2) * r)  # half like her: close to her average face, far from each actual face
    confirmed = [faces._vec(x["emb"]) for x in ctx.db.all("SELECT emb FROM faces WHERE by_user=1")]
    assert float(faces._unit(np.mean(confirmed, 0)) @ stranger) >= faces.JOIN and max(float(v @ stranger) for v in confirmed) < faces.KNOWN_PAIR
    looks = [_face(ctx, ph, _unit(stranger + rng.normal(scale=0.015, size=128))) for ph in now[:4]]
    really = [_face(ctx, ph, _unit(friend + rng.normal(scale=0.04, size=128))) for ph in now[4:]]
    # an earlier, looser run had already given the stranger her name: it is undone
    ctx.db.run(f"UPDATE faces SET person_id=? WHERE id IN ({','.join(map(str, looks))})", (pid,))
    faces.cluster(ctx, now)
    owner = {r["id"]: r["person_id"] for r in ctx.db.all("SELECT id, person_id FROM faces")}
    assert all(owner[f] == pid for f in really)  # she did come, and is recognised
    assert all(owner[f] != pid for f in looks) and len({owner[f] for f in looks}) == 1  # the stranger is someone new


def test_small_blurred_faces_do_not_chain_a_crowd_into_one_person(ctx):
    rng = np.random.default_rng(2)
    kids = [_unit(rng.normal(size=128)) for _ in range(6)]
    blur = _unit(np.mean(kids, 0))  # small, soft faces drift towards the same blur
    photos = _photos(ctx, 60)
    who = {}
    for i, ph in enumerate(photos[:36]):  # six children, six clear faces each
        who[_face(ctx, ph, _unit(kids[i % 6] + rng.normal(scale=0.05, size=128)))] = i % 6
    for ph in photos[36:]:  # and two dozen tiny faces halfway between all of them
        k = int(rng.integers(6))
        _face(ctx, ph, _unit(0.5 * kids[k] + blur + rng.normal(scale=0.05, size=128)), px=44)
    faces.cluster(ctx, photos)
    groups = {}
    for r in ctx.db.all("SELECT id, person_id FROM faces WHERE person_id IS NOT NULL"):
        groups.setdefault(r["person_id"], []).append(r["id"])
    assert len(groups) == 6
    for members in groups.values():
        assert len({who[f] for f in members if f in who}) == 1  # each group one child
    assert max(len(m) for m in groups.values()) < 20
