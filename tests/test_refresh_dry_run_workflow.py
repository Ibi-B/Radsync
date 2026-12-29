import re
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "refresh-dry-run.yml"

FORBIDDEN = (
    "publish-external", "finalize-external", "--manifest-pushed",
    "git push", "git -C state push", "git commit", "git -C state commit",
    "upload-pages-artifact", "deploy-pages", "persist-credentials: true",
    "contents: write", "pages: write", "id-token", "put_object", "upload_file",
)
ALLOWED_STATE_COMMANDS = {"restore-external", "validate"}
RESTORE_STEP = "name: Restore externally stored provider snapshots"


class RefreshDryRunWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = WORKFLOW.read_text(encoding="utf-8")
        cls.active = "\n".join(
            line for line in cls.raw.splitlines() if not line.lstrip().startswith("#")
        )

    def test_only_manual_dispatch_triggers_it(self):
        self.assertRegex(self.active, r"(?m)^on:\n  workflow_dispatch:\n")
        for trigger in ("schedule:", "pull_request", "push:", "workflow_run"):
            self.assertNotRegex(self.active, rf"(?m)^\s*{re.escape(trigger)}", trigger)

    def test_contains_no_write_publish_or_deploy_commands(self):
        for token in FORBIDDEN:
            self.assertNotIn(token, self.active, token)

    def test_permissions_are_read_only(self):
        self.assertIn("permissions:\n  contents: read\n", self.active)
        self.assertNotRegex(self.active, r":\s*write\b")

    def test_every_checkout_drops_credentials(self):
        checkouts = len(re.findall(r"uses:\s*actions/checkout@", self.active))
        self.assertGreaterEqual(checkouts, 2)
        self.assertEqual(checkouts, self.active.count("persist-credentials: false"))

    def test_state_branch_is_checked_out_read_only(self):
        self.assertIn("ref: radsync-state", self.active)

    def test_object_storage_secrets_appear_only_in_the_restore_step(self):
        blocks = re.split(r"\n      - (?=name:|uses:|id:)", self.active)
        holders = [
            block for block in blocks
            if "RADSYNC_S3_SECRET_ACCESS_KEY" in block or "RADSYNC_S3_ACCESS_KEY_ID" in block
        ]
        self.assertEqual(1, len(holders))
        self.assertTrue(holders[0].startswith(RESTORE_STEP))

    def test_only_read_oriented_state_commands_are_used(self):
        commands = set(re.findall(r"sources\.state_cli\s+([a-z-]+)", self.active))
        self.assertEqual(ALLOWED_STATE_COMMANDS, commands)

    def test_set_based_check_runs_before_the_timed_pair_matcher(self):
        self.assertLess(self.active.index("id: set_check"), self.active.index("id: continuity"))
        self.assertIn("steps.set_check.outcome == 'success'", self.active)
        self.assertIn("timeout 1500", self.active)

    def test_set_based_results_are_uploaded(self):
        self.assertIn("continuity/set-check.json", self.active)
        self.assertIn("continuity/matcher-check.json", self.active)

    def test_url_name_breakdown_uses_exact_keys_only(self):
        self.assertIn("urlNameBreakdown", self.active)
        self.assertIn(".casefold()", self.active)
        for fuzzy in ("difflib", "fuzz", "levenshtein", "SequenceMatcher"):
            self.assertNotIn(fuzzy, self.active, fuzzy)

    def test_url_counts_distinguish_distinct_urls_from_entries(self):
        for key in (
            "previousDistinctStreamUrls", "currentDistinctStreamUrls",
            "previousStreamUrlEntries", "currentStreamUrlEntries",
        ):
            self.assertIn(key, self.active)
        self.assertNotIn('"previousStreamUrls"', self.active)
        self.assertNotIn('"currentStreamUrls"', self.active)


if __name__ == "__main__":
    unittest.main()
