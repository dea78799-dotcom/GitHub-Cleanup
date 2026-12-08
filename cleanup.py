#!/usr/bin/env python3
"""Safely retain the five newest GitHub Actions workflow runs globally."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API = "https://api.github.com"
API_VERSION = "2022-11-28"
OWNER = os.environ.get("GITHUB_OWNER", "dea78799-dotcom")
KEEP_COUNT = 5
PAGE_SIZE = 100
DELETE_BATCH_SIZE = 1000
RECHECK_EVERY = 100
MAX_DELETE_WORKERS = 5
CONFIRM_PHRASE = "DELETE_OLD_RUNS"


class GitHubAPIError(RuntimeError):
    pass


def api_request(path: str, method: str = "GET"):
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise GitHubAPIError("Missing GITHUB_TOKEN. Add the CLEANUP_TOKEN repository secret.")

    request = Request(
        API + path,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "GitHub-Cleanup/1.0",
        },
    )
    try:
        with urlopen(request, timeout=45) as response:
            if response.status == 204:
                return None
            body = response.read().decode("utf-8")
            return json.loads(body) if body else None
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        if method == "GET" and exc.code == 404:
            raise GitHubAPIError(f"GitHub returned 404 for {path}; refusing an incomplete scan.") from exc
        raise GitHubAPIError(f"GitHub API {method} {path} failed ({exc.code}): {detail}") from exc
    except (URLError, TimeoutError) as exc:
        raise GitHubAPIError(f"Network error for {method} {path}: {exc}") from exc


def paginated_array(path_builder, array_key: str):
    page = 1
    output = []
    while True:
        path = path_builder(page)
        payload = api_request(path)
        if not isinstance(payload, dict) or not isinstance(payload.get(array_key), list):
            raise GitHubAPIError(f"Unexpected response while reading {path}.")
        batch = payload[array_key]
        output.extend(batch)
        if len(batch) < PAGE_SIZE:
            return output
        page += 1
        if page > 1000:
            raise GitHubAPIError("Pagination safety limit reached; refusing an incomplete scan.")


def list_owned_repositories():
    query = urlencode({
        "affiliation": "owner",
        "per_page": PAGE_SIZE,
        "sort": "full_name",
        "direction": "asc",
    })
    # /user/repos returns a JSON array rather than an object.
    page = 1
    repositories = []
    while True:
        batch = api_request(f"/user/repos?{query}&page={page}")
        if not isinstance(batch, list):
            raise GitHubAPIError("Unexpected response while listing owned repositories.")
        for repo in batch:
            owner_login = (repo.get("owner") or {}).get("login", "")
            if owner_login.lower() != OWNER.lower():
                continue
            full_name = repo.get("full_name")
            if full_name:
                repositories.append(full_name)
        if len(batch) < PAGE_SIZE:
            break
        page += 1
        if page > 1000:
            raise GitHubAPIError("Repository pagination safety limit reached.")
    return sorted(set(repositories), key=str.lower)


def list_all_runs(repositories):
    all_runs = []
    for index, repository in enumerate(repositories, start=1):
        print(f"[SCAN] {index}/{len(repositories)} {repository}", flush=True)
        query = urlencode({"per_page": PAGE_SIZE})
        runs = paginated_array(
            lambda page, repo=repository: f"/repos/{repo}/actions/runs?{query}&page={page}",
            "workflow_runs",
        )
        for run in runs:
            created_at = run.get("created_at")
            run_id = run.get("id")
            if not created_at or not run_id:
                raise GitHubAPIError(f"Run record missing id/created_at in {repository}.")
            all_runs.append({
                "id": int(run_id),
                "repository": repository,
                "created_at": created_at,
                "status": run.get("status", ""),
                "name": run.get("name") or run.get("display_title") or "Unnamed workflow",
                "html_url": run.get("html_url", ""),
            })
    return all_runs


def list_recent_runs(repositories):
    """Fetch the newest 100 runs per repository for inexpensive global keep-set checks."""
    recent = []
    query = urlencode({"per_page": PAGE_SIZE, "page": 1})
    for repository in repositories:
        payload = api_request(f"/repos/{repository}/actions/runs?{query}")
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            raise GitHubAPIError(f"Unexpected response while refreshing recent runs for {repository}.")
        for run in payload["workflow_runs"]:
            if not run.get("created_at") or not run.get("id"):
                raise GitHubAPIError(f"Recent run record missing id/created_at in {repository}.")
            recent.append({
                "id": int(run["id"]),
                "repository": repository,
                "created_at": run["created_at"],
                "status": run.get("status", ""),
                "name": run.get("name") or run.get("display_title") or "Unnamed workflow",
                "html_url": run.get("html_url", ""),
            })
    return recent


def run_sort_key(run):
    # ISO-8601 UTC timestamps sort lexicographically; id breaks timestamp ties.
    return (run["created_at"], run["id"])


def build_plan(runs):
    ordered = sorted(runs, key=run_sort_key, reverse=True)
    keep = ordered[:KEEP_COUNT]
    outside = ordered[KEEP_COUNT:]
    deletable = [run for run in outside if run["status"] == "completed"]
    skipped = [run for run in outside if run["status"] != "completed"]
    return keep, deletable, skipped


def get_run(repository, run_id):
    return api_request(f"/repos/{repository}/actions/runs/{run_id}")


def batch_is_incomplete(total_candidates, processed_candidates):
    return processed_candidates < total_candidates


def delete_candidate(original, current_keep_ids):
    repository = original["repository"]
    run_id = original["id"]
    current = get_run(repository, run_id)
    if current is None:
        return ("skipped", f"[SKIP] {repository} #{run_id} no longer exists.")
    if current.get("status") != "completed":
        return ("skipped", f"[SKIP] {repository} #{run_id} is now {current.get('status')!r}.")
    if (repository, run_id) in current_keep_ids:
        return ("skipped", f"[SKIP] {repository} #{run_id} is in the refreshed global keep-five set.")
    if current.get("created_at") != original["created_at"]:
        return ("skipped", f"[SKIP] {repository} #{run_id} metadata changed; refusing deletion.")
    api_request(f"/repos/{repository}/actions/runs/{run_id}", method="DELETE")
    return ("deleted", f"[DELETED] {repository} #{run_id} (associated logs and artifacts removed; caches untouched).")


def print_plan(keep, deletable, skipped, total, repository_count):
    print("\n========== GLOBAL CLEANUP PLAN ==========")
    print(f"Repositories scanned: {repository_count}")
    print(f"Workflow runs discovered: {total}")
    print(f"Runs to retain globally: {len(keep)}")
    for run in keep:
        print(f"  KEEP  {run['repository']} #{run['id']} | {run['created_at']} | {run['status']} | {run['name']}")
    print(f"Completed runs eligible for deletion: {len(deletable)}")
    for run in deletable:
        print(f"  DELETE-CANDIDATE  {run['repository']} #{run['id']} | {run['created_at']} | {run['name']}")
    print(f"Older non-completed runs safely skipped: {len(skipped)}")
    for run in skipped:
        print(f"  SKIP  {run['repository']} #{run['id']} | {run['status']} | {run['name']}")
    print("=========================================\n", flush=True)


def main():
    mode = os.environ.get("CLEANUP_MODE", "dry-run").strip().lower()
    confirmation = os.environ.get("CLEANUP_CONFIRMATION", "").strip()
    if mode not in {"dry-run", "delete"}:
        raise GitHubAPIError("Invalid CLEANUP_MODE. Use dry-run or delete.")
    if mode == "delete" and confirmation != CONFIRM_PHRASE:
        raise GitHubAPIError(f"Deletion blocked. Set confirmation exactly to {CONFIRM_PHRASE}.")

    authenticated = api_request("/user")
    login = (authenticated or {}).get("login", "")
    if login.lower() != OWNER.lower():
        raise GitHubAPIError(f"Token belongs to {login!r}, expected {OWNER!r}. Stopping.")

    repositories = list_owned_repositories()
    if not repositories:
        raise GitHubAPIError("No owned repositories were returned. Stopping.")
    print(f"Account: {OWNER}")
    print(f"Owned repositories found: {len(repositories)}")

    runs = list_all_runs(repositories)
    keep, deletable, skipped = build_plan(runs)
    print_plan(keep, deletable, skipped, len(runs), len(repositories))

    if mode == "dry-run":
        print("[DRY RUN] No workflow runs, logs, artifacts, or caches were changed.")
        print("Review this report before running in delete mode.")
        return 0

    print("[SAFETY] Taking a second global snapshot before deletion.", flush=True)
    fresh_runs = list_all_runs(repositories)
    fresh_keep, fresh_deletable, fresh_skipped = build_plan(fresh_runs)
    print_plan(fresh_keep, fresh_deletable, fresh_skipped, len(fresh_runs), len(repositories))

    deleted = 0
    skipped_changed = 0
    processed = 0
    batch = fresh_deletable[:DELETE_BATCH_SIZE]

    # Process bounded chunks concurrently. Refresh the global keep-five set
    # before each chunk, then revalidate each candidate immediately before DELETE.
    for offset in range(0, len(batch), RECHECK_EVERY):
        recent_runs = list_recent_runs(repositories)
        current_keep, _, _ = build_plan(recent_runs)
        current_keep_ids = {(r["repository"], r["id"]) for r in current_keep}
        chunk = batch[offset:offset + RECHECK_EVERY]
        print(
            f"[SAFETY] Refreshed global keep-five set before candidate {offset + 1}.",
            flush=True,
        )

        with ThreadPoolExecutor(max_workers=MAX_DELETE_WORKERS) as executor:
            results = list(executor.map(
                lambda candidate: delete_candidate(candidate, current_keep_ids),
                chunk,
            ))

        for outcome, message in results:
            print(message, flush=True)
            if outcome == "deleted":
                deleted += 1
            else:
                skipped_changed += 1
            processed += 1

    incomplete = batch_is_incomplete(len(fresh_deletable), processed)
    print("\n========== RESULT ==========")
    print(f"Deleted workflow runs: {deleted}")
    print(f"Skipped after recheck: {skipped_changed}")
    print(f"Candidates processed: {processed}/{len(fresh_deletable)}")
    if incomplete:
        remaining = len(fresh_deletable) - processed
        print(f"[PARTIAL] {remaining} candidates remain outside this batch.")
        print("This workflow will exit with a non-success status. Run a new Dry Run before the next Delete batch.")
    else:
        print("[COMPLETE] All eligible candidates in this snapshot were processed.")
    print("Actions Cache endpoints were not called.")
    print("Repository files, commits, branches, releases, secrets, variables, and security settings were not modified.")
    print("============================")
    return 2 if incomplete else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GitHubAPIError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
