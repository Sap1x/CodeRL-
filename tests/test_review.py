import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

from coderl.engine import Change, review
from coderl.intelligence import fit, load_policy, advise
from coderl.replay import functions, parse_contracts, run
from coderl.sources import EXAMPLES, example, export, git, git_changes, snapshot
from coderl.triage import triage


BASE = "def shipping(total):\n    return 0 if total >= 500 else 45\n"
HEAD = BASE.replace(">=",">")
SAMPLE = Change("shop.py", BASE, HEAD)
CONTRACT = {"file":"shop.py","function":"shipping","args":{"total":500},"expected":0}


class Engine(unittest.TestCase):
    def test_reference_is_not_a_contract(self):
        r = review([SAMPLE])
        self.assertEqual(r["status"],"review")
        self.assertEqual(r["failed"],1)
        self.assertEqual(r["counts"]["difference"],1)
        self.assertEqual(r["counts"]["contract"],0)
        self.assertTrue(r["files"][0]["candidate"])

    def test_contract(self):
        r = review([SAMPLE],[CONTRACT])
        self.assertEqual(r["status"],"attention")
        self.assertEqual(r["counts"]["contract"],1)
        self.assertEqual(r["files"][0]["cases"][0]["candidate"],{"value":0})

    def test_base_did_not_pass(self):
        r = review([SAMPLE],[dict(CONTRACT,expected=3)])
        self.assertTrue(r["files"][0]["limitations"])
        self.assertEqual(r["counts"]["contract"],0)

    def test_unsupported_stays_unknown(self):
        r = review([Change("shop.py", BASE, "def shipping(total):\n    return shipping_remote(total)\n")])
        self.assertEqual(r["skipped"],r["total"])
        self.assertEqual(r["status"],"limited")
        self.assertFalse(r["files"][0]["candidate"])

    def test_no_import_or_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)/"marker"
            altered = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"+HEAD
            self.assertEqual(review([Change("shop.py", BASE, altered)])["failed"],1)
            self.assertFalse(marker.exists())

    def test_syntax(self):
        r = review([Change("shop.py",BASE,"def x(:\n")])
        self.assertEqual(r["counts"]["syntax"],1)
        self.assertEqual(r["status"],"attention")

    def test_adjacent_insertions_survive_a_boundary_repair(self):
        for n in range(1,51):
            old = BASE.replace("500",str(n*13))
            for op in (">", ">="):
                new = old.replace(">=",op)+"\n# keep this note\n"
                r = review([Change("price.py",old,new)])
                self.assertEqual(bool(r["failed"]), op==">")
                self.assertFalse(r["counts"]["contract"])
                self.assertEqual(r["files"][0]["candidate"],op==">")
                if op==">":
                    self.assertIn(" # keep this note",r["files"][0]["patch"])

    def test_ambiguous_hunk_is_not_patched(self):
        from coderl.engine import find_edits
        self.assertEqual(find_edits("x = 1\nx = 2\n","x = 3\n"),[])

    def test_arithmetic(self):
        old = "def total(price, quantity):\n    return price * quantity\n"
        r = review([Change("totals.py",old,old.replace("*","+"))])
        self.assertIn("return price * quantity",r["files"][0]["patch"])

    def test_remove_irrelevant_edits_from_patch(self):
        other = "\n# revision = 5\n"
        r = review([Change("shop.py",BASE+other,HEAD+other.replace("5","6"))])
        self.assertNotIn("+# revision",r["files"][0]["patch"])
        self.assertIn(" # revision = 6",r["files"][0]["patch"])

    def test_no_hasty_partial_repair(self):
        changes,contracts = example()
        change = changes[0]
        head = change.head.replace("return order['total'] * 0.5","return 45")
        r = review([Change(change.path,change.base,head)],contracts)
        self.assertGreater(r["failed"],2)
        self.assertFalse(r["files"][0]["patch"])

    def test_skipped_and_failing_cases_prevent_patch(self):
        old = BASE+"\ndef extra(x):\n    return x\n"
        new = HEAD+"\ndef extra(x):\n    return external(x)\n"
        r = review([Change("shop.py",old,new)])
        self.assertGreater(r["skipped"],0)
        self.assertFalse(r["files"][0]["patch"])

    def test_validate_inputs(self):
        for name in ["../hello.py","a/../b.py","/bad.py","file.sh","a\nb.py","--path.py"]:
            with self.subTest(name=name),self.assertRaises(ValueError):
                Change(name,BASE,HEAD)
        with self.assertRaises(ValueError):
            Change("a.py","x"*100000,"")
        for data in ["{}",'[1]',json.dumps([dict(CONTRACT,expected=float("nan"))]),json.dumps([CONTRACT]*65)]:
            with self.assertRaises(ValueError):
                parse_contracts(data)

    def test_bounded_math(self):
        f = functions("def times(x):\n    return x * x")["times"]
        self.assertIn("skip",run(f,{"args":{"x":10**12}}))

    def test_model_scope_and_ignored_expectations(self):
        def serve(request):
            data = json.loads(request.content)
            self.assertIn("prepaid shipping",data["messages"][1]["content"])
            self.assertNotIn("private reviewer note",data["messages"][1]["content"])
            answer = {"probes":[{"function":"shipping","args":{"total":501},"expected":400}],
                      "notes":[{"line":2,"note":"Check the free shipping threshold."},
                               {"line":55,"note":"Nonexistent line."}]}
            return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps(answer)}}]})
        model = httpx.Client(transport=httpx.MockTransport(serve))
        def provider(c,m,ctx):
            return advise(c,m,ctx,client=model)
        memory=[dict(path="shop.py",rule="Boundary comparison",decision="accepted",note="private reviewer note")]
        with patch.dict(os.environ, CODERL_MODEL_URL="https://model.invalid/api",CODERL_MODEL="test"):
            r = review([SAMPLE],advisor=provider,memory=memory,context="prepaid shipping")
        self.assertEqual(r["counts"]["advisory"],1)
        self.assertEqual(r["files"][0]["cases"][0]["expected"],0)

    def test_model_failure_degrades(self):
        def error(*args):
            raise RuntimeError
        r = review([SAMPLE],[CONTRACT],advisor=error)
        self.assertEqual(r["failed"],1)
        self.assertTrue(r["limitations"])

    def test_triage_does_not_echo_logs(self):
        result = triage("AssertionError secret 125\nAssertionError secret 201\nModuleNotFoundError\n")
        self.assertNotIn("secret",str(result))
        self.assertEqual(result[0]["occurrences"],2)
        self.assertEqual(len(result),2)

    def test_training_reproducible_and_scoped(self):
        rows=[(str(i),{"rule":"Boundary comparison","kind":k}, k=="contract")
              for i in range(8) for k in ("contract","inspect")]
        self.assertEqual(fit(rows),fit(rows))
        with self.assertRaises(ValueError):
            fit(rows[:4])
        with tempfile.TemporaryDirectory() as d:
            model=Path(d)/"policy.json"
            model.write_text(json.dumps(dict(fit(rows),repo="one")))
            with patch.dict(os.environ,CODERL_POLICY=str(model)):
                self.assertIsNone(load_policy("other"))
                self.assertGreater(load_policy("one")(rows[0][1]),load_policy("one")(rows[1][1]))


class Integration(unittest.TestCase):
    def test_real_python_generated_tests_and_patch(self):
        r = review(*example())
        self.assertEqual((r["passed"],r["failed"],r["counts"]["contract"]),(4,2,2))
        with tempfile.TemporaryDirectory() as d:
            export(r,d)
            with self.assertRaises(ValueError):
                export(r,d)
            for version, expected in (("base",0),("head",1),("candidate",0)):
                if version=="candidate":
                    git(d,"apply","--no-index","--check","candidate.patch")
                    git(d,"apply","--no-index","candidate.patch")
                else:
                    shutil.copy(EXAMPLES/version/"orders.py",d)
                p=subprocess.run([sys.executable,"-B","test_coderl_00.py"],cwd=d,
                                 capture_output=True,text=True,timeout=10)
                self.assertIn("Ran 6 tests",p.stderr)
                self.assertEqual(p.returncode,expected)
                if version=="head":
                    self.assertIn("failures=1, errors=1",p.stderr)

    def test_git_uses_merge_base_and_original_contract(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as target:
            root=Path(folder)
            git(root,"init","-b","main")
            git(root,"config","user.name","Reviewer")
            git(root,"config","user.email","test@example.invalid")
            (root/"shop.py").write_text(BASE)
            (root/".coderl.json").write_text(json.dumps([CONTRACT]))
            git(root,"add",".")
            git(root,"commit","-m","base")
            git(root,"switch","-c","proposal")
            (root/"shop.py").write_text(HEAD)
            (root/".coderl.json").write_text("[]")
            git(root,"commit","-am","change")
            git(root,"switch","main")
            (root/"shop.py").write_text(BASE.replace("45","60"))
            git(root,"commit","-am","elsewhere")
            changes,contracts,notes,base,head=git_changes(root,"main","proposal")
            self.assertEqual(changes,[SAMPLE])
            self.assertEqual(contracts,[CONTRACT])
            snapshot(root,head,Path(target))
            self.assertEqual((Path(target)/"shop.py").read_text(),HEAD)
            p=subprocess.run([sys.executable,"-m","coderl","review","--base","main","--head","proposal",
                              "--repo",folder,"--fail-on","contract","--json"],capture_output=True,text=True)
            self.assertEqual(p.returncode,1,p.stderr)
            self.assertEqual(json.loads(p.stdout)["failed"],1)
            action_env = dict(os.environ, REVIEW_BASE=git(root,"rev-parse","main").decode().strip(),
                              REVIEW_HEAD=head,REVIEW_ENFORCE="true",RUNNER_TEMP=target,
                              GITHUB_WORKSPACE=folder,GITHUB_STEP_SUMMARY=target+"/summary",
                              GITHUB_OUTPUT=target+"/output")
            action = subprocess.run([sys.executable,"-I","scripts/action_review.py"],env=action_env,
                                    capture_output=True,text=True)
            self.assertEqual(action.returncode,1,action.stderr)
            self.assertIn("status=attention",(Path(target)/"output").read_text())
            self.assertIn("Boundary comparison",(Path(target)/"summary").read_text())
            self.assertIn("::warning file=shop.py",action.stdout)
