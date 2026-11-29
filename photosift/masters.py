"""The masters collection: admired work by other photographers, with what experts said about it, to study from.

    themes    what the user's own photos are about, worked out on this machine
    find      work on those themes: featured pictures on Wikimedia Commons, with their reviewers' discussion,
              and, through an external model that can search the web, prize winners, critiques and talks
    review    everything found is a candidate until the user keeps it
    study     the on-device model critiques a kept work, reads what the experts said, and adds to its notebook

Two rules shape this.

Other people's photographs are theirs. A picture is downloaded only when its licence allows keeping a copy
(Creative Commons or public domain, as Wikimedia Commons states it), and is stored with its author and
licence. Everything else is kept as an address and a summary of the commentary; the picture stays where it is.

A model asked to search can invent a source. So an address is kept only if it appears in what the search
returned, and it is then requested to see that the page answers. Nothing enters the collection without the
user having looked at it.

Only the themes leave the machine, as a few words each. No photo is uploaded.
"""

from __future__ import annotations

import hashlib
import html as htmllib
import io
import json
import re
import time

import httpx
from PIL import Image

from . import cloud, contest, imaging, local_vlm, notebook, seminar, taxonomy
from .cloud import CloudError
from .context import Ctx

UA = "photo-library-app/0.1 (desktop app, one person's own photos)"
COMMONS = "https://commons.wikimedia.org/w/api.php"
FEATURED = 'incategory:"Featured pictures on Wikimedia Commons"'
FREE = re.compile(r"^(cc0|cc by(-sa)?( \d|$)|public domain|pd\b)", re.I)  # licences that allow keeping a copy
MAX_THEMES, MAX_PER_THEME, KEEP_PX = 6, 6, 1600
STUDY_DEFAULT, STUDY_MAX = 4, 6
# Measured once with Gemini CLI 0.71: one theme's search was 105,000 prompt tokens (59,000 of them cached) in 72 seconds,
# against 1,100 tokens in 14 seconds through the API. Every call carries the tool's own instructions.
SEARCH_CLI_TOKENS, DIGEST_CLI_TOKENS = 110_000, 25_000
FORWARD = re.compile(r"https://vertexaisearch\.cloud\.google\.com/grounding-api-redirect/[A-Za-z0-9_\-=%.~]+")
NO_ADDRESS = "(address not available)"
THEME_SCHEMA = {
    "type": "object",
    "properties": {"themes": {"type": "array", "items": {"type": "object", "properties": {"zh": {"type": "string"}, "en": {"type": "string"}},
                                                         "required": ["zh", "en"], "additionalProperties": False}}},
    "required": ["themes"],
    "additionalProperties": False,
}  # fmt: skip
KINDS = ["特色圖片", "得獎作品", "專家講評", "講座", "報導"]
ITEM = {
    "ref": {"type": "string"}, "url": {"type": "string"}, "title": {"type": "string"}, "author": {"type": "string"},
    "source": {"type": "string"}, "year": {"type": "string"}, "kind": {"type": "string", "enum": KINDS},
    "summary": {"type": "string"}, "quote": {"type": "string"}, "quote_by": {"type": "string"}, "why": {"type": "string"},
    "lessons": seminar.ADVICE_SCHEMA["properties"]["rules"],
}  # fmt: skip
ITEMS_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {"type": "object", "properties": ITEM, "required": list(ITEM), "additionalProperties": False}}},
    "required": ["items"],
    "additionalProperties": False,
}


class MastersError(RuntimeError):
    """A message that is safe and useful to show the user (already in Chinese)."""


# ---------------------------------------------------------------------- the web


def _get(url: str, params: dict | None = None, timeout: float = 30.0) -> httpx.Response:
    """A polite GET: it says what it is, and waits when told it is asking too often."""
    last, busy = "", False
    for attempt in range(3):
        try:
            r = httpx.get(url, params=params, headers={"User-Agent": UA}, timeout=timeout, follow_redirects=True)
        except httpx.ProxyError as e:  # the network this machine is on does not let it reach that site; asking again will not help
            raise MastersError(f"這台電腦的網路連不到 {httpx.URL(url).host}（被代理伺服器或防火牆擋下）。") from e
        except httpx.HTTPError as e:
            last = type(e).__name__
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            last, busy = str(r.status_code), r.status_code == 429
            time.sleep(min(float(r.headers.get("retry-after") or 0) or 2.0 * (attempt + 1), 20.0))
            continue
        return r
    host = httpx.URL(url).host
    raise MastersError(f"{host} 說請求太頻繁（429），請過幾分鐘再試。" if busy else f"連不上 {host}（{last}），請檢查網路後再試。")


def check_link(url: str) -> bool | None:
    """Does the page answer? True, False (it says it is not there), or None when that could not be found out."""
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=12.0, follow_redirects=True)
    except httpx.HTTPError:
        return None
    if r.status_code < 400:
        return True
    return False if r.status_code in (404, 410) else None  # anything else is a site turning a program away, not a missing page


def where_it_leads(link: str) -> str | None:
    """The page a search engine's forwarding link points to, or None when that could not be found out."""
    try:
        r = httpx.get(link, headers={"User-Agent": UA}, timeout=12.0, follow_redirects=False)
    except httpx.HTTPError:
        return None
    to = r.headers.get("location", "")
    return to if r.status_code in (301, 302, 303, 307, 308) and to.startswith("http") and not FORWARD.match(to) else None


def settle(text: str) -> tuple[str, int]:
    """Search notes with forwarding links replaced by the pages they lead to, and how many could not be followed.

    Google's search hands some tools a forwarding link in place of a page's address. Those stop working after
    a while, so one is never kept: it is followed now, or the item goes without an address and is left out.
    """
    lost = 0
    for link in dict.fromkeys(FORWARD.findall(text)):
        real = where_it_leads(link)
        lost += real is None
        text = text.replace(link, real or NO_ADDRESS)
    return text, lost


def _plain(markup: str, n: int) -> str:
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", markup or "")).split())[:n]


def phrasings(keywords: str) -> list[str]:
    """Ways to ask for the same subject, from exact to loose. Commons wants every word to match, so a long phrase finds little."""
    w = keywords.split()
    tries = [w, [w[0], w[-1]] if len(w) > 2 else [], w[:2] if len(w) > 3 else []]
    out: list[str] = []
    for t in tries:
        if t and " ".join(t) not in out:
            out.append(" ".join(t))
    return out


def search_commons(keywords: str, n: int = MAX_PER_THEME) -> list[dict]:
    """Featured photographs on Wikimedia Commons for some words, with author and licence. Only freely licensed ones."""
    out: list[dict] = []
    for i, words in enumerate(phrasings(keywords)):
        if i:
            time.sleep(0.6)
        try:
            out += [c for c in _commons_page(words, n) if c["url"] not in {x["url"] for x in out}]
        except MastersError:
            if not out:
                raise
            break
        if len(out) >= n:
            break
    return out[:n]


def _commons_page(words: str, n: int) -> list[dict]:
    r = _get(COMMONS, {"action": "query", "format": "json", "generator": "search", "gsrsearch": f"{FEATURED} {words}", "gsrnamespace": 6,
                       "gsrlimit": min(n * 2, 20), "prop": "imageinfo", "iiprop": "url|extmetadata|size|mime", "iiurlwidth": KEEP_PX})  # fmt: skip
    if r.status_code != 200:
        raise MastersError(f"維基共享資源回應錯誤（{r.status_code}）。")
    pages = sorted((r.json().get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    out = []
    for p in pages:
        ii = (p.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata") or {}
        licence = _plain((meta.get("LicenseShortName") or {}).get("value", ""), 40)
        if not ii.get("thumburl") or not ii.get("descriptionurl") or not FREE.match(licence):
            continue
        if ii.get("mime", "image/jpeg") not in ("image/jpeg", "image/png", "image/tiff", "image/webp"):  # featured films and diagrams are not for this
            continue
        author = _plain((meta.get("Artist") or {}).get("value", ""), 80) or "（未註明作者）"
        out.append({
            "file": p["title"], "url": ii["descriptionurl"], "thumb": ii["thumburl"], "license": licence, "author": author,
            "title": re.sub(r"\.\w{3,4}$", "", p["title"].split(":", 1)[-1]).replace("_", " ")[:120],
            "year": (re.search(r"(19|20)\d\d", (meta.get("DateTimeOriginal") or {}).get("value", "")) or [""])[0],
            "description": _plain((meta.get("ImageDescription") or {}).get("value", ""), 300),
        })  # fmt: skip
        if len(out) >= n:
            break
    return out


def _discussion_text(wikitext: str) -> str:
    """A featured-picture nomination page as readable text: who supported or opposed it, and what they said."""
    t = re.sub(r"\{\{\s*(s|support|strong support)\s*(\|[^}]*)?\}\}", " Support. ", wikitext, flags=re.I)
    t = re.sub(r"\{\{\s*(o|oppose|strong oppose)\s*(\|[^}]*)?\}\}", " Oppose. ", t, flags=re.I)
    t = re.sub(r"\{\{\s*(n|neutral|c|comment)\s*(\|[^}]*)?\}\}", " Comment. ", t, flags=re.I)
    t = re.sub(r"\{\{[^{}]*\}\}", " ", t)
    t = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", t)  # [[User:X|X]] -> X
    t = re.sub(r"\d\d:\d\d, \d{1,2} \w+ \d{4} \(UTC\)", "", t)
    t = re.sub(r"\[https?://\S+ ([^\]]*)\]", r"\1", t)  # [address words] -> words
    t = re.sub(r"={2,}[^=]*={2,}|'{2,}|<[^>]+>", " ", t)
    return " ".join(t.split())[:1800]


def discussions(files: list[str]) -> dict[str, str]:
    """What the reviewers said when each picture was nominated, keyed by file. Missing where there is no such page."""
    if not files:
        return {}
    titles = {f"Commons:Featured picture candidates/{f}": f for f in files}
    r = _get(COMMONS, {"action": "query", "format": "json", "prop": "revisions", "rvprop": "content", "rvslots": "main",
                       "titles": "|".join(titles), "redirects": 1})  # fmt: skip
    if r.status_code != 200:
        return {}
    q = r.json().get("query") or {}
    back = {x["to"]: x["from"] for x in q.get("redirects", [])} | {x["to"]: x["from"] for x in q.get("normalized", [])}
    out = {}
    for p in q.get("pages", {}).values():
        revs = p.get("revisions") or []
        title = p.get("title", "")
        while title in back and title not in titles:
            title = back[title]
        if revs and title in titles:
            text = _discussion_text(((revs[0].get("slots") or {}).get("main") or {}).get("*", ""))
            if len(text) > 40:
                out[titles[title]] = text
    return out


def _keep_image(ctx: Ctx, url: str, thumb: str) -> str | None:
    """Downloads a freely licensed picture into the collection. Returns its file name, or None if what came back is not a picture."""
    r = _get(thumb, timeout=60.0)
    if r.status_code != 200:
        return None
    try:
        im = Image.open(io.BytesIO(r.content))
        im.load()
    except OSError:
        return None
    name = hashlib.sha1(url.encode()).hexdigest()[:16] + ".jpg"
    folder = ctx.home / "masters"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(imaging.jpeg_bytes(imaging.resized(im.convert("RGB"), KEEP_PX), 90))
    return name


# ------------------------------------------------------------------- themes


def themes(ctx: Ctx, source: str = "picks", use_model: bool = True) -> dict:
    """What the user's photos are about: a few themes, each with words to search by. Worked out on this machine."""
    where = "flag='pick'" if source == "picks" else "is_best=1 AND COALESCE(flag,'') != 'reject'"
    rows = ctx.db.all(f"SELECT id, category, caption FROM photos WHERE error IS NULL AND {where} "
                      "ORDER BY COALESCE(vlm_score, prefilter, 0) DESC LIMIT 60")  # fmt: skip
    out, by = [], "categories"
    captions = [r["caption"] for r in rows if r["caption"]]
    if use_model and len(captions) >= 3:
        try:
            vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
            d = vlm.chat_json(
                "你是攝影編輯，替攝影者整理他的作品都在拍什麼。只輸出 JSON。",
                "下面是一位攝影者幾張照片的描述：\n" + "\n".join(f"- {c[:80]}" for c in captions[:40])
                + f"\n\n請歸納出 3 到 {MAX_THEMES} 個他常拍的題材，之後要用來搜尋同類題材的得獎作品和專家評論。\n"
                "- zh：題材名稱，12 個字以內，例如「長曝瀑布與溪流」\n"
                "- en：搜尋用的英文關鍵字，3 到 6 個單字，包含拍的東西和手法，例如 waterfall long exposure forest。"
                "不要放人名、店名或任何私人資訊，地名只留大家都知道的",
                None, THEME_SCHEMA, max_tokens=700)  # fmt: skip
            for t in d.get("themes") or []:
                # a small model sometimes writes the field's name into its value
                zh = re.sub(r"^\s*(?:zh|en)\s*[:：]\s*", "", " ".join(str(t.get("zh", "")).split()))[:24]
                en = re.sub(r"^(?:en|zh)\b[\s:]*", "", " ".join(re.sub(r"[^A-Za-z0-9 \-]", " ", str(t.get("en", ""))).split()))[:80]
                if zh and en and en.lower() not in {x["en"].lower() for x in out}:
                    out.append({"zh": zh, "en": en})
            by = "model" if out else by
        except local_vlm.LocalModelError:
            pass
    if not out:  # no model, or nothing usable from it: the subject categories the library was sorted into
        counts: dict[str, int] = {}
        for r in rows:
            if r["category"] and r["category"] != "document":
                counts[r["category"]] = counts.get(r["category"], 0) + 1
        prompts = {k: p[0] for k, _, p in taxonomy.CATEGORIES}
        for cat in sorted(counts, key=lambda c: -counts[c])[:4]:
            en = re.sub(r"^(a|an|the) |\b(photo|photograph|close-up|shot|picture)s?\b|\bof\b|\ba\b|\ban\b", " ", prompts[cat], flags=re.I)
            out.append({"zh": taxonomy.LABELS[cat], "en": " ".join(en.replace(",", " ").split())[:60]})
    return {"themes": out[:MAX_THEMES], "by": by, "photos": len(rows), "source": source}


def _clean_themes(raw) -> list[dict]:
    out = []
    for t in raw or []:
        if not isinstance(t, dict):
            continue
        zh = " ".join(str(t.get("zh") or "").split())[:24]
        en = " ".join(str(t.get("en") or zh).split())[:80]
        if en and en.lower() not in {x["en"].lower() for x in out}:
            out.append({"zh": zh or en, "en": en})
    return out[:MAX_THEMES]


# --------------------------------------------------------------------- finding


def searcher(ctx: Ctx) -> dict | None:
    """Who looks things up on the web: Gemini, through its API or through its command-line tool, each with Google search.

    The way Gemini is reached in Settings is tried first. None when neither is set up.
    """
    s = ctx.settings
    for access in dict.fromkeys([cloud.access_of(s, "gemini"), "api", "cli"]):
        if access not in ("api", "cli"):  # the subscription tool has not been seen to search; it is not relied on for this
            continue
        sp = cloud.spec_of(s, {"provider": "gemini", "access": access})
        if cloud.ready(s, sp):
            return sp
    return None


NEEDS_GEMINI = "上網搜尋要用 Gemini 的 Google 搜尋：請到設定填入 Gemini 的 API key，或安裝 Gemini CLI；或者只找維基共享資源的特色圖片。"


def outgoing(ctx: Ctx, wanted: list[dict], web: bool = True) -> dict:
    """What a search would send out, and through what, for the user to see first."""
    ts = _clean_themes(wanted)
    sp = searcher(ctx)
    via = sp["access"] if sp else None
    # measured: about 3,600 tokens a theme through the API; the command-line tool carries its own instructions on every call
    each, once = (3600, 500) if via != "cli" else (SEARCH_CLI_TOKENS, DIGEST_CLI_TOKENS)
    return {"themes": ts, "sends": [t["en"] for t in ts], "model": (sp["model"] if sp else "") or ("gemini-flash-latest" if via == "api" else ""),
            "ready": sp is not None, "via": via,
            "est_tokens": (len(ts) * each + once) if web and ts else (len(ts) * 1200 if ts else 0)}  # fmt: skip


def find(ctx: Ctx, wanted: list[dict], per_theme: int = 3, commons: bool = True, web: bool = True,
         progress=lambda done, total, msg: None, cancelled=lambda: False) -> dict:  # fmt: skip
    """Looks for work on the given themes and files what it finds as candidates. Returns what happened."""
    ts = _clean_themes(wanted)
    if not ts:
        raise ValueError("請先整理出至少一個主題。")
    per_theme = max(1, min(per_theme, MAX_PER_THEME))
    have = {r["url"] for r in ctx.db.all("SELECT url FROM masters")}
    sp = searcher(ctx)
    prov = cloud.build(ctx.settings, sp) if sp else None
    if web and (prov is None or not hasattr(prov, "search")):
        raise CloudError(NEEDS_GEMINI)
    editor = prov  # who turns the raw material into entries: Gemini when it is set up, otherwise the first teacher that is
    if editor is None:
        for other in cloud.panel_specs(ctx.settings):
            if cloud.ready(ctx.settings, other):
                editor = cloud.build(ctx.settings, other)
                break
    total = len(ts) * (int(commons) + int(web)) + 2
    done, notes, tokens, missed, unfollowed = 0, [], 0, 0, 0
    pictures: list[dict] = []
    found_text: list[tuple[dict, str]] = []

    if commons:
        for t in ts:
            if cancelled():
                return {"cancelled": True}
            progress(done, total, f"維基共享資源：{t['zh']}")
            done += 1
            try:
                got = [c for c in search_commons(t["en"], per_theme) if c["url"] not in have]
            except MastersError as e:
                notes.append(str(e))
                break
            for c in got:
                have.add(c["url"])
                pictures.append({**c, "theme": t["zh"]})
            time.sleep(0.4)  # one person's app, asking slowly
        got, pictures = pictures, []
        for c in got:  # the picture itself first: nothing is spent writing up one that could not be had
            try:
                c["name"] = _keep_image(ctx, c["url"], c["thumb"])
            except MastersError as err:
                c["name"] = None
                if str(err) not in notes:
                    notes.append(str(err))
            if c["name"]:
                pictures.append(c)
            else:
                missed += 1
        try:
            said = discussions([c["file"] for c in pictures])
        except MastersError:
            said = {}
        for c in pictures:
            c["raw"] = said.get(c["file"], "")
    if web:
        for t in ts:
            if cancelled():
                return {"cancelled": True}
            progress(done, total, f"上網搜尋：{t['zh']}")
            done += 1
            text, res = prov.search(
                f"Find up to {per_theme} pieces about photographs of this subject: {t['en']}.\n"
                "I want sources where an expert, a competition judge or a recognised photographer explains in words why a photograph "
                "of this kind is good: winners of photography competitions with the judges' comments, critiques or analyses of specific "
                "photographs, and talks or articles by established photographers about shooting this subject.\n"
                "For each one give: the title; the photographer or speaker; where it is from and the year; the full web address of the page; "
                "what the commentary says, with one short sentence quoted exactly and who said it; and what makes the photograph work.\n"
                "List only pages you actually found in the search results, with their exact addresses. If you are not sure of an address, leave the item out.")
            contest.log_call(ctx, res, prov.name, "masters_search", None)
            tokens += res.input_tokens + res.output_tokens
            text, lost = settle(text)
            unfollowed += lost
            found_text.append((t, text))

    # one text-only call turns the reviewers' discussions and the search notes into entries, in Chinese, with what to learn from each
    progress(done, total, "整理評論與可以學的地方")
    entries: list[dict] = []
    if editor is not None and (pictures or found_text):
        blocks = []
        for i, c in enumerate(pictures):
            blocks.append(f"[A{i + 1}] 維基共享資源特色圖片《{c['title']}》，作者 {c['author']}，題材：{c['theme']}\n圖片說明：{c['description'] or '（無）'}\n"
                          f"評審討論原文：{c['raw'] or '（找不到提名討論頁，只知道它被選為特色圖片）'}")  # fmt: skip
        for j, (t, text) in enumerate(found_text):
            blocks.append(f"[B{j + 1}] 題材「{t['zh']}」的網路搜尋筆記：\n{text[:6000]}")
        res = editor.generate(system="你是攝影刊物的編輯，替讀者整理值得學習的作品和專家對它們的評論。全部用繁體中文。", schema=ITEMS_SCHEMA, max_tokens=12000, parts=[
            "下面有兩種資料。A 開頭的是維基共享資源的特色圖片和當時評審的討論；B 開頭的是針對某個題材上網搜尋後的筆記，裡面可能有好幾筆。\n\n"
            + "\n\n".join(blocks)
            + "\n\n請把每一件作品或每一篇文章整理成一筆：\n"
            "- ref：資料的代號。A 類照抄（例如 A2）；B 類寫它來自哪一份筆記（例如 B1）\n"
            f"- url：B 類填筆記裡那一筆的完整網址，必須和筆記裡的一字不差，筆記裡沒有網址（或寫著 {NO_ADDRESS}）的那一筆就不要整理；A 類留空字串\n"
            "- title / author / source / year：標題、攝影者或講者、出處（比賽、媒體或機構）、年份；不知道就留空字串，不要猜\n"
            f"- kind：{'、'.join(KINDS)} 其中之一\n"
            "- summary：專家或評審怎麼評這件作品，兩三句話，只寫資料裡有的\n"
            "- quote / quote_by：資料裡一句最有代表性的原文評語（保留原本的語言，25 個字或 25 個英文單字以內）和說這句話的人；沒有就留空字串\n"
            "- why：這件作品好在哪裡、值得學什麼，一句話\n"
            "- lessons：從這些評論可以學到的 1～2 條評審原則。\n"
            + seminar.RULE_ASK.split("\n", 1)[1]])  # fmt: skip
        contest.log_call(ctx, res, editor.name, "masters_digest", None)
        tokens += res.input_tokens + res.output_tokens
        entries = [e for e in res.data.get("items") or [] if isinstance(e, dict)]

    def commentary(e: dict, raw: str = "") -> str:
        return json.dumps({"summary": str(e.get("summary", "")).strip()[:500], "quote": str(e.get("quote", "")).strip()[:300],
                           "quote_by": str(e.get("quote_by", "")).strip()[:80], "raw": raw}, ensure_ascii=False)  # fmt: skip

    def lessons(e: dict) -> str:
        return json.dumps(seminar._offered(e.get("lessons"))[:2], ensure_ascii=False)

    progress(done + 1, total, "確認來源並存檔")
    by_ref = {str(e.get("ref", "")).strip().upper(): e for e in entries if str(e.get("ref", "")).upper().startswith("A")}
    images = links = unverified = dropped = 0
    for i, c in enumerate(pictures):
        e = by_ref.get(f"A{i + 1}", {})
        name = c["name"]
        ctx.db.run(
            "INSERT OR IGNORE INTO masters(created_at, kind, url, title, author, source, year, theme, license, attribution, image, commentary, lessons, why, verified) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (time.time(), "image", c["url"], c["title"], c["author"], "維基共享資源特色圖片", c["year"], c["theme"], c["license"],
             f"{c['author']}，{c['license']}，取自 Wikimedia Commons", name, commentary(e, c["raw"]), lessons(e), str(e.get("why", "")).strip()[:300]))  # fmt: skip
        images += 1
    for e in entries:
        ref = str(e.get("ref", "")).strip().upper()
        url = str(e.get("url", "")).strip().rstrip(".,;)）。")
        if not ref.startswith("B") or not url.startswith("http") or url in have or FORWARD.match(url):
            continue
        j = int(re.sub(r"\D", "", ref) or 0) - 1
        if not (0 <= j < len(found_text)) or url not in found_text[j][1]:
            dropped += 1  # an address the search notes do not contain: made up, or altered on the way
            continue
        ok = check_link(url)
        if ok is False:
            dropped += 1
            continue
        have.add(url)
        ctx.db.run(
            "INSERT OR IGNORE INTO masters(created_at, kind, url, title, author, source, year, theme, commentary, lessons, why, verified) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), "link", url, str(e.get("title", "")).strip()[:160] or url, str(e.get("author", "")).strip()[:80],
             f"{e.get('kind') or ''}　{str(e.get('source', '')).strip()[:80]}".strip("　"), str(e.get("year", "")).strip()[:8], found_text[j][0]["zh"],
             commentary(e), lessons(e), str(e.get("why", "")).strip()[:300], None if ok is None else 1))  # fmt: skip
        links += 1
        unverified += ok is None
    progress(total, total, "完成")
    if missed:
        notes.append(f"有 {missed} 張特色圖片的圖檔下載不了，這次先略過；下次尋找時會再試。")
    if unfollowed:
        notes.append(f"搜尋結果裡有 {unfollowed} 個網址是搜尋引擎的暫時轉址，而且解不開，那幾筆沒有收進來。")
    return {"found": images + links, "images": images, "links": links, "unverified": unverified, "dropped": dropped, "missed": missed,
            "unfollowed": unfollowed, "tokens": tokens, "notes": notes[:4]}  # fmt: skip


# ----------------------------------------------------------------------- state


def _row(r) -> dict:
    d = dict(r)
    d["commentary"] = json.loads(d["commentary"]) if d["commentary"] else {"summary": "", "quote": "", "quote_by": "", "raw": ""}
    d["lessons"] = json.loads(d["lessons"]) if d["lessons"] else []
    d["has_image"] = bool(d.pop("image"))
    d["verified"] = None if d["verified"] is None else bool(d["verified"])
    return d


def listing(ctx: Ctx) -> dict:
    rows = [_row(r) for r in ctx.db.all("SELECT * FROM masters WHERE status != 'rejected' ORDER BY (kind != 'image'), id DESC")]
    studies = []
    for r in ctx.db.all("SELECT * FROM master_studies ORDER BY id DESC LIMIT 20"):
        studies.append({"id": r["id"], "created_at": r["created_at"], "master_ids": json.loads(r["master_ids"]), **json.loads(r["data"])})
    return {"candidates": [r for r in rows if r["status"] == "candidate"], "kept": [r for r in rows if r["status"] == "kept"], "studies": studies,
            "picks": ctx.db.val("SELECT COUNT(*) FROM photos WHERE flag='pick' AND error IS NULL"),
            "knowledge": notebook.current(ctx, "judge")["id"]}  # fmt: skip


def image_path(ctx: Ctx, mid: int):
    r = ctx.db.one("SELECT image FROM masters WHERE id=?", (mid,))
    if r is None or not r["image"]:
        raise KeyError(mid)
    return ctx.home / "masters" / r["image"]


def decide(ctx: Ctx, mid: int, status: str) -> None:
    """Keep a candidate, or turn it down. A picture that is turned down is deleted; its address is remembered so it is not offered again."""
    if status not in ("kept", "rejected", "candidate"):
        raise ValueError(status)
    r = ctx.db.one("SELECT image FROM masters WHERE id=?", (mid,))
    if r is None:
        raise KeyError(mid)
    if status == "rejected" and r["image"]:
        (ctx.home / "masters" / r["image"]).unlink(missing_ok=True)
        ctx.db.run("UPDATE masters SET image=NULL WHERE id=?", (mid,))
    ctx.db.run("UPDATE masters SET status=? WHERE id=?", (status, mid))


# ----------------------------------------------------------------------- study

LESSON_SCHEMA = {
    "type": "object",
    "properties": {"lessons": {"type": "array", "items": seminar.ADVICE_SCHEMA["properties"]["rules"]["items"]}},
    "required": ["lessons"],
}


def _lessons_local(ctx: Ctx, vlm, r: dict, said: str) -> list[dict]:
    """What can be learned from a work's commentary, worked out on this machine and kept with the work."""
    try:
        d = vlm.chat_json(
            "你是攝影評審，正在讀別的評審對一件作品的討論。只輸出 JSON。",
            f"作品《{r['title']}》的評審討論（可能是英文）：\n{said}\n\n請從這段討論整理出 1～2 條你以後評照片時用得上的原則，寫在 lessons。\n"
            + seminar.RULE_ASK.split("\n", 1)[1], None, LESSON_SCHEMA, max_tokens=600)  # fmt: skip
    except local_vlm.LocalModelError:
        return []
    got = seminar._offered(d.get("lessons"))[:2]
    if got:
        ctx.db.run("UPDATE masters SET lessons=? WHERE id=?", (json.dumps(got, ensure_ascii=False), r["id"]))
    return got


def study(ctx: Ctx, ids: list[int] | None = None, n: int = STUDY_DEFAULT, progress=lambda done, total, msg: None,
          cancelled=lambda: False) -> dict:  # fmt: skip
    """The on-device model studies kept works: it critiques each picture, reads the experts, and adds to its notebook. No tokens."""
    q = "SELECT * FROM masters WHERE status='kept'" + (f" AND id IN ({','.join('?' * len(ids))})" if ids else "") + " ORDER BY studied, (kind != 'image'), id"
    rows = [_row(r) | {"file": r["image"]} for r in ctx.db.all(q, tuple(ids or ()))][: max(1, min(n, STUDY_MAX))]
    rows = [r for r in rows if r["lessons"] or r["commentary"]["summary"] or r["commentary"]["raw"]]
    if not rows:
        raise ValueError("還沒有可以研習的作品。請先收錄幾件附有評論的作品。")
    vlm = local_vlm.LocalVLM(ctx.settings.local, role="judge")
    before = notebook.current(ctx, "judge")
    last = ctx.db.one("SELECT photo_ids FROM seminars ORDER BY id DESC LIMIT 1")
    total = len(rows) + 1 + (len(json.loads(last["photo_ids"])) if last else 0)
    done = 0

    def step(msg: str) -> bool:
        nonlocal done
        if cancelled():
            return False
        progress(min(done, total - 1), total, msg)
        done += 1
        return True

    read, offered, mine = [], [], {}
    for r in rows:
        if not step(f"地端模型研讀《{r['title'][:20]}》"):
            return {"cancelled": True}
        c = r["commentary"]
        own = ""
        if r["file"] and (ctx.home / "masters" / r["file"]).exists():
            try:
                with Image.open(ctx.home / "masters" / r["file"]) as im:
                    data = imaging.jpeg_bytes(imaging.resized(im.convert("RGB"), ctx.settings.local.image_px), 88)
                d = vlm.chat_json(seminar.CRITIC + seminar.guide(ctx) + "\n只輸出 JSON。", "請評價這張照片：\n" + seminar.ASK, [data], seminar._item(), max_tokens=700)
                mine[r["id"]] = seminar._clean(d)
                own = f"你自己看這張照片時的評價：{seminar._say(mine[r['id']])}\n"
            except (local_vlm.LocalModelError, OSError):
                pass
        said = c["summary"] or c["raw"][:600]
        if not r["lessons"] and said:
            r["lessons"] = _lessons_local(ctx, vlm, r, said)
        read.append(f"作品《{r['title']}》（{r['source'] or '出處不明'}，{r['author'] or '作者不明'}）\n{own}專家的評論：{said}"
                    + (f"\n原話：「{c['quote']}」——{c['quote_by']}" if c["quote"] else ""))  # fmt: skip
        for x in r["lessons"]:
            if x["text"] not in {o["text"] for o in offered} and len(offered) < seminar.MAX_ADD:
                offered.append(x)
    if not offered:
        raise ValueError("地端模型沒能從這幾件作品的評論整理出可以學的原則。可以換幾件評論比較完整的作品再試。")
    if not step("地端模型把學到的寫進筆記"):
        return {"cancelled": True}
    advice = {"summary": "", "did_well": [], "habits": [], "rules": offered}
    reflection, add, revise, by = seminar.reflect(
        vlm, "評審", advice, before["rules"],
        read="下面是幾件公認的好作品，以及專家對它們的評論。有圖的幾件你剛才已經自己評過一次，請對照專家看到、而你沒有看到的地方。\n\n" + "\n\n".join(read))
    rules, added, revised = notebook.amend(before["rules"], add, revise, None)
    after = notebook.save(ctx, rules, reflection, "masters" if by == "local" else "teacher", None, "judge")

    # the notebook changed without a seminar, so it is checked against the last one: same photos, same panel conclusions
    check = seminar.recheck(ctx, vlm, lambda: step("複習：用上一場研習的照片確認筆記沒有變差"))
    if cancelled():  # stopped during the check: the notebook goes back to what it was
        notebook.activate(ctx, before["id"], "judge")
        return {"cancelled": True}
    adopted = True
    if check and check["verdict"] == "worse":
        notebook.activate(ctx, before["id"], "judge")
        adopted = False
    ctx.db.run(f"UPDATE masters SET studied = studied + 1 WHERE id IN ({','.join('?' * len(rows))})", tuple(r["id"] for r in rows))
    data = {"titles": [r["title"] for r in rows], "own": {str(k): v for k, v in mine.items()}, "reflection": reflection, "written_by": by,
            "added": added, "revised": revised, "check": check, "adopted": adopted, "knowledge_before": before["id"], "knowledge_after": after["id"],
            "local_model": vlm.model}  # fmt: skip
    cur = ctx.db.run("INSERT INTO master_studies(created_at, master_ids, data) VALUES (?,?,?)",
                     (time.time(), json.dumps([r["id"] for r in rows]), json.dumps(data, ensure_ascii=False)))  # fmt: skip
    progress(total, total, "完成")
    return {"id": cur.lastrowid, "works": len(rows), "viewed": len(mine), "added": len(added), "revised": len(revised), "rules": len(rules),
            "verdict": (check or {}).get("verdict"), "adopted": adopted, "tokens": 0}  # fmt: skip
