import contextlib
import io
import sys
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

TOOL = Path(__file__).resolve().parents[1] / "siso-machine-audit"
loader = importlib.machinery.SourceFileLoader("siso_machine_audit", str(TOOL))
spec = importlib.util.spec_from_loader("siso_machine_audit", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)


class SummaryTests(unittest.TestCase):
    def invoke(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mod.main(["--summary-json", *extra])
        self.assertNotIn("CANARY", out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def test_only_public_counts_cross_the_boundary(self):
        report = {
            "schema": "CANARY-schema", "ts": 123456789, "status": "CRITICAL",
            "system": {"host": "CANARY-host", "os": "darwin", "CANARY-mount": "/CANARY-path"},
            "mcp": {"gateway": {"backends": {"CANARY-backend": "CANARY-url"}}},
            "agents": {"CANARY-user": {"pid": 123456, "argv": ["CANARY-flag"]}},
            "daemons": {"failed_units": ["CANARY-service"]},
            "disk_os": {"sqlite_dbs": [{"path": "/CANARY-db"}]},
            "leaks": {"CANARY-kind": [{"name": "CANARY-container"}]},
            "permission_popup": {"CANARY-popup": 1234}, "reap": {"CANARY-action": True},
            "findings": [
                {"severity": "WARN", "code": "dead-jobs", "detail": "CANARY-job"},
                {"severity": "WARN", "code": "dead-jobs", "CANARY-key": "CANARY-value"},
                {"severity": "CRITICAL", "code": "mcp-gateway-down", "detail": "CANARY-ip"},
                {"severity": "WARN", "code": "dead-jobs-CANARY-dynamic"},
                {"severity": "INFO", "code": "CANARY-unknown"},
            ],
        }
        with mock.patch.object(mod, "collect_report", return_value=report):
            rc, out, err = self.invoke()
        self.assertEqual((rc, err), (1, ""))
        counts = dict.fromkeys((
            "duplicate-stdio-mcp", "permission-popup", "orphaned-pg16", "orphaned-headless-chrome",
            "orphaned-ffmpeg", "stale-dev-docker", "failed-systemd-units", "forbidden-laptop-bloat",
            "vm-ram-oversubscribed", "vm-cpu-oversubscribed", "hyper-frequent-launchagents",
            "held-back-runners", "vm-disk-high", "tmpfs-high", "sqlite-wal-bloat", "sqlite-bloat",
            "stale-agents",
        ), 0)
        counts.update({"dead-jobs": 2, "mcp-gateway-down": 1, "other": 2})
        doc = json.loads(out)
        self.assertEqual(doc, {
            "schema": "siso.machine-audit-summary/1", "os": "macos", "status": "critical",
            "severity_counts": {"critical": 1, "warn": 3, "info": 1}, "code_counts": counts,
        })
        for key in ("severity_counts", "code_counts"):
            self.assertTrue(all(type(n) is int for n in doc[key].values()))

    def test_summary_alias_is_counts_only(self):
        report = {"status": "HEALTHY", "system": {"os": "linux"}, "findings": []}
        with mock.patch.object(mod, "collect_report", return_value=report), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(mod.main(["--summary"]), 0)
            self.assertEqual(json.loads(out.getvalue()), mod.audit_summary(report))

    def test_bad_options_never_collect(self):
        with mock.patch.object(mod, "collect_report") as collect:
            for flags in (("--json",), ("--reap",), ("--pg-min-age-min", "CANARY-age"), ("--CANARY",)):
                with self.subTest(flags=flags):
                    self.assertEqual(self.invoke(*flags), (2, "", "Invalid summary options\n"))
            collect.assert_not_called()

    def test_failures_do_not_echo_diagnostics(self):
        def broken():
            print("CANARY-stdout")
            print("CANARY-stderr", file=sys.stderr)
            raise RuntimeError("/CANARY-exception")
        expected = (2, "", "Audit summary unavailable\n")
        with mock.patch.object(mod, "collect_processes", side_effect=broken):
            self.assertEqual(self.invoke(), expected)
        report = {"system": {"os": "linux"}, "status": "CANARY-status", "findings": []}
        with mock.patch.object(mod, "collect_report", return_value=report):
            self.assertEqual(self.invoke(), expected)
            report.update(status="WARN", findings=[{"severity": "CANARY-severity"}])
            self.assertEqual(self.invoke(), expected)

    def test_observe_popup_without_state_or_actions(self):
        names = ("collect_processes", "probe_system", "detect_orphaned_pg", "detect_orphaned_chrome",
                 "detect_orphaned_ffmpeg", "probe_mcp", "probe_agents", "probe_daemons",
                 "probe_stale_docker", "probe_disk_os")
        ps = f"900 {os.getuid()} /CANARY/TCC.framework/Support/tccd"
        with mock.patch.multiple(mod, **{name: mock.DEFAULT for name in names}) as probes, \
                mock.patch.object(mod.platform, "system", return_value="Darwin"), \
                mock.patch.object(mod, "_run") as run, mock.patch.object(mod.os, "kill") as kill, \
                mock.patch.multiple(Path, mkdir=mock.DEFAULT, write_text=mock.DEFAULT,
                                    unlink=mock.DEFAULT, read_text=mock.DEFAULT) as paths:
            for probe in probes.values():
                probe.return_value = []
            probes["probe_daemons"].return_value = {}
            probes["probe_agents"].return_value = {"stale_over_12h": []}
            probes["probe_disk_os"].return_value = {}
            for stuck, healthy, status, rc in ((False, True, "ok", 0), (True, True, "warn", 0),
                                                (True, False, "critical", 1)):
                probes["probe_system"].return_value = {"os": "CANARY-os" if stuck else "linux"}
                probes["probe_mcp"].return_value = {"gateway": {"ok": healthy}, "duplicate_stdio_count": 0}
                sample = "CFUserNotificationReceiveResponse" if stuck else "idle"
                run.side_effect = [(0, ps, ""), (0, sample, "")]
                result, out, err = self.invoke()
                self.assertEqual((result, err), (rc, ""))
                doc = json.loads(out)
                self.assertEqual(doc["status"], status)
                self.assertEqual(doc["os"], "other" if stuck else "linux")
                self.assertEqual(doc["code_counts"]["permission-popup"], int(stuck))
            kill.assert_not_called()
            for operation in paths.values():
                operation.assert_not_called()


class MachineAuditTests(unittest.TestCase):
    def test_a_job_whose_program_is_gone_is_named(self):
        with tempfile.TemporaryDirectory() as home:
            units, agents = Path(home, ".config/systemd/user"), Path(home, "Library/LaunchAgents")
            units.mkdir(parents=True), agents.mkdir(parents=True), Path(home, "bin").mkdir()
            Path(home, "bin/here").touch()
            (units / "ok.service").write_text("[Service]\nExecStart=-%h/bin/here --out %h/later.json\n")
            (units / "gone.service").write_text("[Service]\nExecStart=/usr/bin/bash %h/tools/gone.sh\n")
            (units / "dangling.service").symlink_to(units / "nowhere")
            (agents / "ok.plist").write_bytes(plistlib.dumps({"ProgramArguments": ["/bin/bash", "-lc", f"{home}/bin/here > {home}/x.log"]}))
            (agents / "gone.plist").write_bytes(plistlib.dumps({"ProgramArguments": [f"{home}/bin/gone", "tick"]}))
            self.assertEqual(["gone.plist (~/bin/gone)", "gone.service (~/tools/gone.sh)"], mod.dead_jobs(home))

    def test_parse_etime_seconds(self):
        self.assertEqual(mod.parse_etime_seconds("00:45"), 45)
        self.assertEqual(mod.parse_etime_seconds("12:34"), 754)
        self.assertEqual(mod.parse_etime_seconds("02:18:32"), 8312)
        self.assertEqual(mod.parse_etime_seconds("1-15:28:05"), 86400 + 15 * 3600 + 28 * 60 + 5)

    def test_detect_orphaned_pg_skips_active_and_homebrew(self):
        ps_text = "\n".join([
            "  787     1  1024  0.0 06-06:00:00 /opt/homebrew/opt/postgresql@16/bin/postgres -D /opt/homebrew/var/postgresql@16",
            " 4001     1  3100  0.0    03:10:00 /opt/homebrew/Cellar/postgresql@16/bin/postgres -D /tmp/vr05-AbCd12/data",
            " 4002  4001  1000  0.0    03:10:00 postgres: checkpointer",
            " 5001     1  3100  0.0    03:10:00 /opt/homebrew/Cellar/postgresql@16/bin/postgres -D /tmp/vr05-Live99/data",
            " 5002  5001  2000  0.0    03:10:00 postgres: postgres box [local] idle",
            " 6001     1  3100  0.0       02:00 /opt/homebrew/Cellar/postgresql@16/bin/postgres -D /tmp/vr05-Fresh1/data",
        ])
        procs = mod.parse_ps_rows(ps_text)
        orphans = mod.detect_orphaned_pg(procs, min_age_s=1800)
        self.assertEqual([o["pid"] for o in orphans], [4001])

    def test_probe_mcp_ignores_gateway_children_and_flags_agent_duplicates(self):
        ps_text = "\n".join([
            " 1000     1 30000  0.0    01:00:00 node /home/user/.local/share/siso-os-live/bin/siso-mcp-gateway.mjs",
            " 1001  1000 50000  0.0    01:00:00 node /home/user/Projects/siso-token-factory/bin/tf-mcp.ts",
            " 2000   900 90000  0.0    00:10:00 agy acp",
            " 2001  2000 85000  0.0    00:10:00 node /home/user/Projects/siso-token-factory/bin/tf-mcp.ts",
            " 2002  2000 70000  0.0    00:10:00 node /home/user/Projects/siso-agent-stack/bin/siso-spells-mcp.ts",
        ])
        procs = mod.parse_ps_rows(ps_text)
        orig_url = mod.GATEWAY_HEALTH_URL
        try:
            mod.GATEWAY_HEALTH_URL = "http://127.0.0.1:1/unreachable"
            res = mod.probe_mcp(procs)
        finally:
            mod.GATEWAY_HEALTH_URL = orig_url
        self.assertEqual(res["duplicate_stdio_count"], 2)
        self.assertEqual({d["pid"] for d in res["duplicate_stdio"]}, {2001, 2002})

    def test_only_a_critical_finding_makes_the_run_fail(self):
        names = ("collect_processes", "probe_system", "detect_orphaned_pg", "detect_orphaned_chrome", "detect_orphaned_ffmpeg", "probe_mcp", "probe_agents",
                 "probe_daemons", "probe_stale_docker", "probe_disk_os", "permission_popup", "render_human")
        for severities, code in ((), 0), (("WARN",), 0), (("WARN", "CRITICAL"), 1):
            found = [{"severity": s, "code": "x", "detail": "y"} for s in severities]
            with mock.patch.multiple(mod, build_findings=mock.Mock(return_value=found), **{n: mock.DEFAULT for n in names}):
                self.assertEqual(mod.main([]), code, severities)

    def test_build_findings_flags_vm_oversubscription(self):
        report = {
            "system": {"os": "darwin", "ram_total_mib": 16384.0, "cores": 10},
            "mcp": {"gateway": {"ok": True}, "duplicate_stdio_count": 0, "duplicate_stdio_rss_mib": 0.0},
            "daemons": {
                "running_lima_ram_gib": 13.0,
                "running_lima_vcpus": 12,
                "hyper_frequent_launchagents": ["com.siso.fast(10s)"],
                "held_back_runners": ["actions.runner.o-r.bare"],
            },
            "leaks": {"orphaned_pg": [], "stale_docker": []},
            "disk_os": {
                "sqlite_dbs": [
                    {"path": "/u/atlas.sqlite", "main_gib": 4.3, "wal_mib": 0.0},
                    {"path": "/u/t3.sqlite", "main_gib": 4.9, "wal_mib": 128.0},
                ]
            },
            "agents": {"stale_over_12h": []},
        }
        codes = {f["code"] for f in mod.build_findings(report)}
        self.assertIn("held-back-runners", codes)
        self.assertIn("vm-ram-oversubscribed", codes)
        self.assertIn("vm-cpu-oversubscribed", codes)
        self.assertIn("hyper-frequent-launchagents", codes)
        self.assertIn("sqlite-bloat", codes)
        # Only t3.sqlite should be flagged, not knowledge-graph atlas.sqlite
        bloat_details = [f["detail"] for f in mod.build_findings(report) if f["code"] == "sqlite-bloat"]
        self.assertEqual(len(bloat_details), 1)
        self.assertIn("t3.sqlite", bloat_details[0])

    def test_probe_daemons_flags_only_loaded_runners_macos_holds_back(self):
        with tempfile.TemporaryDirectory() as home:
            agents = Path(home) / "Library/LaunchAgents"
            agents.mkdir(parents=True)
            for label, extra in {
                "actions.runner.o-r.bare": {},
                "actions.runner.o-r.fixed": {"ProcessType": "Interactive", "Nice": 15},
                "actions.runner.o-r.off": {},
                "com.siso.other": {"StartInterval": 5},
            }.items():
                (agents / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, **extra}))
            listed = "PID\tStatus\tLabel\n11\t0\tactions.runner.o-r.bare\n12\t0\tactions.runner.o-r.fixed\n-\t0\tcom.siso.other\n9\t0\tcom.apple.x\n"
            with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(mod, "_run", return_value=(0, listed, "")), \
                    mock.patch.object(mod, "_probe_lima_vms", return_value=[]):
                got = mod.probe_daemons({"os": "darwin"})
        self.assertEqual(got["held_back_runners"], ["actions.runner.o-r.bare"])
        self.assertEqual(got["hyper_frequent_launchagents"], ["com.siso.other(5s)"])
        self.assertEqual([got[k] for k in ("non_apple_launchagents_loaded", "non_apple_launchagents_running", "gh_action_runners_loaded")], [3, 2, 2])

    def test_detect_orphaned_chrome_is_fail_closed(self):
        home_tmp = os.path.expanduser("~/tmp")
        ps_text = "\n".join([
            # 1. User's foreground Chrome (no --headless, no tmp profile) -> NEVER touch
            "  387     1 38416  0.0 06-10:00:00 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            # 2. T3 server-browser chrome-headless-shell (.t3/userdata) -> NEVER touch
            "80844 59959 11040  0.0 01-07:00:00 /home/user/.t3/tools/chrome-headless-shell --headless --user-data-dir=/home/user/.t3/userdata/server-browser/profiles/default about:blank",
            # 3. Live test parent (PPID=9100) -> NEVER touch
            " 9101  9100 85000  1.2    00:25:00 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --user-data-dir=/tmp/playwright_ui-parity-Live01 about:blank",
            # 4. Too young (02:00 < 10m) -> NEVER touch
            " 9201     1 85000  0.0       02:00 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --user-data-dir=/tmp/playwright_native-watch-Fresh1/p-1 about:blank",
            # 5. Old PPID=1 but active CDP socket -> NEVER touch
            " 9301     1 85000  0.0    01:00:00 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --user-data-dir=/tmp/playwright_ui-parity-ActiveCdp about:blank",
            # 6. Genuine leaked headless test Chrome (PPID=1, >10m, 0 CDP, + 2 helpers) -> REAP
            f" 9401     1 40960  0.0    03:40:00 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --user-data-dir={home_tmp}/playwright_native-watch-Leak1/p-1 about:blank",
            f" 9402  9401 20480  0.0    03:40:00 /Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper --type=gpu-process --user-data-dir={home_tmp}/playwright_native-watch-Leak1/p-1",
            f" 9403  9401 30720  0.0    03:40:00 /Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Helper (Renderer).app/Contents/MacOS/Google Chrome Helper (Renderer) --type=renderer --user-data-dir={home_tmp}/playwright_native-watch-Leak1/p-1",
            # 7. Crashpad handler (PPID=1) -> ignored as non-main
            " 9404     1  1024  0.0    03:40:00 /Applications/Google Chrome.app/Contents/Frameworks/Helpers/chrome_crashpad_handler --database=/tmp/x",
        ])
        procs = mod.parse_ps_rows(ps_text)
        orphans = mod.detect_orphaned_chrome(
            procs,
            min_age_s=600,
            has_cdp_client=lambda pid: pid == 9301,
        )
        self.assertEqual([o["pid"] for o in orphans], [9401])
        self.assertEqual(sorted(orphans[0]["helper_pids"]), [9402, 9403])
        self.assertEqual(orphans[0]["rss_mib"], 90.0)

        report = {
            "system": {"os": "darwin", "ram_total_mib": 16384.0, "cores": 10},
            "mcp": {"gateway": {"ok": True}, "duplicate_stdio_count": 0, "duplicate_stdio_rss_mib": 0.0},
            "daemons": {"running_lima_ram_gib": 4.0, "running_lima_vcpus": 4, "hyper_frequent_launchagents": []},
            "leaks": {"orphaned_pg": [], "orphaned_chrome": orphans, "stale_docker": []},
            "disk_os": {"sqlite_dbs": []},
            "agents": {"stale_over_12h": []},
        }
        codes = {f["code"] for f in mod.build_findings(report)}
        self.assertIn("orphaned-headless-chrome", codes)
    def test_chrome_profiles_are_judged_and_removed_by_their_real_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            tmp, home = os.path.join(root, "tmp"), os.path.join(root, "home")
            leak = os.path.join(tmp, "playwright_native-watch-Leak1", "p-1")
            kept = os.path.join(home, "puppeteer_dev_chrome_profile-x")
            for d in (leak, kept, os.path.join(tmp, "playwright_native-watch-Leak1", "p-2")):
                os.makedirs(d)
            os.symlink(kept, os.path.join(tmp, "playwright_link"))
            escapes = [os.path.join(tmp, "..", "home", "puppeteer_dev_chrome_profile-x"), f"{tmp}/playwright_link", tmp]
            with mock.patch.dict(os.environ, HOME=home), mock.patch.object(mod, "DISPOSABLE_CHROME_ROOTS", (tmp + "/",)), \
                    mock.patch.object(mod.os, "kill", side_effect=ProcessLookupError):
                for bad in escapes:
                    self.assertEqual(mod._disposable_chrome_parts(bad, home + "/none/"), (), bad)
                rows = [{"pid": 999999, "helper_pids": [], "user_data_dir": d} for d in (leak, *escapes)]
                res = mod.reap_orphaned_chrome(rows)
            self.assertEqual(res["removed_dirs"], [leak])
            self.assertTrue(os.path.isdir(kept))
            self.assertTrue(os.path.isdir(os.path.join(tmp, "playwright_native-watch-Leak1", "p-2")))

    def test_parse_guest_df_output(self):
        raw = "\n".join([
            "Filesystem     1B-blocks        Used   Available Capacity Mounted on",
            "/dev/vda1    62277025792 50465865728 11811160064      82% /",
        ])
        parsed = mod._parse_guest_df_output(raw)
        self.assertEqual(parsed, {"total_gib": 58.0, "used_gib": 47.0, "avail_gib": 11.0, "use_pct": 82})
        self.assertIsNone(mod._parse_guest_df_output("invalid output"))

    def test_probe_lima_disk_image_prefers_disk_and_ignores_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = Path(tmp)
            # Symlink must be ignored
            target = inst / "real"
            target.write_bytes(b"x" * 1024)
            (inst / "disk").symlink_to(target)
            self.assertEqual(mod._probe_lima_disk_image(str(inst)), {})

            # Sparse regular `disk` file preferred over diffdisk
            (inst / "disk").unlink()
            with open(inst / "disk", "wb") as fh:
                fh.truncate(4 * (1 << 30))
            (inst / "diffdisk").write_bytes(b"y" * 2048)
            info = mod._probe_lima_disk_image(str(inst))
            self.assertEqual(info["disk_path"], str(inst / "disk"))
            self.assertEqual(info["disk_logical_gib"], 4.0)
            self.assertLessEqual(info["disk_allocated_gib"], 4.0)

    def test_probe_lima_vms_discovers_worker_home_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "lima-home"
            inst = home / "worker-ci"
            inst.mkdir(parents=True)
            with open(inst / "disk", "wb") as fh:
                fh.truncate(60 * (1 << 30))
            list_line = json.dumps({
                "name": "worker-ci",
                "status": "Running",
                "cpus": 6,
                "memory": 6 * (1 << 30),
                "dir": str(inst),
            })
            df_out = (
                "Filesystem 1B-blocks Used Available Capacity Mounted on\n"
                "/dev/vda1 62277025792 50465865728 11811160064 82% /\n"
            )
            def fake_run(cmd, **kwargs):
                if cmd[1] == "list":
                    return SimpleNamespace(returncode=0, stdout=list_line + "\n")
                return SimpleNamespace(returncode=0, stdout=df_out)

            with mock.patch.object(mod, "_resolve_limactl", return_value="/fake/limactl"), \
                 mock.patch.object(mod, "_lima_homes", return_value=[str(home), str(home)]), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                vms = mod._probe_lima_vms()
            self.assertEqual(len(vms), 1)
            self.assertEqual(vms[0]["name"], "worker-ci")
            self.assertEqual(vms[0]["disk_logical_gib"], 60.0)
            self.assertEqual(vms[0]["guest_disk"]["use_pct"], 82)
            self.assertEqual(vms[0]["guest_disk"]["avail_gib"], 11.0)

    def test_build_findings_vm_disk_high(self):
        base = {
            "system": {"os": "darwin", "ram_total_mib": 16384.0, "cores": 8},
            "mcp": {"gateway": {"ok": True}, "duplicate_stdio_count": 0, "duplicate_stdio_rss_mib": 0.0},
            "daemons": {
                "running_lima_ram_gib": 6.0,
                "running_lima_vcpus": 6,
                "hyper_frequent_launchagents": [],
                "running_lima_vms": [
                    {
                        "name": "worker-ci",
                        "disk_allocated_gib": 45.0,
                        "disk_logical_gib": 60.0,
                        "guest_disk": {"total_gib": 58.0, "used_gib": 47.0, "avail_gib": 11.0, "use_pct": 82},
                    },
                    {
                        "name": "healthy-vm",
                        "disk_allocated_gib": 10.0,
                        "disk_logical_gib": 50.0,
                        "guest_disk": {"total_gib": 48.0, "used_gib": 20.0, "avail_gib": 28.0, "use_pct": 42},
                    },
                ],
            },
            "leaks": {"orphaned_pg": [], "stale_docker": []},
            "disk_os": {"sqlite_dbs": []},
            "agents": {"stale_over_12h": []},
        }
        findings = [f for f in mod.build_findings(base) if f["code"] == "vm-disk-high"]
        self.assertEqual(len(findings), 1)
        self.assertIn("worker-ci", findings[0]["detail"])
        self.assertIn("82%", findings[0]["detail"])

    def test_a_permission_popup_nobody_clicks_gets_a_no_after_half_an_hour(self):
        ps = f"  163 0 /x/TCC.framework/Support/tccd\n  900 {os.getuid()} /x/TCC.framework/Support/tccd\n"
        stuck, idle = "+ 768 CFUserNotificationReceiveResponse", "+ 768 mach_msg2_trap"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(mod.platform, "system", return_value="Darwin"), \
                mock.patch.object(mod.os, "kill") as kill, mock.patch.object(mod, "_run") as run:
            state = Path(tmp, "s/popup.json")
            def look(sample, now, answer=True):
                run.side_effect = lambda cmd, timeout=5: (0, ps if cmd[0] == "ps" else sample if cmd[1] == "900" else "", "")
                return mod.permission_popup(answer, state, now=now)
            self.assertEqual((look(stuck, 1000)["answered_no"], state.exists()), (False, True))
            self.assertIsNone(look(idle, 1100))  # somebody clicked it: the clock starts again next time
            look(stuck, 2000)
            self.assertEqual(look(stuck, 3700)["waiting_min"], 28)
            self.assertFalse(look(stuck, 9000, answer=False)["answered_no"])
            kill.assert_not_called()
            self.assertTrue(look(stuck, 9000)["answered_no"])
            kill.assert_called_once_with(900, mod.signal.SIGKILL)
            self.assertFalse(state.exists())
        with mock.patch.object(mod.platform, "system", return_value="Linux"):
            self.assertIsNone(mod.permission_popup(True, Path("/nowhere")))

    def test_detect_orphaned_ffmpeg_is_strictly_fail_closed(self):
        ps_text = "\n".join([
            # Orphaned loopback RTMP listener with pipe:1 and age > 30m -> DETECT
            " 59706     1  1200  0.0 02:29:49 ffmpeg -hide_banner -nostdin -loglevel error -listen 1 -f flv -i rtmp://127.0.0.1:58430/live/svc-a -map 0 -c copy -f flv pipe:1",
            # Owned by a live parent (ppid != 1) -> SKIP
            " 59707  1234  1200  0.0 02:29:49 ffmpeg -listen 1 -f flv -i rtmp://127.0.0.1:58431/live/smp -f flv pipe:1",
            # Non-loopback remote RTMP (production/external) -> SKIP
            " 59708     1  1200  0.0 02:29:49 ffmpeg -listen 1 -f flv -i rtmp://10.0.0.5:1935/live/a -f flv pipe:1",
            # Too fresh (< 30m) -> SKIP
            " 59709     1  1200  0.0    05:00 ffmpeg -listen 1 -f flv -i rtmp://127.0.0.1:58432/live/smp -f flv pipe:1",
            # Has active TCP client -> SKIP
            " 59710     1  1200  0.0 02:29:49 ffmpeg -listen 1 -f flv -i rtmp://127.0.0.1:58433/live/smp -f flv pipe:1",
            # Not pipe:1 (writing to file/network) -> SKIP
            " 59711     1  1200  0.0 02:29:49 ffmpeg -listen 1 -f flv -i rtmp://127.0.0.1:58434/live/smp -f flv /tmp/out.flv",
        ])
        procs = mod.parse_ps_rows(ps_text)
        orphans = mod.detect_orphaned_ffmpeg(procs, min_age_s=1800, has_tcp_client=lambda pid: pid == 59710)
        self.assertEqual([o["pid"] for o in orphans], [59706])
        self.assertEqual(orphans[0]["rtmp_url"], "rtmp://127.0.0.1:58430/live/svc-a")

    def test_reap_orphaned_ffmpeg_and_findings(self):
        orphans = [{"pid": 59706, "ppid": 1, "age_s": 8989, "etime": "02:29:49",
                    "rtmp_url": "rtmp://127.0.0.1:58430/live/smp", "rss_mib": 1.2}]
        calls = []
        def fake_kill(pid, sig):
            calls.append((pid, sig))
            if sig == 0:
                raise ProcessLookupError()
        with mock.patch.object(mod.os, "kill", side_effect=fake_kill):
            res = mod.reap_orphaned_ffmpeg(orphans)
        self.assertEqual(res, {"stopped_pids": [59706]})
        self.assertIn((59706, mod.signal.SIGTERM), calls)
        report = {
            "system": {"os": "darwin", "ram_total_mib": 16384.0, "cores": 10},
            "mcp": {"gateway": {"ok": True}, "duplicate_stdio_count": 0, "duplicate_stdio_rss_mib": 0.0},
            "daemons": {"running_lima_ram_gib": 0.0, "running_lima_vcpus": 0, "hyper_frequent_launchagents": []},
            "leaks": {"orphaned_pg": [], "orphaned_chrome": [], "orphaned_ffmpeg": orphans, "stale_docker": []},
            "disk_os": {"sqlite_dbs": []},
            "agents": {"stale_over_12h": []},
        }
        codes = [f["code"] for f in mod.build_findings(report)]
        self.assertIn("orphaned-ffmpeg", codes)

    def test_linux_systemd_user_reparented_chrome_agent_tmp_and_deleted_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            home = os.path.realpath(td)
            agent_tmp = os.path.join(home, ".cache", "agent-tmp")
            leak_profile = os.path.join(agent_tmp, "e2e-chrome-Leak42")
            kept_outside = os.path.join(home, "important-profile")
            protected_profile = os.path.join(home, ".config", "google-chrome")
            for d in (leak_profile, kept_outside, protected_profile):
                os.makedirs(d)
            os.symlink(kept_outside, os.path.join(agent_tmp, "escape-link"))

            ps_text = "\n".join([
                "    1     0  1000  0.0 10-00:00:00 /sbin/init splash",
                " 2036     1  4000  0.0 10-00:00:00 /usr/lib/systemd/systemd --user --deserialize=67",
                # 1. /opt/google/chrome/chrome under ~/.cache/agent-tmp, reparented to systemd --user -> REAP
                f" 8101  2036 51200  0.0    05:00:00 /opt/google/chrome/chrome --headless=new --user-data-dir={leak_profile} about:blank",
                f" 8102  8101 20480  0.0    05:00:00 /opt/google/chrome/chrome --type=renderer --user-data-dir={leak_profile}",
                # 2. Headless test Chrome with deleted cwd (non-tmp worktree deleted), reparented to systemd --user -> REAP (no dir delete)
                f" 8201  2036 40960  0.0    02:00:00 /opt/google/chrome/chrome --headless=new --user-data-dir={home}/gone-worktree/prof about:blank",
                # 3. Protected profile even with deleted cwd -> NEVER touch
                f" 8301  2036 40960  0.0    02:00:00 /opt/google/chrome/chrome --headless=new --user-data-dir={protected_profile} about:blank",
                # 4. Symlink escape out of ~/.cache/agent-tmp -> NEVER touch
                f" 8401  2036 40960  0.0    02:00:00 /opt/google/chrome/chrome --headless=new --user-data-dir={agent_tmp}/escape-link about:blank",
                # 5. Live parent (not PID 1 or systemd --user) -> NEVER touch
                f" 8501  9999 40960  0.0    02:00:00 /opt/google/chrome/chrome --headless=new --user-data-dir={leak_profile} about:blank",
            ])
            procs = mod.parse_ps_rows(ps_text)
            # Patch out /tmp disposable roots because TemporaryDirectory() lives under /tmp on stock Linux runners.
            with mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch.object(mod, "DISPOSABLE_CHROME_ROOTS", ("/nonexistent-tmp-root/",)):
                orphans = mod.detect_orphaned_chrome(
                    procs,
                    min_age_s=600,
                    has_cdp_client=lambda _pid: False,
                    has_deleted_cwd=lambda pid: pid in (8201, 8301),
                )
                self.assertEqual([o["pid"] for o in orphans], [8101, 8201])
                self.assertEqual(orphans[0]["helper_pids"], [8102])
                self.assertTrue(orphans[1].get("deleted_cwd"))
                with mock.patch.object(mod.os, "kill", side_effect=ProcessLookupError):
                    reaped = mod.reap_orphaned_chrome(orphans)
                self.assertEqual(reaped["removed_dirs"], [leak_profile])
                self.assertFalse(os.path.exists(leak_profile))
                self.assertTrue(os.path.isdir(agent_tmp))
                self.assertTrue(os.path.isdir(kept_outside))

    def test_linux_systemd_user_reparented_pg_and_disposable_roots(self):
        with tempfile.TemporaryDirectory() as td:
            home = os.path.realpath(td)
            d_agent_tmp = os.path.join(home, ".cache", "agent-tmp", "pg-run-1", "data")
            d_pg16_runs = os.path.join(home, ".cache", "app-v3", "pg16-runs", "run-99", "data")
            d_scratch = os.path.join(home, "SISO_Workspace", "_data", "scratch", "tpg-abc", "data")
            d_system = os.path.join(home, "persistent-pg", "data")
            for d in (d_agent_tmp, d_pg16_runs, d_scratch, d_system):
                os.makedirs(d)

            ps_text = "\n".join([
                "    1     0  1000  0.0 10-00:00:00 /sbin/init",
                " 2036     1  4000  0.0 10-00:00:00 /usr/lib/systemd/systemd --user",
                f" 4101  2036  4096  0.0    04:00:00 /usr/bin/postgres -D {d_agent_tmp}",
                " 4102  4101  1024  0.0    04:00:00 postgres: checkpointer",
                f" 4201  2036  4096  0.0    04:00:00 /usr/bin/postgres -D {d_pg16_runs}",
                f" 4301  2036  4096  0.0    04:00:00 /usr/bin/postgres -D {d_scratch}",
                # Has active client -> SKIP
                f" 4401  2036  4096  0.0    04:00:00 /usr/bin/postgres -D {d_agent_tmp}",
                " 4402  4401  2048  0.0    04:00:00 postgres: dev app [local] idle",
                # Non-disposable root -> SKIP
                f" 4501  2036  4096  0.0    04:00:00 /usr/bin/postgres -D {d_system}",
                # Live parent (not systemd --user) -> SKIP
                f" 4601  7777  4096  0.0    04:00:00 /usr/bin/postgres -D {d_agent_tmp}",
            ])
            procs = mod.parse_ps_rows(ps_text)
            # Patch out /tmp disposable roots because TemporaryDirectory() lives under /tmp on stock Linux runners.
            with mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch.object(mod, "DISPOSABLE_PG_ROOTS", ("/nonexistent-tmp-root/",)):
                orphans = mod.detect_orphaned_pg(procs, min_age_s=1800)
                self.assertEqual([o["pid"] for o in orphans], [4101, 4201, 4301])
                killed = []
                with mock.patch.object(mod, "_run", return_value=(1, "", "pg_ctl mismatch")), \
                        mock.patch.object(mod.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))):
                    res = mod.reap_orphaned_pg(orphans)
                self.assertEqual(res["stopped_pids"], [4101, 4201, 4301])
                self.assertEqual(killed, [(4101, mod.signal.SIGTERM), (4201, mod.signal.SIGTERM), (4301, mod.signal.SIGTERM)])
                self.assertFalse(os.path.exists(os.path.dirname(d_agent_tmp)))
                self.assertFalse(os.path.exists(os.path.dirname(d_pg16_runs)))
                self.assertFalse(os.path.exists(os.path.dirname(d_scratch)))
                # Root directories themselves must NEVER be deleted
                self.assertTrue(os.path.isdir(os.path.join(home, ".cache", "agent-tmp")))
                self.assertTrue(os.path.isdir(os.path.join(home, ".cache", "app-v3", "pg16-runs")))
                self.assertTrue(os.path.isdir(os.path.join(home, "SISO_Workspace", "_data", "scratch")))

    def test_linux_systemd_user_reparented_ffmpeg_detected(self):
        ps_text = "\n".join([
            "    1     0  1000  0.0 10-00:00:00 /sbin/init",
            " 2036     1  4000  0.0 10-00:00:00 /usr/lib/systemd/systemd --user",
            " 5101  2036  1200  0.0    11:00:00 ffmpeg -listen 1 -f flv -i rtmp://127.0.0.1:58430/live/a -f flv pipe:1",
            " 5102  8888  1200  0.0    11:00:00 ffmpeg -listen 1 -f flv -i rtmp://127.0.0.1:58431/live/b -f flv pipe:1",
        ])
        procs = mod.parse_ps_rows(ps_text)
        orphans = mod.detect_orphaned_ffmpeg(procs, min_age_s=1800, has_tcp_client=lambda _pid: False)
        self.assertEqual([o["pid"] for o in orphans], [5101])

    def test_proc_has_established_tcp_and_lsof_fuse_warning_handling(self):
        with tempfile.TemporaryDirectory() as td:
            proc = Path(td)
            # PID 100: socket inode 55555 in LISTEN (0A) only -> False
            (proc / "100/fd").mkdir(parents=True)
            (proc / "100/net").mkdir(parents=True)
            os.symlink("socket:[55555]", proc / "100/fd/3")
            (proc / "100/net/tcp").write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                "   0: 0100007F:23F0 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 55555 1\n"
            )
            (proc / "100/net/tcp6").write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            )
            self.assertFalse(mod._proc_has_established_tcp(100, str(proc)))

            # Add ESTABLISHED (01) socket inode 77777 in tcp6 -> True
            os.symlink("socket:[77777]", proc / "100/fd/4")
            (proc / "100/net/tcp6").write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                "   0: 00000000000000000000000001000000:23F0 00000000000000000000000001000000:C350 01 00000000:00000000 00:00000000 00000000 1000 0 77777 1\n"
            )
            self.assertTrue(mod._proc_has_established_tcp(100, str(proc)))

            # Missing /proc/<pid>/fd -> fail-closed True
            self.assertTrue(mod._proc_has_established_tcp(999, str(proc)))

            # Missing /proc/<pid>/net/tcp with socket fd -> fail-closed True
            (proc / "100/net/tcp").unlink()
            self.assertTrue(mod._proc_has_established_tcp(100, str(proc)))

            # /proc/<pid>/cwd "(deleted)" detection on Linux
            os.symlink("/tmp/removed-worktree (deleted)", proc / "100/cwd")
            with mock.patch.object(mod.platform, "system", return_value="Linux"):
                self.assertTrue(mod._proc_cwd_is_deleted(100, str(proc)))

        # lsof path: benign FUSE/gvfsd-fuse WARNING with rc=1 -> False (not falsely fail-closed!)
        fuse_warn = (
            "lsof: WARNING: can't stat() fuse.gvfsd-fuse file system /run/user/1000/gvfs\n"
            "      Output information may be incomplete.\n"
        )
        with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/lsof"):
            with mock.patch.object(mod, "_run", return_value=(1, "", fuse_warn)):
                self.assertFalse(mod._lsof_has_established_tcp(1234))
            # Real lsof error with rc=1 -> fail-closed True
            with mock.patch.object(mod, "_run", return_value=(1, "", "lsof: status error on -p: Permission denied\n")):
                self.assertTrue(mod._lsof_has_established_tcp(1234))
            # ESTABLISHED output line -> True
            with mock.patch.object(mod, "_run", return_value=(0, "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\nchrome 1234 u 5u IPv4 0 0t0 TCP 127.0.0.1:9222->127.0.0.1:50000 (ESTABLISHED)\n", "")):
                self.assertTrue(mod._lsof_has_established_tcp(1234))


if __name__ == "__main__":
    unittest.main()
