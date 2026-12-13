#!/usr/bin/env python3
"""test-cpu-lane-ci.py -- POST /api/cpu/ci (CI jobs run in a throwaway VM by the CPU runner) and the ci_* runner tunables,
against a throwaway store and the real dashboard Handler. Fake repos and ids only. Exit 0 = all pass."""
import importlib.util, json, os, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ["DISPATCH_VERIFY_SANDBOX"] = "1"
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
RES = []


def check(name, got, want):
    ok = got == want
    RES.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "\n     got=%r\n    want=%r" % (got, want)))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="cpulane-ci-"))
    os.environ["CPU_LANE_DIR"] = str(tmp / "jobs")
    os.environ["CPU_RUNNER_TOKEN_FILE"] = str(tmp / "token")
    os.environ["CPU_LANE_LLM_LOCAL_JSON"] = str(tmp / "no-local.json")
    (tmp / "token").write_text("TOKEN\n")
    os.chmod(tmp / "token", 0o600)
    import cpu_lane
    spec = importlib.util.spec_from_file_location("oqapi_ci", str(HERE / "ollama-queue-api.py"))
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    sys.path.insert(0, str(HERE))
    tl = importlib.util.spec_from_file_location("tcla", str(HERE / "test-cpu-lane-api.py"))
    t = importlib.util.module_from_spec(tl)
    tl.loader.exec_module(t)
    S = t.Srv(api)
    p = S.port
    call = t.call
    conf = call(p, "GET", "/api/cpu/config")[1]["config"]
    check("config: ci defaults (poller off while ci_repos is empty)",
          (conf["ci_repos"], conf["ci_max_vms"], conf["ci_vm_cpus"], conf["ci_vm_mem_gb"], conf["ci_vm_disk_gb"],
           conf["ci_job_timeout_min"], conf["ci_label"]), ([], 1, 8, 16, 20, 180, "unraid"))
    cpu_lane.get_store().set_runner_config(ci_repos=["alice/demo"])
    check("config: ci_repos set is served", call(p, "GET", "/api/cpu/config")[1]["config"]["ci_repos"], ["alice/demo"])
    st = cpu_lane.get_store()
    check("priority: bump puts the newest first", (st.bump_ci_priority("alice/demo", "ABCDEF1"), st.bump_ci_priority("alice/demo", "1234567")),
          (["alice/demo@abcdef1"], ["alice/demo@1234567", "alice/demo@abcdef1"]))
    check("priority: re-bump moves, no duplicate", st.bump_ci_priority("alice/demo", "abcdef1"),
          ["alice/demo@abcdef1", "alice/demo@1234567"])
    for bad in (("../x", "abcdef1"), ("alice/demo", "abc12"), ("alice/demo", "xyz1234"), ("alice/demo", "a" * 41), ("alice/demo", 5)):
        check("priority: refuses %r" % (bad,), st.bump_ci_priority(*bad), None)
    for i in range(25):
        st.bump_ci_priority("alice/demo", "%07x" % i)
    pr = st.runner_config()["ci_priority"]
    check("priority: capped at 20, newest first", (len(pr), pr[0], pr[-1]), (20, "alice/demo@0000018", "alice/demo@0000005"))
    check("priority: served in /api/cpu/config", call(p, "GET", "/api/cpu/config")[1]["config"]["ci_priority"], pr)
    st.set_runner_config(ci_priority=[])
    row = {"repo": "alice/demo", "run_id": 1001, "job_id": 2002, "state": "booting", "started": 1000.5, "runner_id": "r1"}
    check("ci: bearer required", call(p, "POST", "/api/cpu/ci", row, token=None)[0], 401)
    check("ci: cloudflare-fronted refused", call(p, "POST", "/api/cpu/ci", row, headers={"Cf-Ray": "x"})[0], 403)
    check("ci: a row is accepted", call(p, "POST", "/api/cpu/ci", row)[0], 200)
    row2 = dict(row, state="done", ended=1100.0, vm_seconds=99.5, reason="")
    check("ci: the same job updates its row", call(p, "POST", "/api/cpu/ci", row2)[0], 200)
    rows = cpu_lane.get_store().ci_rows()
    check("ci: one row per job, latest state, started kept", (len(rows), rows[0]["state"], rows[0]["started"], rows[0]["vm_seconds"]),
          (1, "done", 1000.5, 99.5))
    for name, bad in (("bad repo", dict(row, repo="../etc")), ("no job id", {k: v for k, v in row.items() if k != "job_id"}),
                      ("bad state", dict(row, state="bogus")), ("bool id", dict(row, job_id=True)),
                      ("neg seconds", dict(row, vm_seconds=-1)), ("string seconds", dict(row, vm_seconds="9"))):
        check("ci: %s is refused" % name, call(p, "POST", "/api/cpu/ci", bad)[0], 400)
    tok = "ghs_" + "A1b2C3d4" * 5
    jit = "Zm9vYmFy" * 20
    call(p, "POST", "/api/cpu/ci", dict(row, job_id=3003, state="failed",
                                        reason="boot failed token=%s and %s end" % (tok, jit)))
    r3 = [r for r in cpu_lane.get_store().ci_rows() if r["job_id"] == 3003][0]
    check("ci: token-shaped text is cut from a reason", (tok in r3["reason"], jit in r3["reason"], "boot failed" in r3["reason"]),
          (False, False, True))
    call(p, "POST", "/api/cpu/ci", dict(row, job_id=3004, state="failed", reason="qemu exited 1\nserial: internal-host.example boot log line"))
    d = call(p, "GET", "/api/cpu-lane", token=None)[1]
    r4 = [r for r in d["ci"] if r["job_id"] == 3004][0]
    check("feed: unauthenticated feed shows the reason class only, no serial tail", r4["reason"], "qemu exited 1")
    check("feed: the stored row keeps the full reason",
          "serial:" in [r for r in cpu_lane.get_store().ci_rows() if r["job_id"] == 3004][0]["reason"], True)
    call(p, "POST", "/api/cpu/ci", dict(row, job_id=3005, state="failed",
                                        reason="nft refused: udp dport 53 ip daddr 192.0.2.53 fd00:db8::35/64 at 12:34:56 v2.338.2\nmore"))
    d5 = call(p, "GET", "/api/cpu-lane", token=None)[1]
    r5 = [r for r in d5["ci"] if r["job_id"] == 3005][0]["reason"]
    check("feed: IP addresses in the reason class are replaced, times and versions kept",
          ("192.0.2.53" in r5, "fd00:db8::35" in r5, r5.count("[addr]"), "12:34:56" in r5, "2.338.2" in r5), (False, False, 2, True, True))
    check("feed: the stored row keeps the addresses",
          "192.0.2.53" in [r for r in cpu_lane.get_store().ci_rows() if r["job_id"] == 3005][0]["reason"], True)
    for text, want in (("resolver 192.0.2.53.", "resolver [addr]."),
                       ("198.51.100.7_eth0", "[addr]_eth0"),
                       ("via fd00:db8::35.", "via [addr]."),
                       ("dns 192.0.2.53. next 198.51.100.7, fd00:db8::35.", "dns [addr]. next [addr], [addr]."),
                       ("eth0_198.51.100.7", "eth0_[addr]"),
                       ("1.2.3.4.5", "1.2.3.4.5"),
                       ("version 2.338.2.1 built 192.0.2.134.2", "version 2.338.2.1 built [addr]"),   # r6: 10 is not one digit
                       ("at 12:34:56. done", "at 12:34:56. done"),
                       ("203.0.113.0/24.", "[addr]."),
                       # round 5: glued to a word, after dots, leading zeros, an invalid prefix, v6 after "addr:"
                       ("addr:fd00:db8::35", "addr:[addr]"),
                       ("inet6 addr:fd00:db8::35/64", "inet6 addr:[addr]"),
                       ("http://192.0.2.7/40", "http://[addr]/40"),
                       ("192.0.2.134/40", "[addr]/40"),
                       ("fd00::1/200", "[addr]/200"),
                       ("a.192.0.2.1", "a.[addr]"),
                       ("...192.0.2.1", "...[addr]"),
                       ("x192.0.2.1", "x[addr]"),
                       ("192.168.001.001", "[addr]"),
                       ("::ffff:192.0.2.1", "[addr]"),                       # Q4: v4-mapped
                       ("mapped ::ffff:c000:201.", "mapped [addr]."),
                       ("fd00::1", "[addr]"),                                # Q8: two groups
                       ("inet6fd00::1", "inet6[addr]"),
                       ("zone fe80::1%eth0", "zone [addr]%eth0"),
                       ("port 192.0.2.1:8080", "port [addr]:8080"),
                       ("url http://192.0.2.7:53/x", "url http://[addr]:53/x"),
                       ("lookup host on 192.0.2.53:53: no", "lookup host on [addr]:53: no"),
                       ("ab " * 25 + "192.0.2.53", "ab " * 25 + "[addr"),        # scrubbed before the cut to 80
                       # round 6: the 1.2.3.4.5 exemption needs a one-digit first part and no word on the left
                       ("::ffff:192.168.001.001", "[addr]"),
                       ("dns 192.0.2.1.53 refused", "dns [addr] refused"),
                       ("tcpdump 192.0.2.1.53 > 198.51.100.7.40000", "tcpdump [addr] > [addr].40000"),
                       ("eth0.192.0.2.1", "eth[addr]"),
                       ("v1.192.0.2.1", "v[addr]"),
                       ("v1.2.3.4.5", "v[addr]"),
                       ("a.1.2.3.4.5", "a.[addr]"),
                       ("x²1.2.3.4.5", "x²[addr]"),                     # a superscript two is part of a word too
                       ("pkg-1.2.3.4.5 and 9.8.7.6.5.4", "pkg-1.2.3.4.5 and 9.8.7.6.5.4"),
                       ("6.8.0.45", "[addr]"),                                 # a 4-part version: accepted false positive
                       ("x[::2]", "x[::2]"),
                       ("abc::def and a::b", "abc::def and a::b"),
                       ("fe80::1%en0", "[addr]%en0"),
                       ("eui64 52:54:00:ff:fe:12:34:56", "eui64 [addr]"),       # EUI-64 is an IPv6 form: scrubbed on purpose
                       ("ll fe80::5054:ff:fe12:3456/64", "ll [addr]"),
                       ("net 192.0.2.0/32 and 192.0.2.0/33", "net [addr] and [addr]/33"),   # the v4 prefix bound is 32
                       ("build 198.51.100.256 and 198.51.100.255", "build 198.51.100.256 and [addr]"),   # octets: 255 max
                       ("host 2001:db8::1/128 and 2001:db8::1/129", "host [addr] and [addr]/129"),   # the v6 bound is 128
                       ("v6 2001:0db8:0000:0000:0000:0000:192.000.002.001 up", "v6 [addr] up"),   # 45 characters, whole
                       # round 7: a run that holds an address and goes on with a colon goes whole
                       ("a::fd00::4667:4b28:1687:2f85", "[addr]"),
                       ("x a::fd00::4667:4b28:1687:2f85 y", "x [addr] y"),
                       ("a::fd00::4667/64 y", "[addr] y"),
                       ("see a::fd00::4667:4b28:1687:2f85. then", "see [addr]. then"),   # trailing dot and colon stay out
                       ("a::fd00::4667:", "[addr]:"),
                       # round 7: an underscore on the left is glue (a word character)
                       ("veth_1.192.168.1.5", "veth_[addr]"),
                       ("if_3.10.0.0.7.22", "if_[addr]"),
                       ("x_.1.192.168.1.5", "x_.[addr]"),                    # an underscore two to the left, behind a dot, is glue too
                       ("a_.1.2.3.4.5", "a_.[addr]"),
                       # round 7: the prefix covers a valid last part only; a part past 255 is left, with its prefix
                       ("192.0.2.1.999/24", "[addr].999/24"),
                       # round 7 accepted residuals: kept as they are (single-digit exemption; no two groups / no digit)
                       ("1.192.168.1.5", "1.192.168.1.5"),
                       ("5.6.7.8.443", "5.6.7.8.443"),
                       ("::1", "::1"),
                       ("dead:beef::cafe", "dead:beef::cafe"),
                       # never an address: kept as they are
                       ("52:54:00:12:34:56", "52:54:00:12:34:56"),            # a plain MAC (the qemu default) is kept on purpose
                       ("std::move and Foo::bar", "std::move and Foo::bar"),
                       ("192.0.2.300 v2.338.2", "192.0.2.300 v2.338.2")):
        check("feed: scrub %r" % text, cpu_lane.ci_reason_class(text), want)
    long_line = "xyz " + "fd00:0db8:0000:0000:0000:0000:0000:0035, " * 12          # the scan stops at 400 characters ...
    check("feed: an address cut where the scan stops is not shown in part",
          ("fd00" in cpu_lane.ci_reason_class(long_line), cpu_lane.ci_reason_class(long_line).count("[addr]")), (False, 9))
    check("feed: a dotted run that crosses the scan's end is dropped whole (nothing past 400 characters is scanned)",
          cpu_lane.ci_reason_class("boot " + "192.0.2.1." * 60 + "x"), "boot ")
    import re as _re, time as _time
    for tail in ("ab:" * 17000, "0123456789abcdefABCDEF:." * 2000, ":" * 50000, "a" * 50000, "1." * 25000):
        for lead in ("boot ", "x" * 390 + " ", "q" * 399):
            text = lead + tail
            t0 = _time.monotonic()
            got = cpu_lane.ci_reason_class(text)
            check("feed: a 50,000-character hex/colon run is scanned in linear time (%r)" % (lead[:5] + tail[:6]),
                  _time.monotonic() - t0 < 2, True)
            cut = text[:cpu_lane._CI_SCAN_MAX]
            check("feed: rstrip gives what the old regex gave (%r)" % (lead[:5] + tail[:6]),
                  cut.rstrip("0123456789abcdefABCDEF:."), _re.sub(r"[0-9A-Fa-f:.]+$", "", cut))
    check("ci: runner_id is stored from the body", [r for r in cpu_lane.get_store().ci_rows() if r["job_id"] == 3004][0]["runner"], "r1")
    check("feed: /api/cpu-lane carries the ci rows", [r["job_id"] for r in d5["ci"]], [3005, 3004, 3003, 2002])
    for i in range(cpu_lane.CI_KEEP + 5):
        cpu_lane.get_store().ci_report("r1", dict(row, job_id=10000 + i))
    check("ci: rows are bounded", len(cpu_lane.get_store().ci_rows(10000)), cpu_lane.CI_KEEP)
    S.stop()
    bad = RES.count(False)
    print("CPU_LANE_CI_TEST_OK" if not bad else "%d FAILED" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
