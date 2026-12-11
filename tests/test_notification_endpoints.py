import unittest
from unittest.mock import patch

from app.notify import _request, valid_parent_channel


class NotificationEndpointTests(unittest.TestCase):
    def test_private_origins_require_an_exact_configuration_match(self):
        config = {"api_url": "http://192.168.1.50:8080/signal", "number": "+8613900139000", "recipients": "group.test"}
        with patch.dict("os.environ", {"NOTIFY_ALLOWED_PRIVATE_ORIGINS": ""}):
            self.assertFalse(valid_parent_channel("signal", config))
        with patch.dict("os.environ", {"NOTIFY_ALLOWED_PRIVATE_ORIGINS": "http://192.168.1.50:8080"}):
            self.assertTrue(valid_parent_channel("signal", config))
            self.assertFalse(valid_parent_channel("signal", dict(config, api_url="http://192.168.1.50:8081")))

    def test_requests_use_the_checked_ip_and_do_not_follow_redirects(self):
        url = "https://push.example.test/questly"
        with patch("app.notify.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]), \
             patch("app.notify.http.client.HTTPSConnection") as factory:
            with self.assertRaises(ValueError), _request(url, "GET"):
                self.fail("An unapproved private endpoint was opened")
            factory.assert_not_called()

        public_ip = "8.8.8.8"
        with patch("app.notify.socket.getaddrinfo", return_value=[(0, 0, 0, "", (public_ip, 443))]), \
             patch("app.notify.http.client.HTTPSConnection") as factory, \
             patch("app.notify.socket.create_connection") as connect:
            connection = factory.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 302
            from urllib.error import HTTPError
            with self.assertRaises(HTTPError), _request(url, "GET"):
                self.fail("Unexpected redirect response")
            connection.request.assert_called_once()
            connection._create_connection(("push.example.test", 443), 5, None)
            connect.assert_called_once_with((public_ip, 443), 5, None)
