# 0053. pdm #3883, closed by us

Date: filed 2026-09-08 18:20 UTC, closed 2026-12-01 01:19 UTC. Private run
`20260907T223142Z-91e3e8`. Sanitized from local evidence and the public pull
request thread.

The operator approved closing [#3883](https://github.com/pdm-project/pdm/pull/3883).
It had no comment and no review.

## Target and defect

`pdm-project/pdm`, issue [3753](https://github.com/pdm-project/pdm/issues/3753): no way to stop PDM selecting
or installing its managed Python interpreters. The patch added a setting that
gated both.

## What happened

| Date (UTC) | Event |
| --- | --- |
| 2026-09-08 | #3883 filed |
| 2026-11-09 | pdm's `AGENTS.md` gains "Human Attestation (Required for All PRs)": a person reviews the full diff and attests in the description, and an assistant may not write or check that attestation (`f77a5c5b`) |
| 2026-11-30 | frostming merges their own [#4044](https://github.com/pdm-project/pdm/pull/4044), adding `python.auto_install`. It covers the install half of ours. Issue 3753 stays open |
| 2026-12-01 | pr-followup finds the row `dirty`. We close the pull request |

## What the harness did

| Stage | Result |
| --- | --- |
| Policy screen | The rule did not exist at filing. The screen also had no pattern for it afterwards |
| Follow-up | Main merged locally (`c9b6cf56`), never tested or pushed |
| Close | `mailman provenance` recorded `CLOSED` once the workspace was reset to the pushed head |

## Lessons

- **A required attestation is a closed repository for us.** The operator does
  not review diffs. The screen now fails the `policy` gate for that rule
  (Mailman #523).
- **Policies change under an open pull request.** `hunt watch` reads our pull
  request, not the target's rules or overlapping merges (Mailman #521).
- The selection half of 3753, excluding managed interpreters from discovery,
  is dropped with the close.
