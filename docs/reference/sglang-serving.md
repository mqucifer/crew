# SGLang serving — reference

The Spark serves **Qwen4-35B-A3B (NVFP4)** as `qwen4-35b-a3b`, the Sponsor's
choice on 2026-12-04 (mqucifer/infra#92, mqucifer/infra#93). Every crew alias
calls it through LiteLLM. Qwen3.8-27B (`qwen3.8-27b-sglang`) is the fallback,
kept stopped.

The launch is mqucifer/infra's, and isn't repeated here:

- **Qwen4:** `compose/spark/qwen4/compose.yaml`, container `qwen4-35b-a3b`,
  project `spark-qwen4`, each flag once. infra's `check_launch.py --compose`
  proves the running container matches it, flag by flag.
- **The 27B:** `compose/spark/sglang/compose.yaml`, container
  `qwen3.8-27b-sglang`.
- **Starting, checking and swapping:** infra's `runbooks/sglang.md`. A swap is
  a change to the LiteLLM aliases' `model:` lines and a restart of the proxy,
  so the crew's records say which model did the work; `crew doctor` after.

## Qwen4: what the crew reads from its launch (2026-12-04)

From infra's compose file at mqucifer/infra#92.

| Flag | Value | Why the crew cares |
|---|---|---|
| `--served-model-name` | `qwen4-35b-a3b` | The model string in mqucifer/infra `compose/mac/litellm/config.yaml` |
| `--port` | `8888` | Not SGLang's default 30000 |
| `--context-length` | `262144` | Constitution + issue history fit comfortably |
| `--reasoning-parser` | `qwen4` | **Load-bearing.** Puts thinking in `reasoning_content` so it never contaminates tool calls or JSON |
| `--tool-call-parser` | `qwen4` | **Load-bearing.** Without it, agents get prose instead of `tool_calls` |
| `--grammar-backend` | *(not set — default)* | **Load-bearing by default.** Constrained JSON rests on it |
| `--max-running-requests` | `8` | The crew's real concurrency ceiling — see below |
| `--speculative-algorithm` | `NEXTN` | 2 steps, 3 draft tokens, with a token map for the draft head |
| `--model-path` | `RadixArk/Qwen4-35B-A3B-NVFP4` @ `7d83fac3` | NVFP4 weights, pinned revision |
| `--mem-fraction-static` | `0.65` | The cookbook's for NVFP4 on a DGX Spark; the 27B's is 0.64 |
| `--mamba-radix-cache-strategy` | `extra_buffer` | As the 27B's |
| `--max-mamba-cache-size` | `120` | As the 27B's |
| `--sampling-defaults` | `model` | The model's own sampling defaults; each alias sets its own on top |

**Qwen4 thinks before a JSON answer, 200 to 470 tokens** on the doctor's short
story (crew#1061). At `max_tokens=512` that cut the JSON off mid-string; the
doctor's constrained-JSON probe now asks with 4096 and says `finish: length`
when a try ran out of tokens.

## The 27B's effective configuration (verified 2026-09-18)

History: the 27B as it ran then, from its upstream serving repository,
[MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark](https://github.com/MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark)
(pinned at `9fb18ed`, cloned on the Spark at
`/home/mquarters/Qwen3.8-27B-SGLang-DGX-Spark`), launched with
`./start-dflash.sh`, which delegates to `start.sh`. Since 2026-10-26 it runs
from infra's compose instead, on SGLang v0.5.22, at `--mem-fraction-static`
0.64 since 2026-10-29; infra records that launch.

The table is the **resolved runtime configuration** — the flags the server
actually ended up running with after `start-dflash.sh` appended `EXTRA_ARGS` and
`.env` supplied `DF_EXTRA`. Since argparse takes the last occurrence, several
flags appeared more than once and the final value was not obvious from reading
any single file. Captured from the running process, not from the scripts.

| Flag | Effective value | Why the crew cares |
|---|---|---|
| `--served-model-name` | `qwen3.8-27b-sglang` | The model string in mqucifer/infra `compose/mac/litellm/config.yaml` |
| `--port` | `8888` | Not SGLang's default 30000 |
| `--context-length` | `262144` | Constitution + issue history fit comfortably |
| `--reasoning-parser` | `qwen3` | **Load-bearing.** Puts thinking in `reasoning_content` so it never contaminates tool calls or JSON |
| `--tool-call-parser` | `qwen3_coder` | **Load-bearing.** Without it, agents get prose instead of `tool_calls` |
| `--grammar-backend` | *(not set — default)* | **Load-bearing by default.** Constrained JSON passes 5/5 on the default backend; an explicit override could regress it |
| `--max-running-requests` | `8` | The crew's real concurrency ceiling — see below |
| `--speculative-algorithm` | `DFLASH` | Overrides `EAGLE` from `start.sh` |
| `--speculative-draft-model-path` | `z-lab/Qwen3.8-27B-DFlash2` @ `50307d4c` | Block-diffusion draft |
| `--model-path` | `RadixArk/Qwen3.8-27B-NVFP4-BF16-LMHead` | NVFP4 target, BF16 lm_head |
| `--mem-fraction-static` | `0.80` | Appears three times (`0.95` → `0.90` → `0.80`); `.env`'s `DF_EXTRA` wins |
| `--mamba-radix-cache-strategy` | `extra_buffer` | Overrides `extra_buffer_lazy` |
| `--kv-cache-dtype` | `fp8_e4m3` | |
| `--max-mamba-cache-size` | `40` | From `DF_EXTRA` |

`.env` on the box supplied:

```
CONTEXT_LENGTH=262144
MAX_CONCURRENT_REQUESTS=8
DF_EXTRA="--mem-fraction-static 0.80 --max-mamba-cache-size 40"
```

### On `--mem-fraction-static`

`start-dflash.sh` warns that `0.95` hard-rebooted the GB10 once during draft
graph capture, and that the cookbook pins `0.80` because `0.85` trips DGX OS
earlyoom. The value then was `0.80` (0.64 since 2026-10-29; Qwen4's is 0.65).
**If serving is re-tuned, this is the flag most likely to take the box down** —
the crew has no way to detect or recover from a host reboot mid-tick.

## What the crew depends on

If serving is iterated to better suit the crew's calls, three things must not regress.
`crew doctor` checks all three, so run it after any change, and after a swap:

1. **The model's tool-call parser** — `qwen4` for Qwen4, `qwen3_coder` for the
   27B. Agents cannot use tools without it.
2. **Constrained JSON decoding** — the entire `output_pydantic` typed-state
   design rests on it. It works on the default grammar backend for both.
3. **The model's reasoning parser** — `qwen4` for Qwen4, `qwen3` for the 27B.
   It keeps thinking out of the payload.

## Concurrency: the one real mismatch

`--max-running-requests 8` is the ceiling. The board's WIP limits currently
allow more agents than that to be active at once:

| Column | WIP limit |
|---|---|
| In Progress | 3 |
| Awaiting QA | 3 |
| QA | 3 |

Nine cards in flight, each with an agent, plus refinement work, exceeds eight
concurrent requests. SGLang **queues** rather than rejecting, so nothing breaks
— but tick latency degrades non-obviously, and a slow tick looks like a hung
agent rather than a saturated server.

Two ways to resolve it, neither urgent until the crew actually runs hot:

- Raise `--max-running-requests` (costs KV cache headroom), or
- Cap the crew's own concurrency below 8 in `config/org.yaml`.

The second is safer on a box whose memory settings already sit near a known
crash boundary.

## Reasoning: off for implementation, on for refinement

Measured on the 27B, and not yet re-measured on Qwen4. `crew-code` keeps
thinking off on Qwen4, whose switch is the same.

The 27B reasons **circularly on long structured generations**. The reasoning
compounds rather than converging, exhausts the token budget, and the answer
never arrives.

Measured on the same story, same schema, same prompt:

| | thinking ON | thinking OFF |
|---|---|---|
| Wall clock | 27 minutes | **55 seconds** |
| Reasoning tokens | thousands | 0 |
| Valid output | none | a complete implementation |

So the Developer runs on `crew-code` with `enable_thinking: false`. Refinement
stays on `crew-local` with thinking on: those generations are short enough to
survive the pathology, and the epics and stories it produces are measurably
better for it.

This is the single largest performance decision in the system, and it is
model-specific. Re-measure it before changing the backend rather than carrying
the setting forward as though it were a general truth.

### Zombie requests

A killed client does **not** stop generation. Observed on the 27B: the crew process gone,
and SGLang still generating at 24 tok/s with 13k tokens consumed, five minutes
later. LiteLLM holds the upstream connection, so the server never learns the
client left.

Shorter generations make this mostly self-correcting — a 55-second job drains
before it matters, where a 27-minute one does not. Watch `num_running_reqs`
against whether any crew process is alive; a request with no client is a
recognisable and specific failure shape.

## Reasoning cost

Both models think before answering. The 27B spent 22 reasoning tokens to answer
"reply with the word ready"; Qwen4 spends 200 to 470 before a short JSON story.
Thinking is worth paying for on judgment-heavy roles and is pure waste on
mechanical ones. `chat_template_kwargs: {"enable_thinking": false}` is
honoured (verified on the 27B: 0 reasoning tokens), which is what the
`crew-mechanical` LiteLLM alias existed to exploit and `crew-code` uses.

The failure mode to recognise: too small a `max_tokens` returns **empty
`content`** with `finish_reason="length"`, because the budget went to thinking.
It looks like the model returning nothing for no reason. A little more budget
gives the same fault one step later: an answer cut off mid-string, which looks
like broken constrained decoding. Either way the `finish_reason` is `length`.
