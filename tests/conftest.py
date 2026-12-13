"""Test fixtures: a throw-away data dir, synthetic photos, and stand-ins for both kinds of model.

Nothing here downloads a model or touches the network.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageFilter
from PIL.TiffImagePlugin import IFDRational as R

os.environ["PHOTOSIFT_EMBEDDER"] = "fake"


def make_photo(path: Path, seed: int, when: datetime | None = None, gps=None, blur: float = 0, size=(900, 600),
               brightness: float = 1.0, variant: int = 0, shot: dict | None = None) -> None:  # fmt: skip
    """A textured image that is unique per seed. `variant` gives a near-identical burst frame."""
    rng = np.random.default_rng(seed)
    w, h = size
    base = rng.integers(0, 255, size=(6, 9, 3), dtype=np.uint8)
    im = Image.fromarray(base).resize((w, h), Image.Resampling.BICUBIC)
    noise = np.random.default_rng(seed).integers(-40, 40, size=(h, w, 3))
    arr = np.clip(np.asarray(im).astype(int) + noise, 0, 255)
    arr = np.clip(arr * brightness, 0, 255).astype(np.uint8)
    im = Image.fromarray(arr)
    if variant:
        im = im.crop((variant, variant, w, h)).resize((w, h))
    if blur:
        im = im.filter(ImageFilter.GaussianBlur(blur))
    ex = Image.Exif()
    if when:
        ex[0x010F], ex[0x0110] = "TestCam", "T-1"
        sub = ex.get_ifd(0x8769)
        sub[0x9003] = when.strftime("%Y:%m:%d %H:%M:%S")
        sub[0x829D], sub[0x829A], sub[0x8827] = R(28, 10), R(1, 125), 400
    shot = shot or {}
    if shot:  # how it was taken: aperture, shutter (num, den), iso, focal, focal35, program, bias, tz, lens, camera
        sub = ex.get_ifd(0x8769)
        if "camera" in shot:
            ex[0x010F], ex[0x0110] = shot["camera"]
        if "aperture" in shot:
            sub[0x829D] = R(int(shot["aperture"] * 10), 10)
        if "shutter" in shot:
            sub[0x829A] = R(*shot["shutter"])
        for key, tag in (("iso", 0x8827), ("program", 0x8822), ("metering", 0x9207), ("flash", 0x9209), ("focal35", 0xA405),
                         ("lens", 0xA434), ("tz", 0x9011)):  # fmt: skip
            if key in shot:
                sub[tag] = shot[key]
        if "focal" in shot:
            sub[0x920A] = R(int(shot["focal"]), 1)
        if "bias" in shot:
            sub[0x9204] = R(int(round(shot["bias"] * 10)), 10)
    if gps:
        g = ex.get_ifd(0x8825)
        lat, lon = gps
        g[1], g[2] = ("N" if lat >= 0 else "S"), (R(int(abs(lat)), 1), R(int(abs(lat) % 1 * 60), 1), R(0, 1))
        g[3], g[4] = ("E" if lon >= 0 else "W"), (R(int(abs(lon)), 1), R(int(abs(lon) % 1 * 60), 1), R(0, 1))
        if "heading" in shot:
            g[16], g[17] = "T", R(int(shot["heading"]), 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, "JPEG", quality=92, exif=ex.tobytes())


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """Two events six months apart, one burst of three, one blurred frame, one undated file."""
    root = tmp_path / "photos"
    t = datetime(2026, 3, 1, 9, 0)
    for i in range(5):
        make_photo(root / "trip" / f"A{i}.jpg", seed=i, when=t + timedelta(minutes=20 * i), gps=(25.03, 121.56))
    burst = t + timedelta(hours=3)
    for k in range(3):
        make_photo(root / "trip" / f"B{k}.jpg", seed=50, when=burst + timedelta(seconds=k), gps=(25.03, 121.56),
                   variant=k * 2, blur=6 if k == 2 else 0)  # fmt: skip
    t2 = datetime(2026, 9, 10, 18, 0)
    for i in range(4):
        make_photo(root / "dinner" / f"C{i}.jpg", seed=100 + i, when=t2 + timedelta(minutes=5 * i), gps=(35.01, 135.76))
    make_photo(root / "scans" / "old.jpg", seed=200)
    (root / "trip" / "notes.txt").write_text("not a photo")
    (root / ".hidden").mkdir()
    make_photo(root / ".hidden" / "skip.jpg", seed=300)
    return root


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PHOTOSIFT_HOME", str(tmp_path / "home"))
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    from photosift.context import Ctx

    return Ctx()


@pytest.fixture
def analysed(ctx, library):
    """A context whose library has been through ingest, embedding and grouping."""
    import time

    from photosift import pipeline
    from photosift.jobs import Job

    ctx.db.run("INSERT INTO folders(path, added_at) VALUES (?,?)", (str(library), time.time()))
    result = pipeline.analyze(ctx, Job(1, "analyze", "t"))
    return ctx, result


class FakeVLM:
    """Stands in for the on-device model: scores follow image brightness, so results are deterministic."""

    def __init__(self, *a, **k):
        self.model = "fake-vlm"
        self.calls = 0
        self.systems: list[str] = []

    def status(self):
        return {"ok": True, "error": None, "model": self.model, "models": [{"name": self.model, "vision": True, "size_gb": 1.0}]}

    def chat_json(self, system, user, images=None, schema=None, max_tokens=0, temperature=0.2):
        import io

        self.calls += 1
        self.systems.append(system)
        props = (schema or {}).get("properties", {})
        if "title" in props:
            return {"title": "測試活動"}
        if "themes" in props:  # masters collection: what the photos are about, with words to search by
            return {"themes": [{"zh": "長曝瀑布與溪流", "en": "waterfall long exposure forest"}, {"zh": "zh：市場裡的人", "en": "en: street market portrait"},
                               {"zh": "重複的", "en": "Waterfall Long Exposure Forest"}, {"zh": "只有中文", "en": "沒有英文"}]}  # fmt: skip
        if "place" in props and "options" in props:  # where a group of photos was taken: sure only when the position says where
            if "沒有 GPS" in user:
                return {"place": "海邊的木棧道", "sure": "high", "question": "", "options": []}  # claims too much: must not be taken as sure
            return {"place": "日本京都 寺院庭園", "sure": "medium", "question": "這是京都的哪一間寺院？", "options": ["金閣寺", "銀閣寺", "金閣寺", "天龍寺"]}
        if "adopt" in props:  # seminar: which of the teacher's rules it writes into its notebook, in its own words
            import re

            theirs, mine = re.split(r"你目前的(?:評審|後製)筆記", re.split(r"(?:建議的|整理出的)原則", user)[1])
            offered = re.findall(r"^(\d+)\. （", theirs, flags=re.M)
            self.k = getattr(self, "k", 0) + 1
            return {"reflection": f"測試文字{self.k}", "adopt": [{"no": int(n), "rule": f"我的話{self.k}：第 {n} 條"} for n in offered[:2]] + [{"no": 99, "rule": "不存在的編號"}],
                    "revise": [{"no": 1, "rule": "改寫過的第一條"}] if "1. （" in mine and getattr(self, "revise", False) else []}  # fmt: skip
        if "rules" in props and "no" in str(props["rules"]):  # seminar: putting right the rules it has just added
            import re

            return {"rules": [{"no": int(n), "rule": f"修正過：第 {n} 條，只在符合條件時才這樣判斷"} for n in re.findall(r"^(\d+)\. （", user, flags=re.M)]}
        level = 5
        if images:
            im = Image.open(io.BytesIO(images[0])).convert("L").resize((8, 8))
            level = int(np.clip(round(np.asarray(im).mean() / 255 * 9) + 1, 1, 10))
        if "entries" in props:  # writing descriptions without the external model
            import re

            nums = [int(n) for n in re.findall(r"^作品編號 (\d+)", user, flags=re.M)]
            return {"entries": [{"id": n, "title": f"地端名稱{n}", "description": f"地端寫的說明 {n}"} for n in nums]}
        if "verdict" in props:  # reviewing its own edit: ask for a little less once, then accept
            self.reviews = getattr(self, "reviews", 0) + 1
            first = self.reviews % 2 == 1
            return {"verdict": "less" if first else "good", **{k: 0 for k in props if props[k].get("type") == "integer"},
                    "exposure": -1 if first else 0, "comment": "有點過亮" if first else "剛好"}  # fmt: skip

        def fake(spec):
            t = spec.get("type")
            if t == "integer":
                return level
            if t == "boolean":
                return False
            if t == "array":
                self.n = getattr(self, "n", 0) + 1
                return [fake(spec["items"]), fake(spec["items"])]
            if t == "object":
                return {k: fake(v) for k, v in spec["properties"].items()}
            if "enum" in spec:
                return spec["enum"][0]
            self.k = getattr(self, "k", 0) + 1
            return f"測試文字{self.k}"  # distinct strings, like a real model's answers

        return {k: fake(spec) for k, spec in props.items()}


class FakeProvider:
    """Stands in for the external model and records what it was sent."""

    name = "fake"
    model = "fake-cloud"

    def __init__(self, model: str = "fake-cloud", bias: int = 0, fail: str = "", cover: int = 0):
        self.calls: list[dict] = []
        self.model = model
        self.bias = bias  # how much more generous this one is than the plain fake
        self.fail = fail  # "always" or "round2": a seminar teacher that cannot be reached
        self.cover = cover  # reviews only this many photos; 0 means all

    def generate(self, *, system, parts, schema, max_tokens=16000):
        from photosift.cloud import CloudResult, Img

        images = [p for p in parts if isinstance(p, Img)]
        import re as _re

        ids = [int(m.group(1)) for p in parts if isinstance(p, str) and (m := _re.fullmatch(r"照片編號 (\d+)：", p.strip()))]
        self.calls.append({"images": len(images), "ids": ids, "props": list(schema["properties"]),
                           "text": "\n".join(p for p in parts if isinstance(p, str))})  # fmt: skip
        props = schema["properties"]
        if "criteria" in props:
            data = {
                "criteria": [
                    {"name": "主題", "weight": 50, "description": "d", "high": "h", "low": "l"},
                    {"name": "意境", "weight": 30, "description": "d", "high": "h", "low": "l"},
                    {"name": "技術", "weight": 20, "description": "d", "high": "h", "low": "l"},
                ],
                "judge_brief": "評審須知", "pitfalls": ["雜亂"], "ideal": "理想作品",
                "probes": [{"zh": "安靜的街道", "en": "a quiet street"}, {"zh": "水邊的倒影", "en": "reflections on water"}],
                "avoid": [{"zh": "擁擠的人群", "en": "a crowd"}], "plan": ["最重視主題", "雜亂會扣分"],
            }  # fmt: skip
        elif "photos" in props and "ratings" in props["photos"]["items"]["properties"]:  # model evaluation: rate each lettered description
            text = "\n".join(p for p in parts if isinstance(p, str))
            data = {"photos": []}
            for pid in ids:
                block = text.split(f"照片編號 {pid}：", 1)[1].split("照片編號", 1)[0]
                rows = _re.findall(r"^([A-H])\. (.+)$", block, flags=_re.M)
                # the stand-in likes a description by how long it is, and catches one that says "編造"
                data["photos"].append({"id": pid, "ratings": [{"letter": L, "accuracy": min(5, 1 + len(c) // 6), "detail": 3,
                                                              "invented": "編造" in c, "note": "" if "編造" not in c else "寫了畫面沒有的東西"}
                                                             for L, c in rows]})  # fmt: skip
        elif "annotator" in props and "judge" in props:  # model evaluation: the recommendation, from the numbers alone
            text = "\n".join(p for p in parts if isinstance(p, str))
            first = _re.search(r"標註用 (\S+?)（", text).group(1)  # goes along with the program's pick
            data = {"summary": "結論", "annotator": first, "judge": "不存在的模型", "notebook": "帶筆記比較好", "reasons": ["理由一"], "caveats": "照片不多"}
        elif "photos" in props:
            item = props["photos"]["items"]["properties"]
            data = {"photos": []}
            for n, pid in enumerate(ids):
                row = {"id": pid}
                for k, spec in item.items():
                    if k == "id":
                        continue
                    if spec["type"] == "object":  # the jury's edit for a finalist
                        row[k] = {"exposure": 1, "contrast": 0, "highlights": -1, "shadows": 1, "warmth": 0, "saturation": 0,
                                  "clarity": 1, "vignette": 0, "black_white": False, "straighten": False,
                                  "crop_left": 5, "crop_top": 0, "crop_right": 95, "crop_bottom": 100}  # fmt: skip
                    else:
                        row[k] = (3 + (pid * 7 + n) % 7) if spec["type"] == "integer" else f"評語 {pid}"
                data["photos"].append(row)
        elif "ranking" in props:  # jury: the sheet's numbers, best first; here simply reversed
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            n = len(re.findall(r"^\d+\.《", text, flags=re.M))
            data = {"ranking": [{"no": k, "why": f"理由 {k}"} for k in range(n, 0, -1)], "overall": "總評"}
        elif "picks" in props:  # contact-sheet triage: take the first few numbers on offer
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            want = int(re.search(r"最多 (\d+) 張", text).group(1))
            shown = len(re.findall(r"^\d+\. ", text, flags=re.M))
            data = {"picks": [{"no": k, "why": f"值得看 {k}"} for k in range(1, min(want, shown) + 1)]}
        elif "entries" in props:  # written entry: one description per work number
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            limit = int(re.search(r"(\d+) 個字以內", text).group(1))
            nums = [int(n) for n in re.findall(r"^作品編號 (\d+)", text, flags=re.M)]
            data = {"entries": [{"id": n, "title": f"名稱{n}", "description": (f"這是作品 {n} 的說明。" * 30)[: limit - 1]} for n in nums]}
        elif "works" in props:  # exhibition curator: every other candidate, in two chapters, with flaws a real model shows
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            want = int(re.search(r"選出剛好 (\d+) 張", text).group(1))
            shown = [int(n) for n in re.findall(r"^(\d+)\. ", text, flags=re.M)]
            picks = shown[::2][: max(want - 1, 1)]  # one short on purpose
            rest = [n for n in shown if n not in picks]
            data = {
                "title": "靜水流年", "statement": "旅途中停下來的時刻。",
                "chapters": [{"title": "開場", "idea": "把人帶進來"}, {"title": "收尾", "idea": "安靜地結束"}],
                "works": [{"no": n, "chapter": 2 if i % 2 else 1, "why": f"理由 {n}"} for i, n in enumerate(picks)] + [{"no": picks[0], "chapter": 1, "why": "重複"},
                                                                                                          {"no": 999, "chapter": 9, "why": "不存在"}],
                "reserves": [{"no": n, "chapter": 1, "why": f"可替代 {n}"} for n in rest[:4]],
                "sequence_note": "由近到遠。", "weak": [{"no": picks[-1], "why": "和系列的色調不合"}, {"no": 999, "why": "x"}],
                "gaps": ["少一張收尾的大景"],
            }
        elif "base" in props and "recipes" in props:  # a settings lesson for one camera body: some of it sure, some not, some not asked for
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            lens = re.search(r"^鏡頭：(.+?)　", text, flags=re.M)
            data = {"summary": "風景縮得太小，人像快門太慢。",
                    "base": [{"setting": "ISO AUTO 最低速度 (ISO AUTO Min. SS)", "value": "1/125", "where": "選單的曝光分類", "why": "你有三成的照片低於安全快門。" * 30, "sure": "high"},
                             {"setting": "對焦區域", "value": "追蹤：擴充定點", "where": "Fn 選單", "why": "主體常不在中央", "sure": "maybe"},
                             {"setting": "測光模式", "value": "多重", "where": "", "why": "", "sure": None}],
                    "fixes": [{"problem": "光圈縮得太小", "steps": ["轉到 A 模式", "把光圈轉回 f/8"]}],
                    "recipes": [{"scene": "風景", "mode": "A", "settings": "f/8、ISO 100", "note": "有腳架時"}],
                    "memory": "存到 MR 1。",
                    "lenses": ([{"lens": lens.group(1), "best": "f/5.6 到 f/8", "tips": ["f/16 以後變軟"], "sure": "medium"}] if lens else [])
                    + [{"lens": "沒用過的鏡頭", "best": "x", "tips": [], "sure": "high"}],
                    "caveats": "選單名稱以相機為準。"}
        elif "statement" in props and "chapters" in props:  # exhibition: the series wording again, the works left as they are
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            n = int(re.search(r"剛好 (\d+) 個章節", text).group(1))
            data = {"title": "兩地之間", "statement": "同一個人在兩片大陸上看到的安靜。",
                    "chapters": [{"title": f"新章{i + 1}", "idea": f"第 {i + 1} 章的新說法"} for i in range(n if self.model != "miscount" else n + 1)]}
        elif "bio" in props:
            text = "\n".join(p for p in parts if isinstance(p, str))
            data = {"bio": "攝影者的簡介。", "statement": "我拍這個系列是因為" + ("有回答" if "攝影者自己的回答" in text else "沒有回答") + "。"}
        elif "headline" in props:  # mentor review: refers to photos by their number on the sheet
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            shown = [int(n) for n in re.findall(r"^(\d+)\. ", text, flags=re.M)]
            data = {
                "headline": "構圖穩定，但常在正午拍",
                "strengths": [{"title": "主體明確", "evidence": f"第 {shown[0]} 張"}],
                "problems": [{"title": "快門太慢", "evidence": "模糊比例偏高", "fix": "把快門加快到安全快門", "photos": [shown[-1], 999]}],
                "next_time": ["黃金時刻再來", "帶腳架"],
                "photo_notes": [{"no": shown[0], "note": "這張最好"}, {"no": 999, "note": "不存在的編號"}],
                "exercises": [{"title": "練習穩定持機", "how": "同一個畫面連拍三張", "why": "模糊太多", "metric": "blur_rate"},
                              {"title": "寫拍攝筆記", "how": "每次拍完寫三行", "why": "養成習慣", "metric": "不存在的量測"}],
            }
        elif "items" in props:  # masters collection: search notes and reviewers' discussions turned into entries
            import re

            text = "\n".join(p for p in parts if isinstance(p, str))
            lesson = [{"rule": "長曝的水流要留一處靜止的東西當對照，否則整張都糊成一片", "applies": "長時間曝光的水景", "applies_en": "a long exposure photo of flowing water"}]
            data = {"items": [{"ref": ref, "url": "", "title": "", "author": "", "source": "", "year": "", "kind": "特色圖片",
                               "summary": f"評審稱讚 {ref} 的層次", "quote": "Wonderful light", "quote_by": "Reviewer", "why": "層次分明", "lessons": lesson}
                              for ref in re.findall(r"^\[(A\d+)\]", text, flags=re.M)]}  # fmt: skip
            for ref in re.findall(r"^\[(B\d+)\]", text, flags=re.M):
                found = re.findall(r"https?://\S+", text.split(f"[{ref}]")[1].split("\n\n[")[0])
                for k, url in enumerate(found):
                    data["items"].append({"ref": ref, "url": url, "title": f"得獎作品 {k + 1}", "author": "某攝影師", "source": "某比賽", "year": "2025",
                                          "kind": "得獎作品", "summary": "評審說光線的方向讓主體浮出來", "quote": "", "quote_by": "", "why": "光線",
                                          "lessons": [{"rule": "側光下先看主體邊緣有沒有被光勾出來", "applies": "所有照片", "applies_en": ""}]})  # fmt: skip
                data["items"].append({"ref": ref, "url": "https://example.org/made-up-by-the-model", "title": "不存在的頁面", "author": "", "source": "",
                                      "year": "", "kind": "報導", "summary": "", "quote": "", "quote_by": "", "why": "", "lessons": []})  # fmt: skip
        elif "edits" in props:  # retouching seminar: an edit for each photo. This teacher always brightens.
            item = props["edits"]["items"]["properties"]
            if self.fail == "always":
                from photosift.cloud import CloudError

                raise CloudError("這位評審連不上")
            data = {"edits": [{**{k: (False if v["type"] == "boolean" else 0) for k, v in item.items()}, "id": pid,
                               "exposure": 0 if self.model in ("restraint", "cropper") else (self.bias or 2),
                               "crop_left": 20 if self.model == "cropper" else 0, "crop_right": 100, "crop_bottom": 100,
                               "summary": f"{self.model} 提亮 {pid}"} for pid in ids[: self.cover or None]]}  # fmt: skip
        elif "reviews" in props and "no" in props["reviews"]["items"]["properties"]:  # retouching seminar: blind scores by brightness
            import io
            import re

            import numpy as np
            from PIL import Image as _Image

            item = props["reviews"]["items"]["properties"]
            nums = [int(m.group(1)) for p in parts if isinstance(p, str) and (m := re.fullmatch(r"作品 (\d+)：", p.strip()))]
            assert len(nums) == len(images)
            data = {"reviews": []}
            for no, im in zip(nums, images):
                level = float(np.asarray(_Image.open(io.BytesIO(im.data)).convert("L")).mean())
                score = int(np.clip(round(level / 255 * 9) + 1 - abs(level - 150) // 60, 1, 10))  # brighter is better, up to a point
                data["reviews"].append({**{k: score for k in item if k not in ("no", "note")}, "no": no, "note": f"作品 {no} 的評語"})
        elif "reviews" in props:  # seminar: a critique per photo, the second round with a stance
            item = props["reviews"]["items"]["properties"]
            text = "\n".join(p for p in parts if isinstance(p, str))
            if not ids:  # round 2 names the photos in one block of text
                import re

                ids = [int(n) for n in re.findall(r"^照片編號 (\d+)", text, flags=re.M)]
            if self.fail == "always" or (self.fail == "round2" and "stance" in item):
                from photosift.cloud import CloudError

                raise CloudError("這位評審連不上")
            data = {"reviews": []}
            for pid in ids[: self.cover or None]:
                row = {"id": pid}
                for k, spec in item.items():
                    if k == "id":
                        continue
                    if spec["type"] == "integer":
                        row[k] = max(1, min(10, 3 + (pid * 7) % 6 + self.bias + (1 if "stance" in item else 0)))
                    else:
                        row[k] = spec["enum"][1] if "enum" in spec else f"{self.model} 對 {pid} 的{k}"
                data["reviews"].append(row)
        elif "habits" in props:  # seminar: advice for the on-device model
            data = {"summary": "看得到主體，但分數都擠在中間", "did_well": ["會指出畫面裡具體的東西"],
                    "habits": [{"pattern": "分數缺乏鑑別度", "evidence": "照片 1、2", "correction": "先排出最好和最差的再給分"}],
                    "rules": [{"rule": "1. 先找出主體；主體一眼看不出來才扣分，留白多不算", "applies": "所有照片", "applies_en": ""},
                              {"rule": "逆光時先判斷是不是刻意的剪影，輪廓清楚就不算曝光失誤", "applies": "逆光或剪影的照片",
                               "applies_en": "a backlit photo with subjects in silhouette"},
                              {"rule": "逆光時先判斷是不是刻意的剪影，輪廓清楚就不算曝光失誤", "applies": "重複的", "applies_en": "x"},
                              "光線平淡時，光線這一項照實給分，不因為主體好就拉高"],
                    "copying": "有經過思考"}  # fmt: skip
        elif "notes" in props:
            data = {"notes": "請把技術分數打嚴一點", "observations": ["技術分數偏高"]}
        elif "verdict" in props:
            data = {"verdict": "less", "exposure": -1, "contrast": 0, "highlights": 0, "shadows": 0, "warmth": 0,
                    "saturation": 0, "comment": "有點過亮"}  # fmt: skip
        elif "message" in props and "thanks" in props:  # a gathering: words for the group chat, one line a part
            text = "\n".join(p for p in parts if isinstance(p, str))
            titles = _re.findall(r"^時段 \d+「(.+?)」", text, flags=_re.M)
            data = {"message": "照片整理好了，大家自己挑喜歡的存 📷", "parts": [{"title": t, "line": f"{t}的時候"} for t in titles],
                    "thanks": "謝謝大家，下次再聚！"}  # fmt: skip
        else:
            raise AssertionError(f"unexpected schema: {list(props)}")
        return CloudResult(data=data, input_tokens=1000 * max(len(images), 1), output_tokens=200, model=self.model,
                           seconds=0.01, images=len(images))  # fmt: skip

    def search(self, prompt, max_tokens=6000):  # the web search a masters collection is built from
        from photosift.cloud import CloudResult

        self.calls.append({"images": 0, "ids": [], "props": ["search"], "text": prompt})
        text = ("1. Night Market — https://contest.example.org/winners/2025/night-market judges praised the light.\n"
                "2. A talk on street portraits: https://talks.example.org/street-portraits.\n3. Gone page https://gone.example.org/404")
        return text, CloudResult(data={}, input_tokens=400, output_tokens=300, model=self.model, seconds=0.01, images=0)

    def list_models(self):
        return ["fake-cloud"]


@pytest.fixture
def fakes(monkeypatch):
    from photosift import cloud, contest, exhibition, local_vlm, mentor, party, retouch, submission

    vlm = FakeVLM()
    prov = FakeProvider()
    monkeypatch.setattr(local_vlm, "LocalVLM", lambda *a, **k: vlm)
    monkeypatch.setattr(cloud, "build", lambda *a, **k: prov)  # a seminar builds its teachers through this
    monkeypatch.setattr(contest, "get_provider", lambda *a, **k: prov)
    monkeypatch.setattr(retouch, "get_provider", lambda *a, **k: prov)
    monkeypatch.setattr(submission, "get_provider", lambda *a, **k: prov)
    monkeypatch.setattr(mentor, "get_provider", lambda *a, **k: prov)
    monkeypatch.setattr(exhibition, "get_provider", lambda *a, **k: prov)
    monkeypatch.setattr(party, "get_provider", lambda *a, **k: prov)
    return vlm, prov
