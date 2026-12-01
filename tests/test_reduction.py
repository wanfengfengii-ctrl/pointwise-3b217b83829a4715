import unittest

from protocol import request_json
from tests.support import Rig

ASK = {"issue_no": "I1", "reduction_no": "R1-cut", "units": 2}
KEY = {"issue_no": "I1", "reduction_no": ASK["reduction_no"]}
SETTLE = "/reduction/settle"


def prepare_cut(rig, *, allocation=None, total=3, listen_a1=True):
    rig.data["issue"]["total"] = total
    allocation = allocation or {"A": 2, "B": 1}
    _, issue = rig.prepare(allocation=allocation)
    first = rig.listen("A", "A1") if listen_a1 else None
    return issue, first


class ReductionContractTests(unittest.TestCase):
    def test_invalid_parameters_return_400(self):
        rig = Rig(self)
        rig.prepare()
        for units in (True, False, 0, -1, -5, 1.0, 2.5, "2", None):
            with self.subTest(units=units):
                rig.ctl("/reduction", 400, issue_no="I1", reduction_no="R", units=units)
        rig.ctl("/reduction", 400, issue_no="I1", reduction_no="R", units=1, extra=1)
        rig.ctl("/reduction", 400, issue_no="I1", units=1)
        rig.ctl("/reduction", 400, issue_no="", reduction_no="R", units=1)
        rig.ctl("/reduction/get", 400, issue_no="I1")
        rig.terminal("A", "/reduction/local", 400)
        # No order was registered by the malformed attempts.
        rig.ctl("/reduction/get", 404, issue_no="I1", reduction_no="R")

    def test_unknown_issue_and_number_return_404(self):
        rig = Rig(self)
        rig.ctl("/reduction", 404, **ASK)
        rig.ctl("/reduction/get", 404, **KEY)
        prepare_cut(rig)
        rig.ctl("/reduction/get", 404, issue_no="I1", reduction_no="missing")
        rig.terminal("A", "/reduction/local", 404, issue_no="I1", reduction_no="missing")

    def test_same_number_changed_units_and_second_order_conflict_409(self):
        rig = Rig(self)
        prepare_cut(rig)
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["status"], "applied")
        rig.ctl("/reduction", 409, **{**ASK, "units": 1})
        rig.ctl("/reduction", 409, issue_no="I1", reduction_no="R2", units=1)
        rig.ctl("/reduction/get", **KEY)
        rig.ctl("/reduction", **ASK)

    def test_insufficient_order_also_occupies_the_single_slot(self):
        rig = Rig(self)
        prepare_cut(rig, listen_a1=False)
        rig.listen("A", "A1")
        rig.listen("B", "B1")
        answer = rig.ctl("/reduction", 409, **ASK)
        self.assertEqual(answer, {"issue_no": "I1", "reduction_no": "R1-cut", "units": 2,
                                  "status": "insufficient", "deductions": {"A": 0, "B": 0}})
        rig.ctl("/reduction", 409, issue_no="I1", reduction_no="R2", units=1)
        rig.ctl("/reduction", 409, **{**ASK, "units": 3})
        self.assertEqual(rig.ctl("/reduction/get", **KEY), answer)

    def test_pending_transfer_blocks_registration_without_occupying_number(self):
        rig = Rig(self)
        prepare_cut(rig, listen_a1=False)
        rig.links["B"].hold.add("/handoff/credit")
        move = rig.move(units=1)
        self.assertEqual(move["status"], "pending")
        blocked = rig.ctl("/reduction", 409, **ASK)
        self.assertEqual(blocked["error"], "transfers_pending")
        rig.ctl("/reduction/get", 404, **KEY)
        status, delivered = rig.links["B"].deliver()
        self.assertEqual((status, delivered["effect"]), (200, "credited"))
        self.assertEqual(rig.lookup("T1")["status"], "moved")
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["deductions"], {"A": 1, "B": 1})
        self.assertEqual(rig.balances(), {"A": 0, "B": 1})

    def test_unloaded_station_blocks_without_occupying_number(self):
        rig = Rig(self)
        rig.data["issue"]["total"] = 3
        rig.prepare(allocation={"A": 2, "B": 1}, load=False)
        rig.ctl("/load", issue_no="I1", station_id="A")
        blocked = rig.ctl("/reduction", 409, **ASK)
        self.assertEqual(blocked["error"], "station_not_loaded")
        rig.ctl("/reduction/get", 404, **KEY)
        rig.ctl("/load", issue_no="I1", station_id="B")
        rig.listen("A", "A1")
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["deductions"], {"A": 1, "B": 1})

    def test_registered_close_number_blocks_reduction(self):
        rig = Rig(self)
        prepare_cut(rig)
        pending_seal = rig.seal()
        self.assertEqual(pending_seal["status"], "pending")
        blocked = rig.ctl("/reduction", 409, **ASK)
        self.assertEqual(blocked["error"], "close_registered")
        rig.ctl("/reduction/get", 404, **KEY)

    def test_load_unverifiable_returns_202_and_leaves_order_unregistered(self):
        rig = Rig(self)
        prepare_cut(rig)
        rig.links["B"].block.add("/loaded")
        status, body = request_json(rig.console, "/reduction", ASK)
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "pending")
        self.assertEqual(body["pending_stations"], ["B"])
        self.assertEqual(body["confirmed_units"], {})
        rig.ctl("/reduction/get", 404, **KEY)
        rig.links["B"].block.remove("/loaded")
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["status"], "applied")
        self.assertEqual(answer["deductions"], {"A": 1, "B": 1})

    def test_pending_reduction_returns_202_then_resumes_and_blocks_move_and_seal(self):
        rig = Rig(self)
        rig.data["issue"]["total"] = 4
        _, issue = rig.prepare(allocation={"A": 3, "B": 1})
        moved = rig.move(units=1)
        self.assertEqual(moved["status"], "moved")
        self.assertEqual(rig.balances(), {"A": 2, "B": 2})

        rig.links["B"].block.add(SETTLE)
        pending = rig.ctl("/reduction", 202, issue_no="I1", reduction_no="R-cut", units=3)
        self.assertEqual(pending["confirmed_units"], {"A": 2})
        self.assertEqual(pending["pending_stations"], ["B"])
        got = rig.ctl("/reduction/get", 202, issue_no="I1", reduction_no="R-cut")
        self.assertEqual(got, pending)
        self.assertEqual(rig.terminal("A", "/reduction/local", issue_no="I1",
                                      reduction_no="R-cut")["status"], "pending")
        self.assertEqual(rig.terminal("B", "/reduction/local", 404,
                                      issue_no="I1", reduction_no="R-cut")["error"],
                         "reduction_not_found")
        # Old ordinary transfers remain queryable and replayable; new moves pause.
        self.assertEqual(rig.lookup("T1")["status"], "moved")
        self.assertEqual(rig.move(transfer_no="T1", units=1)["status"], "moved")
        blocked_move = rig.ctl("/move", 409, class_id="C1", transfer_no="T2",
                               source="A", target="B", units=1)
        self.assertEqual(blocked_move["error"], "reduction_pending")
        seal_pending = rig.seal()
        self.assertEqual((seal_pending["status"], seal_pending["reason"]),
                         ("pending", "reduction_pending"))
        # Closing the stations proceeds normally while the order is being verified.
        ends = rig.end()
        self.assertEqual({key: row["used"] for key, row in ends.items()}, {"A": 0, "B": 0})

        rig.links["B"].block.remove(SETTLE)
        answer = rig.ctl("/reduction", issue_no="I1", reduction_no="R-cut", units=3)
        self.assertEqual(answer, {"issue_no": "I1", "reduction_no": "R-cut", "units": 3,
                                  "status": "applied", "deductions": {"A": 2, "B": 1}})
        self.assertEqual(rig.ctl("/reduction/get", issue_no="I1",
                                 reduction_no="R-cut"), answer)
        for station, deducted in (("A", 2), ("B", 1)):
            local = rig.terminal(station, "/reduction/local", issue_no="I1",
                                 reduction_no="R-cut")
            self.assertEqual((local["status"], local["deducted"]), ("applied", deducted))
        self.assertEqual(rig.balances(), {"A": 0, "B": 1})

        document = self._finish_empty(rig)
        totals = document["totals"]
        self.assertEqual((totals["total"], totals["used"], totals["remaining"]), (1, 0, 1))
        self.assertEqual({s: row["remaining"] for s, row in totals["stations"].items()},
                         {"A": 0, "B": 1})
        self.assertEqual(document["reduction"], answer)
        self.assertEqual([item["transfer_no"] for item in document["transfers"]], ["T1"])
        self.assertEqual(rig.ctl("/issue", issue_no="I1"), issue)
        rig.reopen()
        self.assertEqual(rig.ctl("/close", close_no="K1"), document)

    def test_lost_reply_is_resumed_idempotently_without_double_debit(self):
        rig = Rig(self)
        prepare_cut(rig)
        rig.links["B"].drop_reply.add(SETTLE)
        pending = rig.ctl("/reduction", 202, **ASK)
        self.assertEqual(pending["pending_stations"], ["B"])
        self.assertEqual(rig.terminal("B", "/reduction/local", **KEY)["status"], "pending")
        # Both reserves reached their stations and debited the held shares.
        self.assertEqual(rig.balances(), {"A": 0, "B": 0})
        rig.links["B"].drop_reply.remove(SETTLE)
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["deductions"], {"A": 1, "B": 1})
        self.assertEqual(rig.balances(), {"A": 0, "B": 0})
        for station in ("A", "B"):
            self.assertEqual(rig.terminal(station, "/reduction/local", **KEY)["status"],
                             "applied")

    def test_restart_mid_pending_continues_the_order(self):
        rig = Rig(self)
        prepare_cut(rig)
        rig.links["B"].block.add(SETTLE)
        rig.ctl("/reduction", 202, **ASK)
        rig.reopen()
        answer = rig.ctl("/reduction", **ASK)
        self.assertEqual(answer["status"], "applied")
        self.assertEqual(answer["deductions"], {"A": 1, "B": 1})
        self.assertEqual(rig.balances(), {"A": 0, "B": 0})
        for station in ("A", "B"):
            local = rig.terminal(station, "/reduction/local", **KEY)
            self.assertEqual((local["status"], local["deducted"]), ("applied", 1))
        self.assertEqual(rig.listen("A", "A1"), rig.terminal("A", "/receipt",
                                                             class_id="C1", request_no="A1"))

    def test_uneven_split_zero_share_station_keeps_its_remaining_copies(self):
        rig = Rig(self)
        rig.prepare()  # sample issue: total 5, A 5, B 0
        answer = rig.ctl("/reduction", **{"issue_no": "I1", "reduction_no": "R-big", "units": 2})
        self.assertEqual(answer["deductions"], {"A": 2, "B": 0})
        self.assertEqual(rig.terminal("A", "/reduction/local", issue_no="I1",
                                      reduction_no="R-big")["deducted"], 2)
        b_local = rig.terminal("B", "/reduction/local", issue_no="I1", reduction_no="R-big")
        self.assertEqual((b_local["status"], b_local["deducted"]), ("applied", 0))
        self.assertEqual(rig.balances(), {"A": 3, "B": 0})
        a2 = rig.listen("A", "A2")
        rig.listen("B", "B1", expected=409)
        document = self._finish(rig, a2)
        totals = document["totals"]
        self.assertEqual((totals["total"], totals["used"], totals["remaining"]), (3, 1, 2))
        self.assertEqual(totals["stations"]["A"]["remaining"], 2)
        self.assertEqual(totals["stations"]["B"]["remaining"], 0)
        self.assertEqual(document["reduction"], answer)

    def test_insufficient_release_failure_resumes_and_late_delivery_is_blocked(self):
        rig = Rig(self)
        prepare_cut(rig, listen_a1=False)
        a1 = rig.listen("A", "A1")
        b1 = rig.listen("B", "B1")
        rig.links["B"].block.add(SETTLE)
        pending = rig.ctl("/reduction", 202, **ASK)
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["pending_stations"], ["B"])
        self.assertEqual(rig.terminal("A", "/reduction/local", **KEY)["status"], "released")
        self.assertEqual(rig.terminal("B", "/reduction/local", 404, **KEY)["error"],
                         "reduction_not_found")
        rig.links["B"].block.remove(SETTLE)
        answer = rig.ctl("/reduction", 409, **ASK)
        self.assertEqual(answer["status"], "insufficient")
        self.assertEqual(answer["deductions"], {"A": 0, "B": 0})
        self.assertEqual(rig.ctl("/reduction/get", **KEY), answer)
        self.assertEqual(rig.terminal("B", "/reduction/local", **KEY)["status"], "released")
        self.assertEqual(rig.balances(), {"A": 1, "B": 0})
        # A delayed duplicate of the voided order cannot reduce any station.
        late = request_json(rig.terminals["B"], SETTLE, {
            "station_id": "B", "class_id": "C1", "issue_no": "I1",
            "reduction_no": ASK["reduction_no"], "units": 2, "share": 0, "action": "reserve"})
        self.assertEqual((late[0], late[1]["effect"]), (200, "released"))
        self.assertEqual(rig.balances(), {"A": 1, "B": 0})
        a2 = rig.listen("A", "A2")
        document = self._finish(rig, a1, a2, b1)
        self.assertEqual(document["totals"]["total"], 3)
        self.assertEqual(document["totals"]["used"], 3)
        self.assertEqual(document["reduction"], answer)

    def test_class_without_reduction_keeps_original_close_format(self):
        rig = Rig(self)
        rig.prepare()  # sample issue: total 5, A 5, B 0
        first = rig.listen("A", "A1")
        document = self._finish(rig, first)
        self.assertNotIn("reduction", document)
        self.assertEqual(document["totals"]["total"], 5)
        self.assertEqual(set(document["totals"]["stations"]["A"]),
                         {"initial", "net_transfer", "used", "remaining", "receipts"})

    def test_wrong_station_identity_rejected_on_local_query(self):
        rig = Rig(self)
        prepare_cut(rig)
        rig.ctl("/reduction", **ASK)
        status, answer = request_json(rig.terminals["A"], "/reduction/local",
                                      {"station_id": "B", **KEY})
        self.assertEqual((status, answer["error"]), (409, "wrong_station"))

    def _finish(self, rig, *receipts):
        rig.end()
        rig.collect(*receipts)
        document = rig.seal()
        self.assertEqual(document["status"], "sealed", document)
        return document

    def _finish_empty(self, rig):
        return self._finish(rig)


if __name__ == "__main__":
    unittest.main(verbosity=2)
