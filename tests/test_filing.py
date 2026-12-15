import os
import unittest
from unittest.mock import patch

import test_multifamily as shared


@unittest.skipUnless(shared.URI, "Needs a disposable MongoDB replica set")
class FilingTests(unittest.TestCase):
    def test_website_number_is_optional_and_escaped(self):
        for value in ("", "  沪ICP备00000000-2  ", "<b>example</b>"):
            with self.subTest(value=value), patch.dict(os.environ, WEBSITE_ICP_NUMBER=value):
                app = shared.app_for_test()
                client = app.test_client()
                mongo = app.extensions["mongo_client"]
                try:
                    for route in ("/", "/register", "/forgot-password", "/privacy", "/account/activate"):
                        page = client.get(route, base_url=shared.HOST, follow_redirects=True)
                        self.assertEqual(page.status_code, 200)
                        html = page.get_data(as_text=True)
                        self.assertEqual(html.count('href="https://beian.miit.gov.cn/"'), int(bool(value)), route)
                        if value.startswith("<"):
                            self.assertIn("&lt;b&gt;example&lt;/b&gt;", html)
                        elif value:
                            self.assertIn(">" + value.strip() + "</a>", html)
                finally:
                    mongo.drop_database(app.config["MONGO_DB"])
                    mongo.close()
