# GitHub Cleanup

A GitHub Actions utility that keeps the **5 newest workflow runs globally** across repositories owned by `dea78799-dotcom`. It supports guarded manual cleanup and scheduled cleanup every five hours.

## Safety model

- Default manual mode is **Dry Run**. It only lists what would be deleted.
- A scheduled run starts every five hours (UTC) and is explicitly mapped to `scheduled-delete`; manual deletion still requires the exact confirmation phrase.
- Deletion requires selecting `delete` and entering the exact confirmation phrase `DELETE_OLD_RUNS`.
- Only workflow runs with `status: completed` and outside the global newest five are deleted.
- Queued, waiting, pending, requested, and in-progress runs are never deleted.
- Deleting a workflow run also deletes its associated Actions artifacts and logs.
- The script never calls Actions cache endpoints. Actions caches are preserved.
- Repository contents, commits, branches, releases, secrets, variables, and security settings are not modified.
- The global keep-five set is refreshed every 100 deletion candidates; each candidate is also re-fetched and checked immediately before deletion.
- Repository workflow runs are scanned concurrently with 8 workers; global keep-set refreshes also use 8 workers.
- Deletion is capped at 1,000 candidates per dispatch. Candidates are revalidated/deleted concurrently with up to 5 workers after each global keep-five refresh. If candidates remain beyond the cap, the run is marked **PARTIAL SUCCESS** and exits successfully when every item in the capped batch was processed. This is not a claim that the entire cleanup is complete; run a new Dry Run before another confirmed Delete batch. API, permission, or unexpected processing errors still fail the workflow.
- A Delete dispatch takes one authoritative full snapshot instead of performing two consecutive full scans. Reports show a limited sample of candidates, not thousands of individual log lines.
- Any API or permission error stops the run rather than silently treating an incomplete scan as safe. A 404 for one individual candidate during its final recheck is treated as a safe skip because that run may already have disappeared; 404s during repository-wide inventory scans remain fatal.
- Scheduled runs are serialized by the workflow concurrency group and take a fresh full inventory before every batch. Each scheduled run processes at most 1,000 eligible runs. If more remain, the next scheduled run takes a new snapshot and continues. When no eligible completed runs remain, the scheduled run exits without deleting anything.

The global ranking uses each run's `created_at` timestamp, not per-repository counts.

## Automatic schedule

The workflow runs at `0 */5 * * *` (every five hours, UTC). GitHub may delay scheduled events during periods of high load. Scheduled runs use the repository secret `CLEANUP_TOKEN`, the same account-identity check, global newest-five rule, completed-only deletion rule, 1,000-run batch cap, and cache-preservation safeguards. The existing concurrency group prevents overlapping cleanup runs.

## One-time setup

1. Create a **fine-grained personal access token** for the account `dea78799-dotcom`.
2. Set repository access to **All repositories** owned by that account.
3. Grant:
   - **Actions: Read and write**
   - **Metadata: Read-only** (normally included automatically)
4. In this repository, open **Settings → Secrets and variables → Actions → New repository secret**.
5. Create a secret named `CLEANUP_TOKEN` and paste the token into GitHub's secret field. Never commit the token or send it in chat.

The token is used only by the workflow at runtime. It is not stored in this repository's files.

## Run

1. Open the **Actions** tab.
2. Select **GitHub Cleanup**.
3. Select **Run workflow**.
4. First run with `mode = dry-run`.
5. Review the run log. If the scan completed successfully and the list is correct, run again with:
   - `mode = delete`
   - `confirmation = DELETE_OLD_RUNS`

Run the cleanup when other repositories' workflows are idle. The script takes one authoritative global snapshot before deletion, scans repositories concurrently with eight workers, refreshes the global keep-five set every 100 candidates, and rechecks each candidate's current status immediately before deleting it. Each dispatch processes at most 1,000 candidates; up to five candidates are revalidated/deleted concurrently. A capped partial batch reports **PARTIAL SUCCESS** (green CI) only when all items in that batch were processed; it never reports the overall cleanup as complete. The automatic schedule repeats this bounded process every five hours until no eligible completed runs remain.

## Scope

The workflow scans repositories returned by GitHub's authenticated `/user/repos?affiliation=owner` endpoint. It does not scan repositories where the account is only a collaborator or organization member.

## Local tests

Run:

```bash
python -m unittest discover -s tests -v
```
