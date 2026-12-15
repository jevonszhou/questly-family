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
        login = client.get("/login").get_data(as_text=True)
        self.assertIn('<html lang="en">', login)
        self.assertIn("Welcome back", login)
        self.assertIn("Phone, email or username", login)
        self.assertIn("Confirm password", client.get("/register").get_data(as_text=True))

    def test_account_entry_layout_and_channel_visibility(self):
        app = create_app({"TESTING": True, "SECRET_KEY": "test", "PUBLIC_ORIGIN": "",
                          "SMS_DELIVERY_URL": "", "HUAWEI_WEB_ID": "", "WECHAT_WEB_ID": ""})
        self.addCleanup(app.extensions["mongo_client"].close)
        client = app.test_client()
        login = client.get("/login").get_data(as_text=True)
        register = client.get("/register").get_data(as_text=True)
        for page in (login, register):
            self.assertIn("icons/preview/icon.svg", page)
            self.assertIn("css/auth.css", page)
            self.assertIn("js/auth.js", page)
            self.assertIn("data-language-select", page)
            self.assertIn('aria-controls="password"', page)
            self.assertIn('href="/privacy"', page)
        self.assertNotIn("auth-divider", login)
        self.assertIn('aria-controls="confirm_password"', register)
        self.assertIn('value="send-code" formnovalidate disabled', register)
        self.assertNotIn("css/auth.css", client.get("/privacy").get_data(as_text=True))
