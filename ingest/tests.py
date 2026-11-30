from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.handlers.wsgi import WSGIHandler
from django.test import SimpleTestCase, TestCase


class SmokeTests(TestCase):
    def test_login_page_opens(self):
        self.assertEqual(self.client.get("/login/").status_code, 200)

    def test_home_needs_login(self):
        self.assertRedirects(self.client.get("/"), "/login/?next=/")

    def test_home_opens_after_login(self):
        user = get_user_model().objects.create_user("tester", password="test-only-pass")
        self.client.force_login(user)
        self.assertEqual(self.client.get("/").status_code, 200)

    @patch.dict("os.environ", {"DATAHUB_API_KEY": "test-key"})
    def test_api_rejects_missing_key(self):
        self.assertEqual(self.client.get("/api/dataset/").status_code, 401)

class WsgiTests(SimpleTestCase):
    def test_wsgi_application_is_ready(self):
        from config.wsgi import application
        self.assertIsInstance(application, WSGIHandler)
