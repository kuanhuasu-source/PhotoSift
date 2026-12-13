"""Retouching many photos at once: the on-device model proposes, the user decides.

After a few retouching seminars the on-device model has a notebook of its own.
This puts it to work on the library: an edit proposed for each photo, with the
rules that apply to that photo in front of it, at no cost.

Proposing applies nothing. Each proposal waits, shown before and after, until
the user takes it or turns it down, one at a time or all together; one that was
taken can be taken back. A photo that already has an edit is never proposed
for, so nothing the user did is written over. Originals are never touched.

A proposal remembers which rules it was made with. When the notebook changes,
the photos whose proposals were not taken can be proposed for again.
"""

from __future__ import annotations

import json
import time

from . import editing, local_vlm, notebook, retouch
from .context import Ctx
from .jobs import Job

KIND = "retouch"
SOURCE = "local"  # the batch keeps its proposals where a single suggestion from the editor is kept
STATES = ("pending", "applied", "rejected", "none")  # none: the model looked and found nothing to change
DEFAULT, PAGE = 50, 60


def _stored(ctx: Ctx) -> dict[int, dict]:
    """What is kept for each photo that has anything: {photo: {recipe, proposal}}. A proposal is one this module made."""
    out = {}
    for r in ctx.db.all("SELECT photo_id, recipe, suggested FROM edits"):
        s = (json.loads(r["suggested"]) if r["suggested"] else {}).get(SOURCE) or {}
        out[r["photo_id"]] = {"recipe": json.loads(r["recipe"]) if r["recipe"] else {}, "proposal": s if s.get("batch") else None}
    return out


def queue(ctx: Ctx, scope: str = "picks", edges: bool = False, ids: list[int] | None = None) -> dict:
    """The photos a batch would work on, best first, and why the others are left out.

    `waiting`: no edit, and no proposal made with the rules that apply to the photo now.
    `edited`: has an edit already, the user's own or a proposal that was taken. Never proposed for.
    `done`: proposed for under these same rules, whatever became of the proposal.
    """
    rules = notebook.current(ctx, KIND)["rules"]
    where = "error IS NULL AND is_best=1 AND COALESCE(flag,'') != 'reject'" + (" AND flag='pick'" if scope == "picks" else "")
    if ids is not None:  # a set chosen elsewhere, such as the photos a gathering will share
        where = f"error IS NULL AND id IN ({','.join(str(int(i)) for i in ids) or 'NULL'})"
    rows = ctx.db.all(f"SELECT id FROM photos WHERE {where} ORDER BY (flag='pick') DESC, COALESCE(vlm_score, prefilter, 0) DESC, id")
    kept = _stored(ctx)
    out = {"order": [r["id"] for r in rows], "waiting": [], "edited": [], "done": [], "marks": {}, "rules": rules}
    for pid in out["order"]:
        have = kept.get(pid) or {"recipe": {}, "proposal": None}
        mark = out["marks"][pid] = notebook.mark(notebook.guide(ctx, pid, KIND, rules))
        p = have["proposal"]
        if have["recipe"]:
            out["edited"].append(pid)
        elif p and p.get("kb", "") == mark and (p.get("edges") or not edges):
            out["done"].append(pid)
        else:
            out["waiting"].append(pid)
    return out


def plan(ctx: Ctx, scope: str = "picks", edges: bool = False) -> dict:
    q = queue(ctx, scope, edges)
    return {"photos": len(q["order"]), "waiting": len(q["waiting"]), "edited": len(q["edited"]), "done": len(q["done"]), "rules": len(q["rules"]),
            "picks": ctx.db.val("SELECT COUNT(*) FROM photos WHERE flag='pick' AND error IS NULL AND is_best=1")}  # fmt: skip


def run(ctx: Ctx, job: Job, limit: int = DEFAULT, scope: str = "picks", edges: bool = False, rounds: int = 1,
        ids: list[int] | None = None, note: str = "") -> dict:
    """The on-device model proposes an edit for each waiting photo. Nothing is applied. Costs no tokens.

    `ids` limits the batch to those photos; `note` is a word to the model about what the edits are for.
    """
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    q = queue(ctx, scope, edges, ids)
    ids = q["waiting"][:limit] if limit else q["waiting"]
    rounds = max(0, min(rounds, 2))
    n = proposed = crops = failed = 0
    t0 = time.time()
    job.progress(0, len(ids), f"地端模型決定後製（{vlm.model}）")
    for pid in ids:
        if job.cancelled():
            break
        try:
            base = retouch.base_image(ctx, pid)
            st = retouch.photo_stats(ctx, pid, base)
            d, recipe, history = retouch.propose_local(ctx, vlm, pid, base, st, rounds, note="\n".join(n for n in (note, retouch.EDGES if edges else "") if n))
        except local_vlm.LocalModelError:
            failed += 1
            if failed >= 5 and n == 0:
                raise
            continue
        except OSError:  # the original is not where it was
            failed += 1
            continue
        s = retouch.as_suggestion(vlm, d, recipe, history)
        s.update(batch=True, kb=q["marks"][pid], edges=bool(edges), state="pending" if recipe else "none", words=retouch.describe(recipe))
        retouch.store_suggestion(ctx, pid, SOURCE, s)
        n += 1
        proposed += bool(recipe)
        crops += "crop" in recipe
        job.progress(n + failed, len(ids), f"地端模型決定後製（{vlm.model}，每張約 {(time.time() - t0) / n:.0f} 秒）")
    return {"looked": n, "proposed": proposed, "unchanged": n - proposed, "crops": crops, "failed": failed,
            "left": len(q["waiting"]) - n, "seconds": round(time.time() - t0, 1), "with_rules": len(q["rules"])}  # fmt: skip


def _item(pid: int, have: dict) -> dict:
    p = have["proposal"]
    return {"id": pid, "state": p.get("state", "pending"), "summary": p.get("summary", ""), "words": p.get("words") or retouch.describe(p["recipe"]),
            "recipe": p["recipe"], "steps": p.get("steps") or [], "crop": "crop" in p["recipe"], "at": p.get("at"),
            "unchanged_since": editing.clean(have["recipe"]) == editing.clean(p["recipe"])}  # fmt: skip


def listing(ctx: Ctx) -> dict:
    """The proposals waiting for the user, the ones that were taken, and how many of each kind there are."""
    rows = [_item(pid, have) for pid, have in _stored(ctx).items() if have["proposal"]]
    rows.sort(key=lambda r: -(r["at"] or 0))
    alive = {r["id"] for r in ctx.db.all("SELECT id FROM photos WHERE error IS NULL")}
    rows = [r for r in rows if r["id"] in alive]
    by = {st: [r for r in rows if r["state"] == st] for st in STATES}
    return {"pending": by["pending"], "applied": by["applied"],
            "counts": {st: len(by[st]) for st in STATES}, "page": PAGE}  # fmt: skip


def decide(ctx: Ctx, ids: list[int], action: str) -> dict:
    """Take proposals, turn them down, or take back ones that were taken. Returns how many of each happened.

    Taking one makes it the photo's edit, unless the photo has been given an edit since. Taking one back clears
    the edit only if it is still exactly what was proposed: an edit the user has changed is theirs and stays.
    """
    if action not in ("accept", "reject", "revert"):
        raise ValueError(action)
    kept = _stored(ctx)
    done = skipped = 0
    for pid in ids:
        have = kept.get(pid)
        p = have["proposal"] if have else None
        if not p:
            continue
        state = p.get("state", "pending")
        if action == "accept" and state == "pending":
            if have["recipe"]:
                skipped += 1  # edited by hand since the proposal was made
                continue
            retouch.save_recipe(ctx, pid, p["recipe"])
            p["state"] = "applied"
        elif action == "reject" and state == "pending":
            p["state"] = "rejected"
        elif action == "revert" and state == "applied":
            if editing.clean(have["recipe"]) != editing.clean(p["recipe"]):
                skipped += 1  # changed by hand since it was taken: it stays
                continue
            retouch.save_recipe(ctx, pid, {})
            p["state"] = "pending"
        else:
            continue
        retouch.store_suggestion(ctx, pid, SOURCE, p)
        done += 1
    return {"done": done, "skipped": skipped, **listing(ctx)}
