"""Call a remote chat-completions model and validate its editing response."""

import json
import os
from dataclasses import dataclass, field
from math import isfinite

import httpx

from .planner import KEY_SIGNATURES, STYLES, TRACK_ROLES

EXAMPLE = {"type": "edit", "operations": [{"type": "update_note", "track": "melody", "note_id": "melody-1", "changes": {"pitch": 64}}]}
PROVIDERS = {"deepseek", "glm", "openai"}
COMPLETIONS_PATH = "/chat/completions"
DEFAULT_CONTEXT_LIMIT = 128_000
MIN_CONTEXT_LIMIT = 4_096
MAX_CONTEXT_LIMIT = 2_000_000
DEFAULT_MAX_TOKENS = 8192
MIN_MAX_TOKENS = 256
MAX_MAX_TOKENS = 131072
SYSTEM_PROMPT = f"""You are a MIDI music assistant. Always return exactly one valid JSON object and no Markdown, explanation, comments, or code fences.
When the project state is empty, generate a new score with this exact compact shape:
{{"type":"generate","plan":{{"tempo":90,"key":"C","mode":"major","meter":[4,4],"bars":8,"style":"pop","tracks":["piano","bass","melody","drums"]}},"seed_melody":[{{"degree":0,"tick":0,"duration":240}},{{"degree":2,"tick":240,"duration":240}}]}}
For a new project, use type generate. The plan must contain only tempo (integer 40-220), key, mode (major or minor), meter ([3,4], [4,4], or [6,8]), bars (integer 1-32), style, and tracks. seed_melody must contain 2-16 notes. Every seed note must contain only integer degree (-14..14), tick (0 or greater), and duration (1..3840). Keep the response short: normally use 8 seed notes and do not add optional fields.
For an existing project, return either {{"type":"question","question":"..."}} or {{"type":"edit","operations":[...]}}.
Use edit operations only from this language:
- update_plan: {{"changes": {{"tempo": 40-220, "key": ..., "mode": "major"|"minor", "meter": [3,4]|[4,4]|[6,8], "bars": 1-32, "style": ..., "tracks": [...]}}}}
- set_instrument: {{"track":"existing role", "instrument":"valid role used as an instrument ID"}}. Changes the sound without rewriting notes. Do not swap between drums and pitched instruments.
- update_note: {{"track":"existing role", "note_id":"...", "changes": {{"pitch":0-127, "tick":0+, "duration":1-3840, "velocity":1-127}}}}
- delete_notes: {{"track":"...", "note_ids":["..."]}}
- insert_notes: {{"track":"...", "notes":[{{"id":"new-id","pitch":0-127,"tick":0,"duration":1-3840,"velocity":1-127}}]}}
- transpose_notes: {{"track":"...", "note_ids":["..."], "semitones":-24..24}}
Only change what the user asks for. If you need the user's preferences or clarification about an ambiguous request, return a concise question in the user's language and wait for the answer before editing. Use the prior conversation to interpret short answers and avoid asking questions that have already been answered.
For a new project, use generate with the compact shape above. Valid keys are {json.dumps(KEY_SIGNATURES)}, styles are {json.dumps(STYLES)}, and roles are {json.dumps(TRACK_ROLES)}.
Instrument IDs: piano (钢琴), bass (贝斯), drums (鼓组), melody (弦乐合奏), electric_piano (电钢琴), nylon_guitar (尼龙弦吉他), violin (小提琴), cello (大提琴), flute (长笛), pad (合成器铺底). To add or remove independent parts, use update_plan with the complete desired tracks list; newly added roles get locally arranged notes. Refer to tracks by role, even when an instrument override is set.
Place newly generated notes on the eighth-note grid (PPQ / 2 ticks, normally 240). Keep existing note timings unless the user asks to move them.
Example edit: {json.dumps(EXAMPLE, ensure_ascii=False)}"""


class RemotePlannerError(Exception):
    """An upstream error with a message safe to show to the user."""


class RemotePlannerTimeout(RemotePlannerError):
    """The upstream request timed out."""


class ContextLimitExceeded(RemotePlannerError):
    """The mandatory request messages cannot fit within the configured budget."""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def build_messages(text: str, current: dict | None, history: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    system = SYSTEM_PROMPT
    if current:
        system += "\nCurrent project state (plan and score JSON):\n" + _json(current)
        system += "\nReturn edit operations against this exact score; preserve unspecified notes."
    system_message = {"role": "system", "content": system}
    user_message = {"role": "user", "content": text}
    remaining = limit - len(_json([system_message, user_message]))
    if remaining < 0:
        raise ContextLimitExceeded("当前乐谱和本次指令超出上下文长度限制，请在远程模型设置中调高限制。")

    # Retain the newest complete exchanges in chronological order.
    retained = []
    end = len(history)
    while end >= 2:
        user, assistant = history[end - 2:end]
        if user["role"] != "user" or assistant["role"] != "assistant":
            end -= 1
            continue
        length = len(_json(user)) + len(_json(assistant)) + 2
        if length > remaining:
            break
        retained.extend((assistant, user))
        remaining -= length
        end -= 2
    return [system_message, *reversed(retained), user_message]


@dataclass(frozen=True)
class RemotePlanner:
    endpoint: str
    api_key: str = field(repr=False)
    model: str = "deepseek-flash"
    timeout: float = 20.0
    provider: str = "deepseek"
    context_limit: int = DEFAULT_CONTEXT_LIMIT
    max_tokens: int = DEFAULT_MAX_TOKENS

    @classmethod
    def empty(cls) -> "RemotePlanner":
        """Create a planner that can be configured later from the web UI."""
        return cls("", "")

    @classmethod
    def from_env(cls) -> "RemotePlanner":
        return cls.from_config({
            "provider": "deepseek",
            "base_url": os.getenv("DEEPSEEK_BASE_URL", ""),
            "api_key": os.getenv("DEEPSEEK_API_KEY", ""),
            "model": os.getenv("DEEPSEEK_MODEL", "").strip() or cls.model,
            "timeout": os.getenv("DEEPSEEK_TIMEOUT_SECONDS", "20"),
            "max_tokens": os.getenv("DEEPSEEK_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)),
        })

    @classmethod
    def from_config(cls, config: object) -> "RemotePlanner":
        """Build a planner from the settings stored by the web UI."""
        if not isinstance(config, dict):
            raise ValueError("远程模型配置无效。")
        provider = config.get("provider")
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise ValueError("API 格式必须是 DeepSeek、GLM 或 OpenAI。")
        base_url = config.get("base_url", "")
        api_key = config.get("api_key", "")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("请填写 Base URL。")
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("请填写 API Key。")
        api_key = api_key.strip()
        if any(not 33 <= ord(character) <= 126 for character in api_key):
            raise ValueError("API Key 不能包含空白、控制字符或非 ASCII 字符。")
        model = config.get("model", "")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("请填写模型 ID。")
        try:
            model.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("模型 ID 包含无效字符。") from None
        timeout = _timeout(config.get("timeout", 20))
        context_limit = config.get("context_limit", DEFAULT_CONTEXT_LIMIT)
        if type(context_limit) is not int or not MIN_CONTEXT_LIMIT <= context_limit <= MAX_CONTEXT_LIMIT:
            raise ValueError(f"上下文长度限制必须是 {MIN_CONTEXT_LIMIT}–{MAX_CONTEXT_LIMIT} 之间的整数。")
        max_tokens = config.get("max_tokens", DEFAULT_MAX_TOKENS)
        if type(max_tokens) is not int or not MIN_MAX_TOKENS <= max_tokens <= MAX_MAX_TOKENS:
            raise ValueError(f"最大输出 token 数必须是 {MIN_MAX_TOKENS}–{MAX_MAX_TOKENS} 之间的整数。")
        return cls(_endpoint(base_url), api_key, model.strip(), timeout, provider, context_limit, max_tokens)

    def config(self) -> dict:
        """Return the complete config for internal persistence only."""
        return {
            "provider": self.provider,
            "base_url": self.endpoint.removesuffix(COMPLETIONS_PATH),
            "api_key": self.api_key,
            "model": self.model,
            "timeout": self.timeout,
            "context_limit": self.context_limit,
            "max_tokens": self.max_tokens,
        }

    def public_config(self) -> dict:
        config = self.config()
        config.pop("api_key", None)
        config["api_key_configured"] = bool(self.api_key)
        return config

    def plan(self, text: str, current: dict | None = None, history: list[dict[str, str]] | None = None) -> dict:
        if not self.endpoint or not self.api_key:
            raise RemotePlannerError("请先在远程模型设置中配置 Base URL 和 API Key。")
        messages = build_messages(text, current, history or [], self.context_limit)
        token_limit = "max_completion_tokens" if self.provider == "openai" else "max_tokens"
        try:
            response = httpx.post(
                self.endpoint,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                    token_limit: self.max_tokens,
                    "stream": False,
                },
                timeout=self.timeout,
                follow_redirects=False,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise RemotePlannerTimeout("远程模型请求超时") from None
        except httpx.HTTPStatusError as error:
            raise RemotePlannerError(f"远程模型返回 HTTP {error.response.status_code}") from None
        except (httpx.RequestError, UnicodeError):
            raise RemotePlannerError("无法请求远程模型") from None

        try:
            choice = response.json()["choices"][0]
            finish_reason = choice.get("finish_reason")
            if finish_reason not in (None, "stop"):
                if finish_reason == "length":
                    raise ValueError("模型输出达到长度上限；请重试或检查模型的最大输出 token 设置")
                raise ValueError(f"模型输出未完成（finish_reason={finish_reason}）")
            content = choice["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("missing assistant content")
            return _validate_response(json.loads(content))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError) as error:
            raise RemotePlannerError(f"远程模型返回了无效的 MusicPlan（{error}）。请检查模型是否按要求返回 JSON。") from None

# Keep the original import available for callers using the DeepSeek defaults.
DeepSeekPlanner = RemotePlanner


def _endpoint(base_url: str) -> str:
    base_url = base_url.strip()
    try:
        url = httpx.URL(base_url)
    except (httpx.InvalidURL, UnicodeError):
        raise ValueError("Base URL 格式无效。") from None
    if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
            or "?" in base_url or "#" in base_url or "%" in url.raw_host.decode()
            or (url.port is not None and not 0 < url.port <= 65535)):
        raise ValueError("Base URL 必须是不含凭据、查询参数或片段的 HTTP(S) 地址。")
    endpoint = str(url).rstrip("/")
    if not endpoint.endswith(COMPLETIONS_PATH):
        endpoint += COMPLETIONS_PATH
    return endpoint


def _timeout(value: object) -> float:
    invalid = "超时时间必须是大于 0 的有限数字。"
    if isinstance(value, bool):
        raise ValueError(invalid)
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(invalid) from None
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError(invalid)
    return timeout


def _validate_response(value: object) -> dict:
    if not isinstance(value, dict) or value.get("type") not in {"edit", "question", "generate"}:
        raise ValueError("invalid response type")
    if value["type"] == "question":
        if set(value) != {"type", "question"} or not isinstance(value["question"], str) or not value["question"].strip() or len(value["question"]) > 500:
            raise ValueError("invalid question")
        return value
    if value["type"] == "generate":
        if set(value) != {"type", "plan", "seed_melody"} or not isinstance(value["plan"], dict) or not isinstance(value["seed_melody"], list):
            raise ValueError("invalid generation response")
        plan = value["plan"]
        required = {"tempo", "key", "mode", "meter", "bars", "style", "tracks"}
        if set(plan) - required - {"warnings", "title"} or not required <= set(plan) or not 2 <= len(value["seed_melody"]) <= 32:
            raise ValueError("invalid generation plan")
        if "title" in plan and (not isinstance(plan["title"], str) or len(plan["title"]) > 100):
            raise ValueError("invalid generation title")
        for note in value["seed_melody"]:
            if not isinstance(note, dict) or type(note.get("degree")) is not int or not -14 <= note["degree"] <= 14 or type(note.get("tick")) is not int or note["tick"] < 0 or type(note.get("duration")) is not int or not 1 <= note["duration"] <= 3840:
                raise ValueError("invalid seed melody")
        return value
    operations = value.get("operations")
    if set(value) != {"type", "operations"} or not isinstance(operations, list) or not operations or len(operations) > 100:
        raise ValueError("invalid operations")
    if any(not isinstance(operation, dict) or not isinstance(operation.get("type"), str) for operation in operations):
        raise ValueError("invalid operation")
    return value
