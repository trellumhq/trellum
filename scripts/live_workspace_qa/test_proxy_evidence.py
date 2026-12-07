"""Run without a browser or model: python scripts/live_workspace_qa/test_proxy_evidence.py."""
import json
import unittest

from proxy_evidence import interruption

PATH = "/s/demo/demo/api/assistant/sessions/3/message"
HEADERS = {"request_id": "original", "path": PATH, "time": 50.125}
CLIENT_CLOSE = (
    "2026/12/05 17:11:40 [info] 30#30: *14 epoll_wait() reported that client prematurely closed "
    f'connection, so upstream connection is closed too while sending to client, request: "POST {PATH} HTTP/1.1"'
)
ACCESS = {
    "request_id": "original", "uri": PATH, "method": "POST", "status": 200,
    "completion": "", "end": 51.01, "duration": 1.01, "connection": 14, "pid": 30,
}


class ProxyEvidenceTest(unittest.TestCase):
    def proof(self, record=ACCESS, diagnostic=CLIENT_CLOSE, finished=float("inf")):
        return interruption(diagnostic + "\n" + json.dumps(record), HEADERS, 51, 52, finished)

    def test_exact_client_close_during_browser_action(self):
        self.assertTrue(self.proof()["client_closed"])

    def test_reject_unrelated_completed_or_stale_access_record(self):
        for fields in (
            {"request_id": "retry"}, {"uri": PATH.replace("/3/", "/4/")},
            {"completion": "OK"}, {"end": 50.5}, {"end": 52.1},
            {"connection": 13}, {"pid": 31}, {"duration": 0.1},
        ):
            with self.subTest(fields=fields):
                self.assertIsNone(self.proof({**ACCESS, **fields}))

    def test_require_downstream_close_and_unfinished_browser_stream(self):
        self.assertIsNone(self.proof(diagnostic=""))
        self.assertIsNone(self.proof(diagnostic=CLIENT_CLOSE.replace("client", "upstream")))
        self.assertIsNone(self.proof(finished=51.005))

    def test_do_not_reuse_close_on_later_request(self):
        unrelated = json.dumps({**ACCESS, "request_id": "retry"})
        self.assertIsNone(self.proof(diagnostic=CLIENT_CLOSE + "\n" + unrelated))


if __name__ == "__main__":
    unittest.main()
