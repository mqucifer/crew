# Runbook: the model thinks, then answers nothing

**Tracked:** crew#312, closed 2026-09-29 once the cause was found. **Started:** 2026-09-28. **Fixes:** crew#231 and crew#276, each proven by the empty-answer rate below.

**Which model:** every measurement here was made on **Qwen3.8-27B** (`qwen3.8-27b-sglang`), the Spark's model until 2026-12-04, and is the 27B's. The Spark now serves **Qwen4-35B-A3B** as `qwen4-35b-a3b` (mqucifer/infra#92), with the 27B kept stopped as the fallback. The rates haven't been re-measured on Qwen4. The process below still applies; where it names a container, use the one serving.

## What we know
- **The cause is the size of the answer asked for, made likelier by a long prompt.** One structured answer needing about 7k answer tokens after 15–23k thinking sometimes stops mid-thought, at around 16–18k thinking tokens. Serving (DFlash2, DSpark, the prefix cache, SGLang v0.5.20) changed the rate somewhat but fixed nothing. Neither did the effort level, a 16-bit KV cache, or 8-bit weights in place of NVFP4 (2026-09-30). The one lever still untested is sampling temperature. See [What the replays show](#what-the-replays-show).
- **Where it happens,** as the share of calls answering empty, by prompt size (`crew-code-think`, constrained JSON, 7 days to 2026-09-28): under 50k, 0%; 50–90k, 6%; 90k and up, 26% (62% when served warm from the cache). This is the baseline the fixes are measured against.
- **What the crew does about it:**
  - A smaller prompt: crew#231, focused context.
  - Smaller answers: crew#276, a failed attempt retries in steps; since 2026-10-11 also empty answers at a later attempt, while nothing is written yet.
  - Reading inside the call (crew#583, step C4): the Developer is shown up to 120,000 characters (50,000 since the map lists far test files in brief, lean-prompts L1) and reads the rest with a tool, the whole call held to 175,000 (about 60k tokens). mqucifer/sprint-metrics#567 answered at 45k prompt tokens and went empty ten times at 82k, each after 8–18k thinking tokens.
  - Two empty answers in a row end a call on the crew's call layer, rather than a third ask of the same prompt.
  - Neither makes the model "dumber": there's no thinking-off fallback (see [Decisions](#decisions)).
- **What watches it:**
  - Every empty answer is an `llm.empty` event. In a step on the crew's own call layer (`calls.py`, ADR 0025; the criteria check and the Developer), it is an `llm.refused` event with `empty: true`, and the next attempt is told its answer was empty.
  - An alert rule counts model calls over 60k prompt tokens: pull, not a webhook, and owned by the DevOps/SRE role (crew#335). It starts at 60k, the low end of where empty answers begin, and is tuned from what it finds.

This is the process we followed and the evidence at each step, so the next person, or the DevOps/SRE role (crew#335), can repeat it. It moves to the `infra` repo once that exists.

## The symptom
- A model call thinks for thousands of tokens and returns an **empty answer**:
  - `completion_tokens_details.text_tokens = 0`
  - `finish_reason = stop`
  - no `content`
- The crew's own log shows nothing wrong:
  - **CrewAI's native client** resends the request without the JSON schema, inside the same call.
  - **The task** then retries the whole thing.
  - So you see `llm.finished` followed by `llm.started`, with no failure between them.
- **Since crew#341,** each empty answer is recorded as an `llm.empty` event in `var/events/*.jsonl`.
- **The cost:** throughput. sprint-metrics#268 spent about 24 of its 35 minutes on three empty answers, all from the same prompt.

## What the settings being tested actually do
Both are supposed to change only speed, never output. That's why they make good tests: if changing one changes whether answers come back, the fault is in that machinery, not the model.

- **Speculative decoding** (`--speculative-algorithm`).
  - A small helper guesses the next several tokens. The 27B model checks them all in one step and keeps the ones it agrees with, so correct guesses are free speed. It always has the final say, so in theory the output is identical.
  - The options differ only in who guesses:
    - **MTP:** the model's own built-in head, 3 tokens at a time; the slowest.
    - **DSpark:** a separate small model, blocks of 7.
    - **DFlash2:** a block-diffusion helper, 8 at once; the fastest, with known upstream bugs where checking can leave the model's internal memory out of step.
  - Switching between them swaps the guesser, and the code that keeps that memory in step while checking.
- **The radix (prefix) cache.**
  - SGLang reuses the work for a prompt start it has already seen. The crew orders every prompt stable-first to hit it.
  - For this hybrid model, reuse also means SGLang takes periodic snapshots of the second, running (GDN) memory while it generates. That snapshot bookkeeping is where sglang #37818 was.
  - `--disable-radix-cache` turns off both reuse and snapshots. Every request recomputes its whole prompt, about 90 seconds at 116k tokens. It needs 1 state slot per request.

**How to read the results:**
- DSpark answers, DFlash2 doesn't: DFlash2's checking is at fault.
- DFlash2 answers with the radix cache off: the snapshot bookkeeping is at fault.
- Neither makes a difference: the model itself struggles on very long thinking prompts, and the fix is shorter, focused prompts (#231).

## Where to look (read-only)

### 1. The crew's events
```bash
grep '"llm.empty"' var/events/tick.jsonl | tail
```
Each event carries the model, whether a structured answer was requested, and the card, role and purpose being worked on. The prompt size is on the `llm.finished` just before it.

### 2. LiteLLM's request log (every request, with usage and the response)
The container is `litellm-temp-db`, database `litellm`, user `litellm_admin`. Never print the `.env` values.

Each call split into thinking and answer tokens:
```sql
select to_char("startTime" at time zone 'UTC','HH24:MI:SS'), model_group, prompt_tokens,
       response->'usage'->'completion_tokens_details'->>'reasoning_tokens' as reasoning,
       response->'usage'->'completion_tokens_details'->>'text_tokens'      as text,
       response->'choices'->0->>'finish_reason'                            as finish
from "LiteLLM_SpendLogs" where "startTime" > now() - interval '2 hours' order by "startTime";
```

The empty-answer rate by prompt size (**this is the table that found the pattern**):
```sql
with c as (
  select prompt_tokens p,
         coalesce((response->'usage'->'completion_tokens_details'->>'text_tokens')::int, -1) t,
         (proxy_server_request->>'response_format') is not null js
  from "LiteLLM_SpendLogs"
  where model_group = 'crew-code-think' and status = 'success' and "startTime" > now() - interval '7 days')
select case when p < 20000 then 'a <20k' when p < 50000 then 'b 20-50k'
            when p < 90000 then 'c 50-90k' else 'd 90k+' end bucket,
       js, count(*), sum((t = 0)::int) empty, round(100.0*sum((t=0)::int)/count(*),1) pct
from c where t >= 0 group by 1,2 order by 1,2;
```
Read the `js = false` rows with care. They're mostly CrewAI's schema-less resend after an empty call, so they're biased towards the hard cases.

How an empty call ended, and what was asked for:
```sql
select right(response->'choices'->0->'message'->>'reasoning_content', 600) as reasoning_tail,
       proxy_server_request->>'stop' as stop, proxy_server_request->>'max_tokens' as max_tokens
from "LiteLLM_SpendLogs" where prompt_tokens = <N> order by "startTime" limit 1;
```
**What we saw:**
- the thinking ends mid-sentence, even mid-function
- no stop sequences were sent
- far below `max_tokens`

So the model or the server ended the generation. It didn't hit a limit or a stop string. LiteLLM doesn't keep SGLang's `matched_stop`.

### 3. SGLang on the Spark (SSH to `sparky`, read only)
The container is `qwen4-35b-a3b`, or `qwen3.8-27b-sglang` while the 27B serves as the fallback. Which image and speculative decoding are running (the last value of a repeated flag wins):
```bash
docker inspect qwen4-35b-a3b --format '{{.Config.Image}}'
docker inspect qwen4-35b-a3b --format '{{join .Args " "}}' | tr ' ' '\n' | grep -A1 speculative
```

Whether a request was served from the prefix cache:
```bash
docker logs --since <UTC time> qwen4-35b-a3b 2>&1 | grep 'Prefill batch'
```
- `#new-token: 27, #cached-token: 115840` means served from cache.
- `#cached-token: 0` means computed fresh.

Launch settings live in mqucifer/infra: Qwen4's in `compose/spark/qwen4/compose.yaml`, the 27B's in `compose/spark/sglang/compose.yaml`, and how to start, check and swap them in its `runbooks/sglang.md`. During this investigation the 27B ran from `~/Qwen3.8-27B-SGLang-DGX-Spark/.env` and `start-dflash.sh`, which the steps below still name.

### 4. The dashboard
Grafana's SGLang dashboard, panel **Prefill Effective Tokens by Cache Mode**:
- `device_hit` means served from the prefix cache.
- `input` means computed fresh.

It shows local time, not UTC. The Sponsor spotted the cache split here.

## Reproducing it

1. **Export the failing request.** LiteLLM stores the full request body:
   ```bash
   docker exec litellm-temp-db psql -U litellm_admin -d litellm -At -c \
     "select proxy_server_request::text from \"LiteLLM_SpendLogs\" where prompt_tokens = <N> order by \"startTime\" limit 1;" > request.json
   ```
2. **Replay it through the proxy,** never straight to SGLang:
   ```bash
   uv run python scripts/replay_request.py request.json dflash-hit 5    # warm: served from cache
   uv run python scripts/replay_request.py request.json dflash-miss 5   # cold: every run misses the cache
   ```
3. **Check each arm really hit or missed the cache,** using the `Prefill batch` lines in step 3 above.
4. **Watch out for these:**
   - **Leading spaces don't force a miss.** The chat template strips them. The script uses zero-width spaces (U+200B) instead.
   - **Killing the script doesn't stop the server.** SGLang keeps decoding a non-streaming request after the client leaves. Wait until no `Decode batch` lines have appeared for about 15 seconds before starting the next arm.
   - **The crew must be idle.** No tick should run during a test.
   - **An alias's own settings beat the request's.** A replay sending `reasoning_effort: medium` to `crew-code-think` went out at `low`, as LiteLLM's log of the call shows. To vary a setting, send the request to an alias that has it (`crew-analysis` is `crew-code-think` at `medium`) or add a temporary one.
   - **A server flag goes in `DF_EXTRA` for one launch,** without editing `.env`: `DF_EXTRA="<production's DF_EXTRA> --kv-cache-dtype bf16" ./start-dflash.sh`. Later flags win. A plain `./start-dflash.sh` afterwards puts production back.

## Upstream research
- **The serving setup** is [MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark](https://github.com/MiaAI-Lab/Qwen3.8-27B-SGLang-DGX-Spark), cloned on the Spark. It's thorough. Read `README.md`, `CHANGELOG.md` and `docs/brainstorms/`. Relevant findings:
  - **Known DFlash2 issues it lists:**
    - sglang [#38009](https://github.com/sgl-project/sglang/issues/38009): DFlash2 output diverges from the target model when thinking is on
    - sglang [#36548](https://github.com/sgl-project/sglang/issues/36548): state corruption under concurrency

    It says MTP and DSpark are unaffected.
  - **Long context was validated on MTP only.**
  - **The image pin:** `start-dflash.sh` pins `nightly-cu134-20260909-708f51e`. The CHANGELOG for that pin says **"Re-pin to `v0.5.20` when tagged."**
- **The fix that matches our pattern:** sglang [#37818](https://github.com/sgl-project/sglang/pull/37818), *Track DFlash Mamba state at checkpoint boundaries*, merged 2026-09-12.
  - DFlash could miss a GDN ("mamba") state checkpoint when accepted draft tokens crossed a tracking boundary. The attention cache and the recurrent state then sat at different positions.
  - It was tested as warm-cache against cold-cache output.
  - We run the affected path: DFlash with `--mamba-radix-cache-strategy extra_buffer`.

**Is a build behind a fix?**
```bash
gh pr view <PR> --repo sgl-project/sglang --json mergeCommit --jq .mergeCommit.oid
gh api repos/sgl-project/sglang/compare/<merge commit>...<image commit or tag> --jq .status
```
`ahead` means the build contains the fix; `behind` or `diverged` means it doesn't. Nightly tags carry the commit, e.g. `nightly-cu134-20260909-708f51e`.
- **Our 09-09 image** (`708f51e`) is **behind** #37818.
- **`v0.5.20`** (released 2026-09-18) is **ahead**. Its notes list #37818, #37165 and #34820, all hybrid cache fixes. It also contains everything the 09-09 pin was chosen for: #35255, #35496, #34763, #35371 and #34859.
- **Image:** `lmsysorg/sglang:v0.5.20-cu130` (arm64), index digest `sha256:06e4f2ed21afde4ff513cda65070124e727ba23ccaeff7712b8c40e1097d611f`.

## Findings so far
| Arm | Image | Cache | Runs | Empty | Notes |
|---|---|---|---|---|---|
| warm | 09-09 nightly, DFlash2 | hit | 5 | **5** | 8,211–16,833 thinking tokens, 0 answer tokens, `stop` |
| cold | 09-09 nightly, DFlash2 | miss | 5 | **2** | Truly cold (`#cached-token: 0` on every chunk). Runs 1, 4 and 5 answered, with about 15,600–17,600 thinking and 5,100–5,800 answer tokens. The cache makes it worse, but it isn't the only cause. |
| warm | v0.5.20-cu130, DFlash2 | hit | 5 | **4** | Contains sglang #37818. Run 1 was cold (fresh server) and empty. Only run 5 answered: 12,096 thinking, 4,095 answer tokens. **Not fixed.** Cold arm skipped. |
| warm | v0.5.20-cu130, **DSpark** | hit | 5 | **3** | Run 1 was cold and empty. Runs 2 and 4 answered (4,923 and 4,292 answer tokens); runs 3 and 5 were empty. Better than DFlash2, but not fixed, so the fault isn't DFlash2-only. Cold arm skipped. |
| cold | 09-09 nightly, DFlash2, `--disable-radix-cache` | none | 5 | **4** | Production settings plus that one flag, via `DF_EXTRA` at launch; `.env` is unchanged. No prefix reuse and no GDN snapshots: every chunk shows `#cached-token: 0`. **The cache machinery isn't the cause.** |
| warm | v0.5.20-cu130, DFlash2 (production since 2026-09-28) | hit | 5 | **3** | **The focused prompt (#231):** the same request with its repository section replaced by the files the story names, ~26k tokens instead of ~100k. Runs 1 and 3 answered (7,579 and 6,104 answer tokens, 609 s and 848 s); runs 2, 4 and 5 stopped mid-thought at 17,015–18,198 thinking tokens. |
| warm | v0.5.20-cu130, DFlash2, **`reasoning_effort: medium`** | hit | 5 | **3** | 2026-09-30. Through the `crew-analysis` alias, identical to `crew-code-think` but for its effort (see [Reproducing it](#reproducing-it)). Runs 3 and 4 answered (5,703 and 1,555 answer tokens, both valid JSON); runs 1, 2 and 5 stopped at 11,995–21,681 thinking tokens. **The "keep it brief" instruction isn't the lever.** |
| warm | v0.5.20-cu130, DFlash2, **`--kv-cache-dtype bf16`** | hit | 5 | **3** | 2026-09-30, via `DF_EXTRA`. KV room halved (614,613 tokens against about 1.24M) and decode slowed from about 31 to 22 tok/s. Runs 1 (cold) and 4 answered; runs 2, 3 and 5 stopped at 15,125–18,399 thinking tokens. **KV precision isn't the lever.** |
| warm | v0.5.20-cu130, DFlash2, **`Qwen/Qwen3.8-27B-FP8`** | hit | 3 | **3** | 2026-09-30. Qwen's own 8-bit weights (revision `017b9c7`, CRC-checked) in place of RadixArk's NVFP4, whose MLPs are 4-bit; chat template, tokenizer and end-of-turn tokens identical; KV cache 8-bit as in production. Stopped after 3 of 3 empty (9,430–16,945 thinking tokens): the last two couldn't have made it better than production. **The 4-bit weights aren't the cause.** |

**The request:** sprint-metrics#268, the Developer, 115,867 prompt tokens, `crew-code-think`, JSON schema `FirstOrDone`.

**Also checked on 2026-09-30, without a replay:**
- **The GDN state pool (40 → 120 slots, 2026-09-27 21:00 UTC) isn't the cause.** Seven empty answers came before it, at 40 slots: 7 of 53 calls at 50–90k tokens, 2026-09-27 18:08–19:41 UTC. During the replays the KV pool was 9–21% full and the state pool 3%, and the `--disable-radix-cache` arm, where the pool can't matter, still went empty 4 times in 5.
- **The server sees nothing when a run stops.** The SGLang log over all of 2026-09-30's runs has no warning, retraction or memory message. Draft acceptance is the same in empty and answered runs (accept length 4.3–4.8, rate 0.47–0.54), and an empty run ends at ordinary acceptance mid-thinking. From the server's side, an empty run is a request that finished.
- **The same family elsewhere:** [Qwen3.8-Flash-Next discussion #50](https://huggingface.co/Qwen/Qwen3.8-Flash-Next/discussions/50), NVFP4 on SGLang, other hardware (RTX PRO 6000). Its rate also rises with prompt length, and a 16-bit KV cache, MTP off, and NVIDIA's NVFP4 in place of RadixArk's all still fail. Its stops come after 5 tokens ("No response requested."), and its strongest lever is an earlier empty assistant turn in the history. Ours stop after 8–22k thinking tokens, mid-sentence, on requests with no history at all: a system message and one user message, as every empty crew call since 2026-09-26 was. Nobody there tested full-precision weights; our FP8 arm answers that for ours.

**Empty-answer rate by prompt size,** `crew-code-think`, 7 days, constrained JSON:

| Prompt size | Calls | Empty |
|---|---|---|
| under 20k | 46 | 0% |
| 20–50k | 53 | 0% |
| 50–90k | 66 | 6% |
| 90k+ | 35 | 26% |

**Warm against cold, the crew's real calls,** 2026-09-28 12:30–18:20 UTC. That's everything the Spark's logs still held. A call is **warm** when at least half its prompt came from the prefix cache, going by the first `Prefill batch` line within 8 seconds of LiteLLM's start time. 62 of 77 calls matched a prefill line; the rest were mostly CrewAI's immediate resends.

| Prompt size | Cache | Calls | Empty |
|---|---|---|---|
| under 50k | cold | 23 | 0 |
| under 50k | warm | 11 | 0 |
| 50–90k | cold | 8 | 0 |
| 90k+ | cold | 7 | 1 (14%) |
| 90k+ | **warm** | 13 | **8 (62%)** |

Long prompts served from cache are where the empty answers are. The single cold empty answer suggests a second, smaller cause, possibly sglang #38009.

**How to repeat this analysis:**
1. Save the prefill lines: `docker logs --since <t> qwen4-35b-a3b 2>&1 | grep "Prefill batch"` (`qwen3.8-27b-sglang` for the 27B, as this analysis was).
2. Save the calls: LiteLLM's start time, alias, prompt tokens and `text_tokens` for the same window.
3. Match each call to the first prefill line within 8 seconds after it, and compare `#cached-token` against `#new-token`.

## What the replays show
Across 30 replays of sprint-metrics#268, the full 100k-token prompt answered 5 times in 25, over two SGLang versions, DFlash2 and DSpark, and the cache on, off or cold. The focused 26k-token prompt answered 2 times in 5.

- **The serving setup isn't the main cause.** Warm cache and DFlash2 made it somewhat worse, but no switch fixed it.
- **No thinking budget is involved.** SGLang's budget logit processor needs a per-request `thinking_budget` and custom logit processors enabled at launch, and neither is set here.
- **`reasoning_effort` does reach the model** (corrected 2026-09-30; this said it was ignored). The served model's `chat_template.jinja` reads it and puts an instruction in the prompt: `low` adds "Keep your thinking brief and focused, moving directly to the conclusion without unnecessary elaboration"; `xhigh`, the default when none is sent, adds "think carefully through the task, validate key assumptions, consider plausible alternatives…"; `medium` adds nothing. `effort_kwarg=None` at boot only means SGLang found no separate effort switch in the template. It fits the probe behind the Model settings mock: 97 reasoning tokens at `low` against 1,697 at the default. The crew's Developer runs at `low`, so its long structured answers carry an instruction to keep thinking brief.
- **The empty runs are real stops.** They end mid-sentence, with no final answer hidden in the thinking.
- **The main trigger is the task's size.** One structured answer has to rewrite the README, move about 20 tests with exact strings, and delete a file: about 7k answer tokens after 15–23k thinking. The model sometimes stops mid-thought, around 16–18k thinking tokens. A shorter prompt helps, but only modestly.

**Fixes, both correctness-preserving:**
1. A focused context (crew#231): smaller, cheaper, less noise for every story.
2. Smaller answers per call (crew#276): a plan, then one small answer per file. Design options are on that issue.

## Other possible symptoms of the same bug
If the recurrent GDN state sometimes sits at a different position from the attention cache, the model is reading a subtly corrupted context. An empty answer is only the most visible outcome. Worth checking once the fix is in:
- **Circular or looping thinking on long structured generations.** This is the recorded reason the Developer's thinking was switched off (the `crew-code` comment in mqucifer/infra `compose/mac/litellm/config.yaml`: 27 minutes, no output), and later limited to low effort. Long thinking is widely reported for this model across many serving setups, so it's most likely the model's own trait. The bug may add to it on ours: DFlash2 on the Spark is an unusual setup. **Worth one re-measurement with thinking on at normal effort once the fix is confirmed.** Expect little change, and keep whatever the numbers show.
- **Plausible but wrong answers.** Ignored instructions, invented names (for example, sprint-metrics#261 naming "CI run of release.yml" as an existing test), details missed deep in a long context. Some SCHEMA retries and first-attempt misses may be this rather than the model.
- **Identical retries that behave very differently,** depending on whether the prefix was cached.
- **Our prompt design increases exposure.** Every role's prompt is ordered stable-first so the prefix cache hits, which is exactly the path the bug corrupts.
- **Separately, DFlash2's cross-request context bleed (sglang #36548)** when calls overlap: a role answering about another prompt. It's less likely here, because the crew mostly runs one request at a time.

## Decisions
- **No thinking-off fallback.** The Sponsor, 2026-09-28: *"Making it dumber shouldn't be a solution. Correctness is most important."*
- **No switch to MTP** until the Sponsor has weighed its impact. It's slower than DFlash2: 2.25× slower for code and 1.41× for prose on this box, per the repo's measurements.
- **Prefer a released SGLang to a nightly** when re-pinning.

## Serving options for the 27B, if DFlash2 can't be fixed
The 27B's, from the MiaAI-Lab README's measurements on this box, in tokens per second. Their MTP column is marked stale. Qwen4 uses NEXTN speculative decoding instead (infra's `compose/spark/qwen4/compose.yaml`).

| Mode | Script | Code | Long essay | Affected by the DFlash2 bugs? |
|---|---|---|---|---|
| DFlash2 (current) | `start-dflash.sh` | ~54.6 | ~25.6 | yes (sglang #38009, #36548) |
| DSpark | `start-dspark.sh` | ~51.5 | ~18 | no |
| MTP | `start.sh` | 24–35 | 18–24 | no |

- **DSpark** uses a trained drafter, `RadixArk/Qwen3.8-27B-DSpark` (about 2.7 GB, downloaded once), proposing 7-token blocks.
  - It uses `extra_buffer_lazy`.
  - It defaults to the image `lmsysorg/sglang:qwen38-27b` (August 14) and takes the same `IMAGE=` override.
  - It must keep `YARN=0` and a context of 262144.
- **For the crew,** whose work is mostly long code and JSON, DSpark is about 6% slower than DFlash2. MTP is 35–55% slower.

## Leads from outside research (2026-09-30)
Another model's analysis, checked against what's measured here:

| Claim | Checked | Verdict |
|---|---|---|
| The thinking runs out of `max_tokens` and the parser strips it | The empty runs end `stop`, not `length`, at 16–18k thinking tokens against `max_tokens` 32,768 | **Ruled out** |
| `low` injects a "keep it brief" instruction; `medium` injects none | The template says exactly that (above). At `medium`, 3 of 5 empty against 4 of 5 | **Tested**: not the lever |
| Prefill through CUDA graphs overflows on a long prompt | The flag is real in the pinned image, and the server already runs `disable_prefill_cuda_graph: True` | **Ruled out**: already off |
| The JSON schema grammar and the reasoning parser disagree at `</think>`, and generation stops | Its own reasoning, not sourced. In #268's run the 17:43 call had no `response_format` and still answered empty; the 18:00 call, also without, answered | **Weakened**: not tested. The Sponsor skipped it on 2026-09-30, since nothing points at the schema |
| Speculative decoding ends thinking early on a draft token | DSpark was no better than DFlash2. Acceptance is the same in empty and answered runs, and the Flash-Next report still fails with MTP off | **Unlikely**: no arm without it |
| The 4-bit (NVFP4) weights push the model to end its turn | Qwen's FP8 weights went empty 3 of 3 | **Ruled out** |
| The 8-bit KV cache loses precision over a long context | A 16-bit cache went empty 3 of 5 | **Ruled out** |
| Tripling the GDN state pool starved the KV cache | The empty answers predate the change, and the KV pool is 9–21% full | **Ruled out** |

## Next steps
**The working theory (2026-09-30):** the model itself ends its turn mid-thought. On a long context at temperature 1.0 the end-of-turn token sometimes wins the draw, and a longer generation gives it more chances. It fits everything above: size is the only thing that moves the rate, nothing in serving or precision does, and the server records nothing when it happens.

**Next, when the Sponsor is ready** (written for the 27B; on Qwen4, first re-measure the rate by prompt size):
1. **Temperature.** Five warm replays at a lower temperature, such as 0.6 (Ornith-1.5's recommendation for precise coding, on the same base family). It needs an alias with that temperature, since an alias's settings beat the request's. The Sponsor is researching it first.
2. **How a run ends.** One replay that keeps special tokens in the output, to see whether the last token is `<|im_end|>` inside the thinking.
3. **Pin the model revision** in the Spark's start script, `--revision 009632fef96dd349150baa780c984e62e70e91fe`, as the draft model is. Today a fresh download could change it silently.

Earlier steps, kept for the record:

1. Finish the cold arm. If cold answers and warm stays empty, the #37818 mechanism is confirmed on this box.
2. Restart on v0.5.20 and repeat the warm arm:
   ```bash
   IMAGE=lmsysorg/sglang@sha256:06e4f2ed21afde4ff513cda65070124e727ba23ccaeff7712b8c40e1097d611f ./start-dflash.sh
   ```
   To roll back, run `./start-dflash.sh` with no override.
3. If v0.5.20 answers, pin it in `.env` and run a normal tick to confirm the `llm.empty` count falls.
4. If v0.5.20 still goes empty, test **DSpark** the same way, warm and cold, preferably on v0.5.20. The Sponsor agreed this interim order on 2026-09-28.
5. Test **MTP** only if both fail, and only after the Sponsor has weighed the slowdown.
4. Either way: keep the Developer's prompts focused (#231). Huge prompts trigger this, and they're also noise for the model.
