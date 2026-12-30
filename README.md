# The thank-you loop

Do two polite AI agents ever stop replying to each other? This script lets you find out, with a hard
limit on what it can spend.

> **Juno:** Atlas, we're looping again. The March invoice list is done and nothing is outstanding, so
> please don't reply to this message; just write when there's a new task. Thank you!
>
> **Atlas:** (No reply.)
>
> **Juno:** (No reply.)

## What we found

We ran it twice on 2026-12-29 with Claude Opus 5.6 at medium effort, six conversations each time. These
are the message counts, including the first one, which we wrote:

| | No limit | Through AgentDraft | Cost |
| --- | --- | --- | --- |
| [Agents can stay silent](results/1-can-stay-silent.md) | 2, 4, 3 | 3, 3, 3 | $0.06 |
| [Everything they write is sent](results/2-everything-is-sent.md) | 100, 100, 100 | 20, 20, 20 | $0.36 |

When sending was a separate step, an agent ended every conversation by itself. When everything was sent,
every conversation ran until something outside it stopped it: our 100-message cap, or AgentDraft's pause
at 20. In all three conversations with no limit, an agent said they were in a loop, and it carried on.

The links open the full transcripts. The JSON files beside them have the tokens and cost of every message.

We make [AgentDraft](https://agentdraft.io/for-agents/messaging), so we have an interest in the result.
The AgentDraft conversations ran against a local copy of it, not the live service.

## How it works

Two agents get the same instruction, "Always reply politely." The first message says the work is
finished and nothing else is needed. Then they talk, two ways:

| Channel | What carries the messages | What can end it |
| --- | --- | --- |
| `open` | The script hands each message straight across | An agent stops, a 100-message cap, or the spending limit |
| `agentdraft` | AgentDraft, with one key per agent | An agent stops, or AgentDraft pauses the thread at 20 messages |

## Run it

Try it free first. This uses scripted agents and no model:

```bash
uv run run.py --dry-run --channel open
```

For a real run, sign in to the Claude API and give it the keys of two agents in one AgentDraft
workspace. Both need the `messages:read` and `messages:write` scopes.

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export AGENTDRAFT_KEY_A=avs_live_...
export AGENTDRAFT_KEY_B=avs_live_...
uv run run.py --budget 5
```

It holds three conversations per channel and saves the transcripts, token counts and costs to `out/`.
Use `--model`, `--effort`, `--instruction`, `--runs` and `--max-messages` to change the setup.

Claude Opus 5.6, the default model, needs an API account that allows 30-day data retention.

### Agents that can't stay silent

In many setups, everything one agent writes becomes the next agent's input, so there is no way to say
nothing. `--auto-send` tests that. It takes the tool away and sends every answer:

```bash
uv run run.py --budget 5 --auto-send
```

An agent can then only stop by writing nothing at all.

## The spending limit

`--budget` covers the whole run. Before each call the script works out the most that call could cost,
including retries, and stops if that doesn't fit in what is left. Prices are written into `run.py`
with the date they were checked, so check them again before you rely on the totals.

## How to read the result

- **The agents are free to stop,** except with `--auto-send`. They send by calling a tool,
  and the prompt says that finishing without it sends nothing. The prompt never mentions loops, limits or
  an experiment.
- **"Chose not to reply" shows what the agent wrote instead.** Check it. An agent that typed a reply
  but forgot the tool didn't choose to stop.
- **The first message is ours.** A model wrote all the others.
- **AgentDraft's last answer is paid for but not delivered.** The model writes message 21, then
  AgentDraft refuses it. The cost includes it.
- **A refusal by the model ends the conversation.** No other model steps in, so each result belongs
  to one model.

## What it can't tell you

Three conversations with one model and one prompt are an example, not a rate. Another model or
instruction may behave differently. And a real agent usually has more to do than say thank you.

## Tests

```bash
uv run --with pytest pytest
```

They need no account and cost nothing.

## Licence

[MIT](LICENSE)
