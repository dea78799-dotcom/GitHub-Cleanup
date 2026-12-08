import unittest

from cleanup import batch_exit_code, batch_is_incomplete, build_plan


def make_run(run_id, created_at, status="completed", repository="owner/repo"):
    return {
        "id": run_id,
        "repository": repository,
        "created_at": created_at,
        "status": status,
        "name": f"run-{run_id}",
        "html_url": "",
    }


class CleanupPlanTests(unittest.TestCase):
    def test_batch_limit_is_reported_as_incomplete_when_candidates_remain(self):
        self.assertTrue(batch_is_incomplete(3000, 1000))
        self.assertTrue(batch_is_incomplete(1001, 1000))

    def test_exactly_processed_candidate_count_is_complete(self):
        self.assertFalse(batch_is_incomplete(1000, 1000))
        self.assertFalse(batch_is_incomplete(5, 5))

    def test_capped_batch_is_success_when_all_batch_items_were_processed(self):
        self.assertEqual(batch_exit_code(1000, 1000), 0)
        self.assertEqual(batch_exit_code(1000, 999), 1)
        self.assertEqual(batch_exit_code(0, 0), 0)

    def test_keeps_five_newest_globally_across_repositories(self):
        runs = [
            make_run(1, "2026-01-01T00:00:00Z", repository="owner/a"),
            make_run(2, "2026-01-02T00:00:00Z", repository="owner/b"),
            make_run(3, "2026-01-03T00:00:00Z", repository="owner/a"),
            make_run(4, "2026-01-04T00:00:00Z", repository="owner/b"),
            make_run(5, "2026-01-05T00:00:00Z", repository="owner/c"),
            make_run(6, "2026-01-06T00:00:00Z", repository="owner/c"),
            make_run(7, "2026-01-07T00:00:00Z", repository="owner/a"),
        ]
        keep, deletable, skipped = build_plan(runs)
        self.assertEqual({r["id"] for r in keep}, {3, 4, 5, 6, 7})
        self.assertEqual({r["id"] for r in deletable}, {1, 2})
        self.assertEqual(skipped, [])

    def test_never_marks_non_completed_runs_for_deletion(self):
        runs = [
            make_run(1, "2026-01-07T00:00:00Z"),
            make_run(2, "2026-01-06T00:00:00Z"),
            make_run(3, "2026-01-05T00:00:00Z"),
            make_run(4, "2026-01-04T00:00:00Z"),
            make_run(5, "2026-01-03T00:00:00Z"),
            make_run(6, "2026-01-02T00:00:00Z", status="in_progress"),
            make_run(7, "2026-01-01T00:00:00Z", status="queued"),
        ]
        keep, deletable, skipped = build_plan(runs)
        self.assertEqual(len(keep), 5)
        self.assertEqual(deletable, [])
        self.assertEqual({r["id"] for r in skipped}, {6, 7})

    def test_ties_are_deterministic(self):
        runs = [
            make_run(20, "2026-01-01T00:00:00Z"),
            make_run(10, "2026-01-01T00:00:00Z"),
        ]
        keep, deletable, skipped = build_plan(runs)
        self.assertEqual([r["id"] for r in keep], [20, 10])


if __name__ == "__main__":
    unittest.main()
