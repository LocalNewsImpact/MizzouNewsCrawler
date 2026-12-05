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
        assert "answer_refuses(" in inspect.getsource(vl.print_what_the_site_said)
        assert "browser storage added" in report


class RecorderDriver:
    """A browser whose sessionStorage holds what the in-page recorder kept."""

    def __init__(self, kept: list[dict] | None = None):
        self.kept = json.dumps(kept) if kept is not None else None
        self.cdp: list[str] = []
        self.scripts: list[str] = []

    def execute_cdp_cmd(self, method: str, params: dict) -> dict:
        self.cdp.append(method)
        return {}

    def execute_script(self, script: str, *args):
        self.scripts.append(script)
        if "removeItem" in script:
            kept, self.kept = self.kept, None
            return kept
        return None


class TestTheAnswerIsRecordedInThePage:
    """www.examiner.net, second run: both bodies were "no longer available"."""

    URL = "https://www.examiner.net/wp-json/croad-auth/login"

    def test_the_recorder_is_installed_for_new_documents_and_this_one(self):
        driver = RecorderDriver()
        assert vl.install_answer_recorder(driver) is True
        assert driver.cdp == ["Page.addScriptToEvaluateOnNewDocument"]
        assert driver.scripts == [vl.HOOK_JS]

    def test_the_recorder_wraps_fetch_and_xhr_and_keeps_to_session_storage(self):
        assert "window.fetch = function" in vl.HOOK_JS
        assert "XMLHttpRequest.prototype.open = function" in vl.HOOK_JS
        assert "sessionStorage.setItem(KEY" in vl.HOOK_JS
        assert vl.ANSWER_KEY in vl.HOOK_JS

    def test_a_recorded_body_leaves_as_a_summary_and_is_removed(self):
        driver = RecorderDriver(
            [
                {
                    "url": self.URL,
                    "status": 200,
                    "body": '{"success": true, "jwt": "S3CRET"}',
                }
            ]
        )
        got = vl.recorded_answers(driver, "examiner.net")
        assert got == [
            {
                "status": 200,
                "url": self.URL,
                "answer": {
                    "type": "json",
                    "keys": ["jwt", "success"],
                    "said": {"success": True},
                },
            }
        ]
        assert "S3CRET" not in json.dumps(got)
        assert driver.kept is None

    def test_a_third_party_call_and_an_html_answer_are_dropped(self):
        driver = RecorderDriver(
            [
                {
                    "url": "https://id5-sync.com/user/token",
                    "status": 200,
                    "body": '{"ok": true}',
                },
                {
                    "url": "https://www.examiner.net/login/",
                    "status": 200,
                    "body": "<html>",
                },
            ]
        )
        assert vl.recorded_answers(driver, "examiner.net") == []

    def test_nothing_recorded_is_not_an_error(self):
        assert vl.recorded_answers(RecorderDriver(), "examiner.net") == []

    def test_the_page_copy_wins_over_a_dropped_cdp_body(self):
        page = [{"status": 200, "url": self.URL, "answer": {"said": {"success": True}}}]
        cdp = [
            {"status": 200, "url": self.URL, "answer": None},
            {"status": 200, "url": "https://www.examiner.net/login/", "answer": None},
        ]
        merged = vl.merge_answers(page, cdp)
        assert merged[0]["answer"] == {"said": {"success": True}}
        assert [m["url"] for m in merged] == [
            self.URL,
            "https://www.examiner.net/login/",
        ]

    def test_the_recorder_key_and_ad_vendor_keys_are_not_storage_evidence(self):
        after = {
            f"session:{vl.ANSWER_KEY}": "len=90",
            "local:": "len=0",
            "local:au/sid": "len=12",
            "local:hadronId": "len=40",
            "local:id5id_v2_6636155534542305": "len=300",
            "local:il_cuid": "len=20",
            "local:__infoLinksLIResolveResult": "len=5",
            "local:auEids": "len=9",
            "local:croad_session": "len=64",
        }
        assert vl.storage_evidence({}, after) == (["local:croad_session"], [])

    def test_the_audigent_cookie_is_infrastructure(self):
        session, infra = vl.partition_evidence(
            ["_au_1d@examiner.net", "gc_session_id@www.examiner.net"]
        )
        assert session == []
        assert infra == ["_au_1d@examiner.net", "gc_session_id@www.examiner.net"]

    def test_the_witness_installs_it_after_the_before_snapshot_and_reads_it_twice(self):
        source = inspect.getsource(vl.witness)
        assert source.index("storage_before = storage_keys(driver)") < source.index(
            "install_answer_recorder(driver)"
        )
        assert source.index("install_answer_recorder(driver)") < source.index(
            "driver.get(login_url)"
        )
        assert source.count("recorded_answers(driver, bare)") == 2


class LandingDriver:
    def __init__(self, state):
        self.state = state
        self.calls: list[tuple] = []

    def execute_script(self, script: str, *args):
        self.calls.append((script, args))
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


class TestAFormLoginIsReadFromThePageItReturns:
    """mexicoledger.com: POST /login.html?action=login answers 200 either way."""

    def test_the_landing_page_is_reduced_to_three_facts(self):
        driver = LandingDriver(
            {
                "host": "mexicoledger.com",
                "path": "/login.html",
                "password_field_visible": True,
                "errors": ["Invalid login for  reader@example.edu\n Try again."],
            }
        )
        assert vl.after_submit_state(driver) == {
            "host": "mexicoledger.com",
            "path": "/login.html",
            "password_field_visible": True,
            "errors": ["Invalid login for <email> Try again."],
        }
        assert driver.calls[0] == (vl.AFTER_SUBMIT_JS, (vl.ERROR_SELECTORS,))

    def test_a_driver_that_refuses_the_script_yields_nothing(self):
        assert vl.after_submit_state(LandingDriver(RuntimeError("gone"))) == {}

    def test_a_form_still_showing_with_an_error_is_a_refusal(self):
        assert vl.form_was_refused(
            {"password_field_visible": True, "errors": ["Bad password"]}
        )

    def test_a_form_still_showing_without_an_error_is_not_called_one(self):
        """A site header can carry a login box on every page."""
        assert not vl.form_was_refused({"password_field_visible": True, "errors": []})

    def test_an_error_banner_on_a_page_without_the_form_is_not_called_one(self):
        assert not vl.form_was_refused(
            {"password_field_visible": False, "errors": ["Sale ends soon"]}
        )

    def test_nothing_read_is_not_a_refusal(self):
        assert not vl.form_was_refused({})
        assert not vl.form_was_refused(None)

    def test_the_witness_reads_it_before_the_return_trip_and_keeps_it(self):
        source = inspect.getsource(vl.witness)
        assert source.index("landing = after_submit_state(driver)") < source.index(
            "for attempt in range(1, 4)"
        )
        assert '"after_submit": landing' in source
        assert '"after_submit"' in inspect.getsource(vl.record)

    def test_the_report_prints_it_and_warns_on_a_refusal(self):
        report = inspect.getsource(vl.print_what_the_site_said)
        assert "after submit: on" in report
        assert "form_was_refused(landing)" in report


class TestARefusalSaysWhy:
    """hipaperclips.com: NOT LOGGED IN, and the error beside the form unread."""

    def test_the_failure_report_prints_the_answer_and_the_landing_page(self, capsys):
        evidence = {
            "auth_answers": [
                {
                    "url": "https://x.test/auth",
                    "answer": {"said": {"success": False}, "keys": ["success"]},
                }
            ],
            "after_submit": {
                "host": "www.hipaperclips.com",
                "path": "/wp-login.php",
                "password_field_visible": True,
                "errors": ["Error: The password you entered is incorrect."],
            },
        }
        vl.print_what_the_site_said(evidence)
        out = capsys.readouterr().out
        assert "said={'success': False}" in out
        assert "after submit: on www.hipaperclips.com/wp-login.php" in out
        assert "The password you entered is incorrect." in out
        assert out.count("WARNING") == 2

    def test_both_branches_of_the_report_call_it(self):
        report = inspect.getsource(vl.handle_validate_login_command)
        assert report.count("print_what_the_site_said(evidence)") == 2
        assert report.index("NOT LOGGED IN") < report.index(
            "print_what_the_site_said(evidence)"
        )

    def test_nothing_to_say_prints_nothing(self, capsys):
        vl.print_what_the_site_said({})
        assert capsys.readouterr().out == ""


class TestAnalyticsCookiesAreNotASession:
    """Three unrelated vendors' witnesses all listed gc_session_id on 2026-12-05."""

    def test_the_cookies_todays_witnesses_stored_are_not_evidence(self):
        names = [
            "gc_session_id@www.examiner.net",
            "gcid_first@mexicoledger.com",
            "AMP_27596fa18d@kansascity.com",
            "__stripe_mid@mdcp.nwaonline.com",
            "_td_global@mdcp.nwaonline.com",
            "td_segment_ids@mdcp.nwaonline.com",
            "_parsely_session@stltoday.com",
            "_rdt_uuid@stltoday.com",
            "osano_consentmanager_uuid@stltoday.com",
            "wordpress_test_cookie@www.hipaperclips.com",
        ]
        session, infra = vl.partition_evidence(names)
        assert session == []
        assert len(infra) == len(names)

    def test_real_session_cookies_are_kept(self):
        names = [
            "wb_logged_in@lamardemocrat.com",
            "SSESSfe03b62d4d45108dc5cd0e44ee01d39a@www.richmond-dailynews.com",
            "cq_user_id@mexicoledger.com",
            "simple_wp_membership_sec_29bb05342189521418562b51e4c91854@neoshodailynews.com",
            "leefalcon_membership@stltoday.com",
            "wordpress_logged_in_9e191e36@x.test",
        ]
        session, infra = vl.partition_evidence(names)
        assert session == sorted(names) and infra == []

    def test_a_stored_witness_made_only_of_them_gives_an_empty_signature(self):
        from src.crawler.authenticated_login import session_signature

        config = {
            "witnessed": {
                "first_party_cookies_added": ["AMP_27596fa18d@kansascity.com"]
            }
        }
        assert session_signature(config) == frozenset()

    def test_a_stored_witness_keeps_only_its_real_cookie(self):
        from src.crawler.authenticated_login import session_signature

        config = {
            "witnessed": {
                "first_party_cookies_added": [
                    "gc_session_id@mexicoledger.com",
                    "gcid_first@mexicoledger.com",
                    "cq_user_id@mexicoledger.com",
                    "MEDIASITEQ@mexicoledger.com",
                ]
            }
        }
        assert session_signature(config) == frozenset({"cq_user_id", "MEDIASITEQ"})

    def test_analytics_keys_are_not_storage_evidence_either(self):
        after = {
            "local:gc_bucket": "len=3",
            "local:gcid": "len=20",
            "local:croad_session": "len=64",
        }
        assert vl.storage_evidence({}, after) == (["local:croad_session"], [])
