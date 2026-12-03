import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from app import episodes, tos_upload
from app.server import App, make_handler


class UploadAPITests(unittest.TestCase):
    def test_priority_route_preserves_global_pause(self):
        app = App.__new__(App)
        with patch.object(tos_upload, "_PAUSED", True), \
                patch.object(episodes, "trigger_upload", return_value={"state": "queued"}) as upload:
            self.assertEqual(app.api("POST", "/api/episodes/task/episode/upload-priority", {}, {}), {"state": "queued"})
            upload.assert_called_once_with("task", "episode", priority=True)
            self.assertTrue(tos_upload.control_status()["paused"])

    def test_http_start_pause_and_status(self):
        app = App.__new__(App)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(tos_upload, "_PAUSED", True), \
                    patch.object(tos_upload, "recover") as recover, \
                    patch.object(episodes, "trigger_upload_all") as upload_all:
                def request(method, body=None):
                    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                    try:
                        conn.request(method, "/api/uploads/control",
                                     body=json.dumps(body) if body is not None else None,
                                     headers={"Content-Type": "application/json"})
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()

                self.assertEqual(request("GET"), (200, {"paused": True, "active": 0}))
                self.assertEqual(request("POST", {"paused": False})[0], 200)
                self.assertFalse(request("GET")[1]["paused"])
                recover.assert_called_once_with(queued_only=True)
                upload_all.assert_not_called()
                self.assertEqual(request("POST", {"paused": True})[0], 200)
                self.assertTrue(request("GET")[1]["paused"])
                self.assertEqual(request("POST", {"paused": "false"})[0], 400)
                upload_all.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_upload_all_queues_then_starts_uploads(self):
        app = App.__new__(App)
        result = {"triggered": 3, "skipped": 1, "errors": []}
        def enqueue_all():
            self.assertTrue(tos_upload.control_status()["paused"])
            return result
        with patch.object(tos_upload, "_PAUSED", True), \
                patch.object(episodes, "trigger_upload_all", side_effect=enqueue_all) as upload_all, \
                patch.object(tos_upload, "recover") as recover:
            self.assertEqual(app.api("POST", "/api/episodes/upload-all", {}, {}), result)
            self.assertFalse(tos_upload.control_status()["paused"])
            upload_all.assert_called_once_with()
            recover.assert_called_once_with(queued_only=True)
