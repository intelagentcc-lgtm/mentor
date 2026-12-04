"""Regression checks for structured profile imports."""

import json
from pathlib import Path
import unittest

from server import import_preview


class ProfileImportTests(unittest.TestCase):
    def test_fixture_imports_all_profile_fields(self):
        fixture = Path(__file__).with_name("11-01.json")
        payload = fixture.read_bytes()
        profile = json.loads(payload)["myProfile"]["entries"]
        expected = [
            {"field": field, "value": value}
            for field, values in profile.items()
            for value in (values if isinstance(values, list) else [values])
        ]
        self.assertEqual(import_preview(fixture.name, payload), {"entries": expected})
        self.assertEqual(sum(entry["field"] == "courses" for entry in expected), 12)

    def test_ignores_unsupported_fields_and_nested_values(self):
        payload = b'{"grade":11,"notes":["Study plan",{"extra":"ignored"}],"other":"ignored"}'
        self.assertEqual(import_preview("profile.json", payload), {"entries": [
            {"field": "grade", "value": "11"}, {"field": "notes", "value": "Study plan"},
        ]})

    def test_json_list_uses_text_preview(self):
        self.assertEqual(import_preview("courses.json", b'["Grade 11 | Physics | B+"]'),
                         {"text": "Grade 11 | Physics | B+", "truncated": False})
