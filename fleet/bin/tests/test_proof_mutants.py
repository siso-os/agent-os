"""Check the inputs to Bedrock's prove-core.sh on platforms without the prover."""
from pathlib import Path
import unittest


class ProofMutants(unittest.TestCase):
    def test_every_mutation_changes_one_unambiguous_site(self):
        proofs = Path(__file__).resolve().parents[2] / "proofs"
        for core in ("claims-core", "merge-core"):
            source = (proofs / core / "src/main.rt").read_text()
            rows = (proofs / core / "mistakes.txt").read_text().splitlines()
            self.assertTrue(rows, core)
            seen = set()
            for line in rows:
                name, before, after = line.replace(r"\n", "\n").split("~")
                with self.subTest(core=core, mutation=name):
                    self.assertTrue(name)
                    self.assertNotIn(name, seen)
                    seen.add(name)
                    self.assertEqual(source.count(before), 1)
                    self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()
