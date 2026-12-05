"""What the on-device model has learned, kept as a library of rules that grows.

A seminar adds a few rules and may reword particular ones; it never rewrites
the lot, so one bad session cannot erase the ones before it. Every change is a
new version, and any version can be put back in use.

A small model cannot hold a long list in mind, so the library is not what goes
into a prompt. Each rule says which photos it is for, as a phrase the image
embeddings can be matched against. For a given photo the prompt gets the
general rules (a handful) plus the few specific ones that fit that photo.

There is one library per `kind`: "judge" for critiquing photos, "retouch" for
editing them.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

import numpy as np

from .context import Ctx

RULE_LEN = 160  # room for the sentence a model was asked to keep to 60 characters, so one that runs over is not cut mid-word
WHEN_LEN = 40
MAX_LIBRARY = 80  # far more than any prompt will carry; beyond it the oldest unpinned rules make room
GENERAL_IN_PROMPT = 10
SPECIFIC_IN_PROMPT = 5
EVERY = ("所有照片", "全部照片", "所有", "全部", "任何照片", "all", "all photos", "any")
INTRO = {
    "judge": "你和資深評審一起看過照片之後，自己整理出的評審原則，看照片時請照著做：",
    "retouch": "你和資深修圖師一起修過照片之後，自己整理出的後製原則，決定怎麼修的時候請照著做：",
}


def _text(x, n: int) -> str:
    """One line of plain text. Small models sometimes leak a piece of the JSON they were writing into the sentence."""
    t = " ".join(str(x or "").split())
    t = re.sub(r'^\W*(?:rule|text)\W*[:：]\W*', "", t).strip("\"'“”「」 ") if re.match(r'^\W*(?:rule|text)\W*[:：]', t) else t
    return t.lstrip("-・•0123456789.、 ").strip()[:n]


def clean(rules) -> list[dict]:
    """Rules as they are stored: tidy text, no duplicates, each with an id. Plain strings are general rules."""
    out: list[dict] = []
    seen: set[str] = set()
    used = {int(x["id"]) for x in rules or [] if isinstance(x, dict) and isinstance(x.get("id"), int)}
    nxt = max(used, default=0) + 1
    for x in rules or []:
        d = x if isinstance(x, dict) else {"text": x}
        text = _text(d.get("text") or d.get("rule"), RULE_LEN)
        if not text or text in seen:
            continue
        seen.add(text)
        when = _text(d.get("when"), WHEN_LEN)
        when_en = " ".join(str(d.get("when_en") or "").split())[:160]
        if when.lower() in EVERY or not when_en:  # for every photo, or with nothing to match photos against: a general rule
            when, when_en = ("" if when.lower() in EVERY else when), ""
        rid = d.get("id") if isinstance(d.get("id"), int) and d["id"] not in {r["id"] for r in out} else None
        if rid is None:
            rid, nxt = nxt, nxt + 1
        out.append({"id": rid, "text": text, "when": when, "when_en": when_en, "from": d.get("from"),
                    "at": float(d.get("at") or time.time()), "pin": bool(d.get("pin"))})  # fmt: skip
    if len(out) > MAX_LIBRARY:
        keep = sorted(out, key=lambda r: (not r["pin"], -r["at"], -r["id"]))[:MAX_LIBRARY]
        out = [r for r in out if r in keep]
    return out


def _row(r) -> dict:
    return {"id": r["id"], "rules": clean(json.loads(r["rules"])), "reflection": r["reflection"] or "", "source": r["source"],
            "created_at": r["created_at"], "seminar_id": r["seminar_id"], "active": bool(r["active"]), "model": r["model"]}  # fmt: skip


def current(ctx: Ctx, kind: str = "judge") -> dict:
    """The version in use: {id, rules, reflection, source, created_at, seminar_id}. Empty before the first one."""
    r = ctx.db.one("SELECT * FROM knowledge WHERE active=1 AND kind=? ORDER BY id DESC LIMIT 1", (kind,))
    if r is None:
        return {"id": None, "rules": [], "reflection": "", "source": None, "created_at": None, "seminar_id": None, "active": True, "model": None}
    return _row(r)


def in_use(ctx: Ctx) -> str:
    """The on-device model the notebooks are being written for: the one that judges and retouches."""
    return ctx.settings.local.judge_model or ctx.settings.local.model


def save(ctx: Ctx, rules, reflection: str = "", source: str = "user", seminar_id: int | None = None, kind: str = "judge",
         model: str | None = None) -> dict:  # fmt: skip
    """A new version, put in use. It remembers which on-device model was in use, the one its lessons came from."""
    with ctx.db.tx() as c:
        c.execute("UPDATE knowledge SET active=0 WHERE kind=?", (kind,))
        c.execute("INSERT INTO knowledge(created_at, seminar_id, rules, reflection, source, active, kind, model) VALUES (?,?,?,?,?,1,?,?)",
                  (time.time(), seminar_id, json.dumps(clean(rules), ensure_ascii=False), reflection.strip()[:600], source, kind,
                   model or in_use(ctx)))  # fmt: skip
    return current(ctx, kind)


def for_model(ctx: Ctx, kind: str, model: str) -> dict | None:
    """The newest version written while this model was in use, if there is one."""
    r = ctx.db.one("SELECT * FROM knowledge WHERE kind=? AND model=? ORDER BY id DESC LIMIT 1", (kind, model))
    return _row(r) if r else None


def versions(ctx: Ctx, kind: str = "judge") -> list[dict]:
    return [_row(r) for r in ctx.db.all("SELECT * FROM knowledge WHERE kind=? ORDER BY id DESC LIMIT 40", (kind,))]


def activate(ctx: Ctx, kid: int | None, kind: str = "judge") -> dict:
    """Puts an earlier version back in use. None means the time before there was any notebook."""
    if kid is not None and ctx.db.one("SELECT id FROM knowledge WHERE id=? AND kind=?", (kid, kind)) is None:
        raise KeyError(kid)
    ctx.db.run("UPDATE knowledge SET active = (id IS ?) WHERE kind=?", (kid, kind))
    return current(ctx, kind)


def amend(rules: list[dict], add: list[dict], revise: list[dict], seminar_id: int | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """The library after a session: (rules, the ones added, [{id, before, after}] for the ones reworded).

    `revise` names rules by their position in `rules`, counting from 1, as the model was shown them.
    """
    out = [dict(r) for r in clean(rules)]
    changed = []
    for x in revise or []:
        try:
            i = int(x.get("no")) - 1
        except (TypeError, ValueError, AttributeError):
            continue
        text = _text(x.get("rule") or x.get("text"), RULE_LEN)
        if 0 <= i < len(out) and text and text != out[i]["text"] and all(text != r["text"] for r in out):
            changed.append({"id": out[i]["id"], "before": out[i]["text"], "after": text})
            out[i] = {**out[i], "text": text, "at": time.time()}
    have = {r["text"] for r in out}
    fresh = [{**x, "from": seminar_id, "at": time.time(), "id": None} for x in add or [] if isinstance(x, dict)]
    new = clean(out + [x for x in fresh if _text(x.get("text") or x.get("rule"), RULE_LEN) not in have])
    ids = {r["id"] for r in out}
    return new, [r for r in new if r["id"] not in ids], changed


# ------------------------------------------------------------ what a prompt gets


def _fit(ctx: Ctx, phrases: list[str]) -> tuple[list[int], np.ndarray, np.ndarray] | None:
    """How well each photo in the library fits each phrase, 0-100, with the score a photo needs to count as fitting."""
    from . import contest

    emb, ids, vecs = ctx.vectors()
    if not phrases or vecs is None or not len(vecs):
        return None
    cache = ctx.__dict__.setdefault("_rule_fit", {})
    key = (ctx.version, emb.name, tuple(phrases))
    if key not in cache:
        cols = []
        for ph in phrases:
            got = contest.theme_scores(ctx, {"probes": [{"en": ph}]}, vecs)
            cols.append(got[0] if got is not None else np.zeros(len(vecs), dtype=np.float32))
        score = np.stack(cols, axis=1)
        cut = np.maximum(np.percentile(score, 60, axis=0), 35.0)  # the same bar the exhibition themes use
        cache.clear()
        cache[key] = (list(ids), score, cut)
    return cache[key]


def general(rules: list[dict]) -> list[dict]:
    """The rules for every photo that fit in a prompt: pinned ones, then the most recent."""
    g = [r for r in rules if not r["when_en"]]
    return sorted(g, key=lambda r: (not r["pin"], -r["at"], -r["id"]))[:GENERAL_IN_PROMPT]


def for_photo(ctx: Ctx, rules: list[dict], pid: int | None) -> list[dict]:
    """The rules to put in front of the model for this photo: the general ones, and the specific ones that fit it."""
    out = general(rules)
    specific = [r for r in rules if r["when_en"]]
    if pid is None or not specific:
        return out
    try:
        got = _fit(ctx, [r["when_en"] for r in specific])
    except Exception:  # no embedding model to hand: the general rules still apply
        got = None
    if got is None or pid not in got[0]:
        return out
    row = got[1][got[0].index(pid)]
    hits = sorted(((float(row[i]), r) for i, r in enumerate(specific) if row[i] >= got[2][i]), key=lambda x: -x[0])
    return out + [r for _, r in hits[:SPECIFIC_IN_PROMPT]]


def lines(rules: list[dict]) -> str:
    return "\n".join(f"- （{r['when']}）{r['text']}" if r["when_en"] and r["when"] else f"- {r['text']}" for r in rules)


def mark(guide_text: str) -> str:
    """A short fingerprint of the rules a photo was looked at with. Empty when there were none."""
    return hashlib.sha1(guide_text.encode()).hexdigest()[:12] if guide_text else ""


def guide(ctx: Ctx, pid: int | None = None, kind: str = "judge", rules: list[dict] | None = None) -> str:
    """The notebook as a block for a system prompt, chosen for this photo. Empty until there is something in it."""
    chosen = for_photo(ctx, current(ctx, kind)["rules"] if rules is None else rules, pid)
    return f"\n\n{INTRO[kind]}\n{lines(chosen)}" if chosen else ""
