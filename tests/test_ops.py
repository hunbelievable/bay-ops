"""Tests for Ops that start nothing and need neither GSPro nor a running session.

The safety net for the one thing that must not break: that a session start would launch every
capture service from the right place. Run after touching the config, a script path, or a repo.

    python -m unittest discover -s tests -t .
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ops_config  # noqa: E402
import health  # noqa: E402
import manager  # noqa: E402
import supervisor  # noqa: E402

DC_PRESENT = (ops_config.DC_ROOT / "mcp" / "collector.py").exists()


class Config(unittest.TestCase):
    def test_datacollect_values_are_visible(self):
        self.assertEqual(ops_config.get("ports.api"), 7480)
        self.assertTrue(str(ops_config.path("paths.db")).endswith("gspro.sqlite"))

    def test_ops_values_are_here(self):
        self.assertIn("collector", ops_config.get("services.enabled"))
        self.assertIn("tv", ops_config.get("services.external"))
        self.assertIn("hwinfo_csv", ops_config.get("checklist"))

    def test_ops_wins_over_datacollect(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "o.toml"
            f.write_text("[ports]\napi = 1234\n", encoding="utf-8")
            r = subprocess.run([sys.executable, str(ROOT / "ops_config.py"), "--get", "ports.api"],
                               capture_output=True, text=True, env={**os.environ, "GSPRO_OPS_CONFIG": str(f)})
            self.assertEqual(r.stdout.strip(), "1234")

    def test_a_missing_key_is_an_error_not_a_guess(self):
        with self.assertRaises(KeyError):
            ops_config.get("nope.nothing")
        self.assertEqual(ops_config.get("nope.nothing", 7), 7)


class Profiles(unittest.TestCase):
    def setUp(self):
        self._file = ops_config.PROFILE_FILE
        ops_config.PROFILE_FILE = Path(tempfile.mkdtemp()) / "session_profile.txt"   # never the real one
        self._profiles = dict(ops_config.CFG["services"].get("profiles", {}))

    def tearDown(self):
        ops_config.PROFILE_FILE = self._file
        ops_config.CFG["services"]["profiles"] = self._profiles

    LOGS = ("collector", "collector_beta", "round_files", "course", "streamer")

    def test_the_default_is_the_basic_set(self):
        self.assertEqual(ops_config.profile(), "play")
        self.assertEqual(set(ops_config.profiles()["play"]["enabled"]),
                         {*self.LOGS, "projector", "context", "api", "api_v1", "scoreboard"})

    def with_play(self, enabled):
        real = ops_config.CFG["services"]["enabled"]
        ops_config.CFG["services"]["enabled"] = enabled
        self.addCleanup(ops_config.CFG["services"].__setitem__, "enabled", real)

    def test_a_profile_runs_the_capture_play_runs_whatever_it_lists(self):
        self.with_play([*self.LOGS, "wire", "hud", "tv"])
        ops_config.CFG["services"].setdefault("profiles", {})["bare"] = {"enabled": ["api", "tv"]}
        ops_config.set_profile("bare")
        self.assertEqual({k for k in ops_config.CAPTURE_SERVICES if ops_config.enabled(k)},
                         {*self.LOGS, "wire", "hud"})
        self.assertTrue(ops_config.enabled("tv"))

    def test_a_profile_cannot_switch_on_capture_play_does_not_run(self):
        ops_config.CFG["services"].setdefault("profiles", {})["eager"] = {"enabled": ["wire", "api"]}
        ops_config.set_profile("eager")
        self.assertFalse(ops_config.enabled("wire"))
        self.assertTrue(all(ops_config.enabled(k) for k in self.LOGS))

    def test_an_unknown_profile_is_refused(self):
        with self.assertRaises(ValueError):
            ops_config.set_profile("nope")
        self.assertEqual(ops_config.profile(), "play")

    def test_the_recording_profile_keeps_capture_and_drops_the_screens(self):
        self.with_play([*self.LOGS, "wire", "hud", "projector", "tv", "scoreboard"])
        ops_config.set_profile("recording")
        self.assertEqual(ops_config.profile(), "recording")
        self.assertTrue(all(ops_config.enabled(k) for k in (*self.LOGS, "wire", "hud", "api")))
        for k in ("tv", "projector", "scoreboard"):
            self.assertFalse(ops_config.enabled(k), k)
        self.assertFalse(ops_config.profile_setting("open_windows", True))


@unittest.skipUnless(DC_PRESENT, "bay-capture not found beside this repo")
class SessionPlan(unittest.TestCase):
    """What a session start would run, resolved from this repo, nothing started."""

    def test_every_optional_service_can_be_switched_on(self):
        enabled = ops_config.CFG["services"]["enabled"]
        everything = [*enabled, "wire", "hud", "tv", "floor", "ipad", "cpu"]
        ops_config.CFG["services"]["enabled"] = everything
        self.addCleanup(ops_config.CFG["services"].__setitem__, "enabled", enabled)
        plan = manager.plan()
        self.assertEqual({p["key"] for p in plan}, set(everything))
        self.assertEqual([p["key"] for p in plan if not p["exists"]], [])

    def test_every_expected_script_exists(self):
        plan = manager.plan()
        missing = [p["key"] for p in plan if not p["exists"]]
        self.assertEqual(missing, [], "a session start would fail to launch these")
        self.assertEqual({p["key"] for p in plan}, set(manager.expected_keys()))

    def test_capture_starts_before_anything_else(self):
        keys = [p["key"] for p in manager.plan()]
        for capture in ("collector", "collector_beta", "round_files", "course"):
            self.assertLess(keys.index(capture), keys.index("api"), capture)

    def test_the_derived_layers_start_after_what_they_read(self):
        keys = [p["key"] for p in manager.plan()]
        self.assertLess(keys.index("projector"), keys.index("context"))       # context reads the projections
        self.assertLess(keys.index("context"), keys.index("api_v1"))          # the API serves what context writes

    def test_the_new_services_are_registered_everywhere_they_must_be(self):
        for key in ("course", "context", "api_v1"):
            self.assertIn(key, manager.SCRIPTS, key)
            self.assertIn(key, manager.START_ORDER, key)
            self.assertIn(key, health.BY_KEY, key)
            self.assertTrue(ops_config.enabled(key), key)
        self.assertIn("course", ops_config.CAPTURE_SERVICES)
        self.assertEqual(health.API_V1_PORT, ops_config.get("services.external.api_v1.port"))

    def test_context_and_the_api_are_siblings_started_from_their_own_folder(self):
        plan = {p["key"]: p for p in manager.plan()}
        for key, script in (("context", "context_service.py"), ("api_v1", "api_server.py")):
            self.assertTrue(plan[key]["external"], key)
            self.assertEqual(Path(plan[key]["script"]).name, script)
            self.assertEqual(Path(plan[key]["cwd"]).name, Path(plan[key]["script"]).parent.name)

    def test_the_course_collector_is_datacollects_own(self):
        plan = {p["key"]: p for p in manager.plan()}
        self.assertFalse(plan["course"]["external"])
        self.assertEqual(Path(plan["course"]["script"]).name, "course_collector.py")

    def test_datacollects_own_services_run_from_its_folder(self):
        for p in manager.plan():
            if not p["external"]:
                self.assertEqual(Path(p["cwd"]), ops_config.DC_ROOT, p["key"])

    def test_sibling_services_run_from_their_own_folder(self):
        for p in manager.plan():
            if p["external"]:
                self.assertEqual(Path(p["cwd"]), Path(p["script"]).parent, p["key"])

    def test_the_cpu_logger_is_this_repos_own(self):
        enabled = ops_config.CFG["services"]["enabled"]           # an optional service: switch it on
        ops_config.CFG["services"]["enabled"] = [*enabled, "cpu"]
        self.addCleanup(ops_config.CFG["services"].__setitem__, "enabled", enabled)
        cpu = next(p for p in manager.plan() if p["key"] == "cpu")
        self.assertEqual(Path(cpu["script"]), ROOT / "cpu_logger.py")

    def test_logs_and_cpu_records_stay_in_datacollects_folder(self):
        self.assertEqual(manager.LOG_DIR, ops_config.DC_ROOT / "logs" / "services")
        self.assertEqual(health.CPU_LOG_DIR, ops_config.DC_ROOT / "logs" / "cpu")


class ProcessMatching(unittest.TestCase):
    """A service is "running" when a python process runs its script, not one that merely
    contains the name: two copies of a collector corrupt the raw tables."""

    procs = [(1, "python.exe", r"python -u C:\x\bay-tv\tv_server.py"),
             (2, "python.exe", r"python C:\x\other\stv_server.py"),
             (3, "python.exe", r'"C:\Python\python.exe" "C:\x\mcp\collector.py"'),
             (4, "python.exe", r"python C:\x\mcp\collector_beta.py")]

    def test_the_new_scripts_do_not_match_each_other_or_the_api(self):
        procs = [(1, "python.exe", r"python C:\x\bay-api\api_server.py"),
                 (2, "python.exe", r"python C:\x\mcp\course_collector.py"),
                 (3, "python.exe", r"python C:\x\bay-rules\context_service.py"),
                 (4, "python.exe", r"python C:\x\dashboard\api.py")]
        self.assertEqual(health.pids_for(procs, "api_server.py"), [1])
        self.assertEqual(health.pids_for(procs, "api.py"), [4])               # not api_server.py
        self.assertEqual(health.pids_for(procs, "course_collector.py"), [2])
        self.assertEqual(health.pids_for(procs, "context_service.py"), [3])

    def test_exact_script_names_only(self):
        self.assertEqual(health.pids_for(self.procs, "tv_server.py"), [1])
        self.assertEqual(health.pids_for(self.procs, "collector.py"), [3])
        self.assertEqual(health.pids_for(self.procs, "collector_beta.py"), [4])


class TheRealServiceOnly(unittest.TestCase):
    """A test copy of projector.py counted as a second projector. A service is its
    configured script, started bare: a copy elsewhere, or the real file run with arguments, is not it."""

    path = health.SCRIPT_PATHS["projector"]

    def pids(self, *cmds):
        procs = [(i + 1, "python.exe", c) for i, c in enumerate(cmds)]
        with mock.patch.object(health, "parent_pids", lambda: {}):
            return health.pids_for(procs, self.path)

    def test_the_configured_path_matches(self):
        self.assertEqual(self.pids(r"C:\Py\python.exe -u %s" % self.path), [1])
        self.assertEqual(self.pids(r'"C:\Program Files\Py\python.exe" -X utf8 -u "%s"' % self.path), [1])

    def test_the_path_as_the_launchers_write_it_matches(self):
        dotted = health.PROJECT_DIR / ".." / health.PROJECT_DIR.name / "mcp" / "projector.py"
        self.assertEqual(self.pids("python -u %s" % dotted), [1])                 # ..\ in the middle
        self.assertEqual(self.pids(r"python mcp\projector.py"), [1])              # start_session.ps1, from bay-capture
        self.assertEqual(self.pids("python -u %s" % str(self.path).upper()), [1])  # Windows paths ignore case

    def test_a_copy_in_a_test_folder_is_not_the_projector(self):
        self.assertEqual(self.pids(r"python -u C:\tmp\uat\mcp\projector.py",
                                   r"python C:\x\bay-capture\tests\projector.py",
                                   r"python -u %s" % self.path), [3])

    def test_the_real_file_run_as_a_job_is_not_the_service(self):
        self.assertEqual(self.pids("python -u %s --replay" % self.path,
                                   "python %s --once" % self.path), [])

    def test_a_module_or_code_run_is_never_a_service(self):
        self.assertEqual(self.pids("python -m projector", 'python -c "import projector"', "python -"), [])

    def test_every_service_has_a_path_inside_the_suite(self):
        for key, path in health.SCRIPT_PATHS.items():
            self.assertTrue(path.is_absolute(), key)
            self.assertEqual(path.name, health.BY_KEY[key].script, key)
        self.assertIs(manager.SCRIPTS, health.SCRIPTS)


class Outage(unittest.TestCase):
    """Every service down is said once, plainly, first. It only warns."""

    def svc(self, key, state, critical=False, expected=True):
        return {"key": key, "label": key.title(), "state": state, "expected": expected, "critical": critical,
                "pids": [] if state == "down" else [1], "loss": "lost", "headline": state}

    def test_everything_down_is_one_plain_critical_line_first(self):
        services = [self.svc("collector_beta", "down", True), self.svc("api", "down"),
                    self.svc("wire", "down", expected=False)]
        o = health.outage(services, {"running": True})
        self.assertTrue(o["all_down"])
        self.assertIn("Every Ops service is down (2 of 2)", o["text"])
        self.assertIn("Nothing restarts itself", o["hint"])
        self.assertIn("rewrites its log", o["hint"])
        probs = health.problems(services, {"running": True})
        self.assertEqual((probs[0]["level"], probs[0]["text"]), ("critical", o["text"]))
        self.assertFalse([p for p in probs if p["service"] in ("collector_beta", "api")])  # not repeated per service

    def test_a_capture_service_down_is_named_with_the_rest_listed(self):
        services = [self.svc("collector_beta", "down", True), self.svc("api", "idle")]
        o = health.outage(services, {"running": False})
        self.assertFalse(o["all_down"])
        self.assertEqual(o["critical_down"], ["collector_beta"])
        self.assertIn("1 capture service is down: Collector_Beta", o["text"])
        probs = health.problems(services, {"running": False})
        self.assertTrue(probs[0].get("outage"))
        self.assertIn("collector_beta", [p["service"] for p in probs])

    def test_running_or_only_optional_down_says_nothing(self):
        self.assertIsNone(health.outage([self.svc("collector_beta", "idle", True), self.svc("api", "down")],
                                        {"running": True})["text"])
        self.assertIsNone(health.outage([], {"running": True})["text"])

    def test_the_panel_shows_it_as_a_banner(self):
        html = (ROOT / "panel.html").read_text(encoding="utf-8")
        self.assertIn('id="outage"', html)
        self.assertIn("renderOutage(latest)", html)


class VirtualEnvironment(unittest.TestCase):
    """A venv's python.exe runs the real interpreter as a child with the same command line."""

    def pids(self, parents):
        procs = [(pid, "python.exe", "python.exe -u C:/x/api.py") for pid in sorted(parents)]
        with mock.patch.object(health, "parent_pids", lambda: parents):
            return health.pids_for(procs, "api.py")

    def test_the_launcher_and_its_child_are_one_copy(self):
        self.assertEqual(self.pids({10: 1, 11: 10}), [10])

    def test_two_copies_are_still_two(self):
        self.assertEqual(self.pids({10: 1, 11: 10, 20: 1, 21: 20}), [10, 20])
        self.assertEqual(self.pids({10: 1, 20: 2}), [10, 20])

    def test_a_port_held_by_the_child_is_the_services_own(self):
        with mock.patch.object(health, "parent_pids", lambda: {11: 10, 99: 1}):
            for owner, named in ((10, False), (11, False), (99, True)):
                h = {"pids": [10], "detail": [], "label": "Dashboard API"}
                health._note_port_owner(h, 7480, owner)
                self.assertEqual(bool(h["detail"]), named, owner)

    def test_windows_reports_this_process_parent(self):
        self.assertEqual(health.parent_pids()[os.getpid()], os.getppid())


class LeftOff(unittest.TestCase):
    """Switching a capture service off on a sim that used it is said, since the data is lost."""

    def test_a_trace_in_the_database_is_noticed(self):
        with mock.patch.object(health, "q1", lambda sql, params=(): 1 if "raw_hud_frames" in sql else None):
            self.assertTrue(health._captured_before("hud"))
            self.assertFalse(health._captured_before("wire"))
            self.assertFalse(health._captured_before("tv"))

    def test_it_is_a_warning_with_the_way_to_turn_it_on(self):
        h = {"key": "wire", "label": "Wire", "state": "down", "expected": False, "pids": [], "left_off": True,
             "critical": False, "loss": ""}
        found = [p for p in health.problems([h], {"running": True}) if p["service"] == "wire"]
        self.assertEqual([p["level"] for p in found], ["warn"])
        self.assertIn("Club data", found[0]["hint"])
        with mock.patch.object(ops_config, "switches", lambda: {"wire": False}):       # switched off on purpose
            self.assertEqual([p["level"] for p in health.problems([h], {"running": True})], ["info"])


class CourseFolder(unittest.TestCase):
    def look(self, *row):
        h = {"key": "course", "label": "Course file collector", "state": "flowing", "expected": True, "pids": [1],
             "critical": False, "loss": "", "detail": []}
        with mock.patch.object(health, "qrow", lambda sql, params=(): row or None):
            health._course_folder(h)
        return h["detail"], [p["level"] for p in health.problems([h], {"running": True})]

    def test_the_folder_in_gspros_log_is_followed_without_a_fuss(self):
        self.assertEqual(self.look("D:\\Golf", "log", 1, "D:\\Golf", "D:\\Golf"),
                         (["Reading D:\\Golf, the folder GSPro's log names."], []))
        detail, levels = self.look("D:\\Golf", "log", 1, "D:\\Golf", "C:\\Courses")
        self.assertIn("The setting says C:\\Courses", detail[1])
        self.assertEqual(levels, [])

    def test_a_folder_gspro_uses_that_cannot_be_reached_is_a_warning(self):
        self.assertEqual(self.look("C:\\Courses", "config", 1, "E:\\Golf", "C:\\Courses")[1], ["warn"])

    def test_not_known_yet_is_a_note_and_an_older_capture_says_nothing(self):
        self.assertEqual(self.look("C:\\Courses", "config", 0, None, "C:\\Courses")[1], ["info"])
        self.assertEqual(self.look(), ([], []))


class Switches(unittest.TestCase):
    """The panel's on/off switches for the optional services."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name in ("SWITCH_FILE", "PROFILE_FILE"):
            p = mock.patch.object(ops_config, name, Path(folder.name) / "local" / name)
            p.start()
            self.addCleanup(p.stop)
        self.running, self.log = {"projector"}, []
        for name, fn in (("running_pids", lambda k, procs=None: [7] if k in self.running else []),
                         ("start", lambda k, procs=None: self.log.append("start " + k)),
                         ("stop", lambda k, procs=None: self.log.append("stop " + k))):
            p = mock.patch.object(manager, name, fn)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(health, "scan_processes", lambda: [])
        p.start()
        self.addCleanup(p.stop)

    def test_on_starts_it_now_and_is_remembered(self):
        self.assertIn("running", manager.switch("cpu", True))
        self.assertEqual(self.log, ["start cpu"])
        self.assertTrue(ops_config.enabled("cpu"))
        self.assertIn("cpu", manager.expected_keys())

    def test_on_without_a_session_waits_for_it(self):
        self.running.clear()
        self.assertIn("starts with the session", manager.switch("cpu", True))
        self.assertEqual(self.log, [])
        self.assertTrue(ops_config.enabled("cpu"))

    def test_off_stops_it_and_goes_back_to_the_config(self):
        manager.switch("cpu", True)
        self.running.add("cpu")
        manager.switch("cpu", False)
        self.assertEqual(self.log, ["start cpu", "stop cpu"])
        self.assertFalse(ops_config.enabled("cpu"))
        self.assertEqual(ops_config.switches(), {})             # same as the config again: nothing kept

    def test_off_wins_over_the_config_list(self):
        listed = [*ops_config.get("services.enabled"), "tv"]
        with mock.patch.dict(ops_config.CFG["services"], {"enabled": listed}):
            self.assertTrue(ops_config.enabled("tv"))
            manager.switch("tv", False)
            self.assertFalse(ops_config.enabled("tv"))

    def test_what_a_session_is_has_no_switch(self):
        for key in ("collector_beta", "projector", "scoreboard", "nonsense", None):
            with self.assertRaises(manager.ActionError):
                manager.switch(key, False)
        self.assertTrue(ops_config.enabled("projector"))

    def test_an_app_that_is_not_there_cannot_be_switched_on(self):
        with mock.patch.dict(manager.SCRIPTS, {"tv": "../nowhere/tv_server.py"}):
            with self.assertRaises(manager.ActionError):
                manager.switch("tv", True)
        self.assertFalse(ops_config.enabled("tv"))

    def test_a_damaged_file_leaves_the_config_standing(self):
        ops_config.SWITCH_FILE.parent.mkdir(parents=True)
        for text in ("{", "[]", '{"projector": false, "tv": "yes"}'):
            ops_config.SWITCH_FILE.write_text(text, encoding="utf-8")
            self.assertEqual(ops_config.switches(), {}, text)

    def test_every_feature_is_described_for_the_panel(self):
        self.assertEqual([f["key"] for f in health.features()], list(ops_config.FEATURES))
        self.assertEqual(set(health.FEATURE_TEXT), set(ops_config.FEATURES))
        self.assertTrue(set(ops_config.FEATURES) <= set(health.BY_KEY))


class NewHealthChecks(unittest.TestCase):
    """The checks never alarm from ignorance: quiet is idle, a stall is a shot stored and not worked out."""

    def probe(self, fn, answers, *args):
        real = health.q1
        health.q1 = lambda sql, params=(): next((v for k, v in answers.items() if k in sql), None)
        try:
            h = {"state": "down", "headline": "", "detail": [], "pids": [1]}
            fn(h, *args)
            return h
        finally:
            health.q1 = real

    def iso(self, seconds_ago):
        from datetime import datetime, timedelta, timezone
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()

    def test_course_files_quiet_is_normal(self):
        self.assertEqual(self.probe(health._course_health, {"COUNT(*)": 0})["state"], "idle")
        h = self.probe(health._course_health, {"COUNT(DISTINCT": 4, "COUNT(*)": 14, "created_at": self.iso(86400)})
        self.assertEqual(h["state"], "flowing")
        self.assertIn("14 file versions across 4 courses", h["detail"][0])

    def test_context_waits_for_projected_rounds_without_alarming(self):
        self.assertEqual(self.probe(health._context_health, {})["state"], "idle")

    def test_context_is_stalled_only_when_a_fresh_shot_outruns_it(self):
        fresh_shot = {"FROM shots": self.iso(5), "computed_at": self.iso(120), "COUNT(*)": 3}
        self.assertEqual(self.probe(health._context_health, fresh_shot)["state"], "stalled")
        level = {"FROM shots": self.iso(5), "computed_at": self.iso(3), "COUNT(*)": 3}
        self.assertEqual(self.probe(health._context_health, level)["state"], "flowing")
        old_shot = {"FROM shots": self.iso(86400), "computed_at": self.iso(86000), "COUNT(*)": 3}
        self.assertEqual(self.probe(health._context_health, old_shot)["state"], "flowing")   # history, not a stall


class Supervisor(unittest.TestCase):
    def test_only_the_scoreboard_and_the_panel_may_call_it_cross_origin(self):
        sb = ops_config.get("ports.scoreboard")
        self.assertEqual(supervisor.Handler.PEER_PORTS, (sb,))
        ports = (supervisor.PORT,) + supervisor.Handler.PEER_PORTS
        for good in ("http://localhost:%d" % sb, "http://localhost:%d" % supervisor.PORT):
            self.assertIsNone(supervisor.webguard.refusal(["localhost:7481"], [good], ports), good)
        for bad in ("http://localhost:80", "http://evil.example",
                    "http://localhost:%d" % ops_config.get("ports.api"), "null"):
            self.assertIsNotNone(supervisor.webguard.refusal(["localhost:7481"], [bad], ports), bad)


class Files(unittest.TestCase):
    def test_the_launcher_has_no_stale_paths_from_before_the_move(self):
        bat = (ROOT / "start_managed.bat").read_text(encoding="utf-8")
        for stale in ("sim_config.py", "ops\\supervisor", "dashboard\\open_windows", '"%~dp0.."'):
            self.assertNotIn(stale, bat, stale)

    def test_the_panels_script_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        html = (ROOT / "panel.html").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as d:
            for i, js in enumerate(re.findall(r"<script>(.*?)</script>", html, re.S)):
                f = Path(d) / f"p{i}.js"
                f.write_text(js, encoding="utf-8")
                r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
