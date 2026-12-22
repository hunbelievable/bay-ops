"""suite_check.py: ports and copied files compared across sibling repos, on a throwaway folder of fake repos.

    python -m unittest discover -s tests -t .
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import suite_check  # noqa: E402


class Suite(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.write("bay-tv/config.example.toml", "[server]\nport = 7482\n[scoreboard]\nport = 7485\n")
        self.write("bay-scoreboard/config.example.toml",
                   "[server]\nport = 7485\n[tv]\nport = 7482\n[api]\nport = 7486\n")
        self.write("bay-api/config.example.toml", "[server]\nport = 7486\n[access]\napp_ports = [7485]\n")
        self.write("bay-tv/webguard.py", "rule\n")
        self.write("bay-api/webguard.py", "rule\r\n")    # a Windows checkout: still the same file

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))

    def problems(self):
        return suite_check.run(self.root)[0]

    def test_agreeing_repos_pass_and_absent_ones_are_skipped(self):
        problems, report = suite_check.run(self.root)
        self.assertEqual(problems, [])
        self.assertTrue(any(line.startswith("skip") and "ipad" in line for line in report))

    def test_a_port_typed_differently_in_one_repo(self):
        self.write("bay-tv/config.example.toml", "[server]\nport = 7499\n[scoreboard]\nport = 7485\n")
        (p,) = self.problems()
        self.assertIn("tv:", p)
        self.assertIn("bay-tv [server.port] = 7499", p)

    def test_the_local_config_wins_over_the_example(self):
        self.write("bay-scoreboard/config.toml", "[api]\nport = 9000\n")
        (p,) = self.problems()
        self.assertIn("api v1", p)

    def test_a_list_that_must_hold_the_port(self):
        self.write("bay-api/config.toml", "[access]\napp_ports = [7483]\n")
        (p,) = self.problems()
        self.assertIn("does not hold 7485", p)

    def test_two_services_on_one_port(self):
        self.write("bay-tv/config.example.toml", "[server]\nport = 7485\n[scoreboard]\nport = 7485\n")
        self.write("bay-scoreboard/config.toml", "[tv]\nport = 7485\n")
        self.assertIn("port 7485 is used by", " ".join(self.problems()))

    def test_a_drifted_copy(self):
        self.write("bay-floor/webguard.py", "rule, changed\n")
        (p,) = self.problems()
        self.assertIn("webguard.py copies differ", p)
        self.assertIn("bay-floor/webguard.py", p)


if __name__ == "__main__":
    unittest.main()
