"""news-crawler validate-login -- run a publisher login and show what happened.

The entry-time half of docs/A_LOGIN_IS_WITNESSED_AT_ENTRY.md. There is no
site-independent runtime signal that a login worked; the affirmative signal is a
person watching it succeed once, with the evidence recorded. This is that step,
runnable by hand today and callable from the source form later.

    news-crawler validate-login --host www.yakimaherald.com
    news-crawler validate-login --host www.yakimaherald.com --record --path modal

It logs in through the crawler's own driver and login mechanism -- the same
code the run uses, so a pass here means the run will pass -- and reports:

  * which network responses arrived during the submit. The vendor's auth call
    is the one that matters: on www.yakimaherald.com it is Connext's
    /api/user answering 200.
  * whether the login control went hidden. The site ships a logged-out control
    and a logged-in one and toggles VISIBILITY; the strings themselves are in
    the page source in both states, which is why `success_text` was worthless.
  * which FIRST-PARTY, NON-ANALYTICS cookies were added or changed. Names only,
    never values: a value is the session, and the point is which cookie
    carries it, not what it says. On this host the filter takes 49 first-party
    cookies down to 15, of which exactly one changes: Connext's.

`--record` writes that evidence into `auth_config.witnessed` (names, URLs and
statuses -- nothing secret), stores `login_path` if given, and clears
`auth_last_failed_at` so /stats stops reporting the host as needing
re-validation. Without it, nothing is written.
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import re
import time
import urllib.parse
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

#: Analytics, consent and bot-vendor cookies, by product prefix. Generic across
#: the web -- these are products, not publishers, so the list does not grow
#: per host.
NOISE = re.compile(
    r"^(_ga|_gid|_gat|_gcl|_fbp|_chartbeat|_cb_|_cb$|_li_|_lc2_|_lr_|_px|px|"
    r"_ml_|_mather|ajs_|amplitude|compass_|flipp|loggly|mcforms|ai_|csparkW|"
    r"anonDeviceId|_iiq|_scor|_uet|OptanonConsent|euconsent|__gads|__qca|"
    r"__eoi|__gpi|FCCDCF|FCNEC|___nrbi)",
    re.I,
)

#: Set for every visitor by a load balancer, CDN or WAF, so never evidence of a
#: session. Named from what the four 2026-09-20 witness runs actually returned.
INFRA = re.compile(
    # Load balancers, CDNs and WAFs. Set for every visitor, logged in or not.
    r"^(AWSALB|AWSALBCORS|AWSELB|ELB|aws-waf-token|incap_ses|nlbi_|visid_incap|"
    r"reese84|__cf_bm|__cfruid|cf_clearance|_abck|bm_sz|bm_sv|ak_bmsc|datadome|"
    r"BIGipServer|TS[0-9a-f]{6,}|JSESSIONID_LB|x-ms-routing-name"
    # Advertising and identity-resolution vendors. Also set for everyone, also
    # first-party, also not analytics -- so the NOISE list above misses them and
    # they arrive looking exactly like evidence. www.spokesman.com reported seven
    # "session cookies added" on 2026-09-20 and every one was from this family:
    # _cc_id and panoramaId (Lotame), _pubcid (Prebid), connectId (LiveRamp).
    r"|_cc_id|_pubcid|_pubcid_cst|connectId|panoramaId|panoramaIdType|"
    r"brandcdn_uid|nvq_hid|_sharedID|_lr_env|pbjs|cto_bundle|IDE|_ttp"
    # Audigent (`au/...`, `_au_1d`), Hadron, ID5 and Infolinks: every web-storage
    # key www.examiner.net's login "added" on 2026-12-05 was one of these.
    r"|_au_|au/|auEids|auHadronId|auHaloId|hadronId|id5id|il_cuid|pitc$|"
    r"__infoLinks)",
    re.I,
)

#: A response worth showing: the vendor's auth exchange, not the page's assets.
AUTH_LIKE = re.compile(
    r"login|auth|session|account|user|token|connext|mg2|newzware|etype|simplecirc",
    re.I,
)
ASSET = re.compile(r"\.(js|css|png|gif|jpe?g|svg|woff2?|ico|mp4)(\?|$)", re.I)


def add_validate_login_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "validate-login",
        help="Run a publisher login through the crawler and show the evidence",
    )
    parser.add_argument("--host", required=True, help="sources.host_norm")
    parser.add_argument(
        "--record",
        action="store_true",
        help="write the evidence to auth_config.witnessed and clear the failure",
    )
    parser.add_argument(
        "--path",
        choices=("page", "modal", "sso"),
        default=None,
        help="how the login is reached; stored with --record",
    )


def bare_host(host: str) -> str:
    host = host.lower().split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def first_party_cookies(cookies: list[dict], site: str) -> dict[str, str]:
    """name@domain -> a length-only fingerprint. Never a value."""
    out: dict[str, str] = {}
    for c in cookies or []:
        name = c.get("name", "")
        domain = (c.get("domain") or "").lstrip(".")
        if site not in domain or NOISE.match(name):
            continue
        out[f"{name}@{domain}"] = f"len={len(c.get('value', ''))}"
    return out


def partition_evidence(names: list[str]) -> tuple[list[str], list[str]]:
    """Split cookie keys into (session evidence, infrastructure).

    A load balancer's affinity cookie and a WAF's device cookie are set for
    everyone who loads the page, logged in or not, so they are not evidence of
    a session -- but they LOOK like evidence in a diff, because they are
    first-party, non-analytics, and appear during the login.

    `www.spokesman.com` is the case that named this: its only new cookies were
    `AWSALB`, `AWSALBCORS` (an AWS load balancer) and `incap_ses_*`, `nlbi_*`,
    `visid_incap_*` (Imperva Incapsula). A person reads that list and knows it
    proves nothing. Nothing in the code knew, and a verifier that judges
    unattended has to.

    Returned rather than dropped: the infrastructure list says which vendor
    fronts the site, which is worth seeing when a login misbehaves.
    """
    from src.crawler.authenticated_login import NOT_A_SESSION_COOKIE

    session, infra = [], []
    for name in names:
        not_a_session = INFRA.match(name) or NOT_A_SESSION_COOKIE.match(name)
        (infra if not_a_session else session).append(name)
    return sorted(session), sorted(infra)


def auth_responses(
    responses: list[tuple[int, str]], site: str | None = None
) -> list[tuple[int, str]]:
    """The vendor's auth exchange, first-party only.

    `AUTH_LIKE` matches substrings, and the web is full of third parties whose
    URLs contain `auth`, `user`, `profile` or `token`. tdn.com's witness returned
    fourteen such lines -- facebook, google-analytics, liadm, intentiq,
    doubleclick, freestar-auth -- and not one was tdn's own login. Restricting to
    the publisher's own registrable domain and its vendors' subdomains is what
    makes the list readable, and readable is the point: this is where the eType
    302 and the Auth0 `?code=` callback are seen.

    `site` is optional so existing callers keep working; without it the old
    behaviour is preserved rather than silently changed.
    """
    picked = [
        (code, url[:140])
        for code, url in responses
        if AUTH_LIKE.search(url) and not ASSET.search(url)
    ]
    if site:
        label = _registrable(site)
        picked = [(code, url) for code, url in picked if _first_party(url, label)]
    return picked[:20]


def _registrable(host: str) -> str:
    """`yakimaherald.com` from `www.yakimaherald.com`. Good enough here: these are
    all ordinary two-label domains, and a public-suffix lookup would add a network
    fetch to a code path that must not make one."""
    parts = [p for p in (host or "").lower().split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else (host or "").lower()


def _first_party(url: str, label: str) -> bool:
    """Same registrable domain as the publisher, or a vendor subdomain of it.

    `columbian.newzware.com` is NOT first-party by this test and yet it is the
    login. So the vendor host is admitted when the publisher's own label appears
    in it -- which is how a Newzware, Connext or Auth0 custom domain is usually
    named.
    """
    try:
        host = urllib.parse.urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
    except Exception:
        return False
    if not host or not label:
        return False
    stem = label.split(".")[0]
    return host.endswith(label) or stem in host


def _visible(driver, selector: str | None) -> bool | None:
    if not selector:
        return None
    try:
        from selenium.webdriver.common.by import By

        return any(
            el.is_displayed() for el in driver.find_elements(By.CSS_SELECTOR, selector)
        )
    except Exception:
        return None


def _step(name: str, since: float) -> None:
    """Log how long one witness step took.

    A failed login used to leave only its last exception. Which step froze, and
    after how long, is what tells a slow page from a dialog from a flooded relay.
    """
    logger.info("witness step %s: %.1fs", name, time.time() - since)


def arrive(driver, url: str) -> bool:
    """Navigate to `url`; True when the browser is standing on its host.

    A page-load timeout is not a failed arrival. An ad-heavy homepage often
    has not finished loading when the timeout fires, but the document -- and
    so the cookie jar `get_cookies()` reads -- is already that origin's. Only
    a browser that stopped answering, or one left on another host, did not
    arrive.
    """
    from src.crawler import publisher_request
    from src.crawler.authenticated_login import stop_loading
    from src.crawler.driver_health import driver_unresponsive

    publisher_request.wait(url)
    try:
        driver.get(url)
        return True
    except Exception as exc:
        if driver_unresponsive(exc):
            return False
        stop_loading(driver)
    try:
        here = urllib.parse.urlparse(driver.current_url).netloc
    except Exception:
        return False
    return here == urllib.parse.urlparse(url).netloc


def _routed_as_the_publisher(witness_fn):
    """Route every navigation of a witnessed login as ``host``'s publisher.

    The origin, the login page, any SSO host and the return trip all leave
    through the one Squid the publisher is read through, as in extraction.
    """

    @functools.wraps(witness_fn)
    def routed(extractor, host: str) -> dict:
        from src.crawler.proxy_relay import publisher_pinned

        with publisher_pinned(bare_host(host)):
            return witness_fn(extractor, host)

    return routed


@_routed_as_the_publisher
def witness(extractor, host: str) -> dict:
    """Run the login and return the evidence. Writes nothing."""
    from src.crawler.authenticated_login import (
        block_ad_traffic,
        bounded_page_load_timeout,
        perform_login,
        resolve_auth_credentials,
    )
    from src.crawler.browser_status import (
        network_redirects,
        network_responses,
        request_body_fields,
    )

    bare = bare_host(host)
    auth = extractor._get_domain_auth_config(bare)
    if not auth:
        return {"ok": False, "why": f"{host} has no auth config (requires_login?)"}
    cfg = auth.get("auth_config") or {}
    creds = resolve_auth_credentials(auth.get("auth_secret_name"))
    if not creds.get("username") and not creds.get("account_id"):
        return {"ok": False, "why": "credentials could not be resolved"}

    driver = extractor.get_persistent_driver()
    trigger = cfg.get("login_trigger_selector")

    # BOTH cookie snapshots are taken standing on the publisher's own origin.
    #
    # `driver.get_cookies()` returns only what the CURRENT document's origin can
    # read. Taking `before` on the login page and `after` wherever the login
    # left the browser compares two different origins, so the diff means
    # nothing for any login that navigates away -- which is every url and SSO
    # path, i.e. all of them except a modal on the article page.
    #
    # Measured 2026-09-20, four hosts, one run each: yakimaherald and
    # union-bulletin log in through a modal on the publisher's page, stay on
    # that origin, and showed real session cookies. tdn (form, url) and
    # pendoreillerivervalley (etype) ended elsewhere and showed NONE.
    # www.spokesman.com (auth0) showed `AWSALB@myaccount.spokesman.com` -- a
    # cookie only a document on `myaccount.spokesman.com` can read, which is
    # the proof that the snapshot origin, not the site, was the variable.
    origin = f"https://{host}/" if "." in host else f"https://{bare}/"
    # Blocked for the whole witness, not just the login inside it: the origin
    # snapshots sit on the same publisher homepage, and this driver is the
    # witness's own, closed when it ends. See AD_NETWORK_PATTERNS.
    block_ad_traffic(driver)
    bounded_page_load_timeout(driver)
    t0 = time.time()
    arrived = arrive(driver, origin)
    _step("open origin", t0)
    if not arrived:
        return {"ok": False, "why": f"could not open {origin}"}
    cookies_before = first_party_cookies(_cookies(driver), bare)
    storage_before = storage_keys(driver)
    # The login control is read on the origin BOTH times too, for the same
    # reason: "the Log in link is gone" is only a signal if the two
    # observations are of the same page.
    trigger_before = _visible(driver, trigger)

    # After the `before` snapshots, so the recorder's own key is in neither.
    install_answer_recorder(driver)

    login_url = cfg.get("login_url")
    if login_url:
        t0 = time.time()
        from src.crawler import publisher_request

        publisher_request.wait(login_url)
        try:
            driver.get(login_url)
        except Exception as exc:
            _step("open login page", t0)
            return {"ok": False, "why": f"could not open {login_url}: {exc}"}
        _step("open login page", t0)
    time.sleep(float(cfg.get("modal_delay", 5)))
    try:
        driver.get_log("performance")  # drain what the page load produced
    except Exception:
        pass

    started = time.time()
    ok = perform_login(
        driver, auth_type=auth.get("auth_type"), auth_config=cfg, credentials=creds
    )
    elapsed = round(time.time() - started, 1)
    time.sleep(3)
    # The page the login left the browser on, read before the return trip.
    landing = after_submit_state(driver)

    # Drained BEFORE navigating back: get_log() consumes the buffer, and the
    # return trip's own requests would otherwise be all that is left of it.
    try:
        performance = driver.get_log("performance")
    except Exception:
        performance = []
    responses = network_responses(performance)
    # Read while the login's document is still the current one; see auth_answers.
    # The recorder's copy is read here, on whatever origin the login was made
    # from, and again after the return trip: sessionStorage is per origin.
    answers = merge_answers(
        recorded_answers(driver, bare), auth_answers(driver, performance, bare)
    )
    # Redirects are invisible to responseReceived, and the eType 302 is the only
    # thing that proves that login worked.
    redirects = network_redirects(performance)
    # Allowlisted request fields only -- the realm, never the password.
    body_fields = request_body_fields(performance)

    # Back to the origin the `before` snapshot was taken on, with retries.
    #
    # One timeout here voids the entire cookie diff, and tdn.com is the case:
    # Cloudflare-fronted, the return navigation timed out, and the run reported
    # zero session cookies -- which reads as "no session" rather than "not
    # measured". Two more attempts cost seconds and save the observation.
    _step("login", started)
    returned_to_origin = False
    t0 = time.time()
    for attempt in range(1, 4):
        if arrive(driver, origin):
            returned_to_origin = True
            break
        logger.info("return to %s failed (attempt %s of 3)", origin, attempt)
        time.sleep(2)
    _step("return to origin", t0)
    if not returned_to_origin:
        # Not fatal: report the evidence that was gathered and say the return
        # trip failed, rather than throwing away a login that may have worked.
        logger.warning("could not return to %s; the cookie diff is void", origin)
    cookies_after = first_party_cookies(_cookies(driver), bare)
    if returned_to_origin:
        answers = merge_answers(
            recorded_answers(driver, bare) + [a for a in answers if a["answer"]],
            [a for a in answers if not a["answer"]],
        )
    storage_added, storage_changed = storage_evidence(
        storage_before, storage_keys(driver) if returned_to_origin else {}
    )

    added = [k for k in cookies_after if k not in cookies_before]
    changed = [
        k
        for k in cookies_after
        if k in cookies_before and cookies_after[k] != cookies_before[k]
    ]
    added_session, added_infra = partition_evidence(added)
    changed_session, changed_infra = partition_evidence(changed)

    return {
        "ok": bool(ok),
        "host": host,
        "auth_type": auth.get("auth_type"),
        "seconds": elapsed,
        "origin": origin,
        "returned_to_origin": returned_to_origin,
        "trigger_visible_before": trigger_before,
        "trigger_visible_after": _visible(driver, trigger),
        "auth_responses": auth_responses(responses, bare),
        "auth_redirects": auth_responses(redirects, bare),
        "auth_request_fields": [
            (url[:140], fields)
            for url, fields in body_fields
            if _first_party(url, _registrable(bare))
        ][:10],
        "first_party_cookies_added": added_session,
        "first_party_cookies_changed": changed_session,
        "infrastructure_cookies": sorted(set(added_infra) | set(changed_infra)),
        "auth_answers": answers,
        "after_submit": landing,
        "storage_keys_added": storage_added,
        "storage_keys_changed": storage_changed,
    }


STORAGE_JS = """
const out = {};
for (const [label, store] of [["local", window.localStorage], ["session", window.sessionStorage]]) {
  try {
    for (let i = 0; i < store.length; i++) {
      const k = store.key(i);
      out[label + ":" + k] = "len=" + String(store.getItem(k) || "").length;
    }
  } catch (e) {}
}
return out;
"""


#: Where the in-page recorder keeps what it saw. sessionStorage, because it
#: survives the navigation a login ends with and dies with the tab.
ANSWER_KEY = "__witness_answers"

#: Records the status and body of the page's own auth-like XHR and fetch calls.
#:
#: `Network.getResponseBody` cannot do this job. Chrome drops a response body
#: with the document that requested it, and a login's last act is to navigate:
#: on www.examiner.net both the login page and `croad-auth/login` came back
#: "body no longer available". So the answer is copied inside the page, at the
#: moment it arrives. The body goes no further than this browser: it is
#: summarised by `answer_summary` (key names and verdict fields) and removed.
HOOK_JS = """
(() => {
  if (window.__witnessHooked) { return; }
  window.__witnessHooked = true;
  const KEY = "__witness_answers";
  const WANT = /login|signin|sign_in|auth|session|token|account|user/i;
  const ASSET = /\\.(js|css|png|gif|jpe?g|svg|woff2?|ico|mp4)(\\?|$)/i;
  const keep = (url, status, body) => {
    try {
      if (!WANT.test(url) || ASSET.test(url)) { return; }
      const seen = JSON.parse(sessionStorage.getItem(KEY) || "[]");
      if (seen.length >= 10) { return; }
      seen.push({url: String(url), status: status, body: String(body || "").slice(0, 20000)});
      sessionStorage.setItem(KEY, JSON.stringify(seen));
    } catch (e) {}
  };
  try {
    const realFetch = window.fetch;
    if (realFetch) {
      window.fetch = function (...args) {
        const sent = realFetch.apply(this, args);
        try {
          sent.then((res) => {
            const url = res.url || String((args[0] && args[0].url) || args[0]);
            res.clone().text().then((t) => keep(url, res.status, t)).catch(() => {});
          }).catch(() => {});
        } catch (e) {}
        return sent;
      };
    }
  } catch (e) {}
  try {
    const realOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url, ...rest) {
      this.addEventListener("load", () => {
        let body = "";
        try { body = this.responseType === "" || this.responseType === "text" ? this.responseText : JSON.stringify(this.response); } catch (e) {}
        keep(this.responseURL || url, this.status, body);
      });
      return realOpen.call(this, method, url, ...rest);
    };
  } catch (e) {}
})();
"""


def install_answer_recorder(driver) -> bool:
    """Record auth answers in every document from here on, this one included."""
    installed = False
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument", {"source": HOOK_JS}
        )
        installed = True
    except Exception:
        pass
    try:
        # A modal login never loads a new document, so the current one is hooked
        # too. The guard in HOOK_JS makes the second arrival a no-op.
        driver.execute_script(HOOK_JS)
        installed = True
    except Exception:
        pass
    return installed


def recorded_answers(driver, site: str) -> list[dict]:
    """Take what the recorder saw in the CURRENT origin, summarised, and clear it.

    sessionStorage is per origin, so this is called where the login was made and
    again on the publisher's origin. The stored bodies are removed as they are
    read and only `answer_summary` of each leaves this function.
    """
    from src.crawler.browser_status import answer_summary

    try:
        raw = driver.execute_script(
            "const v = sessionStorage.getItem(arguments[0]);"
            "sessionStorage.removeItem(arguments[0]); return v;",
            ANSWER_KEY,
        )
    except Exception:
        return []
    try:
        seen = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return []
    label = _registrable(site)
    out: list[dict] = []
    for item in seen if isinstance(seen, list) else []:
        url = str((item or {}).get("url") or "")
        if not url or not _first_party(url, label):
            continue
        summary = answer_summary(item.get("body"))
        if summary.get("type") != "json":
            # A login page answering with HTML says nothing a status does not.
            continue
        out.append({"status": item.get("status"), "url": url[:140], "answer": summary})
    return out


def merge_answers(recorded: list[dict], from_cdp: list[dict]) -> list[dict]:
    """In-page answers first; a CDP entry only where the page recorded nothing."""
    have: set[str] = set()
    merged: list[dict] = []
    for item in list(recorded) + list(from_cdp):
        if item["url"] not in have:
            merged.append(item)
            have.add(item["url"])
    return merged[:10]


AFTER_SUBMIT_JS = """
const vis = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
const errors = [...document.querySelectorAll(arguments[0])]
  .filter(vis)
  .map((el) => (el.innerText || "").trim())
  .filter((t) => t && t.length < 400)
  .slice(0, 3);
return {
  host: location.host,
  path: location.pathname,
  password_field_visible: [...document.querySelectorAll("input[type=password]")].some(vis),
  errors: errors,
};
"""

#: Where a login form's refusal is usually written. Generic markup conventions
#: (Bootstrap, Drupal, WordPress, Rails), not publishers.
ERROR_SELECTORS = (
    ".error, .errors, .alert-danger, .alert-error, .alert-warning, .login-error, "
    ".form-error, .invalid-feedback, .messages--error, .message-error, "
    ".error-message, .errormsg, .flash-error, #login_error, [role=alert]"
)

_EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def after_submit_state(driver) -> dict:
    """What the page the login landed on shows. Read before leaving it.

    A plain HTML form has no auth call to read: the answer IS the next document.
    mexicoledger.com (Creative Circle) posts to `/login.html?action=login` and
    gets 200 back whether the password was right or wrong, so the status, the
    in-page recorder and the redirect list all say nothing. What differs is the
    page: a refusal re-renders the login form, usually with an error beside it.
    Reported as a visible password field (yes/no) and the text of visible error
    elements, emails masked -- never the page.
    """
    try:
        got = driver.execute_script(AFTER_SUBMIT_JS, ERROR_SELECTORS) or {}
    except Exception:
        return {}
    if not isinstance(got, dict):
        return {}
    return {
        "host": str(got.get("host") or ""),
        "path": str(got.get("path") or "")[:140],
        "password_field_visible": bool(got.get("password_field_visible")),
        "errors": [
            _EMAIL_IN_TEXT.sub("<email>", " ".join(str(t).split()))[:160]
            for t in (got.get("errors") or [])[:3]
        ],
    }


def form_was_refused(state: dict | None) -> bool:
    """True when the landing page still shows the login form AND an error."""
    return bool(state and state.get("password_field_visible") and state.get("errors"))


def storage_keys(driver) -> dict[str, str]:
    """`local:<key>` / `session:<key>` -> a length-only fingerprint. Never a value.

    A session does not have to be a cookie. www.examiner.net (CherryRoad) is the
    case: its auth call answered 200 and the cookie diff showed an advertising
    cookie and nothing else, which is what a token kept in web storage looks
    like from the cookie jar. Read on the publisher's origin both times, for the
    reason the cookies are.
    """
    try:
        found = driver.execute_script(STORAGE_JS) or {}
    except Exception:
        return {}
    return {str(k): str(v) for k, v in found.items()}


def storage_evidence(
    before: dict[str, str], after: dict[str, str]
) -> tuple[list[str], list[str]]:
    """(added, changed) storage keys with analytics and ad-vendor keys dropped."""
    from src.crawler.authenticated_login import NOT_A_SESSION_COOKIE

    def kept(key: str) -> bool:
        name = key.split(":", 1)[-1]
        if not name or name == ANSWER_KEY:
            return False
        return not (
            NOISE.match(name) or INFRA.match(name) or NOT_A_SESSION_COOKIE.match(name)
        )

    added = sorted(k for k in after if k not in before and kept(k))
    changed = sorted(
        k for k in after if k in before and after[k] != before[k] and kept(k)
    )
    return added, changed


def auth_answers(driver, performance: list[dict], site: str) -> list[dict]:
    """What each first-party auth response SAID. Key names and verdict fields.

    Must run before the browser navigates again: Chrome drops a response body
    with the document that requested it.
    """
    from src.crawler.browser_status import answer_summary, auth_response_ids

    label = _registrable(site)
    out: list[dict] = []
    for request_id, code, url in auth_response_ids(performance):
        if not AUTH_LIKE.search(url) or ASSET.search(url):
            continue
        if not _first_party(url, label):
            continue
        try:
            got = driver.execute_cdp_cmd(
                "Network.getResponseBody", {"requestId": request_id}
            )
        except Exception:
            out.append({"status": code, "url": url[:140], "answer": None})
            continue
        if (got or {}).get("base64Encoded"):
            summary = {"type": "binary"}
        else:
            summary = answer_summary((got or {}).get("body"))
        if summary.get("type") == "json":
            out.append({"status": code, "url": url[:140], "answer": summary})
        if len(out) >= 8:
            break
    return out


def answer_refuses(answers: list[dict]) -> bool:
    """True when an auth response's own verdict field says the login failed."""
    for item in answers or []:
        said = ((item.get("answer") or {}).get("said")) or {}
        for key, value in said.items():
            leaf = key.split(".")[-1]
            if (
                leaf
                in (
                    "success",
                    "ok",
                    "valid",
                    "authenticated",
                    "logged_in",
                    "loggedIn",
                    "isLoggedIn",
                )
                and value is False
            ):
                return True
            if leaf in ("error", "errors") and value not in (None, False, "", [], 0):
                return True
    return False


def _cookies(driver) -> list[dict]:
    try:
        return driver.get_cookies() or []
    except Exception:
        return []


RECORD_SQL = (
    "UPDATE sources SET "
    "auth_config = (coalesce(auth_config::jsonb, '{}'::jsonb) "
    "  || jsonb_build_object('witnessed', CAST(:witnessed AS jsonb)))::json, "
    "login_path = coalesce(:path, login_path), "
    "auth_last_failed_at = NULL, auth_failure_reason = NULL "
    "WHERE requires_login AND host_norm IN (:host, :www_host, :bare_host)"
)


def record(session, host: str, evidence: dict, path: str | None) -> None:
    """Store the witnessed login. Names, URLs and statuses only."""
    from sqlalchemy import text

    witnessed = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "auth_responses": evidence.get("auth_responses"),
        "trigger_visible_before": evidence.get("trigger_visible_before"),
        "trigger_visible_after": evidence.get("trigger_visible_after"),
        "first_party_cookies_added": evidence.get("first_party_cookies_added"),
        "first_party_cookies_changed": evidence.get("first_party_cookies_changed"),
        "infrastructure_cookies": evidence.get("infrastructure_cookies"),
        "auth_redirects": evidence.get("auth_redirects"),
        # Allowlisted request fields. The realm is stored because a later token
        # grant needs it and it cannot be guessed per tenant; no credential is
        # here, by construction of BODY_FIELDS_WORTH_READING.
        "auth_request_fields": evidence.get("auth_request_fields"),
        # Which origin the cookie diff was taken on, so a stored witness can be
        # read later without assuming it was same-origin. The 2026-09-20 records
        # predate the fix and carry neither key.
        "origin": evidence.get("origin"),
        "seconds": evidence.get("seconds"),
        # What the auth call said (key names and verdict fields, never a token)
        # and which web-storage keys the login wrote (names only).
        "auth_answers": evidence.get("auth_answers"),
        # The landing page after the submit: where, whether the login form is
        # still showing, and any error text beside it.
        "after_submit": evidence.get("after_submit"),
        "storage_keys_added": evidence.get("storage_keys_added"),
        "storage_keys_changed": evidence.get("storage_keys_changed"),
    }
    session.execute(
        text(RECORD_SQL),
        {
            "witnessed": json.dumps(witnessed),
            "path": path,
            "host": host,
            "www_host": f"www.{bare_host(host)}",
            "bare_host": bare_host(host),
        },
    )
    session.commit()


def print_what_the_site_said(evidence: dict) -> None:
    """The auth call's answer and the landing page, for a pass and a refusal."""
    for item in evidence.get("auth_answers") or []:
        answer = item.get("answer")
        if answer is None:
            print(f"  answer  {item['url']}: body no longer available")
        else:
            print(
                f"  answer  {item['url']}: said={answer.get('said')} "
                f"keys={answer.get('keys')}"
            )
    if answer_refuses(evidence.get("auth_answers") or []):
        print(
            "  WARNING: an auth response's own verdict field reports a failure -- "
            "the status code alone is not a login. Do not record this."
        )
    landing = evidence.get("after_submit") or {}
    if landing:
        print(
            f"  after submit: on {landing.get('host')}{landing.get('path')}  "
            f"password field visible: {landing.get('password_field_visible')}  "
            f"errors shown: {landing.get('errors')}"
        )
    if form_was_refused(landing):
        print(
            "  WARNING: the page the form returned still shows the login form "
            "with an error beside it. Do not record this."
        )


def handle_validate_login_command(args: argparse.Namespace) -> int:
    from src.crawler import ContentExtractor
    from src.models.database import DatabaseManager

    extractor = ContentExtractor()
    try:
        evidence = witness(extractor, args.host)
    finally:
        try:
            extractor.close_persistent_driver()
        except Exception:
            pass

    if not evidence.get("ok"):
        print(f"NOT LOGGED IN  {args.host}")
        print(f"  {evidence.get('why', 'the mechanism did not confirm a session')}")
        for k in (
            "auth_responses",
            "trigger_visible_before",
            "trigger_visible_after",
            "first_party_cookies_added",
            "first_party_cookies_changed",
        ):
            if k in evidence:
                print(f"  {k}: {evidence[k]}")
        # Why it failed is on the page and in the auth call, and a refusal is
        # exactly when it is needed: hipaperclips.com answered NOT LOGGED IN on
        # 2026-12-05 and the WordPress error beside the form was never printed.
        print_what_the_site_said(evidence)
        return 1

    print(f"LOGGED IN  {args.host}  ({evidence['auth_type']}, {evidence['seconds']}s)")
    for code, url in evidence["auth_responses"]:
        print(f"  {code}  {url}")
    print_what_the_site_said(evidence)
    for code, url in evidence.get("auth_redirects") or []:
        # A 3xx never appears in the response log; this is where the eType proof
        # lives -- POST /account/etype-login answering 302.
        print(f"  {code}  {url}   (redirect)")
    for url, fields in evidence.get("auth_request_fields") or []:
        shown = " ".join(f"{k}={v}" for k, v in sorted(fields.items()))
        print(f"  sent  {shown}   -> {url}")
    print(
        f"  login control visible: {evidence['trigger_visible_before']} -> "
        f"{evidence['trigger_visible_after']}"
    )
    print(f"  session cookies added:   {evidence['first_party_cookies_added']}")
    print(f"  session cookies changed: {evidence['first_party_cookies_changed']}")
    print(f"  browser storage added:   {evidence.get('storage_keys_added') or []}")
    print(f"  browser storage changed: {evidence.get('storage_keys_changed') or []}")
    if evidence.get("infrastructure_cookies"):
        print(f"  infrastructure (NOT evidence): {evidence['infrastructure_cookies']}")
    if not evidence.get("returned_to_origin", True):
        print(
            f"  WARNING: could not return to {evidence.get('origin')} -- the cookie "
            "diff compares two origins and proves nothing"
        )
    if not (
        evidence["first_party_cookies_added"]
        or evidence["first_party_cookies_changed"]
        or evidence["trigger_visible_after"] is False
        # A redirect or an auth exchange is evidence in its own right, and for
        # eType it is the ONLY evidence: its session cookie exists before the
        # login and the server upgrades it in place, so no cookie diff can ever
        # show anything. Firing the note anyway would tell an operator not to
        # record a login that was in fact proven.
        or evidence.get("auth_redirects")
        or evidence.get("auth_responses")
    ):
        # The mechanism said yes and nothing observable changed on the
        # publisher's own origin. That is the case a verifier must not pass:
        # `etype` returns True having confirmed only that a form submitted.
        print(
            "  NOTE: the mechanism confirmed a session but nothing changed on "
            f"{evidence.get('origin')} -- no session cookie, no control flip. "
            "Do not record this as witnessed without a second signal."
        )

    if args.record:
        with DatabaseManager().get_session() as session:
            record(session, args.host, evidence, args.path)
        print("  recorded to auth_config.witnessed; auth_last_failed_at cleared")
    else:
        print("  (not recorded -- pass --record to store this as the witnessed login)")
    return 0
