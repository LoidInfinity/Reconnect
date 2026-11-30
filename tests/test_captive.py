"""Campus/captive portal detection."""
import unittest

import captive


class CaptiveTests(unittest.TestCase):
    def test_redirect_to_portal_wins(self):
        def probe(url, timeout):
            if "neverssl" in url:
                return {"status": 302, "location": "http://portal.example.edu/login?x=1", "body": b""}
            return {"status": 204, "location": None, "body": b""}

        url, detected = captive.detect_portal(probe=probe)
        self.assertTrue(detected)
        self.assertEqual(url, "http://portal.example.edu/login?x=1")

    def test_relative_redirect_is_resolved(self):
        def probe(url, timeout):
            if "neverssl" in url:
                return {"status": 302, "location": "/auth/login", "body": b""}
            return {"status": 204, "location": None, "body": b""}

        url, detected = captive.detect_portal(probe=probe)
        self.assertTrue(detected)
        self.assertEqual(url, "http://neverssl.com/auth/login")

    def test_portal_page_body_is_detected(self):
        def probe(url, timeout):
            if "neverssl" in url:
                return {"status": 200, "location": None,
                        "body": "校园网认证 登录".encode("utf-8")}
            return {"status": 204, "location": None, "body": b""}

        url, detected = captive.detect_portal(probe=probe)
        self.assertTrue(detected)
        self.assertEqual(url, "http://neverssl.com/")

    def test_all_normal_falls_back_to_neverssl(self):
        def probe(url, timeout):
            return {"status": 204, "location": None, "body": b""}

        url, detected = captive.detect_portal(probe=probe)
        self.assertFalse(detected)
        self.assertEqual(url, "http://neverssl.com/")

    def test_redirect_back_to_check_host_is_ignored(self):
        def probe(url, timeout):
            return {"status": 302, "location": "http://www.msftconnecttest.com/redirect",
                    "body": b""}

        url, detected = captive.detect_portal(probe=probe)
        self.assertFalse(detected)
        self.assertEqual(url, "http://neverssl.com/")

    def test_vendor_redirect_is_not_a_portal(self):
        def probe(url, timeout):
            return {"status": 302, "location": "http://go.microsoft.com/fwlink/?LinkID=1",
                    "body": b""}

        url, detected = captive.detect_portal(probe=probe)
        self.assertFalse(detected)
        self.assertEqual(url, "http://neverssl.com/")

    def test_candidate_list_contains_neverssl(self):
        self.assertTrue(any("neverssl" in url for _, url in captive.CANDIDATES))


if __name__ == "__main__":
    unittest.main()
