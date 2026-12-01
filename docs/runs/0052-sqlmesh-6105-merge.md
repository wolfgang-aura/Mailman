# 0052. SQLMesh #6105, merged upstream

Date: filed 2026-09-29 17:27 UTC, merged 2026-11-25 19:15 UTC. Private run
`20260929T152937Z-5a04ee`. Sanitized from local evidence and the public pull
request thread.

Merged as pull request [#6105](https://github.com/SQLMesh/sqlmesh/pull/6105),
merge commit `9c2ad4f`, about eight weeks after filing, by mday-io.

## Target and defect

The ClickHouse adapter's `_exchange_tables` swallowed every `DatabaseError`
except the `NOT_IMPLEMENTED` fallback (issue 6087), so a failed table swap
reported success over stale data. The patch changes
`sqlmesh/core/engine_adapter/clickhouse.py` and
`tests/core/engine_adapter/test_clickhouse.py`.

## What the harness did

| Stage | Result |
| --- | --- |
| Filing | 2026-09-29, one commit (`9e0a2a5`) |
| Review | mday-io found the fix correct on 2026-10-02 and asked for the tests to be consolidated into the overwrite-level one |
| Follow-up | Test-only commit pushed the same day; 35 tests passed locally |
| Second round | On 2026-11-24 mday-io asked for a DCO sign-off and a test plan matching the new tests. The operator force-pushed the signed-off rebase `3bca554` and the new description on 2026-11-25 |
| Merge | mday-io merged main into the branch (`d936f4e`) and merged the pull request on 2026-11-25 |

## What the maintainer changed

Only the merge of main into the branch before merging.

## Lessons

- The follow-up commit lacked the DCO sign-off the project requires and the
  description still named a deleted test. Both cost a second round after a
  seven-week wait. A follow-up push should re-check sign-off and the test plan
  the same way filing does.
- Recording the merge listed base-branch commits as ours (Mailman #522,
  filed 2026-12-01).
