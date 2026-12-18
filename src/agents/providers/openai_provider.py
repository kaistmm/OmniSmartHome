from __future__ import annotations

import json
import os
import re
import time
import importlib
from typing import Any, Dict, Optional, Sequence


_openai_module = importlib.import_module("openai")
APIStatusError = _openai_module.APIStatusError
OpenAI = _openai_module.OpenAI

from src.agents.providers.base import (
    EmptyLLMResponseError,
    LLMProvider,
    LLMRetryExhaustedError,
    NonRetryableLLMError,
    _normalize_messages,
)
from src.agents.types import ChatMessage


# OpenAI's gpt-5 family (and the o-series) accepts ONLY the default temperature
# and rejects anything else with HTTP 400 ("'temperature' does not support 0.0
# with this model"). The evaluators build their judges at temperature=0.0 for
# reproducibility, so every judge call against gpt-5-mini raised -- and
# single_judge_call (episode_evaluation/common.py) swallows exceptions into the
# letter "Error", which run_judge_panel turns into score -1 / "Judge Error".
# Silent, and it voids the episode.
_REASONING_ONLY_DEFAULT_TEMP = re.compile(r"^(gpt-5|o[134])(\b|[-_.])", re.I)


def _vertex_access_token(sa_json_path: str) -> tuple[str, float]:
    """Mint a Google OAuth2 access token (cloud-platform scope) from a
    service-account JSON. google-auth is not in the venv, so the RS256 JWT is
    signed with the openssl CLI; returns (token, expiry_epoch)."""
    import base64
    import json as _json
    import subprocess
    import tempfile

    import requests

    with open(sa_json_path, encoding="utf-8") as f:
        sa = _json.load(f)
    now = int(time.time())
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    hdr = b64(_json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = b64(
        _json.dumps(
            {
                "iss": sa["client_email"],
                "scope": "https://www.googleapis.com/auth/cloud-platform",
                "aud": sa["token_uri"],
                "iat": now,
                "exp": now + 3600,
            }
        ).encode()
    )
    signing_input = f"{hdr}.{claim}".encode()
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as pem:
        pem.write(sa["private_key"])
        pem_path = pem.name
    try:
        sig = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", pem_path],
            input=signing_input,
            capture_output=True,
            check=True,
        ).stdout
    finally:
        os.unlink(pem_path)
    resp = requests.post(
        sa["token_uri"],
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": f"{hdr}.{claim}.{b64(sig)}",
        },
        timeout=30,
    )
    resp.raise_for_status()
    tok = resp.json()
    return tok["access_token"], time.time() + float(tok.get("expires_in", 3600))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"", "0", "false", "no", "off"}


def _extract_error_message(exc: BaseException) -> str:
    pieces: list[str] = []

    raw = str(exc).strip()
    if raw:
        pieces.append(raw)

    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        if isinstance(nested, dict):
            nested_message = nested.get("message")
            if isinstance(nested_message, str) and nested_message.strip():
                pieces.append(nested_message.strip())
        top_message = body.get("message")
        if isinstance(top_message, str) and top_message.strip():
            pieces.append(top_message.strip())
    elif isinstance(body, str) and body.strip():
        pieces.append(body.strip())

    deduped: list[str] = []
    for piece in pieces:
        if piece not in deduped:
            deduped.append(piece)

    return " | ".join(deduped)


def _is_context_overflow_error(message: str) -> bool:
    text = message.lower()
    markers = (
        "maximum context length",
        "reduce the length of the input messages",
        "parameter=input_tokens",
        "input_tokens",
    )
    return any(marker in text for marker in markers)


def _log_usage(model: str, usage: Any) -> None:
    """Append {ts, model, prompt/completion/total tokens, details} as one JSON
    line to SIMUHOME_USAGE_LOG (no-op when unset or usage missing)."""
    path = os.getenv("SIMUHOME_USAGE_LOG")
    if not path or usage is None:
        return
    try:
        rec = {"ts": time.time(), "model": model}
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            rec[k] = getattr(usage, k, None)
        for k in ("prompt_tokens_details", "completion_tokens_details"):
            d = getattr(usage, k, None)
            if d is not None:
                rec[k] = d.model_dump() if hasattr(d, "model_dump") else str(d)
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


class OpenAIChatProvider(LLMProvider):
    """
    Unified OpenAI-compatible provider.
    Requires explicit API base/key values from caller-side resolution.
    """

    def __init__(
        self,
        *,
        model: str,
        temperature: float = 1.0,
        seed: int = 42,
        api_key: str,
        api_base: str,
        timeout: Optional[float] = None,
        max_retries: int = 10,
    ):
        self.model = model
        self.temperature = temperature
        self.seed = seed
        self.max_retries = max_retries

        resolved_base = api_base.strip()
        resolved_key = api_key.strip()
        if not resolved_base:
            raise ValueError("api_base must be provided explicitly")
        if not resolved_key:
            raise ValueError("api_key must be provided explicitly")

        # Vertex AI OpenAI-compatible endpoint: auth is a short-lived OAuth2
        # bearer minted from a service-account JSON (SIMUHOME_VERTEX_SA_JSON),
        # refreshed before expiry; the spec's api_key is a placeholder.
        self._is_vertex = "aiplatform.googleapis.com" in (resolved_base or "").lower()
        self._vertex_sa_json = os.getenv("SIMUHOME_VERTEX_SA_JSON", "").strip()
        self._vertex_token_exp = 0.0
        # Vertex serves gemini-2.5-flash with a shallower default thinking
        # budget than OpenRouter's reasoning={"enabled":true} (measured on the
        # real 7k-token ReAct prompt: 127 vs 199 reasoning tokens);
        # reasoning_effort="high" restores parity (199). Opt-in per arm.
        self._vertex_reasoning_effort = os.getenv("SIMUHOME_VERTEX_REASONING_EFFORT", "").strip() or None
        # Vertex safety filter. gemini-3.7-flash on Vertex returned an EMPTY
        # message with finish_reason=content_filter on 4/1360 benchmark_final
        # episodes (deterministic across 3 re-runs; the same inputs pass on
        # OpenRouter and on 2.5-flash). SIMUHOME_VERTEX_SAFETY_OFF=1 sends
        # extra_body.google.safety_settings with threshold OFF for the four
        # harm categories; any other value is used as the threshold verbatim
        # (e.g. BLOCK_ONLY_HIGH). Unset keeps Vertex defaults -- opt-in per arm.
        raw_safety = os.getenv("SIMUHOME_VERTEX_SAFETY_OFF", "").strip()
        self._vertex_safety_threshold = (
            None if not raw_safety else ("OFF" if raw_safety in ("1", "true", "yes") else raw_safety)
        )
        if self._is_vertex:
            if not self._vertex_sa_json:
                raise ValueError(
                    "Vertex api_base needs SIMUHOME_VERTEX_SA_JSON (service-account json path)"
                )
            resolved_key, self._vertex_token_exp = _vertex_access_token(self._vertex_sa_json)
        self._is_openrouter = "openrouter.ai" in (resolved_base or "").lower()
        self._is_gemini_compat = "generativelanguage.googleapis.com" in (
            resolved_base or ""
        ).lower()
        # DashScope (Alibaba Model Studio) compatible-mode: the omni models
        # REJECT non-streaming calls, so responses are streamed and the deltas
        # reassembled; text-only output is requested (no TTS), the seed param
        # is not sent, and if the service 400s on response_format the call is
        # retried without it (structured output enforcement is best-effort
        # there -- the ReAct parser still validates the JSON it gets back).
        self._is_dashscope = "dashscope" in (resolved_base or "").lower() or (
            "aliyuncs.com" in (resolved_base or "").lower()
        ) or _env_bool("SIMUHOME_LLM_STREAM", False)
        self._dashscope_skip_response_format = False
        # qwen3.8-omni-flash (2026-09-20), all opt-in, DashScope branch only:
        #   SIMUHOME_DASHSCOPE_MULTICHANNEL=1      top-level body use_multichannel=true -- 2-ch stereo /
        #                                          4-ch FOA (W,Y,Z,X) audio is parsed spatially, not as mono
        #   SIMUHOME_DASHSCOPE_REASONING_EFFORT=.. body reasoning_effort (model default xhigh; "none" = no thinking)
        #   SIMUHOME_DASHSCOPE_NO_RESPONSE_FORMAT=1 never send response_format (pre-sets the 400 fallback flag)
        self._dashscope_multichannel = _env_bool("SIMUHOME_DASHSCOPE_MULTICHANNEL", False)
        self._dashscope_reasoning_effort = (
            os.getenv("SIMUHOME_DASHSCOPE_REASONING_EFFORT", "").strip() or None
        )
        if _env_bool("SIMUHOME_DASHSCOPE_NO_RESPONSE_FORMAT", False):
            self._dashscope_skip_response_format = True
        self._openrouter_require_parameters = _env_bool(
            "OPENROUTER_REQUIRE_PARAMETERS", False
        )
        self._openrouter_response_healing = _env_bool(
            "OPENROUTER_ENABLE_RESPONSE_HEALING", True
        )
        # OpenRouter thinking control. gemini-3.x runs dynamic thinking on its
        # own, but gemini-2.5-flash ships it OFF (measured: reasoning_tokens=0
        # with no parameter, 95 with {"enabled": true}) and does not accept
        # reasoning_effort at all. SIMUHOME_OPENROUTER_REASONING carries the
        # reasoning body verbatim as JSON -- '{"enabled": true}' or
        # '{"max_tokens": 1024}'. Unset leaves the provider default untouched,
        # so arms that do not set it behave exactly as before.
        self._openrouter_reasoning = None
        raw_reasoning = os.getenv("SIMUHOME_OPENROUTER_REASONING", "").strip()
        if raw_reasoning:
            try:
                parsed = json.loads(raw_reasoning)
            except ValueError as error:
                raise ValueError(
                    "SIMUHOME_OPENROUTER_REASONING must be JSON "
                    f"(got {raw_reasoning!r}): {error}"
                ) from error
            if not isinstance(parsed, dict):
                raise ValueError(
                    "SIMUHOME_OPENROUTER_REASONING must be a JSON object, "
                    f"got {type(parsed).__name__}"
                )
            self._openrouter_reasoning = parsed
        # gemma4's chat template defaults enable_thinking to false, so thinking
        # must be requested per-call (disable with SIMUHOME_GEMMA_THINKING=0).
        # User rule (09-02): gemma always runs with thinking OFF. Opt back in
        # per-run with SIMUHOME_GEMMA_THINKING=1 only if that rule is revoked.
        self._gemma_thinking = "gemma" in (model or "").lower() and _env_bool(
            "SIMUHOME_GEMMA_THINKING", False
        )

        self._client = OpenAI(
            api_key=resolved_key,
            base_url=resolved_base,
            timeout=timeout,
        )

    def generate(
        self,
        messages: Sequence[ChatMessage],
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        if self._is_vertex and time.time() > self._vertex_token_exp - 300:
            token, self._vertex_token_exp = _vertex_access_token(self._vertex_sa_json)
            self._client.api_key = token
        oa_msgs = _normalize_messages(messages)
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "messages": oa_msgs,
        }
        # Omit temperature for the reasoning-only-default family so the server
        # default (1) applies; every other model keeps the explicit value.
        if not _REASONING_ONLY_DEFAULT_TEMP.match(self.model or ""):
            kwargs["temperature"] = self.temperature
        if not self._is_gemini_compat and not self._is_dashscope:
            kwargs["seed"] = self.seed
        if response_format and not (
            self._is_dashscope and self._dashscope_skip_response_format
        ):
            kwargs["response_format"] = response_format
        if self._is_dashscope:
            kwargs["stream"] = True
            ds_body: Dict[str, Any] = {"modalities": ["text"]}
            if self._dashscope_multichannel:
                ds_body["use_multichannel"] = True
            if self._dashscope_reasoning_effort:
                ds_body["reasoning_effort"] = self._dashscope_reasoning_effort
            kwargs["extra_body"] = ds_body
            # Per-call token accounting (SIMUHOME_USAGE_LOG=<jsonl path>): ask
            # for the trailing usage chunk and append one line per response.
            if os.getenv("SIMUHOME_USAGE_LOG"):
                kwargs["stream_options"] = {"include_usage": True}

        if self._is_vertex and self._vertex_reasoning_effort:
            kwargs["reasoning_effort"] = self._vertex_reasoning_effort
        if self._is_vertex and self._vertex_safety_threshold:
            # Wire format per Google's Vertex chat-completions docs: the JSON
            # body carries a top-level "extra_body" object with "google"
            # inside it (the SDK's extra_body= kwarg is merged into the body,
            # so the nesting has to be spelled out here). A top-level
            # "google" key is accepted (200) but silently ignored: the 4
            # content_filter episodes came back byte-identical with it.
            body = kwargs.setdefault("extra_body", {})
            body.setdefault("extra_body", {})["google"] = {
                "safety_settings": [
                    {"category": category, "threshold": self._vertex_safety_threshold}
                    for category in (
                        "HARM_CATEGORY_HARASSMENT",
                        "HARM_CATEGORY_HATE_SPEECH",
                        "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                        "HARM_CATEGORY_DANGEROUS_CONTENT",
                    )
                ]
            }

        if self._is_openrouter:
            extra_body: Dict[str, Any] = {}
            if self._openrouter_require_parameters:
                extra_body["provider"] = {"require_parameters": True}
            if self._openrouter_response_healing:
                extra_body["plugins"] = [{"id": "response-healing"}]
            if self._openrouter_reasoning is not None:
                extra_body["reasoning"] = dict(self._openrouter_reasoning)
            if extra_body:
                kwargs["extra_body"] = extra_body

        if self._gemma_thinking:
            body = kwargs.setdefault("extra_body", {})
            body.setdefault("chat_template_kwargs", {})["enable_thinking"] = True

        last_error: BaseException | None = None
        retries = 0
        max_attempts = self.max_retries + 1

        while retries < max_attempts:
            try:
                if self._is_dashscope:
                    stream = self._client.chat.completions.create(**kwargs)
                    pieces = []
                    usage = None
                    finish_reason = None
                    for chunk in stream:
                        if not getattr(chunk, "choices", None):
                            usage = getattr(chunk, "usage", None) or usage
                            continue
                        finish_reason = (
                            getattr(chunk.choices[0], "finish_reason", None) or finish_reason
                        )
                        delta = chunk.choices[0].delta
                        piece = getattr(delta, "content", None)
                        if piece:
                            pieces.append(piece)
                    content = "".join(pieces)
                    _log_usage(self.model, usage)
                    if not content:
                        # same diagnosis as the non-stream path: a thinking model that
                        # burnt the output budget on reasoning ends with length + no text
                        detail = getattr(usage, "completion_tokens_details", None)
                        raise EmptyLLMResponseError(
                            "LLM response content was empty "
                            f"(finish_reason={finish_reason}, "
                            f"completion_tokens={getattr(usage, 'completion_tokens', None)}, "
                            f"reasoning_tokens={getattr(detail, 'reasoning_tokens', None)})"
                        )
                    return content
                resp = self._client.chat.completions.create(**kwargs)
                content = resp.choices[0].message.content
                if not content:
                    # Say WHY it is empty: a thinking model that spent the whole
                    # output budget on reasoning reports finish_reason=length
                    # with reasoning_tokens>0, a safety block reports
                    # content_filter -- the marker detail is the only place
                    # this is visible after the fact.
                    choice = resp.choices[0]
                    usage = getattr(resp, "usage", None)
                    detail = getattr(usage, "completion_tokens_details", None)
                    reasoning_tokens = getattr(detail, "reasoning_tokens", None)
                    raise EmptyLLMResponseError(
                        "LLM response content was empty "
                        f"(finish_reason={getattr(choice, 'finish_reason', None)}, "
                        f"completion_tokens={getattr(usage, 'completion_tokens', None)}, "
                        f"reasoning_tokens={reasoning_tokens})"
                    )
                return content
            except EmptyLLMResponseError as e:
                raise
            except APIStatusError as e:
                last_error = e
                message = _extract_error_message(e)
                status_code = getattr(e, "status_code", None)
                # DashScope answers a slow server-side ingest of the inlined media
                # with HTTP 400 "Download multimodal file timed out" (seen on ~8% of
                # first calls at 32 concurrent multi-MB requests, 2026-09-20; the same
                # payload passes on a retry).  It is transient serving load, not a bad
                # request, so it takes the normal backoff/retry path below.
                transient_ingest = (
                    self._is_dashscope
                    and "download multimodal file timed out" in message.lower()
                )
                if (
                    isinstance(status_code, int)
                    and 400 <= status_code < 500
                    and status_code not in (408, 429)
                    and not transient_ingest
                ):
                    if (
                        self._is_dashscope
                        and not self._dashscope_skip_response_format
                        and "response_format" in message.lower()
                        and "response_format" in kwargs
                    ):
                        # service refused the structured-output param; drop it
                        # for this provider instance and retry immediately
                        self._dashscope_skip_response_format = True
                        kwargs.pop("response_format", None)
                        continue
                    if _is_context_overflow_error(message):
                        raise NonRetryableLLMError(
                            f"LLM context window exceeded: {message}"
                        ) from e
                    raise NonRetryableLLMError(
                        f"LLM request rejected with HTTP {status_code}: {message}"
                    ) from e

                retries += 1
                if retries >= max_attempts:
                    break

                time.sleep(min(5 * retries, 30))
            except Exception as e:
                last_error = e
                message = _extract_error_message(e)
                if _is_context_overflow_error(message):
                    raise NonRetryableLLMError(
                        f"LLM context window exceeded: {message}"
                    ) from e

                retries += 1
                if retries >= max_attempts:
                    break

                time.sleep(min(5 * retries, 30))

        if last_error is None:
            raise LLMRetryExhaustedError("LLM request failed with no response")

        raise LLMRetryExhaustedError(
            f"LLM request exhausted {max_attempts} attempts: {_extract_error_message(last_error)}"
        ) from last_error


__all__ = ["OpenAIChatProvider"]
