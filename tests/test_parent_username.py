import unittest
from unittest.mock import MagicMock

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.models import create_parent, update_parent, valid_parent_username, verify_parent


class ParentUsernameTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.users.insert_one.return_value.inserted_id = ObjectId()

    def test_create_and_login_with_username_or_legacy_email(self):
        create_parent(self.db, "Parent", "P@example.com", "password123", " Alice ")
        user = self.db.users.insert_one.call_args.args[0]
        self.assertEqual(user["username"], "alice")
        self.db.users.find_one.return_value = user
        self.assertEqual(verify_parent(self.db, " ALICE ", "password123"), user)
        self.db.users.find_one.assert_called_with({"role": "parent", "username": "alice"})
        self.assertEqual(verify_parent(self.db, "P@EXAMPLE.COM", "password123"), user)
        self.db.users.find_one.assert_called_with({"role": "parent", "email": "p@example.com"})
        self.assertIsNone(verify_parent(self.db, "alice", "wrong"))
        create_parent(self.db, "Legacy", "legacy@example.com", "password123")
        self.assertNotIn("username", self.db.users.insert_one.call_args.args[0])

    def test_validation_and_profile_changes(self):
        self.assertTrue(valid_parent_username("a.b-1_"))
        for value in ("ab", "bad@name", "a b", "a" * 41):
            self.assertFalse(valid_parent_username(value))
        parent_id = ObjectId()
        self.db.users.find_one.return_value = None
        self.db.users.update_one.return_value.matched_count = 1
        self.assertTrue(update_parent(self.db, parent_id, username=" Alice ")[0])
        self.assertEqual(self.db.users.update_one.call_args.args[1], {"$set": {"username": "alice"}})
        self.assertTrue(update_parent(self.db, parent_id, username="")[0])
        self.assertEqual(self.db.users.update_one.call_args.args[1], {"$unset": {"username": ""}})
        self.db.users.find_one.return_value = {"username": "alice"}
        self.assertFalse(update_parent(self.db, parent_id, username="ALICE")[0])
        self.db.users.find_one.return_value = None
        self.db.users.update_one.side_effect = DuplicateKeyError("duplicate")
        self.assertFalse(update_parent(self.db, parent_id, username="alice")[0])


if __name__ == "__main__":
    unittest.main()
