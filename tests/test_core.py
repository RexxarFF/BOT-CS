import tempfile
import unittest
from pathlib import Path

from core import Store, split_teams, update_party


class CoreTests(unittest.TestCase):
    def party(self):
        return {"host": 10, "slots": 2, "players": [10], "later": [], "closed": False}

    def test_capacity_and_moving_between_lists(self):
        party = update_party(self.party(), 20, "join")
        with self.assertRaises(ValueError):
            update_party(party, 30, "join")
        self.assertEqual(party["players"], [10, 20])
        party = update_party(party, 20, "later")
        self.assertEqual(party["players"], [10])
        self.assertEqual(party["later"], [20])
        party = update_party(party, 20, "join")
        party = update_party(party, 20, "join")
        self.assertEqual(party["players"], [10, 20])
        self.assertEqual(party["later"], [])

    def test_close_requires_host_and_is_final(self):
        with self.assertRaises(ValueError):
            update_party(self.party(), 20, "close")
        party = update_party(self.party(), 10, "close")
        with self.assertRaises(ValueError):
            update_party(party, 20, "join")

    def test_balanced_teams_and_no_loss_or_duplicates(self):
        a, b = split_teams([1, 2, 3, 4, 5, 5])
        self.assertEqual(set(a + b), {1, 2, 3, 4, 5})
        self.assertEqual(len(a + b), 5)
        self.assertLessEqual(abs(len(a) - len(b)), 1)

    def test_state_survives_reopen_and_uses_bound_parameters(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "state.sqlite3")
            store = Store(path)
            store.set("party:1", self.party())
            store.set("quote:'; DROP TABLE state;", ["safe"])
            store.close()
            reopened = Store(path)
            self.assertEqual(reopened.get("party:1"), self.party())
            self.assertEqual(reopened.scan("party:"), [("party:1", self.party())])
            reopened.close()


if __name__ == "__main__":
    unittest.main()
