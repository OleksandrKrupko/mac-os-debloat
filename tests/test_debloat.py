"""Tests for the launchd domain logic, run against a fake `launchctl`.

Each test starts from a simulated machine: plist files in fake LaunchAgents /
LaunchDaemons trees, and a fake `launchctl` that answers `print <domain>` from a
JSON state file and records every mutation. That reproduces the macOS 26.5.2 /
SIP-enabled machine from issue #8 without touching the real one.
"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

FAKE_LAUNCHCTL = r'''#!/usr/bin/env python3
import json, os, sys

state_path = os.environ["DEBLOAT_FAKE_STATE"]
state = json.loads(open(state_path).read())
argv = sys.argv[1:]
with open(state["log"], "a") as log:
    log.write(" ".join(argv) + "\n")

action = argv[0]
if action == "print-disabled":
    print(f"{argv[1]}/ = {{")
    for label in state["domains"][argv[1]]["disabled"]:
        print(f'\t"{label}" => true')
    print("}")
    sys.exit(0)

if action == "print":
    domain = argv[1]
    d = state["domains"].get(domain)
    if d is None:
        sys.stderr.write(f"Could not find domain {domain}\n")
        sys.exit(113)
    print(f"{domain} = {{")
    print("\tactive count = 42")
    print("\tattractive services = {")
    print("\t\tcom.apple.SomeBlastDoorService")
    print("\t}")
    print("\tservices = {")
    for label, pid in d["services"].items():
        print(f"\t\t     {pid}      - \t{label}")
    print("\t}")
    print("\tdisabled services = {")
    for label in d["disabled"]:
        print(f'\t\t"{label}" => disabled')
    for label in d.get("explicitly_enabled", []):
        print(f'\t\t"{label}" => enabled')
    print("\t}")
    print("}")
    sys.exit(0)

fail = state.get("fail", {}).get(action)
if fail:
    sys.stderr.write(fail["message"] + "\n")
    sys.exit(fail["code"])

label = argv[1].rsplit("/", 1)[1]
domain = argv[1][: -(len(label) + 1)]
target = state["domains"][domain]["disabled"]
if action == "disable" and state.get("overrides_land", True):
    if label not in target:
        target.append(label)
elif action == "enable":
    if label in target:
        target.remove(label)
open(state_path, "w").write(json.dumps(state))
sys.exit(0)
'''

FAKE_MDUTIL = r'''#!/usr/bin/env python3
import json, os, sys

state_path = os.environ["DEBLOAT_FAKE_STATE"]
state = json.loads(open(state_path).read())
argv = sys.argv[1:]
with open(state["log"], "a") as log:
    log.write("mdutil " + " ".join(argv) + "\n")

if argv[0] == "-s":
    print(f"{argv[1]}:\n\t{state['spotlight'][argv[1]]}")
    sys.exit(0)
if argv == ["-a", "-d"]:
    state["spotlight"] = {"/": "Indexing and searching disabled.",
                          "/System/Volumes/Data": "Error: unknown indexing state."}
elif argv == ["-a", "-i", "on"]:
    state["spotlight"] = {"/": "Indexing enabled.",
                          "/System/Volumes/Data": "Indexing enabled."}
open(state_path, "w").write(json.dumps(state))
sys.exit(0)
'''

FAKE_SUDO = '#!/bin/sh\n[ "$1" = "-v" ] && exit 0\nexec "$@"\n'


def load_debloat():
    loader = importlib.machinery.SourceFileLoader("debloat", str(REPO / "debloat"))
    spec = importlib.util.spec_from_loader("debloat", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["debloat"] = module
    spec.loader.exec_module(module)
    return module


class FakeMachine:
    """A simulated macOS launchd setup: plist trees + a fake launchctl on PATH."""

    def __init__(self, tmp: Path, debloat):
        self.tmp = tmp
        self.debloat = debloat
        self.gui = f"gui/{debloat.UID}"
        self.agents = tmp / "LaunchAgents"
        self.daemons = tmp / "LaunchDaemons"
        self.agents.mkdir()
        self.daemons.mkdir()
        self.log = tmp / "launchctl.log"
        self.log.touch()
        self.state_path = tmp / "state.json"
        self.state = {
            "log": str(self.log),
            "overrides_land": True,
            "fail": {},
            "spotlight": {"/": "Indexing enabled.",
                          "/System/Volumes/Data": "Indexing enabled."},
            "domains": {
                "system": {"services": {}, "disabled": []},
                self.gui: {"services": {}, "disabled": []},
            },
        }
        bindir = tmp / "bin"
        bindir.mkdir()
        for name, body in (("launchctl", FAKE_LAUNCHCTL), ("sudo", FAKE_SUDO),
                           ("mdutil", FAKE_MDUTIL)):
            path = bindir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
        os.environ["DEBLOAT_FAKE_STATE"] = str(self.state_path)
        debloat.LAUNCHD_DIRS = (str(self.daemons), str(self.agents))
        self.flush()

    def flush(self):
        self.state_path.write_text(json.dumps(self.state))

    def add(self, label: str, *, agent_plist=False, daemon_plist=False,
            registered=(), disabled=(), pid=0):
        if agent_plist:
            (self.agents / f"{label}.plist").touch()
        if daemon_plist:
            (self.daemons / f"{label}.plist").touch()
        for domain in registered:
            self.state["domains"][domain]["services"][label] = pid
        for domain in disabled:
            self.state["domains"][domain]["disabled"].append(label)
        self.flush()

    def fail(self, action: str, code: int, message: str):
        self.state["fail"][action] = {"code": code, "message": message}
        self.flush()

    def swallow_overrides(self):
        self.state["overrides_land"] = False
        self.flush()

    def commands(self) -> list[str]:
        return [l for l in self.log.read_text().splitlines()
                if not l.startswith(("print ", "print-disabled ", "mdutil -s "))]

    def reread(self):
        self.state = json.loads(self.state_path.read_text())


class FakeMachineTest(unittest.TestCase):
    def setUp(self):
        self.debloat = load_debloat()
        self._path = os.environ["PATH"]
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.addCleanup(lambda: os.environ.update(PATH=self._path))
        self.machine = FakeMachine(Path(tmpdir.name), self.debloat)
        self.gui = self.machine.gui

    def sections(self, *labels):
        secs = self.debloat.parse_labels("\n".join(labels))
        absent = self.debloat.drop_absent_labels(secs)
        return secs, absent

    def items(self, secs):
        return {it.label: it for sec in secs for it in sec.items}

    def capture(self, fn, *args) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fn(*args)
        return out.getvalue()


class DomainTest(FakeMachineTest):
    # --- issue #8 part 2: --status unions the domains ---

    def test_override_in_a_domain_the_job_does_not_live_in_is_not_disabled(self):
        """The 199-label case measured on the reporter's machine: the agent runs
        in gui/$UID, the override sits in `system`, so it never takes effect."""
        self.machine.add("com.example.agent", agent_plist=True,
                         registered=[self.gui], disabled=["system"])
        secs, _ = self.sections("com.example.agent")
        self.debloat.refresh_state(secs)
        item = self.items(secs)["com.example.agent"]
        self.assertFalse(item.disabled)
        self.assertEqual(item.domains, {self.gui})

    def test_job_in_both_domains_needs_an_override_in_both(self):
        """com.apple.cloudd / rapportd are registered in system and gui/$UID;
        one override leaves the other copy running."""
        self.machine.add("com.example.both", agent_plist=True, daemon_plist=True,
                         registered=["system", self.gui], disabled=[self.gui])
        secs, _ = self.sections("com.example.both")
        self.debloat.refresh_state(secs)
        item = self.items(secs)["com.example.both"]
        self.assertFalse(item.disabled)
        self.assertEqual(item.domains, {"system", self.gui})

        self.machine.state["domains"]["system"]["disabled"].append("com.example.both")
        self.machine.flush()
        self.debloat.refresh_state(secs)
        self.assertTrue(item.disabled)

    def test_label_registered_without_a_plist_file_is_kept(self):
        """12 catalog labels (CommCenter, studentd, ...) have no plist in the
        standard dirs; they must not be pruned as phantoms."""
        self.machine.add("com.example.plistless", registered=["system"])
        secs, absent = self.sections("com.example.plistless")
        self.assertEqual(absent, [])
        self.assertEqual(self.items(secs)["com.example.plistless"].domains, {"system"})

    def test_label_nowhere_on_the_system_is_dropped(self):
        secs, absent = self.sections("com.example.ghost")
        self.assertEqual(absent, ["com.example.ghost"])
        self.assertEqual(secs, [])

    # --- issue #8 part 1: overrides written to the wrong domain ---

    def test_apply_only_touches_domains_the_job_is_registered_in(self):
        self.machine.add("com.example.agent", agent_plist=True, registered=[self.gui])
        secs, _ = self.sections("com.example.agent")
        self.debloat.refresh_state(secs)
        self.items(secs)["com.example.agent"].selected = False
        self.debloat.apply_changes(secs)
        self.assertEqual(self.machine.commands(),
                         [f"disable {self.gui}/com.example.agent",
                          f"bootout {self.gui}/com.example.agent"])

    def test_apply_reports_overrides_that_did_not_take_effect(self):
        """launchctl exits 0 but the override is not in effect afterwards — the
        silent failure that let --status report success while services ran."""
        self.machine.add("com.example.agent", agent_plist=True, registered=[self.gui])
        secs, _ = self.sections("com.example.agent")
        self.machine.swallow_overrides()
        self.debloat.refresh_state(secs)
        self.items(secs)["com.example.agent"].selected = False
        result = self.debloat.apply_changes(secs)
        self.assertEqual(result["not_disabled"], ["com.example.agent"])

    # --- issue #8 part 3: bootout / disable failures swallowed ---

    def test_sip_bootout_failure_is_reported(self):
        self.machine.add("com.example.agent", agent_plist=True, registered=[self.gui])
        self.machine.fail("bootout", 150, "Boot-out failed: 150: Operation not "
                          "permitted while System Integrity Protection is engaged")
        secs, _ = self.sections("com.example.agent")
        self.debloat.refresh_state(secs)
        self.items(secs)["com.example.agent"].selected = False
        result = self.debloat.apply_changes(secs)
        self.assertEqual(list(result["bootout_failures"].values()), [1])
        self.assertIn("System Integrity Protection",
                      next(iter(result["bootout_failures"])))
        self.assertEqual(result["not_disabled"], [])

    def test_disable_failure_is_reported_per_label(self):
        self.machine.add("com.example.agent", agent_plist=True, registered=[self.gui])
        self.machine.fail("disable", 1, "Could not modify service: 150: Operation "
                          "not permitted")
        secs, _ = self.sections("com.example.agent")
        self.debloat.refresh_state(secs)
        self.items(secs)["com.example.agent"].selected = False
        result = self.debloat.apply_changes(secs)
        self.assertEqual(result["override_failures"],
                         [(f"disable {self.gui}/com.example.agent",
                           "Could not modify service: 150: Operation not permitted")])
        self.assertEqual(result["not_disabled"], ["com.example.agent"])


class RunningPidsTest(FakeMachineTest):
    def test_labels_sharing_a_last_segment_are_not_confused(self):
        """`com.apple.spindump` and `com.apple.metadata.mds.spindump` both end in
        `spindump`. Keying on that segment reported the idle one as running."""
        self.machine.add("com.example.spindump", daemon_plist=True,
                         registered=["system"], pid=0)
        self.machine.add("com.example.metadata.spindump", daemon_plist=True,
                         registered=["system"], pid=900)
        pids = self.debloat.running_pids(
            ["com.example.spindump", "com.example.metadata.spindump"])
        self.assertEqual(pids, {"com.example.metadata.spindump": [900]})

    def test_a_label_running_in_both_domains_reports_both_pids(self):
        self.machine.add("com.example.both", agent_plist=True, daemon_plist=True,
                         registered=["system"], pid=11)
        self.machine.state["domains"][self.gui]["services"]["com.example.both"] = 22
        self.machine.flush()
        self.assertEqual(self.debloat.running_pids(["com.example.both"]),
                         {"com.example.both": [11, 22]})


class StatusTest(FakeMachineTest):
    def test_status_counts_a_label_that_is_disabled_and_still_running(self):
        """macOS 26.5.2 starts jobs whose override is in place and in the right
        domain, so `disabled` alone reads as success while the daemon runs."""
        self.machine.add("com.example.ignored", daemon_plist=True,
                         registered=["system"], disabled=["system"], pid=770)
        self.machine.add("com.example.obeyed", daemon_plist=True,
                         registered=["system"], disabled=["system"], pid=0)
        secs, _ = self.sections("com.example.ignored", "com.example.obeyed")
        out = json.loads(self.capture(self.debloat.cmd_status, secs, True))
        self.assertEqual(out["disabled"], 2)
        self.assertEqual(out["disabled_but_running"], ["com.example.ignored"])


class CommandLineTest(FakeMachineTest):
    """The flags end to end, through `main()`, against the fake machine."""

    def setUp(self):
        super().setUp()
        self.debloat.BACKUP_DIR = self.machine.tmp / "backup"
        self.debloat.PRESETS_DIR = self.debloat.BACKUP_DIR / "presets"
        self.debloat.USER_LABELS_FILE = self.debloat.BACKUP_DIR / "labels.txt"
        self.debloat.PRESETS_DIR.mkdir(parents=True)
        self.debloat.mem_free_mb = lambda: 4096
        self.debloat.is_sip_enabled = lambda: True
        # Installing the boot daemon writes to /Library as root; the e2e VM tests cover it.
        self.debloat.sync_boot_daemon = lambda sections: ""

    def run_cli(self, *argv) -> tuple[int, str]:
        original = sys.argv
        sys.argv = ["debloat", *argv]
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = self.debloat.main()
            return code, out.getvalue()
        finally:
            sys.argv = original

    def two_labels(self):
        self.debloat.EMBEDDED_LABELS = (
            "# === Telemetry [telemetry] ===\n"
            "com.example.telemetry  # analytics\n"
            "# === Photos ===\n"
            "com.example.photos     # photo analysis\n"
        )
        self.machine.add("com.example.telemetry", daemon_plist=True, registered=["system"])
        self.machine.add("com.example.photos", daemon_plist=True, registered=["system"])

    def test_dry_run_changes_nothing_on_the_system(self):
        self.two_labels()
        code, out = self.run_cli("--disable-all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("[dry-run] would disable 2", out)
        self.assertEqual(self.machine.commands(), [])

    def test_preset_does_not_re_enable_a_label_outside_it(self):
        """`--preset` disables its own labels and leaves the rest as they are;
        re-enabling something the user had already turned off is data loss."""
        self.two_labels()
        self.machine.state["domains"]["system"]["disabled"].append("com.example.photos")
        self.machine.flush()
        code, _ = self.run_cli("--preset", "telemetry")
        self.assertEqual(code, 0)
        self.assertEqual(self.machine.commands(),
                         ["disable system/com.example.telemetry",
                          "bootout system/com.example.telemetry"])

    def test_sip_on_never_switches_off_a_sip_off_label_but_can_switch_it_back_on(self):
        """With SIP on launchd restarts a [sip-off] label within seconds, so a
        preset or --disable-all must leave it running — and --enable-all must
        still be able to undo one that was disabled while SIP was off."""
        self.debloat.EMBEDDED_LABELS = (
            "# === Telemetry [telemetry] ===\n"
            "com.example.telemetry             # analytics\n"
            "com.example.respawner [sip-off]   # restarted on demand\n"
        )
        self.machine.add("com.example.telemetry", daemon_plist=True, registered=["system"])
        self.machine.add("com.example.respawner", daemon_plist=True, registered=["system"])
        for argv in (("--preset", "telemetry"), ("--disable-all",)):
            self.run_cli(*argv)
            self.assertNotIn("disable system/com.example.respawner", self.machine.commands())
        self.machine.state["domains"]["system"]["disabled"].append("com.example.respawner")
        self.machine.flush()
        self.run_cli("--enable-all")
        self.assertIn("enable system/com.example.respawner", self.machine.commands())

    def test_restore_puts_back_exactly_the_pre_apply_state(self):
        self.two_labels()
        self.machine.state["domains"]["system"]["disabled"].append("com.example.photos")
        self.machine.flush()
        self.run_cli("--disable-all")
        self.machine.reread()
        self.assertEqual(sorted(self.machine.state["domains"]["system"]["disabled"]),
                         ["com.example.photos", "com.example.telemetry"])
        self.run_cli("--restore")
        self.machine.reread()
        self.assertEqual(self.machine.state["domains"]["system"]["disabled"],
                         ["com.example.photos"])

    def test_restore_dry_run_changes_nothing_on_the_system(self):
        self.two_labels()
        self.run_cli("--disable-all")
        before = self.machine.commands()
        code, out = self.run_cli("--restore", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("[dry-run] would disable 0, enable 2", out)
        self.assertEqual(self.machine.commands(), before)

    def test_mistyped_option_is_rejected_before_anything_runs(self):
        """`--dryrun` used to be ignored, so the apply ran for real."""
        self.two_labels()
        code, _ = self.run_cli("--disable-all", "--dryrun")
        self.assertEqual(code, 2)
        self.assertEqual(self.machine.commands(), [])

    def test_dry_run_never_changes_sip(self):
        calls = []
        self.debloat.set_sip = lambda is_on: calls.append(is_on) or 0
        code, _ = self.run_cli("--disable-sip", "--dry-run")
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])

    def test_dry_run_rejects_sip_even_with_a_previewable_action(self):
        self.two_labels()
        calls = []
        self.debloat.set_sip = lambda is_on: calls.append(is_on) or 0
        actions = (("--preset", "balanced"), ("--enable-all",), ("--disable-all",), ("--restore",))
        for flag in ("--disable-sip", "--enable-sip"):
            self.debloat.is_sip_enabled = lambda flag=flag: flag == "--disable-sip"
            for action in actions:
                with self.subTest(flag=flag, action=action):
                    code, _ = self.run_cli(*action, "--dry-run", flag)
                    self.assertEqual(code, 2)
        self.assertEqual(calls, [])
        self.assertEqual(self.machine.commands(), [])

    def test_apply_exits_non_zero_when_an_override_fails(self):
        self.two_labels()
        self.machine.fail("disable", 1, "Could not modify service: 1: Operation not permitted")
        code, _ = self.run_cli("--disable-all")
        self.assertEqual(code, 1)

    def test_list_output_is_valid_input_for_preset(self):
        """The README promises the round-trip; it breaks if either the comment
        column or the section header stops parsing."""
        self.two_labels()
        _, listed = self.run_cli("--list")
        (self.debloat.PRESETS_DIR / "mine.txt").write_text(listed)
        code, out = self.run_cli("--preset", "mine", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("preset mine: 2 labels", out)

    def test_restore_turns_spotlight_back_on_when_the_apply_turned_it_off(self):
        self.two_labels()
        self.run_cli("--disable-all")
        self.machine.reread()
        self.machine.state["spotlight"] = {"/": "Indexing and searching disabled.",
                                           "/System/Volumes/Data": "Error: unknown indexing state."}
        self.machine.flush()
        self.run_cli("--restore")
        self.assertEqual(self.machine.commands()[-2:], ["mdutil -a -i on", "mdutil -a -E"])

    def test_user_labels_file_extends_the_catalog(self):
        self.two_labels()
        self.debloat.USER_LABELS_FILE.write_text("com.example.extra  # mine\n")
        self.machine.add("com.example.extra", daemon_plist=True, registered=["system"])
        code, out = self.run_cli("--disable-all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("disable  com.example.extra", out)


class BootDaemonTest(FakeMachineTest):
    """cmd_persist_run, the root daemon, against the fake machine: stopped at its
    first sleep after login, or after `passes` of its re-check loop."""

    class Stop(Exception):
        pass

    def setUp(self):
        super().setUp()
        self.debloat.EMBEDDED_LABELS = (
            "# === Telemetry [telemetry] ===\n"
            "com.example.telemetry  # analytics\n"
            "# === Photos ===\n"
            "com.example.photos     # photo analysis\n"
        )
        self.machine.add("com.example.telemetry", daemon_plist=True, registered=["system"],
                         disabled=["system"])
        self.machine.add("com.example.photos", daemon_plist=True, registered=["system"])
        self.debloat.PERSIST_STATE = self.machine.tmp / "persist.json"
        self.debloat.PERSIST_REPORT = self.machine.tmp / "last-run.json"
        self.console_uid = os.stat("/dev/console").st_uid

    def run_daemon(self, labels, between_passes=lambda: None, passes=0):
        self.debloat.PERSIST_STATE.write_text(json.dumps({"uid": self.console_uid, "labels": labels}))
        sleeps = []

        def sleep(seconds):
            if seconds < 1:  # apply_changes settles before it verifies the overrides
                return
            sleeps.append(seconds)
            if len(sleeps) > passes:
                raise self.Stop()
            between_passes()

        original = self.debloat.time.sleep
        self.addCleanup(setattr, self.debloat.time, "sleep", original)
        self.debloat.time.sleep = sleep
        with self.assertRaises(self.Stop):
            self.debloat.cmd_persist_run()

    def test_boot_report_replaces_previous_boot_before_console_login(self):
        self.console_uid += 1  # the configured user is not at the console
        self.debloat.PERSIST_PLIST = self.machine.tmp / "daemon.plist"
        self.debloat.PERSIST_PLIST.touch()
        report = self.debloat.PERSIST_REPORT
        report.write_text(json.dumps({"boot": "old", "respawners": ["com.example.old"]}))
        self.run_daemon(["com.example.photos"])
        run = json.loads(report.read_text())
        self.assertNotEqual(run["boot"], "old")
        self.assertEqual(run["at_boot"]["disabled"], 1)
        self.assertEqual(run["passes"], [])
        self.assertNotIn("login", run)
        self.assertNotIn("respawners", run)
        status = self.debloat.persist_status()
        self.assertEqual(status["last_boot"], run["boot"])
        self.assertIsNone(status["respawners"])

    def test_login_report_precedes_first_watch_pass(self):
        self.run_daemon(["com.example.telemetry"])
        run = json.loads(self.debloat.PERSIST_REPORT.read_text())
        self.assertIn("at_boot", run)
        self.assertIn("at_login", run)
        self.assertEqual(run["passes"], [])
        self.assertNotIn("respawners", run)

    def test_first_watch_pass_adds_to_boot_and_login_report(self):
        self.run_daemon(["com.example.telemetry"], passes=1)
        run = json.loads(self.debloat.PERSIST_REPORT.read_text())
        self.assertIn("at_boot", run)
        self.assertIn("at_login", run)
        self.assertEqual([p["pass"] for p in run["passes"]], [1])
        self.assertEqual(run["respawners"], [])

    def test_daemon_leaves_a_label_disabled_outside_its_set_alone(self):
        self.machine.state["domains"]["system"]["disabled"].append("com.example.photos")
        self.machine.flush()
        self.run_daemon(["com.example.telemetry"])
        self.assertNotIn("enable system/com.example.photos", self.machine.commands())

    def test_daemon_picks_up_a_label_the_user_re_enabled_after_it_started(self):
        """An apply rewrites persist.json; the running daemon must not keep
        re-disabling a label the user switched back on."""
        def user_re_enables_photos():
            self.debloat.PERSIST_STATE.write_text(
                json.dumps({"uid": self.console_uid, "labels": ["com.example.telemetry"]}))
            self.machine.reread()
            self.machine.state["domains"]["system"]["disabled"].remove("com.example.photos")
            self.machine.flush()

        self.machine.state["domains"]["system"]["disabled"].append("com.example.photos")
        self.machine.flush()
        self.run_daemon(["com.example.telemetry", "com.example.photos"],
                        between_passes=user_re_enables_photos, passes=1)
        self.machine.reread()
        self.assertNotIn("com.example.photos", self.machine.state["domains"]["system"]["disabled"])


class MenuTest(FakeMachineTest):
    """The TUI preset menu: which rows it offers, and what enter on one ticks."""

    def setUp(self):
        super().setUp()
        self.debloat.PRESETS_DIR = self.machine.tmp / "presets"
        self.machine.add("com.example.telemetry", daemon_plist=True, registered=["system"])
        self.machine.add("com.example.photos", daemon_plist=True, registered=["system"])
        self.secs, _ = self.sections(
            "# === Telemetry [telemetry] ===",
            "com.example.telemetry  # analytics",
            "# === Photos ===",
            "com.example.photos     # photo analysis",
        )

    def rows(self):
        self.debloat.refresh_state(self.secs)
        return [it.action for it in self.debloat.menu_section(self.secs).items]

    def test_disable_all_row_is_gone_once_everything_is_disabled(self):
        """A row that cannot change anything is a dead end; `all()` flipped to
        `any()` here leaves it on screen for every partly-disabled machine."""
        self.assertIn("disable-all", self.rows())
        self.machine.state["domains"]["system"]["disabled"] += [
            "com.example.telemetry", "com.example.photos"]
        self.machine.flush()
        self.assertEqual(self.rows(), ["preset:telemetry", "preset:balanced", "enable-all"])

    def test_enable_all_row_appears_as_soon_as_one_label_is_disabled(self):
        """The panic button must not need every label disabled to show up."""
        self.assertNotIn("enable-all", self.rows())
        self.machine.state["domains"]["system"]["disabled"].append("com.example.photos")
        self.machine.flush()
        self.assertIn("enable-all", self.rows())

    def test_preset_row_does_not_re_enable_a_label_outside_it(self):
        """Same data loss `--preset` is guarded against, on the menu path: the
        photos label the user had already turned off must stay off."""
        self.machine.state["domains"]["system"]["disabled"].append("com.example.photos")
        self.machine.flush()
        self.debloat.refresh_state(self.secs)
        self.debloat.select_for_action(self.secs, "preset:telemetry")
        self.debloat.apply_changes(self.secs)
        self.assertEqual(self.machine.commands(),
                         ["disable system/com.example.telemetry",
                          "bootout system/com.example.telemetry"])


class SpotlightStateTest(FakeMachineTest):
    def test_disabled_with_mdutil_d_reads_as_off_not_rebuilding(self):
        """After `mdutil -a -d` the Data volume answers "unknown indexing state",
        the same text a wiped index gives while it rebuilds; only `/` says
        disabled. Reading Data reported a switched-off Spotlight as INDEXING."""
        self.machine.state["spotlight"] = {"/": "Indexing and searching disabled.",
                                           "/System/Volumes/Data": "Error: unknown indexing state."}
        self.machine.flush()
        self.assertEqual(self.debloat.spotlight_state(), "off")

    def test_rebuilding_index_reads_as_indexing(self):
        self.machine.state["spotlight"] = {"/": "Error: unknown indexing state.",
                                           "/System/Volumes/Data": "Error: unknown indexing state."}
        self.machine.flush()
        self.assertEqual(self.debloat.spotlight_state(), "indexing")


class SpotlightRowTest(FakeMachineTest):
    def test_rebuilding_index_is_a_third_row_state_not_a_ticked_box(self):
        """The row is tri-state: collapsing it back to `disabled` bool alone
        loses the rebuild, and the row reads as plainly on while mds churns."""
        section = self.debloat.spotlight_section()
        item = section.items[0]
        self.assertEqual(item.state, "on")
        self.assertEqual(item.comment, self.debloat.SPOTLIGHT_COMMENT)

        self.machine.state["spotlight"]["/"] = "Error: unknown indexing state."
        self.machine.flush()
        self.debloat.refresh_spotlight(section)
        self.assertEqual(item.state, "indexing")
        self.assertFalse(item.disabled)
        self.assertEqual(item.comment, self.debloat.SPOTLIGHT_INDEXING)


class ProgressTest(unittest.TestCase):
    def test_nothing_is_written_when_stdout_is_not_a_terminal(self):
        """The in-place line is \\r padding; letting it reach a pipe fills a
        scripted `--disable-all` log with control characters."""
        debloat = load_debloat()
        piped = io.StringIO()
        with contextlib.redirect_stdout(piped):
            debloat.progress("  disabling  1/9  com.example.thing")
        self.assertEqual(piped.getvalue(), "")

        tty = io.StringIO()
        tty.isatty = lambda: True
        original = os.get_terminal_size
        os.get_terminal_size = lambda *a: os.terminal_size((120, 40))
        try:
            with contextlib.redirect_stdout(tty):
                debloat.progress("  disabling  1/9  com.example.thing")
        finally:
            os.get_terminal_size = original
        self.assertEqual(tty.getvalue(),
                         "\r" + "  disabling  1/9  com.example.thing".ljust(78) + "\r")


class DomainStateParseTest(unittest.TestCase):
    """`launchctl print <domain>` output, verbatim shape, with the neighbouring
    blocks that must not leak into either set."""

    OUTPUT = """\
system = {
\tactive count = 588
\tattractive services = {
\t\tcom.apple.MessagesBlastDoorService
\t}
\tservices = {
\t\t     441      - \tcom.apple.runningboardd
\t\t       0   (pe) \tcom.apple.kernelmanager_helper
\t\t       0      1 \tcom.apple.wifiFirmwareLoader
\t}
\tendpoints = {
\t\t\tcom.apple.not.a.service
\t}
\tdisabled services = {
\t\t"com.apple.tipsd" => disabled
\t\t"org.openvpn.helper" => enabled
\t}
}
"""

    def test_services_and_disabled_blocks_are_read_separately(self):
        debloat = load_debloat()
        original = subprocess.run
        def fake_run(cmd, **kwargs):
            assert cmd[:2] == ["launchctl", "print"], cmd
            return subprocess.CompletedProcess(cmd, 0, self.OUTPUT, "")
        subprocess.run = fake_run
        try:
            registered, disabled = debloat.domain_state("system")
        finally:
            subprocess.run = original
        self.assertEqual(registered, {"com.apple.runningboardd": 441,
                                      "com.apple.kernelmanager_helper": 0,
                                      "com.apple.wifiFirmwareLoader": 0})
        self.assertEqual(disabled, {"com.apple.tipsd"})


class CatalogStatsTest(unittest.TestCase):
    """Catalog sizes are counted from EMBEDDED_LABELS. A literal 270 in help,
    README or package.json is how that number goes stale the next time a
    label is added."""

    def setUp(self):
        self.debloat = load_debloat()

    def test_stats_match_a_fresh_parse_of_embedded_labels(self):
        stats = self.debloat.catalog_stats()
        sections = self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS)
        self.assertEqual(stats.total, sum(len(s.items) for s in sections))
        self.assertEqual(stats.sections, len(sections))
        self.assertLess(stats.telemetry, stats.balanced)
        self.assertLess(stats.balanced, stats.total)
        self.assertEqual(stats.beyond_balanced, stats.total - stats.balanced)

    def test_adding_a_label_changes_the_count(self):
        before = self.debloat.catalog_stats()
        self.debloat.EMBEDDED_LABELS += (
            "\n# === Extra [balanced] ===\ncom.example.extra  # x\n")
        after = self.debloat.catalog_stats()
        self.assertEqual(after.total, before.total + 1)
        self.assertEqual(after.balanced, before.balanced + 1)
        self.assertEqual(after.telemetry, before.telemetry)

    def test_help_interpolates_stats_rather_than_a_literal(self):
        self.debloat.EMBEDDED_LABELS = (
            "# === Telemetry [telemetry] ===\ncom.example.a  # a\n"
            "# === Siri [balanced] ===\ncom.example.b  # b\n"
            "# === Photos ===\ncom.example.c  # c\n"
        )
        text = self.debloat.help_text()
        self.assertIn("Catalog: 3 labels in 3 sections", text)
        self.assertIn("telemetry   1 labels", text)
        self.assertIn("balanced    2 labels", text)
        self.assertIn("disable-all 3 labels", text)

    def test_readme_counts_match_the_catalog(self):
        """CI: extras/sync-readme.py --check. Adding a label without running
        the script must fail here, not ship a README that still says 270."""
        stale = self.debloat.sync_docs(REPO, check=True)
        self.assertEqual(stale, [], "run python3 extras/sync-readme.py")

    def test_sync_docs_rewrites_a_stale_marker(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = Path(tmpdir.name)
        (tmp / "README.md").write_text(
            "\n".join([
                "Interactive console util to disable 1 non-essential",
                "Spotlight row and 1 launchd services grouped",
                "With SIP on, 1 labels can be kept off. Turn SIP off from the menu and all 1 can.",
                "| Labels you can disable | 1 | all 1 |",
                "the other 1 labels — marked",
                "Those 1 are the `[sip-off]` labels",
                "beta enrollment (1)",
                "iMessage, Family (1)",
                "| `--preset telemetry` | 1 | 1 | nothing",
                "| `--preset balanced` | 1 | 1 | Siri",
                "| `--disable-all` | 1 | 1 | balanced",
                "bridgeOS — 1 labels",
                "1 labels sit between",
                "1 labels across 1 sections",
                "Siri / voice assistant (1)",
                "Apple Intelligence — Tahoe (1)",
                "More AI / Apple Intelligence (1)",
                "Diagnostics extras (1)",
                "AMP) suite (1)",
                "Media streaming (1)",
                "Safari + Safari extras (1)",
                "Game Center + game controllers (1)",
                "Family / Parental controls (1)",
                "Beta program enrollment (1)",
                "iMessage / FaceTime / phone relay (1)",
                "Reminders + AddressBook (1)",
                "AirPlay / Continuity Capture (1)",
                "✓ 1 labels + Spotlight",
                "works with SIP on (1 labels)",
                "",
            ]))
        (tmp / "package.json").write_text(
            '{"description": "disable 1 non-essential macOS"}\n')
        stale = self.debloat.sync_docs(tmp)
        self.assertEqual(stale, ["README.md", "package.json"])
        total = str(self.debloat.catalog_stats().total)
        readme = (tmp / "README.md").read_text()
        self.assertIn(f"disable {total} non-essential", readme)
        self.assertNotIn("<!--n:", readme)
        self.assertIn(f"disable {total} non-essential",
                      (tmp / "package.json").read_text())
        self.assertEqual(self.debloat.sync_docs(tmp, check=True), [])

    def test_charge_limiting_daemons_are_in_no_preset(self):
        """Disabling these was reported to break charge limiting, so a preset
        that promises to cost nothing must not take them."""
        for sec in self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS):
            for it in sec.items:
                if it.label in ("com.apple.perfpowermetricd", "com.apple.powerlogHelperd"):
                    self.assertEqual(sec.preset, "", it.label)

    def test_campo_is_app_launcher_not_an_ai_preset(self):
        """campo hosts Cmd-Space on 27. Keep it listed so you can still turn
        it off, but it is how you launch apps — not Siri — and balanced
        must not take it."""
        found = None
        for sec in self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS):
            for it in sec.items:
                if it.label == "com.apple.campo":
                    found = (sec, it)
                    break
        self.assertIsNotNone(found, "com.apple.campo must stay in the catalog")
        sec, it = found
        self.assertEqual(sec.preset, "")
        title = sec.title.lower()
        self.assertNotIn("siri", title)
        self.assertNotIn("intelligence", title)
        self.assertNotRegex(title, r"\bai\b")
        self.assertIn("cmd-space", it.comment.lower())

    def test_translationd_stays_listed_but_in_no_preset(self):
        """Off on macOS 27, Finder Quick Look of audio/video spins at ~85%
        CPU. Listed so --enable-all and --restore still bring it back."""
        presets = [sec.preset for sec in self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS)
                   for it in sec.items if it.label == "com.apple.translationd"]
        self.assertEqual(presets, [""])

    def test_fskit_stays_listed_but_in_no_preset(self):
        """Off on macOS 27, exFAT/FAT drives fail to mount. Listed so
        --enable-all and --restore still bring them back."""
        fskit = ("com.apple.filesystems.fskitd", "com.apple.fskit.fskit_agent",
                 "com.apple.fskit.fskit_helper")
        presets = [sec.preset for sec in self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS)
                   for it in sec.items if it.label in fskit]
        self.assertEqual(presets, ["", "", ""])


class MacosGateTest(unittest.TestCase):
    def setUp(self):
        self.debloat = load_debloat()

    def test_gte_hides_keepalive_on_tahoe(self):
        self.assertTrue(self.debloat.macos_matches(">=27", 27))
        self.assertFalse(self.debloat.macos_matches(">=27", 26))
        self.assertTrue(self.debloat.macos_matches("macos>=27", 27))

    def test_section_header_keeps_balanced_and_macos_tags(self):
        src = """\
# === Spotlight KeepAlive [macos>=27] ===
com.apple.metadata.mds                        # server
# === Siri / voice [balanced] ===
com.apple.assistantd                          # siri
"""
        secs = self.debloat.parse_labels(src)
        self.assertEqual(secs[0].macos, ">=27")
        self.assertEqual(secs[0].preset, "")
        self.assertEqual(secs[1].preset, "balanced")
        self.assertEqual(secs[1].macos, "")

    def test_drop_keepalive_section_on_26(self):
        src = """\
# === Spotlight KeepAlive [macos>=27] ===
com.apple.metadata.mds                        # server
com.apple.corespotlightd                      # cs
# === Siri / voice [balanced] ===
com.apple.assistantd                          # siri
"""
        secs = self.debloat.parse_labels(src)
        skipped = self.debloat.drop_wrong_macos(secs, major=26)
        self.assertEqual(skipped, ["com.apple.metadata.mds", "com.apple.corespotlightd"])
        self.assertEqual([s.title for s in secs], ["Siri / voice"])

    def test_keep_keepalive_section_on_27(self):
        src = """\
# === Spotlight KeepAlive [macos>=27] ===
com.apple.metadata.mds                        # server
"""
        secs = self.debloat.parse_labels(src)
        skipped = self.debloat.drop_wrong_macos(secs, major=27)
        self.assertEqual(skipped, [])
        self.assertEqual(len(secs[0].items), 1)

    def test_catalog_gates_keepalive_not_apple_intelligence(self):
        """KeepAlive mds is 27-only; the AI labels next to it stay in balanced."""
        secs = self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS)
        gated = [s for s in secs if s.macos == ">=27"]
        self.assertEqual(len(gated), 1)
        ka = [it.label for it in gated[0].items]
        self.assertIn("com.apple.metadata.mds", ka)
        self.assertIn("com.apple.corespotlightd", ka)
        self.assertNotIn("com.apple.callintelligenced", ka)
        self.assertEqual(len(ka), 10)
        self.assertNotIn("com.apple.Spotlight", ka)
        speech = [it.label for s in secs if "Speech" in s.title for it in s.items]
        self.assertIn("com.apple.speech.speechsynthesisd.arm64", speech)
        self.assertIn("com.apple.speech.speechsynthesisd.x86_64", speech)
        skipped = self.debloat.drop_wrong_macos(
            self.debloat.parse_labels(self.debloat.EMBEDDED_LABELS), major=26)
        self.assertIn("com.apple.metadata.mds", skipped)
        self.assertNotIn("com.apple.callintelligenced", skipped)
        self.assertNotIn("com.apple.speech.speechsynthesisd.x86_64", skipped)


if __name__ == "__main__":
    unittest.main()
