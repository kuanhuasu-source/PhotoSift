"""A seminar: the on-device model and a panel of external models critique the same photos, read each other,
and the on-device model keeps what it learned.

Nothing here is tied to a contest or an exhibition. The photos are ones the
user picked, and they are judged simply as photographs.

    round 1   every model critiques every photo on its own
    exchange  each is shown what the others wrote
    round 2   every model critiques again, saying where it agrees, where it does not, and why
    advice    the lead teacher reads the on-device model's second round and writes it advice
    notebook  the on-device model reads the advice, thinks, and rewrites its own short list of principles
    retest    it judges the same photos once more, alone, with the new notebook;
              a notebook that took it further from the panel is kept on file but not put to use

The panel is one or more external models ("teachers"): different vendors, or
the same model at different effort levels. They read each other too, so a
seminar doubles as a side-by-side comparison of them on the user's own photos.

The notebook is the long-term part (see notebook.py). It grows: a seminar adds
a few rules and may reword particular ones, and never rewrites the rest. For
each photo the on-device model judges afterwards it is shown the rules that fit
that photo. Whether a session helped is measured twice: the retest straight
away, and, on photos it has never discussed, the first round of the next one.
"""

from __future__ import annotations

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

from . import cloud, contest, editing, imaging, local_vlm, notebook
from .cloud import CloudError, Img, estimate_image_tokens
from .context import Ctx

DIMS = [("composition", "構圖"), ("lighting", "光線"), ("color", "色彩"), ("subject", "主體"), ("story", "意境與故事"), ("overall", "整體")]
STANCES = ["同意", "部分同意", "不同意"]
MAX_ADD, MAX_REVISE = 6, 3  # how much one seminar may change the notebook
DEFAULT_PHOTOS, MAX_PHOTOS = 8, 12
NAMES = "甲乙丙丁"
GEMINI_CLI_OVERHEAD = 15000  # tokens of the tool's own instructions on every call, roughly, as measured

CRITIC = (
    "你是攝影評審。請單純就照片本身評價，不考慮任何比賽、展覽或用途。\n"
    "分數是 1～10 分，要有鑑別度：一般的生活快照 4～5 分，構圖和光線都好的照片 6～7 分，"
    "只有真正讓人停下來多看一眼的作品才給 8 分以上。評語要指出畫面裡具體的東西，不說空話。全部用繁體中文。"
)
ASK = (
    "- composition / lighting / color / subject / story / overall：構圖、光線、色彩、主體明確度、意境與故事、整體印象，各 1～10 分\n"
    "- strengths：最主要的優點，一句話\n- weaknesses：最主要的缺點，一句話\n- improve：最值得做的一個改進（拍攝時或後製），一句話"
)


# ------------------------------------------------------------------ notebook


def knowledge(ctx: Ctx) -> dict:
    """The judging notebook in use: {id, rules, reflection, source, created_at, seminar_id}."""
    return notebook.current(ctx, "judge")


def save_knowledge(ctx: Ctx, rules: list, reflection: str = "", source: str = "user", seminar_id: int | None = None) -> dict:
    return notebook.save(ctx, rules, reflection, source, seminar_id, "judge")


def versions(ctx: Ctx) -> list[dict]:
    return notebook.versions(ctx, "judge")


def restore(ctx: Ctx, kid: int | None) -> dict:
    """Makes an earlier version the one in use. None means the time before there was any notebook."""
    return notebook.activate(ctx, kid, "judge")


def guide(ctx: Ctx, pid: int | None = None) -> str:
    """The notebook as a block for a system prompt, chosen for this photo. Empty until there is something in it."""
    return notebook.guide(ctx, pid, "judge")


# ------------------------------------------------------------------- schemas


def _item(extra: dict | None = None, with_id: bool = False) -> dict:
    props = {**({"id": {"type": "integer"}} if with_id else {}), **{k: {"type": "integer"} for k, _ in DIMS},
             "strengths": {"type": "string"}, "weaknesses": {"type": "string"}, "improve": {"type": "string"}, **(extra or {})}  # fmt: skip
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


SECOND = {"stance": {"type": "string", "enum": STANCES}, "changed": {"type": "string"}}


def _many(extra: dict | None = None) -> dict:
    return {"type": "object", "properties": {"reviews": {"type": "array", "items": _item(extra, True)}}, "required": ["reviews"],
            "additionalProperties": False}  # fmt: skip


ADVICE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "did_well": {"type": "array", "items": {"type": "string"}},
        "habits": {"type": "array", "items": {
            "type": "object", "properties": {"pattern": {"type": "string"}, "evidence": {"type": "string"}, "correction": {"type": "string"}},
            "required": ["pattern", "evidence", "correction"], "additionalProperties": False}},
        "rules": {"type": "array", "items": {
            "type": "object", "properties": {"rule": {"type": "string"}, "applies": {"type": "string"}, "applies_en": {"type": "string"}},
            "required": ["rule", "applies", "applies_en"], "additionalProperties": False}},
        "copying": {"type": "string"},
    },
    "required": ["summary", "did_well", "habits", "rules", "copying"],
    "additionalProperties": False,
}  # fmt: skip
NUMBERED = {"type": "array", "items": {"type": "object", "properties": {"no": {"type": "integer"}, "rule": {"type": "string"}},
                                       "required": ["no", "rule"], "additionalProperties": False}}  # fmt: skip
REFLECT_SCHEMA = {
    "type": "object",
    "properties": {"reflection": {"type": "string"}, "adopt": NUMBERED, "revise": NUMBERED},
    "required": ["reflection", "adopt", "revise"],
    "additionalProperties": False,
}
FIX_SCHEMA = {"type": "object", "properties": {"rules": NUMBERED}, "required": ["rules"], "additionalProperties": False}
RULE_ASK = (
    "- rules：3～6 條可以直接照著做的評審原則，每條有三個欄位。\n"
    "  rule：原則本身，一句話，60 個字以內。只寫「要看什麼」以及「看到什麼算優點、看到什麼算缺點」，並說清楚什麼情況才算。"
    "完全不要提到分數：不寫給高分、給低分、扣幾分、不超過幾分。分數它會照平常的標準給；原則一談到分數高低，"
    "小模型就會把每一張照片都往那個方向推，整批偏高或偏低。"
    "不要提到這次的特定照片，也不要寫和其他評審討論的事。\n"
    "  applies：這條原則適用的照片類型，用中文，例如「逆光或剪影的照片」「主體是人的照片」；對所有照片都適用就寫「所有照片」。"
    "真正對所有照片都適用的最多兩條，其餘請指明類型。\n"
    "  applies_en：用一句英文描述那類照片的畫面，例如 a backlit photo with people in silhouette，程式會拿它比對照片；"
    "所有照片都適用就留空字串。\n"
)


def _offered(raw) -> list[dict]:
    """The teacher's rules, tidied: [{text, when, when_en}]. A plain sentence is taken as a rule for every photo."""
    out = []
    for x in (raw or [])[:MAX_ADD]:
        d = x if isinstance(x, dict) else {"rule": x}
        out.append({"text": d.get("rule") or d.get("text"), "when": d.get("applies") or d.get("when"), "when_en": d.get("applies_en") or d.get("when_en")})
    return [{k: r[k] for k in ("text", "when", "when_en")} for r in notebook.clean(out)]


def _numbered(rules: list[dict]) -> str:
    return "\n".join(f"{i + 1}. （{r['when'] or '所有照片'}）{r['text']}" for i, r in enumerate(rules))


def tidy_advice(a: dict) -> dict:
    """A teacher's advice as it is stored and shown."""
    return {
        "summary": str(a.get("summary", "")).strip()[:400],
        "did_well": [str(x).strip()[:200] for x in (a.get("did_well") or [])[:3] if str(x).strip()],
        "habits": [{k: str(h.get(k, "")).strip()[:300] for k in ("pattern", "evidence", "correction")} for h in (a.get("habits") or [])[:4]
                   if isinstance(h, dict) and str(h.get("pattern", "")).strip()],
        "rules": _offered(a.get("rules")),
        "copying": str(a.get("copying", "")).strip()[:200],
    }  # fmt: skip


def reflect(vlm, craft: str, advice: dict, old: list[dict], notes: str = "評審筆記",
            no_numbers: str = "不要提到分數，不寫給高分、扣分或幾分", read: str | None = None) -> tuple[str, list[dict], list[dict], str]:  # fmt: skip
    """The on-device model reads a teacher's advice and decides what to write in its notebook.

    Returns (what it says it learned, rules to add, rewordings of its own rules, who wrote them). It takes on
    the teacher's rules in its own words; each keeps the teacher's word on which photos it is for. If it
    writes nothing usable the advice is kept as given, so the teacher's work is not lost.
    """
    offered = advice["rules"]
    said = (f"整體：{advice['summary']}\n" + "".join(f"做得好：{x}\n" for x in advice["did_well"])
            + "".join(f"毛病：{h['pattern']}（{h['evidence']}）→ {h['correction']}\n" for h in advice["habits"])
            + "建議的原則（括號裡是適用的照片）：\n" + _numbered(offered))  # fmt: skip
    opening = f"資深{craft}看完你這次的表現後，給了下面的建議：\n{said}" if read is None else f"{read}\n\n從中整理出的原則（括號裡是適用的照片）：\n{_numbered(offered)}"
    user = (
        f"{opening}\n\n"
        f"你目前的{notes}（之後會一直累積，這次不需要重寫）：\n" + (_numbered(old) if old else "（還沒有）")
        + "\n\n請讀完建議、想一想，然後決定要在筆記裡加上什麼：\n"
        "- reflection：這次你學到最重要的一件事，用你自己的話，一兩句\n"
        "- adopt：建議的原則裡，你要記進筆記的那幾條。no 是建議原則的編號，rule 是你用自己的話重寫的一句話，60 個字以內。"
        f"保留它的條件（什麼情況才算）；{no_numbers}\n"
        "- revise：你目前的筆記裡，和這次建議互相矛盾、需要改寫的那幾條。no 是筆記的編號，rule 是改寫後的一句話。"
        "沒有就給空陣列；沒有列出的筆記會原封不動保留"
    )
    reflection, add, revise = "", [], []
    try:
        d = vlm.chat_json(f"你是正在進修的{craft}。只輸出 JSON，用繁體中文。", user, None, REFLECT_SCHEMA, max_tokens=1400)
        reflection = str(d.get("reflection", "")).strip()[:600]
        for x in (d.get("adopt") or [])[:MAX_ADD]:
            if isinstance(x, dict) and isinstance(x.get("no"), int) and 1 <= x["no"] <= len(offered) and str(x.get("rule", "")).strip():
                add.append({**offered[x["no"] - 1], "text": x["rule"]})  # its wording, the teacher's word on which photos it is for
        revise = [x for x in (d.get("revise") or []) if isinstance(x, dict)][:MAX_REVISE]
    except local_vlm.LocalModelError:
        pass
    if not add:
        return reflection, offered, [], "teacher"
    return reflection, add, revise, "local"


def _clean(d: dict, second: bool = False) -> dict:
    out = {"scores": {k: local_vlm.clamp_score(d.get(k)) for k, _ in DIMS},
           **{k: str(d.get(k, "")).strip()[:300] for k in ("strengths", "weaknesses", "improve")}}  # fmt: skip
    if second:
        out["stance"] = d.get("stance") if d.get("stance") in STANCES else "部分同意"
        out["changed"] = str(d.get("changed", "")).strip()[:300]
    return out


def _say(e: dict) -> str:
    """One critique as a line of text, for showing to another model."""
    scores = "、".join(f"{zh} {e['scores'][k]}" for k, zh in DIMS)
    text = f"{scores}。優點：{e['strengths']}　缺點：{e['weaknesses']}　改進：{e['improve']}"
    if e.get("stance"):
        text += f"　對對方的評價：{e['stance']}。{e['changed']}"
    return text


def _mean(entries: list[dict]) -> dict:
    """What a group of critiques says together, as scores."""
    return {"scores": {k: round(sum(e["scores"][k] for e in entries) / len(entries), 2) for k, _ in DIMS}}


def agreement(pairs: list[tuple[dict, dict]]) -> dict:
    """How close two sets of critiques are: do they rank the photos alike, and how far apart are the scores."""
    pairs = list(pairs)
    if not pairs:
        return {"rank": None, "gap": None, "bias": {}, "n": 0}
    a = [p[0]["scores"] for p in pairs]
    b = [p[1]["scores"] for p in pairs]
    gap = sum(abs(x[k] - y[k]) for x, y in zip(a, b) for k, _ in DIMS) / (len(pairs) * len(DIMS))
    bias = {k: round(sum(x[k] - y[k] for x, y in zip(a, b)) / len(pairs), 2) for k, _ in DIMS}  # positive: the first scores higher
    return {"rank": contest.spearman([x["overall"] for x in a], [y["overall"] for y in b]), "gap": round(gap, 2), "bias": bias, "n": len(pairs)}


def _habits(entries: list[dict]) -> dict:
    """How one judge uses the scale: how generous, and how much it tells photos apart."""
    overall = [e["scores"]["overall"] for e in entries]
    return {"mean": round(statistics.fmean(overall), 2), "spread": round(statistics.pstdev(overall), 2), "lo": min(overall), "hi": max(overall)}


def _standing(a: dict) -> float | None:
    """One figure for how close to the panel: ranking agreement less the average distance between the scores.

    Both count. A notebook that sorts the photos perfectly while scoring each a point too high has not helped,
    and with a handful of photos the ranking figure alone moves a lot on a single swap.
    """
    if a["gap"] is None:
        return None
    return (a["rank"] if a["rank"] is not None else 0.0) - a["gap"]


def _verdict(before: dict, after: dict) -> str:
    """Did the on-device model move toward the panel: 'better', 'worse' or 'same'. Small moves are noise."""
    was, now = _standing(before), _standing(after)
    if was is None or now is None:
        return "same"
    if before["rank"] is None or after["rank"] is None:  # too few photos to rank: go by the scores alone
        was, now = -before["gap"], -after["gap"]
    return "better" if now - was >= 0.15 else "worse" if now - was <= -0.15 else "same"


# -------------------------------------------------------------------- photos


def studied(ctx: Ctx) -> dict[int, int]:
    """How many seminars each photo has been discussed in."""
    seen: dict[int, int] = {}
    for r in ctx.db.all("SELECT photo_ids FROM seminars"):
        for pid in json.loads(r["photo_ids"]):
            seen[pid] = seen.get(pid, 0) + 1
    return seen


def candidates(ctx: Ctx, n: int = DEFAULT_PHOTOS) -> list[int]:
    """The user's picks, one frame per burst: ones never discussed first, then the ones discussed least."""
    seen = studied(ctx)
    rows = ctx.db.all("SELECT id, group_id, rating, taken_ts FROM photos WHERE flag='pick' AND error IS NULL")
    rows.sort(key=lambda r: (seen.get(r["id"], 0), -(r["rating"] or 0), -(r["taken_ts"] or 0)))
    out, groups = [], set()
    for r in rows:
        if r["group_id"] is not None and r["group_id"] in groups:
            continue
        groups.add(r["group_id"])
        out.append(r["id"])
        if len(out) >= max(1, min(n, MAX_PHOTOS)):
            break
    return out


def choices(ctx: Ctx, source: str = "picks", limit: int = 240) -> list[dict]:
    """Photos to choose from by hand, each with how often it has been discussed.

    "picks" is everything the user picked; "all" is the best frame of every burst in the library, most promising first.
    Either way the ones never discussed come first.
    """
    seen = studied(ctx)
    where = "p.flag='pick'" if source == "picks" else "p.is_best=1 AND COALESCE(p.flag,'') != 'reject'"
    rows = ctx.db.all(
        f"SELECT p.id, p.flag, p.caption, p.rating, COALESCE(p.vlm_score, p.prefilter, 0) score FROM photos p WHERE p.error IS NULL AND {where}")
    rows.sort(key=lambda r: (seen.get(r["id"], 0) > 0, r["flag"] != "pick", -(r["rating"] or 0), -(r["score"] or 0), r["id"]))
    return [{"photo_id": r["id"], "studied": seen.get(r["id"], 0), "picked": r["flag"] == "pick", "caption": r["caption"] or ""}
            for r in rows[:limit]]  # fmt: skip


def _valid(ctx: Ctx, photo_ids: list[int]) -> list[int]:
    want = list(dict.fromkeys(int(i) for i in photo_ids))[:MAX_PHOTOS]
    have = {r["id"] for r in ctx.db.all(f"SELECT id FROM photos WHERE error IS NULL AND id IN ({','.join('?' * len(want))})", tuple(want))} if want else set()
    return [i for i in want if i in have]


def _panel(ctx: Ctx) -> list[dict]:
    """The teachers as set in Settings, each with a letter the other models know it by."""
    return [{**sp, "i": i, "label": "評審" + NAMES[i], "name": cloud.describe(sp), "ready": cloud.ready(ctx.settings, sp), "lead": False,
             "error": None, "tokens_in": 0, "tokens_out": 0, "seconds": 0.0, "calls": 0}
            for i, sp in enumerate(cloud.panel_specs(ctx.settings))]  # fmt: skip


def outgoing(ctx: Ctx, n: int = DEFAULT_PHOTOS, photo_ids: list[int] | None = None) -> dict:
    """What a seminar would send out and roughly what it costs, for the user to see first."""
    ids = _valid(ctx, photo_ids) if photo_ids else candidates(ctx, n)
    px = ctx.settings.cloud.image_px
    k = len(ids)
    teachers = _panel(ctx)
    m = len(teachers)
    first = k * (estimate_image_tokens(px) + 60) + 400 + k * 330
    second = estimate_image_tokens(4 * 384) + k * (m + 1) * 260 + 600 + k * 420
    for t in teachers:
        t["est_tokens"] = (first + second + (2 * GEMINI_CLI_OVERHEAD if (t["provider"], t["access"]) == ("gemini", "cli") else 0)) if k else 0
    lead = next((t for t in teachers if t["ready"]), None)  # the first one that can be reached writes the advice
    if lead and k:
        lead["est_tokens"] += k * 900 + 3000
        lead["lead"] = True
    seen = studied(ctx)
    picks = [r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE flag='pick' AND error IS NULL")]
    return {"photo_ids": ids, "studied": {str(i): seen.get(i, 0) for i in ids}, "fresh": sum(1 for i in ids if not seen.get(i)),
            "picks": len(picks), "picks_fresh": sum(1 for i in picks if not seen.get(i)), "chosen": bool(photo_ids),
            "teachers": teachers, "image_px": px, "est_tokens": sum(t["est_tokens"] for t in teachers if t["ready"])}  # fmt: skip


# ----------------------------------------------------------------- the rounds


def _sheet(ctx: Ctx, ids: list[int]) -> bytes:
    tiles = []
    for pid in ids:
        with Image.open(ctx.look_thumb(pid)) as im:
            tiles.append(im.convert("RGB"))
    return imaging.jpeg_bytes(editing.contact_sheet(tiles, list(range(1, len(ids) + 1))), 85)


def _ask_all(ctx: Ctx, teachers: list[dict], purpose: str, make, photos: int | None = None, cid: int | None = None) -> dict[int, dict]:
    """The same step for every teacher still in the panel, all at once. One that fails leaves the panel."""
    live = [t for t in teachers if not t["error"]]

    def one(t):
        try:
            return t["prov"].generate(**make(t))
        except Exception as e:  # whatever a vendor's client raises, it only costs the panel this one teacher
            return e

    with ThreadPoolExecutor(max_workers=max(len(live), 1)) as pool:
        results = list(pool.map(one, live))
    out = {}
    for t, res in zip(live, results):
        if isinstance(res, Exception):
            t["error"] = str(res)[:300] or type(res).__name__
            continue
        contest.log_call(ctx, res, t["provider"], purpose, cid, photos=photos)
        t["tokens_in"] += res.input_tokens
        t["tokens_out"] += res.output_tokens
        t["seconds"] = round(t["seconds"] + res.seconds, 1)
        t["calls"] += 1
        t["served"] = res.model
        out[t["i"]] = res.data
    return out


def _live(teachers: list[dict]) -> list[dict]:
    live = [t for t in teachers if not t["error"]]
    if not live:
        raise CloudError("沒有任何一個外部模型完成評價：" + "；".join(f"{t['name']}：{t['error']}" for t in teachers))
    return live


def _local_round(ctx: Ctx, vlm, ids: list[int], system, px: int, step) -> list[dict | None] | None:
    """The on-device model alone on every photo; None in place of one it could not answer.

    The whole result is None when the user cancelled part-way.
    """
    out: list[dict | None] = []
    for pid in ids:
        if not step():
            return None
        try:
            d = vlm.chat_json(system(pid) + "\n只輸出 JSON。", "請評價這張照片：\n" + ASK, [ctx.look_bytes(pid, px)], _item(), max_tokens=700)
            out.append(_clean(d))
        except local_vlm.LocalModelError:
            if not any(out) and len(out) >= 2:
                raise  # nothing has worked so far: the model is not there, and saying so beats a seminar with no photos
            out.append(None)
    return out


def run(ctx: Ctx, photo_ids: list[int] | None = None, n: int = DEFAULT_PHOTOS, progress=lambda done, total, msg: None,
        cancelled=lambda: False) -> dict:  # fmt: skip
    """One whole seminar. Returns a summary; the full record is stored."""
    ids = _valid(ctx, photo_ids) if photo_ids else candidates(ctx, n)
    if len(ids) < 2:
        raise ValueError("至少要兩張照片。請先在圖庫挑選幾張（在照片上按 P）。")
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    teachers = _panel(ctx)
    for t in teachers:
        try:
            t["prov"] = cloud.build(ctx.settings, t)
        except Exception as e:  # no key, no tool: the seminar goes on with the others
            t["error"] = str(e)[:300]
    _live(teachers)
    before = knowledge(ctx)
    # The on-device model works with what it has learned so far: for each photo, the rules that fit that photo.
    systems = {pid: CRITIC + guide(ctx, pid) for pid in ids}
    px_local, px_cloud = ctx.settings.local.image_px, ctx.settings.cloud.image_px
    total = len(ids) * 3 + 4
    done = 0

    def step(msg: str, by: int = 1):
        nonlocal done
        if cancelled():
            return False
        progress(done, total, msg)
        done += by
        return True

    rec: dict = {pid: {"t": {}} for pid in ids}

    # round 1: each on its own
    first = _local_round(ctx, vlm, ids, systems.get, px_local, lambda: step("第一輪：地端模型獨自評價"))
    if first is None:
        return {"cancelled": True}
    for pid, e in zip(ids, first):
        rec[pid]["local1"] = e
    ids = [pid for pid in ids if rec[pid]["local1"]]  # one it could not answer is left out before anything is sent
    if len(ids) < 2:
        raise local_vlm.LocalModelError("地端模型沒有評完這些照片，請確認它正常運作後再試一次。")
    if not step(f"第一輪：{len(_live(teachers))} 位外部評審各自評價"):
        return {"cancelled": True}
    parts: list = [f"請評價下面 {len(ids)} 張照片，每張分開評。id 是照片編號。\n" + ASK]
    for pid in ids:
        parts += [f"照片編號 {pid}：", Img(ctx.look_bytes(pid, px_cloud))]
    # Thinking is paid for out of the same allowance as the answer, and a high effort level thinks a lot.
    room = 6000 + 1200 * len(ids)
    got = _ask_all(ctx, teachers, "seminar_r1", lambda t: {"system": CRITIC, "parts": parts, "schema": _many(), "max_tokens": room})
    for t in _live(teachers):
        mine = {it.get("id"): _clean(it) for it in got[t["i"]].get("reviews") or [] if isinstance(it, dict) and it.get("id") in rec}
        if len(mine) < max(2, (len(ids) + 1) // 2):
            t["error"] = "沒有評完這些照片"
            continue
        for pid, e in mine.items():
            rec[pid]["t"][str(t["i"])] = {"r1": e}
    live = _live(teachers)
    ids = [pid for pid in ids if all(str(t["i"]) in rec[pid]["t"] for t in live)]  # a photo a teacher skipped cannot be discussed
    if len(ids) < 2:
        raise CloudError("外部模型沒有評完這些照片，請再試一次。")

    # round 2: each has read the others
    for pid in ids:
        if not step("第二輪：地端模型讀過評審的評價後再評"):
            return {"cancelled": True}
        said = "\n".join(f"{t['label']}：{_say(rec[pid]['t'][str(t['i'])]['r1'])}" for t in live)
        several = "評審之間意見不同的地方，請自己看照片判斷誰說得對。" if len(live) > 1 else ""
        user = (
            f"這是你剛才對這張照片的評價：\n{_say(rec[pid]['local1'])}\n\n{len(live)} 位資深評審對同一張照片的評價：\n{said}\n\n"
            f"請再看一次照片，重新評價。不要因為對方資深就照抄：你同意的地方就修正，不同意的地方請保留，並說明理由。{several}\n" + ASK
            + "\n- stance：你對評審意見的整體態度\n- changed：你改了什麼、為什麼；沒有改就說明為什麼維持原判，一兩句話"
        )
        try:
            d = vlm.chat_json(systems[pid] + "\n只輸出 JSON。", user, [ctx.look_bytes(pid, px_local)], _item(SECOND), max_tokens=900)
            rec[pid]["local2"] = _clean(d, True)
        except local_vlm.LocalModelError:  # one bad answer should not waste what the teachers have already done
            rec[pid]["local2"] = {**rec[pid]["local1"], "stance": "部分同意", "changed": "（這一輪地端模型沒有回應，沿用第一輪的評價）"}
    if not step("第二輪：外部評審讀過彼此和地端的評價後再評"):
        return {"cancelled": True}
    sheet = Img(_sheet(ctx, ids))

    def second(t):
        others = [o for o in live if o is not t]
        blocks = "\n\n".join(
            f"照片編號 {pid}（總表上的 {i + 1} 號）\n你的第一輪：{_say(rec[pid]['t'][str(t['i'])]['r1'])}\n小模型的第一輪：{_say(rec[pid]['local1'])}"
            + "".join(f"\n{o['label']}的第一輪：{_say(rec[pid]['t'][str(o['i'])]['r1'])}" for o in others)
            for i, pid in enumerate(ids))  # fmt: skip
        also = f"，以及另外 {len(others)} 位評審的評價" if others else ""
        peers = "其他評審說得有道理的地方也請採納，你不同意的請保留。" if others else ""
        return {"system": CRITIC, "schema": _many(SECOND), "max_tokens": room, "parts": [
            f"下面是你第一輪的評價、一個在使用者電腦上執行的小型視覺模型對同樣照片的評價{also}。"
            f"請對照縮圖總表再看一次，重新評價每一張。小模型有時會看到你漏掉的東西：它說得對的請採納，它看錯的請保留你的判斷。{peers}\n" + ASK
            + "\n- stance：你對小模型評價的整體態度\n- changed：你改了什麼、為什麼；沒有改就說小模型錯在哪裡，一兩句話\n- id 是照片編號",
            "縮圖總表：", sheet, blocks]}  # fmt: skip

    got = _ask_all(ctx, teachers, "seminar_r2", second, photos=len(ids))
    for t in _live(teachers):
        mine = {it.get("id"): _clean(it, True) for it in got[t["i"]].get("reviews") or [] if isinstance(it, dict) and it.get("id") in rec}
        for pid in ids:
            slot = rec[pid]["t"][str(t["i"])]
            slot["r2"] = mine.get(pid) or {**slot["r1"], "stance": "部分同意", "changed": ""}
    live = _live(teachers)  # a teacher who dropped out in round 2 is left out of every figure below

    def of(t, rnd):
        return [rec[p]["t"][str(t["i"])][rnd] for p in ids]

    local1, local2 = [rec[p]["local1"] for p in ids], [rec[p]["local2"] for p in ids]
    panel1 = [_mean([rec[p]["t"][str(t["i"])]["r1"] for t in live]) for p in ids]
    panel2 = [_mean([rec[p]["t"][str(t["i"])]["r2"] for t in live]) for p in ids]
    r1, r2 = agreement(zip(local1, panel1)), agreement(zip(local2, panel2))
    for t in live:
        mine1, mine2 = of(t, "r1"), of(t, "r2")
        others = [o for o in live if o is not t]
        t.update(_habits(mine1))
        t["moved"] = round(sum(abs(a["scores"][k] - b["scores"][k]) for a, b in zip(mine1, mine2) for k, _ in DIMS) / (len(ids) * len(DIMS)), 2)
        t["peers"] = agreement(zip(mine1, [_mean([rec[p]["t"][str(o["i"])]["r1"] for o in others]) for p in ids])) if others else None
        t["local"] = agreement(zip(local1, mine1))

    # advice: the lead teacher has now read the on-device model's second round, and nothing else new
    if not step("寫給地端模型的建議"):
        return {"cancelled": True}
    lean = "、".join(f"{zh} {r1['bias'][k]:+.1f}" for k, zh in DIMS if abs(r1["bias"][k]) >= 0.5) or "沒有明顯偏高或偏低的面向"
    who = f"你和另外 {len(live) - 1} 位評審" if len(live) > 1 else "你"
    advice = lead = None
    for t in list(live):
        ref = "評審團的平均" if len(live) > 1 else "你"
        record = "\n\n".join(
            f"照片 {i + 1}\n你的第一輪：{_say(rec[p]['t'][str(t['i'])]['r1'])}\n它的第一輪：{_say(rec[p]['local1'])}\n"
            f"你的第二輪：{_say(rec[p]['t'][str(t['i'])]['r2'])}\n它的第二輪：{_say(rec[p]['local2'])}" for i, p in enumerate(ids))  # fmt: skip
        ask = {"system": "你是資深攝影評審，正在指導一位新進的評審。全部用繁體中文。", "schema": ADVICE_SCHEMA, "max_tokens": 12000, "parts": [
            f"{who}和一個在使用者電腦上執行的小型視覺模型，剛對同樣的 {len(ids)} 張照片各自評了兩輪，第二輪之前都看過其他人第一輪的評價。\n"
            f"第一輪它獨立評的時候，分數和{ref}相比：{lean}（正數代表它給得比較高）。它和{ref}對照片好壞排序的一致度是 {r1['rank']}（1 代表完全相同）。\n\n"
            f"{record}\n\n"
            "請寫一份給它的建議，目的是讓它之後獨自評價照片時更接近專業評審：\n"
            "- summary：它目前的水準，一兩句話\n- did_well：它做得好、應該保持的 1～2 件事\n"
            "- habits：它反覆出現的 2～4 個毛病。pattern 是毛病，evidence 指出是哪幾張照片，correction 是該怎麼改\n"
            + RULE_ASK +
            "- copying：第二輪它是經過思考才修正，還是只是照抄評審的分數？一句話"]}  # fmt: skip
        a = _ask_all(ctx, [t], "seminar_advice", lambda _t: ask).get(t["i"])
        if a is None:
            continue  # this one could not write it: the next teacher in the panel is asked
        advice = tidy_advice(a)
        if advice["rules"] or advice["habits"]:
            lead = t
            break
        t["error"], advice = "沒有寫出可用的建議", None
    if advice is None or lead is None:
        raise CloudError("外部模型沒有寫出可用的建議，請再試一次。")
    lead["lead"] = True

    # notebook: the on-device model reads the advice and adds to its notebook, in its own words
    if not step("地端模型讀建議並把學到的寫進筆記"):
        return {"cancelled": True}
    old = before["rules"]
    reflection, add, revise, by = reflect(vlm, "評審", advice, old)

    keep = ("i", "label", "name", "provider", "access", "model", "effort", "lead", "error", "tokens_in", "tokens_out", "seconds", "calls",
            "served", "mean", "spread", "lo", "hi", "moved", "peers", "local")  # fmt: skip
    tokens = sum(t["tokens_in"] + t["tokens_out"] for t in teachers)
    data = {
        "photos": {str(p): {**rec[p], "panel1": panel1[i]["scores"], "panel2": panel2[i]["scores"]} for i, p in enumerate(ids)},
        "teachers": [{k: t.get(k) for k in keep} for t in teachers],
        "local": {"model": vlm.model, **_habits(local1),
                  "moved": round(sum(abs(a["scores"][k] - b["scores"][k]) for a, b in zip(local1, local2) for k, _ in DIMS) / (len(ids) * len(DIMS)), 2)},
        "r1": r1, "r2": r2, "advice": advice, "reflection": reflection, "rules_before": old, "written_by": by,
        "knowledge_before": before["id"], "knowledge_after": None, "retest": None, "first_try": None, "adopted": True,
    }  # fmt: skip
    cur = ctx.db.run(
        "INSERT INTO seminars(created_at, photo_ids, data, provider, model, local_model, tokens) VALUES (?,?,?,?,?,?,?)",
        (time.time(), json.dumps(ids), json.dumps(data, ensure_ascii=False), lead["provider"], lead.get("served") or lead["model"], vlm.model, tokens),
    )
    sid = cur.lastrowid
    rules, added, revised = notebook.amend(old, add, revise, sid)
    source = "seminar" if by == "local" else "teacher"
    data["knowledge_after"] = save_knowledge(ctx, rules, reflection, source, sid)["id"]

    # retest: alone again on the same photos, now with the new notebook. It costs no tokens.
    was = agreement(zip(local1, panel2))

    def retest(label: str):
        try:
            third = _local_round(ctx, vlm, ids, lambda pid: CRITIC + guide(ctx, pid), px_local, lambda: step(label))
        except local_vlm.LocalModelError:
            return None
        if third is None or not all(third):  # with a photo missing the two figures would not compare like with like
            return None
        now = agreement(zip(third, panel2))
        return third, {"before": was, "after": now, "verdict": _verdict(was, now)}

    got = retest("複習：地端模型帶著新的筆記重評同一批照片")
    if got and got[1]["verdict"] == "worse" and added:
        # It went further from the panel. Before giving up on the session it gets one chance to put that right
        # itself, told plainly which way it went wrong: the usual cause is a sound rule applied to every photo.
        after = got[1]["after"]
        lean = "、".join(f"{zh}{'偏高' if after['bias'][k] > 0 else '偏低'} {abs(after['bias'][k]):.1f} 分" for k, zh in DIMS if abs(after["bias"][k]) >= 0.4)
        user = (
            f"你剛才在筆記裡加了下面幾條原則：\n{_numbered(added)}\n\n"
            f"帶著它們重新評同一批照片之後，你的分數和評審團相比：{lean or '沒有明顯偏高或偏低'}；"
            f"你和評審團對照片好壞排序的一致度從 {was['rank']} 變成 {after['rank']}（1 代表完全相同）。\n"
            "這代表這幾條原則讓你把分數整批推往一個方向了。請改寫它們：保留原本要你注意的東西，"
            "但只寫要看什麼、看到什麼算優點或缺點，並把條件寫清楚；完全不要提到分數，不寫給高分、給低分、扣分或幾分。"
            "不要矯枉過正到另一邊，分數照你平常的標準給。\n"
            "- rules：改寫後的每一條；no 是上面的編號，rule 是改寫後的一句話，60 個字以內"
        )
        try:
            d = vlm.chat_json("你是正在進修的攝影評審。只輸出 JSON，用繁體中文。", user, None, FIX_SCHEMA, max_tokens=1200)
            fixes = {x["no"]: str(x.get("rule", "")) for x in d.get("rules") or [] if isinstance(x, dict) and isinstance(x.get("no"), int)}
        except local_vlm.LocalModelError:
            fixes = {}
        by_id = {added[no - 1]["id"]: text for no, text in fixes.items() if 1 <= no <= len(added) and text.strip()}
        mended = notebook.clean([{**r, "text": by_id.get(r["id"], r["text"])} for r in rules])
        if [r["text"] for r in mended] != [r["text"] for r in rules]:
            data["first_try"] = {"retest": got[1], "added": added}
            rules, added = mended, [r for r in mended if r["id"] in {a["id"] for a in added}]
            data["knowledge_after"] = save_knowledge(ctx, rules, reflection, source, sid)["id"]
            total += len(ids)
            got = retest("複習：修正筆記之後再評一次") or got
    if got:
        data["retest"] = got[1]
        for p, e in zip(ids, got[0]):
            data["photos"][str(p)]["local3"] = e
        if got[1]["verdict"] == "worse":
            # What this session added is kept as a version but not put to use: a bad notebook would quietly
            # spoil every judgment after this, while a good one wrongly held back only waits for the user.
            restore(ctx, before["id"])
            data["adopted"] = False
    data.update(rules_after=rules, added=added, revised=revised)
    ctx.db.run("UPDATE seminars SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), sid))
    progress(total, total, "完成")
    return {"id": sid, "photos": len(ids), "tokens": tokens, "teachers": len(live), "dropped": len(teachers) - len(live),
            "rank_before": r1["rank"], "gap_before": r1["gap"], "rules": len(rules), "added": len(added), "revised": len(revised),
            "written_by": by, "verdict": (data["retest"] or {}).get("verdict"), "adopted": data["adopted"]}  # fmt: skip


def recheck(ctx: Ctx, vlm, step=lambda: True) -> dict | None:
    """A free check of the notebook as it is now, against the last seminar: its photos, and what the panel concluded.

    Used when the notebook changes for a reason other than a seminar. None when there is no seminar to check
    against, or the on-device model could not judge every photo.
    """
    r = ctx.db.one("SELECT id, photo_ids, data FROM seminars ORDER BY id DESC LIMIT 1")
    if r is None:
        return None
    d = json.loads(r["data"])
    ids = [p for p in json.loads(r["photo_ids"]) if str(p) in d["photos"] and ctx.db.one("SELECT id FROM photos WHERE id=? AND error IS NULL", (p,))]
    if len(ids) < 2:
        return None
    panel = [{"scores": d["photos"][str(p)]["panel2"]} for p in ids]
    # what it scored with the notebook that seminar left in use: after the retest, or before it if that session was held back
    kept = d.get("adopted", True)
    then = [(d["photos"][str(p)].get("local3") if kept else None) or d["photos"][str(p)]["local1"] for p in ids]
    try:
        again = _local_round(ctx, vlm, ids, lambda pid: CRITIC + guide(ctx, pid), ctx.settings.local.image_px, step)
    except (local_vlm.LocalModelError, OSError):
        return None
    if again is None or not all(again):
        return None
    was, now = agreement(zip(then, panel)), agreement(zip(again, panel))
    return {"seminar_id": r["id"], "photos": len(ids), "before": was, "after": now, "verdict": _verdict(was, now)}


# --------------------------------------------------------------------- state


def get(ctx: Ctx, sid: int) -> dict:
    r = ctx.db.one("SELECT * FROM seminars WHERE id=?", (sid,))
    if r is None:
        raise KeyError(sid)
    return {"id": r["id"], "created_at": r["created_at"], "photo_ids": json.loads(r["photo_ids"]), "provider": r["provider"], "model": r["model"],
            "local_model": r["local_model"], "tokens": r["tokens"], "dims": DIMS, **json.loads(r["data"])}  # fmt: skip


def overview(ctx: Ctx) -> dict:
    sessions = []
    for r in ctx.db.all("SELECT id, created_at, photo_ids, data, local_model, tokens FROM seminars ORDER BY id"):
        d = json.loads(r["data"])
        sessions.append({"id": r["id"], "created_at": r["created_at"], "photos": len(json.loads(r["photo_ids"])),
                         "teachers": [t["name"] for t in d["teachers"] if not t["error"]], "local_model": r["local_model"], "tokens": r["tokens"],
                         "r1": d["r1"], "r2": d["r2"], "retest": d.get("retest"), "adopted": d.get("adopted", True),
                         "had_rules": len(d.get("rules_before") or [])})  # fmt: skip
    return {
        "knowledge": knowledge(ctx),
        "versions": versions(ctx),
        "sessions": sessions,
        "picks": ctx.db.val("SELECT COUNT(*) FROM photos WHERE flag='pick' AND error IS NULL"),
        "dims": DIMS,
        "in_prompt": [r["id"] for r in notebook.general(knowledge(ctx)["rules"])],  # the general rules every prompt carries
        "general_in_prompt": notebook.GENERAL_IN_PROMPT,
        "specific_in_prompt": notebook.SPECIFIC_IN_PROMPT,
        "rule_len": notebook.RULE_LEN,
        "max_photos": MAX_PHOTOS,
    }
