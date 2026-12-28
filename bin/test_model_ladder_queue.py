"""The model ladder in the queue (ollama-queue.py MODEL LADDER): a failed row goes through every model before Claude or paid
credits. Made-up Macs alpha/beta (the Studios) and fake lists; no Mac, queue or daemon is touched."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

import test_queue_mac_router as T

m, bg_list = T.m, T.bg_list
_spec = importlib.util.spec_from_file_location("prompt_runner_ladder", Path(__file__).resolve().parent / "prompt-json-runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)
ORDER = ["best", "mid", "huge", "small"]
NEVER = "Exceeds this Mac's memory eligibility"


class Base(T.WiringBase):
    def setUp(self):
        super().setUp()
        self.audit, self.alerts = [], []
        m._LADDER["shadow"].clear()
        m._LADDER["unlisted"].clear()
        for p in (mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "live"}),
                  mock.patch.object(m, "_ladder_profiles", lambda: (ORDER, {})),
                  mock.patch.object(m, "ttc_audit", lambda rec, path=None: self.audit.append(rec)),
                  mock.patch.object(m, "nsample_load", lambda *a, **k: {})):
            p.start()
            self.addCleanup(p.stop)
        self.loaded(local=["small"])
        self.lists()

    def loaded(self, at=None, **kw):
        for n in ("local", "alpha", "beta"):
            m._XL["obs"][n]["at"] = at or self.now
            if n in kw:
                m._XL["obs"][n]["loaded"] = list(kw[n])

    def lists(self, studio="on", at=None, **kw):
        """What the three BloomGauges say: Ingen can never hold huge, both Studios can switch to anything."""
        macs = {"local": bg_list(["best", "small"], {"huge": NEVER}, ["huge"], can=[]),
                "alpha": bg_list(ORDER, mode=studio), "beta": bg_list(ORDER, mode=studio)}
        macs.update(kw)
        m._bloomgauge_remote_round({"busy": False, "why": "", "target": None}, post=lambda p, b, timeout=0: {
            "mode": "on", "epoch": "e", "alerts": [], "macs": macs})
        for e in m._BG_REMOTE["macs"].values():
            e["rx"] = at or e["rx"]

    def failed(self, jid="j1", model="small", lane=m.DARKBLOOM_LANE, cls="model", why="", **kw):
        return dict({"id": jid, "label": "prr-" + jid, "model": model, "host_pref": "auto", "lane": lane, "status": "failed",
                     "failure_class": cls, "terminal_reason": why, "failure_detail": "wrong answer", "active_s": 100.0}, **kw)

    def ran(self, job, model=None, lane=None, cls="model", why=""):
        """The row ran on the model and lane it was given and failed."""
        job.update(status="failed", lane=lane or m._ql().lane_for_peer(job["ladder"]["placed"]["mac"])
                   if (lane or job["ladder"]["placed"]["mac"] in ("alpha", "beta")) else m.DARKBLOOM_LANE,
                   failure_class=cls, terminal_reason=why)
        return m._ladder_failed(job, {"jobs": [job]}, now=self.now)

    def tick(self, *jobs, now=None):
        return m._ladder_tick({"jobs": list(jobs)}, None, now or self.now, alert=lambda *a, **k: self.alerts.append(a))

    def reserve(self, *jobs, now=None):
        def post(*a):
            raise AssertionError("a switch reservation must never ask for a 1-token load")
        return m.mr_reserve_tick({"jobs": list(jobs)}, now or self.now, post, threaded=False, alert=lambda *a, **k: None,
                                 path=Path(T.TMP) / "ladder-pins.json")


class KindOfWork(Base):
    """model_profiles.yaml escalation.kinds, found by the row's runner: here a made-up kind over the made-up models."""

    def setUp(self):
        super().setUp()
        import copy
        import model_profile as mp
        fake = copy.deepcopy(mp.load_profiles())
        fake["escalation"]["kinds"] = {"fix": {"runners": ["mini-swe-runner.py"], "models": ["mid"], "deny": ["best"]}}
        p = mock.patch.object(mp, "load_profiles", lambda *a, **k: fake)
        p.start()
        self.addCleanup(p.stop)

    def test_a_rows_runner_gives_its_kinds_order_and_deny_list(self):
        self.assertEqual(m._ladder_kind({"runner": "/r/mini-swe-runner.py"}, ORDER), (["mid", "best", "huge", "small"], ["best"]))
        self.assertEqual(m._ladder_kind({"runner": "/r/docsum_run.py"}, ORDER), (ORDER, []))
        self.assertEqual(m._ladder_kind({}, ORDER), (ORDER, []))

    def test_a_row_of_that_kind_passes_the_served_model_its_kind_denies(self):
        self.loaded(alpha=["best"], beta=["mid"])
        fix, other = self.failed("fix", runner="/r/mini-swe-runner.py"), self.failed("other")
        for j in (fix, other):
            m._ladder_failed(j, {"jobs": [fix, other]})
        self.tick(fix, other)
        self.assertEqual((other["model"], other["host_pref"]), ("best", "studio-db-alpha"))     # the list as it is
        self.assertEqual((fix["model"], fix["host_pref"]), ("mid", "studio-db-beta"))
        self.ran(fix)
        self.tick(fix)
        self.assertEqual(fix["ladder"]["want"]["model"], "huge")                                # never best, by a switch either
        self.assertIsNone(m._ladder_next_untried(dict(fix, models_tried=["small", "mid", "huge"], ladder={})))


class Climb(Base):
    def test_a_list_that_arrives_while_a_tick_runs_is_not_an_unknown_one(self):
        self.assertIsNotNone(m._mr_catalog("alpha", time.time() - 1)["allowed"])

    def test_bloomgauges_spelling_and_the_profiles_name_are_one_key(self):
        el = m._ladder_mod()
        self.assertEqual({m._bg_key("gemma-4-26b-8bit"), m._bg_key("gemma-4-26b"), el.mkey("Gemma-4-26b-8bit")}, {"gemma-4-26b"})
        self.assertNotEqual(m._bg_key("gemma-4-26b-qat-4bit"), m._bg_key("gemma-4-26b-8bit"))

    def test_the_nsample_escalation_attempt_keeps_its_own_pair_not_the_ladders_first_model(self):
        lane, qat = "qwen3.6-35b-a3b-vl-mtp-mxfp8", "gemma-4-26b-qat-4bit"
        self.assertEqual(m.nsample_escalation_model({"model": lane}), qat)
        self.assertEqual(m.nsample_escalation_model({"model": qat}), lane)
        self.assertEqual(m.nsample_escalation_model({"model": "gemma-4-26b-8bit"}), lane)

    def test_a_failed_row_waits_for_its_next_model_and_is_nobodys_failure(self):
        j = self.failed()
        self.assertIn("next model", m._ladder_failed(j, {"jobs": [j]}))
        self.assertEqual((j["status"], j["ladder"]["hold"], j["models_tried"]), ("pending", True, ["small"]))
        self.assertNotIn("failure_class", j)
        self.assertEqual(m.dependency_decision(j, {})[0], "wait")                 # no lane, no bundle, nothing behind it waits
        self.assertEqual(m._unresolved_gate_jobs([dict(j, label="gate-x")]), [])
        self.assertIsNone(m.bloom_lane_head([j]))

    def test_served_models_first_then_a_switch_each_studio_its_own_model(self):
        self.loaded(alpha=["mid"])
        a, b = self.failed("a"), self.failed("b")
        for j in (a, b):
            m._ladder_failed(j, {"jobs": [a, b]})
        self.tick(a, b)
        for j in (a, b):
            self.assertEqual((j["model"], j["host_pref"], j["ladder"]["hold"]), ("mid", "studio-db-alpha", False))
            self.ran(j)                                                          # mid failed on alpha: not repeated on beta
        self.loaded(alpha=["mid"], beta=["mid"])
        self.tick(a, b)
        self.assertEqual([(j["ladder"]["want"]["mac"], j["ladder"]["want"]["model"]) for j in (a, b)],
                         [("alpha", "best"), ("beta", "huge")])
        self.assertEqual({k: r["mk"] for k, r in m._MR["resv"].items()}, {"alpha": "best", "beta": "huge"})

    def test_a_switch_from_the_drain_to_the_landing_and_the_wire(self):
        a, b = (self.failed(x, models_tried=["mid", "best"]) for x in "ab")
        c = self.failed("c", models_tried=["mid", "best"])
        jobs = [a, b, c]
        for j in jobs:
            m._ladder_failed(j, {"jobs": jobs})
        self.tick(*jobs)
        self.assertEqual({j["ladder"]["want"]["mac"] for j in jobs}, {"alpha"})   # one switch for all three
        self.assertEqual(len(m._MR["resv"]), 1)
        busy = {"id": "x", "status": "running", "model": "small", "lane": "studio-db-alpha"}
        self.reserve(*jobs, busy)
        self.assertEqual(m._bg_wants(self.now), {"alpha": None, "beta": None})    # never under a running job
        self.reserve(*jobs)
        self.assertEqual(m._bg_wants(self.now)["alpha"]["model"], "huge")
        sent = {}
        m._bloomgauge_remote_round(dict({"busy": False, "why": "", "target": None}, studios=m._bg_wants(self.now)),
                                   post=lambda p, body, timeout=0: sent.update(body) or {"mode": "on", "epoch": "e", "alerts": []})
        self.assertEqual(sent["studios"]["alpha"]["model"], "huge")
        self.loaded(alpha=["huge"])
        self.tick(*jobs)
        self.assertEqual({(j["model"], j["host_pref"], m._ladder_held(j)) for j in jobs}, {("huge", "studio-db-alpha", False)})
        for j in jobs:
            j["status"] = "done"
        self.reserve(*jobs, now=self.now + T.m.MR_SEEN_FRESH_S)
        self.assertEqual((m._MR["resv"], m._bg_wants(self.now)["alpha"]), ({}, None))     # the Studio goes back to BloomGauge

    def test_a_switch_that_never_lands_is_a_used_switch_not_an_attempt(self):
        j = self.failed(models_tried=["mid", "best"])
        m._ladder_failed(j, {"jobs": [j]})
        self.tick(j)
        self.reserve(j)
        late = self.now + m.LADDER_LOAD_S + 1
        self.loaded(at=late)
        self.lists(at=late)
        self.reserve(j, now=late)
        self.assertEqual((m._MR["resv"], j["ladder"]["switches"]), ({}, [["alpha", "huge"]]))
        self.tick(j, now=late)
        self.assertEqual(j["ladder"]["want"]["mac"], "beta")                      # the same model on the other Studio, once
        self.assertNotIn("huge", j["models_tried"])

    def test_the_record_survives_a_restart(self):
        j = self.failed(models_tried=["mid", "best"])
        st = {"jobs": [j]}
        m._ladder_failed(j, st)
        m._ladder_tick(st, None, self.now)
        m.mr_reserve_tick(st, self.now, lambda *a: (200, "{}"), threaded=False, alert=lambda *a, **k: None,
                          path=Path(T.TMP) / "ladder-pins.json")
        st = json.loads(json.dumps(st))
        m._MR["resv"].clear()
        m._MR["restored"] = False
        m._ladder_tick(st, None, self.now + 5)
        j = st["jobs"][0]
        self.assertEqual((j["ladder"]["want"]["mac"], m._bg_wants(self.now)["alpha"]["model"]), ("alpha", "huge"))
        self.assertEqual([t["model"] for t in j["ladder"]["tried"]], ["mid", "best", "small"])

    def test_a_restart_long_into_the_wait_waits_for_the_first_answers(self):
        j = self.failed(models_tried=["mid", "best"])
        m._ladder_failed(j, {"jobs": [j]})
        j["ladder"]["wait_since"] = self.now - 2 * 3600
        m._BG_REMOTE["macs"].clear()                                              # the new process has heard from nobody yet
        self.assertEqual((self.tick(j)[1], m._ladder_held(j)), ([], True))

    def test_used_up_gives_the_failure_back_with_the_hand_off_line(self):
        self.lists(alpha=bg_list(["best"], {"mid": "no", "huge": "Not in the runtime"}),
                   beta=bg_list(["best"], {"huge": "Not in the runtime"}))
        j = self.failed(host_pref="studio-db", task_file="/t/a.md", models_tried=["best"])
        m._ladder_failed(j, {"jobs": [j]})
        lines, ended = self.tick(j)
        self.assertEqual(ended, [j])
        self.assertEqual((j["status"], j["failure_class"], j["host_pref"], j["model"]), ("failed", "model", "studio-db", "small"))
        for want in ("models tried: best", "small (Ingen)", "huge (local: " + NEVER, "Not in the runtime"):
            self.assertIn(want, j["failure_detail"])
        self.assertIsNone(m._ladder_failed(j, {"jobs": [j]}))                     # and it stays failed: now Claude may have it

    def test_qwen4_is_only_ever_asked_of_a_studio(self):
        self.loaded(local=[])
        for n in ("alpha", "beta"):
            self.lists(**{n: bg_list([], mode="on") for n in ("alpha", "beta")})
        j = self.failed(models_tried=["best", "mid"])
        m._ladder_failed(j, {"jobs": [j]})
        _l, ended = self.tick(j)
        self.assertEqual((ended, m._MR["resv"]), ([j], {}))

    def test_an_infrastructure_fault_keeps_the_model(self):
        j = self.failed(models_tried=["mid", "best"])
        self.assertIsNone(m._ladder_failed(dict(j, failure_class="infra"), {"jobs": []}))        # never started: retried as today
        m._ladder_failed(j, {"jobs": [j]})
        self.loaded(alpha=["huge"])
        self.tick(j)
        self.assertTrue(self.ran(j, cls="infra", why="fixed_lane_transport_error"))
        self.assertEqual((j["ladder"]["switches"], j["ladder"]["infra"], [t["model"] for t in j["ladder"]["tried"]]),
                         ([], [["alpha", "huge"]], ["mid", "best", "small"]))          # not a failed switch, and not a try
        self.loaded(alpha=["huge"], beta=["huge"])
        self.tick(j)
        self.assertEqual((j["model"], j["ladder"]["placed"]["mac"]), ("huge", "beta"))

    def test_a_lane_fault_on_the_switched_studio_moves_on_to_the_other_one(self):
        j = self.failed(models_tried=["mid", "best"])                             # huge is its last model
        m._ladder_failed(j, {"jobs": [j]})
        self.tick(j)
        self.reserve(j)
        self.loaded(alpha=["huge"])
        self.tick(j)
        self.ran(j, cls="infra", why="fixed_lane_transport_error")
        self.assertIn("alpha", m._MR["resv"])                                     # its reservation outlives the run by one tick
        self.assertEqual(self.tick(j)[1], [])
        self.assertEqual((j["ladder"]["want"]["mac"], j["ladder"]["want"]["model"]), ("beta", "huge"))
        self.reserve(j)
        self.assertEqual(list(m._MR["resv"]), ["beta"])

    def test_a_studio_that_never_gets_free_is_let_go_after_three_hours(self):
        none, cap = bg_list([], mode="on"), m._ladder_mod().WAIT_CAP_S
        self.lists(beta=none)
        j, late = (self.failed(x, models_tried=["mid", "best"]) for x in ("j1", "late"))
        busy = {"id": "x", "status": "running", "model": "small", "lane": "studio-db-alpha"}
        jobs = [j, late, busy]
        m._ladder_failed(j, {"jobs": jobs}, now=self.now + 2)                     # the reap's clock is a little ahead of the tick's
        self.tick(*jobs)
        m._ladder_failed(late, {"jobs": jobs}, now=self.now + 3600)
        for t, held in ((3600, True), (cap - 60, True), (cap, False)):
            self.loaded(at=self.now + t)
            self.lists(at=self.now + t, beta=none)
            self.tick(*jobs, now=self.now + t)
            self.reserve(*jobs, now=self.now + t)
            self.assertEqual("alpha" in m._MR["resv"], held)
        self.assertEqual(self.tick(*jobs, now=self.now + cap)[1], [j])            # not asked again for this job: it ends
        self.assertIn("did not end for 3 h", j["failure_detail"])
        self.assertEqual(late["ladder"]["want"]["mac"], "alpha")                  # a job that joined later has its own 3 hours

    def test_a_late_probe_is_waited_for_not_read_as_serving_nothing(self):
        self.lists(studio="shadow")
        self.loaded(alpha=["mid"])
        j = self.failed(models_tried=["best", "huge"])
        m._ladder_failed(j, {"jobs": [j]}, now=self.now)
        m._BG_REMOTE["up_at"], was = self.now - 86400, m._BG_REMOTE["up_at"]
        self.addCleanup(m._BG_REMOTE.__setitem__, "up_at", was)
        m._XL["obs"]["alpha"]["at"] = self.now - m.LANE_OBS_MAX_AGE_S - 1
        self.assertEqual((self.tick(j)[1], m._ladder_held(j)), ([], True))
        back = json.loads(json.dumps(j))
        self.loaded(alpha=["mid"])
        self.tick(j)
        self.assertEqual((j["model"], j["ladder"]["placed"]["mac"]), ("mid", "alpha"))
        late = self.now + m._ladder_mod().UNKNOWN_WAIT_S                          # bounded
        self.lists(studio="shadow", at=late)
        self.assertEqual(self.tick(back, now=late)[1], [back])
        late += 3600                                                             # queued on alpha for long, then alpha is silent
        self.lists(studio="shadow", at=late)
        self.tick(j, now=late)
        late += m.LADDER_GONE_S
        self.lists(studio="shadow", at=late)
        self.assertEqual((self.tick(j, now=late)[1], m._ladder_held(j)), ([], True))

    def test_a_model_that_went_away_before_the_start_is_placed_again(self):
        self.loaded(alpha=["mid"])
        j = self.failed()
        m._ladder_failed(j, {"jobs": [j]})
        self.tick(j)
        self.loaded(alpha=[])
        self.tick(j)
        self.assertFalse(m._ladder_held(j))
        self.loaded(at=self.now + m.LADDER_GONE_S + 1, beta=["mid"])
        self.lists(at=self.now + m.LADDER_GONE_S + 1)
        self.tick(j, now=self.now + m.LADDER_GONE_S + 1)
        self.assertEqual((j["model"], j["ladder"]["placed"]["mac"]), ("mid", "beta"))


class Rules(Base):
    def test_harness_and_spec_faults_and_benchmarks_do_not_touch_the_ladder(self):
        for j in (self.failed(cls="harness"), self.failed(cls="spec"), self.failed(cls="operator", why="force_stopped"),
                  self.failed(label="bakeoff-x"), self.failed(runner="/r/prompt-json-runner.py"), self.failed(nsample_of="j0")):
            self.assertIsNone(m._ladder_failed(j, {"jobs": [j]}), j)
            self.assertEqual(j["status"], "failed")

    def test_shadow_decides_and_records_and_changes_nothing(self):
        j = self.failed()
        was = json.dumps(j)
        with mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "shadow"}):
            self.assertIsNone(m._ladder_failed(j, {"jobs": [j]}))
        self.assertEqual(json.dumps(j), was)
        self.assertEqual([(r["action"], r["inputs"]["next"], r["applied"]) for r in self.audit], [("switch", "best", False)])

    def test_switched_off_mid_way_gives_every_held_row_back(self):
        j = self.failed()
        m._ladder_failed(j, {"jobs": [j]})
        with mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "off"}):
            self.assertEqual(self.tick(j)[1], [j])
        self.assertEqual((j["status"], j["failure_class"]), ("failed", "model"))

    def test_a_private_row_only_goes_to_a_mac_cleared_for_it(self):
        self.loaded(alpha=[], beta=["mid"])                                       # beta has no private_ok
        j = self.failed(task_kind="docsum", label="docsum-1", runner="/r/docsum_run.py")
        self.assertTrue(m._ql().is_private_row(j))
        m._ladder_failed(j, {"jobs": [j]})
        self.tick(j)
        self.assertEqual(j["ladder"]["want"]["mac"], "alpha")

    def test_a_studio_in_shadow_is_only_watched(self):
        self.lists(studio="shadow")
        j = self.failed(models_tried=["mid", "best"])
        m._ladder_failed(j, {"jobs": [j]})
        self.assertEqual(self.tick(j)[1], [j])
        self.assertIn("in shadow", j["failure_detail"])
        self.assertEqual(m._MR["resv"], {})
        self.assertEqual(m._bg_wants(self.now)["alpha"], {"model": "huge", "why": "model ladder (shadow)", "shadow": True})
        self.assertIsNone(m._bg_wants(self.now + m.LADDER_SHADOW_S)["alpha"])

    def test_ingen_is_switched_only_while_a_studios_control_is_on(self):
        can = {"local": bg_list(["best", "small"], {"huge": NEVER}, ["huge"])}
        for studio, away in (("shadow", False), ("off", False), ("on", True)):    # away: on, but no Studio answers any more
            self.lists(studio=studio, **can)
            if away:
                for n in ("alpha", "beta"):
                    m._BG_REMOTE["macs"][n]["rx"] = self.now - 86400
            j = self.failed(models_tried=["mid", "huge"])
            m._ladder_failed(j, {"jobs": [j]})
            j["ladder"]["wait_since"] = self.now - 7200
            with mock.patch.dict(m._BG_REMOTE, {"up_at": self.now - 86400}):
                ended = self.tick(j)[1]
            self.assertEqual((ended, j["ladder"]["placed"]),
                             ([], {"mac": "local", "model": "best", "switch": True}) if away else ([j], None), studio)

    def test_an_allowed_model_without_a_place_in_the_list_is_reported_once(self):
        self.lists(alpha=bg_list(ORDER + ["brand-new"]))
        j = self.failed()
        m._ladder_failed(j, {"jobs": [j]})
        self.tick(j)
        j["ladder"].update(want=None)
        self.tick(j)
        self.assertEqual([a[0] for a in self.alerts], ["model-ladder-unlisted"])
        self.assertIn("brand-new", self.alerts[0][1])

    def test_a_chain_dependency_is_waited_for_first(self):
        up = {"id": "up", "status": "running"}
        j = dict(self.failed(after="up"))
        m._ladder_failed(j, {"jobs": [up, j]})
        self.tick(up, j)
        self.assertTrue(m._ladder_held(j) and not j["ladder"]["want"])


class Exits(Base):
    @contextlib.contextmanager
    def locked(self, *jobs):
        st = {"jobs": list(jobs)}

        class L:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def load(self): return st
            def save(self, s): st.update(s)
        with mock.patch.object(m, "_Locked", L), contextlib.redirect_stdout(io.StringIO()):
            yield st

    def test_a_park_for_claude_waits_until_every_model_was_tried(self):
        j = self.failed()
        with self.locked(j):
            r = m.escalate_job("j1", "needs a judgment")
            self.assertEqual((r["escalated"], r["model_ladder"], j["status"]), (None, "j1", "pending"))
            j.update(status="failed", failure_class="model", ladder={"used_up": True, "tried": [{"model": "small", "mac": "local"}],
                                                                    "skipped": [{"model": "huge", "reason": NEVER}]})
            m.escalate_job("j1", "needs a judgment")
        self.assertEqual(j["status"], "needs_opus")
        self.assertIn("small (Ingen); skipped: huge (" + NEVER, j["escalation"]["reason"])

    def test_a_park_for_a_harness_fault_is_not_held(self):
        j = self.failed(cls="harness")
        with self.locked(j):
            m.escalate_job("j1", "broken harness")
        self.assertEqual(j["status"], "needs_opus")

    def test_an_nsample_group_that_did_not_win_hands_over_to_the_ladder(self):
        mem = [self.failed("j1-s%d" % i, nsample_of="j1", nsample_group="j1") for i in (1, 2)]
        j = self.failed(nsample={"state": "open", "group": "j1", "k": 2, "members": [x["id"] for x in mem]})
        with mock.patch.object(m, "ttc_mode", lambda k, *a: "live"):
            self.assertIsNone(m._ladder_failed(j, {"jobs": [j] + mem}))           # the group is still open
        j["nsample"]["state"] = "exhausted"
        self.assertTrue(m._ladder_failed(j, {"jobs": [j] + mem}, tried=mem))
        self.assertEqual([t["model"] for t in j["ladder"]["tried"]], ["small"] * 3)
        self.assertEqual(m.nsample_should_sample(dict(j, status="failed"), {"k": 3}), "the model ladder has it")

    def test_an_orphan_that_spent_its_budget_climbs_and_an_operator_stop_does_not(self):
        j = self.failed(status="running")
        with mock.patch.object(m, "_stamp_failure_class", lambda job: job.update(failure_class="timeout")), \
                mock.patch.object(m, "_persist_job_completion", lambda job: None), contextlib.redirect_stdout(io.StringIO()):
            m._finish_force_stopped({"jobs": [j]}, j, None, recovered=True, reason="wall_budget")
            self.assertEqual((j["status"], j["ladder"]["tried"][0]["mac"]), ("pending", "local"))
            k = self.failed("k", status="running")
            m._finish_force_stopped({"jobs": [k]}, k, None, recovered=True)
        self.assertEqual(k["status"], "failed")

    def test_next_model_takes_a_parked_row_back_and_the_rows_behind_it(self):
        j = self.failed(status="needs_opus", escalation={"prev_status": "failed", "reason": "needs a judgment"})
        b = {"id": "b", "status": "blocked", "after": "j1", "error": "blocked: upstream j1 escalated"}
        c = {"id": "c", "status": "blocked", "after": "b", "error": "blocked: upstream b escalated"}
        other = {"id": "o", "status": "blocked", "after": "zz", "error": "blocked: upstream zz failed"}
        with self.locked(j, b, c, other):
            r = m.next_model_job("j1")
        self.assertEqual((r["unblocked"], [x["status"] for x in (j, b, c, other)]), (["b", "c"], ["pending"] * 3 + ["blocked"]))
        self.assertNotIn("escalation", j)
        j["ladder"]["tried"] += [{"model": x, "mac": "alpha"} for x in ORDER]
        self.tick(j)                                                             # every model used: the park it came from
        self.assertEqual((j["status"], j["ladder"]["used_up"]), ("needs_opus", True))
        self.assertTrue(j["escalation"]["reason"].startswith("needs a judgment | "))
        self.assertIn("huge", j["escalation"]["reason"])

    def hold_row(self, **kw):
        return dict({"id": "h", "label": "fixtrial-x", "model": "best", "host_pref": "auto", "status": "pending",
                     "runner": "/x/lane-hold-runner.py"}, **kw)

    def test_a_lane_hold_row_asks_for_the_next_model_it_has_not_tried(self):
        self.loaded(local=["small"], alpha=["mid"])
        h = self.hold_row()
        with self.locked(h):
            m.next_model_job("h", ["best", "small"])
        self.assertTrue(m._ladder_held(h))
        self.tick(h)
        self.assertEqual((h["model"], h["host_pref"], m._ladder_held(h)), ("mid", m._ql().lane_for_peer("alpha"), False))
        h = self.hold_row()
        with self.locked(h):
            m.next_model_job("h", ORDER)
        lines, ended = self.tick(h)
        self.assertEqual((ended, h["status"], h["terminal_reason"]), ([h], "failed", "ladder_exhausted"))
        self.assertIn("models tried: best", h["failure_detail"])

    def test_a_lane_hold_row_that_already_runs_is_right_only_on_an_untried_model(self):
        h = self.hold_row(status="running")
        with self.locked(h):
            m.next_model_job("h", ["small"])
            for bad, tried in ((h, ["best"]), (self.hold_row(id="h2", status="failed"), []), (self.failed("p", status="pending"), [])):
                with self.locked(bad), self.assertRaises(m.QueueActionError):
                    m.next_model_job(bad["id"], tried)
        self.assertEqual((h["status"], h["model"], "ladder" in h), ("running", "best", False))
        p = self.hold_row()
        with self.locked(p), mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "shadow"}), self.assertRaises(m.QueueActionError):
            m.next_model_job("h", [])
        self.assertNotIn("ladder", p)

    def test_next_model_refuses_and_changes_nothing(self):
        spent = self.failed("spent", models_tried=ORDER)
        fault = self.failed("fault", cls="harness")
        parked = self.failed("parked", status="needs_opus", escalation={"prev_status": "done", "reason": "x"})
        running = self.failed("running", status="running")
        rows = (spent, fault, parked, running)
        before = json.dumps(rows)
        with self.locked(*rows):
            for x in rows:
                with self.assertRaises(m.QueueActionError):
                    m.next_model_job(x["id"])
            with mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "shadow"}), self.assertRaises(m.QueueActionError):
                m.next_model_job("spent")
        self.assertEqual(json.dumps(rows), before)

    def test_a_chains_next_round_starts_on_the_ladder(self):
        j = self.failed(status="pending", model="best", models_tried=["best", "small"], failure_class=None)
        m._ladder_start(j)
        self.assertEqual((j["ladder"]["hold"], [t["model"] for t in j["ladder"]["tried"]]), (True, ["best", "small"]))
        self.loaded(alpha=["mid"])
        self.tick(j)
        self.assertEqual((j["model"], j["host_pref"]), ("mid", "studio-db-alpha"))
        with mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "shadow"}):
            k = self.failed("k", status="pending", models_tried=[])
            m._ladder_start(k)
        self.assertNotIn("ladder", k)

    def test_a_row_that_climbed_and_passed_names_its_models_when_it_is_parked(self):
        j = self.failed(status="done", ladder={"tried": [{"model": "small", "mac": "local"}], "skipped": []})
        with self.locked(j):
            m.escalate_job("j1", "gate failed")
        self.assertIn("small (Ingen)", j["escalation"]["reason"])

    def test_the_audit_names_the_next_untried_model(self):
        self.assertEqual(m._ladder_next_untried(self.failed(models_tried=["best"])), "mid")
        self.assertIsNone(m._ladder_next_untried(self.failed(models_tried=ORDER)))


class PromptJobs(Base):
    """An app's prompt job whose caller asked for the paid fallback: every model a Mac serves or can switch to comes first, for at
    most PROMPT_LADDER_S. beta may not take private rows, so alpha is its only Studio."""
    UNRAID = "http://ur:11434"

    def setUp(self):
        super().setUp()
        self.cwd = Path(tempfile.mkdtemp(dir=T.TMP))
        self.task(fallback="paid", app="a")
        self.j = {"id": "p1", "label": "prompt-a-p1", "host_pref": "prompt", "model": "own", "status": "pending", "num_ctx": 6144,
                  "runner": next(x for x in m.ALLOWED_RUNNERS if x.endswith(m.PROMPT_RUNNER_NAME)), "paid_fallback": True,
                  "cwd": str(self.cwd), "task_file": str(self.cwd / "task.json")}
        self.ps = [("own", 8192)]                                                 # what Unraid has loaded; None = it does not answer
        self.w = mock.Mock(KNOWN_OLLAMA_HOSTS={"unraid": {"url": self.UNRAID}})
        for p in (mock.patch.dict(os.environ, {"PROMPT_JOB_RETRY_S": "0"}),
                  mock.patch.object(m, "_is_darkbloom_host", lambda u: u == T.LOCAL_URL),
                  mock.patch.object(m, "_darkbloom_loaded_ids", lambda: list(m._XL["obs"]["local"]["loaded"])),
                  mock.patch.object(m, "plex_gpu_wait", lambda *a, **k: None),
                  mock.patch.object(m, "_lane_name", lambda u: "unraid" if u == self.UNRAID else u),
                  mock.patch.object(m, "_ollama_loaded", lambda url: self.ps)):
            p.start()
            self.addCleanup(p.stop)
        self.loaded(local=["small"], alpha=["mid"])

    def task(self, **kw):
        (self.cwd / "task.json").write_text(json.dumps(dict({"system": "s", "text": "t"}, **kw)))

    def at(self, s, **loaded):
        """A daemon tick `s` seconds in, with fresh probes and lists; -> its log lines."""
        self.loaded(at=self.now + s, **loaded)
        for e in m._BG_REMOTE["macs"].values():
            e["rx"] = self.now + s
        lines, ended = m._ladder_tick({"jobs": [self.j]}, self.w, self.now + s, alert=lambda *a, **k: None)
        self.assertEqual((ended, [x for x in lines if "error" in x]), ([], []))
        self.reserve(self.j, now=self.now + s)
        return lines

    def launch(self, answer=None):
        """One launch as the queue builds it, on its first lane; -> (exit, model, local calls, paid calls)."""
        j, calls, real = self.j, [], runner.run
        self.assertFalse(m._ladder_held(j))
        lanes, pay = m._candidate_lanes(j, self.w), (j.get("ladder") or {}).get("paid_next")
        lane = lanes[0] if pay else m._prompt_open(j, lanes)[0][0]                # the loop passes a lane without a model by
        if lane == self.UNRAID:
            j["model"] = self.ps[0][0]
        cmd = m._build_cmd(j, lane, j["model"] if pay else m._xl_approve_model(j, lane) if m._extra_lane_route(lane) else None)
        cmd += m._prompt_hold_paid(j, self.w, cmd)
        with mock.patch.object(runner, "run", lambda a: real(a, call=lambda *x: calls.append(1) or answer)), \
                mock.patch.object(runner, "paid_step") as paid, contextlib.redirect_stdout(io.StringIO()):
            rc = runner.main(cmd[2:])
        if rc == m.PROMPT_NEXT_MODEL_EXIT:                                        # what the reap does
            (j.get("ladder") or {}).pop("placed", None)
        return rc, cmd[cmd.index("--model") + 1], len(calls), paid.call_count

    def served_fail(self):
        got = []
        for s in (0, 10, 20):
            self.at(s)
            got.append(self.launch("no json"))
        self.assertEqual(got, [(75, "small", 2, 0), (75, "mid", 2, 0), (75, "own", 2, 0)])

    def test_every_served_model_fails_then_a_switch_answers_and_nothing_is_paid(self):
        self.served_fail()
        self.at(30)
        self.assertEqual((m._ladder_held(self.j), self.j["ladder"]["want"]["mac"], self.j["ladder"]["want"]["model"]),
                         (True, "alpha", "best"))
        self.assertEqual(m._bg_wants(self.now)["alpha"]["model"], "best")
        self.at(300, alpha=["best"])
        self.assertEqual((self.j["model"], self.j["host_pref"], m._candidate_lanes(self.j, self.w)),
                         ("best", "prompt", [dict(m._xl_urls())["alpha"]]))
        self.assertEqual(self.launch('{"k": 1}'), (0, "best", 1, 1))              # paid_step itself sees that nothing is needed
        res = json.loads((self.cwd / "result.json").read_text())
        self.assertEqual((res["ok"], res["result"], res["model"]), (True, {"k": 1}, "best"))
        self.assertFalse(runner.needs_escalation({"fallback": "paid"}, res))

    def test_a_switch_is_followed_by_the_next_one_until_the_list_is_used_up_then_paid(self):
        self.served_fail()
        self.at(30)
        self.at(300, alpha=["best"])
        self.assertEqual(self.launch("no json"), (75, "best", 2, 0))
        self.at(310)
        self.assertEqual(self.j["ladder"].get("want"), None)                      # alpha is still kept for best in this tick
        self.at(320)
        self.assertEqual(self.j["ladder"]["want"]["model"], "huge")
        self.at(600, alpha=["huge"])
        self.assertEqual(self.launch("no json"), (75, "huge", 2, 0))
        self.assertIn("the paid call is next", self.at(610)[0])
        self.assertEqual(self.launch(), (0, "small", 0, 1))                       # no model is asked twice

    def test_the_time_limit_then_paid_and_the_mac_is_let_go(self):
        self.served_fail()
        self.at(30)
        start = self.j["ladder"]["wait_since"]
        self.assertEqual(start, self.now + 10)                                    # from the first unusable answer
        self.at(start - self.now + m.PROMPT_LADDER_S - 1)
        self.assertTrue(m._ladder_held(self.j))
        self.assertIn("within 30 min", self.at(start - self.now + m.PROMPT_LADDER_S)[0])
        self.assertEqual((m._ladder_held(self.j), m._MR["resv"], m._bg_wants(self.now)["alpha"]), (False, {}, None))
        self.assertEqual(self.launch(), (0, "small", 0, 1))

    def test_no_mac_available_waits_for_one_until_the_limit_then_paid(self):
        self.ps = None
        self.lists(alpha=bg_list(ORDER, mode="off"))
        self.loaded(local=[], alpha=[])
        m._XL["obs"]["alpha"].update(ok=False, status={})
        self.at(0)
        self.assertFalse(m._ladder_held(self.j))
        self.at(200)
        self.assertIn("alpha: no fresh answer", self.j["ladder"]["why"])
        with mock.patch.dict(m._BG_REMOTE, {"up_at": self.now}):
            self.at(1000)
        self.assertEqual((m._ladder_held(self.j), m._MR["resv"], self.j["ladder"]["why"]),
                         (True, {}, "no Mac serves a model or can switch to one"))
        back = json.loads(json.dumps(self.j))
        self.assertIn("within 30 min", self.at(m.PROMPT_LADDER_S)[0])
        self.assertEqual(self.launch()[2:], (0, 1))
        self.j = back
        self.at(400, local=["small"])                                             # Ingen is back first: an ordinary first attempt
        self.assertNotIn("ladder", self.j)
        self.assertEqual(self.launch('{"k": 1}')[:3], (0, "small", 1))

    def test_the_paid_only_launch_needs_no_mac(self):
        src = Path(m.__file__).read_text()
        self.assertLess(src.index("if _pay_only:"), src.index("_ldw = lane_down_wait(name)"))
        self.assertIn("if _plan_rt is not None and not _pay_only:", src)
        self.assertIn('(job.get("ladder") or {}).pop("placed", None)', src)

    def test_a_model_ingen_can_never_hold_is_never_asked_of_ingen(self):
        self.lists(local=bg_list(["best", "small"], {"huge": NEVER}, ["huge"]), alpha=bg_list(ORDER, mode="off"))
        self.assertIsNone(m.bloom_lane_head([self.j]))
        self.served_fail()
        self.at(30)
        self.assertEqual(self.j["ladder"]["placed"], {"mac": "local", "model": "best", "switch": True})
        self.assertEqual(m.bloom_lane_head([self.j])["model"], "best")            # Ingen's own control target
        self.assertEqual(m._candidate_lanes(self.j, self.w), [])                  # not back to a model that failed
        self.at(300, local=["best"])
        self.assertEqual(self.launch("no json"), (75, "best", 2, 0))
        self.at(310)
        self.assertTrue(self.j["ladder"]["paid_next"])
        self.assertIn(("huge", True), [(x["model"], NEVER in x["reason"]) for x in self.j["ladder"]["skipped"]])
        self.assertIsNone(m.bloom_lane_head([self.j]))

    def test_a_mac_at_its_hourly_limit_is_not_asked(self):
        self.lists(alpha=bg_list(ORDER, blocked="2 model picks in this hour"))
        self.served_fail()
        self.at(30)
        self.assertEqual((m._ladder_held(self.j), m._MR["resv"], m._bg_wants(self.now)["alpha"]), (True, {}, None))
        self.assertIn("2 model picks in this hour", self.j["ladder"]["why"])
        free = json.loads(json.dumps(self.j))
        self.at(10 + m.PROMPT_LADDER_S)
        self.assertEqual((m._MR["resv"], self.launch()), ({}, (0, "small", 0, 1)))
        self.j = free
        self.lists()                                                              # the hour is over
        self.at(900)
        self.assertEqual(self.j["ladder"]["want"]["model"], "best")

    def test_plex_on_the_unraid_gpu_does_not_stop_a_switch(self):
        with mock.patch.object(m, "plex_gpu_wait", lambda name, *a: "Plex is playing" if name == "unraid" else None):
            for s in (0, 10):
                self.at(s)
                self.launch("no json")
            self.at(20)
            self.assertEqual(self.j["ladder"]["want"]["model"], "best")

    def test_a_studio_that_serves_two_models_gives_the_one_it_has_not_had(self):
        self.loaded(local=[], alpha=["mid", "best"])
        self.ps = None
        self.at(0)
        self.assertEqual(self.launch("no json")[1], "mid")
        self.at(10)
        self.assertEqual(self.launch('{"k": 1}')[:2], (0, "best"))

    def test_without_the_paid_fallback_nothing_changes(self):
        self.task()
        self.j["paid_fallback"] = False
        before = json.dumps(self.j)
        lanes = m._candidate_lanes(self.j, self.w)
        self.at(0)
        self.at(4000, local=[], alpha=[])
        self.assertEqual((json.dumps(self.j), m._candidate_lanes(self.j, self.w), m._MR["resv"]), (before, lanes, {}))
        self.loaded(local=["small"])
        self.assertEqual(self.launch("no json")[:3], (0, "small", 2))             # its own answer is final, as before
        self.assertEqual(json.loads((self.cwd / "result.json").read_text())["error"], "E_NOT_JSON")

    def test_with_the_router_off_only_the_served_models_are_tried(self):
        with mock.patch.dict(os.environ, {"MAC_ROUTER": "0"}):
            self.at(0)
            self.assertEqual(self.launch("no json")[0], 75)
            self.at(10)
            self.assertNotIn("ladder", self.j)


if __name__ == "__main__":
    import unittest
    unittest.main()
