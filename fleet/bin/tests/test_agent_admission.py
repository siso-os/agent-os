"""The incident had many live providers and no registered foreground builds."""
import concurrent.futures
import json
from pathlib import Path
import runpy
import tempfile
import time
import unittest

ROOM = runpy.run_path(str(Path(__file__).resolve().parents[1] / "siso-room.py"))


def free(active):
    return "mini", 6144, 8192, []


def normal():
    return dict(cores=10, workers=1, processes=110, family_processes=4, family_rss_mib=200,
                p90_family_mib=200, load1=1.5, load5=2.0)


def snapshot(**overrides):
    return dict(dict(host="mini", running=0, reasons=[], ram_mib=6144, disk_mib=8192), **overrides)


class Admission(unittest.TestCase):
    def test_incident_skips_every_start_even_if_job_registry_is_empty(self):
        incident = dict(normal(), workers=47, processes=1196, load1=77.17, load5=127.74)
        result = ROOM["agent_decision"](snapshot(ram_mib=939, disk_mib=0), incident, [])
        self.assertEqual((result["slots"], result["verdict"]), (0, "wait"))
        self.assertIn("provider disk budget", result["reasons"])
        # Direct pressure, too little memory and below-floor disk independently refuse a launch.
        for room, sample in [(snapshot(reasons=["disk floor"]), normal()), (snapshot(disk_mib=1), normal()),
                             (snapshot(reasons=["memory-pressure"]), normal()), (snapshot(ram_mib=67), normal())]:
            self.assertEqual(ROOM["agent_decision"](room, sample, [])["slots"], 0)

    def test_a_machine_busy_with_builds_still_takes_agents_until_sustained_overload(self):
        # Moderate build load still admits new thinking agents on the Mini (reserve capped at 384 MiB: 2818 // 384 = 7).
        moderate = dict(normal(), load1=18.0, load5=12.0, p90_harness_mib=700)
        result = ROOM["agent_decision"](snapshot(ram_mib=2818), moderate, [])
        self.assertEqual((result["verdict"], result["slots"], result["reasons"]), ("available", 7, []))
        # Sustained overload (load5 >= cores*2) or runaway spike (load1 >= cores*3) gates ALL hosts including Mini.
        overloaded = dict(normal(), load1=156.44, load5=132.17, p90_harness_mib=700)
        runaway = dict(normal(), load1=32.0, load5=8.0, p90_harness_mib=700)
        for host in ("mini", "laptop", "worker"):
            result = ROOM["agent_decision"](snapshot(host=host), overloaded, [])
            self.assertEqual((result["slots"], result["reasons"]), (0, ["sustained load"]))
            spike = ROOM["agent_decision"](snapshot(host=host), runaway, [])
            self.assertEqual((spike["slots"], spike["reasons"]), (0, ["sustained load"]))
            calm = ROOM["agent_decision"](snapshot(host=host, ram_mib=2818), dict(overloaded, load1=4.0, load5=3.0), [])
            self.assertEqual((calm["verdict"], calm["slots"]), ("available", 7 if host == "mini" else 3))

    def test_family_only_once_without_arguments_or_ids_in_receipt(self):
        rows = ("912345 1 99 /System/T3\n2 912345 2048 /opt/claude\n3 2 1024 /bin/claude\n"
                "4 3 1024 /bin/node\n5 1 2048 /bin/codex\n6 1 1024 /tmp/something-private\n"
                "7 912345 307200 /opt/agy\n8 7 512000 /bin/node\n")
        report = ROOM["worker_pressure"](rows)
        self.assertEqual(report, dict(workers=3, processes=8, family_processes=6,
                                      family_rss_mib=806, p90_family_mib=800, p90_harness_mib=800))
        sample = {**normal(), **report}
        # Mini caps per-agent start reserve at 384 MiB post-CI; non-Mini hosts keep 1.25 * p90 = 1000 MiB.
        self.assertEqual(ROOM["agent_decision"](snapshot(ram_mib=999), sample, [])["slots"], 2)
        self.assertEqual(ROOM["agent_decision"](snapshot(ram_mib=383), sample, [])["slots"], 0)
        self.assertEqual(ROOM["agent_decision"](snapshot(host="worker", ram_mib=999), sample, [])["slots"], 0)
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("912345", json.dumps(report))
        self.assertRaises(ValueError, ROOM["worker_pressure"], "")

    def test_competing_starts_are_charged_before_processes_appear(self):
        with tempfile.TemporaryDirectory() as tmp:
            def go(i):
                return ROOM["agent_capacity"](Path(tmp), True, 100, free, normal)["verdict"]
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                results = list(pool.map(go, range(40)))
            # 6144 MiB / 230 MiB = 26 RAM-bounded starts (no longer artificially capped at 2*cores=20).
            self.assertEqual(results.count("reserved"), 26)
            self.assertEqual(results.count("wait"), 14)
            self.assertEqual(ROOM["agent_capacity"](Path(tmp), False, 114, free, normal)["slots"], 0)
            self.assertEqual(ROOM["agent_capacity"](Path(tmp), False, 115, free, normal)["slots"], 26)
            self.assertEqual(ROOM["agent_capacity"](Path(tmp), True, 115, free, normal)["slots"], 25)

    def test_pitt_and_gcp_scale_to_ram_headroom_without_2x_core_cap(self):
        # 8-core Pitt with ~7.7 GiB RAM budget (9.7 GiB free - 2 GiB reserve) and 220 MiB p90 harness:
        # reserve = ceil(1.15 * 220) = 253 MiB -> 7884 // 253 = 31 slots (previously capped at 8*2=16!).
        pitt_sample = dict(normal(), cores=8, p90_family_mib=220, p90_harness_mib=220, load1=2.0, load5=1.5)
        dec = ROOM["agent_decision"](snapshot(host="pitt", ram_mib=7884, disk_mib=100_000), pitt_sample, [])
        self.assertEqual((dec["verdict"], dec["reserve_mib"], dec["slots"]), ("available", 253, 31))
        # Pitt & GCP share the 384 MiB server reserve cap even if one worker has a 700 MiB harness.
        heavy_sample = dict(pitt_sample, p90_harness_mib=700)
        for srv in ("mini", "pitt", "gcp"):
            d = ROOM["agent_decision"](snapshot(host=srv, ram_mib=7884, disk_mib=100_000), heavy_sample, [])
            self.assertEqual((d["verdict"], d["reserve_mib"], d["slots"]), ("available", 384, 20), srv)
        # 32 GiB / 8-vCPU GCP box with 26 GiB budget scales up to 64 burst starts (cores*8) instead of 16.
        gcp_dec = ROOM["agent_decision"](snapshot(host="gcp", ram_mib=26_624, disk_mib=100_000), pitt_sample, [])
        self.assertEqual((gcp_dec["verdict"], gcp_dec["slots"]), ("available", 64))

    def test_registered_builds_and_pending_starts_share_resource_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with ROOM["admission"](path, free, "build-a", 3072, 1024, reserve=True), \
                 ROOM["admission"](path, free, "build-b", 3072, 1024, reserve=True):
                def probe(active):
                    return "mini", 6800 - sum(row["ram"] for row in active), 8192, []
                now = int(time.time())
                self.assertEqual(ROOM["agent_capacity"](path, True, now, probe, normal)["verdict"], "reserved")
                with ROOM["admission"](path, probe, "build-c", 600, 1024, reserve=True) as (state, fd):
                    self.assertIsNone(fd)
                    self.assertEqual(state["running"], 2)
                    self.assertEqual(state["ram_mib"], 426)
                    self.assertIn("insufficient RAM budget", state["reasons"])

    def test_malformed_state_and_clock_rollback_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = ROOM["agent_capacity"]
            path = Path(tmp)
            start(path, True, 100, free, normal)
            self.assertRaises(ValueError, start, path, True, 99, free, normal)
            (path / ROOM["START_JOURNAL"]).write_text("bad")
            self.assertRaises(ValueError, start, path, True, 101, free, normal)
            self.assertEqual((path / ROOM["START_JOURNAL"]).read_text(), "bad")


if __name__ == "__main__":
    unittest.main()
