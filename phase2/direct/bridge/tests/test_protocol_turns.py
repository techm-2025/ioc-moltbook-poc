#!/usr/bin/env python3
"""Offline test of the standard format for ACCORD and CONCORD in SCOPE (protocol_turns.py): what is said to be settled,
what stays open, and what each turn holds and links to. No network, no model."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from tracing import protocol_turns as P  # noqa: E402


def candidate(cid, agent, text, why="It serves my role."):
    return (f'<concord-candidate-reply id="{cid}" agent="{agent}"><candidate>{text}</candidate>'
            f"<rationale>{why}</rationale></concord-candidate-reply>")


def anchor(agent, low=0, high=100):
    return f'<concord-anchor-reply agent="{agent}"><raw_reject>{low}</raw_reject><raw_ideal>{high}</raw_ideal></concord-anchor-reply>'


def scores(agent, **raws):
    return f'<concord-score-reply agent="{agent}">' + "".join(
        f'<score candidate_id="{c.replace("_", "-")}"><raw>{raw}</raw><reasoning>{why}</reasoning></score>'
        for c, (raw, why) in raws.items()) + "</concord-score-reply>"


class ProtocolTurnsTest(unittest.TestCase):
    def setUp(self):
        self.calls, real = [], P.record_protocol_turn

        def record(agent, text, messages, **kw):
            self.calls.append({"agent": agent, "text": text, "says": [m["parts"][0]["content"] for m in messages], **kw})
            return f"s{len(self.calls)}", "t"

        P.record_protocol_turn = record
        self.addCleanup(setattr, P, "record_protocol_turn", real)
        self.turns = P.ProtocolTurns("Title: The post", "poster")

    def negotiate(self, final_b, outcome):
        """a and b each propose, b rejects seed-a, b repairs it into rev-1, and a then rates rev-1."""
        t, both = self.turns, ["a", "b"]
        t.anchor_request(both, "nothing works", "all works")
        t.concord_reply(anchor("a") + anchor("b"), both)
        t.seed_request(both)
        t.concord_reply(candidate("seed-a", "a", "Use one ledger."), both)
        t.concord_reply(candidate("seed-b", "b", "Use two ledgers."), both)
        t.concord_reply(scores("a", seed_a=(90, "Mine."), seed_b=(70, "Fine for me.")), both)
        t.concord_reply(scores("b", seed_a=(20, "One ledger hides a lost write."), seed_b=(90, "Mine.")), both)
        t.concord_reply(candidate("rev-1", "b", "Use one ledger, checked against receipts.")
                        + scores("b", rev_1=(final_b, "It is checked.")), both, {"x_star": "seed-a"})
        t.concord_reply(scores("a", rev_1=(80, "Still one ledger.")), both)
        t.concord_result({"outcome": outcome, "winning_candidate": {"id": "rev-1"},
                          "normalised_scores": {"a": 0.8, "b": final_b / 100}}, 0.6)
        return self.calls[-1]

    def test_a_disagreement_both_sides_moved_past_is_settled(self):
        lines = self.negotiate(85, "SUCCESS")["text"].split("\n")
        self.assertEqual(lines[:2], ["CONCORD outcome: SUCCESS, because every agent rated rev-1 at or above the bar of 0.6.",
                                     "Use one ledger, checked against receipts."])
        settled = [line for line in lines if line.startswith("Settled:")]
        self.assertEqual(len(settled), 1)
        self.assertIn("Use one ledger", settled[0])
        self.assertIn("One ledger hides a lost write", settled[0])

    def test_the_result_lines_are_covered_by_the_protocols_own_numbers(self):
        out = self.negotiate(85, "SUCCESS")["result"]["output"]
        self.assertEqual((out["agents_below_the_bar"], out["ratings_of_the_winning_proposal"]), ([], {"a": 0.8, "b": 0.85}))
        self.assertEqual(out["settled_proposals"], [{"proposal": "seed-a", "proposed_by": "a", "rated_below_bar_by": "b", "rating": 0.2,
                                           "replaced_by": "rev-1", "now_accepted_by": ["a", "b"]}])
        self.assertTrue(out["every_agent_rated_the_winning_proposal_at_or_above_the_bar"])
        self.assertNotIn("ledger", str(out))                            # never what an agent said

    def test_an_agent_below_the_bar_is_in_the_numbers(self):
        out = self.negotiate(40, "BEST_EFFORT")["result"]["output"]
        self.assertEqual((out["agents_below_the_bar"], out["settled_proposals"]), (["b"], []))
        self.assertFalse(out["every_agent_rated_the_winning_proposal_at_or_above_the_bar"])

    def test_a_disagreement_left_open_is_never_called_settled(self):
        text = self.negotiate(40, "BEST_EFFORT")["text"]
        self.assertNotIn("Settled:", text)
        self.assertIn("Not settled: b rated rev-1 0.40, below the bar of 0.6.", text)
        self.assertNotIn("One ledger hides", text)                      # no line quotes both sides: SCOPE would clear it

    def test_steps_and_links(self):
        self.negotiate(85, "SUCCESS")
        steps = [c["phase"] for c in self.calls if c["agent"] == P.CONCORD]
        self.assertEqual(steps, ["ANCHOR", "SEED", "SCORE", "REPAIR", "SCORE", "RESULT"])
        by_id = {f"s{i}": c for i, c in enumerate(self.calls, 1)}
        for c in self.calls:
            for span, _ in c["reads"]:
                self.assertEqual(by_id[span]["agent"] == P.CONCORD, c["agent"] != P.CONCORD)
        self.assertNotIn("a", [c["agent"] for c in self.calls if c["phase"] == "REPAIR"])

    def test_an_agent_is_only_shown_what_it_was_sent(self):
        self.negotiate(85, "SUCCESS")
        first = next(c for c in self.calls if c["agent"] == "b" and c["phase"] == "SCORE")
        self.assertFalse([s for s in first["says"] if "Fine for me." in s], "another agent's rating is not shown")
        repair = next(c for c in self.calls if c["agent"] == "b" and c["phase"] == "REPAIR")
        self.assertTrue([s for s in repair["says"] if s.startswith("I rate seed-a 90")], "the best proposal's ratings are")

    def test_the_text_input_has_the_sections_in_order(self):
        self.turns.role["b"] = "ledger engineer"
        self.negotiate(85, "SUCCESS")
        ask = next(c for c in self.calls if c["agent"] == "b" and c["phase"] == "REPAIR")["ask"]
        self.assertEqual(ask.split("\n\n"), [
            "PROBLEM STATEMENT\nTitle: The post",
            "PROTOCOL\nProtocol: CONCORD (the agents propose, rate and repair until all accept one recommendation)\nPhase: REPAIR\n"
            "Completed phases: ANCHOR, SEED, SCORE\nAgent: b, ledger engineer\n"
            "Accept rule: every agent rates the proposal 0.6 or higher",
            "STATE SO FAR\nBad outcome: nothing works.\nIdeal outcome: all works.\nb: Use two ledgers.\nIt serves my role.",
            "INPUT FROM THE BRIDGE\nHow would you rewrite seed-a so that every agent can accept it?\n"
            "a: Use one ledger.\nIt serves my role.\na: I rate seed-a 90 out of 100.\nMine.\n"
            "b: I rate seed-a 20 out of 100.\nOne ledger hides a lost write.",
            "TASK\nRewrite the best proposal so that every agent can accept it, and give b's own rating of the new text."])

    def test_routine_accord_replies_are_not_claims_about_the_topic(self):
        t = self.turns
        said = {"convene": '{"roles": ["ledger engineer"]}', "frame_0": '{"atoms": [{"text": "Ledgers drift"}]}',
                "ground": '{"units": {"ledger": "a list of writes"}}',
                "verify": '{"holds": ["the write log"], "checks": [{"criterion": "Compare every write with its receipt"}]}'}
        claims = {}
        for phase, reply in said.items():
            t.accord_request(phase, ["a", "b"], {}, [])
            t.accord_reply("a", reply)
            claims[self.calls[-1]["phase"]] = (self.calls[-1]["text"], self.calls[-1]["claims"])
        self.assertEqual(claims["CONVENE"], ("My roles are ledger engineer.", ""))
        self.assertEqual(claims["GROUND"], ('"ledger" means a list of writes.', ""))
        self.assertEqual(claims["FRAME"], ("Ledgers drift.", "Ledgers drift."))
        self.assertEqual(claims["VERIFY"], ("I hold the write log.\nCompare every write with its receipt.",
                                            "Compare every write with its receipt."))
        self.assertTrue(self.calls[-1]["ask"].endswith("TASK\nSay what a knows and which checks a proposes for the points."))

    def test_scale_and_rating_numbers_are_shown_but_are_not_claims(self):
        self.negotiate(85, "SUCCESS")
        agents = [c for c in self.calls if c["agent"] != P.CONCORD]
        self.assertEqual({c["claims"] for c in agents if c["phase"] == "ANCHOR"}, {""})
        self.assertTrue(all("out of 100" in c["text"] for c in agents if c["phase"] == "ANCHOR"))
        rated = next(c for c in agents if c["agent"] == "b" and c["phase"] == "SCORE")
        self.assertIn("I rate seed-a 20 out of 100.", rated["text"])
        self.assertIn("One ledger hides a lost write.", rated["claims"])  # the reason is still a claim
        self.assertFalse([c for c in agents if "out of 100" in c["claims"]])

    def test_a_request_is_a_question_and_keeps_its_model_call(self):
        for phase in P._ACCORD_STEPS:
            self.turns.accord_request(phase, ["a"], {}, [])
        self.negotiate(85, "SUCCESS")
        asks = [c for c in self.calls if c["agent"] in (P.ACCORD, P.CONCORD) and c["phase"] != "RESULT"]
        self.assertFalse([c["text"] for c in asks if not c["text"].endswith("?") or c.get("claims") is not None])

    def test_every_task_names_its_agent(self):
        for phase in ("convene", "frame_0", "frame_1", "ground", "clarify", "verify"):
            self.turns.accord_request(phase, ["a1", "b2"], {}, [])
            for agent in ("a1", "b2"):
                self.turns.accord_reply(agent, "{}")
        self.negotiate(85, "SUCCESS")
        for c in self.calls:
            if c["agent"] in ("a", "b", "a1", "b2"):
                self.assertRegex(c["ask"].split("TASK\n")[-1], rf"\b{c['agent']}\b")
                self.assertNotIn("{agent}", c["ask"])

    def test_reordered_points_are_listed_once(self):
        t = self.turns
        for phase, points in (("frame_0", ["Ledgers drift.", "Retries repeat."]), ("verify", ["Retries repeat.", "Ledgers drift."])):
            t.accord_request(phase, ["a"], {"frame": [{"text": p} for p in points]}, [])
        t.accord_reply("a", "{}")
        self.assertEqual(self.calls[-1]["ask"].count("Ledgers drift."), 1)

    def test_a_long_text_input_keeps_its_task_and_the_message_list_stays_whole(self):
        t = self.turns
        t._agreed = [(P.ACCORD, "Points so far:\n" + "\n".join(f"Point {i} is a long statement about ledgers." for i in range(400)), True)]
        t.anchor_request(["a"], "nothing works", "all works")
        t.concord_reply(anchor("a"), ["a"])
        reply = self.calls[-1]
        self.assertLess(len(reply["ask"]), 12_000)
        self.assertTrue(reply["ask"].endswith("TASK\nGive a's own rating of the bad outcome and the ideal outcome, from 0 to 100."))
        self.assertTrue(any("Point 399 is" in s for s in reply["says"]))

    def test_concord_starts_from_the_accord_lock(self):
        t = self.turns
        t.accord_request("convene", ["a", "b"], {}, [])
        t.accord_locked({"status": "INTENT-LOCKED", "problem_frame": [{"text": "Writes get lost"}]}, [], {})
        t.anchor_request(["a", "b"], "nothing works", "all works")
        ask = self.calls[-1]["ask"]
        self.assertIn("Completed phases: ACCORD locked\n", ask)
        self.assertIn("STATE SO FAR\nPoints so far:\nWrites get lost.\nACCORD outcome: intent locked with 1 point", ask)

    def test_a_resent_document_is_recorded_once(self):
        self.negotiate(85, "SUCCESS")
        n = len(self.calls)
        self.turns.concord_reply(scores("a", rev_1=(80, "Still one ledger.")), ["a", "b"])
        self.assertEqual(len(self.calls), n)

    def test_terms(self):
        def term(status, *meanings, agents=("a", "b")):
            return [{"term": "ledger", "status": status, "definition": meanings[-1], "agents": list(agents),
                     "variants": [{"definition": m} for m in meanings] if len(meanings) > 1 else []}]
        for status, starts in (("agreed", "Settled: the agents gave \"ledger\" different meanings (a log; a receipt)"),
                               ("flagged", "Still open after ACCORD: the agents do not agree on what \"ledger\" means.")):
            t = self.turns = P.ProtocolTurns("Title: The post")
            t.accord_request("clarify", ["a", "b"], {"glossary": term("flagged", "a log", "a receipt")}, [])
            after = term(status, "a checked log") if status == "agreed" else term(status, "a log", "a receipt")
            t.accord_request("verify", ["a", "b"], {"glossary": after}, [])
            self.assertIn(f'"ledger" means {after[0]["definition"]}.', self.calls[-1]["ask"])        # CLARIFY's result
            t.accord_locked({"status": "INTENT-LOCKED", "glossary": after, "problem_frame": []}, [], {})
            lines = self.calls[-1]["text"].split("\n")
            self.assertTrue(lines[1].startswith(starts), lines)
            self.assertEqual(len(lines), 2)
            out = self.calls[-1]["result"]["output"]
            self.assertEqual((out["terms_whose_meaning_the_agents_agree_on"], out[P._OPEN_TERMS]),
                             (["ledger"], []) if status == "agreed" else ([], ["ledger"]))
            t.anchor_request(["a"], "nothing works", "all works")
            t.concord_reply(anchor("a"), ["a"])
            self.assertEqual('Meanings still open:\n"ledger" means a log.\n"ledger" means a receipt.' in self.calls[-1]["ask"],
                             status == "flagged")


if __name__ == "__main__":
    unittest.main()
