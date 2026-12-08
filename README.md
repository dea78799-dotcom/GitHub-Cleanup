# GitHub Cleanup

A manually dispatched GitHub Actions utility that keeps the **5 newest workflow runs globally** across repositories owned by `dea78799-dotcom`.

## Safety model

- Default mode is **Dry Run**. It only lists what would be deleted.
- Deletion requires selecting `delete` and entering the exact confirmation phrase `DELETE_OLD_RUNS`.
- Only workflow runs with `status: completed` and outside the global newest five are deleted.
- Queued, waiting, pending, requested, and in-progress runs are never deleted.
- Deleting a workflow run also deletes its associated Actions artifacts and logs.
- The script never calls Actions cache endpoints. Actions caches are preserved.
- Repository contents, commits, branches, releases, secrets, variables, and security settings are not modified.
- The global keep-five set is refreshed every 100 deletion candidates; each candidate is also re-fetched and checked immediately before deletion.
- Deletion is capped at 1,000 runs per dispatch to stay within GitHub API rate limits. If more candidates remain, run a new Dry Run and then a newly confirmed Delete batch.
- Any API or permission error stops the run rather than silently treating an incomplete scan as safe.

The global ranking uses each run's `created_at` timestamp, not per-repository counts.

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

Run the cleanup when other repositories' workflows are idle. The script takes a fresh global snapshot before deletion, refreshes the global keep-five set every 100 candidates, and rechecks each candidate's current status immediately before deleting it. Each dispatch deletes at most 1,000 runs; repeat Dry Run and confirmed Delete batches until no candidates remain.

## Scope

The workflow scans repositories returned by GitHub's authenticated `/user/repos?affiliation=owner` endpoint. It does not scan repositories where the account is only a collaborator or organization member.

## Local tests

Run:

```bash
python -m unittest discover -s tests -v
```
