"""Run from the repository root with python3 -m unittest discover -s test_cases."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chat_memory import history_page, index_turn, recall
from server import compact_storage, database, initialize


FIXTURES = Path(__file__).resolve().parent


class MemoryFixtures(unittest.TestCase):
    def test_legacy_topic_index_migrates_without_changing_weights_or_recall(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mentor.sqlite3"
            initialize(path)
            with database(path) as db:
                for number, question in enumerate(("Photosynthesis needs light", "Plants make food", "Geometry"), 1):
                    turn = {"student": question, "mentor": "Try an example."}
                    db.execute("INSERT INTO chat_turns(id, fingerprint, exchange) VALUES (?, ?, ?)",
                               (number, str(number), json.dumps(turn)))
                    index_turn(db, number, turn)
                questions = ["How do plants make food?"]
                expected = recall(db, questions, "", "")
                self.assertEqual(len(expected), 2)
                db.execute("""
                    CREATE TABLE legacy (
                        topic TEXT NOT NULL, turn_id INTEGER NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
                        weight INTEGER NOT NULL, PRIMARY KEY (topic, turn_id)
                    ) WITHOUT ROWID
                """)
                db.execute("""
                    INSERT INTO legacy SELECT term, turn_id, weight
                    FROM chat_topics JOIN chat_topic_terms ON topic_id = chat_topic_terms.id
                """)
                old_index = [tuple(row) for row in db.execute("SELECT * FROM legacy ORDER BY topic, turn_id")]
                db.execute("DROP TABLE chat_topics")
                db.execute("DROP TABLE chat_topic_terms")
                db.execute("ALTER TABLE legacy RENAME TO chat_topics")
            initialize(path)
            with database(path) as db:
                new_index = db.execute("""
                    SELECT term, turn_id, weight FROM chat_topics
                    JOIN chat_topic_terms ON topic_id = chat_topic_terms.id ORDER BY term, turn_id
                """)
                self.assertEqual(old_index, [tuple(row) for row in new_index])
                self.assertEqual(recall(db, questions, "", ""), expected)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_compaction_reclaims_pages_and_preserves_live_entries(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mentor.sqlite3"
            initialize(path)
            with database(path) as db:
                db.execute("INSERT INTO profile_entries(scope, field, value) VALUES ('student', 'grade', '9')")
                db.execute("INSERT INTO chat_turns(fingerprint, exchange) VALUES ('kept', '{}')")
                db.execute("INSERT INTO chat_turns(fingerprint, exchange) VALUES ('deleted', ?)",
                           (json.dumps({"student": "x" * 200000}),))
                db.execute("DELETE FROM chat_turns WHERE fingerprint = 'deleted'")
            with database(path) as db:
                report = compact_storage(db)
                self.assertGreater(report["reclaimed_bytes"], 0)
                self.assertEqual(report["after"]["reusable_bytes"], 0)
                self.assertEqual(db.execute("SELECT value FROM profile_entries").fetchone()[0], "9")
                self.assertEqual(db.execute("SELECT fingerprint FROM chat_turns").fetchone()[0], "kept")

    def test_history_pages_keep_older_turns_available_for_recall(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mentor.sqlite3"
            initialize(path)
            with database(path) as db:
                for number in range(31):
                    text = "Photosynthesis" if number == 0 else f"Geometry problem {number}"
                    project = "science" if number < 29 else "other"
                    outcome = "screened" if number == 28 else "answered"
                    turn = dict(student=text, mentor="Try an example.", projectId=project, outcome=outcome)
                    # Legacy turns can lack timestamps, and newer ones can share a timestamp.
                    date = None if number < 3 else "2026-12-04T18:00:00.000+00:00"
                    row = db.execute("INSERT INTO chat_turns(fingerprint, recorded_at, exchange) VALUES (?, ?, ?)",
                                     (str(number), date, json.dumps(turn)))
                    index_turn(db, row.lastrowid, turn)

                latest = history_page(db, "science")
                older = history_page(db, "science", latest["before"])
                self.assertEqual(len(latest["turns"]), 25)
                self.assertEqual([turn["student"] for turn in older["turns"]],
                                 ["Photosynthesis", "Geometry problem 1", "Geometry problem 2"])
                self.assertIsNone(older["before"])
                self.assertTrue(history_page(db, "empty")["hasHistory"])
                self.assertEqual(recall(db, ["How do plants make food?"], "science", "")[0]["student"],
                                 "Photosynthesis")

    def test_fixture_pairs_and_sqlite_recall(self):
        cases = sorted(FIXTURES.glob("*.json"))
        self.assertTrue(cases)
        self.assertEqual({case.name for case in cases},
                         {response.name for response in (FIXTURES / "response").glob("*.json")})
        for case in cases:
            with self.subTest(case=case.stem), TemporaryDirectory() as tmp:
                path = Path(tmp) / "mentor.sqlite3"
                initialize(path)
                self.replay_case(case, path)

    def replay_case(self, case, path):
        test = json.loads(case.read_text())
        response = json.loads((FIXTURES / "response" / case.name).read_text())
        self.assertEqual(test["id"], case.stem)
        self.assertEqual(response["id"], case.stem)
        self.assertEqual(test["myProfile"]["entries"], response["myProfile"]["savedEntries"])
        saved_courses = test["myProfile"]["entries"]["courses"]
        exchange_ids = {}

        for inputs, outputs in zip(test["sessions"], response["sessions"], strict=True):
            session_id = inputs["id"]
            self.assertEqual(session_id, outputs["id"])
            self.assertEqual(inputs["mentorQuestions"], [turn["student"] for turn in outputs["exchanges"]])
            # Reopen the database for each session, keeping only persisted history.
            with database(path) as db:
                for turn in outputs["exchanges"]:
                    expected = turn.get("recalledExchanges")
                    if expected is not None and "outcome" in turn:
                        matches = recall(db, [turn["student"]], "", session_id)
                        actual = [exchange_ids[(row["sessionId"], row["recordedAt"])] for row in matches]
                        self.assertEqual(actual, [row["id"] for row in expected], turn["id"])
                    if turn.get("outcome") == "clarifying":
                        self.assertIn("?", turn["mentor"], turn["id"])
                    if course := turn.get("courseContextUsed"):
                        self.assertIn(course, [entry.split(" | ")[1] for entry in saved_courses])

                    exchange = {key: turn[key] for key in ("student", "mentor", "recordedAt")}
                    exchange.update(sessionId=session_id, projectId="", outcome=turn.get("outcome", "answered"))
                    inserted = db.execute(
                        "INSERT INTO chat_turns(fingerprint, recorded_at, exchange) VALUES (?, ?, ?)",
                        (turn["id"], turn["recordedAt"], json.dumps(exchange)),
                    )
                    index_turn(db, inserted.lastrowid, exchange)
                    exchange_ids[(session_id, turn["recordedAt"])] = turn["id"]
