"""Phase 0: prove the inference substrate before anything is built on it.

Two capabilities decide whether the typed-state architecture holds, and both are
launch-flag dependent under SGLang:

  * tool calling      — needs a Qwen-matched --tool-call-parser
  * constrained JSON  — needs a grammar backend (xgrammar / outlines)

These probes talk raw OpenAI-compatible HTTP rather than through the crew's call
layer, so a failure is attributable to the server and not to a layer above it.
"""

from __future__ import annotations

import json
from enum import StrEnum

import httpx
from pydantic import BaseModel

STRUCTURED_TRIALS = 5
TIMEOUT = 30.0
# The constrained-JSON probe tests the grammar, so its budget must never be what
# fails it. crew-local thinks first: Qwen4 spends 200-470 tokens before the JSON,
# and at 512 a try was cut off mid-string and read as a grammar fault (crew#1061).
# At 4096 the same request was valid 3/3, 435-697 tokens in all.
STRUCTURED_MAX_TOKENS = 4096
# Time for the whole budget at the Spark's slowest measured decode, the 27B's
# ~31 tok/s for one request (about 130 s), so a long think ends on its tokens,
# not on the client's clock.
STRUCTURED_TIMEOUT = 180.0


class Status(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    SKIP = "skip"


class ProbeResult(BaseModel):
    check: str
    status: Status
    detail: str
    hint: str | None = None


def _headers() -> dict[str, str]:
    """The proxy's key, as every other call the crew makes sends it.

    The probes used to send none, so the doctor could only reach the model
    server directly and got a 401 from the proxy the crew actually uses. It
    checks the path a tick takes, or it checks nothing the crew depends on.
    """
    from crew_org.llm import api_key  # noqa: PLC0415

    return {"Authorization": f"Bearer {api_key()}"}


def probe_models(base_url: str) -> tuple[ProbeResult, str | None]:
    """0a/0b — endpoint reachable, and what is it actually serving?"""
    try:
        r = httpx.get(f"{base_url}/models", headers=_headers(), timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json().get("data", [])
    except httpx.HTTPError as exc:
        return (
            ProbeResult(
                check="endpoint reachable",
                status=Status.FAIL,
                detail=f"{type(exc).__name__}: {exc}",
                hint="Is the LiteLLM proxy up (mqucifer/infra compose/mac/litellm), is the "
                "model server behind it running, and is CREW_LLM_API_KEY its master key?",
            ),
            None,
        )
    if not data:
        return (
            ProbeResult(
                check="endpoint reachable",
                status=Status.FAIL,
                detail="/v1/models returned no models",
                hint="The server is up but serving nothing.",
            ),
            None,
        )
    from crew_org.llm import unserved, unserved_message  # noqa: PLC0415

    if missing := unserved([str(m.get("id")) for m in data]):
        # Every role's alias, not only the one probed: a missing one fails mid-tick.
        return (
            ProbeResult(
                check="crew aliases served",
                status=Status.FAIL,
                detail=unserved_message(missing).splitlines()[0],
                hint=" ".join(line.strip() for line in unserved_message(missing).splitlines()[1:]),
            ),
            None,
        )
    served = data[0].get("id")
    return (
        ProbeResult(
            check="endpoint reachable",
            status=Status.PASS,
            detail=f"serving {served!r}" + (f" (+{len(data) - 1} more)" if len(data) > 1 else ""),
        ),
        served,
    )


def _chat(base_url: str, model: str, *, timeout: float = TIMEOUT, **body) -> dict:
    r = httpx.post(
        f"{base_url}/chat/completions",
        json={"model": model, **body},
        headers=_headers(),
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json()


def _reasoning_tokens(response: dict) -> int:
    """Reasoning token count, wherever this hop happens to put it.

    SGLang reports it at the top of `usage`; LiteLLM nests it under
    `completion_tokens_details`.
    """
    usage = response.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    return usage.get("reasoning_tokens") or details.get("reasoning_tokens") or 0


def probe_chat(base_url: str, model: str) -> ProbeResult:
    """0b — a basic completion round-trips *with content*.

    Reasoning models spend the token budget thinking before they answer, so a
    small `max_tokens` returns an empty `content` and a `length` finish. That
    is a failure, not a pass — checking only for the absence of an exception
    would wave it through.
    """
    try:
        out = _chat(
            base_url,
            model,
            messages=[{"role": "user", "content": "Reply with the single word: ready"}],
            max_tokens=512,
            temperature=0.0,
        )
        choice = out["choices"][0]
        text = choice["message"].get("content") or ""
        finish = choice.get("finish_reason")
        reasoning = _reasoning_tokens(out)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            check="chat completion", status=Status.FAIL, detail=f"{type(exc).__name__}: {exc}"
        )

    if not text.strip():
        return ProbeResult(
            check="chat completion",
            status=Status.FAIL,
            detail=f"empty content (finish_reason={finish!r}, {reasoning} reasoning tokens)",
            hint="The model answered with nothing. If it spent the budget reasoning, raise "
            "max_tokens; agents need headroom above their thinking.",
        )

    note = f" after {reasoning} reasoning tokens" if reasoning else ""
    return ProbeResult(
        check="chat completion",
        status=Status.PASS,
        detail=f"responded {text.strip()[:30]!r}{note}",
    )


def probe_context(base_url: str, model: str) -> ProbeResult:
    """0e — how much context is there for the constitution plus issue history?"""
    try:
        r = httpx.get(f"{base_url}/models", headers=_headers(), timeout=TIMEOUT)
        r.raise_for_status()
        entry = next(m for m in r.json()["data"] if m.get("id") == model)
        length = entry.get("max_model_len") or _proxy_window(base_url, model)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            check="context length", status=Status.WARN, detail=f"could not determine: {exc}"
        )
    if not length:
        return ProbeResult(
            check="context length",
            status=Status.WARN,
            detail="not reported by this endpoint",
            hint="The proxy does not declare this alias's window. Set "
            "model_info.max_input_tokens on it in mqucifer/infra compose/mac/litellm/config.yaml.",
        )
    if length < 16384:
        return ProbeResult(
            check="context length",
            status=Status.WARN,
            detail=f"{length:,} tokens",
            hint="Tight for a constitution plus issue history. Expect truncation failures "
            "that look like the model being stupid.",
        )
    return ProbeResult(check="context length", status=Status.PASS, detail=f"{length:,} tokens")


def _proxy_window(base_url: str, model: str) -> int | None:
    """The alias's window as the LiteLLM proxy declares it, or None.

    `/models` through the proxy carries no window. The proxy's own model info
    does, when the alias sets `model_info.max_input_tokens`, and LiteLLM uses
    that value itself to check a request fits before sending it.
    """
    try:
        r = httpx.get(f"{base_url}/model/info", headers=_headers(), timeout=TIMEOUT)
        r.raise_for_status()
    except httpx.HTTPError:
        return None
    for entry in r.json().get("data", []):
        if entry.get("model_name") == model:
            return (entry.get("model_info") or {}).get("max_input_tokens")
    return None


def probe_thinking_control(base_url: str, model: str) -> ProbeResult:
    """Can reasoning be switched off per request?

    Not a gate — a cost lever. Thinking is worth paying for on judgment-heavy
    roles and waste on mechanical ones, but only if it can be controlled.
    """
    try:
        out = _chat(
            base_url,
            model,
            messages=[{"role": "user", "content": "Reply with the single word: ready"}],
            max_tokens=512,
            temperature=0.0,
            chat_template_kwargs={"enable_thinking": False},
        )
        reasoning = _reasoning_tokens(out)
        text = out["choices"][0]["message"].get("content") or ""
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            check="thinking control",
            status=Status.WARN,
            detail=f"request rejected: {type(exc).__name__}",
            hint="Reasoning cannot be disabled per request; every role pays for thinking.",
        )

    if reasoning == 0 and text.strip():
        return ProbeResult(
            check="thinking control",
            status=Status.PASS,
            detail="enable_thinking=false honoured (0 reasoning tokens)",
        )
    return ProbeResult(
        check="thinking control",
        status=Status.WARN,
        detail=f"still spent {reasoning} reasoning tokens",
        hint="Mechanical roles will pay for thinking they do not need.",
    )


TOOL_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "set_card_status",
            "description": "Move a board card to a new status column.",
            "parameters": {
                "type": "object",
                "properties": {
                    "card": {"type": "integer", "description": "Issue number"},
                    "status": {"type": "string", "description": "Target column"},
                },
                "required": ["card", "status"],
            },
        },
    }
]


def probe_tool_calling(base_url: str, model: str) -> ProbeResult:
    """0c — does the server emit well-formed tool_calls?

    Without this, a role can't read files inside its call (ADR 0024), and the
    delivery tier is not viable.
    """
    try:
        out = _chat(
            base_url,
            model,
            messages=[{"role": "user", "content": "Move card 42 to the QAing column."}],
            tools=TOOL_SPEC,
            tool_choice="auto",
            max_tokens=256,
            temperature=0.0,
        )
        message = out["choices"][0]["message"]
        calls = message.get("tool_calls")
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            check="tool calling",
            status=Status.FAIL,
            detail=f"{type(exc).__name__}: {exc}",
            hint="Server rejected the request. Launch SGLang with a Qwen tool-call parser.",
        )

    if not calls:
        return ProbeResult(
            check="tool calling",
            status=Status.FAIL,
            detail=f"no tool_calls; model replied in prose: {str(message.get('content'))[:60]!r}",
            hint="Launch SGLang with --tool-call-parser qwen25 (or the parser matching this "
            "model). Until then, agents cannot use tools reliably.",
        )

    try:
        args = json.loads(calls[0]["function"]["arguments"])
    except (KeyError, json.JSONDecodeError) as exc:
        return ProbeResult(
            check="tool calling",
            status=Status.FAIL,
            detail=f"tool_calls present but arguments unparseable: {exc}",
            hint="The tool-call parser is mismatched to the model's output format.",
        )

    if "card" not in args or "status" not in args:
        return ProbeResult(
            check="tool calling",
            status=Status.WARN,
            detail=f"called with incomplete arguments: {args}",
            hint="Parsing works but the model omits required fields; tighten tool descriptions.",
        )
    name = calls[0]["function"]["name"]
    return ProbeResult(check="tool calling", status=Status.PASS, detail=f"called {name}{args}")


STORY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "points": {"type": "integer"},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "points", "acceptance_criteria"],
    "additionalProperties": False,
}


def probe_structured_output(
    base_url: str, model: str, trials: int = STRUCTURED_TRIALS
) -> ProbeResult:
    """0d — does constrained decoding return schema-valid JSON, repeatably?

    The whole output_pydantic typed-state design rests on this. One lucky pass
    proves nothing, so it is run repeatedly.

    It asks with thinking on, as the roles do, so the grammar is tested where
    it starts: after the reasoning parser has taken the thinking out. A try cut
    off by its budget says `finish: length`, and the hint then names the budget,
    not the grammar backend, since the fix for one is no fix for the other.
    """
    ok = 0
    cut_off = 0
    last_error = ""
    for _ in range(trials):
        finish = None
        try:
            out = _chat(
                base_url,
                model,
                messages=[
                    {
                        "role": "user",
                        "content": "Write one user story about reporting sprint cycle time.",
                    }
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "story", "schema": STORY_SCHEMA, "strict": True},
                },
                max_tokens=STRUCTURED_MAX_TOKENS,
                temperature=0.0,
                timeout=STRUCTURED_TIMEOUT,
            )
            choice = out["choices"][0]
            finish = choice.get("finish_reason")
            payload = json.loads(choice["message"]["content"])
            if all(k in payload for k in STORY_SCHEMA["required"]):
                ok += 1
                continue
            last_error = f"missing keys in {sorted(payload)}"
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
        if finish == "length":
            cut_off += 1
            last_error += " (finish: length)"

    budget_hint = (
        f"{cut_off} of {trials} tries ran out of max_tokens={STRUCTURED_MAX_TOKENS} "
        "(finish: length) before the JSON closed. That is the budget, not the grammar: "
        "check how long this model thinks before it answers, and raise "
        "STRUCTURED_MAX_TOKENS above it."
    )
    if ok == trials:
        return ProbeResult(
            check="constrained JSON", status=Status.PASS, detail=f"{ok}/{trials} schema-valid"
        )
    if ok == 0:
        return ProbeResult(
            check="constrained JSON",
            status=Status.FAIL,
            detail=f"0/{trials} schema-valid — {last_error}",
            hint=budget_hint
            if cut_off
            else "Launch SGLang with a grammar backend (--grammar-backend xgrammar). "
            "Without it, every task degrades to the SCHEMA repair path.",
        )
    return ProbeResult(
        check="constrained JSON",
        status=Status.WARN,
        detail=f"only {ok}/{trials} schema-valid — {last_error}",
        hint=budget_hint
        if cut_off
        else "Unreliable structured output. Expect frequent SCHEMA retries; consider a "
        "grammar backend or tighter schemas.",
    )


def probe_crew(base_url: str, model: str) -> ProbeResult:
    """The whole stack: the crew's call layer -> proxy -> server -> a validated answer.

    Every earlier probe can pass while this fails, because the call layer adds the
    role's text, the answer's schema and its validation on top (ADR 0025). Costs
    real tokens and a minute or so, so it is opt-in.
    """
    from pydantic import BaseModel as _BaseModel  # noqa: PLC0415

    from crew_org import calls  # noqa: PLC0415

    class _Probe(_BaseModel):
        title: str
        stories: list[str]

    def send(body: dict) -> dict:
        return _chat(base_url, model, **{k: v for k, v in body.items() if k != "model"})

    try:
        epic = calls.ask(
            "product_owner",
            [
                calls.Part(
                    "task",
                    "Goal: report how the crew is performing.\n"
                    "Propose exactly ONE epic that delivers part of it.",
                )
            ],
            _Probe,
            expected="An epic title and candidate story titles.",
            send=send,
        )
    except calls.Refused as exc:
        return ProbeResult(
            check="call-layer round-trip",
            status=Status.FAIL,
            detail=str(exc)[:160],
            hint="The answer never validated. Expect the SCHEMA repair path to carry the "
            "load, and check that max_tokens leaves room above reasoning.",
        )
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            check="call-layer round-trip",
            status=Status.FAIL,
            detail=f"{type(exc).__name__}: {exc}"[:160],
            hint="The substrate is sound but the call layer cannot drive it. Check the "
            "alias exists on the proxy.",
        )
    return ProbeResult(
        check="call-layer round-trip",
        status=Status.PASS,
        detail=f"typed output: {epic.title!r}, {len(epic.stories)} stories",
    )


def run_all(base_url: str, model: str | None = None, *, deep: bool = False) -> list[ProbeResult]:
    """Run the Phase 0 gate in order. Later checks are skipped if earlier ones fail."""
    reach, served = probe_models(base_url)
    results = [reach]
    if reach.status is Status.FAIL:
        for check in (
            "chat completion",
            "tool calling",
            "constrained JSON",
            "context length",
            "thinking control",
        ):
            results.append(
                ProbeResult(check=check, status=Status.SKIP, detail="endpoint unreachable")
            )
        return results

    target = model or served
    assert target is not None
    chat = probe_chat(base_url, target)
    results.append(chat)
    if chat.status is Status.FAIL:
        for check in ("tool calling", "constrained JSON", "context length", "thinking control"):
            results.append(
                ProbeResult(check=check, status=Status.SKIP, detail="chat completion failed")
            )
        return results

    results.append(probe_tool_calling(base_url, target))
    results.append(probe_structured_output(base_url, target))
    results.append(probe_context(base_url, target))
    results.append(probe_thinking_control(base_url, target))
    if deep:
        results.append(probe_crew(base_url, target))
    return results
