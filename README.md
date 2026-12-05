# crew

An agile engineering organization of model-backed roles, orchestrated by a
GitHub Projects v2 board. Each role's model call is the crew's own: a role's text
from `agents.yaml`, the step's parts, an answer form checked on the way back, and
a refusal asked for again with its reason ([ADR 0025](docs/decisions/0025-the-crew-makes-its-own-model-calls.md)).

The board is the orchestrator. Roles are stateless workers that claim a card,
perform exactly one state transition, and write the result back to the issue.
The process is a reconciliation loop: idempotent, restartable, and auditable by
reading the board.

## Roles

The human is **Product Sponsor** and nothing else: sets goals, approves epics,
accepts the increment at sprint review. Refinement, estimation, sprint
mechanics, implementation, review, QA, merge, and release notes are executed by
agents.

## Operating rules

Read [`docs/ways-of-working.md`](docs/ways-of-working.md) — the constitution
every agent follows. Process constants live in
[`src/crew_org/config/org.yaml`](src/crew_org/config/org.yaml).

Four documents, each answering one question, so that none of them has to be
kept true by hand:

| | Answers | Goes stale when |
|---|---|---|
| [`docs/ways-of-working.md`](docs/ways-of-working.md) | What are the rules? | we change the rules |
| [`docs/running-the-crew.md`](docs/running-the-crew.md) | How do I operate it? | the code changes |
| [`docs/final-state.md`](docs/final-state.md) | What are we building? | we change our minds |
| `crew capability` | How far along are we? | never — it is computed |

The constitution wins where any of them disagree. **Where the crew is against
its target is deliberately not written down** — every status claim we have put
in prose has gone stale silently, so ask the command or read a test.

## Usage

```
crew doctor                    # prove the inference path, through the proxy, before trusting it
crew auth                      # verify the crew's credential, and what it must NOT do
crew tick                      # goals become epics; approved epics become stories
crew sprint start              # fill the sprint from approved epics
crew deliver                   # implement a story and show the diff
crew review                    # review every open pull request
crew qa                        # verify delivered work against its criteria
crew sprint close              # merge what you approved, and report
crew revert <pr> --reason "…"  # undo a merged change, through review like any other
crew log --follow              # what a tick is doing and deciding, as it happens
crew runs --card repo#N        # a card's runs, joined from the record alone
crew qa-start repo#N           # QA's test Task's session start, rendered, no model
crew announced <project>       # what a pass files for producers' announced majors
```

What the crew records, how its records join, and what leaves the machine:
[docs/the-crews-record.md](docs/the-crews-record.md).

A tick runs to quiescence. The human controls when the process runs, not the
individual transitions between states.

`crew deliver` **lands what it produces**: the work is implemented and verified
in a sandbox, then committed, pushed and opened as a pull request. There is no
dry mode — the pull request is where a diff is read before it lands, and a
rehearsal that spent the same inference and left nothing landable was a
substitute for using that gate.

## Data packages: how projects use them

The crew publishes data about how it works as **packages**, like reports
(ADR 0021). `delivery-history` is the first: the board's sprints that have started, its cards, and
every move, attempt, model call and merge, up to its date, sprint-metrics'
answers for each sprint, as it computed them. It carries what happened, and works
nothing out: a count, a sum, a verdict or a sentence is sprint-metrics' to calculate, by a
Goal there (ADR 0022). Since 1.6.0 it carries the Developer's sessions (crew#778) by
their names and counts, never their paths, commands or words. Since 1.10.0 it carries every send-back
(crew#862): finished work sent back to its own step or an earlier one, by the step that
sent it, the step it went back to, the rule that decided, and its round. What counts as
one is in [`docs/reference/records.md`](docs/reference/records.md). Since 1.11.0 a session's tools include `delete_file`
(crew#839). The steps are a closed
list today, and a later MINOR version may add to it, so read a step you don't know as
another step rather than refusing the package. What it may carry is ADR 0020; who does what with it
is ADR 0022.

**2.0.0 replaced 1.x** (crew#905), as announced a week before: it carries sprint-metrics
4.2.1's answers in place of 1.3.1's.
- **What leaves:** `escalation_count` and `escalation_rate_percent`, from each answer and its
  `prior`, `delta` and `flags`, which sprint-metrics took out in its 4.0.0; and
  `escalation_count` as a measure in what changed. The crew's own record of escalations stays:
  the `escalated` events.
- **What changes shape:** the failure causes, `top_failure_causes`, become a list of class,
  role and count, as `failure_breakdown` already is, in place of a map of class to count.
- **What's added:** 4.x's costs, rework, roster, working and idle time, and DORA measures,
  with cards in them named as `repo#n`.

**2.1.0 adds how each card was filed** (crew#974), as `filed` on each card. Nothing leaves, so
a 2.0.0 reader reads on.
- **`by`:** who filed it, by the issue's author: `crew`, `sponsor`, `operator`, `other`, or
  `unknown`. A card under the Sponsor's login from before the operator had its own (crew#566,
  2026-10-09) is `unknown`: the two can't be told apart.
- **`activity`:** for the crew's own, what opened it: `finding`, `task`, `technical_epic`,
  `split`, `proposed_goal`, `skeleton_goal`, `record_change`, `retro` or `standup`. It's None
  for anyone else's, and for an older card of the crew's with nothing written to read it from.
- **`kind`:** a Task's kind, a technical epic's cause (`main-red`, `release-check`, `adoption`,
  `design`) or a record's change. A later MINOR may add one, so accept one you don't know.
- **`for_project`:** the project a card filed in another repository is for: QA's Tasks, whose
  `repo` is `qa-suite`.
It says what the crew wrote and adds no counts: what it means is the reader's.

**3.0.0 replaced 2.x** (crew#963), as announced a week before. The package carries what
happened and sprint-metrics' answers: a count, a sum, a verdict or a sentence worked out from
those isn't the crew's to send (the Sponsor, 2026-10-31; ADR 0022).
- **What left:** `analysis`, whole: `stories`, `deliveries` and `sprints`, with each sprint's
  `changed`, `attention` and `decided`. And the manifest's `gaps`, counted from `deliveries`.
- **What a reader does now:** it can show an event or a card's field. A count, a sum, a verdict
  or a sentence comes from sprint-metrics, by a Goal there. `sprint_metrics.answers`, with
  `prior`, already holds the sprint measures `changed` worded. `crew_fixes_merged` has no
  sprint-metrics source.
- **What stayed:** every event, each card with its `filed`, `sprints`, `periods`,
  sprint-metrics' answers, and the manifest's `left_out`.

**4.0.0 replaced 3.x** (crew#1001), with no week's notice: the Sponsor waived it on
2026-11-04, because no reader reads what it drops (mqucifer/crew-presentation at fcd2e07 and
mqucifer/qa-suite at 3471020, checked outside their mocks). It carries sprint-metrics 4.5.0's
answers in place of 4.2.1's, which the crew's sessions now fill.
- **What leaves:** from each answer, `working_time.per_step`, `model_time_split.refinement`
  (now `planning`), and `story_costs`' `cached_input_percent` and `reasoning_output_percent`.
  Their data was empty, or a span that counted waiting as working.
- **What's added:** each story's and each epic's session time, by role, with its model
  minutes and tokens (`session_stories`, `session_epics`, `session_epics_to_date`), the
  planning part (`session_planning`) and the sprint's `model_time`. And two events: a
  refinement step's session starting and ending (`step_started`, `step_ended`), with its
  card, role and step, so a criteria check's, a panel member's or a Goal look's span is
  known. Their turns and tool calls stay out.
- **What changes:** a review of a pull request that closes no card keeps the card its event
  names, as mqucifer/crew-presentation#133's did.

- **Its schema** is in [`contracts/delivery-history/`](contracts/delivery-history/):
  `schema.json` for the package's index, `events.schema.json` for an events
  file and `manifest.schema.json` for its manifest.
  Both are generated from the code that builds it (`crew package schema`), and
  `versions.json` lists every schema version. `schema.json` embeds
  sprint-metrics' own schema for its answers, from the release the crew runs:
  `RELEASE` in `src/crew_org/packages/sprint_metrics_answers.py`. The service
  runs a release at the same MAJOR, which a release's deploy keeps it to
  (crew#829). A breaking version is announced a week before it ships: its schemas and
  mock sit beside the current ones in `contracts/delivery-history/<version>/`, and
  `versions.json` records it, so the version that ships is exactly the one announced.
- **An announcement is published, so its readers' crews file it** (crew#960, crew#969):
  `announced.json`, beside the contract files a project's record names, maps each
  announced version to the major it `replaces` (`"1.x"`), the date it ships `on`, where its
  `contract` is (`contracts/delivery-history/2.0.0/`), its `changelog`, as a `file` and the
  `section` heading in it, and its `mock`, the mock's files under that folder. Each pass, a
  project whose record `uses` the producer and pins a release at the replaced major gets one
  technical epic to adopt it, in Needs Refinement, with that changelog whole; the crew reads
  what the project pins from `versions.json` at the pinned tag, leaving out what was only
  announced there. Its refinement rules on what the project reads: if nothing it reads
  changes, the epic closes with that said, and staying on the old major is a decision written
  on the epic. Until the version ships, the project's sessions are shown what differs from the
  pinned fields, and have its schemas and mock at
  `.announced/<producer>/<package>-<version>/` in their checkout, never committed: a test
  reads them with no network, and one that stays carries what it uses as its own fixture. The
  release that ships a version takes it out of `announced.json`. Any producer can announce
  this way; one that publishes no `announced.json` files nothing, and each pass notes it.
  `crew announced <project>` shows what a pass would file.
- **A mock** is in [`contracts/delivery-history/mock/`](contracts/delivery-history/mock/):
  a whole package, laid out as a release's archive is, built by the same code
  from illustrative inputs, so a project can build against it before the first
  release. It's regenerated with the schema and shows every kind of event the
  schema allows. Its events and titles are made up, and its sprint-metrics
  answers are computed from those events, so each sprint's totals agree with its stories.
- **A release** is dated, not versioned: the tag `delivery-history-<date>`
  (`-2` for a second on one day), with the archive as its asset. It reaches a
  project as a pull request that changes one line: `delivery-history.tag` at the
  project's root, which names the release it shows. The crew follows its checks: a
  failure goes back to the crew as upgrade work, and the Sponsor merges it once
  they pass (crew#1028). Old releases keep their
  tags, but only the latest seven and each month's first keep their archives.
  The archive holds one directory, named for the tag
  (`delivery-history-<date>/`), and in it `manifest.json`, the index
  `delivery-history.json` (sprints, cards, periods and sprint-metrics' answers), one events
  file per sprint under `events/` (days between sprints get their own), and the
  schemas it follows: `schema.json`, `manifest.schema.json` and
  `events.schema.json`. It carries everything up to its date, so a consumer needs only
  the latest, and loads only the events files for what it shows.
- **The manifest's `schema_version`** says which schema the package follows.
  MAJOR changes when a consumer could break, MINOR when fields are only added.
  A consumer checks that the MAJOR is one it can display, validates the package
  against the schema in the archive, and keeps no copy of its own.
- **The first release is `delivery-history-2026-10-13`.** A package is released
  only with sprint-metrics' answer for every sprint it covers (crew#521).
  `crew package build` builds one locally, under `var/packages/`, and
  `crew package release` releases it.
- **Each sprint's close releases one** (crew#724), whether a tick closes it or
  `crew sprint close` does, and its retro says which, or why not. A sprint left
  without one gets it at the next tick. A package carries the sprints up to the
  one that ended last, never one under way (crew#738).

**The crew sends each session to sprint-metrics** (crew#1000, crew#1001):
[`contracts/session/`](contracts/session/) holds `session.schema.json`, generated from
`src/crew_org/packages/session_shape.py` by `crew package schema`, `versions.json`, and
`examples/`, a session of each role with made-up values. 2.0.0 is sprint-metrics 4.5.0's
`session` event, as `crew package push` and the tick send it: its card (or none), role, start,
end, model seconds, and input and output tokens. sprint-metrics adds them up; the crew sends no
totals (the Sponsor, 2026-11-01), and sprint-metrics tells planning from building by the
story's first `started`. A review of a pull request that closes no card keeps the card its
event names, or has none. There's no story kind, because nothing in the record says addition
or change.

## The two gates

Everything else is the crew's. The Sponsor:

1. **Approves epics** — each proposed epic is a card in `Inbox (Goals)` labelled
   `needs:human`. Move it to `Needs Refinement` to approve, close it to reject.
   Approving an epic *is* the sprint scope decision; nothing asks again.
2. **Reviews the increment** at sprint close: what landed, as a whole. Pull
   requests are approved by the crew's reviewing identity once review and QA
   pass, and land through the merge queue as they go, so there is no decision
   per story.

Stories, estimates, sprint contents, implementation, review and merge are not
Sponsor decisions. A manager reading eight stories to understand a sprint has
been put back into the work.

## Running generated code

Testing what the crew writes means executing code an LLM wrote, so it runs in a
container with no network during tests, a non-root user, a read-only root
filesystem, dropped capabilities and hard resource limits. **When no container
engine is available the check fails rather than falling back to the host** — a
silent fallback looks protected while running arbitrary code as you. See §14 of
the constitution.

## Inference

Primary backend is a local DGX Spark serving Qwen4-35B-A3B under SGLang, as
`qwen4-35b-a3b`, with Qwen3.8-27B as the stopped fallback (mqucifer/infra#92),
fronted by a LiteLLM proxy. Every model call goes through it, and **no `ANTHROPIC_API_KEY`
is configured, by design**, so nothing can incur metered API charges.

Nothing escalates to a stronger model. A story the Developer can't finish goes
back to the Business Analyst who wrote it, with its evidence, or to the Sponsor
for a choice nobody has made. See §9 of the constitution.
