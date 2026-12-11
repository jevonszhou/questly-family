import unittest
from unittest.mock import MagicMock, patch

from bson import ObjectId
from flask import g

from app import create_app


class FamilyTitleTests(unittest.TestCase):
    def test_missing_page_uses_only_the_current_family_name(self):
        def select_family():
            g.family_id = ObjectId()

        db = MagicMock()
        with patch("app.load_access", select_family), patch("app.get_db", return_value=db):
            app = create_app({"TESTING": True, "SECRET_KEY": "test"})
            client = app.test_client()
            db.family_settings.find_one.return_value = {"family_name": "幸福之家"}
            self.assertIn("幸福之家", client.get("/missing").get_data(as_text=True))
            db.family_settings.find_one.return_value = {}
            self.assertIn("Questly", client.get("/missing").get_data(as_text=True))
