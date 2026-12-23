import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_authors.sh"

# Stands in for `gh api ... --jq EXPR`: runs EXPR over the fixture commits with the real jq.
FAKE_GH = """#!/bin/bash
[ "$2" = repos/owner/repo/compare/main...abc123 ] || exit 2
while [ $# -gt 0 ]; do [ "$1" = --jq ] && { jq -r "$2" "$FIXTURE"; exit; }; shift; done
exit 2
"""


def commit(sha, author, committer, email="x@example.com"):
    return {"sha": sha * 40,
            "author": author and {"login": author},
            "committer": committer and {"login": committer},
            "commit": {"author": {"name": author or "Someone", "email": email}}}


class CheckAuthorsTest(unittest.TestCase):
    def run_check(self, commits):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "gh").write_text(FAKE_GH)
            os.chmod(Path(tmp, "gh"), 0o755)
            Path(tmp, "commits.json").write_text(json.dumps({"commits": commits}))
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "FIXTURE": str(Path(tmp, "commits.json"))}
            return subprocess.run(["/bin/bash", str(SCRIPT), "owner/repo", "main", "abc123"], capture_output=True, text=True, env=env)

    def test_owner_commits_pass(self):
        run = self.run_check([commit("a", "owner", "owner"), commit("b", "owner", "web-flow")])
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_another_author_fails_and_is_named(self):
        # GitHub turns any non-owner author into a Co-authored-by trailer on squash merge.
        run = self.run_check([commit("a", "owner", "owner"), commit("c", "emu_user", "owner", "emu@corp.example")])
        self.assertEqual(run.returncode, 1)
        self.assertIn("ccccccc", run.stdout)
        self.assertIn("emu@corp.example", run.stdout)
        self.assertNotIn("aaaaaaa", run.stdout)

    def test_unlinked_email_or_foreign_committer_fails(self):
        self.assertEqual(self.run_check([commit("d", None, "owner")]).returncode, 1)
        self.assertEqual(self.run_check([commit("e", "owner", "emu_user")]).returncode, 1)


if __name__ == "__main__":
    unittest.main()
