"""External models. One small interface, three interchangeable providers.

Every call returns JSON matching a schema plus the tokens it cost, so the app
can show exactly what the cloud was used for.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path

from .. import config


class CloudError(RuntimeError):
    """A message that is safe and useful to show the user (already in Chinese)."""


@dataclass
class Img:
    data: bytes  # metadata-free JPEG

    @property
    def b64(self) -> str:
        return base64.standard_b64encode(self.data).decode("ascii")


@dataclass
class CloudResult:
    data: dict
    input_tokens: int
    output_tokens: int
    model: str
    seconds: float
    images: int


Part = str | Img

PROVIDERS = ("claude", "openai", "gemini")
LABELS = {"claude": "Claude", "openai": "GPT", "gemini": "Gemini"}


class Provider:
    name: str
    model: str

    def generate(self, *, system: str, parts: list[Part], schema: dict, max_tokens: int = 16000) -> CloudResult:
        raise NotImplementedError

    def list_models(self) -> list[str]:
        raise NotImplementedError


CLI_CAPABLE = ("claude", "openai", "gemini")
# How a provider can be reached besides its API. "cli" is the vendor's main command-line tool. Gemini has
# a second one, Antigravity CLI ("agy"), which is where Google AI Pro and Ultra subscriptions are honoured.
ACCESS = {"claude": ("api", "cli"), "openai": ("api", "cli"), "gemini": ("api", "agy", "cli")}
# The effort levels each vendor takes, checked in November 2026. Gemini CLI has no such setting.
EFFORTS = {
    ("claude", "api"): ["low", "medium", "high", "xhigh", "max"],
    ("claude", "cli"): ["low", "medium", "high", "xhigh", "max"],
    ("openai", "api"): ["low", "medium", "high", "xhigh", "max"],
    ("openai", "cli"): ["low", "medium", "high", "xhigh", "max"],
    ("gemini", "api"): ["low", "medium", "high"],
    ("gemini", "cli"): [],
    ("gemini", "agy"): ["low", "medium", "high", "xhigh", "max"],
}
# A starting point for judging photographs, as of December 2026. Model names go out of date: the
# comparison a seminar prints, made on the user's own photos, is the thing to trust over this table.
SUGGESTED = {
    "as_of": "2026-12",
    "claude": {"model": "claude-opus-5-5", "effort": "medium", "saver": "claude-sonnet-5-5"},
    "openai": {"model": "gpt-6.2-sol", "effort": "medium", "saver": "gpt-6.1-terra"},
    "gemini": {"model": "gemini-4-carbon", "effort": "medium", "saver": "gemini-3.8-flash"},
}
# Models the vendor has shut down or is about to: what happens to a request for one, and what to use instead.
RETIRED = {
    "gemini-4-argon": {"on": "2026-12-15", "use": "gemini-4-carbon",
                       "what": "Google 在 12 月 15 日停用 Gemini 4 Argon，之後的請求會自動轉給 Gemini 4 Carbon，並按 Carbon 的價格計費（12 月起兩者都是每百萬 tokens 4／20 美元）。"},
    "gpt-6.2-astra": {"on": "", "use": "gpt-6.3-astra",
                      "what": "OpenAI 在 12 月 11 日推出 GPT-6.3 Astra 取代 6.2，API 價格相同（8／40 美元）。6.2 目前還能用。"},
}  # fmt: skip
# The models offered in Settings, checked in December 2026: (name, a few words on what it is for).
# Any other name can still be typed in, and the live list from the vendor is merged in when asked for.
MODELS = {
    ("claude", "api"): [("claude-opus-5-5", "建議：判斷力和價格的平衡"), ("claude-fable-5-2", "最強，價格是 Opus 的兩倍"),
                        ("claude-sonnet-5-5", "較省，適合量大的初選"), ("claude-haiku-5-5", "最快最便宜")],
    ("claude", "cli"): [("opus", "建議"), ("fable", "最強，最耗訂閱額度"), ("sonnet", "較省"), ("haiku", "最快")],
    ("openai", "api"): [("gpt-6.2-sol", "建議：日常主力，2／10 美元"), ("gpt-6.3-astra", "最強，12 月 11 日推出，8／40 美元"),
                        ("gpt-6.1-terra", "較省，擅長看圖"), ("gpt-6-luna", "最快最便宜")],
    ("openai", "cli"): [("gpt-6.2-sol", "日常主力"), ("gpt-6.3-astra", "最強，最耗訂閱額度"),
                        ("gpt-6.1-terra", "較省，擅長看圖"), ("gpt-6-luna", "最快")],
    ("gemini", "api"): [("gemini-4-carbon", "建議：Argon 停用後的接替，4／20 美元"), ("gemini-4-neon", "較快較省，3／15 美元"),
                        ("gemini-4-hydrogen", "日常用，1.5／7.5 美元"), ("gemini-3.8-flash", "最省，適合量大的初選；1 月 1 日起漲一倍"),
                        ("gemini-flash-latest", "永遠指向最新的 Flash，目前是 3.8")],
    ("gemini", "agy"): [("gemini-4-carbon", "建議"), ("gemini-4-neon", "較快"), ("gemini-4-hydrogen", "日常用"),
                        ("gemini-3.8-flash", "較省訂閱額度")],
    ("gemini", "cli"): [("gemini-3.8-flash", "較省"), ("gemini-3.1-pro-preview-customtools", "工具自己會選的那個"),
                        ("gemini-3.5-flash-lite", "最快")],
}  # fmt: skip
MAX_PANEL = 4


def access_of(s: config.Settings, name: str) -> str:
    """How Settings says this provider is reached: "api", "cli" or, for Gemini, "agy"."""
    a = s.cloud.access.get(name, "api")
    return a if a in ACCESS.get(name, ("api",)) else "api"


def via_cli(s: config.Settings, name: str) -> bool:
    return access_of(s, name) != "api"


def tool_key(name: str, access: str) -> str:
    """The key a command-line tool's own settings (path, model) are kept under: the provider, or "agy"."""
    return "agy" if access == "agy" else name


def spec_of(s: config.Settings, spec: dict | None = None) -> dict:
    """A provider described in full: {provider, access, model, effort}. What is missing comes from Settings."""
    spec = spec or {}
    name = spec.get("provider") or s.cloud.provider
    if name not in PROVIDERS:
        raise CloudError(f"不支援的外部模型：{name}")
    access = spec.get("access") or access_of(s, name)
    if access not in ACCESS[name]:
        access = "api"
    model = spec.get("model")
    if model is None:
        model = s.cloud.models.get(name, "") if access == "api" else s.cloud.cli_models.get(tool_key(name, access), "")
    effort = spec.get("effort")
    if effort is None:
        effort = s.cloud.efforts.get(name, "")
    if effort not in EFFORTS.get((name, access), []):
        effort = ""  # a level this vendor does not have: leave it at the vendor's default rather than fail
    return {"provider": name, "access": access, "model": str(model or "").strip(), "effort": effort}


def build(s: config.Settings, spec: dict | None = None) -> Provider:
    """The provider a spec describes."""
    sp = spec_of(s, spec)
    name, model, effort = sp["provider"], sp["model"], sp["effort"]
    if sp["access"] != "api":
        from .cli import AntigravityCLIProvider, ClaudeCLIProvider, CodexCLIProvider, GeminiCLIProvider

        key = tool_key(name, sp["access"])
        cls = {"claude": ClaudeCLIProvider, "openai": CodexCLIProvider, "gemini": GeminiCLIProvider, "agy": AntigravityCLIProvider}[key]
        return cls(model, s.cloud.cli_paths.get(key, ""), effort)
    key = config.get_api_key(name)
    if name == "claude":
        from .claude import ClaudeProvider

        return ClaudeProvider(model, key, effort)
    if name == "openai":
        from .openai import OpenAIProvider

        return OpenAIProvider(model, key, s.cloud.openai_base_url, effort)
    from .gemini import GeminiProvider

    return GeminiProvider(model, key, effort)


def get_provider(s: config.Settings, name: str | None = None) -> Provider:
    return build(s, {"provider": name or s.cloud.provider})


def ready(s: config.Settings, sp: dict) -> bool:
    """Whether a spec can be tried at all: a key is stored, or the tool is installed."""
    name = sp["provider"]
    if sp.get("access", "api") != "api":
        from .cli import find_cli

        key = tool_key(name, sp["access"])
        return find_cli(key, s.cloud.cli_paths.get(key, "")) is not None
    if config.get_api_key(name):
        return True
    # Claude can also sign in through an `ant auth login` profile, which the SDK finds itself.
    return name == "claude" and (Path.home() / ".config" / "anthropic").exists()


def describe(sp: dict) -> str:
    """A spec as the user should see it named: vendor, model, how it is reached, how hard it thinks."""
    bits = [LABELS.get(sp["provider"], sp["provider"]), sp.get("model") or "預設模型"]
    if sp.get("access") == "agy":
        bits.append("Antigravity")
    elif sp.get("access") == "cli":
        bits.append("命令列")
    if sp.get("effort"):
        bits.append(f"effort {sp['effort']}")
    return "・".join(bits)


def panel_specs(s: config.Settings) -> list[dict]:
    """The teachers for a seminar, in order; the first one writes the advice. Without a panel, the provider in use."""
    out = []
    for x in s.cloud.panel:
        if isinstance(x, dict) and x.get("provider") in PROVIDERS:
            sp = spec_of(s, x)
            if sp not in out:
                out.append(sp)
    return out[:MAX_PANEL] or [spec_of(s)]


def estimate_image_tokens(px: int) -> int:
    """Rough tokens for one photo at `px` on its long side (3:2 frame, about 750 pixels per token)."""
    return int(px * (px * 2 / 3) / 750)
