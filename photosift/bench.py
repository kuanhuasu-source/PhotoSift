"""Which on-device model does each job best: measured on the user's own photos, judged by the external panel.

Every candidate model does the same work on the same photos, with and without the notebooks the seminars wrote:
describing and tagging each photo, scoring it, and proposing an edit. Speed and how often the answer is unusable
are measured here. Quality needs a judge that can see:

- scoring is compared with the panel's own scores for the same photos (each teacher scores once; their mean is the
  reference), by how alike the photos are ranked and how far apart the numbers are;
- descriptions are rated by the lead teacher, all models' descriptions of a photo side by side under letters, in an
  order that changes from photo to photo, so it cannot favour a name;
- edits are scored blind, with the untouched photo among them, on part of the photos (each edit is another picture).

The lead teacher then reads the numbers (no photos) and writes which model to use for what, and why. Nothing changes
until the user applies it.
"""

from __future__ import annotations

import json
import random
import statistics
import time

from . import cloud, editing, imaging, local_vlm, notebook, retouch, seminar
from .cloud import Img
from .config import LocalSettings
from .context import Ctx

PHOTOS, MAX_PHOTOS, MAX_MODELS = 24, 40, 4
RETOUCH_PHOTOS = 8       # edits are judged on this many of the photos: each one is several more pictures to send
CHUNK = 8                # photos per request when the teachers score or rate
EVAL_PX, EDIT_PX = 640, 512
VARIANTS = (("plain", "不帶筆記"), ("notes", "帶研習筆記"))
LETTERS = "ABCDEFGH"


def candidates(ctx: Ctx) -> dict:
    """The installed models that can see, with their size; and which are in use now."""
    st = local_vlm.LocalVLM(ctx.settings.local).status()
    models = [m for m in st.get("models") or [] if m.get("vision")]
    error = None if models else (st.get("error") or "找不到能看圖的地端模型。")
    s = ctx.settings.local
    return {"models": models, "error": error, "annotator": s.model, "judge": s.judge_model or s.model}


def pick(ctx: Ctx, n: int = PHOTOS) -> list[int]:
    """A spread of the library: every subject in turn, the user's picks and the rest, best and plain."""
    rows = ctx.db.all("SELECT id, category, flag, COALESCE(vlm_score, prefilter, 0) q FROM photos "
                      "WHERE error IS NULL AND is_best=1 AND COALESCE(flag,'') != 'reject' ORDER BY q DESC")  # fmt: skip
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["category"] or "", []).append(r)
    for rs in by.values():  # within a subject: best, worst, second best, second worst... so good and plain both appear
        order = []
        while rs:
            order.append(rs.pop(0))
            if rs:
                order.append(rs.pop())
        rs.extend(order)
    out: list[int] = []
    while len(out) < n and any(by.values()):
        for cat in sorted(by, key=lambda c: -len(by[c])):
            if by[cat] and len(out) < n:
                out.append(by[cat].pop(0)["id"])
    return out


def _teachers(ctx: Ctx) -> list[dict]:
    ts = seminar._panel(ctx)
    for t in ts:
        try:
            t["prov"] = cloud.build(ctx.settings, t)
        except Exception as e:
            t["error"] = str(e)[:300]
    return ts


def outgoing(ctx: Ctx, models: list[str], ids: list[int] | None = None, roles: list[str] | None = None) -> dict:
    """What the evaluation would send out and roughly what it costs, before anything is sent."""
    ids = ids or pick(ctx)
    roles = roles or ["annotate", "judge", "retouch"]
    k, m = len(ids), max(len(models), 1)
    ts = seminar._panel(ctx)
    per = cloud.estimate_image_tokens(EVAL_PX)
    est = 0
    if "judge" in roles:
        est += len(ts) * (k * per + k * 120 + 800)  # every teacher scores every photo once
    if "annotate" in roles:
        est += k * per + k * m * 2 * 90 + k * m * 2 * 40 + 1500  # the lead teacher rates every description
    if "retouch" in roles:
        r = min(k, RETOUCH_PHOTOS)
        est += r * (1 + m * 2) * (cloud.estimate_image_tokens(EDIT_PX) + 60) + 1500
    return {"photo_ids": ids, "models": models, "roles": roles, "teachers": [t["name"] for t in ts], "lead": ts[0]["name"] if ts else None,
            "via_cli": any(t.get("access", "api") != "api" for t in ts), "est_tokens": est + 3000,
            "local_runs": len(models) * len(variants(ctx)) * k * len(roles), "variants": variants(ctx)}  # fmt: skip


# ------------------------------------------------------------------- local work


def _vlm(ctx: Ctx, name: str):
    s = LocalSettings(**{**ctx.settings.local.model_dump(), "model": name, "judge_model": name})
    return local_vlm.LocalVLM(s, role="judge")


def _timed(fn):
    t0 = time.time()
    try:
        return fn(), round(time.time() - t0, 1), None
    except (local_vlm.LocalModelError, OSError, ValueError) as e:
        return None, round(time.time() - t0, 1), str(e)[:200]


def variants(ctx: Ctx) -> list[str]:
    """With nothing in either notebook there is nothing to compare: the run with notes would be the run without."""
    has = notebook.current(ctx, "judge")["rules"] or notebook.current(ctx, "retouch")["rules"]
    return [v for v, _ in VARIANTS] if has else ["plain"]


def local_runs(ctx: Ctx, models: list[str], ids: list[int], roles: list[str], step, kinds: list[str] | None = None) -> dict:
    """Every model, with and without the notebooks, on every photo. {model: {variant: {photo: {role: result}}}}."""
    px = ctx.settings.local.image_px
    out: dict = {}
    for name in models:
        vlm = _vlm(ctx, name)
        out[name] = {}
        for variant in kinds or variants(ctx):
            notes = variant == "notes"
            runs: dict = {}
            for pid in ids:
                if not step(f"{name}（{dict(VARIANTS)[variant]}）：第 {ids.index(pid) + 1} 張"):
                    return out
                r: dict = {}
                image = ctx.look_bytes(pid, px)
                if "annotate" in roles:
                    a, sec, err = _timed(lambda: local_vlm.annotate(vlm, image, seminar.guide(ctx, pid) if notes else ""))
                    r["annotate"] = {"caption": a["caption"], "tags": a["tags"], "main": a["main"], "sec": sec} if a else {"error": err, "sec": sec}
                if "judge" in roles:
                    system = seminar.CRITIC + (seminar.guide(ctx, pid) if notes else "") + "\n只輸出 JSON。"
                    j, sec, err = _timed(lambda: seminar._clean(vlm.chat_json(system, "請評價這張照片：\n" + seminar.ASK, [image], seminar._item(), max_tokens=700)))
                    r["judge"] = {**j, "sec": sec} if j else {"error": err, "sec": sec}
                if "retouch" in roles and ids.index(pid) < RETOUCH_PHOTOS:
                    def edit():
                        base = retouch.base_image(ctx, pid)
                        return retouch.propose_local(ctx, vlm, pid, base, retouch.photo_stats(ctx, pid, base), rounds=0, notes=notes)[1]
                    e, sec, err = _timed(edit)
                    r["retouch"] = {"recipe": e, "sec": sec} if e is not None else {"error": err, "sec": sec}
                runs[pid] = r
            out[name][variant] = runs
    return out


# ---------------------------------------------------------------- the panel's part


SCORE_SCHEMA = {"type": "object", "properties": {"reviews": {"type": "array", "items": seminar._item(with_id=True)}}, "required": ["reviews"],
                "additionalProperties": False}  # fmt: skip
RATE_SCHEMA = {
    "type": "object",
    "properties": {"photos": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "integer"},
        "ratings": {"type": "array", "items": {"type": "object", "properties": {
            "letter": {"type": "string"}, "accuracy": {"type": "integer"}, "detail": {"type": "integer"}, "invented": {"type": "boolean"},
            "note": {"type": "string"}}, "required": ["letter", "accuracy", "detail", "invented", "note"], "additionalProperties": False}}},
        "required": ["id", "ratings"], "additionalProperties": False}}},
    "required": ["photos"],
    "additionalProperties": False,
}  # fmt: skip


def reference(ctx: Ctx, teachers: list[dict], ids: list[int], step) -> dict[int, dict]:
    """The panel's own scores for every photo: each teacher scores once, and the reference is their mean."""
    got: dict[int, list[dict]] = {pid: [] for pid in ids}
    for k in range(0, len(ids), CHUNK):
        chunk = ids[k : k + CHUNK]
        if not step("評審團替照片打基準分"):
            return {}
        parts: list = [f"請評價下面 {len(chunk)} 張照片，每張分開評。id 是照片編號。\n" + seminar.ASK]
        for pid in chunk:
            parts += [f"照片編號 {pid}：", Img(ctx.look_bytes(pid, EVAL_PX))]
        res = seminar._ask_all(ctx, teachers, "bench_reference", lambda t: {"system": seminar.CRITIC, "parts": parts, "schema": SCORE_SCHEMA,
                                                                          "max_tokens": 2500 + 400 * len(chunk)}, photos=len(chunk))  # fmt: skip
        for data in res.values():
            for r in data.get("reviews") or []:
                if isinstance(r, dict) and r.get("id") in got:
                    got[r["id"]].append(seminar._clean(r)["scores"])
    out = {}
    for pid, ss in got.items():
        if ss:
            out[pid] = {"scores": {k: round(statistics.fmean(s[k] for s in ss), 2) for k, _ in seminar.DIMS}, "n": len(ss)}
    return out


def _arms(runs: dict) -> list[tuple[str, str]]:
    return [(m, v) for m in runs for v in runs[m]]


def rate_captions(ctx: Ctx, lead: dict, runs: dict, ids: list[int], step) -> dict:
    """The lead teacher rates every description of every photo, not told which model wrote which."""
    arms = _arms(runs)
    rng = random.Random(sum(ids) + len(arms))
    ratings: dict = {arm: [] for arm in arms}
    for k in range(0, len(ids), CHUNK):
        chunk = ids[k : k + CHUNK]
        if not step("評審評每個模型寫的描述"):
            return ratings
        parts: list = [
            "下面每張照片都附有幾段由不同模型寫的描述和標籤，以字母代稱，順序每張不同。請看著照片逐段評分：\n"
            "- accuracy：描述和標籤符合畫面的程度，1～5 分\n- detail：具體、說得出畫面重點的程度，1～5 分（空泛的「美麗的風景」是 1 分）\n"
            "- invented：有沒有寫出畫面裡沒有的東西\n- note：最主要的問題，一句話；沒有就留空字串\nid 是照片編號，letter 是描述的字母。"
        ]
        keys: dict[int, dict[str, tuple]] = {}
        for pid in chunk:
            order = [a for a in arms if (runs[a[0]][a[1]].get(pid) or {}).get("annotate", {}).get("caption")]
            rng.shuffle(order)
            keys[pid] = {LETTERS[i]: a for i, a in enumerate(order)}
            lines = [f"{LETTERS[i]}. {runs[m][v][pid]['annotate']['caption']}（標籤：{'、'.join(runs[m][v][pid]['annotate']['tags'])}）" for i, (m, v) in enumerate(order)]
            parts += [f"照片編號 {pid}：", Img(ctx.look_bytes(pid, EVAL_PX)), "\n".join(lines)]
        res = seminar._ask_all(ctx, [lead], "bench_captions", lambda t: {"system": "你是嚴格的圖片編輯，負責檢查照片說明。全部用繁體中文。", "parts": parts,
                                                                       "schema": RATE_SCHEMA, "max_tokens": 2500 + 900 * len(chunk)}, photos=len(chunk))  # fmt: skip
        for p in (res.get(lead["i"]) or {}).get("photos") or []:
            for r in p.get("ratings") or [] if isinstance(p, dict) else []:
                arm = keys.get(p.get("id"), {}).get(str(r.get("letter", "")).strip().upper()[:1])
                if arm:
                    ratings[arm].append({"pid": p.get("id"), "accuracy": local_vlm.clamp_score(r.get("accuracy"), 1, 5), "detail": local_vlm.clamp_score(r.get("detail"), 1, 5),
                                         "invented": r.get("invented") is True, "note": str(r.get("note") or "").strip()[:160]})  # fmt: skip
    return ratings


def judge_edits(ctx: Ctx, lead: dict, runs: dict, ids: list[int], step) -> dict:
    """Every model's edit of a photo, with the untouched photo among them, scored blind by the lead teacher."""
    from .retouch_seminar import JUDGE_SCHEMA

    arms = _arms(runs)
    use = ids[:RETOUCH_PHOTOS]
    gains: dict = {arm: [] for arm in arms}
    rng = random.Random(sum(use) * 3 + len(arms))
    for k in range(0, len(use), 2):  # two photos a request: each comes with all its versions
        chunk = use[k : k + 2]
        if not step("評審盲評每個模型的後製"):
            return gains
        parts: list = ["下面是幾張照片各自的幾個版本，有的做過後製，有的完全沒動，順序是隨機的。請為每一個版本打分數，同一張照片的版本之間要比得出高下："
                       "後製讓照片變好就給比較高的分數，修過頭或顏色不自然就給比較低的分數。\n"
                       "- no 是作品編號\n- composition / lighting / color / subject / story / overall：各 1～10 分\n- note：一句話"]  # fmt: skip
        where: dict[int, tuple] = {}
        no = 0
        for pid in chunk:
            base = retouch.base_image(ctx, pid)
            versions: dict[str, list] = {"{}": ["orig"]}
            for arm in arms:
                rec = (runs[arm[0]][arm[1]].get(pid) or {}).get("retouch", {}).get("recipe")
                if rec is not None:
                    versions.setdefault(json.dumps(editing.clean(rec), sort_keys=True), []).append(arm)
            items = list(versions.items())
            rng.shuffle(items)
            parts.append(f"這張照片有 {len(items)} 個版本：")
            for rec_json, owners in items:
                no += 1
                where[no] = (pid, owners)
                parts += [f"作品 {no}：", Img(imaging.jpeg_bytes(imaging.resized(editing.render(base, json.loads(rec_json)), EDIT_PX), 86))]
        res = seminar._ask_all(ctx, [lead], "bench_edits", lambda t: {"system": seminar.CRITIC, "parts": parts, "schema": JUDGE_SCHEMA,
                                                                    "max_tokens": 2000 + 250 * no}, photos=len(chunk))  # fmt: skip
        overall = {}
        for r in (res.get(lead["i"]) or {}).get("reviews") or []:
            if isinstance(r, dict) and r.get("no") in where:
                overall[r["no"]] = local_vlm.clamp_score(r.get("overall"))
        for pid in chunk:
            orig = next((s for n, s in overall.items() if where[n][0] == pid and "orig" in where[n][1]), None)
            if orig is None:
                continue
            for n, s in overall.items():
                if where[n][0] == pid:
                    for arm in where[n][1]:
                        if arm != "orig":
                            gains[arm].append({"pid": pid, "gain": s - orig})
    return gains


# ---------------------------------------------------------------------- results


def _mean(xs) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(statistics.fmean(xs), 2) if xs else None


def table(runs: dict, ref: dict, ratings: dict, gains: dict, sizes: dict) -> list[dict]:
    """One row per model and notebook setting: quality for each job, time per photo, unusable answers, size."""
    rows = []
    for m, v in _arms(runs):
        rs = list(runs[m][v].items())
        row = {"model": m, "variant": v, "size_gb": sizes.get(m)}
        a = [r["annotate"] for _, r in rs if "annotate" in r]
        if a:
            rt = ratings.get((m, v)) or []
            row["annotate"] = {"accuracy": _mean(x["accuracy"] for x in rt), "detail": _mean(x["detail"] for x in rt),
                               "invented": round(sum(x["invented"] for x in rt) / len(rt), 2) if rt else None,
                               "sec": _mean(x["sec"] for x in a), "failed": sum("error" in x for x in a), "n": len(a),
                               "notes": [x["note"] for x in rt if x["note"]][:4]}  # fmt: skip
        j = [(pid, r["judge"]) for pid, r in rs if "judge" in r]
        if j:
            pairs = [(x, ref[pid]) for pid, x in j if "scores" in x and pid in ref]
            ag = seminar.agreement(pairs)
            row["judge"] = {"rank": ag["rank"], "gap": ag["gap"], "bias": round(statistics.fmean(ag["bias"].values()), 2) if ag["bias"] else None,
                            "sec": _mean(x["sec"] for _, x in j), "failed": sum("error" in x for _, x in j), "n": len(j)}  # fmt: skip
        e = [r["retouch"] for _, r in rs if "retouch" in r]
        if e:
            g = [x["gain"] for x in gains.get((m, v)) or []]
            row["retouch"] = {"gain": _mean(g), "better": sum(x > 0 for x in g), "worse": sum(x < 0 for x in g), "judged": len(g),
                              "sec": _mean(x["sec"] for x in e), "failed": sum("error" in x for x in e), "n": len(e)}  # fmt: skip
        rows.append(row)
    return rows


# ----------------------------------------------------------- numbers to compare by
#
# Each job gets a score from 0 to 100, on the same footing for every model, so the gaps can be read at a glance:
#
# - 標註: accuracy weighs 70%, detail 30%, scaled from 1-5 to 0-100; a description that names something not in the
#   photo loses 30 points; one the model failed to write is 0.
# - 評審: 70% how alike the photos are ranked (Spearman, below 0 counts as 0) and 30% how close the numbers are
#   (a point apart on average costs 10%, three points or more costs it all), times the share of usable answers.
# - 後製: 50 is the untouched photo; every point the edit gains or loses against it moves the score 10.
#
# A score from 24 photos is not exact. The photos are drawn again at random, with replacement, many times, and the
# score recomputed each time: the middle 95% of what comes out is the range shown. Two models are told apart only when
# the better one comes out ahead in at least 95% of the same draws; otherwise they are "about the same".

BOOT = 600
PHOTOS_TO_DO = 2500  # how long a library of this size would take, to make the speed concrete


def _ann_points(runs: dict, ratings: dict, arm: tuple) -> dict[int, float]:
    out: dict[int, float] = {}
    for pid, r in runs[arm[0]][arm[1]].items():
        if "error" in (r.get("annotate") or {}):
            out[pid] = 0.0
    for x in ratings.get(arm) or []:
        if x.get("pid") is not None:
            v = (0.7 * x["accuracy"] + 0.3 * x["detail"] - 1) / 4 * 100 - (30 if x["invented"] else 0)
            out[x["pid"]] = max(0.0, min(100.0, v))
    return out


def _edit_points(runs: dict, gains: dict, arm: tuple) -> dict[int, float]:
    out = {pid: 50.0 for pid, r in runs[arm[0]][arm[1]].items() if "error" in (r.get("retouch") or {})}  # no edit: no better than before
    for x in gains.get(arm) or []:
        out[x["pid"]] = max(0.0, min(100.0, 50 + 10 * x["gain"]))
    return out


def _mean_of(points: dict[int, float]):
    def stat(sample: list[int]) -> float | None:
        xs = [points[p] for p in sample if p in points]
        return statistics.fmean(xs) if xs else None

    return stat


def _judge_stat(runs: dict, ref: dict, arm: tuple):
    answers = {pid: r["judge"] for pid, r in runs[arm[0]][arm[1]].items() if "judge" in r}

    def stat(sample: list[int]) -> float | None:
        mine = [p for p in sample if p in answers and p in ref]
        pairs = [(answers[p], ref[p]) for p in mine if "scores" in answers[p]]
        if len(pairs) < 3:
            return None
        ag = seminar.agreement(pairs)
        if ag["rank"] is None:
            return None
        return 100 * (0.7 * max(ag["rank"], 0.0) + 0.3 * max(0.0, 1 - ag["gap"] / 3)) * len(pairs) / len(mine)

    return stat


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, round(q * (len(xs) - 1))))]


def metrics(runs: dict, ref: dict, ratings: dict, gains: dict, ids: list[int], roles: list[str]) -> dict:
    """For every job: each model's 0-100 score with its 95% range, whether it is told apart from the top one,
    and for each model what the notebook changed. {role: {arms: [...], notes: [...]}}"""
    out: dict = {}
    for role in roles:
        pool = ids[:RETOUCH_PHOTOS] if role == "retouch" else list(ids)
        if role == "annotate":
            stats = {arm: _mean_of(_ann_points(runs, ratings, arm)) for arm in _arms(runs)}
        elif role == "judge":
            stats = {arm: _judge_stat(runs, ref, arm) for arm in _arms(runs)}
        else:
            stats = {arm: _mean_of(_edit_points(runs, gains, arm)) for arm in _arms(runs)}
        rng = random.Random(len(pool) * 31 + len(stats))
        draws = [[rng.choice(pool) for _ in pool] for _ in range(BOOT)]
        point = {arm: f(pool) for arm, f in stats.items()}
        dist = {arm: [f(d) for d in draws] for arm, f in stats.items()}
        arms = []
        for arm in stats:
            got = [x for x in dist[arm] if x is not None]
            if point[arm] is None or len(got) < BOOT // 2:
                continue
            arms.append({"model": arm[0], "variant": arm[1], "score": round(point[arm], 1),
                         "lo": round(_pct(got, 0.025), 1), "hi": round(_pct(got, 0.975), 1)})  # fmt: skip
        if not arms:
            continue
        top = max(arms, key=lambda a: a["score"])
        for a in arms:
            if a is top:
                a["vs_top"] = "top"
                continue
            ahead = [t - o for t, o in zip(dist[(top["model"], top["variant"])], dist[(a["model"], a["variant"])]) if t is not None and o is not None]
            a["ahead"] = round(sum(x > 0 for x in ahead) / len(ahead), 3) if ahead else None  # how often the top one comes out ahead
            a["vs_top"] = "worse" if a["ahead"] is not None and a["ahead"] >= 0.95 else "tie"
        notes = []
        for m in dict.fromkeys(a["model"] for a in arms):
            if (m, "plain") in point and (m, "notes") in point and point[(m, "plain")] is not None and point[(m, "notes")] is not None:
                d = [n - p for n, p in zip(dist[(m, "notes")], dist[(m, "plain")]) if n is not None and p is not None]
                if not d:
                    continue
                lo, hi = _pct(d, 0.025), _pct(d, 0.975)
                notes.append({"model": m, "diff": round(point[(m, "notes")] - point[(m, "plain")], 1), "lo": round(lo, 1), "hi": round(hi, 1),
                              "verdict": "helps" if lo > 0 else "hurts" if hi < 0 else "unclear"})  # fmt: skip
        out[role] = {"arms": sorted(arms, key=lambda a: -a["score"]), "notes": notes}
    return out


def speed(rows: list[dict], roles: list[str]) -> dict:
    """Photos an hour for each model and job, and how long a library of PHOTOS_TO_DO photos would take."""
    out: dict = {}
    for r in rows:
        for role in roles:
            sec = (r.get(role) or {}).get("sec")
            if sec is not None:
                out.setdefault(r["model"], {}).setdefault(role, {"sec": sec, "per_hour": round(3600 / max(sec, 0.1)), "hours": round(sec * PHOTOS_TO_DO / 3600, 1)})  # the run without notes
    return out


def memory(sizes: dict, annotator: str | None, judge: str | None, ram: float | None) -> dict:
    """Whether the two models fit together: when they differ, both may be loaded at once."""
    names = [m for m in dict.fromkeys([annotator, judge]) if m]
    need = round(sum(sizes.get(m) or 0 for m in names) * 1.2, 1)  # weights plus room for the image and the answer
    return {"models": names, "need_gb": need, "ram_gb": round(ram, 1) if ram else None, "fits": None if not ram or not need else need <= ram * 0.75}


ROLE_ZH = {"annotate": "標註", "judge": "評審", "retouch": "後製建議"}


def _quality(role: str, r: dict) -> float | None:
    x = r.get(role)
    if not x or x.get("n", 0) and x.get("failed", 0) / x["n"] > 0.25:
        return None  # an answer that is unusable one time in four cannot do the job, however good the rest is
    if role == "annotate":
        return None if x["accuracy"] is None else x["accuracy"] + 0.5 * x["detail"] - 2 * (x["invented"] or 0)
    if role == "judge":
        return None if x["rank"] is None else x["rank"] - 0.15 * (x["gap"] or 0)
    return x["gain"]


FASTER = 0.75  # a model with a tied score replaces the top one only when it takes at most this share of its time


def best(rows: list[dict], roles: list[str], scores: dict | None = None) -> dict:
    """For each job, the model and notebook setting that does it best.

    Models that can't be told apart from the top one only replace it when they are clearly faster, at least 25%:
    a few percent of speed is not worth a score that is probably, though not surely, a little lower.

    With `scores` from metrics(), "about as good" means not told apart from the top one; without, within a margin.
    A model whose answers are unusable more than one time in four is never picked.
    """
    out = {}
    for role in roles:
        scored = [(q, r) for r in rows if (q := _quality(role, r)) is not None]
        if not scored:
            continue
        arms = {(a["model"], a["variant"]): a for a in ((scores or {}).get(role) or {}).get("arms", [])}
        if arms and any((r["model"], r["variant"]) in arms for _, r in scored):
            scored = [(arms[(r["model"], r["variant"])]["score"], r) for _, r in scored if (r["model"], r["variant"]) in arms]
            top = max(q for q, _ in scored)
            near = [(q, r) for q, r in scored if q == top or arms[(r["model"], r["variant"])]["vs_top"] == "tie"]
        else:
            top = max(q for q, _ in scored)
            margin = {"annotate": 0.15, "judge": 0.05, "retouch": 0.15}[role]
            near = [(q, r) for q, r in scored if q >= top - margin]
        own: dict[str, tuple] = {}  # each model at its best setting
        for q, r in near:
            if r["model"] not in own or q > own[r["model"]][0]:
                own[r["model"]] = (q, r)
        sec = lambda x: x[1][role]["sec"]  # noqa: E731
        lead = max(own.values(), key=lambda x: x[0])
        quicker = [x for x in own.values() if sec(lead) and sec(x) and sec(x) <= FASTER * sec(lead)]
        q, pick = min(quicker, key=sec) if quicker else lead  # the top score stands unless a tied model is clearly faster
        out[role] = {"model": pick["model"], "variant": pick["variant"], "quality": round(q, 3), "tied": len(own) > 1,
                     "for_speed": pick["model"] != lead[1]["model"],
                     "speedup": round(sec(lead) / sec((q, pick)), 2) if pick["model"] != lead[1]["model"] else None}  # fmt: skip
    return out


ADVICE_SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}, "annotator": {"type": "string"}, "judge": {"type": "string"},
                                                  "notebook": {"type": "string"}, "reasons": {"type": "array", "items": {"type": "string"}},
                                                  "caveats": {"type": "string"}},
                 "required": ["summary", "annotator", "judge", "notebook", "reasons", "caveats"], "additionalProperties": False}  # fmt: skip


def _table_text(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        bits = [f"{r['model']}（{dict(VARIANTS)[r['variant']]}，{r['size_gb'] or '?'} GB）"]
        if "annotate" in r:
            a = r["annotate"]
            bits.append(f"標註：正確 {a['accuracy']}/5、具體 {a['detail']}/5、編造比例 {a['invented']}、每張 {a['sec']} 秒、失敗 {a['failed']}/{a['n']}")
        if "judge" in r:
            j = r["judge"]
            bits.append(f"評審：和評審團的排序一致度 {j['rank']}、平均分差 {j['gap']}、整體偏差 {j['bias']}、每張 {j['sec']} 秒、失敗 {j['failed']}/{j['n']}")
        if "retouch" in r:
            e = r["retouch"]
            bits.append(f"後製：比原圖平均 {e['gain']} 分（{e['better']} 張變好、{e['worse']} 張變差，共評 {e['judged']} 張）、每張 {e['sec']} 秒、失敗 {e['failed']}/{e['n']}")
        lines.append("；".join(bits))
    return "\n".join(lines)


def _scores_text(scores: dict) -> str:
    lines = []
    for role, s in scores.items():
        bits = []
        for a in s["arms"]:
            tag = {"top": "最高", "tie": "和最高的分不出差別", "worse": "明顯較低"}[a["vs_top"]]
            bits.append(f"{a['model']}（{dict(VARIANTS)[a['variant']]}）{a['score']} 分，95% 區間 {a['lo']}～{a['hi']}，{tag}")
        for n in s["notes"]:
            bits.append(f"筆記對 {n['model']}：{n['diff']:+} 分（區間 {n['lo']}～{n['hi']}）")
        lines.append(f"{ROLE_ZH[role]}（0～100 分）：" + "；".join(bits))
    return "\n".join(lines)


def advice(ctx: Ctx, lead: dict, rows: list[dict], picks: dict, ram: float | None, scores: dict | None = None) -> dict | None:
    text = (
        "下面是幾個在使用者電腦上執行的小型視覺模型，用同一批照片測出來的成績，有「不帶研習筆記」和「帶研習筆記」兩種設定。\n"
        "標註是寫照片描述和標籤（照片很多，速度也重要）；評審是替照片打分數，和評審團越一致越好；後製是提出修圖調整，以比原圖加分為好。\n\n"
        + _table_text(rows)
        + ("\n\n換算成 0～100 分，區間是重抽照片得到的 95% 範圍：\n" + _scores_text(scores) if scores else "")
        + "\n\n程式依分數初步選出：" + "；".join(f"{ROLE_ZH[k]}用 {v['model']}（{dict(VARIANTS)[v['variant']]}）"
                                          + (f"，分數和最高的分不出差別但快 {v['speedup']:g} 倍" if v.get("for_speed") else "") for k, v in picks.items())
        + "\n（規則：分數最高的優先；分數分不出差別的模型，要快 25% 以上才換。）"
        + (f"\n這台電腦的記憶體約 {ram:.0f} GB。標註和評審若用不同模型，兩者可能要同時載入。" if ram else "")
        + "\n\n請寫一份建議：\n- summary：一兩句話的結論\n- annotator：建議的標註模型名稱（照抄上面的名稱）\n- judge：建議的評審模型名稱（照抄）\n"
        "- notebook：研習筆記對這些模型有沒有幫助，建議帶或不帶，一句話\n- reasons：2～4 個理由，引用表上的數字\n"
        "- caveats：這次測試的限制（例如照片數量、差距是否在雜訊範圍內），一兩句話"
    )
    res = seminar._ask_all(ctx, [lead], "bench_advice", lambda t: {"system": "你是協助攝影師挑選工具的顧問，只根據數字說話。全部用繁體中文。",
                                                                 "parts": [text], "schema": ADVICE_SCHEMA, "max_tokens": 3000})  # fmt: skip
    d = res.get(lead["i"])
    if not d:
        return None
    names = {r["model"] for r in rows}
    return {"summary": str(d.get("summary") or "").strip()[:400], "annotator": d.get("annotator") if d.get("annotator") in names else None,
            "judge": d.get("judge") if d.get("judge") in names else None, "notebook": str(d.get("notebook") or "").strip()[:300],
            "reasons": [str(x).strip()[:300] for x in (d.get("reasons") or [])[:5] if str(x).strip()], "caveats": str(d.get("caveats") or "").strip()[:400]}  # fmt: skip


# -------------------------------------------------------------------------- run


def run(ctx: Ctx, models: list[str], ids: list[int] | None = None, roles: list[str] | None = None,
        progress=lambda done, total, msg: None, cancelled=lambda: False) -> dict:  # fmt: skip
    roles = [r for r in (roles or ["annotate", "judge", "retouch"]) if r in ROLE_ZH]
    models = list(dict.fromkeys(models))[:MAX_MODELS]
    if not models or not roles:
        raise ValueError("請至少選一個模型和一種工作。")
    have = {m["name"]: m for m in candidates(ctx)["models"]}
    missing = [m for m in models if m not in have]
    if missing:
        raise ValueError(f"這些模型沒有安裝或不能看圖：{'、'.join(missing)}")
    ids = [pid for pid in (ids or pick(ctx)) if ctx.db.one("SELECT 1 FROM photos WHERE id=? AND error IS NULL", (pid,))][:MAX_PHOTOS]
    if len(ids) < 4:
        raise ValueError("至少要 4 張照片。")
    teachers = _teachers(ctx)
    seminar._live(teachers)
    lead = next(t for t in teachers if not t["error"])
    kinds = variants(ctx)
    total = len(models) * len(kinds) * len(ids) + 3 * (len(ids) // CHUNK + 1) + RETOUCH_PHOTOS // 2 + 2
    done = 0

    def step(msg: str) -> bool:
        nonlocal done
        if cancelled():
            return False
        progress(min(done, total - 1), total, msg)
        done += 1
        return True

    t0 = time.time()
    runs = local_runs(ctx, models, ids, roles, step, kinds)
    if cancelled():
        return {"cancelled": True}
    ref = reference(ctx, teachers, ids, step) if "judge" in roles else {}
    ratings = rate_captions(ctx, lead, runs, ids, step) if "annotate" in roles else {}
    gains = judge_edits(ctx, lead, runs, ids, step) if "retouch" in roles else {}
    if cancelled():
        return {"cancelled": True}
    sizes = {m: have[m]["size_gb"] for m in models}
    rows = table(runs, ref, ratings, gains, sizes)
    scores = metrics(runs, ref, ratings, gains, ids, roles)
    picks = best(rows, roles, scores)
    step("請評審寫建議")
    try:
        ram = local_vlm.system_ram_gb() or None
    except Exception:
        ram = None
    words = advice(ctx, lead, rows, picks, ram, scores)
    tokens = sum(t["tokens_in"] + t["tokens_out"] for t in teachers)
    ann, jud = (picks.get("annotate") or {}).get("model"), (picks.get("judge") or picks.get("retouch") or {}).get("model")
    data = {"models": models, "roles": roles, "photo_ids": ids, "rows": rows, "picks": picks, "advice": words, "ram_gb": ram,
            "scores": scores, "speed": speed(rows, roles), "memory": memory(sizes, ann, jud, ram), "sizes": sizes,
            "notebooks": {k: _book(ctx, k) for k in ("judge", "retouch")} if "notes" in kinds else {},
            "teachers": [{k: t[k] for k in ("name", "error", "tokens_in", "tokens_out", "calls")} for t in teachers], "lead": lead["name"],
            "reference_n": len(ref), "seconds": round(time.time() - t0), "tokens": tokens,
            "runs": {m: {v: {str(pid): r for pid, r in rs.items()} for v, rs in vs.items()} for m, vs in runs.items()}}  # fmt: skip
    cur = ctx.db.run("INSERT INTO model_evals(created_at, data) VALUES (?,?)", (time.time(), json.dumps(data, ensure_ascii=False)))
    progress(total, total, "完成")
    return {"id": cur.lastrowid, "picks": picks, "tokens": tokens, "models": len(models), "photos": len(ids),
            "advice": words["summary"] if words else None}  # fmt: skip


def _book(ctx: Ctx, kind: str) -> dict:
    b = notebook.current(ctx, kind)
    return {"id": b["id"], "rules": len(b["rules"]), "model": b.get("model"), "created_at": b["created_at"]}


def get(ctx: Ctx, eid: int) -> dict:
    r = ctx.db.one("SELECT * FROM model_evals WHERE id=?", (eid,))
    if r is None:
        raise KeyError(eid)
    d = json.loads(r["data"])
    d.pop("runs", None)
    return {"id": r["id"], "created_at": r["created_at"], **d}


def history(ctx: Ctx) -> list[dict]:
    out = []
    for r in ctx.db.all("SELECT id, created_at, data FROM model_evals ORDER BY id DESC LIMIT 20"):
        d = json.loads(r["data"])
        out.append({"id": r["id"], "created_at": r["created_at"], "models": d["models"], "photos": len(d["photo_ids"]), "picks": d["picks"],
                    "tokens": d.get("tokens", 0)})  # fmt: skip
    return out


def apply(ctx: Ctx, annotator: str | None = None, judge: str | None = None, notebooks: bool = False) -> dict:
    """Puts the chosen models in use. Only what is given changes.

    With `notebooks`, each notebook switches to the newest version written for the judging model, where it has one;
    without, the notebooks in use stay as they are (their rules still apply to any model).
    """
    if annotator:
        ctx.settings.local.model = annotator
    if judge:
        ctx.settings.local.judge_model = judge
    ctx.save_settings()
    switched = []
    if notebooks:
        for kind in ("judge", "retouch"):
            v = notebook.for_model(ctx, kind, notebook.in_use(ctx))
            if v and not v["active"]:
                notebook.activate(ctx, v["id"], kind)
                switched.append(kind)
    return {"annotator": ctx.settings.local.model, "judge": ctx.settings.local.judge_model or ctx.settings.local.model, "notebooks": switched}


# ------------------------------------------------------------------ setting up
#
# The order that gets the most out of the on-device models, each step with what has been done so far:
#
# 1. 基準評估: every candidate, without notebooks, on a spread of photos. What each model can do on its own.
# 2. 選定模型: the annotator (many photos: speed counts) and the judge (it also retouches). Both must fit in memory.
# 3. 評審筆記: two or more seminars with that judge, so the notebook holds its own mistakes, corrected.
# 4. 後製筆記: at least one retouching seminar with the same model.
# 5. 驗證: the same photos again, with and without the notebooks. A notebook is kept only if it helps or does no harm.
# 6. 套用: re-annotate the library with the notebook, and propose edits for the picks.

SEMINARS_WANTED, RETOUCH_WANTED = 2, 1


def _evals(ctx: Ctx) -> list[dict]:
    return [{"id": r["id"], "created_at": r["created_at"], **json.loads(r["data"])}
            for r in ctx.db.all("SELECT id, created_at, data FROM model_evals ORDER BY id")]  # fmt: skip


def _arm_score(e: dict, role: str, model: str, variant: str) -> dict | None:
    return next((a for a in ((e.get("scores") or {}).get(role) or {}).get("arms", []) if a["model"] == model and a["variant"] == variant), None)


def flow(ctx: Ctx) -> dict:
    """Where the user is in setting up the on-device models, step by step, and the settings they end up with."""
    from . import pipeline, retouch_batch

    s = ctx.settings.local
    ann, jud = s.model, s.judge_model or s.model
    evals = _evals(ctx)
    last = evals[-1] if evals else None
    books = {k: notebook.current(ctx, k) for k in ("judge", "retouch")}
    seminars = ctx.db.val("SELECT COUNT(*) FROM seminars WHERE local_model=?", (jud,)) or 0
    retouches = ctx.db.val("SELECT COUNT(*) FROM retouch_sessions WHERE local_model=?", (jud,)) or 0
    changed = max([b["created_at"] or 0 for b in books.values()], default=0)
    checks = [e for e in evals if e["created_at"] > changed and any(r["variant"] == "notes" for r in e["rows"]) and jud in e["models"]]
    check = checks[-1] if checks else None
    plan = pipeline.annotation_plan(ctx)
    batch = retouch_batch.plan(ctx)

    steps = []

    def add(key, title, status, detail, action=None):
        steps.append({"key": key, "title": title, "status": status, "detail": detail, "action": action})

    if last:
        add("baseline", "基準評估：不帶筆記比較候選模型", "done", f"最近一次評了 {len(last['models'])} 個模型、{len(last['photo_ids'])} 張照片。")
    else:
        add("baseline", "基準評估：不帶筆記比較候選模型", "todo", "選 2～4 個候選模型、24 張照片，三種工作都勾。", "run")
    picks = (last or {}).get("picks") or {}
    want_ann = (picks.get("annotate") or {}).get("model")
    want_jud = (picks.get("judge") or picks.get("retouch") or {}).get("model")
    if not last:
        add("choose", "選定標註和評審模型", "blocked", "先做基準評估。")
    elif (want_ann and want_ann != ann) or (want_jud and want_jud != jud):
        add("choose", "選定標註和評審模型", "todo", f"評估建議標註用 {want_ann or ann}、評審用 {want_jud or jud}；現在是 {ann}／{jud}。", "apply")
    else:
        add("choose", "選定標註和評審模型", "done", f"標註 {ann}、評審 {jud}。")
    jb = books["judge"]
    add("judge_notes", f"評審筆記：用 {jud} 上至少 {SEMINARS_WANTED} 場模型研習",
        "done" if seminars >= SEMINARS_WANTED else "partial" if seminars else "todo",
        f"用 {jud} 上過 {seminars} 場；筆記現在 {len(jb['rules'])} 條" + (f"，最後一版是在 {jb['model']} 時寫的。" if jb.get("model") else "。"), "seminar")  # fmt: skip
    rb = books["retouch"]
    add("retouch_notes", f"後製筆記：用 {jud} 上至少 {RETOUCH_WANTED} 場後製研習", "done" if retouches >= RETOUCH_WANTED else "todo",
        f"用 {jud} 上過 {retouches} 場；後製筆記 {len(rb['rules'])} 條。", "retouch")  # fmt: skip
    if not (jb["rules"] or rb["rules"]):
        add("verify", "驗證：同一批照片再評一次，看筆記有沒有幫助", "blocked", "筆記還是空的，先上研習。")
    elif check:
        effect = []
        for role in ("annotate", "judge", "retouch"):
            m = ann if role == "annotate" else jud
            n = next((x for x in ((check.get("scores") or {}).get(role) or {}).get("notes", []) if x["model"] == m), None)
            if n:
                effect.append(f"{ROLE_ZH[role]} {n['diff']:+} 分（{ {'helps': '有幫助', 'hurts': '變差', 'unclear': '在誤差內'}[n['verdict']] }）")
        hurt = any("變差" in x for x in effect)
        add("verify", "驗證：同一批照片再評一次，看筆記有沒有幫助", "partial" if hurt else "done",
            "筆記的效果：" + ("、".join(effect) or "這次沒有可比較的數字。")
            + ("筆記讓成績變差：到研習頁把筆記還原到前一版，或再上一場研習修正後重新驗證。" if hurt else ""), "seminar" if hurt else None)  # fmt: skip
    else:
        add("verify", "驗證：同一批照片再評一次，看筆記有沒有幫助", "todo",
            "筆記在上次評估之後改過。用「上次的照片」再評一次，只勾選定的模型。", "rerun" if last else "run")  # fmt: skip
    left = plan["todo"] + plan["stale"]
    add("library", "套用到相片庫：用筆記重新標註，替精選提出後製", "done" if not left else "todo",
        (f"還有 {plan['todo']} 張沒標註、{plan['stale']} 張是舊筆記標的。" if left else "相片庫都已經用現在的筆記標註過。")
        + (f"精選裡有 {batch['waiting']} 張可以請地端提出後製（審過才採用）。" if batch["waiting"] else ""), "library")  # fmt: skip
    now = next((st["key"] for st in steps if st["status"] != "done"), None)
    return {"steps": steps, "now": now, "settings": settings(ctx, check or last), "last": last["id"] if last else None,
            "last_photos": last["photo_ids"] if last else [], "check": check["id"] if check else None}  # fmt: skip


def settings(ctx: Ctx, e: dict | None) -> dict:
    """The settings in use, with the notebooks and the numbers that back them."""
    s = ctx.settings.local
    ann, jud = s.model, s.judge_model or s.model
    sizes = {m["name"]: m.get("size_gb") for m in candidates(ctx)["models"]}
    try:
        ram = local_vlm.system_ram_gb() or None
    except Exception:
        ram = None
    books = {}
    for k in ("judge", "retouch"):
        b = notebook.current(ctx, k)
        own = notebook.for_model(ctx, k, jud)
        books[k] = {"id": b["id"], "rules": len(b["rules"]), "model": b.get("model"), "created_at": b["created_at"],
                    "own": own["id"] if own and own["id"] != b["id"] else None}  # fmt: skip
    proof = {}
    if e:
        variant = "notes" if any(r["variant"] == "notes" for r in e["rows"]) else "plain"
        for role, m in (("annotate", ann), ("judge", jud), ("retouch", jud)):
            a = _arm_score(e, role, m, variant) or _arm_score(e, role, m, "plain")
            if a:
                proof[role] = {**a, "speed": ((e.get("speed") or {}).get(m) or {}).get(role)}
    return {"annotator": ann, "judge": jud, "memory": memory(sizes, ann, jud, ram), "notebooks": books, "proof": proof,
            "from_eval": e["id"] if e else None}  # fmt: skip
