"""The Developer's session: its tools, signals, history, endings and records (crew#778).

The workspace container is stood in for by `Fake`, which answers each command from a
table, and the proxy by `Proxy`, which answers each model call in turn. The real
session, through LiteLLM and in a held container, is in the pull request.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from crew_org import calls, events, telemetry
from crew_org.events import CrewEvent, EventKind, EventSink
from crew_org.rulebook import Refusal
from crew_org.session import conversation, history, signals
from crew_org.session.container import GONE, Gone
from crew_org.session.history import Turn
from crew_org.session.tools import Reply, Tools, check_form

APP = "def f():\n    return 1\n\n\nx = 1\n"
TEST = "from app import f\n\n\ndef test_f():\n    assert f() == 1\n"
CHECKS = SimpleNamespace(verify=(("uv", "run", "pytest"), ("uv", "run", "ruff", "check", ".")))


@dataclass
class Ran:
    command: str
    code: int
    output: str
    seconds: float = 0.0


class Fake:
    """The held container: each command answered by the first entry its line starts with."""

    def __init__(self, answers=None, resynced=None):
        self.answers = answers or {}
        self.ran: list[tuple[list[str], str | None]] = []
        # What setup run again answers, in turn: none while the dependency files are as
        # it left them.
        self.resynced = list(resynced or [])

    def start(self):
        return Ran("start", 0, "")

    def setup(self, timeout=900):
        return None

    def resync(self, timeout=900):
        if not self.resynced:
            return None
        self.ran.append((["setup"], None))
        return self.resynced.pop(0)

    def exec(self, command, timeout=300, stdin=None):
        self.ran.append((command, stdin))
        line = " ".join(command)
        for key, answer in self.answers.items():
            if line.startswith(key):
                code, output = answer(stdin) if callable(answer) else answer
                return Ran(line, code, output)
        return Ran(line, 0, "")

    def stop(self):
        pass


@pytest.fixture
def root(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "app.py").write_text(APP)
    (tmp_path / "tests" / "test_app.py").write_text(TEST)
    return tmp_path


@pytest.fixture
def seen():
    found: list = []
    sink = EventSink(None)
    sink.subscribe(found.append)
    events.reset_bridge()
    events._TARGETS.append((sink, None))
    yield found
    events.reset_bridge()


def tools(root, fake=None, coverage=None):
    return Tools(root, fake or Fake(), CHECKS, coverage)


# --- the tools ----------------------------------------------------------------------------


def test_a_file_is_text_by_its_content_not_its_name(root):
    """Pass 1 refused crew-presentation's one-line `site/css/design-system.version`."""
    (root / "site").mkdir()
    (root / "site" / "design-system.version").write_text("1.4.0\n")
    (root / "site" / "logo.bin").write_bytes(b"\x89PNG\0\0")
    t = tools(root)
    assert "1.4.0" in t.call("view", {"path": "site/design-system.version"}).text
    binary = t.call("view", {"path": "site/logo.bin"})
    assert (binary.kind, binary.rule, binary.empty) == ("refused", "session.view", False)


def test_a_lookup_for_what_isnt_there_found_nothing(root):
    t = tools(root)
    missing = t.call("view", {"path": "src/nope.py"})
    assert (missing.rule, missing.empty) == ("session.view", True)
    assert t.call("search", {"pattern": "zebra"}).empty
    assert t.call("find", {"name": "nope"}).empty
    assert t.call("tests_for", {"definition": "f"}).empty  # no map: Python only
    assert not t.call("search", {"pattern": "return"}).empty


def test_search_honours_its_path_and_takes_text_that_isnt_a_pattern(root):
    """Pass 1 dropped `path` silently, and `def f(` found nothing as a regex."""
    reply = tools(root).call("search", {"pattern": "def f(", "path": "src"})
    assert "as plain text (it isn't a valid pattern)" in reply.text
    assert "src/app.py" in reply.text and "tests/" not in reply.text


def test_every_tool_refuses_an_argument_it_doesnt_take(root):
    reply = tools(root).call("search", {"pattern": "x", "glob": "*.py"})
    assert (reply.kind, reply.rule) == ("refused", "session.arguments")
    assert "`glob`" in reply.text and "`path`" in reply.text


def test_a_path_outside_the_worktree_is_refused(root):
    for given in ("../secrets", "/etc/passwd", ".git/config"):
        reply = tools(root).call("view", {"path": given})
        assert reply.rule == "session.path", given


# --- symlinks: the tools run on the host (crew#778) -----------------------------------------


@pytest.fixture
def outside(tmp_path_factory):
    """A folder beside the worktree, with a host file in it."""
    there = tmp_path_factory.mktemp("outside")
    (there / "secret.py").write_text("TOKEN = 'the host's'\n")
    return there


def test_a_link_to_a_folder_outside_is_refused_for_reading_and_writing(root, outside):
    (root / "src" / "out").symlink_to(outside, target_is_directory=True)
    t = tools(root)
    for name, args in [
        ("view", {"path": "src/out/secret.py"}),
        ("search", {"pattern": "TOKEN", "path": "src/out"}),
        ("write_file", {"path": "src/out/planted.py", "content": "x = 1\n"}),
        ("replace_text", {"path": "src/out/secret.py", "old": "TOKEN = 'the host's'", "new": "y"}),
        ("replace_definition", {"path": "src/out/secret.py", "name": "TOKEN", "source": "y"}),
    ]:
        assert t.call(name, args).rule == "session.path", name
    assert not (outside / "planted.py").exists()
    assert (outside / "secret.py").read_text() == "TOKEN = 'the host's'\n"


def test_a_link_to_a_file_outside_is_refused_for_reading_and_writing(root, outside):
    (root / "src" / "secret.py").symlink_to(outside / "secret.py")
    t = tools(root)
    assert t.call("view", {"path": "src/secret.py"}).rule == "session.path"
    reply = t.call("write_file", {"path": "src/secret.py", "content": "x\n", "overwrite": True})
    assert reply.rule == "session.path"
    assert (outside / "secret.py").read_text() == "TOKEN = 'the host's'\n"


def test_search_and_find_walk_past_links_without_following_them(root, outside):
    (root / "src" / "out").symlink_to(outside, target_is_directory=True)
    (root / "src" / "secret.py").symlink_to(outside / "secret.py")
    t = tools(root)
    assert t.call("search", {"pattern": "TOKEN"}).text.startswith("0 lines match")
    assert "secret.py" not in t.call("find", {"name": "TOKEN"}).text


def test_a_link_that_stays_inside_still_reads(root):
    (root / "lib").symlink_to(root / "src", target_is_directory=True)
    reply = tools(root).call("view", {"path": "lib/app.py"})
    assert reply.kind != "refused" and "def f():" in reply.text


def test_a_link_inside_is_still_not_edited_through(root):
    (root / "src" / "alias.py").symlink_to(root / "src" / "app.py")
    reply = tools(root).call(
        "write_file", {"path": "src/alias.py", "content": "x\n", "overwrite": True}
    )
    assert reply.rule == "session.path" and "symbolic link" in reply.text
    assert (root / "src" / "app.py").read_text() == APP


def test_a_link_swapped_in_after_the_check_fails_the_open(root, outside):
    """A process still running in the container can replace a folder with a link
    between the check and the read or write: the open follows no link."""
    t = tools(root)
    real, _ = t._path("src/app.py")
    (root / "src").rename(root / "src-moved")
    (root / "src").symlink_to(outside, target_is_directory=True)
    (outside / "app.py").write_text("HOST = 1\n")
    with pytest.raises(Refusal) as refused:
        t._read(real, "src/app.py")
    assert refused.value.rule == "session.path"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    with pytest.raises(Refusal):
        t._open(real, flags, "src/app.py")
    assert (outside / "app.py").read_text() == "HOST = 1\n"


def test_replace_text_takes_whole_lines_only(root):
    """The probe's bare name, unique, landed its insert inside the `def` line."""
    t = tools(root)
    reply = t.call("replace_text", {"path": "src/app.py", "old": "def f", "new": "def g"})
    assert (reply.rule, (root / "src" / "app.py").read_text()) == ("session.replace_text", APP)
    assert "only part of a line" in reply.text and "line 1" in reply.text


def test_a_miss_shows_the_closest_block_numbered(root):
    reply = tools(root).call(
        "replace_text", {"path": "src/app.py", "old": "def f():\n    return 2", "new": "y = 9"}
    )
    assert "The closest block starts at line 1" in reply.text
    assert "    2|     return 1" in reply.text


def test_an_edit_that_would_stop_a_file_parsing_isnt_applied(root):
    """The Sponsor's decision on crew#778: reverted and explained."""
    reply = tools(root).call(
        "replace_text", {"path": "src/app.py", "old": "x = 1", "new": "x = (1"}
    )
    assert (reply.kind, reply.rule) == ("refused", "session.parse_guard")
    assert "NOT been applied" in reply.text and "x = (1" in reply.text
    assert (root / "src" / "app.py").read_text() == APP


def test_an_edit_reports_only_the_lint_it_added(root):
    def ruff(stdin):
        found = [f"src/app.py:1:8: F401 `{m}` imported but unused" for m in ("os", "sys")]
        return 1, "\n".join(f for f in found if f"import {f.split('`')[1]}" in stdin)

    (root / "src" / "app.py").write_text("import sys\n" + APP)
    t = tools(root, Fake({"uv run ruff check": ruff}))
    reply = t.call("replace_text", {"path": "src/app.py", "old": "x = 1", "new": "import os"})
    assert reply.kind == "ok"
    assert "new with this edit: F401 `os` imported but unused." in reply.text
    assert "`sys`" not in reply.text
    assert "    6| import os" in reply.text  # the edited lines, numbered


def test_a_run_records_its_commands_codes_and_first_failure(root):
    failed = "FAILED tests/test_app.py::test_f - assert 1 == 2\nE   assert 1 == 2\n1 failed"
    t = tools(root, Fake({"uv run pytest": (1, failed)}))
    reply = t.call("run", {"what": "suite"})
    assert reply.kind == "failed" and reply.text.startswith("Failed: `uv run pytest`.")
    run = t.runs[-1]
    assert [c["code"] for c in run["commands"]] == [1, 0]
    assert run["failing"] == ["tests/test_app.py::test_f"]
    assert "assert 1 == 2" in run["first_error"]


def test_a_container_thats_gone_ends_the_tools(root):
    t = tools(root, Fake({"uv run pytest": (GONE, "the workspace container is gone")}))
    with pytest.raises(Gone):
        t.call("run", {"what": "tests", "tests": ["tests/test_app.py"]})


# --- the signals, and what's kept --------------------------------------------------------


def view(path, kind="ok"):
    return ("view", Reply("", kind, "", {"path": path}))


def edit(path):
    return ("replace_text", Reply("", "ok", "", {"path": path}))


def test_the_signals_count_reading_since_acting_and_views_since_an_edit():
    watch = signals.Signals()
    watch.after([view("a.py")], {})
    seen = watch.after([view("a.py"), view("b.py")], {"reasoning_tokens": 900})
    assert (seen["since_action"], seen["most_views"], seen["most_viewed"]) == (2, 2, "a.py")
    assert seen["reasoning_tokens"] == 900
    seen = watch.after([edit("a.py")], {})
    assert (seen["since_action"], seen["most_views"], seen["edits_since_run"]) == (0, 1, 1)
    seen = watch.after([("run", Reply("", "failed", ""))], {})
    assert seen["edits_since_run"] == 0


def test_a_ceiling_stops_reading_without_acting_and_circling_one_file(monkeypatch):
    monkeypatch.setattr(signals, "READING_CALLS", 3)
    monkeypatch.setattr(signals, "VIEWS_OF_ONE_FILE", 4)
    watch = signals.Signals()
    for _ in range(2):
        watch.after([view("a.py"), view("a.py")], {})
    assert watch.ceiling() == {"ceiling": "re_viewing", "file": "a.py", "views": 4}
    watch = signals.Signals()
    for _ in range(3):
        watch.after([], {})
    assert watch.ceiling() == {"ceiling": "reading", "calls": 3}


def test_compaction_keeps_each_files_latest_view_the_latest_run_and_the_newest_turn():
    def turn(name, path="", kind="ok"):
        return Turn(
            Reply(f"{name} {path} whole", kind, f"{name} {path}", {"path": path}), "", name, {}
        )

    said = {"role": "assistant", "content": ""}
    whole = [
        said, turn("view", "a.py"), turn("view", "b.py"), turn("run", kind="failed"),
        said, turn("view", "a.py"), turn("replace_text", "b.py"), turn("run", kind="passed"),
        said, turn("search"),
    ]  # fmt: skip
    kept = [not t.masked for t in history.compact(whole) if isinstance(t, Turn)]
    # a.py's first view is stale, b.py's view predates its edit, the first run is older.
    assert kept == [False, False, False, True, False, True, True]
    sent = history.messages("system", "start", history.compact(whole))
    assert sent[3]["content"] == "(older) view a.py"


def test_compaction_clears_every_earlier_reasoning_field_then_masks():
    def asked(text):
        return {"role": "assistant", "content": "", "reasoning_content": text}

    old = Turn(Reply("long text", "ok", "viewed", {"path": "a.py"}), "", "search", {})
    whole = [asked("one"), old, asked("two"), asked("three")]
    out = history.compact(whole)
    assert [m.get("reasoning_content") for m in out if isinstance(m, dict)] == ["", "", "three"]
    assert out[1].masked
    assert whole[0]["reasoning_content"] == "one"  # the caller's history isn't changed


# --- the session ---------------------------------------------------------------------------


def said(*made, content="", reasoning=0, prompt=1000, finish="tool_calls"):
    return {
        "id": "resp",
        "choices": [
            {
                "message": {
                    "content": content,
                    "tool_calls": [
                        {
                            "id": f"call-{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(made)
                    ],
                },
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": 40 + reasoning,
            "completion_tokens_details": {"reasoning_tokens": reasoning},
            "prompt_tokens_details": {"cached_tokens": prompt // 2},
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
        return answer


DONE = {"criteria": [{"criterion": "f is 2", "test": "tests/test_app.py::test_f"}]}
DONE |= {"docs": "none describe it", "summary": "f returns 2"}


def thinking(made, text, **kw):
    answer = said(*made, **kw)
    answer["choices"][0]["message"]["reasoning_content"] = text
    return answer


def run_session(root, proxy, fake=None, **settings):
    s = conversation.session(root, "# Story\n\nf returns 2.", fake or Fake(), CHECKS, send=proxy)
    for key, value in settings.items():
        setattr(s, key, value)
    return s, s.run()


def kinds(found, kind):
    return [e for e in found if e.kind == kind]


def test_a_session_works_by_tools_until_done_and_records_every_call(root, seen):
    proxy = Proxy(
        said(("view", {"path": "src/app.py"}), ("search", {"pattern": "nothing-here"})),
        said(
            ("replace_text", {"path": "src/app.py", "old": "    return 1", "new": "    return 2"})
        ),
        said(("run", {"what": "suite"}), reasoning=300),
        said(("done", DONE)),
    )
    s, ending = run_session(root, proxy)
    assert (ending.how, ending.stop, ending.said["summary"]) == ("done", "", "f returns 2")
    assert ending.said["changed_tests"] == [] and ending.said["criteria"] == DONE["criteria"]
    assert "return 2" in (root / "src" / "app.py").read_text()
    # The tools the model was offered, and the conversation it was sent, grown whole.
    assert [t["function"]["name"] for t in proxy.sent[0]["tools"]][-2:] == ["done", "blocked"]
    assert [m["role"] for m in proxy.sent[1]["messages"]] == [
        "system", "user", "assistant", "tool", "tool",
    ]  # fmt: skip
    assert "## How this session works" in proxy.sent[0]["messages"][1]["content"]
    # The records (P5): each call's events, each tool call, and the signals after each.
    started = kinds(seen, EventKind.SESSION_STARTED)[0].detail
    assert started["start_chars"]["total"] > 0 and started["limits"]["reading_calls"] == 60
    assert [e.detail["turn"] for e in kinds(seen, EventKind.LLM_CALL_STARTED)] == [1, 2, 3, 4]
    tools_seen = kinds(seen, EventKind.TOOL_FINISHED)
    assert [e.detail["tool"] for e in tools_seen] == [
        "view", "search", "replace_text", "run", "done",
    ]  # fmt: skip
    search = tools_seen[1].detail
    assert (search["found_nothing"], search["looked_for"]) == (True, "nothing-here")
    run = tools_seen[3].detail
    assert [c["code"] for c in run["commands"]] == [0, 0] and run["result"] == "passed"
    assert run["run"] == "suite"
    turns = [e.detail for e in kinds(seen, EventKind.SESSION_TURN)]
    assert [t["since_action"] for t in turns] == [1, 0, 0, 1]
    assert turns[0]["empty_lookups"] == 1 and turns[2]["reasoning_tokens"] == 300
    ended = kinds(seen, EventKind.SESSION_ENDED)[0].detail
    assert (ended["how"], ended["model_calls"], ended["edits_applied"], ended["test_runs"]) == (
        "done",
        4,
        1,
        1,
    )
    assert ended["prompt_tokens"] == 4000 and ended["cached_tokens"] == 2000


def test_a_refused_ending_is_a_reply_and_the_session_goes_on(root, seen):
    proxy = Proxy(said(("done", {"summary": "x", "criteria": []})), said(("done", DONE)))
    _, ending = run_session(root, proxy)
    assert ending.how == "done"
    refused = kinds(seen, EventKind.TOOL_FINISHED)[0].detail
    assert (refused["result"], refused["rule"]) == ("refused", "session.arguments")
    assert "`docs`" in proxy.sent[1]["messages"][-1]["content"]


def test_blocked_ends_the_session_with_what_is_missing(root):
    missing = {"missing": "the rate's cap", "kind": "choice"}
    _, ending = run_session(root, Proxy(said(("blocked", missing))))
    assert (ending.how, ending.said, ending.stop) == ("blocked", missing, "")


def test_three_replies_that_call_no_tool_end_the_session_as_blocked(root):
    proxy = Proxy(*(said(content=f"thinking {i}") for i in range(3)))
    _, ending = run_session(root, proxy)
    assert (ending.how, ending.stop, ending.said["kind"]) == ("blocked", "no_tool_call", "stop")
    assert ending.evidence["stop"]["replies"] == ["thinking 0", "thinking 1", "thinking 2"]
    assert proxy.sent[1]["messages"][-1] == {"role": "user", "content": conversation.QUIET}


def test_the_same_first_error_after_three_runs_with_edits_between_stops_it(root):
    failed = "FAILED tests/test_app.py::test_f - assert 1 == 2\nE   assert 1 == 2"
    run = ("run", {"what": "tests", "tests": ["tests/test_app.py"]})

    def change(a, b):
        return said(("replace_text", {"path": "src/app.py", "old": f"x = {a}", "new": f"x = {b}"}))

    proxy = Proxy(said(run), change(1, 2), said(run), change(2, 3), said(run))
    _, ending = run_session(root, proxy, Fake({"uv run pytest": (1, failed)}))
    assert (ending.how, ending.stop, ending.said["kind"]) == ("blocked", "no_progress", "stop")
    assert "`tests/test_app.py::test_f` after 3 runs" in ending.said["missing"]
    assert ending.evidence["last_failure"]["failing"] == ["tests/test_app.py::test_f"]
    assert ending.evidence["last_run"] == {
        "what": "tests",
        "ok": False,
        "first_error": ending.evidence["last_failure"]["first_error"],
        "failing": ["tests/test_app.py::test_f"],
    }
    assert ending.evidence["tried"]["files_edited"] == ["src/app.py"]
    assert ending.evidence["signals"]["edits_since_run"] == 0


def test_an_ending_carries_the_last_run_green_and_the_end_of_its_last_words(root):
    """crew#778: the return note says the last run was green, and what it last said."""
    long = "I'll check the docs. " * 40 + "Now the suite, one final time:"
    run = said(("run", {"what": "suite"}), content=long)
    quiet = said(("blocked", {"missing": "the rate's cap", "kind": "fact"}), content="")
    _, ending = run_session(root, Proxy(run, quiet))
    assert ending.how == "blocked"
    assert ending.evidence["last_run"] == {
        "what": "suite",
        "ok": True,
        "first_error": "",
        "failing": [],
    }
    assert ending.evidence["last_failure"] is None
    words = ending.evidence["last_words"]
    assert words.endswith("Now the suite, one final time:"), "the last text, not an empty one"
    assert words.startswith("…") and len(words) <= conversation.LAST_WORDS + 1


def test_reading_without_acting_stops_at_its_ceiling(root, monkeypatch):
    monkeypatch.setattr(signals, "READING_CALLS", 2)
    look = said(("view", {"path": "src/app.py"}))
    _, ending = run_session(root, Proxy(look, look))
    assert (ending.how, ending.stop) == ("blocked", "ceiling")
    assert ending.said == {"missing": "2 calls with no edit and no run", "kind": "stop"}
    assert ending.evidence["stop"] == {"ceiling": "reading", "calls": 2}
    assert ending.evidence["tried"]["files_read"] == ["src/app.py"]


def test_the_backstop_of_model_time_stops_it(root):
    _, ending = run_session(root, Proxy(), backstop_s=0)
    assert (ending.how, ending.stop) == ("blocked", "backstop")


def test_a_failed_call_interrupts_the_session_and_blames_nothing(root, seen):
    down = calls.ServiceUnavailableError("503: no backend")
    _, ending = run_session(root, Proxy(down))
    assert (ending.how, ending.why, ending.error) == ("interrupted", "call_failed", down)
    assert kinds(seen, EventKind.LLM_CALL_FAILED)


BROKEN_CALL = "500: Malformed Qwen4 tool call: text outside a parameter."


def test_a_tool_call_the_server_failed_is_asked_again_and_counted_as_malformed(root, seen):
    """crew#1057: a Developer session stopped at call 39 on 2026-12-04, read as down."""
    blocked = said(("blocked", {"missing": "the rate's cap", "kind": "fact"}))
    proxy = Proxy(calls.MalformedToolCall(BROKEN_CALL), blocked)
    s, ending = run_session(root, proxy)
    assert ending.how == "blocked" and s.calls == 1 and len(proxy.sent) == 2
    assert s.troubles == [
        {
            "call": 1,
            "kind": "malformed",
            "prompt_tokens": 1000,
            "error": BROKEN_CALL,
            "retried": True,
        }
    ]
    (ended,) = kinds(seen, EventKind.SESSION_ENDED)
    assert ended.detail["troubles"] == s.troubles


def test_a_tool_call_broken_past_its_retries_is_the_sessions_own_failure(root, seen):
    from crew_org.llm import ModelUnavailable, reraise_if_down

    tries = calls.MALFORMED_RETRIES + 1
    proxy = Proxy(*(calls.MalformedToolCall(BROKEN_CALL) for _ in range(tries)))
    s, ending = run_session(root, proxy)
    assert (ending.how, ending.why) == ("interrupted", "call_failed")
    assert isinstance(ending.error, calls.MalformedToolCall)
    try:
        reraise_if_down(ending.error)
    except ModelUnavailable:
        pytest.fail("a broken tool call stopped the tick as a down backend")
    assert [(t["call"], t["kind"], t["retried"]) for t in s.troubles] == [
        *[(1, "malformed", True)] * (tries - 1),
        (1, "malformed", False),
    ]
    assert len(kinds(seen, EventKind.LLM_CALL_FAILED)) == 1


def test_a_container_thats_gone_interrupts_the_session(root):
    gone = Fake({"uv run pytest": (GONE, "the workspace container is gone")})
    _, ending = run_session(root, Proxy(said(("run", {"what": "suite"}))), gone)
    assert (ending.how, ending.why) == ("interrupted", "workspace_gone")


class Counting(Proxy):
    """A model that reports a prompt's tokens as its characters, as the session counts them."""

    def __call__(self, body):
        answer = super().__call__(body)
        answer["usage"]["prompt_tokens"] = conversation._chars(body["messages"])
        return answer


BIG = "".join(f"x{i} = {i}\n" for i in range(400))  # a file of about 3,600 characters


def at_start(s):
    return conversation._chars(history.messages(s.system, s.start, []))


def test_a_session_compacts_each_time_it_reaches_the_limit_and_carries_on(root, seen):
    (root / "src" / "big.py").write_text(BIG)
    # Seven views of one file, a different hundred lines each: a compaction keeps the newest.
    views = [
        said(("view", {"path": "src/big.py", "from_line": n, "to_line": n + 99}))
        for n in range(1, 400, 50)[:7]
    ]
    proxy = Counting(*views, said(("done", DONE)))
    s = conversation.session(root, "# Story\n\nf returns 2.", Fake(), CHECKS, send=proxy)
    s.compact_at = at_start(s) + 6_000  # room for three views past the start, not four
    ending = s.run()
    assert ending.how == "done" and len(proxy.sent) == 8
    first, second = kinds(seen, EventKind.SESSION_COMPACTED)
    assert [first.detail["compaction"], second.detail["compaction"]] == [1, 2]
    assert (first.detail["turn"], second.detail["turn"]) == (5, 7)
    # The first keeps the 4th view whole, as the newest; the second masks it and the 5th.
    assert first.detail["turns_newly_masked"] == 3 and second.detail["turns_newly_masked"] == 2
    assert second.detail["turns_masked"] == 5
    for each in (first, second):
        assert each.detail["estimated_after"] < s.compact_at <= each.detail["estimated_tokens"]
    assert s.compactions == [{k: e.detail[k] for k in s.compactions[0]} for e in (first, second)]
    (ended,) = kinds(seen, EventKind.SESSION_ENDED)
    assert [c["turn"] for c in ended.detail["compactions"]] == [5, 7]


def test_a_compaction_that_cant_get_back_under_the_limit_stops_the_session(root, seen):
    # What the model writes is never masked, so compacting can't free it.
    talk = said(LOOK, content="y" * 20_000)
    proxy = Counting(talk, said(("done", DONE)))
    s = conversation.session(root, "# Story\n\nf returns 2.", Fake(), CHECKS, send=proxy)
    s.compact_at = at_start(s) + 15_000
    ending = s.run()
    assert (ending.how, ending.stop, ending.said["kind"]) == ("blocked", "context_full", "stop")
    assert len(proxy.sent) == 1  # no call was made with a prompt it couldn't hold
    (compacted,) = kinds(seen, EventKind.SESSION_COMPACTED)
    stop = ending.evidence["stop"]
    assert stop["estimated_after"] == compacted.detail["estimated_after"] >= s.compact_at
    assert stop["limit"] == s.compact_at
    (ended,) = kinds(seen, EventKind.SESSION_ENDED)
    assert ended.detail["stop"] == "context_full" and len(ended.detail["compactions"]) == 1


LOOK = ("view", {"path": "src/app.py", "from_line": 1, "to_line": 2})


def assistants(body):
    return [m for m in body["messages"] if m["role"] == "assistant"]


def test_the_reasoning_field_is_stored_and_sent_back_on_its_assistant_message(root, seen):
    proxy = Proxy(
        thinking([LOOK], "first thoughts", reasoning=7),
        said(LOOK),
        said(("done", DONE)),
    )
    s, _ = run_session(root, proxy)
    first, second = assistants(proxy.sent[1])[0], assistants(proxy.sent[2])
    assert first["reasoning_content"] == "first thoughts"
    assert "reasoning_content" not in second[1]  # the turn without one is sent as before
    turns = kinds(seen, EventKind.SESSION_TURN)
    assert turns[0].detail["reasoning_kept_chars"] == len("first thoughts")
    assert turns[0].detail["reasoning_kept_tokens"] == 7


def test_compaction_clears_the_field_once_before_the_tail_and_the_masking(root, seen):
    s = conversation.session(root, "# Story", Fake(), CHECKS, send=Proxy())
    s._chars_per_token = 1.0
    # Two turns in, then the trigger passes: every turn but the newest is cleared at once.
    s.history = [
        {"role": "assistant", "content": "", "reasoning_content": "aaaa", "tool_calls": []},
        {"role": "assistant", "content": "", "reasoning_content": "bbbbbb", "tool_calls": []},
    ]
    s._reasoning_by_item = {0: 3, 1: 5}
    s.compact_at = 1
    sent, _ = s._messages()
    got = [m.get("reasoning_content") for m in sent if m["role"] == "assistant"]
    assert got == ["", "bbbbbb"]  # the newest turn keeps its field, as the masking's tail does
    (compacted,) = s.compactions
    assert compacted["reasoning_chars_cleared"] == 4
    assert compacted["reasoning_tokens_cleared"] == 3
    # What is kept afterwards is the newest turn's own count, as its chars are.
    assert sum(s._reasoning_by_item.values()) == 5
    assert history.reasoning_size(s.history) == len("bbbbbb")


def test_the_field_text_reaches_neither_telemetry_nor_the_package(root, seen):
    proxy = Proxy(thinking([LOOK], "SECRET-THOUGHT", reasoning=4), said(("done", DONE)))
    run_session(root, proxy, compact_at=1)
    for event in seen:
        assert "SECRET-THOUGHT" not in json.dumps(telemetry.view(event), default=str)
        assert "SECRET-THOUGHT" not in json.dumps(event.detail, default=str)


def test_a_worktree_with_a_host_made_venv_is_refused(root):
    assert conversation.unfit(root) is None
    (root / ".venv").mkdir()
    assert "crew#780" in (conversation.unfit(root) or "")


def test_telemetry_gets_the_sessions_counts_never_its_paths_or_text():
    event = CrewEvent(
        kind=EventKind.TOOL_FINISHED,
        summary="viewed src/app.py",
        detail={
            "tool": "search",
            "turn": 3,
            "target": "src/secret_plan.py",
            "result": "ok",
            "args_chars": 40,
            "reply_chars": 900,
            "found_nothing": True,
            "looked_for": "password",
            "commands": [{"command": "uv run pytest", "code": 1}],
            "first_error": "assert 1 == 2",
            "rule": "session.search",
        },
    )
    out = telemetry.view(event)
    assert {"tool", "turn", "args_chars", "reply_chars", "found_nothing", "rule"} <= set(out)
    assert not {"target", "looked_for", "commands", "first_error", "result", "summary"} & set(out)


def test_a_session_from_a_branch_with_work_is_told_that_where_the_hints_would_be(root, seen):
    """P2 and P3: review's findings and the last `done`, or the checkpoint's message."""
    told = "## What review returned it for\n\n- `f` still caps at 100"
    s = conversation.session(root, "# Story", Fake(), CHECKS, instead_of_hints=told)
    assert told in s.start and "## Likely relevant" not in s.start
    assert s.start.index(told) < s.start.index("## How this session works")
    sizes = kinds(seen, EventKind.SESSION_STARTED)[0].detail["start_chars"]
    assert sizes["instead_of_hints"] == len(told) and "hints" not in sizes
    assert "## Likely relevant" in conversation.session(root, "# Story", Fake(), CHECKS).start


def test_a_returned_story_s_start_counts_its_findings_inside_the_total(root, seen):
    """crew#919: a start with no findings section shows as `findings: 0` in the events."""
    told = "## What review or QA said\n\nNo test proves its criteria."
    conversation.session(
        root, "# Story", Fake(), CHECKS, instead_of_hints=told, findings=40, sponsor=0
    )
    conversation.session(root, "# Story", Fake(), CHECKS)
    returned, fresh = (e.detail["start_chars"] for e in kinds(seen, EventKind.SESSION_STARTED))
    assert returned["findings"] == 40 and "findings" not in fresh
    # crew#924: no Sponsor review shows as `sponsor: 0`, inside the findings.
    assert returned["sponsor"] == 0 and "sponsor" not in fresh
    parts = sum(v for k, v in returned.items() if k not in ("total", "findings", "sponsor"))
    assert returned["total"] == parts, "a part of instead_of_hints, not counted twice"


def test_the_caller_is_given_each_run_once_it_has_run(root):
    """Delivery commits a checkpoint after a green run (P3)."""
    runs: list[dict] = []
    failed = "FAILED tests/test_app.py::test_f - assert 1 == 2"
    fake = Fake({"uv run pytest -q tests/test_app.py": (1, failed)})
    proxy = Proxy(
        said(("run", {"what": "tests", "tests": ["tests/test_app.py"]})),
        said(("run", {"what": "suite"}), ("run", {"what": "tests"})),  # the second is refused
        said(("done", DONE)),
    )
    s = conversation.session(root, "# Story", fake, CHECKS, send=proxy, after_run=runs.append)
    assert s.run().how == "done"
    assert [(r["what"], r["ok"], r["turn"]) for r in runs] == [
        ("tests", False, 1),
        ("suite", True, 2),
    ]


def test_a_failing_step_after_a_run_is_recorded_and_the_session_goes_on(root, seen):
    def commit(run):
        raise OSError("index.lock exists")

    proxy = Proxy(said(("run", {"what": "suite"})), said(("done", DONE)))
    s = conversation.session(root, "# Story", Fake(), CHECKS, send=proxy, after_run=commit)
    assert s.run().how == "done"
    assert s.after_run_errors == ["OSError: index.lock exists"]
    (failed,) = kinds(seen, EventKind.TOOL_FAILED)
    assert (failed.detail["tool"], failed.detail["turn"]) == ("after_run", 1)
    ended = kinds(seen, EventKind.SESSION_ENDED)[0].detail
    assert ended["after_run_errors"] == ["OSError: index.lock exists"]


# --- setup again when the dependency files change (crew#814) -------------------------------

SYNC = "uv sync --extra dev"
OFFLINE = "Resolved 40 packages\nerror: Failed to fetch: `https://pypi.org/simple/pytest/`\n"
OFFLINE += "  Caused by: dns error: failed to lookup address information"


def test_setup_run_again_comes_before_the_checks_and_the_reply_says_so(root):
    fake = Fake(resynced=[Ran(SYNC, 0, "Resolved 40 packages", 41.0)])
    reply = tools(root, fake).run("suite")
    assert [c for c, _ in fake.ran] == [["setup"], *map(list, CHECKS.verify)]
    assert (
        reply.kind == "passed" and f"Setup ran first, with the network, as `{SYNC}`" in reply.text
    )
    assert [c["command"] for c in reply.detail["commands"]][0] == SYNC


def test_a_failed_setup_run_again_is_the_run_s_reply_with_its_output(root):
    """sprint-metrics#671: the model saw `dns error` from every check, never why."""
    fake = Fake(resynced=[Ran(SYNC, 2, "x" * 3000 + OFFLINE, 3.0)])
    t = tools(root, fake)
    reply = t.run("lint")
    assert reply.kind == "failed" and [c for c, _ in fake.ran] == [["setup"]], "nothing else ran"
    assert reply.text.startswith("Failed: setup, so nothing else ran. The dependency files")
    assert f"$ {SYNC}\n(exit 2)\n" in reply.text and reply.text.endswith(OFFLINE)
    assert len(reply.text) < 2000, "its output's end"
    assert t.resetups == [False] and t.runs[-1]["first_error"].startswith("error: Failed to fetch")
    assert t.run("lint").kind == "passed", "no change left to set up: the checks run"


def test_a_failed_setup_before_the_lint_after_an_edit_is_said_and_the_edit_stays(root):
    """The lint is `uv run ruff`: with a stale lockfile it found nothing, and said so."""
    fake = Fake(resynced=[Ran(SYNC, 2, OFFLINE)])
    t = tools(root, fake)
    reply = t.call(
        "replace_text", {"path": "src/app.py", "old": "    return 1", "new": "    return 2"}
    )
    assert reply.kind == "ok" and "return 2" in (root / "src" / "app.py").read_text()
    assert "Not linted: setup failed, as below." in reply.text
    assert "Lint finds" not in reply.text and [c for c, _ in fake.ran] == [["setup"]]
    assert "before the lint, with the network, and failed" in reply.text
    assert f"$ {SYNC}\n(exit 2)\n" in reply.text and reply.text.endswith(OFFLINE)
    assert t.resetups == [False] and t.runs == [], "an edit, not a run"


def test_the_session_counts_its_setups_run_again_with_no_output(root, seen):
    fake = Fake(resynced=[Ran(SYNC, 2, OFFLINE), Ran(SYNC, 0, "")])
    proxy = Proxy(
        said(("run", {"what": "suite"})), said(("run", {"what": "suite"})), said(("done", DONE))
    )
    assert run_session(root, proxy, fake)[1].how == "done"
    (ended,) = kinds(seen, EventKind.SESSION_ENDED)
    assert (ended.detail["resetups"], ended.detail["resetups_failed"]) == (2, 1)
    sent = telemetry.view(ended)
    assert (sent["resetups"], sent["resetups_failed"]) == (2, 1)


# --- `done` checks itself (the Sponsor's principle on crew#778) -----------------------------


def test_done_checks_itself_and_the_session_answers_what_it_finds(root, seen):
    """A refused `done` is a reply in the same session, never a new one (decision 5)."""
    answers = [
        [SimpleNamespace(rule="a.rule", says="First."), SimpleNamespace(rule="b", says="B.")]
    ]

    def check_done(said):
        return answers.pop(0) if answers else []

    proxy = Proxy(said(("done", DONE)), said(("done", DONE)))
    _, ending = run_session(root, proxy, check_done=check_done)
    assert ending.how == "done"
    refused = kinds(seen, EventKind.TOOL_FINISHED)[0].detail
    assert (refused["result"], refused["rule"], refused["rules"]) == (
        "refused",
        "a.rule",
        ["a.rule", "b"],
    )
    told = proxy.sent[1]["messages"][-1]["content"]
    assert told.startswith("`done` checked your branch, and the session goes on.")
    assert "1. First.\n\n2. B." in told


def test_a_check_of_done_that_cant_run_lets_it_through_on_the_record(root, seen):
    """The gate at `done` runs the same checks again, so `done` isn't held on them."""

    def check_done(said):
        raise OSError("git is gone")

    _, ending = run_session(root, Proxy(said(("done", DONE))), check_done=check_done)
    assert ending.how == "done"
    [failed] = [
        e for e in kinds(seen, EventKind.TOOL_FAILED) if e.detail.get("tool") == "check_done"
    ]
    assert "OSError: git is gone" in failed.detail["error"]


def test_a_session_refuses_a_done_naming_a_test_that_isnt_there(root, seen):
    """The real check, as `session()` wires it: mqucifer/sprint-metrics#662 named five."""
    invented = {**DONE, "criteria": [{"criterion": "f is 2", "test": "tests/test_app.py::test_g"}]}
    proxy = Proxy(said(("done", invented)), said(("done", DONE)))
    _, ending = run_session(root, proxy)
    assert ending.how == "done" and ending.said["criteria"] == DONE["criteria"]
    refused = kinds(seen, EventKind.TOOL_FINISHED)[0].detail
    assert refused["rule"] == "check.delivery.these_named_tests_dont_exist"
    told = proxy.sent[1]["messages"][-1]["content"]
    assert "No test by these names exists: `tests/test_app.py::test_g`." in told
    assert "write one and run it" in told and "`search` for `def test_`" in told


def merged(root):
    """`root` as a clone of its default branch, on a story's branch."""

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    who = ("-c", "user.email=t@t", "-c", "user.name=t")
    git("init", "-q", "-b", "main")
    git(*who, "add", "-A")
    git(*who, "commit", "-qm", "merged")
    git("update-ref", "refs/remotes/origin/HEAD", "HEAD")
    git("checkout", "-qb", "feat/1-f")


def test_a_session_refuses_a_done_that_doesnt_declare_a_changed_merged_test(root, seen):
    """The gate's check, asked first (crew#839): 11 of 61 gate rounds were this one field."""
    merged(root)
    (root / "tests" / "test_app.py").write_text(TEST.replace("== 1", "== 2"))
    declared = {**DONE, "changed_tests": [{"test": "tests/test_app.py::test_f", "why": "f is 2"}]}
    proxy = Proxy(said(("done", DONE)), said(("done", declared)))
    _, ending = run_session(root, proxy)
    assert ending.how == "done" and ending.said["changed_tests"] == declared["changed_tests"]
    refused = kinds(seen, EventKind.TOOL_FINISHED)[0].detail
    assert refused["rule"] == "check.gates.these_merged_tests_changed"
    assert refused["counts"] == {"check.gates.these_merged_tests_changed": 1}
    told = proxy.sent[1]["messages"][-1]["content"]
    assert "`tests/test_app.py::test_f` (changed)" in told
    assert "`changed_tests: [{test, why}]`" in told


def test_a_done_whose_changed_tests_are_one_object_is_refused_and_the_session_goes_on(root, seen):
    """mqucifer/sprint-metrics#820 sent one object, and reading it blocked the card (crew#926)."""
    merged(root)
    (root / "tests" / "test_app.py").write_text(TEST.replace("== 1", "== 2"))
    entry = {"test": "tests/test_app.py::test_f", "why": "f is 2"}
    proxy = Proxy(
        said(("done", {**DONE, "changed_tests": entry})),
        said(("done", {**DONE, "changed_tests": [entry]})),
    )
    _, ending = run_session(root, proxy)
    assert ending.how == "done" and ending.said["changed_tests"] == [entry]
    refused = kinds(seen, EventKind.TOOL_FINISHED)[0].detail
    assert (refused["result"], refused["rule"]) == ("refused", "session.arguments")
    told = proxy.sent[1]["messages"][-1]["content"]
    assert "`changed_tests` must be a list of {test, why}: you sent one object." in told
    assert not kinds(seen, EventKind.TOOL_FAILED)


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({"criteria": "t"}, "`criteria` must be a list of {criterion, test}: you sent a string."),
        ({"criteria": ["t"]}, "`criteria`'s entry 1 must be an object of {criterion, test}"),
        ({"changed_tests": [{"test": "t", "why": 3}]}, "`why` in `changed_tests`'s entry 1 must"),
        ({"docs": ["docs/a.md"]}, "`docs` must be a string: you sent a list."),
        ({"summary": None}, "`summary` must be a string: you sent null."),
    ],
)
def test_an_endings_form_is_checked_against_its_schema(args, says):
    with pytest.raises(Refusal, match=re.escape(says)):
        check_form("done", {**DONE, **args})


def test_blocked_names_one_of_its_kinds():
    with pytest.raises(Refusal, match="`kind` must be one of `file`, `fact`, `choice`: you sent"):
        check_form("blocked", {"missing": "x", "kind": "stop"})
    check_form("blocked", {"missing": "x", "kind": "fact"})
    check_form("done", {**DONE, "changed_tests": []})


def test_a_done_with_no_changed_tests_field_isnt_asked_for_them(root):
    """A role's Task whose scope has no tests can't declare any (crew#839)."""
    merged(root)
    (root / "tests" / "test_app.py").write_text(TEST.replace("== 1", "== 2"))
    assert conversation.own_checks(root, changed_tests=False)(DONE) == []
    assert conversation.own_checks(root)(DONE)
    done = next(s for s in conversation.SPECS if s["function"]["name"] == "done")
    without = {"function": {**done["function"], "parameters": {"properties": {}}}}
    assert conversation._takes_changed_tests(None)
    assert not conversation._takes_changed_tests([without])


# --- image_digest (crew#839) ----------------------------------------------------------------

PG = "sha256:" + "ab" * 32


@pytest.fixture
def registry(monkeypatch):
    """postgres:16 is PG; its tags are 15, 16 and 16-alpine; nothing else is there."""
    from crew_org.tools import base_images

    monkeypatch.setattr(base_images, "_READ", {})
    monkeypatch.setattr(
        base_images,
        "LOOKUP",
        lambda host, name, ref: PG if (name, ref) == ("library/postgres", "16") else None,
    )
    monkeypatch.setattr(base_images, "TAGS", lambda host, name: (["16-alpine", "15", "16"], False))


def test_image_digest_names_the_digest_held_now_and_how_to_pin_it(root, registry):
    reply = tools(root).call("image_digest", {"image": "postgres", "tag": "16"})
    assert reply.kind == "ok" and f"`postgres:16@{PG}`" in reply.text


def test_image_digest_says_when_the_registry_has_no_such_tag(root, registry):
    reply = tools(root).call("image_digest", {"image": "postgres", "tag": "99"})
    assert reply.empty and "has no `postgres:99`" in reply.text


def test_image_digest_lists_the_tags_starting_with_the_tag_given(root, registry):
    reply = tools(root).call("image_digest", {"image": "postgres", "tag": "16", "tags": True})
    assert reply.text.endswith(": 16, 16-alpine")


def test_image_digest_refuses_a_digest_or_an_option_as_the_image(root, registry):
    for image in (f"postgres@{PG}", "--help", "${DB}"):
        reply = tools(root).call("image_digest", {"image": image})
        assert reply.kind == "refused" and reply.rule == "session.image_digest"


def test_image_digest_asks_no_registry_about_a_name_the_oci_spec_doesnt_allow(
    root, registry, monkeypatch
):
    """The review of mqucifer/crew#877: checked before any request."""
    from crew_org.tools import base_images

    asked = []
    monkeypatch.setattr(base_images, "LOOKUP", lambda *a: asked.append(a) or PG)
    for image, tag in (("Postgres", "16"), ("postgres/../x", "16"), ("postgres", "a/b")):
        reply = tools(root).call("image_digest", {"image": image, "tag": tag})
        assert reply.kind == "refused" and "OCI distribution spec" in reply.text
    assert asked == []


def test_a_tasks_session_has_image_digest_too():
    from crew_org.flows import role_tasks

    for role in (role_tasks.DEVOPS, role_tasks.ARCHITECT):
        names = [s["function"]["name"] for s in role_tasks.done_specs(role)]
        assert "image_digest" in names


def test_the_session_records_each_tools_refused_calls(root, seen):
    """A refusal said again and again spent the UX review's proof 30 calls (crew#830)."""
    proxy = Counting(said(("view", {})), said(("view", {})), said(LOOK), said(("done", DONE)))
    s = conversation.session(root, "# Story\n\nf returns 2.", Fake(), CHECKS, send=proxy)
    assert s.run().how == "done"
    (ended,) = kinds(seen, EventKind.SESSION_ENDED)
    assert ended.detail["tools_refused"] == {"view": 2}


# --- deleting a file (crew#839) ---------------------------------------------------------------


def test_delete_file_removes_the_file_and_counts_as_an_edit(root):
    """mqucifer/sprint-metrics#769 emptied four doc pages its own test said were gone."""
    from crew_org.session.tools import EDITS, edited, target_of

    t = tools(root)
    reply = t.call("delete_file", {"path": "tests/test_app.py"})
    assert (reply.kind, reply.summary) == ("ok", "deleted tests/test_app.py")
    assert not (root / "tests" / "test_app.py").exists()
    assert "delete_file" in EDITS and edited("delete_file", reply) == ["tests/test_app.py"]
    assert t.edited == ["tests/test_app.py"] and t.edits_since_run == 1
    assert target_of({"path": "tests/test_app.py"}) == "tests/test_app.py"


def test_a_folder_a_deletion_empties_goes_too_as_git_rm_does(root):
    (root / "docs" / "guide" / "deep").mkdir(parents=True)
    (root / "docs" / "index.md").write_text("# Docs\n")
    (root / "docs" / "guide" / "deep" / "scrape.md").write_text("# Scrape\n")
    reply = tools(root).call("delete_file", {"path": "docs/guide/deep/scrape.md"})
    assert not (root / "docs" / "guide").exists(), "each folder left empty, up the tree"
    assert (root / "docs" / "index.md").exists(), "a folder still holding a file stays"
    assert "`docs/guide` was left empty" in reply.text


def test_a_deletion_at_the_root_never_removes_the_worktree(root):
    (root / "README.md").write_text("x\n")
    for path in ("README.md", "src/app.py", "tests/test_app.py"):
        tools(root).call("delete_file", {"path": path})
    assert root.is_dir()


def test_delete_file_refuses_what_write_file_refuses_and_what_isnt_a_file(root, outside):
    (root / "src" / "out").symlink_to(outside, target_is_directory=True)
    (root / "src" / "alias.py").symlink_to(root / "src" / "app.py")
    t = tools(root)
    for path, rule in [
        ("../secrets", "session.path"),
        ("/etc/passwd", "session.path"),
        (".git/config", "session.path"),
        ("src/out/secret.py", "session.path"),
        ("src/alias.py", "session.path"),
        ("src", "session.delete_file"),
        ("src/nope.py", "session.delete_file"),
    ]:
        reply = t.call("delete_file", {"path": path})
        assert (reply.kind, reply.rule) == ("refused", rule), path
    assert t.call("delete_file", {"path": "src/nope.py"}).empty, "a lookup for what isn't there"
    assert "is a folder" in t.call("delete_file", {"path": "src"}).text
    assert (outside / "secret.py").exists() and (root / "src" / "app.py").read_text() == APP
    assert t.edited == []


def test_the_developer_is_told_delete_file_is_for_a_file_that_goes(root):
    from crew_org.session.start import start
    from crew_org.session.tools import SPECS

    spec = next(s["function"] for s in SPECS if s["function"]["name"] == "delete_file")
    assert "rather than emptying it" in spec["description"]
    assert "`delete_file` removes a file" in start(root, "A story.", None)[0]
