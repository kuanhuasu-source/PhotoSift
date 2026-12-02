"""External models through the vendor's own command-line tool, signed in with a subscription.

Experimental. Instead of an API key, PhotoSift runs the official `claude`,
`codex`, `gemini` or `agy` program that the user has already set up, in its
non-interactive mode, and reads the JSON it prints. Photos are handed over as
files in a private temporary folder that is deleted afterwards.

Nothing here touches credentials: the tool uses its own stored login.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .. import local_vlm
from . import CloudError, CloudResult, Img, Part, Provider

TIMEOUT_S = 900
SEARCH_DIRS = ["~/.local/bin", "~/.claude/local", "/opt/homebrew/bin", "/usr/local/bin", "~/.npm-global/bin", "~/bin"]
# With one of these set the tool would bill an API account instead of using the subscription login.
# Gemini's tool is left alone: since June 2026 it has no consumer subscription to protect, and a key
# in the environment is one of the two ways it can be signed in at all.
# Antigravity CLI is the opposite case: with a key in the environment it bills that key and never signs in
# to the Google account, so the key is taken away to keep the run on the subscription.
STRIP_ENV = {"claude": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"], "codex": ["OPENAI_API_KEY"], "gemini": [],
             "agy": ["GEMINI_API_KEY", "GOOGLE_API_KEY"]}  # fmt: skip
PROGRAM = {"claude": "claude", "openai": "codex", "gemini": "gemini", "agy": "agy"}
LOGIN_HINT = {
    "claude": "請在終端機執行 claude，輸入 /login 用你的訂閱帳號登入。",
    "openai": "請在終端機執行 codex login，選擇用 ChatGPT 帳號登入。",
    "gemini": "請在終端機執行 gemini 完成登入（Gemini Code Assist 授權），或設定 GEMINI_API_KEY。",
    "agy": "請在終端機執行 agy，用訂閱 Google AI Pro 或 Ultra 的那個 Google 帳號登入一次。",
}
MAX_ARG_BYTES = 120_000  # a prompt passed as one argument: Linux refuses a single argument over 128 KiB


def find_cli(provider: str, override: str = "") -> str | None:
    """Full path of the tool. An app started from the Dock has a bare PATH, so common folders are searched too."""
    if override:
        p = Path(override).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    name = PROGRAM[provider]
    found = shutil.which(name)
    if found:
        return found
    for d in SEARCH_DIRS:
        p = Path(d).expanduser() / name
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def _env(kind: str, exe: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV[kind]}
    # node-based tools need their own folder (and the usual ones) on PATH to find `node`.
    extra = [str(Path(exe).parent), *(str(Path(d).expanduser()) for d in SEARCH_DIRS)]
    env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
    env["NO_COLOR"] = "1"
    return env


def _run(argv: list[str], *, cwd: str, env: dict, stdin: str, label: str, timeout: float = TIMEOUT_S):
    try:
        return subprocess.run(argv, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise CloudError(f"{label} 超過 {int(timeout // 60)} 分鐘沒有回應，已中止。可以減少一次送出的照片數量再試。") from e
    except OSError as e:
        raise CloudError(f"無法執行 {label}：{e}") from e


def cli_status(provider: str, override: str = "") -> dict:
    """Is the tool installed, and does it report being signed in?"""
    exe = find_cli(provider, override)
    if exe is None:
        return {"found": None, "logged_in": None, "detail": f"找不到 {PROGRAM[provider]} 指令。", "hint": LOGIN_HINT[provider]}
    if provider in ("gemini", "agy"):  # no command that reports the login is known, so only its presence is checked here
        try:
            r = subprocess.run([exe, "--version"], env=_env(provider, exe), capture_output=True, text=True, timeout=30)
            version = (r.stdout or r.stderr).strip().splitlines()[-1][:40] if (r.stdout or r.stderr).strip() else ""
        except (OSError, subprocess.TimeoutExpired):
            version = ""
        return {"found": exe, "logged_in": None, "detail": f"已安裝 {version}。它沒有回報登入狀態的指令，請按「測試連線」確認。", "hint": LOGIN_HINT[provider]}
    kind = "claude" if provider == "claude" else "codex"
    argv = [exe, "auth", "status"] if provider == "claude" else [exe, "login", "status"]
    try:
        r = subprocess.run(argv, env=_env(kind, exe), capture_output=True, text=True, timeout=20)
        text = (r.stdout or r.stderr).strip()
        logged_in = r.returncode == 0
        detail = text.splitlines()[0][:200] if text else ""
        try:  # `claude auth status` prints JSON
            info = json.loads(r.stdout)
            logged_in = bool(info.get("loggedIn", logged_in))
            detail = "已登入" + (f"（{info['subscriptionType']}）" if info.get("subscriptionType") else "") if logged_in else "尚未登入"
        except (json.JSONDecodeError, AttributeError):
            pass
    except (OSError, subprocess.TimeoutExpired):
        logged_in, detail = None, "無法確認登入狀態。"
    return {"found": exe, "logged_in": logged_in, "detail": detail, "hint": LOGIN_HINT[provider]}


def _split(parts: list[Part], folder: Path, mark: str = "〔第 {n} 張照片，檔案 {name}〕") -> tuple[str, list[Path]]:
    """Writes each image to `folder` and returns the prompt with a file reference where each image was.

    A photo introduced as "照片編號 12：" is saved as photo_12.jpg, so number and file cannot drift apart.
    """
    text: list[str] = []
    files: list[Path] = []
    for p in parts:
        if isinstance(p, Img):
            m = re.search(r"照片編號 (\d+)", text[-1]) if text else None
            f = folder / (f"photo_{m.group(1)}.jpg" if m else f"image_{len(files) + 1:02d}.jpg")
            f.write_bytes(p.data)
            files.append(f)
            text.append(mark.format(n=len(files), name=f.name, path=f))
        else:
            text.append(p)
    return "\n".join(text), files


class ClaudeCLIProvider(Provider):
    """`claude -p`: Claude Code's non-interactive mode. It reads the photos with its file-reading tool."""

    name = "claude"
    via = "cli"

    def __init__(self, model: str = "", path: str = "", effort: str = ""):
        self.model = model
        self.path = path
        self.effort = effort

    def _exe(self) -> str:
        exe = find_cli("claude", self.path)
        if exe is None:
            raise CloudError("找不到 claude 指令。請先安裝 Claude Code 並登入，或在設定裡填入它的完整路徑。")
        return exe

    def generate(self, *, system: str, parts: list[Part], schema: dict, max_tokens: int = 16000) -> CloudResult:
        exe = self._exe()
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix="photosift-") as tmp:
            prompt, files = _split(parts, Path(tmp))
            if files:
                prompt += (
                    "\n\n照片都在目前的資料夾裡。請先用 Read 工具把上面提到的每一個檔案都讀過，看完全部照片之後再回答。"
                    "不要讀取其他檔案，也不要執行任何指令。"
                )
            argv = [exe, "-p", "--output-format", "json", "--json-schema", json.dumps(schema, ensure_ascii=False),
                    "--system-prompt", system, "--no-session-persistence", "--strict-mcp-config"]  # fmt: skip
            if self.model:
                argv += ["--model", self.model]
            if self.effort:
                argv += ["--effort", self.effort]
            # Only the read tool, and only when there is something to read.
            argv += ["--tools", "Read", "--allowedTools", "Read"] if files else ["--tools", ""]
            r = _run(argv, cwd=tmp, env=_env("claude", exe), stdin=prompt, label="Claude Code")
        out = _last_json(r.stdout)
        if out is None:
            raise CloudError(f"Claude Code 沒有回傳結果：{_tail(r.stderr or r.stdout)}　{LOGIN_HINT['claude']}")
        if out.get("is_error") or r.returncode != 0:
            raise CloudError(f"Claude Code 回報錯誤：{_tail(str(out.get('result') or r.stderr))}　{LOGIN_HINT['claude']}")
        data = out.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = json.loads(out.get("result") or "")
            except (json.JSONDecodeError, TypeError) as e:
                raise CloudError("Claude Code 沒有回傳符合格式的 JSON。") from e
        u = out.get("usage") or {}
        tokens_in = sum(u.get(k, 0) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        models = list((out.get("modelUsage") or {}).keys())
        return CloudResult(
            data=data,
            input_tokens=tokens_in,
            output_tokens=u.get("output_tokens", 0) or 0,
            model=(models[0] if models else self.model or "claude") + "（訂閱）",
            seconds=time.time() - t0,
            images=len(files),
        )

    def list_models(self) -> list[str]:
        return ["opus", "sonnet", "fable", "haiku"]


class CodexCLIProvider(Provider):
    """`codex exec`: Codex's non-interactive mode, with photos attached as images."""

    name = "openai"
    via = "cli"

    def __init__(self, model: str = "", path: str = "", effort: str = ""):
        self.model = model
        self.path = path
        self.effort = effort

    def _exe(self) -> str:
        exe = find_cli("openai", self.path)
        if exe is None:
            raise CloudError("找不到 codex 指令。請先安裝 Codex CLI 並用 ChatGPT 帳號登入，或在設定裡填入它的完整路徑。")
        return exe

    def generate(self, *, system: str, parts: list[Part], schema: dict, max_tokens: int = 16000) -> CloudResult:
        exe = self._exe()
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix="photosift-") as tmp:
            folder = Path(tmp)
            prompt, files = _split(parts, folder)
            (folder / "schema.json").write_text(json.dumps(schema, ensure_ascii=False), "utf-8")
            answer = folder / "answer.json"
            argv = [exe, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-C", tmp,
                    "--output-schema", str(folder / "schema.json"), "-o", str(answer), "--json"]  # fmt: skip
            if self.model:
                argv += ["-m", self.model]
            if self.effort:  # there is no flag for it: a configuration override, whose value is read as TOML
                argv += ["-c", f'model_reasoning_effort="{self.effort}"']
            for f in files:
                argv += ["-i", str(f)]
            # `-i` takes several values, so a plain option goes last and the prompt comes in on stdin.
            argv += ["--color", "never"]
            attached = "\n\n照片已經依照上面的順序附在這則訊息裡。" if files else ""
            full = f"{system}\n\n{prompt}{attached}\n\n只回答問題本身，不需要執行任何指令或修改任何檔案。"
            r = _run(argv, cwd=tmp, env=_env("codex", exe), stdin=full, label="Codex")
            text = answer.read_text("utf-8") if answer.exists() else ""
        if r.returncode != 0 or not text.strip():
            raise CloudError(f"Codex 回報錯誤：{_tail(r.stderr or r.stdout)}　{LOGIN_HINT['openai']}")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise CloudError("Codex 沒有回傳符合格式的 JSON。") from e
        tokens_in = tokens_out = 0
        for line in r.stdout.splitlines():  # usage arrives as JSON lines; absent in some versions, so best effort
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            u = ev.get("usage") if isinstance(ev, dict) else None
            if isinstance(u, dict):
                tokens_in += (u.get("input_tokens") or 0)
                tokens_out += (u.get("output_tokens") or 0)
        return CloudResult(data=data, input_tokens=tokens_in, output_tokens=tokens_out,
                           model=(self.model or "codex") + "（訂閱）", seconds=time.time() - t0, images=len(files))  # fmt: skip

    def list_models(self) -> list[str]:
        return []


class GeminiCLIProvider(Provider):
    """`gemini -p`: Gemini CLI's non-interactive mode. Photos are named in the prompt as @file and read by the tool.

    The tool cannot be held to a JSON schema, so the schema goes into the prompt and the answer is parsed
    leniently. It also cannot be told how hard to think. Every call carries the tool's own instructions,
    ten thousand tokens of them and more, so this route costs far more than the API for the same photos.
    """

    name = "gemini"
    via = "cli"

    def __init__(self, model: str = "", path: str = "", effort: str = ""):
        self.model = model
        self.path = path
        self.effort = ""

    def _exe(self) -> str:
        exe = find_cli("gemini", self.path)
        if exe is None:
            raise CloudError("找不到 gemini 指令。請先安裝 Gemini CLI 並完成登入，或在設定裡填入它的完整路徑。")
        return exe

    def generate(self, *, system: str, parts: list[Part], schema: dict, max_tokens: int = 16000) -> CloudResult:
        exe = self._exe()
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix="photosift-") as tmp:
            prompt, files = _split(parts, Path(tmp), mark="〔第 {n} 張照片〕 @{name} ")
            full = (
                f"{system}\n\n{prompt}\n\n"
                "只回答問題本身，不要執行任何指令，也不要讀取上面沒有提到的檔案。\n"
                "回答必須是一個 JSON 物件，前後不要有任何其他文字，並且符合下面的 JSON Schema：\n"
                + json.dumps(schema, ensure_ascii=False)
            )
            out, tokens_in, tokens_out, used = self._ask(exe, full, tmp)
        try:
            data = local_vlm.parse_json(str(out.get("response") or ""))
        except (local_vlm.LocalModelError, ValueError) as e:
            raise CloudError("Gemini CLI 沒有回傳符合格式的 JSON。") from e
        if not isinstance(data, dict) or any(k not in data for k in schema.get("required", [])):
            raise CloudError("Gemini CLI 的回答缺少必要的欄位。")
        return CloudResult(data=data, input_tokens=tokens_in, output_tokens=tokens_out, model=used + "（命令列）",
                           seconds=time.time() - t0, images=len(files))  # fmt: skip

    def _ask(self, exe: str, full: str, folder: str) -> tuple[dict, int, int, str]:
        """One run of the tool: what it printed, the tokens it used, and the model that did most of the answering."""
        # The prompt goes in on standard input; `-p` only switches the tool to its non-interactive mode.
        # Plan mode is its read-only mode, and the folder is one PhotoSift has just made.
        argv = [exe, "-p", "Follow the instructions given on standard input.", "-o", "json", "--approval-mode", "plan", "--skip-trust"]
        if self.model:
            argv += ["-m", self.model]
        r = _run(argv, cwd=folder, env=_env("gemini", exe), stdin=full, label="Gemini CLI")
        out = _last_json(r.stdout) or _whole_json(r.stdout)
        if out is None:
            raise CloudError(f"Gemini CLI 沒有回傳結果：{_tail(r.stderr or r.stdout)}　{LOGIN_HINT['gemini']}")
        if out.get("error") or r.returncode != 0:
            err = out.get("error")
            raise CloudError(f"Gemini CLI 回報錯誤：{_tail(str(err.get('message') if isinstance(err, dict) else err or r.stderr))}　{LOGIN_HINT['gemini']}")
        tokens_in = tokens_out = 0
        models = (out.get("stats") or {}).get("models") or {}
        for m in models.values():
            t = (m or {}).get("tokens") or {}
            tokens_in += t.get("prompt", t.get("input", 0)) or 0
            tokens_out += (t.get("candidates", 0) or 0) + (t.get("thoughts", 0) or 0)
        used = max(models, key=lambda k: ((models[k] or {}).get("tokens") or {}).get("candidates", 0) or 0) if models else (self.model or "gemini")
        return out, tokens_in, tokens_out, used

    def search(self, prompt: str, max_tokens: int = 6000) -> tuple[str, CloudResult]:
        """An answer written after searching the web with the tool's own Google search: the text, and what it cost.

        Left to itself the tool searches round after round and opens pages, for minutes; it is told to search
        a few times and answer from that. It runs in an empty folder in its read-only mode, where searching is
        allowed and changing anything is not.
        """
        exe = self._exe()
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix="photosift-") as tmp:
            out, tokens_in, tokens_out, used = self._ask(exe, (
                f"{prompt}\n\n"
                "How to work: use only your web search tool, at most 3 searches, then write the answer from what those searches returned. "
                "Do not open pages, do not run commands, do not read or write files, and do not make a plan first."), tmp)  # fmt: skip
        text = str(out.get("response") or "")
        if not text.strip():
            raise CloudError("Gemini CLI 沒有找到任何東西，請換個主題再試。")
        return text, CloudResult(data={}, input_tokens=tokens_in, output_tokens=tokens_out, model=used + "（命令列）", seconds=time.time() - t0, images=0)

    def list_models(self) -> list[str]:
        return []


class AntigravityCLIProvider(Provider):
    """`agy -p`: Antigravity CLI's print mode, which is where a Google AI Pro or Ultra subscription is honoured.

    Written from the tool's own flag descriptions and release notes (version 1.5), not from running it:
    - the prompt is one argument, and standard input is not read when it is given that way
    - `--output-format json` prints one object: status, response, usage, and finished_reason when cut short
    - `--mode default` asks before edits and commands, which in print mode means they are refused
    - a photo is referred to by its path and the agent opens it with its file-viewing tool; the system's
      temporary folder, where the copies are put, can be read without a permission prompt
    The schema goes into the prompt and the answer is parsed leniently. The tool's own `--json-schema`
    is not used: it is reported to cost a second model turn that restates the first answer.
    """

    name = "gemini"
    via = "cli"
    no_effort: set[str] = set()  # models the tool said take no --effort; remembered so the refusal is not met again

    def __init__(self, model: str = "", path: str = "", effort: str = ""):
        self.model = model
        self.path = path
        self.effort = effort

    def _exe(self) -> str:
        exe = find_cli("agy", self.path)
        if exe is None:
            raise CloudError("找不到 agy 指令。請先安裝 Antigravity CLI 並登入，或在設定裡填入它的完整路徑。")
        return exe

    def generate(self, *, system: str, parts: list[Part], schema: dict, max_tokens: int = 16000) -> CloudResult:
        exe = self._exe()
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix="photosift-") as tmp:
            folder = Path(tmp).resolve()  # the real path: on macOS the temporary folder is reached through a link
            prompt, files = _split(parts, folder, mark="〔第 {n} 張照片，檔案 {path}〕")
            if files:
                prompt += (
                    "\n\n上面提到的照片都是這台電腦上的檔案。請先用檢視檔案的工具把每一個檔案都打開看過，看完全部照片之後再回答。"
                    "不要讀取其他檔案，不要修改任何檔案，也不要執行任何指令。"
                )
            full = (
                f"{system}\n\n{prompt}\n\n"
                "只回答問題本身。回答必須是一個 JSON 物件，前後不要有任何其他文字，並且符合下面的 JSON Schema：\n"
                + json.dumps(schema, ensure_ascii=False)
            )
            if len(full.encode("utf-8")) > MAX_ARG_BYTES:
                raise CloudError("這次要送出的文字太長，Antigravity CLI 一次收不下。請減少一次處理的照片數量。")
            argv = [exe, "-p", full, "--output-format", "json", "--mode", "default", "--disable-slash-commands",
                    "--print-timeout", f"{TIMEOUT_S // 60 - 1}m"]  # fmt: skip
            if self.model:
                argv += ["--model", self.model]
            effort = self.effort if (self.model or "") not in self.no_effort else ""
            r = _run(argv + (["--effort", effort] if effort else []), cwd=str(folder), env=_env("agy", exe), stdin="", label="Antigravity CLI")
            said = _agy_error(r.stderr)
            if effort and r.returncode != 0 and _effort_refused(said or r.stderr or r.stdout):
                # Some models take no thinking level, and the tool refuses the whole run rather than ignore it: ask again without one.
                self.no_effort.add(self.model or "")
                r = _run(argv, cwd=str(folder), env=_env("agy", exe), stdin="", label="Antigravity CLI")
                said = _agy_error(r.stderr)
        out = _last_json(r.stdout) or _whole_json(r.stdout)
        if out is None:
            why = said or _tail(r.stderr or r.stdout)
            raise CloudError(f"Antigravity CLI 沒有回傳結果：{why}" + _agy_hint(why))
        if r.returncode != 0 or str(out.get("status") or "").upper() == "ERROR" or out.get("error"):
            why = _tail(str(said or out.get("error") or out.get("response") or r.stderr))
            raise CloudError(f"Antigravity CLI 回報錯誤：{why}" + _agy_hint(why))
        if out.get("finished_reason"):  # only present when the turn ended early
            raise CloudError(f"Antigravity CLI 沒有答完就結束了（{out['finished_reason']}）。可以減少一次送出的照片數量再試。")
        data = out.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = local_vlm.parse_json(str(out.get("response") or ""))
            except (local_vlm.LocalModelError, ValueError) as e:
                denied = out.get("denied_actions")
                if denied:  # it wanted to do something nobody was there to approve: most likely opening the photos
                    raise CloudError(f"Antigravity CLI 有動作沒有被允許，所以沒有答完：{_tail(json.dumps(denied, ensure_ascii=False))}") from e
                raise CloudError("Antigravity CLI 沒有回傳符合格式的 JSON。") from e
        if not isinstance(data, dict) or any(k not in data for k in schema.get("required", [])):
            raise CloudError("Antigravity CLI 的回答缺少必要的欄位。")
        u = out.get("usage") if isinstance(out.get("usage"), dict) else {}
        tokens_in = (u.get("input_tokens") or u.get("prompt_tokens") or 0) + (u.get("cache_read_tokens") or 0)
        tokens_out = u.get("output_tokens") or u.get("completion_tokens") or 0
        total = u.get("total_tokens") or 0
        if total > tokens_in + tokens_out:  # thinking is counted in the total but not always in the output
            tokens_out = total - tokens_in
        return CloudResult(data=data, input_tokens=tokens_in, output_tokens=tokens_out, model=(self.model or "agy 預設模型") + "（訂閱）",
                           seconds=time.time() - t0, images=len(files))  # fmt: skip

    def list_models(self) -> list[str]:
        """The models this account offers, as `agy models` names them. Empty when they cannot be read."""
        exe = self._exe()
        try:
            r = subprocess.run([exe, "models", "--output-format", "json"], env=_env("agy", exe), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return []
        return _model_names(r.stdout)


def _effort_refused(text: str) -> bool:
    t = (text or "").lower()
    return "--effort" in t and ("not supported" in t or "unsupported" in t)


def _agy_hint(why: str) -> str:
    """What to do about an error, when it can be told from the words; the sign-in hint only for what looks like sign-in."""
    t = (why or "").lower()
    if "model" in t and any(w in t for w in ("invalid", "not supported", "unknown", "not found", "unavailable")):
        return "　請到設定換一個型號，或按「更新清單」看這個帳號能用哪些型號（也可以在終端機執行 agy models）。"
    if any(w in t for w in ("sign in", "login", "log in", "auth", "unauthenticated", "credential", "permission denied")):
        return "　" + LOGIN_HINT["agy"]
    if any(w in t for w in ("quota", "rate limit", "resource_exhausted", "429", "limit reached")):
        return "　訂閱的用量可能到上限了，請稍後再試。"
    return ""


def _agy_error(stderr: str) -> str:
    """What Antigravity CLI says went wrong: its `AGY_ERROR: {...}` line, or else its `error:` line."""
    lines = [x.strip() for x in (stderr or "").splitlines() if x.strip()]
    for line in reversed(lines):
        if line.startswith("AGY_ERROR:"):
            body = line[len("AGY_ERROR:") :].strip()
            try:
                d = json.loads(body)
                return str(d.get("message") or d.get("error") or body)[:300] if isinstance(d, dict) else body[:300]
            except json.JSONDecodeError:
                return body[:300]
    for line in reversed(lines):
        if line.lower().startswith("error:") or "Sign in" in line:
            return line[:300]
    return ""


def _model_names(text: str) -> list[str]:
    """Model names out of a listing whose exact shape is not known in advance: JSON if it parses, else one per line."""
    keys = ("slug", "name", "id", "model", "display_name", "displayName", "label")

    def walk(v) -> list[str]:
        if isinstance(v, str):
            return [v]
        if isinstance(v, list):
            return [n for x in v for n in walk(x)]
        if isinstance(v, dict):
            for k in ("models", "items", "data"):
                if k in v:
                    return walk(v[k])
            return [str(v[k]) for k in keys if isinstance(v.get(k), str)][:1]
        return []

    try:
        names = walk(json.loads(text))
    except json.JSONDecodeError:
        names = []
        for line in text.splitlines():
            try:
                names += walk(json.loads(line))  # one JSON object per line
            except json.JSONDecodeError:
                t = line.strip().lstrip("-*• ").split("\t")[0].strip()
                if t and not t.endswith(":") and len(t) < 80:
                    names.append(t)
    return list(dict.fromkeys(n.strip() for n in names if n.strip()))[:60]


def _whole_json(stdout: str) -> dict | None:
    """A pretty-printed object with notices before it: take from the first brace to the last."""
    a, b = stdout.find("{"), stdout.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        v = json.loads(stdout[a : b + 1])
    except json.JSONDecodeError:
        return None
    return v if isinstance(v, dict) else None


def _last_json(stdout: str) -> dict | None:
    """The result object. Some versions print warnings before it, so take the last line that parses."""
    try:
        v = json.loads(stdout)
        return v if isinstance(v, dict) else (v[-1] if isinstance(v, list) and v and isinstance(v[-1], dict) else None)
    except json.JSONDecodeError:
        pass
    for line in reversed(stdout.strip().splitlines()):
        try:
            v = json.loads(line)
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            continue
    return None


def _tail(text: str, n: int = 240) -> str:
    text = (text or "").strip()
    return text[-n:] if text else "（沒有輸出）"
