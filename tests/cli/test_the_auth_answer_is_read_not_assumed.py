"""A 200 from an auth endpoint is not a login.

www.examiner.net, 2026-12-05: the first witnessed login of a CherryRoad host
reported LOGGED IN on `POST /wp-json/croad-auth/login -> 200`, with an
advertising cookie as the only cookie added. A JSON endpoint answers 200 to a
wrong password too, and a session can live in web storage where the cookie diff
cannot see it. So the witness now reads what the auth call SAID (key names and
verdict fields, never the body) and which storage keys the login wrote (names,
never values).
"""

from __future__ import annotations

import inspect
import json

from src.cli.commands import validate_login as vl
from src.crawler import browser_status


def _entry(request_id: str, status: int, url: str) -> dict:
    return {
        "message": json.dumps(
            {
                "message": {
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": request_id,
                        "type": "XHR",
                        "response": {"status": status, "url": url},
                    },
                }
            }
        )
    }


class FakeDriver:
    def __init__(self, bodies: dict[str, str], storage: dict[str, str] | None = None):
        self.bodies = bodies
        self.storage = storage or {}
        self.asked: list[str] = []

    def execute_cdp_cmd(self, method: str, params: dict) -> dict:
        assert method == "Network.getResponseBody"
        self.asked.append(params["requestId"])
        if params["requestId"] not in self.bodies:
            raise RuntimeError("No resource with given identifier found")
        return {"body": self.bodies[params["requestId"]], "base64Encoded": False}

    def execute_script(self, script: str):
        return dict(self.storage)


class TestTheAnswerIsNamesAndVerdictsOnly:
    def test_a_token_is_reported_as_a_key_name_and_never_a_value(self):
        body = json.dumps(
            {"success": True, "token": "eyJhbGciOi.SECRET", "user": {"id": 7}}
        )
        summary = browser_status.answer_summary(body)
        assert summary["said"] == {"success": True}
        assert "token" in summary["keys"] and "user.id" in summary["keys"]
        assert "SECRET" not in json.dumps(summary)

    def test_a_refusal_is_read_one_level_down(self):
        body = json.dumps({"data": {"status": 403}, "message": "Incorrect password."})
        said = browser_status.answer_summary(body)["said"]
        assert said == {"data.status": 403, "message": "Incorrect password."}

    def test_an_email_echoed_in_a_message_is_masked(self):
        body = json.dumps({"error": "No account for reader@example.edu"})
        said = browser_status.answer_summary(body)["said"]
        assert said["error"] == "No account for <email>"

    def test_a_body_that_is_not_json_yields_its_length_only(self):
        assert browser_status.answer_summary("<html>hi</html>") == {
            "type": "not-json",
            "length": 15,
        }

    def test_an_empty_body_is_not_an_error(self):
        assert browser_status.answer_summary(None) == {"type": "empty"}

    def test_request_ids_are_kept_with_the_status(self):
        entries = [
            _entry("7.1", 200, "https://www.examiner.net/wp-json/croad-auth/login")
        ]
        assert browser_status.auth_response_ids(entries) == [
            ("7.1", 200, "https://www.examiner.net/wp-json/croad-auth/login")
        ]


class TestAuthAnswers:
    URL = "https://www.examiner.net/wp-json/croad-auth/login"

    def test_the_first_party_auth_call_is_read(self):
        driver = FakeDriver({"7.1": json.dumps({"success": False, "token": "x"})})
        got = vl.auth_answers(driver, [_entry("7.1", 200, self.URL)], "examiner.net")
        assert got == [
            {
                "status": 200,
                "url": self.URL,
                "answer": {
                    "type": "json",
                    "keys": ["success", "token"],
                    "said": {"success": False},
                },
            }
        ]

    def test_a_third_party_and_an_asset_are_never_asked_for(self):
        driver = FakeDriver({})
        entries = [
            _entry("1", 200, "https://freestar-auth.example.com/token"),
            _entry("2", 200, "https://www.examiner.net/login.js"),
        ]
        assert vl.auth_answers(driver, entries, "examiner.net") == []
        assert driver.asked == []

    def test_a_body_chrome_already_dropped_is_said_to_be_gone(self):
        driver = FakeDriver({})
        got = vl.auth_answers(driver, [_entry("9", 200, self.URL)], "examiner.net")
        assert got == [{"status": 200, "url": self.URL, "answer": None}]

    def test_a_false_success_refuses(self):
        answers = [{"answer": {"said": {"success": False}}}]
        assert vl.answer_refuses(answers) is True

    def test_an_error_string_refuses(self):
        answers = [{"answer": {"said": {"data.error": "invalid_credentials"}}}]
        assert vl.answer_refuses(answers) is True

    def test_a_true_success_does_not(self):
        answers = [{"answer": {"said": {"success": True, "error": None}}}]
        assert vl.answer_refuses(answers) is False

    def test_no_answer_at_all_does_not(self):
        assert vl.answer_refuses([{"answer": None}]) is False


class TestStorageIsNamesNotValues:
    def test_keys_carry_a_length_and_no_value(self):
        driver = FakeDriver({}, {"local:croad_token": "len=212"})
        assert vl.storage_keys(driver) == {"local:croad_token": "len=212"}
        assert 'getItem(k) || "").length' in vl.STORAGE_JS

    def test_a_driver_that_refuses_the_script_yields_nothing(self):
        class Broken:
            def execute_script(self, script):
                raise RuntimeError("no window")

        assert vl.storage_keys(Broken()) == {}

    def test_added_and_changed_are_split_and_ad_keys_dropped(self):
        before = {"local:theme": "len=4", "session:cart": "len=2"}
        after = {
            "local:theme": "len=4",
            "session:cart": "len=9",
            "local:croad_token": "len=212",
            "local:_pubcid": "len=36",
            "local:_ga_x": "len=10",
        }
        assert vl.storage_evidence(before, after) == (
            ["local:croad_token"],
            ["session:cart"],
        )


class TestTheWitnessUsesThem:
    SOURCE = inspect.getsource(vl.witness)

    def test_the_answer_is_read_before_the_return_trip(self):
        assert self.SOURCE.index("auth_answers(driver") < self.SOURCE.index(
            "for attempt in range(1, 4)"
        )

    def test_storage_is_read_on_the_origin_both_times(self):
        first = self.SOURCE.index("storage_before = storage_keys(driver)")
        assert self.SOURCE.index("arrive(driver, origin)") < first
        assert first < self.SOURCE.index("driver.get(login_url)")
        assert "storage_keys(driver) if returned_to_origin else {}" in self.SOURCE

    def test_the_evidence_and_the_record_carry_all_three(self):
        record = inspect.getsource(vl.record)
        for key in ("auth_answers", "storage_keys_added", "storage_keys_changed"):
            assert f'"{key}"' in self.SOURCE
            assert f'"{key}"' in record

    def test_the_report_warns_on_a_refusal(self):
        report = inspect.getsource(vl.handle_validate_login_command)
        assert "answer_refuses(" in report
        assert "browser storage added" in report
