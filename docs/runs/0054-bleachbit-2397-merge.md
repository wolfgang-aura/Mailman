# 0054. bleachbit #2397, merged upstream

Date: filed 2026-10-06 07:26 UTC, merged 2026-12-16 04:32 UTC. Private run
`20261006T025056Z-c00cc5`. Sanitized from local evidence and the public pull
request thread.

Merged as pull request [#2397](https://github.com/bleachbit/bleachbit/pull/2397),
squash commit `24de201`, ten weeks after filing, by az0.

## Target and defect

The Windows Prefetch cleaner deleted every `.pf` file, including ones Windows
had written minutes earlier (issue 2286). The patch changes
`bleachbit/Cleaner.py` to skip files modified in the last 7 days and to keep a
file whose age cannot be read, and adds one test to `tests/TestCleaner.py`.

## What the harness did

| Stage | Result |
| --- | --- |
| Reproduction | A script against a temporary `windir` failed at base and passed with the candidate |
| Review | `REVISE` (add a test), then `APPROVE` |
| Filing | 2026-10-06, one commit (`07ce98f`) |
| Follow-up | None needed. A contributor's first read took it for a duplicate and they corrected themselves the next day |
| Merge | az0 squash-merged on 2026-12-16 with no review |

## What the maintainer changed

Nothing. The squash commit's diff matches ours.

## Lessons

- A hard-coded rule the maintainer had already agreed to on the issue needed no
  revision, but still waited ten weeks.
- After the merge, on 2026-12-17, a contributor asked whether 7 days should be
  longer and az0 wrote that there is a case for 14. Neither asked us for a
  change.
