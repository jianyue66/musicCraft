"""Call a remote chat-completions model and validate its editing response."""

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from math import isfinite

import httpx

from .instruments import grouped_role_prompt_map
from .local_midi import validate_generation_options
from .midi import PPQ
from .planner import KEY_SIGNATURES, METERS, STYLES
from .rhyme import RhymeBook, data_dir

EXAMPLE = {"type": "edit", "operations": [{"type": "update_note", "track": "melody", "note_id": "melody-1", "changes": {"pitch": 64}}]}
PROVIDERS = {"deepseek", "glm", "openai"}
COMPLETIONS_PATH = "/chat/completions"
DEFAULT_CONTEXT_LIMIT = 128_000
MIN_CONTEXT_LIMIT = 4_096
MAX_CONTEXT_LIMIT = 2_000_000
DEFAULT_MAX_TOKENS = 8192
MIN_MAX_TOKENS = 256
MAX_MAX_TOKENS = 131072
SYSTEM_PROMPT = "You are a MIDI music assistant. Return exactly one JSON object, without Markdown or commentary."
PLAN_OPTIONS = f"Valid keys: {json.dumps(KEY_SIGNATURES)}; styles: {json.dumps(STYLES)}; roles by category: {json.dumps(grouped_role_prompt_map(), separators=(',', ':'))}."
QUESTION_RULE = 'If clarification is needed, return {"type":"question","question":"..."} in the user\'s language. If the user asks for analysis, critique, lyric/tone check, or arrangement advice without requesting score edits, return {"type":"reply","reply":"..."} in the user\'s language. Use the conversation to interpret short answers.'
GENERATE_PROMPT = f"""Generate a score in this format:
{{"type":"generate","plan":{{"tempo":90,"key":"C","mode":"major","meter":[4,4],"bars":8,"style":"pop","tracks":["piano","bass","melody","drums"]}},"generation_options":{{"density":"medium","track_density":{{"drums":"low"}},"temperature":1.0}},"seed_melody":[{{"degree":0,"tick":0,"duration":240}},{{"degree":2,"tick":240,"duration":240}}]}}
Local MIDI-GPT performs the actual multi-track arrangement from plan and optional generation_options (density: "auto"|"low"|"medium"|"high", optional track_density per role, temperature: 0.5–1.5). seed_melody (2–16 notes, optional) is used only as fallback if the local model is unavailable. Tempo: integer 40–220; bars: integer 1–32; mode: major or minor; meter: [3,4], [4,4], or [6,8]. If seed_melody is provided, use integer degree -14..14, duration 1..3840 (for vocal tracks keep durations between an eighth note 240 and 1 bar: 1920 for 4/4, 1440 for 3/4 or 6/8), and ticks within the first bar (0–1919 for 4/4, 0–1439 for 3/4 or 6/8, at 480 ticks per quarter note).
If the project has lyrics_draft in context or the user asks to compose a vocal melody directly from lyrics on an empty project, you may instead return {{"type":"edit","summary":"简要中文总结","operations":[{{"type":"compose_vocal_from_lyrics","lyrics":"可选（留空自动读取项目 lyrics_draft）","tempo":90,"key":"C","mode":"major","meter":[4,4],"vocal_range":"female","feel":"lyrical"}}]}} (optionally followed by {{"type":"arrange_for_vocal","prompt":"编曲风格与配器描述"}}).
{PLAN_OPTIONS}
{QUESTION_RULE}"""
EDIT_PROMPT = f"""For this score, return {{"type":"edit","summary":"简要中文总结本次改动（可选）","operations":[...]}}, or {{"type":"reply","reply":"..."}} for pure analysis/advice/lyric check without modifying the score. You are the music director commanding a local MIDI-GPT neural arranger (for musical creation) and deterministic score/track/vocal tools (for exact edits). Use only these operations:
- compose_section: {{"tracks":["piano"],"bars":[3,6],"density":"high","track_density":{{"piano":"medium"}},"temperature":1.0,"style":"jazz","remix":{{"amount":0.7,"mode":"pitch"}}}}. Regenerates or varies musical parts with local MIDI-GPT. bars may be [first,last] (1-based inclusive, <= 16 bars span), "all" (full-track rewrite), or omitted when timeline_range is active. Optional remix ("pitch" keeps rhythm and re-harmonizes pitches; "full" re-imagines texture while keeping anchors) works when target bars already have notes. Never set allow_vocal_overwrite:true unless the user explicitly asks to rewrite vocal melody notes (it clears lyrics and pitch tuning in those bars).
- update_plan: {{"changes": {{"tempo": 40-220, "key": ..., "mode": "major"|"minor", "meter": [3,4]|[4,4]|[6,8], "bars": 1-32, "style": ..., "tracks": [...]}}}}. Adding new roles to tracks composes their parts with local MIDI-GPT conditioned on existing tracks. Increasing bars automatically continues existing active tracks with local MIDI-GPT unless optional "fill_new_bars":false is set (e.g. if the user explicitly asks for empty bars).
- Track operations (address tracks by role, or unique track name; resolve "this track/当前轨" to active_track when provided):
  - add_track: {{"instrument":"valid instrument ID or vocal", "name":"可选轨道名", "index":0, "compose":false}}. Creates a new track (supports multiple tracks of the same instrument via track-1/track-2). Set compose:true to arrange notes automatically (works for both instrumental and vocal melody tracks). Newly added unique vocal tracks can be addressed by "vocal" or their track name in subsequent operations of the same turn.
  - remove_track: {{"track":"role"}}. Deletes the track.
  - clear_track: {{"track":"role", "bars":[1,4]}}. Clears all notes (or notes in 1-based inclusive bars); safe on empty tracks.
  - rename_track: {{"track":"role", "name":"新名称"}}. Renames the track.
  - reorder_tracks: {{"order":["role1",...]}} OR {{"track":"role","direction":"up"|"down"|"top"|"bottom"}} OR {{"track":"role","index":0}}.
  - set_track_mute: {{"track":"role", "muted":true}} or {{"tracks":["r1","r2"], "muted":false}}.
  - solo_tracks: {{"tracks":["piano","vocal"]}}. Unmutes listed tracks and mutes all others; empty list [] unmutes all tracks.
  - clone_track: {{"track":"role", "name":"可选新名", "instrument":"可选新乐器", "transpose":0, "index":1}}. Clones track notes with fresh IDs and optional ±24 semitone transpose.
  - set_track_mix: {{"track":"role", "volume":85, "pan":-35}} OR {{"tracks":["r1","r2"], "volume_delta":-20}}. Sets track volume (0–150%, default 100) and/or stereo pan (-100 left .. 0 center .. 100 right).
- Song structure & transposition operations:
  - transpose_project: {{"key":"D", "mode":"major", "direction":"up", "keep_range":true}} OR {{"semitones":2, "keep_range":true}}. Truly transposes the whole song (updates plan key/mode and shifts all non-drum tracks, keeping notes in playable range). Prefer this over update_plan whenever the user asks to change key or transpose the song.
  - copy_bars: {{"source_bars":[1,4], "target_bar":5, "tracks":["piano"], "mode":"replace"|"merge"}}. Copies a 1-based bar range across all tracks (or listed tracks), auto-expanding total bars up to 32 if needed.
  - insert_bars: {{"at_bar":1, "count":2}}. Inserts empty bars across all tracks and shifts later notes right (up to 32 total bars).
  - delete_bars: {{"bars":[5,6]}}. Deletes 1-based inclusive bars across all tracks and shifts later notes left.
- Articulation & groove operations (take track and optional selection or note_ids; omit both to target the whole track):
  - arpeggiate_notes: {{"track":"role", "selection":..., "pattern":"up"|"down"|"up_down", "step_ticks":240, "fill_chord":true}}. Turns block chords into arpeggios (pitched non-vocal tracks).
  - strum_notes: {{"track":"role", "selection":..., "spread_ticks":24, "direction":"down"|"up"|"alternate"}}. Adds natural guitar/harp strum spread to chords.
  - humanize_notes: {{"track":"role", "selection":..., "timing_ticks":12, "velocity_range":10, "swing":0}}. Adds subtle timing/velocity humanization and optional swing feel (0–100).
  - articulate_notes: {{"track":"role", "selection":..., "style":"legato"|"staccato", "amount":50}}. Connects gaps (legato) or shortens notes (staccato).
- set_instrument: {{"track":"existing role", "instrument":"valid instrument ID or vocal"}}. Changes the sound without rewriting notes. At most one track can use drums and at most 15 tracks can use pitched instruments.
- Vocal operations (vocal tracks only; check voice_banks & vocal_analysis in context):
  - set_voice_config: {{"track":"role", "voice_engine":"diffsinger"|"synth", "voice_bank":"bank id or name or null"}}. Switches DiffSinger AI / Synth engine or local voice bank.
  - fill_lyrics: {{"track":"role", "lyrics":"晨风拂过山岗", "bars":[1,4], "phrase_indices":[1], "auto_sustain":true}} OR {{"track":"role", "phrases":{{"1":"第一句歌词","2":"第二句歌词"}}}} OR {{"track":"role", "clear":true, "bars":[1,4]}}. Aligns lyrics strictly to vocal phrase slots with automatic "-" melisma on long notes (never start a phrase with "-"). By default ALWAYS fill every phrase and every note slot of the track (check vocal_analysis.phrases for exact slot counts) without leaving empty notes unless the user asks for a partial range or clear.
  - harmonize_vocal: {{"track":"role", "interval":"third_up"|"third_down"|"fifth_up"|"fifth_down"|"octave_up"|"octave_down", "name":"可选和声轨名", "velocity_scale":0.82}}. Creates a diatonic vocal harmony track aligned with the lead lyrics and current key/mode.
  - fit_vocal_range: {{"track":"role", "preset":"female"|"male"|"soprano"|"alto"|"tenor"|"bass", "min_pitch":60, "max_pitch":79, "mode":"track"|"phrase"|"note", "bars":[1,4]}}. Shifts vocal notes by octaves into a comfortable singing range.
  - shape_vocal_expression: {{"track":"role", "preset":"pop_expressive"|"ballad"|"clean", "scoop":true, "fall":true, "vibrato":{{"depth":28,"rate":5.2}}, "breath_gap":true, "bars":[1,4]}}. Writes 65-point pitch_envelope scoops/falls, vibrato on long/phrase-end notes, and breath gaps between phrases.
  - draw_pitch_envelope: {{"track":"role", "style":"natural"|"ballad"|"cry"|"rnb"|"opera"|"clean", "intensity":1.0, "bars":[1,4], "phrase_indices":[1], "note_ids":["..."], "anchors":[[0.0,-180],[0.25,0],[1.0,-120]], "notes_anchors":{{"v-4":[[0.0,0],[0.6,120],[1.0,-160]]}}, "reset_scalars":true}}. Synthesizes smooth context-aware 65-point pitch_envelope curves (neighbor portamento, Mandarin tone contour, adaptive vibrato) or interpolates sparse [t(0..1), cents(-1200..1200)] anchors into smooth curves. Prefer draw_pitch_envelope whenever the user asks to draw/auto-generate pitch envelopes or ornate melisma/cry/opera curves.
  - compose_vocal_from_lyrics: {{"lyrics":"可选（留空自动读取项目 lyrics_draft）", "use_draft":true, "tempo":90, "key":"C", "mode":"major", "meter":[4,4], "style":"pop", "vocal_range":"female"|"male"|"soprano"|"alto"|"tenor"|"bass", "feel":"lyrical"|"narrative"|"rhythmic", "voice_bank":"可选声库名/ID", "hint":"可选旋律提示"}}. Composes a singable monophonic vocal melody directly from lyrics (AI melody preferred with local Mandarin tone fallback; durations strictly eighth note to 1 bar).
  - arrange_for_vocal: {{"prompt":"编曲风格与配器提示词（必填）", "vocal_track":"可选人声轨 role", "tracks":["可选手动覆盖乐器"], "replace_existing":true}}. Preserves all vocal tracks completely untouched and arranges accompaniment tracks conditioned on the vocal melody (via MIDI-GPT when available, or harmony-aware chord inference fallback).
- update_note: {{"track":"existing role", "note_id":"...", "changes": {{"pitch":0-127, "tick":0+, "duration":1-3840, "velocity":1-127, "vocal":{{"lyric":"春","pinyin":"chun","vibrato_depth":35}}}}}} (vocal optional, only on vocal tracks).
- insert_notes: {{"track":"...", "notes":[{{"id":"new-id","pitch":0-127,"tick":0,"duration":1-3840,"velocity":1-127}}]}}. Set optional snap:false for exact timing; default snaps to eighth notes. May include "vocal" on vocal tracks. On vocal tracks, AI-generated lyric notes must be monophonic with durations between an eighth note (240 ticks at 480 PPQ) and 1 bar (1920 for 4/4, 1440 for 3/4 or 6/8).
Batch operations below take track and exactly one of note_ids (existing IDs) or selection. Prefer selection for regions: {{"bars":[2,4],"pitch":[60,72]}} (inclusive bars and pitches, bars start at 1), {{"ticks":[0,480]}} (end exclusive), or {{"all":true}}. Time filters match note starts, using current meter and score PPQ. Do not combine bars and ticks.
- delete_notes: no extra fields.
- transpose_notes: semitones (-24..24).
- move_notes: signed offset_ticks; preserves durations.
- quantize_notes: grid_ticks (1..4*PPQ), rounds starts to the nearest grid from tick zero, ties forward. E.g. PPQ/4 for sixteenth notes.
- scale_durations: percent (1..400); preserves starts. E.g. 50 halves durations.
- change_velocity: exactly one of velocity (1..127), delta (-126..126, clamped to 1..127), or ramp ([first,last] values 1..127, interpolated by onset time).
- duplicate_notes: signed offset_ticks relative to original starts, optional target_track (existing role, default same track). Use a nonzero offset on the same track. Copies get fresh IDs.
- set_vocal: vocal tracks only; accepts optional lyrics (list of strings assigned by onset, "" clears, "-" sets melisma) and/or vocal tuning patch ({{"cents":0,"volume":100,"glide_in":0,"glide_out":0,"vibrato_depth":35,"vibrato_rate":5.2}}).
Director rules: For creative writing, rewriting a section, changing texture/density/style, rhythm/melody variation (remix), or extending bars, use compose_section or update_plan rather than writing large insert_notes arrays. Use track/vocal operations for track management, voice engine/bank switching, lyric filling, vocal harmony, range fitting, and expression shaping. Use deterministic operations for exact BPM, transpose, quantize, velocity, delete, move, copy, instrument, or single-note edits. At most 3 neural operations (compose_section / update_plan expansions / add_track with compose:true) per turn.
Operations run in order. Keep note starts, ends, and pitches within score limits. Extend bars before editing if needed; keep existing timing unless asked to change it.
Only change what the user requests. {QUESTION_RULE}
{PLAN_OPTIONS} These roles are also instrument IDs (melody = strings), and vocal supports DiffSinger AI and built-in Synth engines (see voice_banks in context). Prefer addressing tracks by role. Include a concise Chinese "summary" in edit responses.
Example: {json.dumps(EXAMPLE, separators=(',', ':'))}"""


class RemotePlannerError(Exception):
    """An upstream error with a message safe to show to the user."""


class RemotePlannerTimeout(RemotePlannerError):
    """The upstream request timed out."""


class ContextLimitExceeded(RemotePlannerError):
    """The mandatory request messages cannot fit within the configured budget."""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def build_messages(
    text: str,
    current: dict | None,
    history: list[dict[str, str]],
    limit: int,
    *,
    rhyme_reference: dict | None = None,
    local_midi_info: dict | None = None,
    assistant_context: dict | None = None,
) -> list[dict[str, str]]:
    system = SYSTEM_PROMPT
    if current:
        system += "\n" + EDIT_PROMPT + "\nCurrent plan and score:\n" + _json(current)
        if "timeline_range" in current:
            system += ("\nThe user selected timeline_range for this request. It uses absolute score ticks "
                       "[start_tick, end_tick). Resolve 'this section' to these bounds. For note edits "
                       "without a more explicit time scope, use this range; match notes by onset. "
                       "Use other ranges when the user explicitly requests them.")
    else:
        system += "\n" + GENERATE_PROMPT
    if local_midi_info is not None:
        system += "\nLocal MIDI-GPT engine info: " + _json(local_midi_info)
    if assistant_context:
        if assistant_context.get("active_track"):
            system += (f"\nActive selected track in UI: {assistant_context['active_track']}. "
                       "Resolve 'this track', 'current track', '当前轨', or '这轨' to this role unless the user names another track.")
        if assistant_context.get("voice_banks"):
            system += "\nInstalled local voice banks (voice_banks): " + _json(assistant_context["voice_banks"])
        if assistant_context.get("vocal_analysis"):
            system += "\nVocal tracks lyric/rhyme/range analysis: " + _json(assistant_context["vocal_analysis"])
        if assistant_context.get("lyrics_draft"):
            system += "\nProject lyrics draft (lyrics_draft): " + _json(assistant_context["lyrics_draft"])
        if assistant_context.get("workflow_stage"):
            system += (
                f"\nWorkflow stage hint: {assistant_context['workflow_stage']}. "
                "When lyrics_draft exists without vocal notes, you can offer or run compose_vocal_from_lyrics. "
                "When vocal notes exist without accompaniment, you can offer or run arrange_for_vocal."
            )
    system_message = {"role": "system", "content": system}
    user_message = {"role": "user", "content": text}
    remaining = limit - len(_json([system_message, user_message]))
    if remaining < 0:
        if limit - remaining > MAX_CONTEXT_LIMIT:
            raise ContextLimitExceeded("当前乐谱和本次指令超出助手的最大上下文。请缩短乐谱，或使用手动编辑。")
        raise ContextLimitExceeded("当前乐谱和本次指令超出上下文长度限制，请在远程模型设置中调高限制。")
    if rhyme_reference:
        extra = ("\nLocal 中华新韵 reference (tone numbers 1–4). These are candidates, not "
                 "contextual pronunciations; use the intended reading.\n" + _json(rhyme_reference))
        updated = {**system_message, "content": system + extra}
        available = limit - len(_json([updated, user_message]))
        if available >= 0:
            system_message, remaining = updated, available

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
    def empty(cls, *, max_tokens: int = DEFAULT_MAX_TOKENS) -> "RemotePlanner":
        """Create a planner that can be configured later from the web UI."""
        return cls("", "", max_tokens=max_tokens)

    @classmethod
    def from_env(cls, *, max_tokens: int) -> "RemotePlanner":
        return cls.from_config({
            "provider": "deepseek",
            "base_url": os.getenv("DEEPSEEK_BASE_URL", ""),
            "api_key": os.getenv("DEEPSEEK_API_KEY", ""),
            "model": os.getenv("DEEPSEEK_MODEL", "").strip() or cls.model,
            "timeout": os.getenv("DEEPSEEK_TIMEOUT_SECONDS", "20"),
            "max_tokens": max_tokens,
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

    def chat_json(self, messages: list[dict[str, str]]) -> dict:
        """Send chat messages to the configured remote LLM and return the parsed JSON object."""
        if not self.endpoint or not self.api_key:
            raise RemotePlannerError("请先在远程模型设置中配置 Base URL 和 API Key。")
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
                trust_env=self.endpoint.startswith("https://"),
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise RemotePlannerTimeout("远程模型请求超时") from None
        except httpx.HTTPStatusError as error:
            raise RemotePlannerError(f"远程模型返回 HTTP {error.response.status_code}") from None
        except (httpx.RequestError, UnicodeError):
            raise RemotePlannerError("无法请求远程模型") from None
        try:
            content = response.json()["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("missing content")
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
            parsed = json.loads(cleaned)
            if not isinstance(parsed, dict):
                raise ValueError("response is not JSON object")
            return parsed
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError) as error:
            raise RemotePlannerError(f"远程模型返回了无效的 JSON（{error}）。") from None

    def plan(
        self,
        text: str,
        current: dict | None = None,
        history: list[dict[str, str]] | None = None,
        *,
        local_midi_info: dict | None = None,
        assistant_context: dict | None = None,
    ) -> dict:
        if not self.endpoint or not self.api_key:
            raise RemotePlannerError("请先在远程模型设置中配置 Base URL 和 API Key。")
        try:
            rhyme_reference = RhymeBook(data_dir() / "xinyun.sqlite3").prompt_context(text)
        except sqlite3.Error:
            rhyme_reference = None
        messages = build_messages(
            text,
            current,
            history or [],
            self.context_limit,
            rhyme_reference=rhyme_reference,
            local_midi_info=local_midi_info,
            assistant_context=assistant_context,
        )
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
                trust_env=self.endpoint.startswith("https://"),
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
    if url.scheme == "http" and url.host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("远程模型 Base URL 必须使用 HTTPS；只有本机回环地址可以使用 HTTP。")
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
    if not isinstance(value, dict) or value.get("type") not in {"edit", "question", "generate", "reply"}:
        raise ValueError("invalid response type")
    if value["type"] == "question":
        if (set(value) != {"type", "question"} or not isinstance(value["question"], str)
                or not value["question"].strip() or len(value["question"]) > 500
                or re.search(r"[\ud800-\udfff]", value["question"])):
            raise ValueError("invalid question")
        return value
    if value["type"] == "reply":
        if (set(value) != {"type", "reply"} or not isinstance(value["reply"], str)
                or not value["reply"].strip() or len(value["reply"]) > 4000
                or re.search(r"[\ud800-\udfff]", value["reply"])):
            raise ValueError("invalid reply")
        return value
    if value["type"] == "generate":
        allowed_top = {"type", "plan", "seed_melody", "generation_options"}
        if not {"type", "plan"} <= set(value) or set(value) - allowed_top or not isinstance(value["plan"], dict):
            raise ValueError("invalid generation response")
        plan = value["plan"]
        required = {"tempo", "key", "mode", "meter", "bars", "style", "tracks"}
        if set(plan) - required - {"warnings", "title"} or not required <= set(plan):
            raise ValueError("invalid generation plan")
        if "title" in plan and (not isinstance(plan["title"], str) or len(plan["title"]) > 100):
            raise ValueError("invalid generation title")
        meter = plan["meter"]
        if not isinstance(meter, list) or tuple(meter) not in METERS or any(type(item) is not int for item in meter):
            raise ValueError("invalid generation meter")
        bar_ticks = meter[0] * PPQ * 4 // meter[1]
        seed_melody = value.get("seed_melody")
        if seed_melody is not None:
            if not isinstance(seed_melody, list) or not 2 <= len(seed_melody) <= 32:
                raise ValueError("invalid seed melody")
            for note in seed_melody:
                if not isinstance(note, dict) or type(note.get("degree")) is not int or not -14 <= note["degree"] <= 14 or type(note.get("tick")) is not int or not 0 <= note["tick"] < bar_ticks or type(note.get("duration")) is not int or not 1 <= note["duration"] <= 3840:
                    raise ValueError("invalid seed melody")
        gen_opts = value.get("generation_options")
        if gen_opts is not None:
            validate_generation_options(
                gen_opts,
                allowed_keys={"density", "track_density", "temperature", "seed"},
                error_cls=ValueError,
            )
        return value
    operations = value.get("operations")
    if not {"type", "operations"} <= set(value) or set(value) - {"type", "operations", "summary"} or not isinstance(operations, list) or not operations or len(operations) > 100:
        raise ValueError("invalid operations")
    if "summary" in value and value["summary"] is not None:
        if not isinstance(value["summary"], str) or len(value["summary"]) > 300 or re.search(r"[\ud800-\udfff]", value["summary"]):
            raise ValueError("invalid edit summary")
    if any(not isinstance(operation, dict) or not isinstance(operation.get("type"), str) for operation in operations):
        raise ValueError("invalid operation")
    return value
