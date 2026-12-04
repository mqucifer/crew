"""The crew's own model calls (crew#583, ADR 0025).

One module makes a step's model call. It builds the messages from the role's
entry in `agents.yaml` and the step's named parts, sends them to LiteLLM with the
answer's JSON schema, and validates the answer. A refused answer is asked for
again with the refusal's reason appended, after the answer it refuses; an empty
answer is a refusal with that reason. Every attempt is recorded, with its reason
and the size of each part the step was shown.

This is structured output with schema validation and a re-ask carrying the error,
the pattern the Instructor library made common, over the OpenAI-compatible API
the proxy serves. CrewAI, which the crew used for this, resends identical
messages after a refusal, so the model never saw why: 97 of 609 calls in Sprints
17 to 20 were refused, a third of the Developer's, and sprint-metrics#529 six
times over one criterion. With tools present it drops the answer's schema, so a
read tool and a structured answer can't both be had (ADR 0024).

Staged (ADR 0025): the criteria check is the first step to use it. The others
move only after it is proven on a real epic, a few per pull request.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, NoReturn

import httpx
from pydantic import BaseModel, ValidationError

from crew_org import rulebook
from crew_org.constitution import excerpt
from crew_org.cut_text import check_not_cut_at_a_quote
from crew_org.events import EventKind, record
from crew_org.llm import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_TIMEOUT,
    INCOMPLETE_TOOL_CALL,
    MALFORMED_SAID,
    api_key,
    base_url,
    malformed_tool_call,
)
from crew_org.permissions import load_agents

# Three attempts, as CrewAI gave: the first, and two that are told why.
ATTEMPTS = 3
# Empty answers in a row before the call gives up early. An empty answer is the
# model thinking itself out on a prompt or an answer too big to finish (crew#312),
# and the same prompt again rarely finishes: mqucifer/sprint-metrics#567 answered
# empty ten times in two hours at 82k prompt tokens (2026-10-11). The caller
# decides how to ask again.
EMPTY_LIMIT = 2
# Of a refused answer, how much is sent back with its reason: enough to see what
# was wrong with it, not a second copy of a long answer.
ECHO_CHARS = 4000
# Whitespace in a row, in an answer's JSON, that means it has run away. The server
# holds the answer to the schema, which allows whitespace between any two tokens:
# a model that closes a string early wants a token the schema now forbids, and
# writes whitespace instead, to the token limit. mqucifer/sprint-metrics#567 did,
# 2026-10-11: 8,918 characters of answer, then 84,000 lines of whitespace over 40
# minutes. A real answer has none: line breaks inside its strings are escaped.
RUNAWAY_CHARS = 2000
# How much of the answer before the run is shown to the model with the reason.
RUNAWAY_TAIL = 300
# Seconds before a call that never got a response is asked once more (crew#1020).
# Four from 2026-10-26 to 11-03 each cost their phase a tick, about 30 minutes.
# One try more, not a backoff: a second failure stands, as before.
RETRY_PAUSE = 10.0
# Times a request is asked again when the model server failed it for a tool call the
# model wrote broken (crew#1057). The server is fine and sampling differs each try, so
# it's asked at once. A Developer session stopped at call 39 on 2026-12-04, read as a
# down backend. After the last, the failure is the call's own.
MALFORMED_RETRIES = 2


@dataclass(frozen=True)
class Part:
    """One named part of what a step is shown. Its size is recorded with each call."""

    name: str
    text: str


# How many rounds of tool calls a step may make before it answers: enough to read the
# few files a step finds it needs, not a crawl of the repository. Four was one short for
# mqucifer/sprint-metrics#567 (2026-10-11): twelve reads, then it asked for a 11k-character
# file it could have read, and an answer that asks isn't applied. A round costs seconds.
TOOL_ROUNDS = 6
# Asked once the tool rounds end, when the answer itself is wanted in its form.
ANSWER_NOW = "You have what you need. Give your answer now, in full and in its form."
# Said before the tool rounds. Without it a model that needs nothing more writes its
# whole answer as text, and then again in its form: twice the longest part of a call.
READ_FIRST = (
    "Before you answer, use the tools to read anything you need. When you have what "
    'you need, reply only "Ready.": your answer is asked for next, in its form.'
)


@dataclass(frozen=True)
class Tool:
    """A tool a step's model may call before it answers: its schema, and what runs it.

    `run` takes the call's arguments and returns what the model is told. It never
    raises: what went wrong is the answer, so the model can ask differently.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[[dict[str, Any]], str]
    # What a call of it records beyond its size: names and flags, never what it
    # returned (crew#778). The read tool's path, definition and selection.
    notes: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class Refused(ValueError):
    """Every attempt was refused. The last reason is the message.

    `empty` says the last answers were empty: not a wrong answer but none, which
    asking the same way again doesn't fix.
    """

    def __init__(
        self, reason: str, attempts: int, *, empty: bool = False, answers: tuple[str, ...] = ()
    ) -> None:
        super().__init__(f"refused {attempts} times; the last time: {reason}")
        self.reason = reason
        self.attempts = attempts
        self.empty = empty
        # Each refused answer as the model wrote it, with why. Only for the caller to
        # keep locally: answers never go in the log (ADR 0014).
        self.answers = answers


class ServiceUnavailableError(RuntimeError):
    """The proxy, or the model behind it, can't be reached.

    Named as the client libraries name it, so `llm.backend_down` recognises it and
    no card is blamed for a server that is down.
    """


class NoResponse(ServiceUnavailableError):
    """The call never got a response: no connection, or one dropped before any reply.

    The one failure asked again at once (crew#1020): nothing was generated, so the
    second try repeats no work, and it isn't a timeout, which would only hit the same
    wall again. LiteLLM's 500 naming a connection error is this too: the proxy
    answered, but the model server never did.
    """


class MalformedToolCall(RuntimeError):
    """The model wrote a broken tool call, and the model server failed the request for it.

    A bad reply, not a server that's down (crew#1057): LiteLLM passes it on as a 500, or
    as an error inside a stream. `_sent` asks again, `MALFORMED_RETRIES` times; the last
    stands as the call's own failure, and `tries` holds each one's error. `incomplete`
    says the reply ended inside the call, not that the call was written wrong: the note
    the next try carries says which (crew#1059).
    """

    def __init__(self, said: str, *, incomplete: bool | None = None) -> None:
        super().__init__(said)
        self.tries: tuple[str, ...] = ()
        self.incomplete = _incomplete(said) if incomplete is None else incomplete


def _incomplete(text: str) -> bool:
    """Does this error name a tool call the reply ended inside?"""
    return any(said in text for said in INCOMPLETE_TOOL_CALL)


def _message(error: Any) -> str:
    """An error's message, out of its JSON where it's in one: `{"error": {"message": ...}}`,
    the error object itself, or its text as it came."""
    parsed = error
    if isinstance(error, str):
        try:
            parsed = json.loads(error)
        except json.JSONDecodeError:
            return error
    if isinstance(parsed, dict):
        inner = parsed.get("error", parsed)
        if isinstance(inner, dict) and isinstance(inner.get("message"), str):
            return str(inner["message"])
    return error if isinstance(error, str) else json.dumps(error)


def _malformed(status: int | str, error: Any) -> MalformedToolCall:
    """A broken tool call's error, from where its message begins to where it ends:
    LiteLLM's wrapping around it says nothing the record needs."""
    text = _message(error)
    whole = error if isinstance(error, str) else json.dumps(error)
    # From the whole error: the type that names it may be past what's kept.
    incomplete = _incomplete(whole)
    found = [text.find(said) for said in MALFORMED_SAID if said in text]
    if not found:  # named by its type alone: the whole error
        return MalformedToolCall(f"{status}: {whole[:300]}", incomplete=incomplete)
    said = text[min(found) :]
    for end in ("\n", " Received Model Group"):
        said = said.split(end, 1)[0]
    return MalformedToolCall(f"{status}: {said[:300]}", incomplete=incomplete)


def _server_error(response: httpx.Response) -> ServiceUnavailableError | MalformedToolCall:
    """The proxy's 5xx, as a backend that's down; one that never reached the model, as that;
    one for a tool call the model wrote broken, as the model's bad reply (crew#1057)."""
    if malformed_tool_call(response.text):
        return _malformed(response.status_code, response.text)
    kind = NoResponse if "Connection error" in response.text else ServiceUnavailableError
    return kind(f"{response.status_code}: {response.text[:300]}")


def _stream_error(error: Any, request: httpx.Request) -> Exception:
    """An error the server sent inside a stream, in place of the rest of the answer, read as
    its code would be as a status: a broken tool call's, as the model's bad reply; one with
    no code or a 5xx, as a server that's down; a 4xx, such as a context too long or a rate
    limit, as `raise_for_status` raises it, the call's own failure, not down. A code that
    isn't a number, such as `context_length_exceeded`, names the request's fault: a 400."""
    text = json.dumps(error) if isinstance(error, dict | list) else str(error)
    if malformed_tool_call(text):
        return _malformed((error.get("code") if isinstance(error, dict) else None) or 500, error)
    code = error.get("code") if isinstance(error, dict) else None
    if code in (None, ""):
        status = 500
    else:
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 400
    if status >= 500:
        return ServiceUnavailableError(f"{status} in the stream: {text[:300]}")
    said = f"{status} in the stream: {text[:300]}"
    return httpx.HTTPStatusError(
        said, request=request, response=httpx.Response(status, request=request, text=text)
    )


def role_spec(key: str, step: str | None = None) -> dict[str, Any]:
    """A role's entry in `agents.yaml`, with a step's own goal and backstory over it."""
    spec = load_agents().get(key)
    if spec is None:
        raise KeyError(f"no agent named {key!r} in agents.yaml")
    return {**spec, **(spec.get(step) or {})} if step else dict(spec)


def who(spec: dict[str, Any]) -> str:
    """Who the role is: its backstory, and the established practice of its field, which
    it carries into every step it works (ADR 0035, crew#846)."""
    text = f"You are {spec['role']}. {spec['backstory'].strip()}"
    if background := str(spec.get("background") or "").strip():
        text += f"\n\nThe practice of your field: {background}"
    return text


def system_text(spec: dict[str, Any]) -> str:
    """Who the role is: its backstory, its rules from the constitution, and its goal.

    The words CrewAI put around the same three, without its framing.
    """
    rules = excerpt(*spec.get("constitution", []), role=spec["role"])
    return f"{who(spec)}\n\n{rules}\nYour personal goal is: {spec['goal'].strip()}"


def task_text(
    parts: list[Part],
    expected: str,
    form: dict[str, Any] | None = None,
) -> str:
    """What the step is shown, part by part, what its answer should be, and its form.

    The form is the answer's JSON schema, its field descriptions included. The server
    holds the answer to the schema's shape, but the model reads only the prompt: with
    the schema left out as CrewAI's framing, the Developer put a whole test function
    in `test`, a name field, in every try (crew#583, 2026-10-11). CrewAI sent it the
    same way, after the task.
    """
    shown = "\n\n".join(p.text.strip() for p in parts if p.text.strip())
    text = f"{shown}\n\nYour answer: {expected}" if expected else shown
    if form is not None:
        text += f"\n\n{form_text(form)}"
    return text


def form_text(schema: dict[str, Any]) -> str:
    """An answer's JSON schema as the model reads it: each field, its type and what it is.

    The server holds the answer to the full schema; the prompt's copy says the same in
    about half (lean-prompts plan, L3): the Developer's was 13.5k characters of JSON
    Schema's own wrapping (`title`, `$ref`, `properties`). Every field is written,
    because the server requires each; a list may be empty and a text may be blank where
    its description says so.
    """
    defs = schema.get("$defs") or {}

    def kind(field: dict[str, Any]) -> str:
        if "$ref" in field:
            name = field["$ref"].rsplit("/", 1)[-1]
            target = defs.get(name, {})
            if "enum" in target:
                return "one of " + ", ".join(f"`{v}`" for v in target["enum"])
            return name
        if "anyOf" in field:
            options = [kind(f) for f in field["anyOf"] if f.get("type") != "null"]
            nullable = any(f.get("type") == "null" for f in field["anyOf"])
            return " or ".join(options) + (" or null" if nullable else "")
        if "enum" in field:
            return "one of " + ", ".join(f"`{v}`" for v in field["enum"])
        if field.get("type") == "array":
            return f"list of {kind(field.get('items') or {})}"
        return str(field.get("type", "any"))

    def said(*parts: str) -> str:
        """Sentences joined: a description that doesn't end one is ended first."""
        found = [" ".join(p.split()) for p in parts if p and p.strip()]
        return " ".join(
            p if i == len(found) - 1 or p.endswith((".", ":", "!", "?")) else p + "."
            for i, p in enumerate(found)
        )

    # Each rule is told once in a form, at its first place, however many fields it
    # checks (the Sponsor, 2026-10-17, crew#756): on the Developer's first-answer
    # form, the path rule was told three times.
    said_already: set[str] = set()

    def once(told: list[str]) -> list[str]:
        fresh = [t for t in told if t not in said_already]
        said_already.update(fresh)
        return fresh

    def fields(model: dict[str, Any], told: dict[str, list[str]]) -> list[str]:
        # A field's description, then each rule that checks it, from the rule's own
        # declaration (ADR 0031): a check is told in the form it checks.
        return [
            f"- `{name}` ({kind(field)})"
            + (
                f": {text}"
                if (text := said(str(field.get("description") or ""), *once(told.get(name, []))))
                else ""
            )
            for name, field in (model.get("properties") or {}).items()
        ]

    def heading(name: str, model: dict[str, Any]) -> str:
        told = once(rulebook.told(name).get("", []))
        # Unchanged where nothing is told: the prompt's prefix stays the same.
        text = (
            said(str(model.get("description") or ""), *told) if told else model.get("description")
        )
        return f"**{name}**" + (f": {text}" if text else "")

    lines = [
        "Write your answer as JSON in this form, every field present, each as its "
        "description says.",
        "",
        heading(str(schema.get("title", "Answer")), {}),
        *fields(schema, rulebook.told(str(schema.get("title", "")))),
    ]
    for name, model in defs.items():
        if "properties" not in model:
            continue
        lines += ["", heading(name, model)]
        lines += fields(model, rulebook.told(name))
    return "\n".join(lines)


def _strict(schema: dict[str, Any]) -> dict[str, Any]:
    """The answer's schema as the server holds it: every field required, nothing extra.

    The same shape CrewAI sent, so an answer form reads the same to the model.
    """
    if schema.get("type") == "object" and "properties" in schema:
        schema["required"] = list(schema["properties"])
        schema["additionalProperties"] = False
    for value in schema.values():
        if isinstance(value, dict):
            _strict(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _strict(item)
    return schema


def response_format(answer: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {"name": answer.__name__, "schema": _strict(answer.model_json_schema())},
    }


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _usage(data: dict[str, Any]) -> dict[str, int]:
    """Token counts off a response, reasoning picked out: a shape nobody anticipated is none."""
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        return {}
    found = {
        k: usage[k]
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        if isinstance(usage.get(k), int)
    }
    details = usage.get("completion_tokens_details") or {}
    if isinstance(details, dict) and isinstance(details.get("reasoning_tokens"), int):
        found["reasoning_tokens"] = details["reasoning_tokens"]
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if isinstance(cached, int):
        found["cached_tokens"] = cached
    return found


def _lost(exc: httpx.TransportError, answered: bool) -> ServiceUnavailableError:
    """A connection that failed: `NoResponse` when it failed before the response began."""
    kind = ServiceUnavailableError if answered else NoResponse
    return kind(f"Connection error: {exc}")


def post(
    body: dict[str, Any], *, timeout: float = DEFAULT_TIMEOUT, transport: Any = None
) -> dict[str, Any]:
    """One request to the proxy. Everything goes through LiteLLM (ADR 0007)."""
    answered = False
    try:
        with (
            httpx.Client(transport=transport, timeout=timeout) as client,
            client.stream(
                "POST",
                f"{base_url()}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {api_key()}"},
            ) as response,
        ):
            answered = True
            response.read()
    except httpx.TransportError as exc:
        if isinstance(exc, httpx.TimeoutException):
            raise
        raise _lost(exc, answered) from exc
    if response.status_code >= 500:
        raise _server_error(response)
    response.raise_for_status()
    result: dict[str, Any] = response.json()
    return result


def stream(
    body: dict[str, Any], *, timeout: float = DEFAULT_TIMEOUT, transport: Any = None
) -> dict[str, Any]:
    """One request to the proxy, read as it streams, and cut off if it runs away.

    Returns what `post` returns, assembled from the stream. An answer cut off for
    running on as whitespace has `finish_reason` "runaway", and closing the stream
    ends the generation instead of letting it run to its token limit.
    """
    parts: list[str] = []
    usage: dict[str, Any] = {}
    finish: str | None = None
    response_id = ""
    run = 0
    answered = False
    try:
        with (
            httpx.Client(transport=transport, timeout=timeout) as client,
            client.stream(
                "POST",
                f"{base_url()}/chat/completions",
                json={**body, "stream": True, "stream_options": {"include_usage": True}},
                headers={"Authorization": f"Bearer {api_key()}"},
            ) as response,
        ):
            answered = True
            if response.status_code >= 500:
                response.read()
                raise _server_error(response)
            if response.status_code >= 400:
                response.read()
            response.raise_for_status()
            for line in response.iter_lines():
                # The server's error in place of the rest of the answer (crew#1057): a
                # chunk carrying `error`, or a line that isn't a chunk at all. How LiteLLM
                # passes SGLang's in-stream error on isn't known, so both are read. The
                # answer's own text is only ever read inside a chunk, so it's never taken
                # for one.
                if not line.startswith("data:"):
                    if malformed_tool_call(line):
                        raise _malformed(500, line)
                    continue
                data = line.removeprefix("data:").strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    if malformed_tool_call(data):
                        raise _malformed(500, data) from None
                    raise
                if isinstance(chunk, dict) and chunk.get("error"):
                    raise _stream_error(chunk["error"], response.request)
                response_id = chunk.get("id") or response_id
                usage = chunk.get("usage") or usage
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content") or ""
                    if piece:
                        parts.append(piece)
                        kept = piece.rstrip()
                        run = run + len(piece) if not kept else len(piece) - len(kept)
                    finish = choice.get("finish_reason") or finish
                if run >= RUNAWAY_CHARS:
                    finish = "runaway"
                    break
    except httpx.TransportError as exc:
        if isinstance(exc, httpx.TimeoutException):
            raise
        raise _lost(exc, answered) from exc
    return {
        "id": response_id,
        "choices": [{"message": {"content": "".join(parts)}, "finish_reason": finish}],
        "usage": usage,
    }


def _sent(
    sender: Callable[[dict[str, Any]], dict[str, Any]], body: dict[str, Any], detail: dict[str, Any]
) -> dict[str, Any]:
    """The sender's answer, asked again at once when the model server failed it for a tool
    call the model wrote broken, `MALFORMED_RETRIES` times (crew#1057), each time told
    what was wrong with the last (crew#1059).

    Each such failure goes on the call's own event as `malformed`, in order, beside its
    `retried`. After the last, it stands: a `MalformedToolCall`, with each try's error
    in `tries`, so the caller can count them too.
    """
    malformed: list[str] = []
    asked = body
    while True:
        try:
            return _answered(sender, asked, detail)
        except MalformedToolCall as exc:
            malformed.append(str(exc)[:400])
            detail["malformed"] = list(malformed)
            if len(malformed) > MALFORMED_RETRIES:
                exc.tries = tuple(malformed)
                raise
            asked = _retold(body, exc)


def _retold(body: dict[str, Any], exc: MalformedToolCall) -> dict[str, Any]:
    """Ask again for a tool call the model server couldn't read, saying what was wrong with it.

    The request again, with the note after its history. The same request fails the same
    way: sampled again at the same context, the model repeats its habit, and
    sprint-metrics' replay on 2026-12-04 broke the same `replace_text` three times running.
    With the note it went through five times out of five (crew#1059). Only this try
    carries it: the caller's history never does.
    """
    note = (
        rulebook.says("call.tool_call_parses", "incomplete")
        if exc.incomplete
        else rulebook.says("call.tool_call_parses", "malformed")
    )
    return {**body, "messages": [*body["messages"], {"role": "user", "content": note}]}


def _answered(
    sender: Callable[[dict[str, Any]], dict[str, Any]], body: dict[str, Any], detail: dict[str, Any]
) -> dict[str, Any]:
    """The sender's answer, asked once more after a pause when the first never got a response.

    Only `NoResponse`: never a timeout, a model's error or a refusal (crew#1020). The
    first failure goes on the call's own event as `retried`, so the retro can count them.
    """
    try:
        return sender(body)
    except NoResponse as exc:
        detail["retried"] = f"{type(exc).__name__}: {exc}"[:400]
        time.sleep(RETRY_PAUSE)
        return sender(body)


def _runaway(text: str) -> NoReturn:
    """Refuse an answer that ran on as whitespace, saying where it went wrong."""
    rulebook.refuse("call.the_answer_ran_on_as", tail=text.rstrip()[-RUNAWAY_TAIL:])


def ask[Answer: BaseModel](
    role: str,
    parts: list[Part],
    answer: type[Answer],
    *,
    expected: str = "",
    step: str | None = None,
    check: Callable[[Answer], None] | None = None,
    attempts: int = ATTEMPTS,
    tools: list[Tool] | None = None,
    rounds: int = TOOL_ROUNDS,
    send: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> Answer:
    """The role's answer, in its form, asked for again with the reason when refused.

    `check` is the step's own refusal rules, beyond the schema: it raises
    `ValueError` with the reason, and the model is told that reason.

    With `tools`, the model first calls them in rounds, without the answer's schema,
    and is given each result; when it stops, or after `rounds`, it is asked for the
    answer in its form (ADR 0025). A schema constrains every token, so a call held
    to one can't also call a tool: CrewAI dropped the schema instead.
    """
    spec = role_spec(role, step)
    params = spec.get("llm_params") or {}
    # The role's own timeout: a long answer can take most of an hour. The answer
    # is streamed, so one that runs away is stopped; tool rounds return tool calls, not
    # text, and are asked for whole.
    timeout = float(params.get("timeout", DEFAULT_TIMEOUT))
    sender = send or partial(stream, timeout=timeout)
    reader = send or partial(post, timeout=timeout)
    system = system_text(spec)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": task_text(parts, expected, answer.model_json_schema()),
        },
    ]
    form = response_format(answer)
    versions = {
        "prompt_hash": _fingerprint(system),
        "output_schema": f"{answer.__name__}:{_fingerprint(json.dumps(form, sort_keys=True))}",
    }
    told = _given(role, step, spec, answer, messages)
    sizes = {p.name: len(p.text) for p in parts}
    if tools:
        messages[-1]["content"] += f"\n\n{READ_FIRST}"
        messages = _use_tools(
            spec, messages, tools, rounds=rounds, send=reader, sizes=sizes, told=told
        )
    reason = ""
    empties = 0
    refused: list[str] = []
    for attempt in range(1, attempts + 1):
        body = {
            "model": spec.get("llm", "crew-local"),
            "messages": messages,
            "max_tokens": params.get("max_tokens", DEFAULT_MAX_TOKENS),
            "response_format": form,
        }
        call = str(uuid.uuid4())
        detail = {"model": body["model"], "call_id": call, "try": attempt, **versions}
        record(
            EventKind.LLM_CALL_STARTED,
            spec["role"],
            role=spec["role"],
            parts=sizes,
            **told,
            **detail,
        )
        told.pop("given_rules", None)  # written once; later calls carry the hash
        started = time.monotonic()
        began = datetime.now(UTC)
        try:
            data = _sent(sender, body, detail)
        except Exception as exc:
            record(
                EventKind.LLM_CALL_FAILED,
                spec["role"],
                role=spec["role"],
                error=f"{type(exc).__name__}: {exc}"[:400],
                duration_s=round(time.monotonic() - started, 3),
                **detail,
            )
            raise
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        detail.update(
            {
                "finish_reason": str(choice.get("finish_reason")),
                "response_id": str(data.get("id", "")),
                "duration_s": round(time.monotonic() - started, 3),
                **_usage(data),
            }
        )
        record(EventKind.LLM_CALL_FINISHED, spec["role"], role=spec["role"], **detail)
        _trace(began, detail, spec["role"])
        try:
            if choice.get("finish_reason") == "runaway":
                _runaway(text)
            if not text.strip():
                rulebook.refuse("call.the_answer_was_empty_you")
            found = answer.model_validate_json(text)
            # Before the step's own rules: a value cut at a double quote reads as
            # finished to every rule after it (crew#618).
            check_not_cut_at_a_quote(found)
            if check is not None:
                check(found)
            return found
        except (ValidationError, ValueError) as exc:
            reason = _reason(exc)
            record(
                EventKind.LLM_CALL_REFUSED,
                f"{spec['role']}: {reason}"[:120],
                role=spec["role"],
                reason=reason[:600],
                empty=not text.strip(),
                **({"rules": rules} if (rules := _rules(exc)) else {}),
                **detail,
            )
            refused.append(f"Refused: {reason}\n\n{text}")
            empties = 0 if text.strip() else empties + 1
            if empties >= EMPTY_LIMIT:
                raise Refused(reason, attempt, empty=True, answers=tuple(refused)) from exc
            if text.strip():
                messages.append({"role": "assistant", "content": text[:ECHO_CHARS]})
            messages.append(
                {
                    "role": "user",
                    "content": f"That answer was refused: {reason}\n\n"
                    "Answer again, in full and in the same form, with that fixed.",
                }
            )
    raise Refused(reason, attempts, answers=tuple(refused))


def _use_tools(
    spec: dict[str, Any],
    messages: list[dict[str, Any]],
    tools: list[Tool],
    *,
    rounds: int,
    send: Callable[[dict[str, Any]], dict[str, Any]],
    sizes: dict[str, int],
    told: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The conversation after the tool rounds, ending with the request for the answer."""
    told = told if told is not None else {}
    by_name = {t.name: t for t in tools}
    params = spec.get("llm_params") or {}
    for turn in range(1, rounds + 1):
        body = {
            "model": spec.get("llm", "crew-local"),
            "messages": messages,
            "max_tokens": params.get("max_tokens", DEFAULT_MAX_TOKENS),
            "tools": [t.spec() for t in tools],
            "tool_choice": "auto",
        }
        detail = {"model": body["model"], "call_id": str(uuid.uuid4()), "round": turn}
        record(
            EventKind.LLM_CALL_STARTED,
            spec["role"],
            role=spec["role"],
            parts=sizes,
            **told,
            **detail,
        )
        told.pop("given_rules", None)
        started = time.monotonic()
        try:
            data = _sent(send, body, detail)
        except Exception as exc:
            # As every call's failure is: a broken tool call past its retries keeps its
            # `malformed` list here (crew#1057).
            record(
                EventKind.LLM_CALL_FAILED,
                spec["role"],
                role=spec["role"],
                error=f"{type(exc).__name__}: {exc}"[:400],
                duration_s=round(time.monotonic() - started, 3),
                **detail,
            )
            raise
        message = ((data.get("choices") or [{}])[0]).get("message") or {}
        calls_made = message.get("tool_calls") or []
        detail.update(
            {
                "response_id": str(data.get("id", "")),
                "duration_s": round(time.monotonic() - started, 3),
                "tool_calls": len(calls_made),
                **_usage(data),
            }
        )
        record(EventKind.LLM_CALL_FINISHED, spec["role"], role=spec["role"], **detail)
        if not calls_made:
            if (message.get("content") or "").strip():
                messages = [*messages, {"role": "assistant", "content": message["content"]}]
            break
        messages = [
            *messages,
            {
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": calls_made,
            },
        ]
        for made in calls_made:
            function = made.get("function") or {}
            name = str(function.get("name") or "")
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = None
            tool = by_name.get(name)
            if tool is None:
                said = f"There is no tool named {name!r}: use one of {', '.join(by_name)}."
            elif not isinstance(arguments, dict):
                said = "Those arguments aren't a JSON object: call the tool again."
            else:
                said = tool.run(arguments)
            noted: dict[str, Any] = {}
            if tool is not None and tool.notes is not None and isinstance(arguments, dict):
                with contextlib.suppress(Exception):  # a note never costs the read
                    noted = tool.notes(arguments)
            record(
                EventKind.TOOL_FINISHED,
                name,
                role=spec["role"],
                tool=name,
                round=turn,
                chars=len(said),
                **noted,
            )
            messages.append({"role": "tool", "tool_call_id": made.get("id", ""), "content": said})
    return [*messages, {"role": "user", "content": ANSWER_NOW}]


@dataclass(frozen=True)
class Answered:
    """One call of a conversation: the model's message, why it stopped, its tokens, its time,
    and the error of each try before it that the server failed as a broken tool call."""

    message: dict[str, Any]
    finish_reason: str | None
    usage: dict[str, int]
    seconds: float
    malformed: tuple[str, ...] = ()


def converse(
    role: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    step: str | None = None,
    send: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    **detail: Any,
) -> Answered:
    """One call of a conversation the caller keeps, with tools and no answer form.

    The Developer's session (crew#778) is many of these: the caller holds the history
    and runs the tools, and the session ends with a tool call, not a form. Made and
    recorded as every call is, so the crew's calls stay in one module (ADR 0025).
    `detail` goes on the call's events, such as the session's call number. Not
    streamed: a tool call is short, and the role's own timeout bounds the call.
    """
    spec = role_spec(role, step)
    params = spec.get("llm_params") or {}
    sender = send or partial(post, timeout=float(params.get("timeout", DEFAULT_TIMEOUT)))
    body = {
        "model": spec.get("llm", "crew-local"),
        "messages": messages,
        "max_tokens": params.get("max_tokens", DEFAULT_MAX_TOKENS),
        "tools": tools,
        "tool_choice": "auto",
    }
    call = {
        "model": body["model"],
        "call_id": str(uuid.uuid4()),
        "prompt_hash": _fingerprint(str(messages[0].get("content") or "")) if messages else "",
        **detail,
    }
    record(EventKind.LLM_CALL_STARTED, spec["role"], role=spec["role"], **call)
    started = time.monotonic()
    began = datetime.now(UTC)
    try:
        data = _sent(sender, body, call)
    except Exception as exc:
        record(
            EventKind.LLM_CALL_FAILED,
            spec["role"],
            role=spec["role"],
            error=f"{type(exc).__name__}: {exc}"[:400],
            duration_s=round(time.monotonic() - started, 3),
            **call,
        )
        raise
    seconds = time.monotonic() - started
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = _usage(data)
    call.update(
        {
            "finish_reason": str(choice.get("finish_reason")),
            "response_id": str(data.get("id", "")),
            "duration_s": round(seconds, 3),
            "tool_calls": len(message.get("tool_calls") or []),
            **usage,
        }
    )
    record(EventKind.LLM_CALL_FINISHED, spec["role"], role=spec["role"], **call)
    _trace(began, call, spec["role"])
    return Answered(
        message, choice.get("finish_reason"), usage, seconds, tuple(call.get("malformed") or ())
    )


# Each set of rule ids a prompt gave, by its hash, already written in full by this
# process: the next call that gives the same set carries only the hash (crew#778).
_GIVEN_WRITTEN: set[str] = set()


def _given(
    key: str,
    step: str | None,
    spec: dict[str, Any],
    answer: type[BaseModel],
    messages: list[dict[str, Any]],
) -> dict[str, Any]:
    """The rule ids this prompt gives, for its `llm.started` (crew#778).

    `given` hashes the ids, grouped by where they sit (system, form, site); the first
    call in a process to give a set carries the lists too, as `given_rules`, so a call
    costs a few dozen bytes. `catalog` says which version of the rules the ids mean.
    The lookup reads `rule_list`'s told places, built once a process. Best effort: a
    lookup that fails leaves the call unmarked, never unmade.
    """
    try:
        from crew_org import rule_list  # noqa: PLC0415

        own = (load_agents().get(key) or {}).get(step) if step else None
        role = (
            f"{spec['role']} ({step})"
            if isinstance(own, dict) and "constitution" in own
            else spec["role"]
        )
        places = [
            f"agents.yaml {key}.{step}.{field}"
            if isinstance(own, dict) and field in own
            else f"agents.yaml {key}.{field}"
            for field in ("backstory", "background", "goal")
        ]
        forms = [answer.__name__, *(f.__name__ for f in rule_list._nested(answer))]
        rules = rule_list.given(
            role=role,
            sections=spec.get("constitution", []),
            agents=places,
            forms=forms,
            prompt="\n\n".join(str(m.get("content") or "") for m in messages),
        )
        hashed = _fingerprint(json.dumps(rules, sort_keys=True))
        out: dict[str, Any] = {"given": hashed, "catalog": rule_list.catalog_version()}
        if hashed not in _GIVEN_WRITTEN:
            _GIVEN_WRITTEN.add(hashed)
            out["given_rules"] = rules
        return out
    except Exception:  # noqa: BLE001
        return {}


def _rules(exc: Exception) -> list[str]:
    """The declared rules a refusal names (ADR 0031): pydantic keeps each validator's
    own error in the context of the error it reports."""
    if isinstance(exc, rulebook.Refusal):
        return [exc.rule]
    if not isinstance(exc, ValidationError):
        return []
    found = [
        error.rule
        for e in exc.errors()
        if isinstance(error := (e.get("ctx") or {}).get("error"), rulebook.Refusal)
    ]
    return list(dict.fromkeys(found))


def _reason(exc: Exception) -> str:
    """A refusal as the model is told it: each error with where it is, not a traceback."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'the answer'}: {e['msg']}"
            for e in exc.errors()[:10]
        )
    return str(exc)


def _trace(began: datetime, detail: dict[str, Any], role: str) -> None:
    """The call as a span under whatever the caller was doing (#283). Attributes only."""
    from crew_org import tracing  # noqa: PLC0415
    from crew_org.events import working  # noqa: PLC0415

    try:
        start_ns = int(began.timestamp() * 1e9)
        tracing.model_call(
            start_ns=start_ns,
            end_ns=start_ns + int(float(detail.get("duration_s") or 0) * 1e9),
            failed=False,
            attributes={
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": detail.get("model"),
                "gen_ai.response.id": detail.get("response_id"),
                "gen_ai.response.finish_reasons": detail.get("finish_reason"),
                "gen_ai.usage.input_tokens": detail.get("prompt_tokens"),
                "gen_ai.usage.output_tokens": detail.get("completion_tokens"),
                "crew.reasoning_tokens": detail.get("reasoning_tokens"),
                "crew.role": role,
                **{f"crew.{k}": v for k, v in working().items()},
            },
        )
    except Exception:  # noqa: BLE001, S110 - a span is never a reason to fail a call
        pass
