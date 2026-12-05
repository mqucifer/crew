# Inference setup

Primary backend is the DGX Spark serving **Qwen4-35B-A3B (NVFP4) under SGLang**,
as `qwen4-35b-a3b`, fronted by a LiteLLM proxy, and every model call goes
through it. Every crew alias calls Qwen4. Qwen3.8-27B (`qwen3.8-27b-sglang`),
the Spark's model until 2026-12-04, is the fallback, kept stopped
(mqucifer/infra#92). There is deliberately **no `ANTHROPIC_API_KEY`** anywhere
in this project, so nothing can incur metered API charges.

The serving stack lives in mqucifer/infra: the launch in
`compose/spark/qwen4/compose.yaml`, and how to start it, check it and swap to
the 27B in `runbooks/sglang.md`. See
[`reference/sglang-serving.md`](reference/sglang-serving.md) for the flags the
crew depends on.

## Serving now (2026-12-04)

| | |
|---|---|
| Model | Qwen4-35B-A3B, NVFP4 (`RadixArk/Qwen4-35B-A3B-NVFP4`, pinned revision) |
| Served name | `qwen4-35b-a3b`, container `qwen4-35b-a3b` on the Spark, port 8888 |
| Launch | infra's `compose/spark/qwen4/compose.yaml`, compose project `spark-qwen4`; the Sponsor starts it |
| Context | 262,144 tokens |
| Parsers | `--reasoning-parser qwen4`, `--tool-call-parser qwen4` |
| Constrained JSON | SGLang's default grammar backend |
| Reasoning | on by default; `chat_template_kwargs: {"enable_thinking": false}` disables it (`crew-code`) |
| Fallback | Qwen3.8-27B, `qwen3.8-27b-sglang`, stopped; swapping is in infra's `runbooks/sglang.md` |

## The 27B's verified configuration (2026-09-18)

History: the 27B as it served then. It runs from infra's
`compose/spark/sglang/compose.yaml` now, when it serves at all.

| | |
|---|---|
| Endpoint | `http://gx10-3703.local:8888/v1` — **not** SGLang's default 30000 |
| Launcher | `./start-dflash.sh` on `sparky` (DFlash2 speculative decoding) |
| Served name | `qwen3.8-27b-sglang` |
| Context | 262,144 tokens |
| Tool calling | working — emits well-formed `tool_calls` |
| Constrained JSON | working — 5/5 schema-valid |
| Reasoning | on by default; `chat_template_kwargs: {"enable_thinking": false}` disables it |

### Both models reason first, and it changes how you budget tokens

Reasoning is emitted into a **separate `reasoning_content` field**, which is why
tool calling and constrained JSON both work — SGLang's reasoning parser is
correctly configured and thinking never contaminates the payload.

But the token budget is shared. On the 27B, at `max_tokens=16` a trivial prompt
returned **empty `content`** with `finish_reason="length"`: all sixteen tokens
went to thinking. The answer never arrived.

This is the failure mode to recognise, because it does not look like what it
is — it looks like the model returning nothing for no reason. Give every agent
headroom above its thinking; `crew doctor` now fails rather than passes on empty
content, so the gate catches it.

A cut-off answer is the same fault one step later. Qwen4 thinks for 200 to 470
tokens before a short JSON answer, so the doctor's constrained-JSON probe, at
`max_tokens=512`, cut the JSON off mid-string and reported "only 2/5
schema-valid — Unterminated string", which read as a grammar fault. At 4096 the
same request was valid 3/3, 435 to 697 tokens in all (crew#1061). The probe now
asks with 4096 and says `finish: length` when the budget, not the grammar,
failed a try.

On the 27B, thinking cost 22 tokens to answer "reply with the word ready". It is
worth paying on judgment-heavy roles (Architect, Reviewer, story splitting) and
pure waste on mechanical ones (routing, labelling) — hence the `crew-mechanical`
alias.

## 1. The launch is infra's

The crew doesn't launch the model. The launch is
`compose/spark/qwen4/compose.yaml` in mqucifer/infra, and its
`runbooks/sglang.md` says how the Sponsor starts it ("Starting it"), how to
tell it has loaded, and how to swap to the 27B and back ("Qwen4 and the 27B:
swapping"). A swap is a change to the LiteLLM aliases' `model:` lines and a
restart of the proxy, not a restart of SGLang alone, so the crew's records say
which model did the work. Run `crew doctor` after either.

These settings decide whether this whole architecture works. Each fails
*silently* when wrong — agents just start behaving erratically:

| Flag | Qwen4 | Why it matters |
|---|---|---|
| `--tool-call-parser` | `qwen4` | Without it the model replies in prose instead of emitting `tool_calls`, and **no agent can use a tool reliably**. The correct value depends on the model's chat template (the 27B's is `qwen3_coder`). |
| `--reasoning-parser` | `qwen4` | Keeps thinking out of tool calls and JSON. Symptom if wrong: probes fail with "arguments unparseable" or JSON wrapped in prose (the 27B's is `qwen3`). |
| `--grammar-backend` | *(default)* | Enables constrained decoding. The entire `output_pydantic` typed-state design rests on this. Without it, every task degrades to the `SCHEMA` repair path. |
| `--context-length` | `262144` | Agent prompts carry the constitution plus issue history. Too small and cards fail in ways that look like model stupidity. |

## 2. Prove it before building on it

```bash
crew doctor           # through the proxy, as crew-local
crew doctor --deep    # and one real call through the crew's call layer
```

**Everything goes through the proxy, the doctor included.** It probes
`CREW_LLM_BASE_URL` with `CREW_LLM_API_KEY`, which is the path every tick takes.
`--base-url` overrides the address and still sends the key; `--model` picks
another alias. There is no direct-to-SGLang mode: a probe that goes around the
proxy passes while the path the crew actually uses fails.

This is the Phase 0 gate. It checks, in order: endpoint reachable, chat
round-trip, **tool calling**, and **constrained JSON decoding** — the last run
repeatedly, because one lucky pass proves nothing, with thinking on as the roles
have it and room for it (`STRUCTURED_MAX_TOKENS`, 4096). A try that ran out of
tokens says `finish: length`, and the hint then names the budget rather than
the grammar backend.

Do not proceed past a `FAIL`. A substrate failure here reappears later as
unexplained agent failures that are far more expensive to diagnose.

## Proxy verification on the 27B (2026-09-18)

History: measured on Qwen3.8-27B. The full stack was proven end to end: the
crew's call layer -> LiteLLM -> SGLang -> Qwen3.8-27B, returning a validated
Pydantic model. (Proven first through CrewAI, which
the call layer replaced on 2026-10-11, ADR 0025; the probe now uses the call layer.)

```
crew doctor --base-url http://localhost:4000/v1 --model crew-local --deep
  endpoint reachable   pass   serving 'crew-local' (+2 more)
  chat completion      pass   responded 'ready' after 22 reasoning tokens
  tool calling         pass   called set_card_status{'card': 42, ...}
  constrained JSON     pass   5/5 schema-valid
  context length       warn   not reported by this endpoint
  thinking control     pass   enable_thinking=false honoured
  call-layer round-trip  pass   typed output, 3 stories
```

Tool calling and constrained JSON both survive the proxy hop — that was the
open question, since `drop_params` strips parameters the backend does not
support.

**`crew-mechanical` works.** The alias passes
`chat_template_kwargs: {"enable_thinking": false}` through `extra_body`, and it
is *not* stripped by `drop_params`:

| Alias | completion tokens | reasoning tokens |
|---|---|---|
| `crew-local` | 25 | 22 |
| `crew-mechanical` | 2 | 0 |

So thinking really is a per-request lever rather than a fixed tax. Route
mechanical work — routing, labelling, field-setting — through
`crew-mechanical`, and keep `crew-local` for judgment.

*Removed 2026-09-26 (crew#213).* No role ever used `crew-mechanical`, and every
role now thinks, at an effort set per alias. The measurement above still holds:
`enable_thinking: false` via `extra_body` reaches SGLang, and `crew-code` uses it.

The context-length warning is expected and benign: LiteLLM does not surface the
backend's window. The Spark reports 262,144 when probed directly.

## 3. Start the LiteLLM proxy

```bash
cd <mqucifer/infra checkout>/compose/mac/litellm
docker compose --env-file ~/.config/infra/secrets/litellm.env up -d
curl -s -H "Authorization: Bearer $CREW_LLM_API_KEY" \
     http://localhost:4000/v1/models | jq
```

The compose file lives in mqucifer/infra (crew#829), and its settings in
`~/.config/infra/secrets/litellm.env` on the Mac, outside every repository. The
`--env-file` is not optional: the compose file guards every credential with
`:?`, so a missing env file stops the proxy from starting rather than starting
it with no authentication. The Sponsor starts it (infra's
`runbooks/mac-services-from-infra.md`).

The proxy runs with a master key, `LITELLM_MASTER_KEY`, which lives only in
`litellm.env`. The crew calls with its own virtual key, `crew`, made in the
Admin UI and set as `CREW_LLM_API_KEY` in the crew's `.env`. It serves only the
aliases it's allowed, so a tick and `crew doctor` stop when an alias a role
calls isn't served to it. **Every** call needs `Authorization: Bearer
$CREW_LLM_API_KEY`, including `/v1/models`.
An unauthenticated probe answers 401, which looks like a dead proxy and is not
one. Sign in to the UI at <http://localhost:4000/ui> with `LITELLM_UI_USERNAME`
and `LITELLM_UI_PASSWORD`.

The proxy centralizes model aliases, request logging, and rate policy. The
context window is declared on each alias (`model_info.max_input_tokens`),
because LiteLLM's `/v1/models` does not carry the backend's; the doctor reads it
from `/v1/model/info`.

**Every request and response is kept, reasoning included.** Token counts can't
tell a thinking block that converged from one that circled apart; reading it
can. The proxy's spend logs store full prompts and responses
(`store_prompts_in_spend_logs`), browsable in the admin UI's Logs and
queryable in the Postgres behind it, which now has a volume so it survives a
restart. Retention is 30 days.

**When a probe fails, which layer is it?** `docker logs crew-litellm` shows
whether the proxy reached SGLang at all, and the model container's log on the
Spark (`docker logs qwen4-35b-a3b`, or `qwen3.8-27b-sglang` during a fallback;
the Sponsor's, read-only) shows whether the model server answered.

## 4. No escalation path

Nothing escalates to a stronger model (ADR 0032, decision 9; ADRs 0004 and 0005).
A story the Developer's session can't finish goes back to the Business Analyst
with its evidence, or to the Sponsor for a choice. See §9 of
[the constitution](ways-of-working.md).
