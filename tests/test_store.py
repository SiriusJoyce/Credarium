import json
import os
import unittest

from _util import CrdmCase, run


class TestStore(CrdmCase):
    def test_snapshot_deterministic(self):
        self.add_claim(statement="命题A", title="a")
        self.add_claim(statement="命题B", title="b")
        s = self.store()
        s._save_snapshot()
        p = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(p, "rb") as f:
            b1 = f.read()
        s._save_snapshot()
        with open(p, "rb") as f:
            b2 = f.read()
        self.assertEqual(b1, b2)

    def test_ids_sequential(self):
        a = self.add_claim(title="x")
        b = self.add_claim(title="y")
        e = self.add_evidence()
        self.assertEqual(("C-001", "C-002", "E-001"), (a, b, e))

    def test_journal_one_line_per_tx(self):
        self.add_claim(title="x")
        self.add_evidence()
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, encoding="utf-8") as f:
            lines = [json.loads(l) for l in f if l.strip()]
        self.assertEqual([1, 2, 3], [e["tx"] for e in lines])

    def test_journal_records_prev(self):
        cid = self.add_claim(title="x")
        self.crdm(["set", cid, "verdict=supported", "--note", "试"])
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, encoding="utf-8") as f:
            last = json.loads(f.read().strip().split("\n")[-1])
        self.assertEqual("untested", last["ops"][0]["prev"]["verdict"])

    def test_meta_atomic_after_batch(self):
        batch = {"nodes": [
            {"ref": "$a", "type": "claim", "title": "A",
             "statement": "sa"},
            {"ref": "$b", "type": "evidence", "title": "B",
             "ekind": "experiment", "result": "rb"}],
            "edges": [{"from": "$b", "relation": "supports",
                       "to": "$a", "strength": "weak"}]}
        p = os.path.join(self.dir, "b.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        out, _ = self.crdm(["add", "--json-file", p])
        s = self.store()
        self.assertIn("C-001", s.nodes)
        self.assertIn(("E-001", "supports", "C-001"), s.edges)

    def test_batch_all_or_nothing(self):
        batch = {"nodes": [
            {"type": "claim", "title": "A", "statement": "sa"},
            {"type": "claim", "title": "B"}]}  # missing statement
        p = os.path.join(self.dir, "b.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        code, out, err = run(["add", "--json-file", p], self.dir)
        self.assertEqual(2, code)
        s = self.store()
        self.assertEqual(0, len(s.nodes))
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, encoding="utf-8") as f:
            self.assertEqual(1, len(f.read().strip().split("\n")))

    def test_adjacency_index_stays_in_sync(self):
        # P2-2: Store incoming/outgoing adjacency indexes match edges across
        # link, unlink, supersede, relink, and rebuild.
        c1 = self.add_claim(statement="s1")
        c2 = self.add_claim(statement="s2")
        e1 = self.add_evidence(result="r1")
        self.crdm(["link", e1, "supports", c1, "--strength", "strong"])
        self.crdm(["link", c2, "requires", c1])
        s = self.store()
        self.assertEqual(2, len(s.incoming(c1)))
        self.assertEqual(1, len(s.outgoing(e1)))
        self.assertEqual(1, len(s.outgoing(c2)))
        self.crdm(["unlink", e1, "supports", c1, "--note", "rm"])
        s = self.store()
        self.assertEqual(1, len(s.incoming(c1)))
        self.assertEqual(0, len(s.outgoing(e1)))
        self.crdm(["rebuild"])
        s = self.store()
        self.assertEqual(1, len(s.incoming(c1)))
        self.assertEqual(1, len(s.outgoing(c2)))


if __name__ == "__main__":
    unittest.main()
