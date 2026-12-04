"""The crew's own model calls: a refusal's reason reaches the retry (crew#583, ADR 0025).

The proxy is stood in for by `send`, which answers in turn and keeps what it was sent.
The real call, through LiteLLM, is in the pull request.
"""

from __future__ import annotations

import json
from functools import partial

import httpx
import pytest
from pydantic import BaseModel, Field

from crew_org import calls, events, rule_list, rulebook
from crew_org.events import EventKind, EventSink
from crew_org.llm import backend_down


class Verdict(BaseModel):
    approved: bool
    why: str = Field(min_length=3)


def reply(content, *, finish="stop", reasoning=0):
    return {
        "id": "resp-1",
        "choices": [{"message": {"content": content}, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 20 + reasoning,
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        },
    }


class Proxy:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent: list[dict] = []

    def __call__(self, body):
        self.sent.append(json.loads(json.dumps(body)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return reply(answer) if isinstance(answer, str) else answer


@pytest.fixture
def seen():
    found: list = []
    sink = EventSink(None)
    sink.subscribe(found.append)
    events.reset_bridge()
    events._TARGETS.append((sink, None))
    yield found
    events.reset_bridge()


GOOD = '{"approved": true, "why": "All criteria pass"}'
PARTS = [calls.Part("stories", "## The stories\n\nS1"), calls.Part("task", "Judge them.")]


def ask(proxy, **kw):
    return calls.ask(
        "qa_engineer",
        PARTS,
        Verdict,
        step="criteria_check",
        send=proxy,
        expected="A verdict.",
        **kw,
    )


def test_a_valid_answer_is_returned_in_its_form(seen):
    assert ask(Proxy(GOOD)) == Verdict(approved=True, why="All criteria pass")


def test_the_messages_are_the_roles_text_and_the_steps_parts():
    proxy = Proxy(GOOD)
    ask(proxy)
    system, user = proxy.sent[0]["messages"]
    assert system["content"].startswith("You are QA Engineer. You read each criterion as a rule")
    assert "Your personal goal is: Before stories are created" in system["content"]
    assert user["content"].startswith(
        "## The stories\n\nS1\n\nJudge them.\n\nYour answer: A verdict.\n\n"
        "Write your answer as JSON in this form"
    )


def test_the_forms_field_descriptions_are_in_the_prompt():
    """The server holds an answer to the schema's shape; only the prompt says what a
    field means. Without it the Developer wrote a whole test function in `test`."""

    class Named(BaseModel):
        test: str = Field(description="The test function's name, e.g. test_range_as_json")

    proxy = Proxy('{"test": "test_x"}')
    calls.ask("qa_engineer", PARTS, Named, send=proxy)
    assert (
        "The test function's name, e.g. test_range_as_json"
        in (proxy.sent[0]["messages"][1]["content"])
    )


def test_the_role_settings_and_the_schema_go_with_the_call():
    proxy = Proxy(GOOD)
    ask(proxy)
    body = proxy.sent[0]
    assert body["model"] == "crew-code-think" and body["max_tokens"] == 32768
    schema = body["response_format"]["json_schema"]
    assert schema["name"] == "Verdict"
    assert schema["schema"]["required"] == ["approved", "why"]
    assert schema["schema"]["additionalProperties"] is False


def test_crewais_framing_is_gone():
    proxy = Proxy(GOOD)
    ask(proxy)
    user = proxy.sent[0]["messages"][1]["content"]
    assert "Current Task" not in user and "OpenAPI schema" not in user
    assert "Preserve the original content" not in user


def test_a_refused_answer_is_asked_for_again_with_the_reason(seen):
    proxy = Proxy('{"approved": true, "why": ""}', GOOD)
    assert ask(proxy).approved
    retry = proxy.sent[1]["messages"]
    assert retry[2] == {"role": "assistant", "content": '{"approved": true, "why": ""}'}
    assert retry[3]["role"] == "user"
    assert retry[3]["content"].startswith("That answer was refused: why: String should have")
    [refused] = [e for e in seen if e.kind is EventKind.LLM_CALL_REFUSED]
    assert refused.detail["try"] == 1 and "why" in refused.detail["reason"]


def test_an_empty_answer_is_a_refusal_with_that_reason():
    proxy = Proxy("", GOOD)
    ask(proxy)
    retry = proxy.sent[1]["messages"]
    assert len(retry) == 3, "nothing of an empty answer to send back"
    assert "the answer was empty" in retry[2]["content"]


def test_the_steps_own_rule_refuses_too_and_its_reason_is_told():
    def check(verdict):
        if verdict.approved:
            raise ValueError("a split with an open question is never approved")

    proxy = Proxy(GOOD, '{"approved": false, "why": "Q1 is open"}')
    assert not ask(proxy, check=check).approved
    assert "never approved" in proxy.sent[1]["messages"][3]["content"]


def test_every_attempt_refused_ends_with_the_last_reason():
    short = '{"approved": true, "why": "ok"}'
    with pytest.raises(calls.Refused, match="refused 3 times; the last time: why") as refused:
        ask(Proxy(short, short, short))
    assert not refused.value.empty
    # Each refused answer, with why, for the caller to keep (crew#690).
    assert len(refused.value.answers) == 3
    assert refused.value.answers[0].startswith("Refused: why")
    assert refused.value.answers[0].endswith(short)


def test_two_empty_answers_in_a_row_end_the_call_early():
    # mqucifer/sprint-metrics#567: the same prompt again answered empty ten times.
    proxy = Proxy("", "", GOOD)
    with pytest.raises(calls.Refused, match="refused 2 times; the last time: the answer was empty"):
        ask(proxy)
    assert len(proxy.sent) == 2


def test_the_roles_own_timeout_goes_with_the_call(monkeypatch):
    seen_timeouts: list[float] = []

    def post(body, *, timeout):
        seen_timeouts.append(timeout)
        return reply(GOOD)

    monkeypatch.setattr(calls, "stream", post)
    calls.ask("developer", PARTS, Verdict)
    assert seen_timeouts == [3600.0]


def test_each_attempt_is_recorded_with_its_tokens_and_the_parts_sizes(seen):
    proxy = Proxy(reply("", reasoning=900), GOOD)
    ask(proxy)
    started = [e for e in seen if e.kind is EventKind.LLM_CALL_STARTED]
    finished = [e for e in seen if e.kind is EventKind.LLM_CALL_FINISHED]
    assert [e.detail["try"] for e in started] == [1, 2]
    assert started[0].detail["parts"] == {"stories": 18, "task": 11}
    assert finished[0].detail["reasoning_tokens"] == 900
    assert finished[0].detail["response_id"] == "resp-1"
    assert finished[0].role == "QA Engineer"
    assert started[0].detail["prompt_hash"] == started[1].detail["prompt_hash"]
    assert finished[0].detail["output_schema"].startswith("Verdict:")


def test_a_proxy_that_is_down_is_infrastructure_not_a_refusal(seen):
    down = calls.ServiceUnavailableError("Connection error: refused")
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        ask(Proxy(down))
    assert backend_down(raised.value)
    assert [e.kind for e in seen if e.kind.value.startswith("llm.")] == [
        EventKind.LLM_CALL_STARTED,
        EventKind.LLM_CALL_FAILED,
    ]


def test_a_connection_refused_by_the_proxy_reads_as_down():
    def refuse(_request):
        raise httpx.ConnectError("refused")

    with pytest.raises(calls.ServiceUnavailableError) as raised:
        calls.post({"model": "crew-local"}, transport=httpx.MockTransport(refuse))
    assert backend_down(raised.value)


def test_a_refusal_is_counted_as_its_kind_of_failure():
    from crew_org.rules import Kind, kind_of

    assert kind_of("llm.refused", "", {"empty": True}) is Kind.EMPTY
    assert kind_of("llm.refused", "", {"empty": False}) is Kind.FORM_REFUSED


# --- tools in rounds, then the answer in its form (ADR 0024, ADR 0025) -----------------------


def called(*calls):
    return {
        "id": "resp-t",
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"c{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(calls)
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


FILES = {"src/metrics.py": "def first_attempt_count():\n    return 1\n"}


def reader() -> calls.Tool:
    """A read tool over a dict, standing in for the repository's (step C4)."""
    return calls.Tool(
        name="read_file",
        description="Read a file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        run=lambda arguments: FILES.get(arguments.get("path", ""), "no such file"),
    )


def test_a_tool_is_called_in_rounds_and_the_answer_comes_in_its_form(seen):
    proxy = Proxy(called(("read_file", {"path": "src/metrics.py"})), reply("Done reading."), GOOD)
    found = ask(proxy, tools=[reader()])
    assert found.approved
    first, second, final = proxy.sent
    assert "response_format" not in first and first["tools"][0]["function"]["name"] == "read_file"
    told = [m for m in second["messages"] if m["role"] == "tool"]
    assert told[0]["tool_call_id"] == "c0" and "def first_attempt_count" in told[0]["content"]
    assert "tools" not in final and final["response_format"]["json_schema"]["name"] == "Verdict"
    assert final["messages"][-1]["content"] == calls.ANSWER_NOW
    assert first["messages"][1]["content"].endswith(calls.READ_FIRST)
    assert [e.detail["tool"] for e in seen if e.kind is EventKind.TOOL_FINISHED] == ["read_file"]


def test_the_rounds_end_at_their_limit():
    reading = called(("read_file", {"path": "src/metrics.py"}))
    proxy = Proxy(reading, reading, GOOD)
    ask(proxy, tools=[reader()], rounds=2)
    assert len(proxy.sent) == 3 and "response_format" in proxy.sent[2]


def test_a_tool_that_does_not_exist_or_bad_arguments_are_told_not_raised():
    bad = called(("write_file", {"path": "x"}))
    proxy = Proxy(bad, reply(""), GOOD)
    ask(proxy, tools=[reader()])
    told = [m for m in proxy.sent[1]["messages"] if m["role"] == "tool"]
    assert "no tool named 'write_file'" in told[0]["content"]


# --- an answer that runs away as whitespace (mqucifer/sprint-metrics#567) ------------------


def sse(*pieces, usage=None, finish="stop"):
    """A streamed answer as the proxy sends it: one chunk per piece, then usage."""
    chunks = [
        {"id": "s1", "choices": [{"delta": {"content": p}, "finish_reason": None}]} for p in pieces
    ]
    chunks.append({"id": "s1", "choices": [{"delta": {}, "finish_reason": finish}]})
    if usage:
        chunks.append({"id": "s1", "choices": [], "usage": usage})
    lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]
    return httpx.MockTransport(
        lambda request: httpx.Response(200, text="\n\n".join(lines) + "\n\n")
    )


def test_a_streamed_answer_is_assembled_with_its_usage():
    usage = {"prompt_tokens": 100, "completion_tokens": 20}
    data = calls.stream({"model": "m"}, transport=sse('{"approved": ', "true}", usage=usage))
    choice = data["choices"][0]
    assert choice["message"]["content"] == '{"approved": true}'
    assert choice["finish_reason"] == "stop" and data["usage"] == usage and data["id"] == "s1"


def test_whitespace_running_on_is_cut_off_as_a_runaway():
    pieces = ['{"approved": true, "why": "ok"}', *(["\n   "] * (calls.RUNAWAY_CHARS // 4 + 1))]
    data = calls.stream({"model": "m"}, transport=sse(*pieces, "never read"))
    choice = data["choices"][0]
    assert choice["finish_reason"] == "runaway"
    assert "never read" not in choice["message"]["content"]


def test_a_runaway_answer_is_refused_saying_where_it_went_wrong(seen):
    ran = {
        "choices": [
            {
                "message": {"content": '{"approved": true, "why": "x"}],"' + " " * 3000},
                "finish_reason": "runaway",
            }
        ]
    }
    proxy = Proxy(ran, GOOD)
    assert ask(proxy).approved
    told = proxy.sent[1]["messages"][-1]["content"]
    assert "ran on as whitespace after this" in told and '"why": "x"}],"' in told
    assert "EOF" not in told


def test_the_form_is_written_plainly_each_field_with_its_type_and_meaning():
    """Lean prompts, L3: the Developer's form was 13.5k characters of JSON Schema.

    Raised from 60% to 65% of the schema by the Sponsor's decision on crew#756: each rule
    the form checks is told in it, once, and that took the form to 64.4%."""
    from crew_org.crews.qa_crew import QAVerdict  # noqa: PLC0415

    schema = QAVerdict.model_json_schema()
    text = calls.form_text(schema)
    assert len(text) < len(json.dumps(schema, indent=2)) * 0.65
    assert "- `criteria` (list of CriterionVerdict): One verdict per criterion" in text
    assert "- `proven` (boolean): Is this criterion proven" in text
    assert "**CriterionVerdict**" in text
    assert '"$ref"' not in text and '"title"' not in text


def test_a_refusal_by_a_declared_rule_is_recorded_with_its_name(seen):
    """The event names the rule (ADR 0031), so a count needn't match its text."""
    ask(Proxy("", GOOD))
    (refused,) = [e for e in seen if e.kind == EventKind.LLM_CALL_REFUSED]
    assert refused.detail["rules"] == ["call.the_answer_was_empty_you"]


# --- the rule ids a prompt gives (crew#778) ---------------------------------


def test_each_call_names_the_rules_its_prompt_gives_and_the_catalog(seen):
    """Given beside refused (crew#772): the first call that gives a set carries its ids,
    by where they sit; every call carries the set's hash and the catalog's version."""
    calls._GIVEN_WRITTEN.clear()
    proxy = Proxy(called(("read_file", {"path": "src/metrics.py"})), reply("Done."), "", GOOD)
    ask(proxy, tools=[reader()])
    ask(Proxy(GOOD))
    started = [e.detail for e in seen if e.kind is EventKind.LLM_CALL_STARTED]
    assert len(started) == 5, "two tool rounds, two tries, then the second ask"
    assert len({d["given"] for d in started}) == 1
    assert all(d["catalog"] == rule_list.catalog_version() for d in started)
    assert [("given_rules" in d) for d in started] == [True, False, False, False, False]
    rules = started[0]["given_rules"]
    assert set(rules) == {"system", "form", "site"}
    assert all(i in {e.id for e in rule_list.entries()} for ids in rules.values() for i in ids)


def test_a_prompt_site_s_line_counts_only_where_the_prompt_says_it():
    rule, shown = next(iter(rule_list._site_lines()))
    said = rule_list.given(role="", sections=[], agents=[], forms=[], prompt=f"a\n{shown}\nb")
    unsaid = rule_list.given(role="", sections=[], agents=[], forms=[], prompt="nothing here")
    assert rule in said["site"] and rule not in unsaid["site"]


def test_a_passage_told_to_one_role_is_given_only_to_it():
    """crew#756's markers: §1's mechanics are told to the Senior Engineer alone."""
    senior = rule_list.given(role="Senior Engineer", sections=[1], agents=[], forms=[], prompt="")
    owner = rule_list.given(role="Product Owner", sections=[1], agents=[], forms=[], prompt="")
    assert "§1 no_agent_may_move_a_card" in senior["system"]
    assert "§1 no_agent_may_move_a_card" not in owner["system"]


def test_the_rules_given_stay_in_the_crews_own_record():
    """Not content, but kept local unless the Sponsor says otherwise (crew#778)."""
    from crew_org import telemetry

    assert not {"given", "given_rules", "catalog"} & telemetry.DETAIL


def test_a_lookup_that_fails_leaves_the_call_unmarked_not_unmade(seen, monkeypatch):
    monkeypatch.setattr(rule_list, "given", lambda **kw: 1 / 0)
    assert ask(Proxy(GOOD)).approved
    started = [e.detail for e in seen if e.kind is EventKind.LLM_CALL_STARTED]
    assert "given" not in started[0]


def test_a_rule_is_told_once_in_a_form_however_many_fields_it_checks(monkeypatch):
    """The Sponsor, 2026-10-17 (crew#756): the path rule was told three times on the
    Developer's first-answer form, the named-test rule twice."""

    class Two(BaseModel):
        first: str
        second: str

    said = "Refused if it leaves the repository."
    told = {"first": [said], "second": [said]}
    monkeypatch.setattr(calls.rulebook, "told", lambda name: told if name == "Two" else {})
    text = " ".join(calls.form_text(Two.model_json_schema()).split())
    assert text.count(said) == 1


def test_a_conversation_call_sends_the_tools_and_records_it_as_any_call(seen):
    """The Developer's session (crew#778): one call of a conversation the caller keeps."""
    proxy = Proxy(reply("", finish="tool_calls", reasoning=7))
    tool = {"type": "function", "function": {"name": "view", "parameters": {}}}
    said = calls.converse(
        "developer", [{"role": "system", "content": "s"}], [tool], send=proxy, turn=4
    )
    body = proxy.sent[0]
    assert (body["model"], body["max_tokens"], body["tool_choice"]) == (
        "crew-code-think",
        65536,
        "auto",
    )
    assert body["tools"] == [tool] and "response_format" not in body
    assert (said.finish_reason, said.usage["reasoning_tokens"]) == ("tool_calls", 7)
    started, finished = (e for e in seen if e.kind.value.startswith("llm."))
    assert started.detail["turn"] == finished.detail["turn"] == 4
    assert finished.detail["tool_calls"] == 0 and finished.detail["completion_tokens"] == 27


# --- a call that never got a response is asked once more (crew#1020) ---------------------

# LiteLLM's answer when it can't reach the model server, as the proxy sent it on 10-26,
# 11-01 and 11-03 (the last in 0.1 s).
LITELLM_CONNECTION_ERROR = json.dumps(
    {
        "error": {
            "message": "litellm.InternalServerError: InternalServerError: OpenAIException - "
            "Connection error.. Received Model Group=crew-code-think\n"
            "Available Model Group Fallbacks=None",
            "type": None,
            "param": None,
            "code": "500",
        }
    }
)
# A model's own error, passed on by the proxy as a 500: the model answered.
LITELLM_MODEL_ERROR = json.dumps(
    {
        "error": {
            "message": "litellm.InternalServerError: InternalServerError: OpenAIException - "
            "Error code: 500 - {'object': 'error', 'message': 'CUDA out of memory'}",
            "code": "500",
        }
    }
)


def no_answer(shape):
    """One of the ways a call never got a response, as the transport meets it."""
    if shape == "litellm-500":
        return httpx.Response(500, text=LITELLM_CONNECTION_ERROR)
    if shape == "connect":
        return httpx.ConnectError("[Errno 61] Connection refused")
    return httpx.RemoteProtocolError("Server disconnected without sending a response.")


SHAPES = ["litellm-500", "connect", "server-disconnected"]


def transport(*answers):
    """A proxy that answers in turn: a response, or an error raised before any."""
    queue = list(answers)
    sent: list[dict] = []

    def handle(request):
        sent.append(json.loads(request.content))
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    fake = httpx.MockTransport(handle)
    fake.sent = sent  # type: ignore[attr-defined]
    return fake


def streamed(text):
    lines = [
        f"data: {json.dumps({'id': 's1', 'choices': [{'delta': {'content': text}}]})}",
        f"data: {json.dumps({'id': 's1', 'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}",
        "data: [DONE]",
    ]
    return httpx.Response(200, text="\n\n".join(lines) + "\n\n")


@pytest.fixture
def paused(monkeypatch):
    waited: list[float] = []
    monkeypatch.setattr(calls.time, "sleep", waited.append)
    return waited


def llm_events(seen):
    return [e for e in seen if e.kind.value.startswith("llm.")]


@pytest.mark.parametrize("shape", SHAPES)
def test_an_answer_that_never_got_a_response_is_asked_once_more(seen, paused, shape):
    fake = transport(no_answer(shape), streamed(GOOD))
    assert ask(partial(calls.stream, transport=fake)).approved
    assert len(fake.sent) == 2 and paused == [calls.RETRY_PAUSE]
    started, finished = llm_events(seen)
    assert finished.kind is EventKind.LLM_CALL_FINISHED
    assert "retried" not in started.detail
    assert finished.detail["retried"].startswith("NoResponse: ")


@pytest.mark.parametrize("shape", SHAPES)
def test_a_conversation_call_that_never_got_a_response_is_asked_once_more(seen, paused, shape):
    fake = transport(no_answer(shape), httpx.Response(200, json=reply("", finish="tool_calls")))
    said = calls.converse(
        "developer",
        [{"role": "system", "content": "s"}],
        [],
        send=partial(calls.post, transport=fake),
    )
    assert said.finish_reason == "tool_calls" and len(fake.sent) == 2
    assert llm_events(seen)[-1].detail["retried"].startswith("NoResponse: ")


def test_a_tool_round_that_never_got_a_response_is_asked_once_more(seen, paused):
    reading = called(("read_file", {"path": "src/metrics.py"}))
    proxy = Proxy(calls.NoResponse("Connection error: refused"), reading, reply("Done."), GOOD)
    assert ask(proxy, tools=[reader()]).approved
    assert len(proxy.sent) == 4
    first_round = [e for e in llm_events(seen) if e.detail.get("round") == 1]
    assert first_round[-1].detail["retried"] == "NoResponse: Connection error: refused"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_second_failure_is_reported_as_before(seen, paused, shape):
    fake = transport(no_answer(shape), no_answer(shape))
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        ask(partial(calls.stream, transport=fake))
    assert backend_down(raised.value) and len(fake.sent) == 2
    started, failed = llm_events(seen)
    assert failed.kind is EventKind.LLM_CALL_FAILED
    assert failed.detail["retried"].startswith("NoResponse: ")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.Response(500, text=LITELLM_MODEL_ERROR),
        httpx.Response(400, json={"error": {"message": "context length exceeded"}}),
    ],
    ids=["read-timeout", "connect-timeout", "model-500", "model-400"],
)
def test_a_timeout_or_a_models_error_is_not_asked_again(seen, paused, answer):
    fake = transport(answer, streamed(GOOD))
    with pytest.raises(Exception) as raised:
        ask(partial(calls.stream, transport=fake))
    assert not isinstance(raised.value, calls.NoResponse)
    assert len(fake.sent) == 1 and paused == []
    assert "retried" not in llm_events(seen)[-1].detail


class Dropped(httpx.SyncByteStream):
    """An answer that began, then the connection dropped: a response was got."""

    def __iter__(self):
        yield b'data: {"id": "s1", "choices": [{"delta": {"content": "{"}}]}\n\n'
        raise httpx.RemoteProtocolError("peer closed connection without sending complete body")


def test_a_connection_dropped_after_the_answer_began_is_not_asked_again(seen, paused):
    fake = transport(httpx.Response(200, stream=Dropped()), streamed(GOOD))
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        ask(partial(calls.stream, transport=fake))
    assert not isinstance(raised.value, calls.NoResponse) and backend_down(raised.value)
    assert len(fake.sent) == 1 and paused == []


def test_a_refused_answer_is_asked_again_as_a_refusal_not_a_lost_connection(seen, paused):
    fake = transport(streamed("not json"), streamed(GOOD))
    assert ask(partial(calls.stream, transport=fake)).approved
    assert paused == [] and not any("retried" in e.detail for e in llm_events(seen))


# --- a tool call the model wrote broken is a bad reply, asked again (crew#1057) -------------


def litellm_500(said, kind=None):
    """LiteLLM's 500 passing on SGLang's failure, as its log showed it on 2026-12-04."""
    message = (
        f"litellm.InternalServerError: InternalServerError: OpenAIException - {said}. "
        "Received Model Group=crew-code-think\nAvailable Model Group Fallbacks=None"
    )
    return json.dumps({"error": {"message": message, "type": kind, "param": None, "code": "500"}})


MALFORMED = litellm_500("Malformed Qwen4 tool call: text outside a parameter")
INCOMPLETE = litellm_500("Incomplete Qwen4 tool call: the output ended inside a parameter")
# LiteLLM kept SGLang's type, and the message without its opening.
TYPED = litellm_500("the output ended inside a function", kind="incomplete_tool_call")
BROKEN = {"malformed": MALFORMED, "incomplete": INCOMPLETE, "typed": TYPED}


def tool_calls():
    return httpx.Response(200, json=reply("", finish="tool_calls"))


def conversing(fake):
    return calls.converse(
        "developer",
        [{"role": "system", "content": "s"}],
        [],
        send=partial(calls.post, transport=fake),
    )


@pytest.mark.parametrize("body", BROKEN.values(), ids=BROKEN.keys())
@pytest.mark.parametrize("sender", [calls.post, calls.stream], ids=["post", "stream"])
def test_a_500_naming_a_broken_tool_call_is_the_models_bad_reply_not_down(sender, body):
    fake = transport(httpx.Response(500, text=body))
    with pytest.raises(calls.MalformedToolCall) as raised:
        sender({"model": "crew-code-think"}, transport=fake)
    assert not backend_down(raised.value)


def test_the_error_kept_is_sglangs_own_words():
    with pytest.raises(calls.MalformedToolCall) as raised:
        calls.post({"model": "m"}, transport=transport(httpx.Response(500, text=MALFORMED)))
    assert str(raised.value) == "500: Malformed Qwen4 tool call: text outside a parameter."


@pytest.mark.parametrize("sender", [calls.post, calls.stream], ids=["post", "stream"])
@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500, text=LITELLM_MODEL_ERROR), httpx.Response(503, text="no backend")],
    ids=["model-500", "503"],
)
def test_any_other_5xx_still_means_down(sender, answer):
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        sender({"model": "m"}, transport=transport(answer))
    assert backend_down(raised.value)


def chunk(text):
    return f"data: {json.dumps({'id': 's1', 'choices': [{'delta': {'content': text}}]})}\n\n"


def stream_of(*lines, then=None):
    """A stream that began, sent these lines, then ended or broke with `then`."""

    class Lines(httpx.SyncByteStream):
        def __iter__(self):
            for line in lines:
                yield line.encode()
            if then is not None:
                raise then

    return httpx.Response(200, stream=Lines())


ERROR_CHUNK = {
    "message": "Malformed Qwen4 tool call: text outside a parameter",
    "type": "malformed_tool_call",
    "code": 500,
}


def test_an_error_chunk_in_the_stream_naming_a_broken_tool_call_is_one():
    answer = stream_of(chunk('{"approved": '), f"data: {json.dumps({'error': ERROR_CHUNK})}\n\n")
    with pytest.raises(calls.MalformedToolCall) as raised:
        calls.stream({"model": "m"}, transport=transport(answer))
    assert str(raised.value) == "500: Malformed Qwen4 tool call: text outside a parameter"
    assert not backend_down(raised.value)


@pytest.mark.parametrize(
    "line",
    [
        "event: error\n\ndata: Incomplete Qwen4 tool call: the output ended inside a parameter\n\n",
        "Incomplete Qwen4 tool call: the output ended inside a parameter\n\n",
    ],
    ids=["error-event", "bare-line"],
)
def test_a_stream_that_breaks_after_naming_a_broken_tool_call_is_one(line):
    broke = httpx.RemoteProtocolError("peer closed connection without sending complete body")
    answer = stream_of(chunk('{"approved": '), line, then=broke)
    with pytest.raises(calls.MalformedToolCall) as raised:
        calls.stream({"model": "m"}, transport=transport(answer))
    assert not backend_down(raised.value)


def error_chunk(**error):
    return stream_of(chunk('{"approved": '), f"data: {json.dumps({'error': error})}\n\n")


@pytest.mark.parametrize("code", [500, "503", None], ids=["500", "503", "no-code"])
def test_another_error_in_the_stream_with_a_5xx_or_no_code_means_down(code):
    error = {"message": "CUDA out of memory", "type": "internal_error"}
    answer = error_chunk(**error, **({} if code is None else {"code": code}))
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        calls.stream({"model": "m"}, transport=transport(answer))
    assert backend_down(raised.value) and "CUDA out of memory" in str(raised.value)


@pytest.mark.parametrize(
    ("code", "status"),
    [(400, 400), ("429", 429), ("context_length_exceeded", 400)],
    ids=["400", "429", "named"],
)
def test_an_error_in_the_stream_with_a_4xx_is_the_calls_own_not_down(code, status):
    """As a 4xx status is: a down backend would stop the tick, and every one after it."""
    from crew_org.llm import reraise_if_down
    from crew_org.tools.remote_errors import transient_remote

    answer = error_chunk(message="too long or too many", type="invalid_request_error", code=code)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        calls.stream({"model": "m"}, transport=transport(answer))
    assert raised.value.response.status_code == status
    assert not backend_down(raised.value) and transient_remote(raised.value) is None
    reraise_if_down(raised.value)  # raises nothing


def test_a_stream_that_drops_naming_nothing_still_means_down():
    """Nothing says why it broke, so it reads as a lost connection does (`_lost`)."""
    broke = httpx.RemoteProtocolError("peer closed connection without sending complete body")
    answer = stream_of(chunk('{"approved": '), then=broke)
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        calls.stream({"model": "m"}, transport=transport(answer))
    assert not isinstance(raised.value, calls.MalformedToolCall) and backend_down(raised.value)


def test_an_outage_after_a_broken_tool_call_still_ends_down(seen, paused):
    fake = transport(httpx.Response(500, text=MALFORMED), httpx.Response(503, text="no backend"))
    with pytest.raises(calls.ServiceUnavailableError) as raised:
        conversing(fake)
    assert backend_down(raised.value) and len(fake.sent) == 2
    failed = llm_events(seen)[-1]
    assert failed.kind is EventKind.LLM_CALL_FAILED
    assert failed.detail["malformed"] == [
        "500: Malformed Qwen4 tool call: text outside a parameter."
    ]


def test_a_reason_with_a_quoted_name_is_kept_to_its_end():
    said = 'Malformed Qwen4 tool call: text outside parameter "path" of function "view"'
    with pytest.raises(calls.MalformedToolCall) as raised:
        calls.post({"model": "m"}, transport=transport(httpx.Response(500, text=litellm_500(said))))
    assert str(raised.value) == f"500: {said}."


def test_an_answer_that_mentions_a_broken_tool_call_is_only_an_answer():
    text = '{"approved": true, "why": "Malformed Qwen4 tool call is handled"}'
    data = calls.stream({"model": "m"}, transport=transport(streamed(text)))
    assert data["choices"][0]["message"]["content"] == text


def test_a_broken_tool_call_is_asked_again_at_once_and_each_is_recorded(seen, paused):
    fake = transport(
        httpx.Response(500, text=MALFORMED), httpx.Response(500, text=INCOMPLETE), tool_calls()
    )
    answered = conversing(fake)
    assert answered.finish_reason == "tool_calls" and len(fake.sent) == 3 and paused == []
    started, finished = llm_events(seen)
    assert finished.kind is EventKind.LLM_CALL_FINISHED and "malformed" not in started.detail
    assert finished.detail["malformed"] == list(answered.malformed)
    assert [m.split(":")[1].strip() for m in answered.malformed] == [
        "Malformed Qwen4 tool call",
        "Incomplete Qwen4 tool call",
    ]


# --- the retry says what was wrong with the broken call (crew#1059) ------------------------

MALFORMED_NOTE = rulebook.says("call.tool_call_parses", "malformed")
INCOMPLETE_NOTE = rulebook.says("call.tool_call_parses", "incomplete")


def notes(sent):
    """The notes a request carries after the conversation it was given."""
    return [m["content"] for m in sent["messages"][1:]]


def test_each_retry_carries_one_note_saying_what_was_wrong_with_the_last(seen, paused):
    fake = transport(
        httpx.Response(500, text=MALFORMED), httpx.Response(500, text=INCOMPLETE), tool_calls()
    )
    conversing(fake)
    assert [notes(s) for s in fake.sent] == [[], [MALFORMED_NOTE], [INCOMPLETE_NOTE]]
    assert fake.sent[1]["messages"][-1]["role"] == "user"
    unnoted = [{k: v for k, v in s.items() if k != "messages"} for s in fake.sent]
    assert unnoted[0] == unnoted[1] == unnoted[2], "otherwise the same request"


def test_the_malformed_note_is_the_words_that_worked():
    """The words that took the replay's call through five times out of five (crew#1059)."""
    assert MALFORMED_NOTE == (
        "Your last reply's tool call couldn't be read: some of an argument's text was outside "
        "its <parameter=...> tags. Write every argument inside its own <parameter=name> ... "
        "</parameter> tags, and make one tool call at a time."
    )
    assert "ended inside a tool call" in INCOMPLETE_NOTE


@pytest.mark.parametrize(
    ("body", "note"),
    [(MALFORMED, MALFORMED_NOTE), (INCOMPLETE, INCOMPLETE_NOTE), (TYPED, INCOMPLETE_NOTE)],
    ids=BROKEN.keys(),
)
@pytest.mark.parametrize("sender", [calls.post, calls.stream], ids=["post", "stream"])
def test_the_note_is_chosen_by_how_the_server_named_the_failure(seen, paused, sender, body, note):
    fake = transport(httpx.Response(500, text=body), tool_calls())
    calls.converse(
        "developer", [{"role": "system", "content": "s"}], [], send=partial(sender, transport=fake)
    )
    assert notes(fake.sent[1]) == [note]


def test_an_error_chunk_typed_incomplete_gets_the_incomplete_note():
    error = {"message": "the output ended inside a function", "type": "incomplete_tool_call"}
    with pytest.raises(calls.MalformedToolCall) as raised:
        calls.stream({"model": "m"}, transport=transport(error_chunk(**error, code=500)))
    assert raised.value.incomplete
    with pytest.raises(calls.MalformedToolCall) as raised:
        calls.stream({"model": "m"}, transport=transport(error_chunk(**ERROR_CHUNK)))
    assert not raised.value.incomplete


def test_the_note_never_joins_the_callers_history(seen, paused):
    history = [{"role": "system", "content": "s"}, {"role": "user", "content": "Fix it."}]
    kept = json.loads(json.dumps(history))
    proxy = Proxy(calls.MalformedToolCall("500: Malformed Qwen4 tool call: x"), reply(""))
    calls.converse("developer", history, [], send=proxy)
    assert history == kept
    assert proxy.sent[1]["messages"] == [*kept, {"role": "user", "content": MALFORMED_NOTE}]


def test_the_next_round_after_a_noted_retry_carries_no_note(seen, paused):
    reading = called(("read_file", {"path": "src/metrics.py"}))
    proxy = Proxy(calls.MalformedToolCall("500: Malformed Qwen4 tool call: x"), reading)
    proxy.answers += [reply("Done."), GOOD]
    assert ask(proxy, tools=[reader()]).approved
    assert proxy.sent[1]["messages"][-1]["content"] == MALFORMED_NOTE
    later = [m.get("content") for s in proxy.sent[2:] for m in s["messages"]]
    assert MALFORMED_NOTE not in later


def test_a_tool_round_or_an_answer_is_asked_again_too(seen, paused):
    reading = called(("read_file", {"path": "src/metrics.py"}))
    proxy = Proxy(calls.MalformedToolCall("500: Malformed Qwen4 tool call: x"), reading)
    proxy.answers += [reply("Done."), calls.MalformedToolCall("500: Incomplete Qwen4 tool call")]
    proxy.answers += [GOOD]
    assert ask(proxy, tools=[reader()]).approved
    assert len(proxy.sent) == 5
    first_round = [e for e in llm_events(seen) if e.detail.get("round") == 1]
    assert first_round[-1].detail["malformed"] == ["500: Malformed Qwen4 tool call: x"]
    answer = [e for e in llm_events(seen) if e.detail.get("try") == 1]
    assert answer[-1].detail["malformed"] == ["500: Incomplete Qwen4 tool call"]


def test_a_tool_round_broken_past_its_retries_is_recorded_as_failed(seen, paused):
    tries = calls.MALFORMED_RETRIES + 1
    proxy = Proxy(
        *(calls.MalformedToolCall("500: Malformed Qwen4 tool call: x") for _ in range(tries))
    )
    with pytest.raises(calls.MalformedToolCall):
        ask(proxy, tools=[reader()])
    failed = llm_events(seen)[-1]
    assert (failed.kind, failed.detail["round"]) == (EventKind.LLM_CALL_FAILED, 1)
    assert failed.detail["malformed"] == ["500: Malformed Qwen4 tool call: x"] * tries


def test_after_the_last_retry_it_is_the_calls_own_failure_never_model_unavailable(seen, paused):
    from crew_org.llm import ModelUnavailable, reraise_if_down

    tries = calls.MALFORMED_RETRIES + 1
    fake = transport(*(httpx.Response(500, text=MALFORMED) for _ in range(tries)), tool_calls())
    with pytest.raises(calls.MalformedToolCall) as raised:
        conversing(fake)
    assert len(fake.sent) == tries and len(raised.value.tries) == tries
    assert not backend_down(raised.value)
    try:
        reraise_if_down(raised.value)
    except ModelUnavailable:
        pytest.fail("a broken tool call stopped the tick as a down backend")
    failed = llm_events(seen)[-1]
    assert failed.kind is EventKind.LLM_CALL_FAILED
    assert failed.detail["malformed"] == list(raised.value.tries)
    assert failed.detail["error"].startswith("MalformedToolCall: 500: Malformed Qwen4 tool call")


def test_the_retries_are_the_limit_set(seen, paused, monkeypatch):
    monkeypatch.setattr(calls, "MALFORMED_RETRIES", 0)
    fake = transport(httpx.Response(500, text=MALFORMED), tool_calls())
    with pytest.raises(calls.MalformedToolCall):
        conversing(fake)
    assert len(fake.sent) == 1


def test_a_broken_tool_call_after_a_lost_connection_is_still_not_down(seen, paused):
    """The broken call is raised while the lost connection is handled: the chain has both."""
    tries = calls.MALFORMED_RETRIES + 1
    broken = [httpx.Response(500, text=MALFORMED) for _ in range(tries)]
    fake = transport(*broken[:-1], no_answer("connect"), broken[-1])
    with pytest.raises(calls.MalformedToolCall) as raised:
        conversing(fake)
    assert isinstance(raised.value.__context__, calls.NoResponse)
    assert not backend_down(raised.value)


def test_a_client_librarys_500_naming_a_broken_tool_call_is_not_down():
    class InternalServerError(Exception):
        pass

    assert not backend_down(InternalServerError(json.loads(MALFORMED)["error"]["message"]))
    assert backend_down(InternalServerError("Error code: 500 - CUDA out of memory"))
