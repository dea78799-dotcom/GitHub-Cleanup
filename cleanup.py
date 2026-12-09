#!/usr/bin/env python3
"""Safely retain the five newest GitHub Actions workflow runs globally."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
import os
import sys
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
MAX_SCAN_WORKERS = 8
MAX_DELETE_WORKERS = 5
MAX_REPORT_ITEMS = 20
CONFIRM_PHRASE = "DELETE_OLD_RUNS"


class GitHubAPIError(RuntimeError):
    pass


def api_request(path: str, method: str = "GET", allow_not_found: bool = False):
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
    for attempt in range(6):
        try:
            with urlopen(request, timeout=45) as response:
                if response.status == 204:
                    return None
                body = response.read().decode("utf-8")
                return json.loads(body) if body else None
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            message = detail.lower()
            rate_limited = exc.code in (403, 429) and (
                "rate limit" in message or "secondary rate" in message
            )
            transient = exc.code in (500, 502, 503, 504)
            if rate_limited and attempt < 5:
                retry_after = exc.headers.get("Retry-After")
                reset_at = exc.headers.get("X-RateLimit-Reset")
                remaining = exc.headers.get("X-RateLimit-Remaining")
                if retry_after:
                    delay = max(1, int(retry_after))
                elif remaining == "0" and reset_at:
                    delay = max(1, int(reset_at) - int(time.time()) + 2)
                else:
                    delay = min(120, 15 * (2 ** attempt))
                if delay >= 2400:
                    raise GitHubAPIError(
                        f"GitHub API rate limit is still active for about {delay}s. "
                        "Stopped safely; wait for the limit to reset, then run a fresh Dry Run."
                    ) from exc
                print(
                    f"[RATE LIMIT] GitHub throttled {method} {path}; "
                    f"waiting {delay}s before retry {attempt + 1}/5.",
                    flush=True,
                )
                time.sleep(delay)
                continue
            if transient and attempt < 5:
                delay = min(30, 2 ** (attempt + 1))
                print(
                    f"[API RETRY] GitHub returned HTTP {exc.code} for {method} {path}; "
                    f"retrying in {delay}s ({attempt + 1}/5).",
                    flush=True,
                )
                time.sleep(delay)
                continue
            if method == "GET" and exc.code == 404:
                if allow_not_found:
                    return None
                raise GitHubAPIError(f"GitHub returned 404 for {path}; refusing an incomplete scan.") from exc
            raise GitHubAPIError(f"GitHub API {method} {path} failed ({exc.code}): {detail}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt < 5:
                delay = min(30, 2 ** (attempt + 1))
                print(
                    f"[NETWORK RETRY] {method} {path}; retrying in {delay}s "
                    f"({attempt + 1}/5).",
                    flush=True,
                )
                time.sleep(delay)
                continue
            raise GitHubAPIError(f"Network error for {method} {path}: {exc}") from exc
    raise GitHubAPIError(f"Request retry limit reached for {method} {path}.")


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


def scan_repository(repository):
    started = time.monotonic()
    print(f"[SCAN] Starting {repository}", flush=True)
    query = urlencode({"per_page": PAGE_SIZE})
    runs = paginated_array(
        lambda page: f"/repos/{repository}/actions/runs?{query}&page={page}",
        "workflow_runs",
    )
    normalized = []
    for run in runs:
        created_at = run.get("created_at")
        run_id = run.get("id")
        if not created_at or not run_id:
            raise GitHubAPIError(f"Run record missing id/created_at in {repository}.")
        normalized.append({
            "id": int(run_id),
            "repository": repository,
            "created_at": created_at,
            "status": run.get("status", ""),
            "name": run.get("name") or run.get("display_title") or "Unnamed workflow",
            "html_url": run.get("html_url", ""),
        })
    elapsed = time.monotonic() - started
    print(
        f"[SCAN DONE] {repository}: {len(normalized)} runs in {elapsed:.1f}s",
        flush=True,
    )
    return normalized


def list_all_runs(repositories):
    all_runs = []
    with ThreadPoolExecutor(max_workers=MAX_SCAN_WORKERS) as executor:
        for repository_runs in executor.map(scan_repository, repositories):
            all_runs.extend(repository_runs)
    return all_runs


def list_recent_runs(repositories):
    """Fetch newest 100 runs per repository concurrently for global keep-set checks."""
    query = urlencode({"per_page": PAGE_SIZE, "page": 1})

    def fetch_repository(repository):
        payload = api_request(f"/repos/{repository}/actions/runs?{query}")
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            raise GitHubAPIError(f"Unexpected response while refreshing recent runs for {repository}.")
        recent = []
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

    recent = []
    with ThreadPoolExecutor(max_workers=MAX_SCAN_WORKERS) as executor:
        for repository_runs in executor.map(fetch_repository, repositories):
            recent.extend(repository_runs)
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
    # A 404 here means this individual candidate disappeared after the inventory scan.
    # This is safe to skip; 404s during repository-wide scans remain fatal.
    return api_request(f"/repos/{repository}/actions/runs/{run_id}", allow_not_found=True)


def batch_is_incomplete(total_candidates, processed_candidates):
    return processed_candidates < total_candidates


def batch_exit_code(batch_size, processed_candidates):
    """Return success only when every candidate in this bounded batch was handled."""
    return 0 if processed_candidates == batch_size else 1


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
    for run in deletable[:MAX_REPORT_ITEMS]:
        print(f"  DELETE-CANDIDATE  {run['repository']} #{run['id']} | {run['created_at']} | {run['name']}")
    if len(deletable) > MAX_REPORT_ITEMS:
        print(f"  ... {len(deletable) - MAX_REPORT_ITEMS} additional candidates omitted from log.")
    print(f"Older non-completed runs safely skipped: {len(skipped)}")
    for run in skipped[:MAX_REPORT_ITEMS]:
        print(f"  SKIP  {run['repository']} #{run['id']} | {run['status']} | {run['name']}")
    if len(skipped) > MAX_REPORT_ITEMS:
        print(f"  ... {len(skipped) - MAX_REPORT_ITEMS} additional skipped runs omitted from log.")
    print("=========================================\n", flush=True)


def main():
    mode = os.environ.get("CLEANUP_MODE", "dry-run").strip().lower()
    confirmation = os.environ.get("CLEANUP_CONFIRMATION", "").strip()
    if mode not in {"dry-run", "delete", "scheduled-delete"}:
        raise GitHubAPIError("Invalid CLEANUP_MODE. Use dry-run, delete, or scheduled-delete.")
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
    print(
        f"[PERFORMANCE] Scanning with {MAX_SCAN_WORKERS} workers; "
        f"deleting with up to {MAX_DELETE_WORKERS} workers.",
        flush=True,
    )

    # A delete run needs only one full snapshot: this is the authoritative
    # snapshot used for the plan and subsequent safety checks.
    if mode == "dry-run":
        print("[SCAN] Starting read-only global inventory.", flush=True)
    elif mode == "scheduled-delete":
        print("[SCHEDULED] Authorized by the recurring GitHub Actions schedule.", flush=True)
        print("[SAFETY] Starting authoritative global snapshot before scheduled deletion.", flush=True)
    else:
        print("[SAFETY] Starting authoritative global snapshot before deletion.", flush=True)

    runs = list_all_runs(repositories)
    keep, deletable, skipped = build_plan(runs)
    print_plan(keep, deletable, skipped, len(runs), len(repositories))

    if mode == "dry-run":
        print("[DRY RUN] No workflow runs, logs, artifacts, or caches were changed.")
        print("Review this report before running in delete mode.")
        return 0

    if not deletable:
        print("[NO WORK] No eligible completed workflow runs remain.")
        print("Actions Cache endpoints were not called.")
        return 0

    deleted = 0
    skipped_changed = 0
    processed = 0
    batch = deletable[:DELETE_BATCH_SIZE]
    total_candidates = len(deletable)

    for offset in range(0, len(batch), RECHECK_EVERY):
        recent_runs = list_recent_runs(repositories)
        current_keep, _, _ = build_plan(recent_runs)
        current_keep_ids = {(r["repository"], r["id"]) for r in current_keep}
        chunk = batch[offset:offset + RECHECK_EVERY]
        print(
            f"[SAFETY] Keep-five refreshed; processing candidates "
            f"{offset + 1}-{offset + len(chunk)}.",
            flush=True,
        )

        with ThreadPoolExecutor(max_workers=MAX_DELETE_WORKERS) as executor:
            results = list(executor.map(
                lambda candidate: delete_candidate(candidate, current_keep_ids),
                chunk,
            ))

        chunk_deleted = 0
        chunk_skipped = 0
        skip_samples = []
        for outcome, message in results:
            if outcome == "deleted":
                deleted += 1
                chunk_deleted += 1
            else:
                skipped_changed += 1
                chunk_skipped += 1
                if len(skip_samples) < 5:
                    skip_samples.append(message)
            processed += 1
        print(
            f"[DELETE PROGRESS] {processed}/{len(batch)} candidates processed; "
            f"{chunk_deleted} deleted, {chunk_skipped} skipped in this chunk.",
            flush=True,
        )
        for message in skip_samples:
            print(message, flush=True)

    incomplete = batch_is_incomplete(total_candidates, processed)
    print("\n========== RESULT ==========")
    print(f"Deleted workflow runs: {deleted}")
    print(f"Skipped after recheck: {skipped_changed}")
    print(f"Candidates processed: {processed}/{total_candidates}")
    if incomplete:
        remaining = total_candidates - processed
        print(f"[PARTIAL SUCCESS] This batch processed {processed} candidates; {remaining} remain for a later batch.")
        print("The batch limit was reached safely. A later scheduled run will take a fresh global snapshot before continuing.")
    else:
        print("[COMPLETE] All eligible candidates in this snapshot were processed.")
    print("Actions Cache endpoints were not called.")
    print("Repository files, commits, branches, releases, secrets, variables, and security settings were not modified.")
    print("============================")
    # Reaching the configured batch cap is a successful bounded operation.
    # API, permission, and unexpected processing failures still raise and exit non-zero.
    return batch_exit_code(len(batch), processed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GitHubAPIError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
