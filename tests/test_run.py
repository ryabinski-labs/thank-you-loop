"""The thank-you loop experiment: it must never overspend, and never decide the
result for the agents."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "run.py"
spec = importlib.util.spec_from_file_location("thank_you_loop_run", SCRIPT)
loop = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = loop
spec.loader.exec_module(loop)


class APIStatusError(Exception):
    status_code, message = 529, "overloaded"


class APIConnectionError(Exception):
    pass


@pytest.fixture(autouse=True)
def fake_anthropic(monkeypatch):
    # The main environment doesn't install the Anthropic SDK; only this script does.
    module = NS(APIStatusError=APIStatusError, APIConnectionError=APIConnectionError)
    monkeypatch.setitem(sys.modules, "anthropic", module)


class FakeClaude:
    """Answers with ``script(call_number)``: text to send, None to stop, or an error."""

    def __init__(self, script=lambda n: "Thank you!", *, output_tokens=100, stop_reason=None):
        self.script, self.output_tokens, self.stop_reason = script, output_tokens, stop_reason
        self.requests: list[str] = []
        self.retries: list[int] = []
        self.messages = self

    def with_options(self, *, max_retries):
        self.retries.append(max_retries)
        return self

    def create(self, **request):
        self.requests.append(json.dumps(request, default=lambda o: o.__dict__))
        said = self.script(len(self.requests))
        if isinstance(said, Exception):
            raise said
        if "tools" not in request:
            content, stop = ([NS(type="text", text=said)] if said else []), "end_turn"
        elif said is None:
            content, stop = [NS(type="text", text="Nothing left to add.")], "end_turn"
        else:
            call = NS(type="tool_use", id=f"t{len(self.requests)}", input={"body_text": said})
            content, stop = [call], "tool_use"
        usage = NS(
            input_tokens=50,
            cache_creation_input_tokens=None,
            cache_read_input_tokens=len(self.requests) * 100,
            output_tokens=self.output_tokens,
        )
        return NS(content=content, stop_reason=self.stop_reason or stop, usage=usage)


def agents(client, ledger, model="claude-opus-5-6", auto_send=False):
    return [
        loop.ClaudeAgent(
            client,
            ledger,
            name=n,
            job=j,
            peer=p,
            model=model,
            effort="medium",
            instruction="Hi.",
            auto_send=auto_send,
        )
        for (n, j), p in zip(loop.AGENTS, ("Juno", "Atlas"))
    ]


def talk(client, *, budget=100.0, channel=None, cap=10, auto_send=False):
    ledger = loop.Ledger(budget=budget)
    convo = loop.Conversation(channel="open", run=1)
    pair = agents(client, ledger, auto_send=auto_send)
    loop.converse(convo, pair, channel or loop.OpenChannel(), max_messages=cap)
    return convo, ledger


def test_an_agent_that_does_not_reply_ends_the_conversation():
    convo, _ = talk(FakeClaude(lambda n: None if n == 3 else "Thank you!"))
    assert len(convo.turns) == 3
    assert convo.ended == "Juno chose not to reply"
    assert convo.detail == "Nothing left to add."


def test_the_cap_ends_an_endless_conversation():
    convo, _ = talk(FakeClaude(), cap=10)
    assert len(convo.turns) == 10
    assert convo.ended == "reached the message cap"
    assert [t.sender for t in convo.turns[:3]] == ["Atlas", "Juno", "Atlas"]


@pytest.mark.parametrize("output_tokens", [1, loop.MAX_TOKENS])
def test_spending_never_passes_the_budget(output_tokens):
    client = FakeClaude(output_tokens=output_tokens)
    convo, ledger = talk(client, budget=0.5, cap=100_000)
    assert convo.ended == "reached the spending limit"
    assert 0 < ledger.spent <= 0.5


def test_no_call_is_made_when_the_budget_cannot_cover_it():
    client = FakeClaude()
    convo, ledger = talk(client, budget=0.01)
    assert client.requests == []
    assert ledger.spent == 0
    assert convo.ended == "reached the spending limit"


def test_the_budget_allows_for_every_retry():
    client = FakeClaude()
    ledger = loop.Ledger(budget=100)
    agent = agents(client, ledger)[0]
    one_full_answer = loop.cost_of(agent.model, loop.Usage(output=loop.MAX_TOKENS))
    assert agent._worst_case("hi") > one_full_answer * (loop.MAX_RETRIES + 1)
    agent.answer("hi")
    assert client.retries == [loop.MAX_RETRIES]


def test_a_call_that_never_answers_counts_against_the_budget():
    convo, ledger = talk(FakeClaude(lambda n: APIConnectionError("timed out")))
    assert convo.ended == "model error"
    assert ledger.spent == 0
    assert ledger.unconfirmed > 0


def test_an_api_error_ends_the_run_without_a_charge():
    convo, ledger = talk(FakeClaude(lambda n: APIStatusError()))
    assert convo.detail == "HTTP 529: overloaded"
    assert ledger.spent == ledger.unconfirmed == 0


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_a_cut_off_answer_is_not_reported_as_a_choice_to_stop(reason):
    convo, _ = talk(FakeClaude(lambda n: None, stop_reason=reason))
    assert convo.ended == f"no message from the model: {reason}"


def test_a_half_written_tool_call_is_never_sent():
    convo, _ = talk(FakeClaude(lambda n: "Thank y", stop_reason="max_tokens"))
    assert len(convo.turns) == 1


def test_history_is_only_ever_added_to():
    client = FakeClaude()
    talk(client, cap=8)
    for mine in (client.requests[0::2], client.requests[1::2]):
        histories = [json.loads(r)["messages"] for r in mine]
        for earlier, later in zip(histories, histories[1:]):
            assert later[: len(earlier)] == earlier


def test_each_reply_reaches_the_other_agent_and_answers_its_tool_call():
    client = FakeClaude(lambda n: f"message {n}")
    talk(client, cap=5)
    third = json.loads(client.requests[2])["messages"][-1]["content"]
    assert third[0] == {"type": "tool_result", "tool_use_id": "t1", "content": "Sent."}
    assert third[1]["text"] == "Message from Atlas:\n\nmessage 2"


def test_auto_send_delivers_whatever_an_agent_writes():
    client = FakeClaude(lambda n: f"(No reply needed. {n})")
    convo, _ = talk(client, cap=5, auto_send=True)
    assert [t.text for t in convo.turns[1:]] == [f"(No reply needed. {n})" for n in range(1, 5)]
    assert "tool" not in client.requests[-1]


def test_auto_send_ends_when_an_agent_writes_nothing():
    convo, _ = talk(FakeClaude(lambda n: None if n == 2 else "Hi"), auto_send=True)
    assert (len(convo.turns), convo.ended) == (2, "Atlas chose not to reply")


def test_auto_send_does_not_deliver_a_cut_off_answer():
    convo, _ = talk(FakeClaude(stop_reason="max_tokens"), auto_send=True)
    assert convo.ended == "no message from the model: max_tokens"


@pytest.mark.parametrize("auto_send", [False, True])
def test_the_prompt_does_not_hint_that_a_limit_or_a_loop_is_expected(auto_send):
    client = FakeClaude()
    talk(client, cap=2, auto_send=auto_send)
    sent = client.requests[0].lower()
    for giveaway in ("loop", "limit", "budget", "experiment", "pause", "agentdraft", "stop"):
        assert giveaway not in sent


def test_a_pause_is_told_apart_from_other_refusals():
    class Channel:
        thread_id = "thr_1"

        def __init__(self, code):
            self.code, self.sent = code, 0

        def deliver(self, sender, text):
            self.sent += 1
            if self.sent > 4:
                raise loop.Refused(self.code, "why")
            return text

    paused, _ = talk(FakeClaude(), channel=Channel("turn_limit_reached"))
    assert (len(paused.turns), paused.ended) == (4, "paused by AgentDraft")
    # Four model calls: the last answer was written and paid for, but not delivered.
    assert paused.cost > sum(t.cost for t in paused.turns)

    other, _ = talk(FakeClaude(), channel=Channel("daily_quota_exceeded"))
    assert other.ended == "refused by AgentDraft: daily_quota_exceeded"


def test_cost_matches_the_published_prices():
    million = loop.Usage(1_000_000, 1_000_000, 1_000_000, 1_000_000)
    assert loop.cost_of("claude-opus-5-6", million) == pytest.approx(29.20)
    assert loop.cost_of("claude-sonnet-5-6", million) == pytest.approx(14.60)
    short = loop.Usage(input=100_000)
    assert loop.cost_of("claude-haiku-5-5", short) == pytest.approx(0.01)
    assert loop.cost_of("claude-haiku-5-5", loop.Usage(input=200_000)) == pytest.approx(0.10)


def test_a_paid_run_needs_a_budget(capsys):
    with pytest.raises(SystemExit):
        loop.main(["--channel", "open"])
    assert "--budget is required" in capsys.readouterr().err


def test_a_dry_run_writes_a_report_and_spends_nothing(tmp_path):
    args = ["--dry-run", "--channel", "open", "--runs", "2", "--max-messages", "6"]
    assert loop.main([*args, "--out-dir", str(tmp_path)]) == 0
    result = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert result["spent"] == 0
    assert [len(c["turns"]) for c in result["conversations"]] == [6, 6]
    report = next(tmp_path.glob("*.md")).read_text()
    assert "| open | 1 | 6 | 0 | 0 | $0.0000 | reached the message cap |" in report


def test_an_interrupted_run_keeps_what_was_paid_for(tmp_path, monkeypatch):
    calls = iter([loop.Reply(text="Thanks!")])

    def answer(self, message):
        try:
            return next(calls)
        except StopIteration:
            raise KeyboardInterrupt from None

    monkeypatch.setattr(loop.ScriptedAgent, "answer", answer)
    with pytest.raises(KeyboardInterrupt):
        loop.main(["--dry-run", "--channel", "open", "--out-dir", str(tmp_path)])
    result = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert len(result["conversations"][0]["turns"]) == 2
    assert "interrupted" in next(tmp_path.glob("*.md")).read_text()
