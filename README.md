# Mailman

Mailman is an open-source harness for testing coding agents on real software engineering issues. One agent owns the task. A second agent reviews the resulting repository state and evidence. Mailman runs important checks itself and stops before anything reaches an upstream project.

Mailman can create a private local run record, capture a GitHub issue into that record, clone a target repository at an exact base commit, install the target's dependencies outside its working tree, pin the executables a run may use, invoke one configured Codex or Claude CLI adapter, run the bounded primary and reviewer loop, capture process evidence with a timeout and redaction, enforce the workflow state machine, and write a reviewable patch package for a human. It does not publish anything to a target repository.

Two live models have completed the loop end to end. See [the two-model run record](docs/runs/0003-two-model-fixture.md).

## PRHunt

Start a session in this repository with `/PRHunt 3`. In Codex, `$prhunt 3`
explicitly invokes the repository skill. Claude also has a `/PRHunt` command.
The coordinator asks once for primary and reviewer model IDs, records the
requested count, and follows [the shared procedure](mailman/procedure.md).

Routine failures return to coordinator repair or candidate replacement. Only
user-controlled dependencies and final filing approval should interrupt you.
The final output is a generated packet containing the requested number of
complete PR candidates. Nothing is published by `hunt finish`.

`mailman procedure` prints the contract. `mailman hunt status HUNT_ID` reports
missing steps and the remaining count. `mailman hunt finish HUNT_ID` refuses
an incomplete batch. These commands validate persistent evidence; the session's
coordinator still performs discovery and engineering. Supported execution
adapters are Codex and Claude. Other adapters need implementation first.

Engineering now ends at `ENGINEERING_COMPLETE`. A valid decision tied to the
verified candidate is required by `mailman finalize-review RUN_ID` before
`READY_FOR_HUMAN_REVIEW`. Filing readiness adds submission, authorship, current
searches, final-body and branch checks.

## Why this exists

Agent prose is weak evidence. A useful engineering run needs the issue, exact base commit, diff, tests, command results, independent review, unresolved risks, and a human decision. Mailman treats those artifacts as the product.

The long-term outputs are:

- an interchangeable multi-model engineering harness;
- a public record of attempted open-source work, including failures;
- an evidence-driven engineering skill refined from those runs.

Read [the project direction](docs/project-direction.md) for the full intent and [the first architecture decision](docs/decisions/0001-foundation.md) for the initial boundaries.

## Local setup

Mailman requires Python 3.12 or newer. It currently has no runtime dependencies.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
mailman doctor
python -m unittest discover -s tests -v
```

Create a local run record:

```powershell
mailman init-run `
  --repository https://github.com/owner/project `
  --issue https://github.com/owner/project/issues/123 `
  --base-commit 0123456789abcdef0123456789abcdef01234567 `
  --primary codex `
  --primary-model MODEL_ID `
  --reviewer claude `
  --reviewer-model MODEL_ID
```

Both model ids are required. A run that accepted a vendor default recorded
`null` and could not say afterwards which model wrote the patch, which makes two
runs incomparable and the record wrong about its own inputs.

Clone the recorded repository into the ignored run directory and detach it at the exact base commit:

```powershell
mailman prepare-workspace RUN_ID --timeout 600
```

Mailman records the clone and checkout commands in `workspace.json`. A second call reuses the workspace only when its origin, commit, and clean state still match. It preserves the original command evidence and increments a reuse counter.

Capture the issue text into the run record:

```powershell
mailman fetch-issue RUN_ID
```

This reads the run's own issue URL with the GitHub CLI and writes `issue.md`.
Comments, linked pull requests, and any accepted upstream fix are left out, so a
replayed historical issue cannot leak its own answer. On a host without `gh`,
pass `--from-file issue.txt --title "..."` to record text a human transcribed;
the record keeps the source path and its SHA-256 digest.

Turn the captured issue into prompts:

```powershell
mailman build-prompts RUN_ID --verification "python -m unittest discover -s tests"
```

This writes `primary-task.md` and `reviewer-task.md` into the run directory, and
`mailman orchestrate` uses them when no prompt is passed. Both prompts state the
base commit, the verification command Mailman runs itself, and the rule that an
agent's own exit code proves nothing.

Install the target repository's dependencies:

```powershell
mailman prepare-environment RUN_ID --plan .\plans\python.json
```

A plan is a JSON file with `schema_version` 1 and a list of named steps. Each
step is a command list that runs without a shell, with `{environment}`,
`{workspace}`, and `{run}` expanded. The environment lives in the run directory
rather than the checkout, because the primary agent has to start from a clean
workspace at the base commit. Preparation that changes the workspace fails with
that reason instead of surfacing later as a refused orchestration. What it
compares is the workspace before and after, not whether the workspace is clean,
so a finished run whose workspace holds its own candidate can still rebuild its
environment. The primary role keeps its own cleanliness requirement.

```json
{
  "schema_version": 1,
  "steps": [
    {
      "name": "create-virtualenv",
      "command": ["python", "-m", "venv", "{environment}"],
      "working_directory": "run"
    },
    {
      "name": "install-target",
      "command": ["{environment}/Scripts/pip.exe", "install", "-e", "."]
    }
  ],
  "register": [
    {"name": "python", "executable": "{environment}/Scripts/python.exe"}
  ]
}
```

Each `register` entry is probed and digest-pinned like `probe-tool`, so the
prepared interpreter is the one the agents are told to use. `{environment}` also
expands inside a `verify` or `orchestrate` command, which lets verification run
against the prepared interpreter instead of the host's.

Mailman writes live run data under `.mailman/`, which Git ignores. Capture a verification command with:

```powershell
mailman verify RUN_ID -- python -m unittest discover -s tests -v
```

The command runs without a shell, has a timeout, and records its exit code, duration, and redacted output. `mailman export-patch` is what turns a finished run into a shareable artifact. Do not commit `.mailman/` by force.

Register a runtime before an agent run:

```powershell
$pythonPath = (Get-Command python).Source
mailman probe-tool RUN_ID --name python --executable $pythonPath
```

The probe records the resolved path, version result, and SHA-256 digest in the private run directory. Mailman adds verified tool paths to the saved agent prompt and refuses to use a binary whose digest changed after probing. Host verification is still authoritative because a host-accessible executable may be unavailable inside an agent sandbox.

Run one configured agent against an already prepared Git workspace:

```powershell
mailman run-agent RUN_ID `
  --role primary `
  --prompt .mailman\runs\RUN_ID\primary-prompt.md `
  --timeout 3600
```

`--workspace` defaults to the workspace `prepare-workspace` wrote for the run,
`.mailman\runs\RUN_ID\workspace`. Pass it only for a workspace somewhere else.

Mailman checks that a primary workspace is clean and exactly at the run's base commit. A reviewer workspace may contain uncommitted changes or candidate commits descended from that base. Mailman saves the exact prompt, including registered tool paths, then sends it through stdin. It records the process result and leaves workflow status unchanged. A zero process exit does not prove that the patch is correct. Review and independent verification remain separate gates.

Run the bounded primary and reviewer loop:

```powershell
mailman orchestrate RUN_ID `
  --primary-prompt .\prompts\primary.md `
  --reviewer-prompt .\prompts\reviewer.md `
  --agent-timeout 3600 `
  -- python -m unittest discover -s tests
```

The loop runs the primary agent, verifies the result itself, runs the reviewer,
and reads one `MAILMAN-VERDICT: APPROVE` or `MAILMAN-VERDICT: REVISE` line from
the review report. It allows at most one revision, verifies again after
approval, and only then reaches `READY_FOR_HUMAN_REVIEW`. A verification that
fails after a primary stage spends that same single revision: the agent is
handed the failing command and its output and gets one attempt to fix it.
An `APPROVE` also requires the reviewer to have written
`MAILMAN-VERIFICATION: RAN`, meaning it ran the run's verification command
itself and saw it finish. `BLOCKED` is the honest answer when a sandbox refused
to start the interpreter, and it carries no penalty, but it cannot accompany an
approval: that reviewer read the candidate rather than checking it, and the loop
must not report a two-agent check it did not get. A missing claim blocks the
same way a missing verdict does, and a claim of `RAN` from a reviewer whose
transcript shows no command at all is refused as a contradiction. A `REVISE`
from a blocked reviewer still counts, since a finding from a careful read is
worth acting on.

Counting commands alone does not answer this, which is why the reviewer is asked
outright. In the run that started this, the Codex reviewer ran three commands:
two file reads that succeeded and one `pytest` that exited 1. It then said in
prose that it made no test-pass claim, and approved. Every other ending,
including a missing or contradictory verdict, is `BLOCKED`. The command exits
`0` only for a run that is ready for a human, and writes each step to
`orchestration.json`. See [the orchestration decision](docs/decisions/0004-bounded-orchestration.md)
for the reasoning.

Claude's turn budget defaults to 120 (`--max-turns`) and is recorded with every
execution. Thirty, the earlier default, never once finished an external target:
one run spent all thirty on an unfamiliar codebase and wrote no report. When an
agent stops at its limit, the blocking message says so and names the budget it
hit, instead of reporting only a missing report.

A Codex run can also name how hard the model should think:

```powershell
mailman run-agent RUN_ID --role reviewer --model gpt-5.6-luna --reasoning-effort max
```

The effort is validated against the CLI's own catalog before launch and stored
on the execution record, because a review at `max` and one at the default are
not the same evidence.

Each execution record stores the model the CLI itself reported using, next to
the one the run requested. Claude names it in its init event; Codex names none,
which the record says as `not reported` rather than as a null that could mean
either unset or unknown.

Every execution record also lists the instruction sources that were in effect:
the operator's own `CLAUDE.md`, `AGENTS.md`, settings, and skill files, each with
a SHA-256 digest and whether Mailman suppressed it. Neither CLI can be told to
ignore all of them, so a run that is affected by machine-local text at least says
which text, and the review page reports how many were read.

Agent executables are resolved at launch. Register one for a run with
`mailman probe-tool RUN_ID --name claude --executable PATH` when it is not on
`PATH`, or when a run must be pinned to an exact binary.

Review a finished run as one page:

```powershell
mailman review RUN_ID
```

This writes `review.html` into the run directory and opens it. The page leads
with the decision a human has to make: run status, reviewer verdict, and whether
Mailman's own gate passed, then the diff, then the evidence behind it. It is a
single file with no network dependency, so it opens from disk anywhere. Pass
`--output` to write it elsewhere and `--no-open` to write it without a browser.
`DESIGN.md` records the visual language it uses.

While the loop runs it prints every command, edit, and message the agent
produces, and appends the same lines to `agent-executions/ROLE-live.log` in the
run directory. Read what a run did, during or after it:

```powershell
mailman show                 # every recorded run, with its status and agents
mailman show RUN_ID          # timeline, agent transcript, and reports
mailman show RUN_ID --full   # with the message bodies and command output
```

The transcript is rebuilt from evidence already on disk, so runs recorded
before this existed are readable too. See
[the observability decision](docs/decisions/0008-observable-runs.md).

Draft a retrospective for a finished run:

```powershell
mailman retrospective RUN_ID
```

The command reads the run directory and writes `retrospective.json` and
`retrospective.md` beside the rest of the run evidence. It seeds only what
Mailman observed, a failed verification, an agent that exited zero without a
report, a reviewer verdict of `REVISE`, and leaves twelve questions empty for a
person to answer. It refuses to overwrite an existing retrospective without
`--force`. Lessons reach the reusable skill only through the registry in
[`knowledge/`](knowledge/README.md). See
[the knowledge flywheel decision](docs/decisions/0005-knowledge-flywheel.md).
Write the human review package for a finished run:

```powershell
mailman export-patch RUN_ID
```

This produces `changes.diff`, `summary.md`, `pull-request.md`, and `export.json`
in the run's `export` directory. The diff covers new files as well as edited
ones: untracked files that Git does not ignore (a changelog fragment, a new
test) are included without `git add`, while ignored files are left out. Nothing
in Mailman deletes an untracked file from the workspace. The diff is never
rewritten: a diff matching a credential pattern stops the
export instead of being silently redacted. The command refuses a run that is not
`READY_FOR_HUMAN_REVIEW` unless `--allow-unfinished` is passed, which is how a
`BLOCKED` run's partial work gets read. Nothing is pushed, and the pull request
text is a draft for a human to accept, edit, or discard.

The diff is always taken against the run's pinned base commit, so the export
refuses a workspace whose HEAD no longer descends from that base, or whose
history since the base includes commits `origin` already has (a candidate
rebased onto newer upstream). Rebuild the branch on the base and cherry-pick the
candidate's own commits, or start a new run at the new base.

A run refuses to start against an issue somebody else has already claimed:

```powershell
mailman check-target RUN_ID
```

It exits non-zero when no duplicate search is recorded, when nothing is recorded
about how the target hands out work, when nobody has read the issue's own
comments, when no reproduction is recorded, when the reported bug did not
reproduce at the base commit, when a pull request is open against the issue,
when a pull request against it was merged, when somebody has claimed the issue
in a comment, or when closed attempts have not been acknowledged.
`mailman orchestrate` runs the same check first and blocks the run rather than
spending two agents on a target that was never worth having.

Prior attempts are read three ways, because a row's state changes what it means.
An open pull request refuses outright and no flag overrides it. A merged one
refuses under the same `already-fixed-upstream` code `prepare-submission` uses,
and no flag overrides that either: nobody rejected it, it is what the repository
ships. Only genuinely closed attempts are acknowledgeable, and those usually
mean maintainers rejected the approach rather than the code, so read them, then
pass `--acknowledge-prior-attempts`.

Judge a repository before any run is spent on it:

```powershell
mailman screen-target OWNER/REPO
```

The gates run in the order a candidate actually dies in. Freshness runs first
because it kills most of them for two API calls. Stars run last because they
have never changed a decision: `OpenBB-finance/OpenBB` has 72.6k of them and has
merged nothing from outside in six weeks.

1. **Provenance.** Reported first, computed after freshness because it reuses
   the author count freshness already paid for. Every other gate asks whether a
   target is worth a run. This one asks whether its code should execute on the
   host at all, because `prepare-environment` runs the target's build back end
   and verification imports its `conftest.py`, both as you. It passes a
   repository a year old with 500 stars, or one with ten outside authors in
   ninety days, and refuses a fork outright. `pmorissette/ffn` passes on the
   author route, `pydantic/pydantic-ai` on both. It is not a sandbox and does
   not pretend to be one: a hostile `setup.py` in a repository that clears this
   gate still runs. The gate is the decision not to point pip at a stranger.
2. **Freshness.** Outside human merges in the window (`--window-days`,
   default 45), bots excluded by account
   type and by name. Fails when nobody outside has merged, when one person wrote
   every outside merge in ninety days, when one person wrote 80% of them, or
   when every merge inside the window is by one author who wrote 35% or more of
   the ninety-day merges and there are enough of those to mean anything. That
   last one is `freqtrade/freqtrade`, whose three merges in fourteen days were
   all by the same recurring collaborator. The line names the authors it counted
   and the bots it excluded, so a pass resting on one person says whose merges
   it counted.
3. **CI.** A workflow that runs a test suite, not only publish and lint. The
   pattern is deliberately wide, since a false negative here rejects a good
   candidate: `ccxt/ccxt` runs its Python suite as `npm run test-base-rest-py`.
4. **Pure Python.** Fails on a Cython or Rust build, which this host has no
   compiler for, and on a repository where Python is a minority of the source
   and may be generated from the majority language. Extensions are not the only
   way a compiler gets in: it also reads `[build-system].requires`, because
   `pmorissette/bt` is 100% Python by GitHub's count and compiles `bt/core.py`
   at install time. When the compiler builds only the wheel, the gate passes and
   names the `source-tree` plan in `examples/environment-plans/`, which installs
   the dependencies and puts the workspace on the path without installing the
   package.
5. **Policy.** Reads the contributing guide for several separate rules, because
   a project can permit the code and still refuse the prose. A ban on
   AI-assisted code fails the gate, whether it is written as a rule ("no
   AI-generated code") or as an outcome ("we won't review AI-generated PRs").
   A rule requiring the author's own words in descriptions, or commits under a
   human account, passes it and is recorded with the sentence that said so. So
   does a rule requiring a maintainer to have answered the issue before a pull
   request exists, which `prescreen` then enforces per issue under
   `no-maintainer-reply`. Matched narrowly on purpose, because "AI" appears in
   every model library's guide.
6. **Saturation.** How many unassigned open issues have no open pull request
   naming them, and how old they are. Age is capped by `--issue-window-days`,
   default 730, which is not the merge window and must not be set from it. A
   fortnight's cap read a normal three-week backlog as a closed door and
   rejected eighteen repositories that failed nothing else; a 90-day cap then
   cut away the old, maintainer-acknowledged bugs nobody else is racing for.
   Whether an old bug is still real is decided by `reproduce`, not here. A pass prints the
   workable issues as a ranked shortlist, and `--json` prints the same rows:
   `maintainer-invited` first, then `recent`, then `no-linked-pr`, each row
   naming the reasons it holds. `mailman/procedure.md` says what the codes
   mean and why the order is that one.
7. **Direct push.** What share of recent default-branch commits arrived outside
   a pull request. Warns above 0.5 and blocks nothing: a maintainer who pushes
   his own fixes will write a one-line change faster than he will review one,
   which is what closed our correct `pdm-project/pdm` pull request. `prescreen`
   is where the share meets the estimated size of the fix and refuses.
8. **Stars.** Reported, never decisive.

Every gate prints its numbers next to the threshold that judged them, and the
verdict is written to `screens/OWNER__REPO.json` under the data root so a
rejected candidate is not screened twice. Pass `--refresh` to re-read one. The
command exits `0` for a repository worth a run and `1` for a rejected one.

The screen does not judge assignment protocol; that is `target-intel`, one level
down, once a run exists.

Read who has already claimed the issue, in the issue's own comments:

```powershell
mailman claims RUN_ID
```

Every other prior-art gate reads pull requests, which misses the earlier and
more common form: somebody saying "I'd like to work on this" and not having
opened one yet. On `openai/openai-agents-python` #4775 the duplicate search was
empty and `check-target` called the target unclaimed while the second comment
was a claim with a three-point scope plan under it.

The command records `claims.json` and tells three states apart. A GitHub
assignee refuses outright. A maintainer answering a claim by handing the work
over refuses outright too, because that is the assignee field written in prose.
An offer nobody answered is worth a human reading rather than a hard stop, so it
is the one state `--acknowledge-claims` clears; `--acknowledge-prior-attempts`
does not, because they answer different questions. A comment that only asks
after the bug is not a claim, and neither is "PRs welcome". The comments are
read for this judgement alone and never written into `issue.md`, which is the
same rule that keeps a merged pull request's diff out of an agent's prompt.

Read how the target actually hands out and merges outside work, before a run is
spent on it:

```powershell
mailman target-intel RUN_ID
```

It counts outside merges by human accounts only, subtracts the open issues that
an open or merged pull request already references, quotes the rules a bot
enforces from the bot's own comments, and traces the most recent outside merges
back to the threads that won them, with the winning author's comments marked. It
reports counts next to their denominators rather than verdicts, and it does not
choose the target. `check-target` refuses without the record, and
`--acknowledge-prior-attempts` does not clear that refusal. See
[the target intel decision](docs/decisions/0009-target-intel.md).

Then prove the bug is still there, after `prepare-environment` and before any
agent runs:

```powershell
mailman reproduce RUN_ID -- {environment}\Scripts\python.exe -m pytest tests/test_x.py
```

The command runs in the prepared workspace at the base commit, records
`reproduction.json` beside the run's other evidence, and exits non-zero when the
reported behaviour did not happen. By default the bug is a command that fails.
Where a fixed and an unfixed tree both fail and differ only in what they print,
say so with `--expect-output`, repeatable, and `--forbid-output`; where the bug
has a specific exit code, `--expect-exit-code`. A timeout is recorded as a
timeout, never as a reproduction.

Where the issue has no runnable reproducer, record the reading instead:

```powershell
mailman reproduce RUN_ID --not-machine-reproducible --note "the report is a screenshot"
```

That warns on every later `check-target` rather than blocking, which is what a
human reading is worth. A bug that no longer reproduces blocks outright and no
flag overrides it: the right response is to abandon the run.

This gate exists because run `20260903T045152Z-369e77` passed every other one.
pytest-dev/pytest #14964 was a precise, same-day, unclaimed regression report,
the environment built in four steps, and the bug had already been fixed by a
commit that landed after the 9.1.1 tag. Only a hand-built reproduction caught
it, after the cost had been paid. See
[issue #37](https://github.com/wolfgang-aura/Mailman/issues/37).

Before running anything, find out what has already been tried:

```powershell
mailman duplicate-search RUN_ID --query "RaisesGroup check"
mailman prior-art RUN_ID
```

`duplicate-search` tries three methods against the target's pull requests and
issues, runs all of them, and unions what they return. Two use GitHub's search
index; the third lists every open item and matches locally on the query terms
and the issue number, in the title, body, and branch name. That third method is
the one that counts. GitHub's index refuses some repositories outright,
`encode/starlette` among them, and `gh pr list --search` there returns nothing
even for a single token four open titles contain. The record carries `complete`,
which is false when the listing failed, and `prepare-submission` refuses to
clear a run on a search that did not complete.

Not every match is a duplicate. A row blocks outright when it names the run's
issue or when GitHub's index returned it, because the index ANDs every query
term. A row the local matcher found on one shared word is recorded as a
candidate instead, and `prepare-submission` holds the run until a human has read
those and said so:

```powershell
mailman acknowledge-duplicates RUN_ID --note "read all four, none touch the broker"
```

The acknowledgement pins the exact rows it covers. A later search that turns up
anything new blocks again, so it cannot become a standing waiver. Nothing here
can tell a topic overlap from a duplicate, and the split says which judgement
the harness is making and which one it is handing to you.

This second gate was added after the first one over-corrected. Against
`kernc/backtesting.py` #939 the repaired search recorded twenty-two matches,
including the run's own issue and eighteen open issues that shared the word
"price". None was a duplicate. See
[issue #31](https://github.com/wolfgang-aura/Mailman/issues/31).

`check-target` also reads the strong rows in `duplicate-search.json` directly.
It does not wait for `prior-art` to be collected before refusing an open or
merged match, because the search has already answered the only question that
matters for starting: is somebody else already on this? `prior-art` remains
the richer context for prompts, not the copy that makes the live-state gate
work. A related closed pull request also stops the run until `prior-art` has
been collected and a person has acknowledged reading it.

This gate was added after it failed. On 2026-09-03 a finished run against
`encode/starlette` #3458 was cleared for filing while four open pull requests
already fixed that issue, three touching the same two files. Every search method
had either errored or matched nothing, and the record still said `success`. See
[issue #30](https://github.com/wolfgang-aura/Mailman/issues/30).

`prior-art` then reads each earlier pull request and writes
`prior-art.md`, which `build-prompts` folds into both agent prompts: what each
attempt claimed, which files it touched, and what a maintainer said when closing
it. A merged pull request's body and files are withheld, because handing an
agent the accepted fix measures nothing. A closed one is the opposite case: on
`pytest-dev/pytest` #14324, three attempts were closed before Mailman ever ran,
one of them with the comment "Closing as unattended undisclosed ai".

Check a finished run against the target project's own contribution policy:

```powershell
mailman prepare-submission RUN_ID --policy examples/target-policies/pytest.json
```

This writes `pull-request.md`, `accountability.md`, and `submission.json` in the
run's `submission` directory, and exits non-zero when anything blocks. It reads
the diff for noise a maintainer would see first, whitespace-only hunks and
trailing-newline changes among them, and it checks the target's own rules:
disclosure, the trailer form that project wants or forbids, a required linked
issue, a mandatory duplicate search, and its changelog convention. A policy
whose stance is `unknown` blocks, because an unread policy must not behave like
a permissive one. See
[the submission preparation decision](docs/decisions/0007-submission-preparation.md)
and [the shipped policies](examples/target-policies/README.md).

The draft it writes follows [the pull request standard](docs/pull-request-standard.md),
which covers the step Mailman does not automate: how a person turns the patch
package into a pull request a maintainer wants to read.

Once the final body is written to a file, hand it over:

```powershell
mailman handoff RUN_ID --body .mailman\drafts\slug.md --repo OWNER/REPO `
  --head Mailman-Fork:BRANCH --base master --title "..."
```

This prints the whole body immediately above the one `gh` command that posts it,
in a block the two cannot be separated from each other, and records the body's
SHA-256. The command it emits reads the body with `--body-file`, so the bytes
that were previewed are the bytes that get posted, and it is prefixed with
`mailman handoff-check RUN_ID`, which re-hashes the file and exits non-zero once
it has changed since the preview. An edit made after the last preview cannot
reach GitHub without a second read. An issue comment is recorded apart from the
pull request, so its block names `handoff-check RUN_ID --comment` (or
`--offer` for an ask-first offer) and never replaces the pull request's record.

`handoff-check` also refuses when the run's prior-art evidence has gone stale.
`mailman duplicate-search` runs once, at run time; publishing happens whenever a
human gets to it. Run `20260903T052426Z-ad8196` finished clean against
`encode/starlette` and was overtaken by a byte-identical pull request 94 minutes
later, and by a second one that evening. So a duplicate search or claims check
older than an hour, one that failed, or one that covered a different repository,
stops the publish and names the commands that refresh it. See
[issue #41](https://github.com/wolfgang-aura/Mailman/issues/41).

`handoff` also exits non-zero, naming the line, when the body makes a
first-person claim the poster alone can make true â€” "I have read, tested, and
take responsibility for every line of it". Only the person whose name goes on
the pull request can decide whether that sentence is true.

This exists because it once was not. On 2026-09-04 a body carrying exactly that
sentence was posted by someone who had not read it, because the preview lived in
prose and in an agent's memory rather than in the harness. See
[issue #47](https://github.com/wolfgang-aura/Mailman/issues/47).

`mailman contributions` exits 1 while a ready submission has no provenance,
because a filed pull request may be missing from the ledger. An `ABANDONED` run
is skipped. A ready run that was never filed is recorded once with
`mailman provenance RUN_ID --not-filed REASON` and leaves the list
([issue #132](https://github.com/wolfgang-aura/Mailman/issues/132)).

Once `mailman provenance` records a run's pull request as closed, or names the
pull request that superseded it with `--superseded-by`, the case is over and
`handoff` refuses anything aimed at the issue, our pull request or the
superseding one; `handoff-check` re-reads provenance at publish time, so a case
that closes after the preview stops there too. One courtesy reply may still go
out with `--closing-reply`, to one thread, once. Independently of the run's
state, a comment aimed at a pull request somebody else opened is refused: the
harness writes to its own issue and its own pull request, nowhere else. A reply
over 120 words gets a length warning in the block. On 2026-09-10
python/mypy#21961 was closed in favour of #21967; a 158-word review-style
comment went to #21967 twelve seconds before the close and a 184-word one to
#21961, each linking the other, and the author of #21967 asked for the activity
to stop. See
[the run record](docs/runs/0010-mypy-21961-superseded.md) and
[issue #87](https://github.com/wolfgang-aura/Mailman/issues/87).

Before that, `handoff-check` refuses a pull request whose issue the claims
check found closed, and `handoff` flags an issue reported from outside the
project that no maintainer has answered. pdm#3884 was filed nine hours after
its maintainer closed the issue, with the state already in `claims.json`;
pytest#14993 was filed on a thirteen-hour-old outside report whose premise the
reporter later withdrew. Both closed without a word. See
[the two silent closes](docs/runs/0011-pdm-3884-pytest-14993-silent-closes.md)
and [issue #88](https://github.com/wolfgang-aura/Mailman/issues/88).

That warning went to a terminal, not a page. skfolio#316 was filed on a
four-day-old outside report with no maintainer reply, from a packet that said
zero questions, and closed in sixteen minutes as a design choice. Now
`decision --init` seeds a blocking question on such a run and `decision`
refuses a file without it. See
[0012](docs/runs/0012-skfolio-316-untriaged-closed-as-design.md).

## Human boundary

Mailman may eventually prepare branches, patches, and pull request text. It must not push, open a pull request, comment on an issue, or otherwise change an upstream project without a separate human approval step.

## Project status

The loop has run end to end against a repository this project does not own: [the first external issue](docs/runs/0004-first-external-issue.md), from an issue URL to an exported patch with no hand-written prompt. The first patch a maintainer merged upstream is [the ffn merge record](docs/runs/0009-ffn-330-first-merge.md). The second, merged as filed from a user-owned fork, is [the securo merge record](docs/runs/0013-securo-875-second-merge.md). The third, merged after a maintainer's change request and one revision, is [the edgartools merge record](docs/runs/0014-edgartools-1329-third-merge.md). The fourth, filed after the maintainer answered an offer on the issue, is [the second edgartools merge record](docs/runs/0015-edgartools-1365-fourth-merge.md). The fifth, reworked and merged by the maintainers on top of our commits, is [the openai-agents-python merge record](docs/runs/0016-openai-agents-python-4890-fifth-merge.md). The sixth, seventh and eighth are [the nilearn merge record](docs/runs/0017-nilearn-6611-sixth-merge.md), [the nicegui merge record](docs/runs/0018-nicegui-6345-seventh-merge.md) and [the second securo merge record](docs/runs/0019-securo-1039-eighth-merge.md). The ninth, which failed the target's CI until the maintainer repaired it on top of our commit, is [the third edgartools merge record](docs/runs/0020-edgartools-1386-ninth-merge.md). The tenth, a one-line fix the reporting maintainer had proposed on the issue, is [the PyPSA merge record](docs/runs/0021-pypsa-1958-tenth-merge.md). The eleventh, a one-line default-value fix that merged over three flaky checks, is [the solara merge record](docs/runs/0023-solara-1215-eleventh-merge.md). The twelfth, a rejected empty filter value that the maintainer merged within three hours after updating the branch himself, is [the semantica merge record](docs/runs/0024-semantica-1869-twelfth-merge.md). The thirteenth, a registry entry for one BIC that the maintainer merged four days after filing without a review, is [the schwifty merge record](docs/runs/0025-schwifty-318-thirteenth-merge.md). The fourteenth, a worker-install cache fix that desertaxle approved and merged six days after filing, is [the prefect merge record](docs/runs/0026-prefect-23237-fourteenth-merge.md). The fifteenth, an empty-setting error that JOJ0 approved after one wording suggestion and the maintainers merged four days later, is [the beets merge record](docs/runs/0027-beets-7065-fifteenth-merge.md). The sixteenth, a mypy plugin crash on a forward-referenced type variable bound that sobolevn approved after one test rework and merged the day it was filed, is [the django-stubs merge record](docs/runs/0028-django-stubs-3685-sixteenth-merge.md). The seventeenth, a malformed redirect-URI port that crashed RP-Initiated Logout and that dopry merged as filed after two test-depth revisions, is [the django-oauth-toolkit merge record](docs/runs/0029-django-oauth-toolkit-1927-seventeenth-merge.md). The eighteenth, a pylint false positive that Pierre-Sassoulas narrowed with two commits of his own, is [the pylint merge record](docs/runs/0030-pylint-11517-eighteenth-merge.md). The nineteenth, a raw comment inside inline HTML that waylan merged after two merges of `master`, is [the Python-Markdown merge record](docs/runs/0031-markdown-1648-nineteenth-merge.md). The twentieth, a pyright variance fix that schloerke merged after a trade-off comment and a documented answer, is [the py-shiny merge record](docs/runs/0032-py-shiny-2511-twentieth-merge.md). The twenty-first, a docformatter blank-line fix merged with no review two days after filing, is [the docformatter merge record](docs/runs/0033-docformatter-393-twenty-first-merge.md). The twenty-second, a python-markdown2 ReDoS fix merged six days after filing, is [the markdown2 merge record](docs/runs/0034-markdown2-732-twenty-second-merge.md). The twenty-third, a paramiko floor raise that wowi42 approved and merged as filed, is [the pyinfra merge record](docs/runs/0035-pyinfra-1992-twenty-third-merge.md). The twenty-fourth, a test-environment leak that caronc closed further with one commit of his own before merging, is [the apprise merge record](docs/runs/0036-apprise-1775-twenty-fourth-merge.md). The twenty-fifth, a `--lf --snapshot-update` fix that noahnu narrowed with one commit of his own, is [the syrupy merge record](docs/runs/0037-syrupy-1257-twenty-fifth-merge.md). The twenty-sixth, a lone key signature in a braille keyboard heading that mscuthbert merged as filed within 18 hours, is [the music21 merge record](docs/runs/0038-music21-2087-twenty-sixth-merge.md). The twenty-seventh, a `TArray` member of a split `std::vector` that ariostas merged after a testdata release and a test rework, is [the uproot5 merge record](docs/runs/0041-uproot5-1741-twenty-seventh-merge.md). The twenty-eighth, a constant parameter synced with the URL that philippjfr approved and merged within 11 hours of filing, is [the panel merge record](docs/runs/0042-panel-8902-twenty-eighth-merge.md). A one-line regex fix for the CLI's `rich` fallback, approved and merged by rytilahti 38 hours after filing with no revision, is [the python-kasa merge record](docs/runs/0043-python-kasa-1807-merge.md). A `.xyz` reader mapping that banesullivan approved and merged 23 days after filing, once two merges of `main` and a snapshot test were done, is [the pyvista merge record](docs/runs/0044-pyvista-9377-merge.md). A `robots.txt` size cap that adbar merged as filed 54 hours after filing, with no review, is [the trafilatura merge record](docs/runs/0045-trafilatura-1036-merge.md). A status-API export that meejah approved on the first review and merged eight days after filing is [the magic-wormhole merge record](docs/runs/0046-magic-wormhole-746-merge.md). Another merged with only a maintainer's branch update: [the beets merge record](docs/runs/0047-beets-7119-merge.md). A union-to-Arrow length fix that ianna approved, then extended with a test of her own and merged five weeks after filing: [the awkward merge record](docs/runs/0049-awkward-4398-merge.md). A batched-request debug toolbar fix that bellini666 merged after we addressed two Sourcery findings he asked about: [the strawberry-django merge record](docs/runs/0050-strawberry-django-971-merge.md). A ClickHouse error-swallowing fix that mday-io merged after a test consolidation and a DCO sign-off: [the sqlmesh merge record](docs/runs/0052-sqlmesh-6105-merge.md). A Windows Prefetch cleaner that now keeps the past week's files, which az0 squash-merged as filed ten weeks after filing: [the bleachbit merge record](docs/runs/0054-bleachbit-2397-merge.md). The revision cycle and a `BLOCKED` ending have live evidence too, in [the revision and blocking record](docs/runs/0005-revision-and-blocking-paths.md). Every run record keeps what went wrong, including the runs that failed. See [SOURCE_OF_TRUTH.md](SOURCE_OF_TRUTH.md) for verified environment facts and [ROADMAP.md](ROADMAP.md) for the next thin slice.

## License

Apache-2.0. See [LICENSE](LICENSE).
