import json
import unittest

from tests.support import Rig


ASK = {"issue_no": "I1", "reduction_no": "R1-cut", "units": 2}
KEY = {"issue_no": ASK["issue_no"], "reduction_no": ASK["reduction_no"]}


class ReductionWalkthrough(unittest.TestCase):
    def prepare(self):
        rig = Rig(self)
        rig.data["issue"]["total"] = 3
        _, issue = rig.prepare(allocation={"A": 2, "B": 1})
        return rig, issue

    def finish(self, rig, *receipts):
        rig.end()
        rig.collect(*receipts)
        document = rig.seal()
        self.assertEqual(document["status"], "sealed")
        rig.reopen()
        self.assertEqual(rig.ctl("/close", close_no="K1"), document)
        return document

    def test_baseline(self):
        rig, issue = self.prepare()
        first = rig.listen("A", "A1")
        self.assertEqual(rig.balances(), {"A": 1, "B": 1})
        document = self.finish(rig, first)
        totals = document["totals"]
        self.assertEqual((totals["total"], totals["used"], totals["remaining"]), (3, 1, 2))
        self.assertEqual(totals["stations"]["A"]["receipts"], [first])
        self.assertEqual(rig.ctl("/issue", issue_no="I1"), issue)
        print(json.dumps(totals, ensure_ascii=False, sort_keys=True))

    def test_applied(self):
        rig, issue = self.prepare()
        first = rig.listen("A", "A1")
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["status"], "applied")
        self.assertEqual(answer["deductions"], {"A": 1, "B": 1})
        self.assertEqual(rig.ctl("/reduction/get", **KEY), answer)
        rig.disconnect_console()
        for station in ("A", "B"):
            result = rig.terminal(station, "/reduction/local", **KEY)
            self.assertEqual((result["status"], result["deducted"]), ("applied", 1))
            rig.listen(station, "extra", expected=409)
        self.assertEqual(rig.listen("A", "A1"), first)
        self.assertEqual(rig.balances(), {"A": 0, "B": 0})
        rig.reopen()
        self.assertEqual(rig.ctl("/reduction", **ASK), answer)
        rig.ctl("/reduction", 409, **{**ASK, "units": 1})
        rig.ctl("/reduction/get", 404, **{**KEY, "reduction_no": "missing"})
        document = self.finish(rig, first)
        totals = document["totals"]
        self.assertEqual((totals["total"], totals["used"], totals["remaining"]), (1, 1, 0))
        self.assertEqual(totals["stations"]["A"]["receipts"], [first])
        self.assertEqual(totals["stations"]["B"]["receipts"], [])
        self.assertEqual({s: row["remaining"] for s, row in totals["stations"].items()}, {"A": 0, "B": 0})
        self.assertEqual(document["transfers"], [])
        self.assertEqual(document["reduction"], answer)
        self.assertEqual(rig.ctl("/issue", issue_no="I1"), issue)
        print(json.dumps(document, ensure_ascii=False, sort_keys=True))

    def test_insufficient(self):
        rig, _ = self.prepare()
        a1 = rig.listen("A", "A1")
        b1 = rig.listen("B", "B1")
        answer = rig.ctl("/reduction", 409, **ASK)
        self.assertEqual(answer["status"], "insufficient")
        self.assertEqual(answer["deductions"], {"A": 0, "B": 0})
        self.assertEqual(rig.balances(), {"A": 1, "B": 0})
        rig.reopen()
        self.assertEqual(rig.ctl("/reduction", 409, **ASK), answer)
        self.assertEqual(rig.ctl("/reduction/get", **KEY), answer)
        for station in ("A", "B"):
            result = rig.terminal(station, "/reduction/local", **KEY)
            self.assertEqual((result["status"], result["deducted"]), ("released", 0))
        a2 = rig.listen("A", "A2")
        document = self.finish(rig, a1, a2, b1)
        totals = document["totals"]
        self.assertEqual((totals["total"], totals["used"], totals["remaining"]), (3, 3, 0))
        self.assertEqual(document["reduction"], answer)
        print(json.dumps(document, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
