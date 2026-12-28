"""The model ladder: every model is tried before Claude or paid credits (escalation_ladder.py, pure part)."""
import copy

import escalation_ladder as el

ORDER = ["best", "second", "huge", "small"]


def mac(name, loaded=(), allowed=ORDER, switch="on", **kw):
    d = {"name": name, "lane": name + "-lane", "fresh": True, "takes_private": name == "local", "loaded": set(loaded),
         "excluded": set(), "allowed": {m: m for m in allowed}, "refused_why": {}, "can_switch": set(allowed), "switch": switch,
         "blocked": None, "never": {}}
    d.update(kw)
    return d


def rec(*tried, **kw):
    return dict({"tried": [{"model": m, "mac": "local"} for m in tried]}, **kw)


def step(macs, r, now=1000.0, order=ORDER, **kw):
    d = el.next_model(order, macs, r, now, **kw)
    return d["do"], d["model"], d["mac"]


def why(macs, r, model, now=1000.0, order=ORDER, **kw):
    return next((s["reason"] for s in el.next_model(order, macs, r, now, **kw)["skipped"] if s["model"] == model), None)


def test_served_models_come_first_ingen_then_the_studios_then_switches():
    macs = [mac("local", ["small"], never={"huge": "Exceeds this Mac's memory eligibility"}), mac("sorna", ["second"]), mac("nublar")]
    assert step(macs, rec()) == ("run", "small", "local")
    assert step(macs, rec("small")) == ("run", "second", "sorna")
    assert step(macs, rec("small", "second")) == ("switch", "best", "sorna")
    assert step(macs, rec("small", "second", "best")) == ("switch", "huge", "sorna")
    assert step(macs, rec(*ORDER)) == ("used_up", None, None)


def test_a_tried_model_is_not_repeated_on_another_mac():
    assert step([mac("local"), mac("sorna", ["best"]), mac("nublar", ["best"])], rec("best"))[1] != "best"


def test_a_model_no_studio_can_take_goes_to_ingen_and_one_ingen_cannot_hold_never_does():
    no = "Exceeds this Mac's memory eligibility"
    macs = [mac("local", never={"huge": no}, allowed=["best"]), mac("sorna", allowed=["huge"]), mac("nublar", allowed=["huge"])]
    assert step(macs, rec()) == ("switch", "best", "local")
    assert step(macs, rec("best")) == ("switch", "huge", "sorna")
    macs = [macs[0], mac("sorna", allowed=[]), mac("nublar", allowed=[])]
    assert step(macs, rec("best"))[0] == "used_up" and no in why(macs, rec("best"), "huge")


def test_jobs_share_a_switch_and_the_studios_work_on_different_models():
    macs = [mac("local", allowed=[]), mac("sorna"), mac("nublar")]
    held = {"sorna": {"mk": "best", "switch": True, "jobs": 0}}
    assert step(macs, rec(), reserved=held) == ("switch", "best", "sorna")                  # nobody waits there yet
    held["sorna"]["jobs"] = 1
    assert step(macs, rec(), reserved=held) == ("switch", "second", "nublar")               # the other Studio takes its next model
    held["nublar"] = {"mk": "second", "switch": True, "jobs": 1}
    assert step(macs, rec(), reserved=held) == ("switch", "best", "sorna")                  # both in use: share
    assert step(macs, rec("best", "second"), reserved=held)[0] == "wait"                    # its models need a free Studio


def test_a_job_that_cannot_join_a_switch_uses_the_free_studio():
    macs, held = [mac("local", allowed=[]), mac("sorna"), mac("nublar")], {"sorna": {"mk": "best", "switch": True, "jobs": 1}}
    for r in (rec(*ORDER[1:], switches=[["sorna", "best"]]), rec(*ORDER[1:], infra=[["sorna", "best"]])):
        assert step(macs, r, reserved=held) == ("switch", "best", "nublar")
    assert step(macs, rec(*ORDER[1:]), reserved=held) == ("switch", "best", "sorna")        # one that can join does


def test_ingen_is_not_switched_while_no_studios_control_is_on():
    macs = [mac("local", ["small"]), mac("sorna", ["second"], switch="shadow"), mac("nublar", switch="off")]
    assert step(macs, rec(), studios_on=False) == ("run", "small", "local")                 # loaded models only
    assert step(macs, rec("small"), studios_on=False) == ("run", "second", "sorna")
    assert step(macs, rec("small", "second"), studios_on=False)[0] == "used_up"
    assert "no Studio's BloomGauge control is on" in why(macs, rec("small", "second"), "best", studios_on=False)
    assert step(macs, rec("small", "second")) == ("switch", "best", "local")


def test_a_mac_without_a_fresh_probe_gets_a_bounded_wait():
    macs = [mac("local", allowed=[]), mac("sorna", ["second"], allowed=["second"], switch="shadow", fresh=False)]
    r = rec("best", wait_since=1000.0)
    assert step(macs, r)[0] == "wait" and "sorna" in el.next_model(ORDER, macs, r, 1000.0)["why"]
    assert step(macs, r, now=1000.0 + el.UNKNOWN_WAIT_S)[0] == "used_up"
    macs[1]["up_at"] = 5000.0                                                              # the queue itself just started
    assert step(macs, r, now=5100.0)[0] == "wait"
    assert step(macs, dict(r, infra=[["sorna", "second"]]))[0] == "used_up"                # nothing left it could serve
    assert step([macs[0], dict(macs[1], fresh=True, loaded=set())], r)[0] == "used_up"     # it answered: it does not serve it


def test_a_studio_that_never_got_free_is_not_asked_again():
    macs, r = [mac("local", allowed=[]), mac("sorna"), mac("nublar")], rec(*ORDER[1:], undrained=["sorna"])
    assert step(macs, r) == ("switch", "best", "nublar")
    assert step(macs[:2], r)[0] == "used_up" and "did not end for 3 h" in why(macs[:2], r, "best")
    assert step([mac("local"), macs[1]], r) == ("switch", "best", "local")


def test_a_lane_fault_spends_the_pair_and_says_so_not_that_a_switch_failed():
    macs = [mac("local", allowed=[]), mac("sorna", allowed=["best"]), mac("nublar", allowed=[])]
    r = rec("second", "huge", "small", infra=[["sorna", "best"]])
    assert step(macs, r)[0] == "used_up"
    t = why(macs, r, "best")
    assert "lane there failed" in t and "not tried" in t and "switch or load" not in t
    assert "switch or load" in why(macs, rec("second", "huge", "small", switches=[["sorna", "best"]]), "best")


def test_a_failed_switch_is_not_an_attempt_and_is_tried_once_per_mac():
    macs = [mac("local", allowed=[]), mac("sorna"), mac("nublar")]
    r = rec("second", "huge", "small", switches=[["sorna", "best"]])
    assert step(macs, r) == ("switch", "best", "nublar")
    r["switches"].append(["nublar", "best"])
    assert step(macs, r)[0] == "used_up" and "failed for this job" in why(macs, r, "best")


def test_waiting_is_bounded():
    macs = [mac("local", allowed=[]), mac("sorna", blocked="no model pick left there this hour"), mac("nublar", allowed=None or [])]
    macs[2]["allowed"] = None
    assert step(macs, rec(wait_since=1000.0))[0] == "wait"
    assert step(macs, rec(wait_since=1000.0), now=1000.0 + el.WAIT_CAP_S)[0] == "used_up"
    silent = [mac("local", allowed=[]), dict(mac("sorna"), allowed=None)]                   # a Studio that does not answer
    assert step(silent, rec(wait_since=1000.0))[0] == "wait"
    assert step(silent, rec(wait_since=1000.0), now=1000.0 + el.UNKNOWN_WAIT_S)[0] == "used_up"
    silent[1]["list_at"] = 1000.0 + 5000                                                  # it answered lately: wait again
    assert step(silent, rec(wait_since=1000.0), now=1000.0 + 5000 + 300)[0] == "wait"


def test_skips_carry_their_reason():
    macs = [mac("local", allowed=[]), mac("sorna", switch="shadow"), mac("nublar", switch="off")]
    assert "in shadow" in why(macs, rec(), "best") and "off" in why(macs, rec(), "best")
    assert why(macs, rec(), "best", deny=["best"]) == "on the task's deny list"
    assert why(macs, rec(), "best", num_ctx=9000, ctx={"best": 8000}) == "context too small (8000 < 9000)"
    assert why(macs, rec(unfit=[{"model": "best", "reason": "context too small"}]), "best") == "context too small"
    assert "no private_ok" in why([mac("local", allowed=[]), mac("sorna")], rec(), "best", private=True)
    assert "escalation.models" in why([mac("sorna", allowed=["new-one"])], rec(), "new-one")


def test_private_rows_stay_on_macs_cleared_for_them():
    assert step([mac("local", allowed=[]), mac("sorna", ["best"])], rec(), private=True)[0] == "used_up"
    assert step([mac("local", allowed=[]), mac("sorna", ["best"], takes_private=True)], rec(), private=True)[:2] == ("run", "best")


def test_unraid_and_cluster_models_only_while_they_are_served():
    order, off = ["glm", "qwen3:8b"], [mac("local", allowed=[])]
    assert step(off, rec(), order=order, cluster={"glm": False})[0] == "used_up"
    assert why(off, rec(), "glm", order=order, cluster={"glm": False}) == "no cluster window is open"
    assert "Unraid" in why(off, rec(), "qwen3:8b", order=order, cluster={"glm": False})
    assert step(off, rec(), order=order, cluster={"glm": True}, unraid=["qwen3:8b"]) == ("run", "qwen3:8b", "unraid")
    assert step(off, rec("qwen3:8b"), order=order, cluster={"glm": True}) == ("run", "glm", "cluster")


def test_a_load_that_failed_on_unraid_or_the_cluster_is_not_asked_for_again():
    order, off = ["glm", "qwen3:8b"], [mac("local", allowed=[])]
    r, kw = rec(switches=[["unraid", "qwen3:8b"], ["cluster", "glm"]]), dict(order=order, cluster={"glm": True}, unraid=["qwen3:8b"])
    assert step(off, r, **kw)[0] == "used_up" and "failed for this job" in why(off, r, "glm", **kw)


def test_an_app_that_waits_never_switches_a_mac():
    macs = [mac("local", ["small"]), mac("sorna")]
    assert step(macs, rec(), served_only=True) == ("run", "small", "local")
    assert step(macs, rec("small"), served_only=True)[0] == "used_up"


def test_only_a_models_own_failure_moves_the_ladder():
    v = lambda c, t="", d="": el.attempt_verdict({"failure_class": c, "terminal_reason": t, "failure_detail": d})
    assert [v("model"), v("timeout"), v("exploration-exhausted"), v("context", "error_loop")] == ["tried"] * 4
    assert v("model", d="mini-swe-runner RESULT: tests class=TEST") == "tried"
    assert v("context", "context_starved") == "size" and v("infra") == "infra"
    assert [v("harness"), v("spec"), v("operator"), v("stale-base"), v("context", "fixed_lane_exhausted"), v(None),
            v("model", d="mini-swe-runner RESULT: x class=TEST-SUSPECT"), v("model", d="RESULT: x class=SPEC")] == [None] * 8


def test_hold_and_the_hand_off_line():
    row = {"model": "best", "failure_class": "model"}
    assert "second" in el.hold(row, ORDER, "live")
    assert el.hold(row, ORDER, "shadow") is None and el.hold(dict(row, failure_class="harness"), ORDER, "live") is None
    assert el.hold(dict(row, models_tried=ORDER), ORDER, "live") is None
    done = dict(row, ladder={"used_up": True, "tried": [{"model": "best", "mac": "sorna"}],
                             "skipped": [{"model": "small", "reason": "context too small"}]})
    assert el.hold(done, ORDER, "live") is None
    assert el.summary(done) == "models tried: best (Isla Sorna); skipped: small (context too small)"
    refused = [{"model": "big", "reason": "local: Exceeds this Mac's memory eligibility; sorna: not allowed; nublar: not allowed"},
               {"model": "mid", "reason": "no Mac could switch for 3 h (sorna: 2 picks this hour)"}, {"model": "p", "reason": "private row: only for a Mac with private_ok"}]
    assert el.summary(dict(done, ladder=dict(done["ladder"], skipped=refused)), macs=False) == (
        "models tried: best; skipped: big (Exceeds this Mac's memory eligibility; not allowed), "
        "mid (no Mac could switch for 3 h (2 picks this hour)), p (private row: only for a Mac with private_ok)")
    # a lane-hold row that never ran only had a placeholder model: skipped, not tried
    never = {"model": "small", "ladder": {"used_up": True, "why": "x", "skipped": [{"model": "small", "reason": "context too small"}]}}
    assert el.summary(never).startswith("models tried: none; skipped: small (context too small)")
    assert "not used: a benchmark" in el.summary(dict(row, ladder={"used_up": True, "why": "a benchmark"}))


def test_a_spent_attempt_does_not_end_the_ladder():
    d = el.decide(("skip", "x"), 99999, 3600, untried_model="second")
    assert (d["rung"], d["model"]) == ("second_model", "second")
    assert el.decide(("skip", "x"), 99999, 3600)["rung"] == "claude"


def test_the_shipped_list_is_one_order_for_every_role_and_every_model_has_a_profile():
    import model_profile as mp
    data = copy.deepcopy(mp.load_profiles())                 # the cached table is shared: never edit it in place
    order = mp.escalation_models("author", data)
    assert order == mp.escalation_models("coding", data) == mp.escalation_models(None, data)
    assert len(order) >= 12 and len({el.mkey(m) for m in order}) == len(order)
    assert mp.check_policy(data) == []
    data["escalation"]["models"] = order + ["ghost"]
    assert any("ghost" in p for p in mp.check_policy(data))


def test_a_kind_of_work_puts_its_measured_models_first_and_never_uses_its_denied_ones():
    import model_profile as mp
    data = copy.deepcopy(mp.load_profiles())
    order, kinds = mp.escalation_models("coding", data), data["escalation"]["kinds"]
    fix, first, deny = mp.escalation_models("coding", data, kind="code_fix"), kinds["code_fix"]["models"], kinds["code_fix"]["deny"]
    assert deny and fix[:len(first)] == first and not set(fix) & set(deny)
    assert sorted(fix + deny) == sorted(order)                                   # nothing else is lost or added
    assert mp.escalation_models("coding", data, kind="no-such-kind") == order    # a kind with no entry: the list as it is
    assert mp.escalation_models("coding", data, kind="pr_review") == []          # no local model takes it: Claude
    assert mp.kind_of_runner("mini-swe-runner.py", data) == mp.kind_of_runner("lane-hold-runner.py", data) == "code_fix"
    assert mp.kind_of_runner("docsum_run.py", data) is None and mp.kind_of_runner("", data) is None
    assert mp.kind_order(["best", "mid"], "code_fix", data) == ["best", "mid"]   # a list of other models passes through
    assert mp.kind_order(["gpt-oss-20b", "gemma-4-26b-8bit", "Qwen3.5-9B"], "json_decision", data) == \
        ["gemma-4-26b-8bit", "Qwen3.5-9B", "gpt-oss-20b"]                        # BloomGauge's id is the entry it names
    # Ingen is asked first and serves a model with no fix to its name: the kind's deny list sends the job past it
    macs = [mac("local", deny, allowed=deny), mac("sorna", first[:1], allowed=first)]
    for x in macs:
        x["allowed"], x["can_switch"] = {el.mkey(i): i for i in x["allowed"]}, set()
    d = el.next_model(order, macs, {}, 1000.0)
    assert (d["do"], d["model"], d["mac"]) == ("run", deny[0], "local")
    d = el.next_model(mp.kind_order(order, "code_fix", data), macs, {}, 1000.0, deny=mp.kind_deny("code_fix", data))
    assert (d["do"], d["model"], d["mac"]) == ("run", first[0], "sorna")
    assert {"model": deny[0], "reason": "on the task's deny list"} in d["skipped"]


def test_a_kinds_entry_is_checked_against_the_list_and_needs_its_measurement():
    import model_profile as mp
    data = copy.deepcopy(mp.load_profiles())
    assert mp.check_policy(data) == []
    bad = lambda **kw: mp.check_policy(dict(data, escalation=dict(data["escalation"], kinds={"k": dict(  # noqa: E731
        {"models": ["gpt-oss-20b"], "check": "c", "evidence": "e"}, **kw)})))
    assert bad() == []
    assert any("'ghost' is not in escalation.models" in p for p in bad(deny=["ghost"]))
    assert any("both `models` and `deny`" in p for p in bad(models=["gemma-4-26b"], deny=["gemma-4-26b-8bit"]))   # one model, two spellings
    assert any("k: not a mapping" in p for p in mp.check_policy(dict(data, escalation=dict(data["escalation"], kinds={"k": "x"}))))
    assert any("no `evidence`" in p for p in bad(evidence=" ")) and any("no `check`" in p for p in bad(check=None))
    assert any("`local: false` with models" in p for p in bad(local=False))
    two = dict(data, escalation=dict(data["escalation"], kinds={k: {"runners": ["r.py"], "check": "c", "evidence": "e"} for k in "ab"}))
    assert any("runner 'r.py' is also under 'a'" in p for p in mp.check_policy(two))


SHARED = ["gpt-oss-20b", "gemma-4-26b-qat-4bit", "gemma-4-26b-8bit", "nvidia-nemotron-3.5-lightning", "ternary-bonsai-2-27b",
          "qwen3.5-35b-a3b", "Qwen3.5-9B", "qwen3.6-35b-a3b-vl-mtp-mxfp8", "EigenLabs/Ternary-Bonsai-2-9B-MLX-2bit",
          "thinkingmachines/Inkling-2-Mini"]
STUDIO_ONLY = ["qwen4-35b-a3b", "EigenLabs/Qwen3.8-27B-4bit-mtp"]


def test_every_id_bloomgauge_allows_is_one_ladder_entry_and_one_profile_and_back():
    import model_profile as mp
    data = mp.load_profiles()
    order = mp.escalation_models("coding", data)
    ids = SHARED + STUDIO_ONLY
    hit = {i: [m for m in order if el.mkey(m) == el.mkey(i)] for i in ids}
    assert all(len(v) == 1 for v in hit.values()), hit
    assert len({el.mkey(i) for i in ids}) == len(ids)                         # no two ids share an entry
    assert all(mp._find_entry(data, i)[1] is not None for i in ids)           # every id has a profile
    assert hit["gemma-4-26b-8bit"] == ["gemma-4-26b"]
    # the other way: only the Unraid and cluster entries have no BloomGauge id
    assert sorted(m for m in order if not any(m in v for v in hit.values())) == \
        sorted(["qwen3.8:27b-q4_K_M", "qwen3:14b", "qwen3:8b", "glm-5.3-flash", "qwen3.8-flash-next"])


def test_the_shipped_list_is_walked_through_gemma_8bit_and_raises_no_unlisted_alert_on_the_live_lists():
    import model_profile as mp
    order = mp.escalation_models("coding", mp.load_profiles())
    allowed = {el.mkey(i): i for i in SHARED}
    no = "Exceeds this Mac's memory eligibility"
    macs = [mac("local", ["gemma-4-26b-8bit"], allowed=SHARED, never={}, can_switch=set(), switch="shadow"),
            mac("sorna", allowed=SHARED + STUDIO_ONLY), mac("nublar", allowed=SHARED + STUDIO_ONLY)]
    for m in macs:
        m["allowed"], m["can_switch"] = {el.mkey(i): i for i in m["allowed"]}, {el.mkey(i) for i in m["allowed"]}
    macs[0]["never"] = {el.mkey(i): no for i in STUDIO_ONLY}
    d = el.next_model(order, macs, {}, 1000.0)
    assert (d["do"], d["model"], d["mac"]) == ("run", "gemma-4-26b", "local")        # served on Ingen as BloomGauge spells it
    assert not [s for s in d["skipped"] if s.get("unlisted")]
    d = el.next_model(order, macs, {"tried": [{"model": "gemma-4-26b-8bit", "mac": "local"}]}, 1000.0)
    assert d["model"] != "gemma-4-26b" and not [s for s in d["skipped"] if s.get("unlisted")]
    macs[0]["loaded"] = set()
    d = el.next_model(order, macs, {}, 1000.0)                                         # nothing served: the switch asks for BloomGauge's id
    assert (d["do"], d["model"], d["mac"]) == ("switch", "gemma-4-26b", "sorna") and "gemma-4-26b" in macs[1]["allowed"]
