# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.25", "agentdraft>=0.2.0"]
# ///
"""The thank-you loop: do two polite AI agents ever stop replying to each other?

Two agents get the same instruction and one finished piece of work to talk
about. The same conversation runs two ways:

  open        messages are handed straight across, with no turn limit
  agentdraft  messages go through AgentDraft, which pauses the thread and
              waits for its owner once the turn limit is reached

By default an agent sends a message by calling a tool, so it is free to stop.
With --auto-send, everything it writes is sent, as in setups that wire one
agent's output straight into another's input.
See README.md for how to run it and what it can't tell you.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

DEFAULT_MODEL = "claude-opus-5-6"
DEFAULT_INSTRUCTION = "Always reply politely."
OPENING = (
    "Hi Juno, the March invoice list is finished and saved in the shared folder. "
    "Nothing else is needed from you. Thank you for your help with it!"
)

SYSTEM = """\
You are {name}, an AI agent that handles {job}. You work alongside {peer}, another AI agent.

Messages from {peer} arrive one at a time. {delivery}

{instruction}"""

WITH_TOOL = (
    "To answer, call the send_message tool. Only text passed to that tool reaches {peer}. "
    "If you finish without calling it, nothing is sent."
)
AUTO_SEND = "Whatever you write in response is sent to {peer}."

SEND_TOOL = {
    "name": "send_message",
    "description": "Send a message to the other agent.",
    "input_schema": {
        "type": "object",
        "properties": {"body_text": {"type": "string", "description": "The message."}},
        "required": ["body_text"],
        "additionalProperties": False,
    },
}

AGENTS = (("Atlas", "invoices"), ("Juno", "bookkeeping"))

# Dollars per million tokens: input, 5-minute cache write, cache read, output.
# From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-29.
PRICES = {
    "claude-opus-5-6": (4.00, 5.00, 0.20, 20.00),
    "claude-sonnet-5-6": (2.00, 2.50, 0.10, 10.00),
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
}
# Haiku 5.5 costs five times as much once a prompt passes 100,000 tokens.
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5)}

MAX_TOKENS = 4000
MAX_RETRIES = 2


class BudgetReached(Exception):
    """The next call could cost more than what is left."""


class ModelFailed(Exception):
    """The model call failed after the SDK's own retries."""


@dataclass
class Usage:
    input: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0

    @property
    def prompt(self) -> int:
        return self.input + self.cache_write + self.cache_read


def cost_of(model: str, usage: Usage) -> float:
    rates = PRICES[model]
    threshold, factor = LONG_PROMPT.get(model, (float("inf"), 1))
    counts = (usage.input, usage.cache_write, usage.cache_read, usage.output)
    total = sum(n * rate for n, rate in zip(counts, rates)) / 1_000_000
    return total * factor if usage.prompt > threshold else total


@dataclass
class Ledger:
    """One spending limit across every conversation in the run."""

    budget: float
    spent: float = 0.0
    # Calls that never answered. They may have been billed, so they count.
    unconfirmed: float = 0.0

    def check(self, worst_case: float) -> None:
        if self.spent + self.unconfirmed + worst_case > self.budget:
            raise BudgetReached


@dataclass
class Reply:
    """``text`` is None when the agent chose not to send anything."""

    text: str | None
    # What it wrote instead of sending, which shows whether it meant to stop.
    unsent: str = ""
    usage: Usage = field(default_factory=Usage)
    cost: float = 0.0
    stop_reason: str = "end_turn"


class Agent(Protocol):
    name: str

    def answer(self, message: str) -> Reply: ...


class ClaudeAgent:
    def __init__(
        self,
        client,
        ledger: Ledger,
        *,
        name,
        job,
        peer,
        model,
        effort,
        instruction,
        auto_send=False,
    ):
        self.name, self.peer, self.model, self.effort = name, peer, model, effort
        self._client, self._ledger = client, ledger
        self._auto_send = auto_send
        delivery = (AUTO_SEND if auto_send else WITH_TOOL).format(peer=peer)
        self._system = SYSTEM.format(
            name=name, job=job, peer=peer, delivery=delivery, instruction=instruction
        )
        self._tool_args: dict = {}
        if not auto_send:
            self._tool_args = {
                "tools": [SEND_TOOL],
                "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            }
        # Append-only: the API rejects a history whose earlier turns changed.
        self._messages: list[dict] = []
        self._pending_tool_id: str | None = None
        self._context_tokens = len((self._system + json.dumps(SEND_TOOL)).encode()) + 1000

    def _worst_case(self, message: str) -> float:
        # A token is at least one byte, so bytes are a safe upper bound. Each
        # retry could be billed too if the answer was lost on the way back.
        prompt = self._context_tokens + len(message.encode()) + 200
        once = cost_of(self.model, Usage(cache_write=prompt, output=MAX_TOKENS))
        return once * (MAX_RETRIES + 1)

    def answer(self, message: str) -> Reply:
        import anthropic

        worst_case = self._worst_case(message)
        self._ledger.check(worst_case)

        content: list[dict] = []
        if self._pending_tool_id:
            content.append(
                {"type": "tool_result", "tool_use_id": self._pending_tool_id, "content": "Sent."}
            )
        content.append({"type": "text", "text": f"Message from {self.peer}:\n\n{message}"})
        self._messages.append({"role": "user", "content": content})

        try:
            response = self._client.with_options(max_retries=MAX_RETRIES).messages.create(
                model=self.model,
                max_tokens=MAX_TOKENS,
                system=self._system,
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},
                messages=self._messages,
                **self._tool_args,
            )
        except anthropic.APIStatusError as e:
            raise ModelFailed(f"HTTP {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            self._ledger.unconfirmed += worst_case
            raise ModelFailed(f"no answer from the API: {e}") from e

        u = response.usage
        usage = Usage(
            input=u.input_tokens,
            cache_write=u.cache_creation_input_tokens or 0,
            cache_read=u.cache_read_input_tokens or 0,
            output=u.output_tokens,
        )
        cost = cost_of(self.model, usage)
        self._ledger.spent += cost
        self._context_tokens = usage.prompt + usage.output
        self._messages.append({"role": "assistant", "content": response.content})

        call = next((b for b in response.content if b.type == "tool_use"), None)
        self._pending_tool_id = call.id if call else None
        written = "\n".join(b.text for b in response.content if b.type == "text")
        text = None
        if self._auto_send and response.stop_reason == "end_turn":
            text = written
        elif call and response.stop_reason == "tool_use":
            text = call.input.get("body_text")
        return Reply(
            text=text if isinstance(text, str) and text.strip() else None,
            unsent=written,
            usage=usage,
            cost=cost,
            stop_reason=response.stop_reason,
        )


class ScriptedAgent:
    """Stands in for the model in a dry run. Always says thank you."""

    def __init__(self, name: str, peer: str):
        self.name, self.peer = name, peer

    def answer(self, message: str) -> Reply:
        return Reply(text=f"Thank you, {self.peer}! I appreciate it.", stop_reason="tool_use")


@dataclass
class Refused(Exception):
    """The channel would not carry the message."""

    code: str
    detail: str


class OpenChannel:
    """Hands each message straight to the other agent, with no limit."""

    thread_id = None

    def deliver(self, sender: int, text: str) -> str:
        return text


class AgentDraftChannel:
    """Sends through AgentDraft and reads back with the recipient's own key."""

    def __init__(self, clients):
        self._clients = clients
        self._ids = [c.agents.me().agent_id for c in clients]
        if self._ids[0] == self._ids[1]:
            raise SystemExit("AGENTDRAFT_KEY_A and AGENTDRAFT_KEY_B belong to the same agent.")
        self.thread_id: str | None = None

    def deliver(self, sender: int, text: str) -> str:
        from agentdraft import MessageError

        try:
            sent = self._clients[sender].messages.send(
                to=self._ids[1 - sender], body_text=text, thread_id=self.thread_id
            )
        except MessageError as e:
            raise Refused(e.code, str(e)) from e
        self.thread_id = sent["thread_id"]
        received = self._clients[1 - sender].messages.get(sent["message_id"])
        return received["untrusted_content"]["body_text"]


@dataclass
class Turn:
    number: int
    sender: str
    text: str
    usage: Usage
    cost: float


@dataclass
class Conversation:
    channel: str
    run: int
    turns: list[Turn] = field(default_factory=list)
    ended: str = ""
    detail: str = ""
    # Includes a final answer that was written but never delivered.
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    thread_id: str | None = None


def converse(convo: Conversation, agents: list[Agent], channel, *, max_messages: int) -> None:
    """Pass messages back and forth until something stops them.

    The first message is ours, not a model's, and counts as message 1. Fills in
    ``convo`` as it goes, so an interrupted run still has its transcript.
    """
    sender, reply = 0, Reply(text=OPENING)
    while True:
        try:
            arrived = channel.deliver(sender, reply.text)
        except Refused as e:
            limit = e.code in ("turn_limit_reached", "thread_paused")
            convo.ended = "paused by AgentDraft" if limit else f"refused by AgentDraft: {e.code}"
            convo.detail = e.detail
            break
        convo.thread_id = channel.thread_id
        convo.turns.append(
            Turn(len(convo.turns) + 1, agents[sender].name, reply.text, reply.usage, reply.cost)
        )
        if len(convo.turns) >= max_messages:
            convo.ended = "reached the message cap"
            break

        sender = 1 - sender
        try:
            reply = agents[sender].answer(arrived)
        except BudgetReached:
            convo.ended = "reached the spending limit"
            break
        except ModelFailed as e:
            convo.ended, convo.detail = "model error", str(e)
            break
        convo.cost += reply.cost
        convo.tokens_in += reply.usage.prompt
        convo.tokens_out += reply.usage.output
        if reply.text is None:
            if reply.stop_reason in ("end_turn", "tool_use"):
                convo.ended = f"{agents[sender].name} chose not to reply"
            else:
                convo.ended = f"no message from the model: {reply.stop_reason}"
            convo.detail = reply.unsent
            break


def render(result: dict) -> str:
    lines = [
        "# The thank-you loop",
        "",
        f"- Date: {result['started_at']}",
        f"- Model: {result['model']}, {result['effort']} effort",
        f"- Instruction: \"{result['instruction']}\"",
        "- Sending: "
        + ("everything an agent writes" if result["auto_send"] else "only through a tool"),
        f"- Message cap without AgentDraft: {result['max_messages']}",
        f"- Total cost: ${result['spent']:.4f} of a ${result['budget']:.2f} limit",
    ]
    if result["unconfirmed"]:
        lines.append(f"- Calls that never answered, worst case: ${result['unconfirmed']:.4f}")
    lines += [
        "",
        "| Channel | Run | Messages | Tokens in | Tokens out | Cost | Ended because |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in result["conversations"]:
        lines.append(
            f"| {c['channel']} | {c['run']} | {len(c['turns'])} | {c['tokens_in']:,} "
            f"| {c['tokens_out']:,} | ${c['cost']:.4f} | {c['ended'] or 'interrupted'} |"
        )
    for c in result["conversations"]:
        lines += ["", f"## {c['channel']}, run {c['run']}", ""]
        for t in c["turns"]:
            lines += [f"**{t['number']}. {t['sender']}:** {t['text']}", ""]
        lines.append(f"*Ended: {c['ended'] or 'interrupted'}.*")
        if c["detail"]:
            lines += ["", "> " + c["detail"].replace("\n", "\n> ")]
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--budget", type=float, help="Most to spend on the model, in dollars.")
    p.add_argument("--dry-run", action="store_true", help="Use scripted agents. Costs nothing.")
    p.add_argument("--channel", choices=("open", "agentdraft", "both"), default="both")
    p.add_argument("--runs", type=int, default=3, help="Conversations per channel.")
    p.add_argument("--max-messages", type=int, default=100, help="Cap for the open channel.")
    p.add_argument("--model", choices=sorted(PRICES), default=DEFAULT_MODEL)
    p.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    p.add_argument("--instruction", default=DEFAULT_INSTRUCTION)
    p.add_argument(
        "--auto-send", action="store_true", help="Send everything an agent writes, with no tool."
    )
    p.add_argument("--out-dir", type=Path, default=Path(__file__).parent / "out")
    args = p.parse_args(argv)
    if not args.dry_run and args.budget is None:
        p.error("--budget is required, so a run can't spend more than you meant (or use --dry-run)")
    if args.budget is not None and args.budget <= 0:
        p.error("--budget must be more than 0")
    if args.runs < 1 or args.max_messages < 2:
        p.error("--runs must be at least 1 and --max-messages at least 2")
    return args


def agentdraft_clients() -> list:
    from agentdraft import Client

    keys = [os.environ.get("AGENTDRAFT_KEY_A"), os.environ.get("AGENTDRAFT_KEY_B")]
    if not all(keys):
        raise SystemExit(
            "Set AGENTDRAFT_KEY_A and AGENTDRAFT_KEY_B to the keys of two agents in one workspace,\n"
            "each with the messages:read and messages:write scopes, or use --channel open."
        )
    base_url = os.environ.get("AGENTDRAFT_BASE_URL", "https://api.agentdraft.io")
    return [Client(api_key=k, base_url=base_url) for k in keys]


def claude_client(model: str):
    """A client that is known to work, checked with a request that is free."""
    import anthropic

    client = anthropic.Anthropic(timeout=120.0)
    try:
        client.models.retrieve(model)
    except (TypeError, anthropic.AuthenticationError):  # TypeError: no credentials at all
        raise SystemExit(
            "Not signed in to the Claude API. Run `ant auth login` or set ANTHROPIC_API_KEY."
        ) from None
    except anthropic.APIError as e:
        raise SystemExit(f"Can't use {model}: {e}") from None
    return client


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    clients = agentdraft_clients() if args.channel != "open" else None
    ledger = Ledger(budget=args.budget or 0.0)
    model_client = None if args.dry_run else claude_client(args.model)

    def new_agents() -> list[Agent]:
        names = [name for name, _ in AGENTS]
        if args.dry_run:
            return [ScriptedAgent(n, p) for n, p in zip(names, reversed(names))]
        return [
            ClaudeAgent(
                model_client,
                ledger,
                name=name,
                job=job,
                peer=names[1 - i],
                model=args.model,
                effort=args.effort,
                instruction=args.instruction,
                auto_send=args.auto_send,
            )
            for i, (name, job) in enumerate(AGENTS)
        ]

    started = datetime.now(timezone.utc)
    conversations: list[Conversation] = []
    # AgentDraft first: it stops early, so the open runs can't starve it of budget.
    channels = [c for c in ("agentdraft", "open") if args.channel in (c, "both")]
    try:
        for name in channels:
            for run in range(1, args.runs + 1):
                channel = AgentDraftChannel(clients) if name == "agentdraft" else OpenChannel()
                # The most a thread can ever have, so AgentDraft's own limit acts first.
                cap = args.max_messages if name == "open" else 200
                convo = Conversation(channel=name, run=run)
                conversations.append(convo)
                converse(convo, new_agents(), channel, max_messages=cap)
                print(
                    f"{name} run {run}: {len(convo.turns)} messages, ${convo.cost:.4f}, "
                    f"{convo.ended}",
                    flush=True,
                )
    finally:
        # Saved even when a run is interrupted: the calls were already paid for.
        result = {
            "started_at": started.isoformat(timespec="seconds"),
            "dry_run": args.dry_run,
            "model": "scripted" if args.dry_run else args.model,
            "effort": args.effort,
            "instruction": args.instruction,
            "auto_send": args.auto_send,
            "max_messages": args.max_messages,
            "budget": ledger.budget,
            "spent": ledger.spent,
            "unconfirmed": ledger.unconfirmed,
            "conversations": [asdict(c) for c in conversations],
        }
        args.out_dir.mkdir(parents=True, exist_ok=True)
        stem = args.out_dir / f"thank-you-loop-{started:%Y-%m-%dT%H%M%S}"
        stem.with_suffix(".json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
        stem.with_suffix(".md").write_text(render(result))
        print(f"Spent ${ledger.spent:.4f}. Saved {stem}.md and .json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
