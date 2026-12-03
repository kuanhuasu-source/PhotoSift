"""The colour master: tone templates made from the user's own photos, applied to others.

A photo's colour is two things at once. Part of it is the light it was taken in: white balance and
exposure belong to that photo and are corrected for it alone. The rest is a look the photographer
chose: how deep the blacks are, how the mid-tones sit, what tint the shadows and highlights carry,
how each colour is pushed. A template is that second part.

So a template is applied in two steps: the photo is first corrected for its own light, then the look is
laid over it. A look is learned from what a template's photos look like, measured in ways that do not
depend on what they show: the black and white points and the middle of the tones; the tint of the
near-neutral pixels in shadows, mid-tones and highlights (a grey wall shows a grade, a forest does
not); and for each hue band, how saturated and which way it leans compared with the picture as a
whole. The edit that brings a photo to those numbers is found by trying, measuring and correcting.
When a template's photo was edited here, its own adjustments can be copied instead, like a preset.

Nothing is applied without the user: one photo in the editor, many as proposals to take or turn down.
"""

from __future__ import annotations

import json
import random
import time

import numpy as np
from PIL import Image

from . import contest, editing, imaging, local_vlm, retouch, seminar
from .cloud import CloudError, Img, get_provider
from .context import Ctx
from .jobs import Job

STYLE_KEYS = ("blacks", "whites", "midtones", "saturation", "vibrance", "sh_amt", "sh_hue", "mid_amt", "mid_hue", "hi_amt", "hi_hue",
              "balance", "hsl", "bw", "grain")  # fmt: skip
CORRECT_KEYS = ("exposure", "temperature", "tint")
SCALED = ("blacks", "whites", "midtones", "saturation", "vibrance", "sh_amt", "mid_amt", "hi_amt", "balance", "grain")
FIT_PX, LOOK_PX = 320, 512
ROUNDS = 5
SOURCE = "tone"
WARM_LIGHT = {"golden", "blue"}
WARM_SCENES = {"sunset", "night", "event"}

BUILTIN = {
    "warm_film": {"name": "暖調底片", "note": "黑位微提、亮部偏暖、綠色帶黃，加一點顆粒。適合街景、旅行紀實。",
                  "en": "a warm nostalgic film photograph of travel or street life",
                  "recipe": {"blacks": 18, "whites": -10, "saturation": -10, "sh_amt": 12, "sh_hue": 40, "hi_amt": 20, "hi_hue": 38,
                             "hsl": {"green": [20, -20, 0], "orange": [0, 5, 5]}, "grain": 15}},
    "airy": {"name": "清新日系", "note": "中間調提亮、低對比低飽和、暗部微青。適合人像、咖啡館、靜物。",
             "en": "a bright airy pastel photo with soft light, a cafe, flowers or a portrait",
             "recipe": {"midtones": 22, "blacks": 22, "whites": 8, "saturation": -18, "sh_amt": 12, "sh_hue": 190,
                        "hsl": {"green": [-10, -25, 15], "blue": [0, -15, 15], "orange": [0, -5, 10]}}},
    "teal_orange": {"name": "青橙電影", "note": "暗部青、亮部橙，膚色與燈光更暖。適合城市夜景、街頭。",
                    "en": "a cinematic city scene at dusk with warm lights",
                    "recipe": {"blacks": -5, "sh_amt": 35, "sh_hue": 190, "hi_amt": 25, "hi_hue": 35,
                               "hsl": {"orange": [0, 15, 5], "aqua": [-10, 10, -10], "blue": [-10, 10, -10]}}},
    "matte": {"name": "低飽和霧面", "note": "黑位大幅提起、整體低飽和、中間調微暖。適合極簡、建築、安靜的畫面。",
              "en": "a quiet muted minimalist photo of architecture or empty space",
              "recipe": {"blacks": 30, "whites": -15, "saturation": -35, "mid_amt": 8, "mid_hue": 40}},
    "cool_land": {"name": "冷調風景", "note": "暗部與亮部偏藍、藍色加深、綠色收斂。適合雪地、冰河、海岸。",
                  "en": "a cold landscape of mountains, snow, ice or sea",
                  "recipe": {"sh_amt": 20, "sh_hue": 210, "hi_amt": 8, "hi_hue": 200,
                             "hsl": {"blue": [0, 20, -10], "green": [10, -15, -5], "aqua": [0, 10, -5]}}},
    "golden": {"name": "金色時刻", "note": "亮部與中間調偏金、橙黃更飽和。適合日出日落、逆光人像。",
               "en": "a landscape or portrait in warm golden hour sunlight",
               "recipe": {"saturation": 5, "mid_amt": 10, "mid_hue": 35, "hi_amt": 30, "hi_hue": 40,
                          "hsl": {"orange": [0, 15, 10], "yellow": [-10, 10, 5]}}},
    "neon_night": {"name": "夜色霓虹", "note": "暗部偏藍、紫紅與藍色加飽和、黑位加深。適合夜晚的城市與燈光。",
                   "en": "a city street at night with neon lights",
                   "recipe": {"blacks": -10, "sh_amt": 25, "sh_hue": 230, "hsl": {"magenta": [0, 20, 0], "purple": [0, 20, 5], "blue": [0, 20, 0]}}},
    "bw_contrast": {"name": "高反差黑白", "note": "轉黑白、黑位加深、白位提亮，加顆粒。適合街頭、建築、有強烈光影的畫面。",
                    "en": "a dramatic black and white photo with strong light and shadow",
                    "recipe": {"bw": True, "blacks": -30, "whites": 20, "midtones": -5, "grain": 20}},
}  # fmt: skip


# --------------------------------------------------------------- measuring a look


def _small(im: Image.Image, px: int = FIT_PX) -> Image.Image:
    im = im.convert("RGB")
    im.thumbnail((px, px))
    return im


def features(im: Image.Image) -> dict:
    """What a picture's look measures, in terms that do not depend much on what it shows."""
    a = np.asarray(_small(im), dtype=np.float32) / 255.0
    lum = editing._luma(a)
    p1, p5, p50, p95, p99 = (float(x) for x in np.percentile(lum, [1, 5, 50, 95, 99]))
    h, s, v = editing._hsv(a)
    coloured = (v > 0.08) & (s > 0.08)
    sat = float(np.median(s[coloured])) if coloured.mean() > 0.02 else 0.0
    neutral = (s < 0.25) & (v > 0.04)
    tint = {}
    for name, sel in (("sh", lum < 0.3), ("mid", (lum >= 0.3) & (lum <= 0.7)), ("hi", lum > 0.7)):
        m = neutral & sel
        tint[name] = (a[m] - lum[m][:, None]).mean(axis=0).round(4).tolist() if m.sum() > 30 else None
    bands = {}
    for name, centre in editing.BANDS.items():
        w = editing.band_weight(h, centre)
        m = (w > 0.5) & (s > 0.15) & (v > 0.1)
        if m.mean() > 0.02:
            off = (((h[m] - centre) + 180.0) % 360.0 - 180.0).mean()
            bands[name] = {"share": round(float(m.mean()), 3), "sat": round(float(s[m].mean()), 3), "off": round(float(off), 1)}
    return {"p1": round(p1, 4), "p5": round(p5, 4), "p50": round(p50, 4), "p95": round(p95, 4), "p99": round(p99, 4), "sat": round(sat, 3),
            "warm": round(float((a[..., 0] - a[..., 2]).mean()), 4),
            "tint": tint, "bands": bands, "bw": bool(sat < 0.04)}  # fmt: skip


def average(fs: list[dict]) -> dict:
    """One look from several photos: the mean of each number, over the photos that show it."""
    if len(fs) == 1:
        return fs[0]
    out = {k: round(float(np.mean([f[k] for f in fs])), 4) for k in ("p1", "p5", "p50", "p95", "p99", "sat")}
    out["bw"] = sum(f["bw"] for f in fs) > len(fs) / 2
    out["tint"] = {}
    for k in ("sh", "mid", "hi"):
        got = [f["tint"][k] for f in fs if f["tint"].get(k)]
        out["tint"][k] = np.mean(got, axis=0).round(4).tolist() if got else None
    out["bands"] = {}
    for b in editing.BANDS:
        got = [f["bands"][b] for f in fs if b in f["bands"]]
        if got:
            out["bands"][b] = {k: round(float(np.mean([g[k] for g in got])), 3) for k in ("share", "sat", "off")}
    return out


def _tint_vector(r: dict, amt: str, hue: str, weight: float) -> np.ndarray:
    if amt not in r:
        return np.zeros(3, dtype=np.float32)
    return editing.hue_vector(r.get(hue, 0)) * (r[amt] / 100.0 * 0.22 * weight)


def _solve_tint(v: np.ndarray, weight: float) -> tuple[int, int]:
    """The hue and amount whose tint, at this mean weight, adds the colour vector v."""
    n = float(np.linalg.norm(v))
    if n < 1e-4:
        return 0, 0
    best = max(range(0, 360, 5), key=lambda d: float(v @ editing.hue_vector(d)) / float(np.linalg.norm(editing.hue_vector(d))))
    hv = editing.hue_vector(best)
    amt = float(v @ hv) / float(hv @ hv) / (0.22 * max(weight, 0.05)) * 100.0
    return best, int(round(min(max(amt, 0.0), 100.0)))


WEIGHT = {"sh": 0.55, "mid": 0.6, "hi": 0.45}  # how much of a region's tint setting a neutral pixel there typically receives
# How far a learned look may go. Beyond these, a difference is more likely the subject than the style.
CAPS = {"blacks": 45, "whites": 40, "midtones": 30, "saturation": 40, "sh_amt": 50, "mid_amt": 35, "hi_amt": 50, "hsl": 45}
SCALARS = ("p1", "p50", "p99", "sat")


def delta(before: dict, after: dict) -> dict:
    """What an edit did to a look: the change in each number, and the hue bands' change in saturation and lean."""
    out = {k: round(after[k] - before[k], 4) for k in SCALARS}
    out["tint"] = {k: (np.subtract(after["tint"][k], before["tint"][k]).round(4).tolist() if after["tint"].get(k) and before["tint"].get(k) else None)
                   for k in ("sh", "mid", "hi")}  # fmt: skip
    out["bands"] = {b: {"sat": round(after["bands"][b]["sat"] - before["bands"][b]["sat"], 3), "off": round(after["bands"][b]["off"] - before["bands"][b]["off"], 1)}
                    for b in after["bands"] if b in before["bands"]}  # fmt: skip
    return out


def target_for(f: dict, look: dict, change: dict | None) -> dict:
    """The look to aim this picture at. With an edit to learn from, its change is added to this picture's own numbers,
    so a dark scene stays darker than a bright one. Without, the black and white points and saturation are matched,
    and the middle of the tones is left alone: how bright the middle is says more about the scene than the style."""
    t = {"bw": look.get("bw")}
    if change:
        t.update({k: f[k] + change[k] for k in SCALARS})
        t["tint"] = {k: (np.add(f["tint"][k], change["tint"][k]).tolist() if f["tint"].get(k) and (change.get("tint") or {}).get(k) else None)
                     for k in ("sh", "mid", "hi")}  # fmt: skip
        # each colour's saturation relative to the whole picture's, as the edit left it
        t["bands"] = {b: {"rel": (f["bands"][b]["sat"] + d["sat"]) / max(t["sat"], 1e-3), "off": f["bands"][b]["off"] + d["off"]}
                      for b, d in change["bands"].items() if b in f["bands"]}  # fmt: skip
    else:
        # Only the finished look is known, so scene and style cannot be told apart. What is taken is what a scene
        # changes least: where black and white sit, and half the way to its saturation. Tints and single colours
        # are left alone; measured, copying them from a look alone made photos further from it, not closer.
        t.update({"p1": look["p1"], "p99": look["p99"], "sat": f["sat"] + (look["sat"] - f["sat"]) * 0.5, "p50": None})
        t["tint"], t["bands"] = {}, {}
    return t


def _gap(f: dict, t: dict) -> float:
    g = abs(f["p1"] - t["p1"]) + abs(f["p99"] - t["p99"]) + (abs(f["p50"] - t["p50"]) if t.get("p50") is not None else 0) + abs(f["sat"] - t["sat"])
    for k in ("sh", "mid", "hi"):
        if t["tint"].get(k) and f["tint"].get(k):
            g += float(np.abs(np.array(t["tint"][k]) - np.array(f["tint"][k])).sum()) * 2
    return g


def _capped(r: dict) -> dict:
    out = dict(r)
    for k, lim in CAPS.items():
        if k == "hsl" and "hsl" in out:
            out["hsl"] = {b: [max(min(x, lim), -lim) for x in v] for b, v in out["hsl"].items()}
        elif k in out:
            out[k] = max(min(out[k], lim), -lim)
    return editing.clean(out)


def fit(im: Image.Image, look: dict, change: dict | None = None, rounds: int = ROUNDS) -> dict:
    """The grading that brings this picture's look closest to the template's: try, measure, correct, keep the best try."""
    base = _small(im)
    f0 = features(base)
    t = target_for(f0, look, change)
    r: dict = {"bw": True} if t.get("bw") else {}
    best, best_gap = dict(r), _gap(f0, t)
    for _ in range(rounds):
        f = features(editing.render(base, r))
        gap = _gap(f, t)
        if gap < best_gap:
            best, best_gap = dict(r), gap
        r["blacks"] = r.get("blacks", 0) + (t["p1"] - f["p1"]) * 500
        r["whites"] = r.get("whites", 0) + (t["p99"] - f["p99"]) * 500
        if t.get("p50") is not None:
            r["midtones"] = r.get("midtones", 0) + (t["p50"] - f["p50"]) * 250
        if not t.get("bw"):
            if f["sat"] > 0.02 and t["sat"] > 0.0:
                r["saturation"] = r.get("saturation", 0) + (t["sat"] / f["sat"] - 1.0) * 60
            for k in ("sh", "mid", "hi"):
                tk, fk = t["tint"].get(k), f["tint"].get(k)
                if tk is None or fk is None:
                    continue
                want = _tint_vector(r, f"{k}_amt", f"{k}_hue", WEIGHT[k]) + (np.array(tk) - np.array(fk)) * 0.8
                r[f"{k}_hue"], r[f"{k}_amt"] = _solve_tint(want, WEIGHT[k])
            hsl = dict(r.get("hsl") or {})
            for b, tb in t["bands"].items():
                fb = f["bands"].get(b)
                if not fb or not t["sat"] or not f["sat"]:
                    continue  # this picture has none of that colour to adjust
                cur = list(hsl.get(b, [0, 0, 0]))
                cur[0] += (tb["off"] - fb["off"]) / 30.0 * 100 * 0.5
                cur[1] += (tb["rel"] / max(fb["sat"] / f["sat"], 1e-3) - 1.0) * 50
                hsl[b] = cur
            r["hsl"] = hsl
        r = _capped(r)
    f = features(editing.render(base, r))
    if _gap(f, t) < best_gap:
        best = r
    return {k: v for k, v in editing.clean(best).items() if k in STYLE_KEYS}


def scaled(style: dict, strength: float) -> dict:
    """A look at part strength: amounts are scaled, hues stay where they are."""
    s = min(max(strength, 0.0), 1.0)
    out = {}
    for k, v in style.items():
        if k in SCALED:
            out[k] = v * s
        elif k == "hsl":
            out[k] = {b: [x * s for x in vals] for b, vals in v.items()}
        elif k == "bw":
            if s >= 0.5:
                out[k] = v
        else:
            out[k] = v
    return editing.clean(out)


def correction(ctx: Ctx, pid: int, im: Image.Image) -> dict:
    """What this photo needs for its own light before any look is laid on: exposure, and a clear colour cast.

    A cast is left alone in warm light (golden hour, sunsets, night): there the colour is the point."""
    st = editing.tone_stats(im)
    out: dict = {}
    # Only a mild nudge: a product on white or a night street is meant to be bright or dark, and a look should not undo that.
    if abs(st["need"].get("exposure", 0)) >= 0.3:
        out["exposure"] = max(min(st["need"]["exposure"] * 0.5, 0.4), -0.4)
    p = ctx.db.one("SELECT light, category FROM photos WHERE id=?", (pid,))
    if p and (p["light"] in WARM_LIGHT or p["category"] in WARM_SCENES):
        return editing.clean(out)
    mid = features(im)["tint"].get("mid")
    if mid:
        r_, g_, b_ = mid
        rb, gm = r_ - b_, g_ - (r_ + b_) / 2
        if abs(rb) > 0.025:
            out["temperature"] = -rb / 0.44 * 100 * 0.5
        if abs(gm) > 0.02:
            out["tint"] = gm / 0.22 * 100 * 0.5
    return editing.clean({k: max(min(v, 40), -40) if k != "exposure" else v for k, v in out.items()})


# -------------------------------------------------------------------- templates


def _row(r) -> dict:
    return {"key": f"u{r['id']}", "id": r["id"], "kind": "user", "name": r["name"], "note": r["note"] or "", "photo_ids": json.loads(r["photo_ids"]),
            "copy": json.loads(r["recipe"]) if r["recipe"] else {}, "features": json.loads(r["features"]), "created_at": r["created_at"]}  # fmt: skip


_builtin_features: dict[str, dict] = {}


def _chart() -> Image.Image:
    """A grey ramp and a band of every hue: what a built-in look is measured on, since it has no photo of its own."""
    w, h = 360, 240
    x = np.linspace(0, 1, w, dtype=np.float32)
    grey = np.repeat(np.repeat(x[None, :, None], 3, axis=2), h // 2, axis=0)
    hues = editing._rgb(np.repeat(np.linspace(0, 359, w, dtype=np.float32)[None, :], h // 2, axis=0),
                        np.full((h // 2, w), 0.55, np.float32), np.repeat(np.linspace(0.35, 0.95, h // 2, dtype=np.float32)[:, None], w, axis=1))  # fmt: skip
    return Image.fromarray((np.concatenate([grey, hues], axis=0) * 255).astype(np.uint8))


def builtin(key: str) -> dict:
    b = BUILTIN[key]
    if key not in _builtin_features:
        _builtin_features[key] = features(editing.render(_chart(), b["recipe"]))
    return {"key": f"b:{key}", "kind": "builtin", "name": b["name"], "note": b["note"], "photo_ids": [], "copy": editing.clean(b["recipe"]),
            "features": _builtin_features[key], "en": b["en"]}  # fmt: skip


def templates(ctx: Ctx) -> list[dict]:
    mine = [_row(r) for r in ctx.db.all("SELECT * FROM tone_templates ORDER BY id DESC")]
    return mine + [builtin(k) for k in BUILTIN]


def get(ctx: Ctx, key: str) -> dict:
    if key.startswith("b:") and key[2:] in BUILTIN:
        return builtin(key[2:])
    if key.startswith("u") and key[1:].isdigit():
        r = ctx.db.one("SELECT * FROM tone_templates WHERE id=?", (int(key[1:]),))
        if r:
            return _row(r)
    raise KeyError(key)


def look_of(ctx: Ctx, pid: int, px: int = LOOK_PX) -> Image.Image:
    with Image.open(ctx.look(pid, px)) as im:
        return im.convert("RGB")


def _mean_change(changes: list[dict], weight: float = 1.0) -> dict:
    out = {k: round(float(np.mean([c[k] for c in changes])) * weight, 4) for k in SCALARS}
    out["tint"] = {k: ((np.mean([c["tint"][k] for c in changes if c["tint"].get(k)], axis=0) * weight).round(4).tolist()
                       if any(c["tint"].get(k) for c in changes) else None) for k in ("sh", "mid", "hi")}  # fmt: skip
    out["bands"] = {b: {k: round(float(np.mean([c["bands"][b][k] for c in changes if b in c["bands"]])) * weight, 3) for k in ("sat", "off")}
                    for b in editing.BANDS if any(b in c["bands"] for c in changes)}  # fmt: skip
    return out


def typical(ctx: Ctx, exclude: set[int] = frozenset(), n: int = 40) -> dict | None:
    """How the user's photos look as the camera left them: the unedited ones, as many as n of them."""
    edited = {r["photo_id"] for r in ctx.db.all("SELECT photo_id FROM edits WHERE recipe IS NOT NULL")}
    ids = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE error IS NULL AND is_best=1 ORDER BY id")
           if r["id"] not in edited and r["id"] not in exclude][:n]  # fmt: skip
    fs = []
    for pid in ids:
        try:
            fs.append(features(_small(retouch.base_image(ctx, pid), LOOK_PX)))
        except OSError:
            continue
    return average(fs) if len(fs) >= 5 else None


def create(ctx: Ctx, name: str, photo_ids: list[int], note: str = "") -> dict:
    """A template from photos the user is proud of, as they look now.

    What the template keeps is the change that makes the look, since the look itself is half the scene. Measured on
    the demo library, applying a look learned this way brought photos 40 to 95 percent of the way to it. For photos
    edited here the change is the edit's own. For photos edited elsewhere, or not at all, it is how they differ from
    the user's photos as the camera leaves them: with three or more of them this worked about as well; with one or
    two it made photos further from the look, so then only half of it is taken and the template is marked as unsure.
    """
    ids = [pid for pid in dict.fromkeys(photo_ids) if ctx.db.one("SELECT 1 FROM photos WHERE id=? AND error IS NULL", (pid,))][:8]
    if not ids:
        raise ValueError("請至少選一張照片。")
    name = " ".join(str(name or "").split())[:30] or "我的色調"
    looks = {pid: features(look_of(ctx, pid)) for pid in ids}
    f = average(list(looks.values()))
    edits, copy = [], {}
    for pid in ids:
        rec = retouch.load(ctx, pid)["recipe"]
        if any(k in rec for k in STYLE_KEYS + ("contrast", "temperature", "tint", "highlights", "shadows")):
            original = _small(retouch.base_image(ctx, pid), LOOK_PX)
            # the look is what the grading did on top of the photo's own corrections (exposure, white balance)
            edits.append(delta(features(editing.render(original, {k: v for k, v in rec.items() if k not in STYLE_KEYS})),
                               features(editing.render(original, rec))))  # fmt: skip
            if not copy:  # the first edited one gives the adjustments to copy
                copy = {k: v for k, v in rec.items() if k not in ("crop", "rotate", "exposure")}
    if edits:
        f["change"], f["learned"] = _mean_change(edits), "edits"
    else:
        base = typical(ctx, set(ids))
        if base is not None:
            many = len(ids) >= 3
            f["change"], f["learned"] = _mean_change([delta(base, look) for look in looks.values()], 1.0 if many else 0.5), "library" if many else "few"
        else:
            f["learned"] = "look"
    cur = ctx.db.run("INSERT INTO tone_templates(name, note, photo_ids, recipe, features, created_at) VALUES (?,?,?,?,?,?)",
                     (name, " ".join(str(note or "").split())[:200], json.dumps(ids), json.dumps(copy) if copy else None, json.dumps(f), time.time()))  # fmt: skip
    return get(ctx, f"u{cur.lastrowid}")


def update(ctx: Ctx, tid: int, name: str | None = None, note: str | None = None) -> dict:
    if name is not None and name.strip():
        ctx.db.run("UPDATE tone_templates SET name=? WHERE id=?", (" ".join(name.split())[:30], tid))
    if note is not None:
        ctx.db.run("UPDATE tone_templates SET note=? WHERE id=?", (" ".join(note.split())[:200], tid))
    return get(ctx, f"u{tid}")


def delete(ctx: Ctx, tid: int) -> None:
    ctx.db.run("DELETE FROM tone_templates WHERE id=?", (tid,))


def _hex(v: np.ndarray, base: float = 0.5) -> str:
    c = np.clip(base + np.asarray(v) * 3.0, 0, 1)
    return "#" + "".join(f"{int(x * 255):02x}" for x in c)


def card(t: dict) -> dict:
    """What a template's tone card draws: tints, the tone range, overall saturation and each colour's push."""
    f = t["features"]
    tints = {k: (_hex(v, b) if v else None) for (k, b) in (("sh", 0.25), ("mid", 0.5), ("hi", 0.8)) for v in [f["tint"].get(k)]}
    return {"tints": tints, "tone": [f["p1"], f["p50"], f["p99"]], "sat": f["sat"], "bw": f["bw"],
            "bands": {b: v["sat"] for b, v in f["bands"].items()}}  # fmt: skip


LEARNED = {"edits": "從你的修圖學到的", "library": "和你平常的照片比出來的", "few": "照片太少，只套一半，可能不準", "look": "只照最後的樣子對黑白位，可能不準"}


def public(t: dict) -> dict:
    learned = "builtin" if t["kind"] == "builtin" else t["features"].get("learned", "look")
    return {k: t[k] for k in ("key", "kind", "name", "note", "photo_ids") if k in t} | {
        "card": card(t), "can_copy": bool(t["copy"]) and t["kind"] == "user", "learned": learned, "learned_zh": LEARNED.get(learned, "內建")}


# ------------------------------------------------------------------- applying


def propose(ctx: Ctx, pid: int, key: str, strength: float = 0.8, mode: str = "style", correct: bool = True, current: dict | None = None) -> dict:
    """The edit a template would give this photo, on top of what it has. Nothing is saved.

    The photo keeps its own corrections and geometry; its previous look, if any, is replaced by the template's.
    `mode` "copy" takes the template photo's own adjustments, "style" learns the look from how it looks."""
    t = get(ctx, key)
    cur = retouch.load(ctx, pid)["recipe"] if current is None else editing.clean(current)
    base = {k: v for k, v in cur.items() if k not in STYLE_KEYS}
    original = retouch.base_image(ctx, pid)
    fixed = {}
    if correct:
        fixed = {k: v for k, v in correction(ctx, pid, editing.render(original, base)).items() if k not in base}
        base = {**base, **fixed}
    if t["kind"] == "builtin":
        style, how = t["copy"], "builtin"
    elif mode == "copy" and t["copy"]:
        style, how = {k: v for k, v in t["copy"].items() if k in STYLE_KEYS}, "copy"
        base = {**base, **{k: v for k, v in t["copy"].items() if k not in STYLE_KEYS and k not in base}}  # its contrast, white balance and the rest
    else:
        style, how = fit(editing.render(original, base), t["features"], t["features"].get("change")), "style"
    recipe = editing.clean({**base, **scaled(style, strength)})
    return {"photo_id": pid, "key": key, "name": t["name"], "recipe": recipe, "before": cur, "correction": fixed, "how": how,
            "strength": strength, "words": "、".join(x for x in (retouch.describe({k: v for k, v in recipe.items() if k not in STYLE_KEYS or k in ("saturation", "vibrance", "bw")}),
                                                                 describe_grade(recipe)) if x and x != "沒有調整") or "沒有調整"}  # fmt: skip


BAND_ZH = {"red": "紅", "orange": "橙", "yellow": "黃", "green": "綠", "aqua": "青", "blue": "藍", "purple": "紫", "magenta": "洋紅"}


def _hue_zh(deg: float) -> str:
    names = [(15, "紅"), (45, "橙"), (75, "黃"), (150, "綠"), (200, "青"), (250, "藍"), (290, "紫"), (340, "洋紅"), (361, "紅")]
    return next(n for limit, n in names if deg % 360 < limit)


def describe_grade(r: dict) -> str:
    parts = []
    for k, zh in (("blacks", "黑位"), ("whites", "白位"), ("midtones", "中間調")):
        if k in r:
            parts.append(f"{zh} {r[k]:+.0f}")
    for k, zh in (("sh", "暗部"), ("mid", "中間調"), ("hi", "亮部")):
        if f"{k}_amt" in r:
            parts.append(f"{zh}偏{_hue_zh(r[f'{k}_hue'])}")
    for b, (h, s, l_) in (r.get("hsl") or {}).items():
        bits = [w for w, v in (("色相", h), ("飽和", s), ("明度", l_)) if abs(v) >= 5]
        if bits:
            parts.append(f"{BAND_ZH[b]}色調整")
    if "grain" in r:
        parts.append("顆粒")
    return "、".join(parts)


def record(ctx: Ctx, pid: int, key: str) -> None:
    """A template the user applied to a photo: what recommendation learns from."""
    cat = ctx.db.val("SELECT category FROM photos WHERE id=?", (pid,))
    ctx.db.run("INSERT INTO tone_uses(photo_id, template, category, created_at) VALUES (?,?,?,?)", (pid, key, cat, time.time()))


# --------------------------------------------------------------- recommending


def _scores(ctx: Ctx, pid: int, ts: list[dict]) -> dict[str, float]:
    emb, ids, vecs = ctx.vectors()
    if vecs is None or pid not in ids:
        return {t["key"]: 0.0 for t in ts}
    index = {p: i for i, p in enumerate(ids)}
    v = vecs[index[pid]]
    out = {}
    for t in ts:
        if t["kind"] == "builtin":
            got = contest.theme_scores(ctx, {"probes": [{"en": t["en"]}]}, vecs[index[pid]][None, :])
            out[t["key"]] = float(got[0][0]) / 100.0 * 0.8 if got is not None else 0.0  # a description is weaker evidence than one's own photos
    for t in ts:
        if t["kind"] == "user":
            refs = [index[p] for p in t["photo_ids"] if p in index and p != pid]
            out[t["key"]] = float(max(vecs[refs] @ v)) if refs else 0.0
    cat = ctx.db.val("SELECT category FROM photos WHERE id=?", (pid,))
    for r in ctx.db.all("SELECT template, COUNT(*) n FROM tone_uses WHERE category IS ? GROUP BY template", (cat,)):
        if r["template"] in out:
            out[r["template"]] += min(0.05 * r["n"], 0.15)  # what the user has chosen for this kind of photo before
    return out


PICK_SCHEMA = {"type": "object", "properties": {"choice": {"type": "integer"}, "reason": {"type": "string"}},
               "required": ["choice", "reason"], "additionalProperties": False}  # fmt: skip


def recommend(ctx: Ctx, pid: int, n: int = 3, use_model: bool = True, strength: float = 0.8) -> dict:
    """The templates most likely to suit this photo, each with the edit it would give, and the on-device model's pick."""
    ts = templates(ctx)
    sc = _scores(ctx, pid, ts)
    top = sorted(ts, key=lambda t: -sc.get(t["key"], 0.0))[:n]
    cands = [{**public(t), "score": round(sc.get(t["key"], 0.0), 3), **propose(ctx, pid, t["key"], strength)} for t in top]
    pick = None
    if use_model and cands:
        try:
            vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
            original = retouch.base_image(ctx, pid)
            cur = retouch.load(ctx, pid)["recipe"]
            tiles = [editing.render(original, cur)] + [editing.render(original, c["recipe"]) for c in cands]
            tiles = [_small(x, 384) for x in tiles]
            sheet = imaging.jpeg_bytes(editing.contact_sheet(tiles, list(range(1, len(tiles) + 1)), cols=len(tiles)), 85)
            names = "\n".join(f"{i + 2}. {c['name']}：{c['note']}" for i, c in enumerate(cands))
            d = vlm.chat_json(
                "你是攝影師的調色助理。只輸出 JSON，用繁體中文。",
                f"總表裡的 1 號是這張照片現在的樣子，2 號以後是套用不同色調後的樣子：\n{names}\n\n"
                "哪一個色調最適合這張照片的內容和氣氛？色調要襯托畫面，不是搶走它。都不適合就選 1。\n"
                "- choice：你選的編號\n- reason：一句話說明為什麼，指出畫面裡的東西",
                [sheet], PICK_SCHEMA, max_tokens=300)  # fmt: skip
            c = int(d.get("choice") or 1)
            pick = {"key": cands[c - 2]["key"] if 2 <= c <= len(cands) + 1 else None, "reason": " ".join(str(d.get("reason") or "").split())[:200],
                    "model": vlm.model}  # fmt: skip
        except (local_vlm.LocalModelError, OSError, ValueError):
            pick = None
    return {"photo_id": pid, "candidates": cands, "pick": pick}


def judge(ctx: Ctx, pid: int, keys: list[str], strength: float = 0.8) -> dict:
    """The external model scores the photo as it is and with each template, without being told which is which. Costs tokens."""
    original = retouch.base_image(ctx, pid)
    cur = retouch.load(ctx, pid)["recipe"]
    versions = [("now", cur)] + [(k, propose(ctx, pid, k, strength)["recipe"]) for k in keys[:4]]
    order = versions[:]
    random.Random(pid * 7919 + len(keys)).shuffle(order)
    parts: list = [
        f"下面是同一張照片的 {len(order)} 個版本，色調不同，順序是隨機的。請像評審一樣為每一個版本打分數，同一張照片的版本之間要比得出高下："
        "色調讓畫面更好、更有氣氛就給比較高的分數；顏色不自然、膚色或天空走樣、色調和內容不搭就給比較低的分數。\n"
        "- no 是作品編號\n- composition / lighting / color / subject / story / overall：構圖、光線、色彩、主體明確度、意境與故事、整體印象，各 1～10 分\n"
        "- note：這個版本和其他版本相比，好在哪裡或差在哪裡，一句話"
    ]
    for i, (_, rec) in enumerate(order):
        parts += [f"作品 {i + 1}：", Img(imaging.jpeg_bytes(_small(editing.render(original, rec), 768), 88))]
    prov = get_provider(ctx.settings)
    from .retouch_seminar import JUDGE_SCHEMA

    res = prov.generate(system=seminar.CRITIC, parts=parts, schema=JUDGE_SCHEMA, max_tokens=4000)
    contest.log_call(ctx, res, prov.name, "tone_judge", None, photos=1)
    by_no = {int(x.get("no", 0)): x for x in res.data.get("reviews") or [] if isinstance(x, dict)}
    scores = {}
    for i, (k, _) in enumerate(order):
        x = by_no.get(i + 1)
        if x:
            scores[k] = {"overall": x.get("overall"), "color": x.get("color"), "note": " ".join(str(x.get("note") or "").split())[:200]}
    if not scores:
        raise CloudError("外部模型沒有評分，請再試一次。")
    best = max(scores, key=lambda k: (scores[k]["overall"] or 0, k == "now"))
    return {"photo_id": pid, "scores": scores, "best": best, "tokens": res.input_tokens + res.output_tokens, "model": res.model}


# ------------------------------------------------------------------------ batch


def _stored(ctx: Ctx) -> dict[int, dict]:
    out = {}
    for r in ctx.db.all("SELECT photo_id, recipe, suggested FROM edits"):
        s = (json.loads(r["suggested"]) if r["suggested"] else {}).get(SOURCE)
        if s:
            out[r["photo_id"]] = {"recipe": json.loads(r["recipe"]) if r["recipe"] else {}, "proposal": s}
    return out


def scope_ids(ctx: Ctx, scope: str, xid: int | None = None) -> list[int]:
    if scope == "exhibition" and xid:
        return [r["photo_id"] for r in ctx.db.all("SELECT photo_id FROM exhibition_works WHERE exhibition_id=? AND role='work' ORDER BY chapter, position", (xid,))]
    where = "error IS NULL AND is_best=1 AND COALESCE(flag,'') != 'reject'" + (" AND flag='pick'" if scope == "picks" else "")
    return [r["id"] for r in ctx.db.all(f"SELECT id FROM photos WHERE {where} ORDER BY (flag='pick') DESC, COALESCE(vlm_score, prefilter, 0) DESC, id")]


def batch(ctx: Ctx, job: Job, key: str, ids: list[int], strength: float = 0.8, mode: str = "style", correct: bool = True) -> dict:
    """Proposals for many photos, laid over their present edits. Nothing is applied."""
    t = get(ctx, key)
    done = failed = 0
    job.progress(0, len(ids), f"套用「{t['name']}」")
    for pid in ids:
        if job.cancelled():
            break
        try:
            p = propose(ctx, pid, key, strength, mode, correct)
        except (OSError, ValueError):
            failed += 1
            continue
        retouch.store_suggestion(ctx, pid, SOURCE, {**p, "state": "pending", "at": time.time()})
        done += 1
        job.progress(done + failed, len(ids), f"套用「{t['name']}」")
    return {"proposed": done, "failed": failed, "template": t["name"]}


def listing(ctx: Ctx) -> dict:
    rows = []
    for pid, have in _stored(ctx).items():
        p = have["proposal"]
        rows.append({"id": pid, "state": p.get("state", "pending"), "name": p.get("name"), "key": p.get("key"), "recipe": p["recipe"], "words": p.get("words", ""),
                     "at": p.get("at"), "unchanged_since": editing.clean(have["recipe"]) == editing.clean(p["recipe"])})  # fmt: skip
    rows.sort(key=lambda r: -(r["at"] or 0))
    return {"pending": [r for r in rows if r["state"] == "pending"], "applied": [r for r in rows if r["state"] == "applied"]}


def decide(ctx: Ctx, ids: list[int], action: str) -> dict:
    """Take proposals, turn them down, or take back ones that were taken.

    A proposal is laid over the photo's edit as it was when it was made; if the photo has been edited since, it is left
    for the user to look at again. Taking one back returns the edit it replaced, unless the photo was changed after."""
    if action not in ("accept", "reject", "revert"):
        raise ValueError(action)
    kept = _stored(ctx)
    done = skipped = 0
    for pid in ids:
        have = kept.get(pid)
        if not have:
            continue
        p, now = have["proposal"], editing.clean(have["recipe"])
        state = p.get("state", "pending")
        if action == "accept" and state == "pending":
            if now != editing.clean(p.get("before")):
                skipped += 1
                continue
            retouch.save_recipe(ctx, pid, p["recipe"])
            record(ctx, pid, p["key"])
            p["state"] = "applied"
        elif action == "reject" and state == "pending":
            p["state"] = "rejected"
        elif action == "revert" and state == "applied":
            if now != editing.clean(p["recipe"]):
                skipped += 1
                continue
            retouch.save_recipe(ctx, pid, p.get("before") or {})
            p["state"] = "pending"
        else:
            continue
        retouch.store_suggestion(ctx, pid, SOURCE, p)
        done += 1
    return {"done": done, "skipped": skipped, **listing(ctx)}


# ------------------------------------------------------------------ consistency

# How far a work may stray from the series' median before it is pointed out. Set so that the scene alone
# (a snowfield next to a temple) does not trip it, only a clearly different treatment.
WORDS = [("p50", 0.14, "偏亮", "偏暗"), ("p1", 0.08, "黑位偏灰", "黑位偏深"), ("sat", 0.14, "飽和度偏高", "飽和度偏低")]
WARM_STRAY = 0.07
STRAY = 1.0


def consistency(ctx: Ctx, xid: int) -> dict:
    """How far each work of a series strays from the series' own look, and in which direction."""
    ids = scope_ids(ctx, "exhibition", xid)
    fs = {pid: features(look_of(ctx, pid, 384)) for pid in ids}
    if len(fs) < 3:
        return {"works": [], "reference": None}
    ref = {k: float(np.median([f[k] for f in fs.values()])) for k in ("p1", "p50", "p99", "sat")}
    ref_warm = float(np.median([f["warm"] for f in fs.values()]))
    out = []
    for pid, f in fs.items():
        notes, dist = [], 0.0
        for k, lim, up, down in WORDS:
            d = f[k] - ref[k]
            dist += abs(d) / lim
            if abs(d) >= lim:
                notes.append(up if d > 0 else down)
        rb = f["warm"] - ref_warm  # the whole picture's balance of red against blue, against the series' own
        dist += abs(rb) / WARM_STRAY
        if abs(rb) >= WARM_STRAY:
            notes.append("偏暖" if rb > 0 else "偏冷")
        off = round(dist / 4, 2)  # 1.0: on average every measure is as far off as the line where it would be pointed out
        out.append({"photo_id": pid, "off": off, "notes": notes, "stray": bool(notes) and off >= STRAY})
    return {"works": out, "reference": ref, "strays": sum(w["stray"] for w in out)}
