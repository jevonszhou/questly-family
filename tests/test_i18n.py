import unittest

from app import create_app


class LanguageTests(unittest.TestCase):
    def test_locale_cookie_updates_the_unauthenticated_landing_page(self):
        app = create_app({"TESTING": True, "SECRET_KEY": "test"})
        self.addCleanup(app.extensions["mongo_client"].close)
        client = app.test_client()
        client.get("/login")
        with client.session_transaction() as state:
            token = state["_csrf"]
        response = client.post("/language", data={"_csrf": token, "locale": "en", "next": "/login"})
        self.assertEqual(response.location, "/login")
        self.assertIn('<html lang="en">', client.get("/login").get_data(as_text=True))
