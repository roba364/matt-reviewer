import json
import re
import subprocess
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "review.sh"
BASH = "/bin/bash"  # the self-hosted macOS runner runs review.sh with the system bash 3.2


class ReviewShTest(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text()

    def test_array_expansions_survive_set_u_when_empty(self):
        # bash 3.2 with `set -u` fails on "${arr[@]}" of an empty array, which killed every first review.
        bare = re.findall(r'(?<!\+)"\$\{(\w+)\[@\]\}"', self.text)
        guarded = set(re.findall(r'\$\{(\w+)\[@\]\+"\$\{\1\[@\]\}"\}', self.text))
        self.assertEqual([name for name in bare if name not in guarded], [])

    def test_guarded_expansion_of_an_empty_array_runs_under_the_runner_bash(self):
        run = subprocess.run([BASH, "-c", 'set -euo pipefail; same_head=(); printf "<%s>" ${same_head[@]+"${same_head[@]}"} x'],
                             capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stdout), (0, "<x>"))

    def test_a_failure_keeps_its_exit_code_through_the_exit_trap(self):
        # A failing review must fail the job, not end green after cleanup.
        cleanup = re.search(r"^cleanup\(\) \{$.*?^\}$", self.text, re.M | re.S).group(0)
        # bash 3.2 exits with the trap's status after an unbound-variable error, so cleanup must keep $?.
        # bash 3.2 even shows $? = 0 inside the trap then, so only an explicit finished flag tells success apart.
        status = re.search(r"^status\(\) \{.*?^\}$", self.text, re.M | re.S).group(0)
        prelude = (f'set -euo pipefail; wt=/nonexistent; meta=$(mktemp -d); finished=; final_status=; '
                   f'post_status() {{ echo "status $1"; }}; {status}; {cleanup}; trap cleanup EXIT; ')
        crash = subprocess.run([BASH, "-c", prelude + 'echo "$undefined_var"'], capture_output=True, text=True)
        self.assertNotEqual(crash.returncode, 0)
        self.assertIn("status error", crash.stdout)
        done = subprocess.run([BASH, "-c", prelude + "finished=1; exit 0"], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        # A handled failure already posted its own status; cleanup must not overwrite it.
        handled = subprocess.run([BASH, "-c", prelude + 'status error "no report"; exit 1'], capture_output=True, text=True)
        self.assertEqual((handled.returncode, handled.stdout), (1, "status error\n"))

    def test_an_empty_diff_is_approved_in_the_review_template(self):
        command = re.search(r'jq -n --arg sha "\$head" .*?(?= >"\$run/payload\.json")', self.text, re.S).group(0)
        out = subprocess.run([BASH, "-c", f"head=h1; {command}"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), {
            "commit_id": "h1", "event": "APPROVE",
            "body": "## 🧾 Что\nЗамечаний нет: изменений в коде нет.\n\n## ✅ Проверка\nDiff с базовой веткой пустой."})

    def test_every_successful_exit_after_the_cleanup_trap_marks_the_run_finished(self):
        body = self.text.split("\ntrap cleanup EXIT\n", 1)[1]
        lines = body.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == "exit 0":
                self.assertEqual(lines[i - 1].strip(), "finished=1", f"exit 0 without finished=1: {lines[i - 2:i + 1]}")
        self.assertEqual(lines[-1].strip(), "finished=1")


if __name__ == "__main__":
    unittest.main()
