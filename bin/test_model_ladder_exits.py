"""Every way out of the local pipeline asks for the next untried model before it spends Claude or paid credits.
Temp files and fake hooks only: no queue, no network, no claude."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="ladder-exits-"))
os.environ["OLLAMA_QUEUE_NO_NOTIFY"] = "1"
os.environ["OLLAMA_QUEUE_STATE"] = str(TMP / "state.json")


def load(name, file):
    ld = importlib.machinery.SourceFileLoader(name, str(HERE / file))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ld))
    ld.exec_module(mod)
    return mod


pl = load("pl_exits", "pipeline_ladder.py")
heal = load("heal_exits", "dispatch-self-heal.py")
gate = load("gate_exits", "gate-on-complete.py")
q = load("queue_exits", "ollama-queue.py")
runner = load("prompt_runner_exits", "prompt-json-runner.py")
LIVE = mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "live"})
SHADOW = mock.patch.dict(os.environ, {"QUEUE_TTC_LADDER_MODE": "shadow"})


class SelfHeal(unittest.TestCase):
    def walk(self, next_model, verdict=None, respec="skip:x"):
        """process_job on a parked row; returns (its word, sonnet calls, re-specs)."""
        spent = []
        wt = Path(tempfile.mkdtemp(dir=TMP))
        (wt / "lib.js").write_text("return getSettings();\n")
        find = [{"file": "lib.js", "line": 1, "quote": "return getSettings();"}]
        hooks = {"enqueue": lambda argv: (None, "refused"), "resolve": lambda j: True, "alive": lambda p: False,
                 "respec": lambda *a: spent.append("respec") or respec, "run_verify": lambda j: (1, "tail"),
                 "sonnet": lambda p: spent.append("sonnet") or "", "opus": None, "esc_dir": str(wt),
                 "local_verdict": lambda j, r: (verdict, bool(verdict), find if verdict else []),
                 "protect_path": str(wt / "protect.json"), "tooling_path": str(wt / "tooling.jsonl")}
        if next_model:
            hooks["next_model"] = next_model
        row = {"id": "j", "label": "x-fam", "status": "needs_opus", "cwd": str(wt), "model": "small",
               "escalation": {"reason": "x", "escalated_at": "2026-01-01T00:00:00+00:00", "prev_status": "failed"}}
        return pl.process_job(row, [row], hooks, wt / "led.json"), spent

    def test_the_next_model_runs_before_a_claude_adjudication(self):
        word, spent = self.walk(lambda j: True)
        self.assertEqual((word.split(":")[0], spent), ("wait", []))

    def test_a_queue_that_cannot_be_asked_does_not_open_the_way_to_claude(self):
        def broken(job):
            raise TimeoutError
        word, spent = self.walk(broken)
        self.assertEqual((word, spent), ("wait:model ladder cannot be asked (TimeoutError)", []))

    def test_claude_is_asked_once_no_model_is_left(self):
        self.assertEqual(self.walk(lambda j: False)[1], ["sonnet"])
        self.assertEqual(self.walk(None)[1], ["sonnet"])                          # a caller without the hook: as before

    def test_the_hook_asks_the_queue_only_while_the_ladder_is_live(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0))
        with mock.patch.object(heal.subprocess, "run", run):
            with SHADOW:
                self.assertFalse(heal._queue_next_model({"id": "j"}))
            with LIVE:
                self.assertFalse(heal._queue_next_model({"id": "j", "ladder": {"used_up": True}}))
                self.assertEqual(run.call_count, 0)
                self.assertTrue(heal._queue_next_model({"id": "j"}))
                self.assertEqual(run.call_args[0][0][-2:], ["next-model", "j"])
                run.return_value.returncode = 1
                self.assertFalse(heal._queue_next_model({"id": "j"}))
        self.assertIs(heal.ladder_hooks()["next_model"], heal._queue_next_model)

    def test_a_respec_that_cannot_launch_spends_no_sonnet_call(self):
        with mock.patch.object(heal, "rewrite_intent_argv", side_effect=AssertionError("spent")), \
                mock.patch.object(heal, "auto_driver_live", lambda *a, **k: False, create=True):
            runs = Path(tempfile.mkdtemp(dir=TMP))
            (runs / "argv").mkdir()
            (runs / "argv" / "x-fam.json").write_text('{"argv": ["--intent", "do the thing"], "cwd": "/"}')
            word = heal.respec_job({"id": "j", "label": "x-fam"}, "notes", "why", ledger_path=runs / "led.json", runs_dir=runs)
            bare = heal.respec_job({"id": "j", "label": "y-fam"}, "notes", "why", ledger_path=runs / "led.json", runs_dir=runs)
        self.assertTrue(word.startswith("skip:old auto driver retired"), word)
        self.assertTrue(bare.startswith("park:no recorded dispatch-auto argv"), bare)     # still parked, with its alert


class Gate(unittest.TestCase):
    def rung(self, tried, rec=None):
        with mock.patch.object(gate, "_job_field", lambda jid, k: rec if k == "ladder" else None):
            return gate.next_ladder_rung("j", "some-earlier-model", tried)

    def test_a_failed_gate_takes_the_next_model_of_the_one_list(self):
        import model_profile
        order = model_profile.escalation_models("coding")
        with LIVE:
            self.assertEqual(self.rung([]), {"model": order[0], "host": None})
            self.assertEqual(self.rung(order[:3])["model"], order[3])
            self.assertEqual(self.rung([], {"tried": [{"model": order[0], "mac": "alpha"}]})["model"], order[1])
            self.assertIsNone(self.rung(order))
            self.assertIsNone(self.rung([], {"used_up": True, "tried": []}))
        with SHADOW, mock.patch.object(gate, "load_model_ladder", lambda: [{"model": "old", "host": "studio"}]):
            self.assertEqual(self.rung([]), {"model": "old", "host": "studio"})

    def requeue(self, **kw):
        with mock.patch.object(gate, "_job_field", lambda jid, k: None):
            argv, _ = gate.autofix_build_requeue("j", {"model": "m0", "cwd": str(TMP)}, TMP, 1, "j", {"class": "code"}, **kw)
        return argv

    def test_the_next_round_goes_on_the_queues_ladder(self):
        argv = self.requeue(override_model="m1", override_host=None, models_tried=["m0"])
        self.assertIn("--ladder", argv)
        self.assertNotIn("--host", argv)
        self.assertEqual(argv[argv.index("--models-tried") + 1], "m0")
        argv = self.requeue(override_model="m1", override_host="unraid")
        self.assertNotIn("--ladder", argv)
        self.assertEqual(argv[argv.index("--host") + 1], "unraid")


class Prompt(unittest.TestCase):
    """An app's prompt job: the other served models answer before the paid call. Never a load, never a switch."""
    OTHER = "http://ur:11434"

    def setUp(self):
        self.cwd = Path(tempfile.mkdtemp(dir=TMP))
        (self.cwd / "task.json").write_text('{"system": "s", "text": "t", "fallback": "paid", "app": "a", "required": ["k"]}')
        self.job = {"id": "p", "host_pref": "prompt", "model": "own", "status": "pending",
                    "runner": next(x for x in q.ALLOWED_RUNNERS if x.endswith(q.PROMPT_RUNNER_NAME)), "num_ctx": 6144, "cwd": str(self.cwd), "task_file": str(self.cwd / "task.json")}
        self.ps = [("m2", 8192)]
        w = mock.Mock(KNOWN_OLLAMA_HOSTS={"unraid": {"url": self.OTHER}})
        self.w = w
        for p in (LIVE, mock.patch.dict(os.environ, {"PROMPT_JOB_RETRY_S": "0"}),
                  mock.patch.object(q, "_darkbloom_url", lambda: "http://db:8000"),
                  mock.patch.object(q, "_is_darkbloom_host", lambda u: u == "http://db:8000"),
                  mock.patch.object(q, "_darkbloom_loaded_ids", lambda: ["m1"]),
                  mock.patch.object(q, "_xl_urls", lambda: []),
                  mock.patch.object(q, "PROMPT_JOB_MODELS", ("m1", "m2", "m3")),
                  mock.patch.object(q, "_ollama_loaded", lambda url: self.ps)):
            p.start()
            self.addCleanup(p.stop)

    def attempt(self, lane, answer, paid=None):
        """One launch as the queue builds it; -> (runner exit, lanes the queue would use next)."""
        if lane == self.OTHER:
            self.job["model"] = self.ps[0][0]                                    # the launch loop runs what is loaded there
        cmd = q._build_cmd(self.job, lane)
        cmd += q._prompt_hold_paid(self.job, self.w, cmd)
        calls = []

        def call(sy, us):
            calls.append(1)
            if isinstance(answer, Exception):
                raise answer
            return answer
        real = runner.run
        with mock.patch.object(runner, "run", lambda a: real(a, call=call)), contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(runner, "paid_step", side_effect=paid or AssertionError("paid credits were spent")):
            rc = runner.main(cmd[2:])
        self.calls, self.out = len(calls), out.getvalue()
        return rc, q._candidate_lanes(self.job, self.w)

    def test_the_other_served_model_answers_before_the_paid_call(self):
        self.assertEqual(self.attempt("http://db:8000", "no json"), (75, [self.OTHER]))
        self.assertFalse((self.cwd / "result.json").exists())
        local = mock.Mock()
        self.assertEqual(self.attempt(self.OTHER, '{"k": 1}', paid=local)[0], 0)
        res = json.loads((self.cwd / "result.json").read_text())
        self.assertEqual((res["ok"], res["result"], res["model"]), (True, {"k": 1}, "m2"))

    def test_the_paid_step_runs_once_every_served_model_failed_and_names_them(self):
        self.attempt("http://db:8000", '{"other": 1}')                           # readable, a required key is missing
        paid = mock.Mock()
        self.assertEqual(self.attempt(self.OTHER, "no json", paid=paid)[0], 0)
        self.assertEqual(paid.call_count, 1)
        self.assertEqual((paid.call_args[0][1]["ok"], paid.call_args[0][1]["result"]), (True, {"other": 1}))
        self.assertIn("paid step after m1 (unusable)", self.out)

    def test_a_lane_that_does_not_answer_is_not_an_attempt_of_its_model(self):
        self.ps = [("m1", 8192)]                                                 # the same model on the other Mac
        self.assertEqual(self.attempt("http://db:8000", OSError()), (75, [self.OTHER]))
        paid = mock.Mock()
        self.attempt(self.OTHER, "no json", paid=paid)
        self.assertEqual(paid.call_count, 1)

    def test_a_bad_answer_is_not_asked_of_the_same_model_elsewhere(self):
        self.ps = [("m1", 8192)]
        paid = mock.Mock()
        self.attempt("http://db:8000", "no json", paid=paid)
        self.assertEqual(paid.call_count, 1)

    def test_an_app_does_not_wait_for_a_busy_mac_for_long(self):
        self.attempt("http://db:8000", "no json")
        os.utime(self.cwd / "tried.json", (1, 1))
        self.assertEqual(q._candidate_lanes(self.job, self.w), ["http://db:8000", self.OTHER])
        paid = mock.Mock()
        self.attempt("http://db:8000", AssertionError("asked twice"), paid=paid)
        self.assertEqual((paid.call_count, self.calls), (1, 0))

    def test_in_shadow_the_paid_step_runs_as_before(self):
        paid = mock.Mock()
        with SHADOW:
            self.assertEqual(self.attempt("http://db:8000", "no json", paid=paid), (0, ["http://db:8000", self.OTHER]))
        self.assertEqual(paid.call_count, 1)

    def test_the_launch_loop_and_the_reap_use_it(self):
        src = (HERE / "ollama-queue.py").read_text()
        self.assertIn("cmd += _prompt_hold_paid(job, w, cmd)", src)
        self.assertIn("elif ret == PROMPT_NEXT_MODEL_EXIT and _is_prompt_job(job):", src)
        self.assertEqual(q.PROMPT_NEXT_MODEL_EXIT, runner.NEXT_MODEL_EXIT)


if __name__ == "__main__":
    unittest.main()
