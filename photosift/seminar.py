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

The notebook is the long-term part. It is bounded and versioned, and it is put
in front of the on-device model whenever it judges a photo afterwards. Whether
it helps is measured twice: the retest straight away, and, on photos it has
never discussed, the first round of the next seminar.
"""

from __future__ import annotations

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

from . import cloud, contest, editing, imaging, local_vlm
from .cloud import CloudError, Img, estimate_image_tokens
from .context import Ctx

DIMS = [("composition", "構圖"), ("lighting", "光線"), ("color", "色彩"), ("subject", "主體"), ("story", "意境與故事"), ("overall", "整體")]
STANCES = ["同意", "部分同意", "不同意"]
MAX_RULES, RULE_LEN = 10, 90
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
    """The on-device model's current principles: {id, rules, reflection, source, created_at}."""
    r = ctx.db.one("SELECT * FROM knowledge WHERE active=1 ORDER BY id DESC LIMIT 1")
    if r is None:
        return {"id": None, "rules": [], "reflection": "", "source": None, "created_at": None, "seminar_id": None}
    return {"id": r["id"], "rules": json.loads(r["rules"]), "reflection": r["reflection"] or "", "source": r["source"],
            "created_at": r["created_at"], "seminar_id": r["seminar_id"]}  # fmt: skip


def clean_rules(rules) -> list[str]:
    """Short, distinct, and few: a small model follows ten clear lines and ignores a page."""
    out: list[str] = []
    for x in rules or []:
        t = " ".join(str(x or "").split()).lstrip("-・•0123456789.、 ").strip()[:RULE_LEN]
        if t and t not in out:
            out.append(t)
    return out[:MAX_RULES]


def save_knowledge(ctx: Ctx, rules: list[str], reflection: str = "", source: str = "user", seminar_id: int | None = None) -> dict:
    with ctx.db.tx() as c:
        c.execute("UPDATE knowledge SET active=0")
        c.execute("INSERT INTO knowledge(created_at, seminar_id, rules, reflection, source, active) VALUES (?,?,?,?,?,1)",
                  (time.time(), seminar_id, json.dumps(clean_rules(rules), ensure_ascii=False), reflection.strip()[:600], source))  # fmt: skip
    return knowledge(ctx)


def versions(ctx: Ctx) -> list[dict]:
    return [{"id": r["id"], "created_at": r["created_at"], "source": r["source"], "seminar_id": r["seminar_id"], "active": bool(r["active"]),
             "rules": json.loads(r["rules"]), "reflection": r["reflection"] or ""}
            for r in ctx.db.all("SELECT * FROM knowledge ORDER BY id DESC LIMIT 30")]  # fmt: skip


def restore(ctx: Ctx, kid: int | None) -> dict:
    """Makes an earlier version the one in use. None means the time before there was any notebook."""
    if kid is not None and ctx.db.one("SELECT id FROM knowledge WHERE id=?", (kid,)) is None:
        raise KeyError(kid)
    ctx.db.run("UPDATE knowledge SET active = (id IS ?)", (kid,))
    return knowledge(ctx)


def guide(ctx: Ctx) -> str:
    """The notebook as a block for a system prompt. Empty until there is something in it."""
    rules = knowledge(ctx)["rules"]
    if not rules:
        return ""
    return "\n\n你和資深評審一起看過照片之後，自己整理出的評審原則，看照片時請照著做：\n" + "\n".join(f"- {r}" for r in rules)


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
        "rules": {"type": "array", "items": {"type": "string"}},
        "copying": {"type": "string"},
    },
    "required": ["summary", "did_well", "habits", "rules", "copying"],
    "additionalProperties": False,
}  # fmt: skip
REFLECT_SCHEMA = {
    "type": "object",
    "properties": {"reflection": {"type": "string"}, "rules": {"type": "array", "items": {"type": "string"}}},
    "required": ["reflection", "rules"],
    "additionalProperties": False,
}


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


def _verdict(before: dict, after: dict) -> str:
    """Did the on-device model move toward the panel: 'better', 'worse' or 'same'. Small moves are noise."""
    if before["gap"] is None or after["gap"] is None:
        return "same"
    closer = before["gap"] - after["gap"]
    ranks = (after["rank"] or 0) - (before["rank"] or 0) if before["rank"] is not None and after["rank"] is not None else 0.0
    if (closer >= 0.15 and ranks >= -0.05) or (ranks >= 0.1 and closer >= -0.05):
        return "better"
    if (closer <= -0.15 and ranks <= 0.05) or (ranks <= -0.1 and closer <= 0.05):
        return "worse"
    return "same"


# -------------------------------------------------------------------- photos


def candidates(ctx: Ctx, n: int = DEFAULT_PHOTOS) -> list[int]:
    """The user's picks, ones not yet discussed first, one frame per burst."""
    used = set()
    for r in ctx.db.all("SELECT photo_ids FROM seminars"):
        used.update(json.loads(r["photo_ids"]))
    rows = ctx.db.all("SELECT id, group_id, rating, taken_ts FROM photos WHERE flag='pick' AND error IS NULL")
    rows.sort(key=lambda r: (r["id"] in used, -(r["rating"] or 0), -(r["taken_ts"] or 0)))
    out, groups = [], set()
    for r in rows:
        if r["group_id"] is not None and r["group_id"] in groups:
            continue
        groups.add(r["group_id"])
        out.append(r["id"])
        if len(out) >= max(1, min(n, MAX_PHOTOS)):
            break
    return out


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
    return {"photo_ids": ids, "picks": ctx.db.val("SELECT COUNT(*) FROM photos WHERE flag='pick' AND error IS NULL"),
            "teachers": teachers, "image_px": px, "est_tokens": sum(t["est_tokens"] for t in teachers if t["ready"])}  # fmt: skip


# ----------------------------------------------------------------- the rounds


def _sheet(ctx: Ctx, ids: list[int]) -> bytes:
    tiles = []
    for pid in ids:
        with Image.open(ctx.thumb_path(pid)) as im:
            tiles.append(im.convert("RGB"))
    return imaging.jpeg_bytes(editing.contact_sheet(tiles, list(range(1, len(ids) + 1))), 85)


def _ask_all(ctx: Ctx, teachers: list[dict], purpose: str, make, photos: int | None = None) -> dict[int, dict]:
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
        contest.log_call(ctx, res, t["provider"], purpose, None, photos=photos)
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


def _local_round(ctx: Ctx, vlm, ids: list[int], system: str, px: int, step) -> list[dict | None] | None:
    """The on-device model alone on every photo; None in place of one it could not answer.

    The whole result is None when the user cancelled part-way.
    """
    out: list[dict | None] = []
    for pid in ids:
        if not step():
            return None
        try:
            d = vlm.chat_json(system + "\n只輸出 JSON。", "請評價這張照片：\n" + ASK, [ctx.preview_bytes(pid, px)], _item(), max_tokens=700)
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
    system = CRITIC + guide(ctx)  # the on-device model works with what it has learned so far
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
    first = _local_round(ctx, vlm, ids, system, px_local, lambda: step("第一輪：地端模型獨自評價"))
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
        parts += [f"照片編號 {pid}：", Img(ctx.preview_bytes(pid, px_cloud))]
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
            d = vlm.chat_json(system + "\n只輸出 JSON。", user, [ctx.preview_bytes(pid, px_local)], _item(SECOND), max_tokens=900)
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
            "- rules：3～6 條可以直接照著做的評審原則，每條一句話。要具體到能判斷有沒有做到，適用於一般照片，不要提到這次的特定照片；"
            "它之後是獨自看一張照片，所以只寫看照片和給分時要做的事，不要寫和其他評審討論的事。"
            "寫「看什麼、怎麼判斷」，不要寫「一律不超過幾分」這種硬性上限：小模型會套用得太過頭，把還不錯的照片也壓低\n"
            "- copying：第二輪它是經過思考才修正，還是只是照抄評審的分數？一句話"]}  # fmt: skip
        a = _ask_all(ctx, [t], "seminar_advice", lambda _t: ask).get(t["i"])
        if a is None:
            continue  # this one could not write it: the next teacher in the panel is asked
        advice = {
            "summary": str(a.get("summary", "")).strip()[:400],
            "did_well": [str(x).strip()[:200] for x in (a.get("did_well") or [])[:3] if str(x).strip()],
            "habits": [{k: str(h.get(k, "")).strip()[:300] for k in ("pattern", "evidence", "correction")} for h in (a.get("habits") or [])[:4]
                       if isinstance(h, dict) and str(h.get("pattern", "")).strip()],
            "rules": clean_rules(a.get("rules"))[:6],
            "copying": str(a.get("copying", "")).strip()[:200],
        }  # fmt: skip
        if advice["rules"] or advice["habits"]:
            lead = t
            break
        t["error"], advice = "沒有寫出可用的建議", None
    if advice is None or lead is None:
        raise CloudError("外部模型沒有寫出可用的建議，請再試一次。")
    lead["lead"] = True

    # notebook: the on-device model reads the advice and rewrites its own principles
    if not step("地端模型讀建議並更新自己的評審原則"):
        return {"cancelled": True}
    old = before["rules"]
    said = (f"整體：{advice['summary']}\n" + "".join(f"做得好：{x}\n" for x in advice["did_well"])
            + "".join(f"毛病：{h['pattern']}（{h['evidence']}）→ {h['correction']}\n" for h in advice["habits"])
            + "建議的原則：\n" + "\n".join(f"- {r}" for r in advice["rules"]))  # fmt: skip
    user = (
        f"資深評審看完你這次的評價後，給了下面的建議：\n{said}\n\n"
        "你目前的評審原則：\n" + ("\n".join(f"- {r}" for r in old) if old else "（還沒有）")
        + "\n\n請讀完建議、想一想，然後更新你的評審原則：\n"
        "- reflection：這次你學到最重要的一件事，用你自己的話，一兩句\n"
        f"- rules：更新後的完整清單，最多 {MAX_RULES} 條，每條一句話。把新學到的併進去，和舊的重複的合併，已經不需要的刪掉。"
        "每一條都要具體到可以照著做，不要寫空泛的口號。這份清單是給你之後獨自看一張照片時用的："
        "只寫看照片和給分時要做的事，不要寫和評審討論、第二輪這類只有這次才有的事。"
        "寫「看什麼、怎麼判斷」；不要把建議改寫成「一律不超過幾分」這種硬性上限，那會讓你把還不錯的照片也打得太低"
    )
    reflection, rules, by = "", [], "local"
    try:
        d = vlm.chat_json("你是正在進修的攝影評審。只輸出 JSON，用繁體中文。", user, None, REFLECT_SCHEMA, max_tokens=1200)
        reflection, rules = str(d.get("reflection", "")).strip()[:600], clean_rules(d.get("rules"))
    except local_vlm.LocalModelError:
        pass
    if not rules:  # it wrote nothing usable: the advice is kept as given rather than lost
        rules, by = clean_rules([*advice["rules"], *old]), "teacher"

    keep = ("i", "label", "name", "provider", "access", "model", "effort", "lead", "error", "tokens_in", "tokens_out", "seconds", "calls",
            "served", "mean", "spread", "lo", "hi", "moved", "peers", "local")  # fmt: skip
    tokens = sum(t["tokens_in"] + t["tokens_out"] for t in teachers)
    data = {
        "photos": {str(p): {**rec[p], "panel1": panel1[i]["scores"], "panel2": panel2[i]["scores"]} for i, p in enumerate(ids)},
        "teachers": [{k: t.get(k) for k in keep} for t in teachers],
        "local": {"model": vlm.model, **_habits(local1),
                  "moved": round(sum(abs(a["scores"][k] - b["scores"][k]) for a, b in zip(local1, local2) for k, _ in DIMS) / (len(ids) * len(DIMS)), 2)},
        "r1": r1, "r2": r2, "advice": advice, "reflection": reflection, "rules_before": old, "rules_after": rules, "written_by": by,
        "knowledge_before": before["id"], "knowledge_after": None, "retest": None, "adopted": True,
    }  # fmt: skip
    cur = ctx.db.run(
        "INSERT INTO seminars(created_at, photo_ids, data, provider, model, local_model, tokens) VALUES (?,?,?,?,?,?,?)",
        (time.time(), json.dumps(ids), json.dumps(data, ensure_ascii=False), lead["provider"], lead.get("served") or lead["model"], vlm.model, tokens),
    )
    sid = cur.lastrowid
    data["knowledge_after"] = save_knowledge(ctx, rules, reflection, "seminar" if by == "local" else "teacher", sid)["id"]

    # retest: alone again on the same photos, now with the new notebook. It costs no tokens.
    try:
        third = _local_round(ctx, vlm, ids, CRITIC + guide(ctx), px_local, lambda: step("複習：地端模型帶著新的原則重評同一批照片"))
    except local_vlm.LocalModelError:
        third = None
    if third is not None and all(third):  # with a photo missing the two figures would not compare like with like
        was, now = agreement(zip(local1, panel2)), agreement(zip(third, panel2))
        data["retest"] = {"before": was, "after": now, "verdict": _verdict(was, now)}
        for p, e in zip(ids, third):
            data["photos"][str(p)]["local3"] = e
        if data["retest"]["verdict"] == "worse":
            # A notebook that moved it away from the panel is kept as a version but not put to use:
            # a bad one would quietly spoil every judgment after this, a good one wrongly held back only waits.
            restore(ctx, before["id"])
            data["adopted"] = False
    ctx.db.run("UPDATE seminars SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), sid))
    progress(total, total, "完成")
    return {"id": sid, "photos": len(ids), "tokens": tokens, "teachers": len(live), "dropped": len(teachers) - len(live),
            "rank_before": r1["rank"], "gap_before": r1["gap"], "rules": len(rules), "written_by": by,
            "verdict": (data["retest"] or {}).get("verdict"), "adopted": data["adopted"]}  # fmt: skip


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
        "max_rules": MAX_RULES,
        "rule_len": RULE_LEN,
        "max_photos": MAX_PHOTOS,
    }
