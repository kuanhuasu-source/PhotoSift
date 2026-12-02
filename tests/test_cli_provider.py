"""The subscription route: PhotoSift drives the vendor's command-line tool.

The real tools need a logged-in account, so these tests use small stand-in
programs that accept the same arguments and print the same shapes of output.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from photosift import cloud, config, contest
from photosift.cloud import CloudError, Img
from photosift.cloud import cli as cli_mod
from photosift.server import create_app

from .test_server import analyse, wait

FAKER = r'''
import json, os, re, sys

def fake(spec, ids):
    t = spec.get("type")
    if t == "object":
        return {k: fake(v, ids) for k, v in spec["properties"].items()}
    if t == "array":
        item = spec["items"]
        if item.get("type") == "object" and "id" in item.get("properties", {}):
            return [dict(fake(item, ids), id=i) for i in ids]
        if item.get("type") == "object" and "no" in item.get("properties", {}):
            return [dict(fake(item, ids), no=k) for k in (1, 2, 3)]  # numbers on a contact sheet
        return [fake(item, ids), fake(item, ids), fake(item, ids)]
    if t == "integer":
        return 6
    if t == "boolean":
        return True
    return spec["enum"][0] if "enum" in spec else "測試"

def record(**kw):
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps(kw, ensure_ascii=False) + "\n")
'''

FAKE_CLAUDE = FAKER + r'''
argv = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
if argv[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": mode != "loggedout", "subscriptionType": "ultra"}))
    sys.exit(0 if mode != "loggedout" else 1)
prompt = sys.stdin.read()
def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None
jpegs = sorted(f for f in os.listdir(".") if f.endswith(".jpg"))
assert all(open(f, "rb").read(2) == b"\xff\xd8" for f in jpegs)
record(tool="claude", argv=argv, prompt=prompt, files=jpegs, cwd=os.getcwd(),
       api_key_visible="ANTHROPIC_API_KEY" in os.environ)
if mode == "garbage":
    print("Something went wrong before any JSON"); sys.exit(0)
if mode == "error":
    print(json.dumps({"type": "result", "is_error": True, "result": "Invalid API key · Please run /login"})); sys.exit(1)
ids = [int(x) for x in re.findall(r"照片編號 (\d+)", prompt)]
data = fake(json.loads(opt("--json-schema")), ids)
out = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
       "usage": {"input_tokens": 1200, "cache_read_input_tokens": 300, "output_tokens": 150},
       "modelUsage": {"claude-opus-5-5": {}}}
if mode == "noschema":
    out["result"] = json.dumps(data, ensure_ascii=False)
else:
    out["result"] = ""; out["structured_output"] = data
print("warning: something harmless")
print(json.dumps(out, ensure_ascii=False))
'''

FAKE_CODEX = FAKER + r'''
argv = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
if argv[:2] == ["login", "status"]:
    print("Logged in using ChatGPT" if mode != "loggedout" else "Not logged in")
    sys.exit(0 if mode != "loggedout" else 1)
assert argv[0] == "exec"
prompt = sys.stdin.read()
images = [argv[i + 1] for i, a in enumerate(argv) if a == "-i"]
assert all(open(f, "rb").read(2) == b"\xff\xd8" for f in images)
schema = json.load(open(argv[argv.index("--output-schema") + 1], encoding="utf-8"))
record(tool="codex", argv=argv, prompt=prompt, images=[os.path.basename(f) for f in images],
       api_key_visible="OPENAI_API_KEY" in os.environ)
if mode == "error":
    sys.stderr.write("ERROR: not logged in\n"); sys.exit(1)
ids = [int(x) for x in re.findall(r"照片編號 (\d+)", prompt)]
with open(argv[argv.index("-o") + 1], "w", encoding="utf-8") as f:
    json.dump(fake(schema, ids), f, ensure_ascii=False)
print(json.dumps({"type": "thread.started"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 900, "cached_input_tokens": 0, "output_tokens": 80}}))
'''

FAKE_GEMINI = FAKER + r'''
argv = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
if argv == ["--version"]:
    print("0.71.1"); sys.exit(0)
prompt = sys.stdin.read()
named = re.findall(r"@(\S+\.jpg)", prompt)
assert all(open(f, "rb").read(2) == b"\xff\xd8" for f in named)  # every photo named in the prompt is in the folder
record(tool="gemini", argv=argv, prompt=prompt, files=named, cwd=os.getcwd(), api_key_visible="GEMINI_API_KEY" in os.environ)
if mode == "error":
    print(json.dumps({"error": {"type": "Error", "message": "Please set an Auth method", "code": 41}})); sys.exit(41)
if "JSON Schema：" not in prompt:  # a web search: prose comes back, with the addresses the tool found
    print(json.dumps({"session_id": "s", "response": "" if mode == "empty" else "1. Falls at dawn - https://contest.example.org/winners/falls\nThe judge said: silky water.",
        "stats": {"models": {"gemini-3.8-flash": {"tokens": {"prompt": 52000, "candidates": 700, "thoughts": 900}}}, "tools": {"totalCalls": 3}}}))
    sys.exit(0)
schema = json.loads(prompt[prompt.index("JSON Schema：") + len("JSON Schema："):])
ids = [int(x) for x in re.findall(r"照片編號 (\d+)", prompt)]
data = fake(schema, ids)
if mode == "partial":
    data.pop("score")
text = json.dumps(data, ensure_ascii=False)
if mode != "bare":
    text = "好的，這是我的回答：\n```json\n" + text + "\n```"
sys.stderr.write("Warning: 256-color support not detected.\n")
print(json.dumps({"session_id": "s", "response": "not json at all" if mode == "garbage" else text, "stats": {"models": {
    "gemini-3.8-flash": {"tokens": {"input": 300, "prompt": 24000, "candidates": 120, "total": 24500, "cached": 0, "thoughts": 380, "tool": 0}},
    "gemini-3.5-flash-lite": {"tokens": {"input": 50, "prompt": 900, "candidates": 10, "total": 910, "cached": 0, "thoughts": 0, "tool": 0}}}}},
    ensure_ascii=False, indent=2))
'''

FAKE_AGY = FAKER + r'''
argv = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
if argv == ["--version"]:
    print("1.5.19"); sys.exit(0)
if argv[:1] == ["models"]:
    assert argv[1:] == ["--output-format", "json"]
    print(json.dumps([{"slug": "gemini-4-argon", "display_name": "Gemini 4 Argon"}, {"slug": "gemini-3.8-flash"}])); sys.exit(0)
assert argv[0] == "-p" and sys.stdin.read() == ""  # the whole prompt is one argument; nothing is piped in
prompt = argv[1]
paths = re.findall(r"檔案 (\S+\.jpg)", prompt)
assert all(os.path.isabs(f) and open(f, "rb").read(2) == b"\xff\xd8" for f in paths)  # full paths to real files
record(tool="agy", argv=["-p", "<prompt>"] + argv[2:], prompt=prompt, files=[os.path.basename(f) for f in paths],
       cwd=os.getcwd(), api_key_visible="GEMINI_API_KEY" in os.environ or "GOOGLE_API_KEY" in os.environ)
if mode == "noeffort" and "--effort" in argv:  # as Antigravity CLI 1.5 answered for a model with no thinking levels
    m = argv[argv.index("--model") + 1]; e = argv[argv.index("--effort") + 1]
    sys.stderr.write(f'error: invalid model selection (--model "{m}" --effort "{e}"): --effort is not supported for model "{m}"\n'); sys.exit(2)
if mode == "badmodel":
    sys.stderr.write('error: invalid model selection (--model "gemini-9"): unknown model\n'); sys.exit(2)
if mode == "loggedout":
    sys.stderr.write("error: Sign in once with the Antigravity CLI on this machine (agy), or configure GEMINI_API_KEY "
                     "or Application Default Credentials, then try again.\n"); sys.exit(1)
if mode == "error":
    sys.stderr.write("[agy] retrying\n" + 'AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": true, '
                     '"message": "quota exceeded for this model"}\n')
    print(json.dumps({"conversation_id": "c1", "status": "ERROR", "response": "partial", "num_turns": 1, "usage": {}})); sys.exit(3)
schema = json.loads(prompt[prompt.index("JSON Schema：") + len("JSON Schema："):])
ids = [int(x) for x in re.findall(r"照片編號 (\d+)", prompt)]
data = fake(schema, ids)
out = {"conversation_id": "c1", "status": "SUCCESS", "duration_seconds": 12.5, "num_turns": 1,
       "usage": {"input_tokens": 2100, "output_tokens": 240, "cache_read_tokens": 400, "total_tokens": 3100}}
if mode == "structured":
    out["structured_output"] = data; out["response"] = "done"
elif mode == "denied":
    out["response"] = "我沒辦法打開這些檔案。"; out["denied_actions"] = [{"tool": "view_file", "path": "photo_3.jpg"}]
elif mode == "cutoff":
    out["response"] = json.dumps(data)[:12]; out["finished_reason"] = "print_timeout"
else:
    out["response"] = "```json\n" + json.dumps(data, ensure_ascii=False) + "\n```"
print(json.dumps(out, ensure_ascii=False))
'''

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SCHEMA = {
    "type": "object",
    "properties": {"caption": {"type": "string"}, "score": {"type": "integer"}},
    "required": ["caption", "score"],
    "additionalProperties": False,
}


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Stand-in `claude`, `codex` and `gemini` programs, plus a log of how they were called."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("claude", FAKE_CLAUDE), ("codex", FAKE_CODEX), ("gemini", FAKE_GEMINI), ("agy", FAKE_AGY)):
        f = bin_dir / name
        f.write_text(f"#!{sys.executable}\n# -*- coding: utf-8 -*-\n{body}", "utf-8")
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")

    class Tools:
        claude, codex, gemini, agy = (str(bin_dir / n) for n in ("claude", "codex", "gemini", "agy"))

        @staticmethod
        def calls():
            return [json.loads(x) for x in log.read_text("utf-8").splitlines()] if log.exists() else []

    return Tools


def test_find_cli(tools, monkeypatch, tmp_path):
    assert cli_mod.find_cli("claude", tools.claude) == tools.claude
    assert cli_mod.find_cli("claude", str(tmp_path / "missing")) is None
    monkeypatch.setenv("PATH", str(Path(tools.claude).parent))
    assert cli_mod.find_cli("openai") == tools.codex  # "openai" means the codex program
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(cli_mod, "SEARCH_DIRS", [str(Path(tools.claude).parent)])
    assert cli_mod.find_cli("claude") == tools.claude  # found even with the bare PATH of a Dock-launched app
    monkeypatch.setattr(cli_mod, "SEARCH_DIRS", [])
    assert cli_mod.find_cli("claude") is None


def test_claude_cli_reads_photos_as_files(tools, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-used")
    p = cli_mod.ClaudeCLIProvider(model="opus", path=tools.claude)
    res = p.generate(system="你是評審", parts=["說明", "照片編號 12：", Img(JPEG), "照片編號 7：", Img(JPEG)], schema=SCHEMA)
    assert res.data == {"caption": "測試", "score": 6}
    assert res.images == 2 and res.input_tokens == 1500 and res.output_tokens == 150
    assert res.model == "claude-opus-5-5（訂閱）"
    call = tools.calls()[0]
    a = call["argv"]
    assert a[0] == "-p" and a[a.index("--output-format") + 1] == "json" and a[a.index("--model") + 1] == "opus"
    assert json.loads(a[a.index("--json-schema") + 1]) == SCHEMA and a[a.index("--system-prompt") + 1] == "你是評審"
    assert a[a.index("--tools") + 1] == "Read" and "--no-session-persistence" in a  # nothing but reading files
    assert call["files"] == ["photo_12.jpg", "photo_7.jpg"]  # file name carries the photo number
    assert "photo_12.jpg" in call["prompt"] and "photo_7.jpg" in call["prompt"] and "Read" in call["prompt"]
    assert call["api_key_visible"] is False  # the subscription login is used, not a pay-per-token key
    assert not Path(call["cwd"]).exists()  # the temporary copies are gone afterwards


def test_claude_cli_text_only_gets_no_tools(tools):
    cli_mod.ClaudeCLIProvider(path=tools.claude).generate(system="s", parts=["只有文字"], schema=SCHEMA)
    a = tools.calls()[0]["argv"]
    assert a[a.index("--tools") + 1] == "" and "--model" not in a and "--allowedTools" not in a


def test_claude_cli_failures_are_explained(tools, monkeypatch, tmp_path):
    p = cli_mod.ClaudeCLIProvider(path=tools.claude)
    monkeypatch.setenv("FAKE_MODE", "error")
    with pytest.raises(CloudError, match="/login"):
        p.generate(system="s", parts=["x"], schema=SCHEMA)
    monkeypatch.setenv("FAKE_MODE", "garbage")
    with pytest.raises(CloudError, match="沒有回傳結果"):
        p.generate(system="s", parts=["x"], schema=SCHEMA)
    monkeypatch.setenv("FAKE_MODE", "noschema")  # older builds: JSON arrives as text
    assert p.generate(system="s", parts=["x"], schema=SCHEMA).data["score"] == 6
    with pytest.raises(CloudError, match="找不到 claude"):
        cli_mod.ClaudeCLIProvider(path=str(tmp_path / "nope")).generate(system="s", parts=["x"], schema=SCHEMA)


def test_codex_cli_attaches_images(tools, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-be-used")
    p = cli_mod.CodexCLIProvider(model="", path=tools.codex)
    res = p.generate(system="你是評審", parts=["照片編號 3：", Img(JPEG), "請評分"], schema=SCHEMA)
    assert res.data == {"caption": "測試", "score": 6} and res.images == 1
    assert (res.input_tokens, res.output_tokens) == (900, 80) and res.model == "codex（訂閱）"
    call = tools.calls()[0]
    a = call["argv"]
    assert a[0] == "exec" and a[a.index("-s") + 1] == "read-only" and "--skip-git-repo-check" in a and "-m" not in a
    assert call["images"] == ["photo_3.jpg"] and a[-2:] == ["--color", "never"]  # prompt comes on stdin, not as an argument
    assert call["prompt"].startswith("你是評審") and "請評分" in call["prompt"]
    assert call["api_key_visible"] is False
    monkeypatch.setenv("FAKE_MODE", "error")
    with pytest.raises(CloudError, match="codex login"):
        p.generate(system="s", parts=["x"], schema=SCHEMA)


def test_gemini_cli_can_search_the_web(tools, monkeypatch):
    p = cli_mod.GeminiCLIProvider(model="gemini-3.8-flash", path=tools.gemini)
    text, res = p.search("Find pieces about photographs of this subject: waterfall forest.")
    assert "https://contest.example.org/winners/falls" in text and (res.input_tokens, res.output_tokens, res.images) == (52000, 1600, 0)
    call = tools.calls()[-1]
    a = call["argv"]
    assert a[a.index("--approval-mode") + 1] == "plan" and a[a.index("-o") + 1] == "json" and "--yolo" not in a  # read-only: it may search, not change things
    assert "waterfall forest" in call["prompt"] and "at most 3 searches" in call["prompt"] and call["files"] == []
    assert "photosift-" in call["cwd"] and not os.path.exists(call["cwd"])  # an empty folder of its own, gone afterwards
    monkeypatch.setenv("FAKE_MODE", "empty")
    with pytest.raises(CloudError, match="沒有找到任何東西"):
        p.search("x")
    monkeypatch.setenv("FAKE_MODE", "error")
    with pytest.raises(CloudError, match="Please set an Auth method"):
        p.search("x")


def test_gemini_cli_names_photos_in_the_prompt(tools, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "a-key-the-tool-may-use")
    p = cli_mod.GeminiCLIProvider(model="gemini-3.8-flash", path=tools.gemini, effort="high")
    res = p.generate(system="你是評審", parts=["說明", "照片編號 12：", Img(JPEG), "照片編號 7：", Img(JPEG), "請評分"], schema=SCHEMA)
    assert res.data == {"caption": "測試", "score": 6} and res.images == 2  # read out of a fenced, chatty answer
    assert (res.input_tokens, res.output_tokens) == (24900, 510) and res.model == "gemini-3.8-flash（命令列）"  # thinking counts as output
    call = tools.calls()[0]
    a = call["argv"]
    assert a[0] == "-p" and a[a.index("-o") + 1] == "json" and a[a.index("--approval-mode") + 1] == "plan" and "--skip-trust" in a
    assert a[a.index("-m") + 1] == "gemini-3.8-flash" and p.effort == ""  # the tool has no effort setting, so none is claimed
    assert call["files"] == ["photo_12.jpg", "photo_7.jpg"] and call["prompt"].startswith("你是評審")
    assert json.loads(call["prompt"][call["prompt"].index("JSON Schema：") + len("JSON Schema：") :]) == SCHEMA
    assert call["api_key_visible"] is True  # unlike the other two, a key is one of the ways this tool signs in
    assert not Path(call["cwd"]).exists()
    monkeypatch.setenv("FAKE_MODE", "bare")
    assert cli_mod.GeminiCLIProvider(path=tools.gemini).generate(system="s", parts=["x"], schema=SCHEMA).data["score"] == 6
    assert "-m" not in tools.calls()[-1]["argv"]
    for mode, message in (("error", "Please set an Auth method"), ("garbage", "符合格式"), ("partial", "缺少必要的欄位")):
        monkeypatch.setenv("FAKE_MODE", mode)
        with pytest.raises(CloudError, match=message):
            p.generate(system="s", parts=["x"], schema=SCHEMA)
    with pytest.raises(CloudError, match="找不到 gemini"):
        cli_mod.GeminiCLIProvider(path="/nonexistent/gemini").generate(system="s", parts=["x"], schema=SCHEMA)


def test_antigravity_cli_refers_to_photos_by_path(tools, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "a-key-that-would-bypass-the-subscription")
    p = cli_mod.AntigravityCLIProvider(model="gemini-4-argon", path=tools.agy, effort="high")
    res = p.generate(system="你是評審", parts=["說明", "照片編號 12：", Img(JPEG), "照片編號 7：", Img(JPEG), "請評分"], schema=SCHEMA)
    assert res.data == {"caption": "測試", "score": 6} and res.images == 2
    # cached input counts as input; thinking is in the total but not in the output figure, so it is added there
    assert (res.input_tokens, res.output_tokens) == (2500, 600) and res.model == "gemini-4-argon（訂閱）"
    call = tools.calls()[0]
    a = call["argv"]
    assert a[:2] == ["-p", "<prompt>"] and a[a.index("--output-format") + 1] == "json"
    assert a[a.index("--mode") + 1] == "default" and "--disable-slash-commands" in a  # asks before edits: refused when nobody is there
    assert a[a.index("--print-timeout") + 1] == "14m" and a[a.index("--model") + 1] == "gemini-4-argon" and a[a.index("--effort") + 1] == "high"
    assert "--dangerously-skip-permissions" not in a and "--json-schema" not in a
    assert call["files"] == ["photo_12.jpg", "photo_7.jpg"] and call["prompt"].startswith("你是評審") and "檢視檔案" in call["prompt"]
    assert call["api_key_visible"] is False  # with a key it would bill the key instead of the Google AI subscription
    assert not Path(call["cwd"]).exists()

    plain = cli_mod.AntigravityCLIProvider(path=tools.agy)
    assert plain.generate(system="s", parts=["只有文字"], schema=SCHEMA).model == "agy 預設模型（訂閱）"
    a = tools.calls()[-1]["argv"]
    assert "--model" not in a and "--effort" not in a and "檢視檔案" not in tools.calls()[-1]["prompt"]
    monkeypatch.setenv("FAKE_MODE", "structured")  # a build that returns the object itself is read too
    assert plain.generate(system="s", parts=["x"], schema=SCHEMA).data["score"] == 6
    for mode, message in (("loggedout", "Sign in once.*用訂閱 Google AI Pro"), ("error", "quota exceeded for this model.*用量可能到上限"),
                          ("badmodel", "unknown model.*換一個型號"),
                          ("denied", "沒有被允許.*view_file"), ("cutoff", "沒有答完.*print_timeout")):  # fmt: skip
        monkeypatch.setenv("FAKE_MODE", mode)
        with pytest.raises(CloudError, match=message):
            plain.generate(system="s", parts=["照片編號 3：", Img(JPEG)], schema=SCHEMA)
    monkeypatch.setenv("FAKE_MODE", "badmodel")
    with pytest.raises(CloudError) as e:
        plain.generate(system="s", parts=["x"], schema=SCHEMA)
    assert "登入" not in str(e.value)  # a wrong model is not a sign-in problem, and is not called one

    # a model that takes no thinking level: the run is asked again without one, and the model is remembered
    cli_mod.AntigravityCLIProvider.no_effort.clear()
    monkeypatch.setenv("FAKE_MODE", "noeffort")
    argon = cli_mod.AntigravityCLIProvider(model="gemini-4-argon", path=tools.agy, effort="medium")
    n = len(tools.calls())
    assert argon.generate(system="s", parts=["x"], schema=SCHEMA).data["score"] == 6
    tried = [c["argv"] for c in tools.calls()[n:]]
    assert len(tried) == 2 and "--effort" in tried[0] and "--effort" not in tried[1] and "gemini-4-argon" in tried[1]
    assert argon.generate(system="s", parts=["x"], schema=SCHEMA).data["score"] == 6 and len(tools.calls()) == n + 3  # straight away next time
    assert "gemini-4-argon" in cli_mod.AntigravityCLIProvider.no_effort
    cli_mod.AntigravityCLIProvider.no_effort.clear()
    monkeypatch.setenv("FAKE_MODE", "ok")
    n = len(tools.calls())
    with pytest.raises(CloudError, match="太長"):  # one argument has a size limit, so this is caught before the tool runs
        plain.generate(system="s", parts=["長" * 50_000], schema=SCHEMA)
    assert len(tools.calls()) == n
    with pytest.raises(CloudError, match="找不到 agy"):
        cli_mod.AntigravityCLIProvider(path="/nonexistent/agy").generate(system="s", parts=["x"], schema=SCHEMA)
    assert plain.list_models() == ["gemini-4-argon", "gemini-3.8-flash"]
    assert cli_mod._model_names("Available models:\n- gemini-4-argon\tGemini 4 Argon\n* gemini-3.8-flash\n") == ["gemini-4-argon", "gemini-3.8-flash"]


def test_effort_is_passed_to_the_tools(tools):
    cli_mod.ClaudeCLIProvider(path=tools.claude, effort="xhigh").generate(system="s", parts=["x"], schema=SCHEMA)
    a = tools.calls()[-1]["argv"]
    assert a[a.index("--effort") + 1] == "xhigh"
    cli_mod.CodexCLIProvider(path=tools.codex, effort="high").generate(system="s", parts=["照片編號 3：", Img(JPEG)], schema=SCHEMA)
    a = tools.calls()[-1]["argv"]
    assert a[a.index("-c") + 1] == 'model_reasoning_effort="high"' and a.index("-c") < a.index("-i") and a[-2:] == ["--color", "never"]
    cli_mod.ClaudeCLIProvider(path=tools.claude).generate(system="s", parts=["x"], schema=SCHEMA)
    cli_mod.CodexCLIProvider(path=tools.codex).generate(system="s", parts=["x"], schema=SCHEMA)
    assert "--effort" not in tools.calls()[-2]["argv"] and "-c" not in tools.calls()[-1]["argv"]  # empty: the tool's own default


def test_login_status(tools, monkeypatch):
    s = cli_mod.cli_status("claude", tools.claude)
    assert s["found"] == tools.claude and s["logged_in"] is True and "ultra" in s["detail"]
    assert cli_mod.cli_status("openai", tools.codex)["logged_in"] is True
    monkeypatch.setenv("FAKE_MODE", "loggedout")
    assert cli_mod.cli_status("claude", tools.claude)["logged_in"] is False
    assert cli_mod.cli_status("openai", tools.codex)["logged_in"] is False
    missing = cli_mod.cli_status("claude", "/nonexistent/claude")
    assert missing["found"] is None and "claude" in missing["detail"]
    g = cli_mod.cli_status("gemini", tools.gemini)  # it cannot report its login, so that is left unknown
    assert g["found"] == tools.gemini and g["logged_in"] is None and "0.71.1" in g["detail"]
    y = cli_mod.cli_status("agy", tools.agy)
    assert y["found"] == tools.agy and y["logged_in"] is None and "1.5.19" in y["detail"] and "Google AI Pro" in y["hint"]


def test_provider_choice_follows_settings(tools):
    s = config.Settings()
    assert type(cloud.get_provider(s, "claude")).__name__ == "ClaudeProvider"
    assert type(cloud.get_provider(s, "gemini")).__name__ == "GeminiProvider"
    s.cloud.access["claude"] = "cli"
    s.cloud.access["gemini"] = "cli"
    s.cloud.efforts["claude"] = "high"
    claude = cloud.get_provider(s, "claude")
    assert type(claude).__name__ == "ClaudeCLIProvider" and claude.effort == "high"
    assert type(cloud.get_provider(s, "gemini")).__name__ == "GeminiCLIProvider"
    # a seminar's panel names each teacher in full, whatever the provider in use is set to
    assert type(cloud.build(s, {"provider": "claude", "access": "api", "model": "claude-sonnet-5-5"})).__name__ == "ClaudeProvider"
    # Gemini has a second tool, for Google AI subscriptions, with its own path and model
    s.cloud.access["gemini"] = "agy"
    s.cloud.cli_models.update(gemini="gemini-3.8-flash", agy="gemini-4-argon")
    s.cloud.cli_paths["agy"] = tools.agy
    agy = cloud.get_provider(s, "gemini")
    assert type(agy).__name__ == "AntigravityCLIProvider" and (agy.model, agy.path) == ("gemini-4-argon", tools.agy)
    assert cloud.via_cli(s, "gemini") and cloud.ready(s, cloud.spec_of(s, {"provider": "gemini"}))
    assert cloud.spec_of(s, {"provider": "gemini", "access": "agy", "effort": "xhigh"})["effort"] == "xhigh"
    assert cloud.spec_of(s, {"provider": "openai", "access": "agy"})["access"] == "api"  # only Gemini has it
    s.cloud.access["claude"] = "agy"  # nonsense in a settings file falls back to the API
    assert type(cloud.get_provider(s, "claude")).__name__ == "ClaudeProvider"
    assert cloud.describe(cloud.spec_of(s, {"provider": "gemini"})) == "Gemini・gemini-4-argon・Antigravity"
    s.cloud.access["openai"] = "cli"
    assert type(cloud.get_provider(s, "openai")).__name__ == "CodexCLIProvider"


def test_connection_test_can_name_a_panel_member(ctx, tools):
    """Settings can try one teacher of a seminar's panel without making it the provider in use."""
    ctx.settings.cloud.provider = "claude"
    ctx.settings.cloud.access["claude"] = "cli"
    ctx.settings.cloud.cli_paths.update(claude=tools.claude, gemini=tools.gemini, agy=tools.agy)
    with TestClient(create_app(ctx)) as client:
        t = client.post("/api/cloud/test", json={"spec": {"provider": "gemini", "access": "cli", "model": "gemini-3.8-flash"}}).json()
        assert t["ok"] and t["model"] == "gemini-3.8-flash（命令列）" and t["tokens"] == 24900 + 510
        assert t["image_ok"] is False  # the stand-in never names the colour: the reply says the picture was not seen
        assert client.post("/api/cloud/test").json()["model"].endswith("（訂閱）")  # no spec: the provider in use
        y = client.post("/api/cloud/test", json={"spec": {"provider": "gemini", "access": "agy", "model": ""}}).json()
        assert y["ok"] and y["model"] == "agy 預設模型（訂閱）"
        assert client.get("/api/cli/agy").json()["found"] == tools.agy
        st = client.get("/api/settings").json()
        assert st["access"]["gemini"] == ["api", "agy", "cli"] and st["efforts"]["gemini/agy"][-1] == "max"
    assert [c["tool"] for c in tools.calls()] == ["gemini", "claude", "agy"]
    assert [r["provider"] for r in ctx.db.all("SELECT provider FROM cloud_calls ORDER BY id")] == ["gemini", "claude", "gemini"]


def test_contest_runs_through_the_subscription_tool(ctx, library, tools, monkeypatch):
    """Coach, calibration and finals over HTTP with the command-line tool as the external model."""
    from photosift import local_vlm

    from .conftest import FakeVLM

    vlm = FakeVLM()
    monkeypatch.setattr(local_vlm, "LocalVLM", lambda *a, **k: vlm)
    ctx.settings.cloud.provider = "claude"
    ctx.settings.cloud.access["claude"] = "cli"
    ctx.settings.cloud.cli_paths["claude"] = tools.claude
    app = create_app(ctx)
    with TestClient(app) as client:
        client.library = library
        analyse(client)
        st = client.get("/api/status").json()["cloud"]
        assert st == {"provider": "claude", "label": "Claude", "via": "cli", "model": "", "has_key": True}
        assert client.get("/api/cli/claude").json()["logged_in"] is True
        assert client.get("/api/cli/gemini").json()["logged_in"] is None and client.get("/api/cli/nope").status_code == 404

        t = client.post("/api/cloud/test").json()
        assert t["ok"] and t["answer"] == {"colour": "測試", "ok": True} and t["model"].endswith("（訂閱）")

        cid = client.post("/api/contests", json={"name": "c", "theme": "旅途", "sizes": {"pool": 8, "calibration": 4, "finals": 3, "picks": 1}}).json()["id"]
        rubric = client.post(f"/api/contests/{cid}/coach", json={"use_cloud": True}).json()["rubric"]
        assert len(rubric["criteria"]) == 3 and rubric["source"].startswith("claude:")
        client.post(f"/api/contests/{cid}/local")
        wait(client)
        assert client.get(f"/api/contests/{cid}/outgoing/calibrate").json()["via"] == "cli"
        client.post(f"/api/contests/{cid}/calibrate")
        assert wait(client)["status"] == "done"
        client.post(f"/api/contests/{cid}/finals")
        assert wait(client)["status"] == "done"
        c = client.get(f"/api/contests/{cid}").json()
        assert c["scored_teacher"] == 4 and c["scored_final"] == 3 and len(c["summary"]["picks"]) == 1
        reused = c["summary"]["reused"]

    calls = [x for x in tools.calls() if x["tool"] == "claude"]
    with_photos = [x for x in calls if x["files"]]
    # test swatch, calibration photos, one contact sheet, finalists not already seen, one jury sheet
    assert sum(len(x["files"]) for x in with_photos) == 1 + 4 + 1 + (3 - reused) + 1
    assert all(x["api_key_visible"] is False for x in calls)
    usage = ctx.db.all("SELECT provider, model, purpose FROM cloud_calls ORDER BY id")
    assert {r["provider"] for r in usage} == {"claude"} and all(r["model"].endswith("（訂閱）") for r in usage)
    assert [r["purpose"] for r in usage][:2] == ["test", "coach"]
