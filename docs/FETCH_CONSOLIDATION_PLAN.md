# Fetch consolidation plan

Written 2026-12-06 from two read-only audits of the fetch paths. Line numbers
are as of `ea89b12e`.

## Goal

A logged-in fetch and an anonymous fetch differ in two ways and no others:

1. the logged-in fetch signs in first;
2. the logged-in fetch never makes an anonymous request.

Everything else — pause, proxy choice, outcome recording, failover, the checks
a fetched page must pass — has one implementation, used by every transport and
by the login check.

The review queues follow the same rule: a queue selects on what the pipeline
recorded and holds no test of its own.

## Why

Each of these was found on 2026-12-06 in production, and each exists because a
rule was implemented in one path and not the others.

| Observed | Cause |
|---|---|
| A logged-in pass set to 90–180 s fetched three stories 4–5 s apart | `INTER_REQUEST_*` reached no code on the browser path |
| Two logins witnessed the day before failed twice each | The assigned proxy was unreachable; only an HTTP 403 triggered failover |
| The login check had passed those two sites | `validate-login` has one proxy; the fetch has two |
| A housekeeping re-fetch started no browser | Its fetch step was a copy of the pipeline step, missing 17 settings |
| 433 syndicated stories and 133 obituaries waited for a reviewer | Content-type rules run once at extraction; the queue had rules of its own |

## Current state

### Pause between requests

| Path | Implementation | Source of the numbers | Honors `INTER_REQUEST_*` |
|---|---|---|---|
| HTTP session | `_apply_rate_limit`, `crawler/__init__.py:1689` | Bot-sensitivity table | No |
| HTTP session, production image | Returns at `:1343` before the pause when a fingerprint profile is loaded | — | No pause at all (from code; not measured at runtime) |
| Browser story fetch and login attempt | `_pace_browser_request`, `:2310` | `INTER_REQUEST_MIN/MAX` | Yes |
| Browser retries, 403 re-navigation, driver-reset re-navigation | None | — | — |
| tls_client / unblock rung and its alternate-proxy retry | None | — | — |
| AMP candidates after the first | None | — | — |
| `validate-login` | None; loads the login page twice | — | — |
| Discovery | `delay` between sources only, `discovery.py:4249` | Constant 2.0 | No |

Two clocks exist, keyed differently: HTTP by `netloc`, browser by bare host.

### Proxy choice, outcome and failover

| Path | Asks the router | Records unreachable proxy | Fails over on |
|---|---|---|---|
| HTTP session | Once per domain until forgotten | Yes, but keeps the same session | Never within the call |
| Unblock rung | Every call | Yes | Any challenge |
| Browser (relay) | Once per publisher per browser session | Yes (`proxy_relay.upstream_unreachable`) | 403; unreachable |
| Discovery | Every fetch | Yes | 403, 406, 429, 451 |
| URL verification | Every URL | After all retries | Never |
| `discover_with_proxy_scraping`, `newspaper.build` | Never (static proxy) | No | Never |

The same status is read four ways: 429 is ignored (HTTP), a failure (browser),
a failure with failover (discovery), a failure after retries (verification).
404 is a proxy failure in two paths, a success in one, nothing in two. The
router's health is per (proxy, publisher); it has no state for "this proxy is
down for everyone", so every publisher discovers a dead proxy separately.

### Login

Two drivers of a login exist: `_ensure_authenticated` (`:2352`) and
`validate_login.witness`. They differ in pacing, attempts, failure recording,
navigation before the form, page-load timeout and proxy configuration. After a
mid-run re-login the browser is not returned to the story (`:7170`), and the
`session_lapsed` / `session_got_no_story` flags are set and read by nothing
that runs afterwards.

### Checks on a fetched page

The parsers are shared (`_parse_the_page_in_hand`). The checks around them are
not: the dead-URL cache, status handling and the capture gate are HTTP only;
the interstitial check, PDF check and session checks are browser only. The
batch loop reads `content["http_status"]`, a key the crawler writes only under
`metadata`, and matches "Rate limited" against messages that say "is rate
limited". A refused login and a PDF both count as domain failures.

### Review queues

| Queue case | Queue's own rule | Pipeline's record it should read |
|---|---|---|
| Obituaries that read as stories | Sentence-shaped headline | Detector evidence (done for `url`, datadesk #513) |
| Not an article | Its own doubt score | Furniture check and gate verdict |
| Wire exclusions | "No recorded evidence", "byline names a service" | Detector result and patterns |
| Any case | Listed stories already being re-fetched | `pipeline_rework`, link at `refetch` (datadesk #515) |

## Target

One module, `src/crawler/publisher_request.py`, that every outbound request to
a publisher passes through:

| Function | Replaces |
|---|---|
| `wait(host)` | `_apply_rate_limit`, `_pace_browser_request`, discovery's delays. One clock per bare host; numbers from the run's settings, with the sensitivity table able to lengthen, never shorten |
| `route(host)` | The six ways the router is asked. Returns the proxy for this request |
| `record(host, proxy, outcome)` | The nine reporting sites. `outcome` is one of `ok`, `blocked`, `unreachable`, `not_found`, `error`, from a single status table |
| `next_route(host, outcome)` | The five failover implementations. `unreachable` and `blocked` move to the other proxy once per publisher per run |

The router gains a proxy-level health record so an unreachable proxy stops
being chosen for every publisher. `proxy_relay`'s own failover then becomes a
caller of `next_route` and its session-level switch is removed.

One login routine (`_ensure_authenticated`) used by the fetch and by
`validate-login`, which keeps only its evidence gathering.

One sequence of page checks applied to a captured page whichever transport
captured it.

## Sequence

**PR 1 was reverted on 2026-12-06.** The work queue already limits how often a
site is asked (3 stories per hand-out, a 60-second cooldown before the site is
handed out again, the batch sleep, back-off after a block). A 90-180 s pause
between the stories of one hand-out, on a worker that fetches one site at a
time, stalled it: the logged-in housekeeping pass fell to about 25 stories an
hour. Politeness stays at the queue. `INTER_REQUEST_MIN/MAX` are read and not
applied, as before PR 1.

One PR each, in this order. Each leaves production working if the next is
never merged.

| PR | Scope | Verified by |
|---|---|---|
| 1 | `wait(host)`. One clock, called by the HTTP session (before the fingerprint early return), tls rung, AMP, browser fetch and every re-navigation, login, `validate-login`, discovery fetches | Log timestamps of one housekeeping run: no two requests to a host closer than the setting, on either pass |
| 2 | `record` and the status table. Every path reports through it; the router gains proxy-level health | Stop the test proxy: the next request to any publisher goes to the other one, and the router shows the proxy down |
| 3 | `route` and `next_route`. Remove the relay's session switch, the HTTP session's cached choice, discovery's and the unblock rung's retries. `validate-login` receives `MIZZOU_SQUID_PROXY_URL` | The same test, per transport |
| 4 | Login. `validate-login` calls `_ensure_authenticated`; a re-login returns to the story; the lapse and no-story flags decide the outcome | A session expired mid-run: the story is fetched again or left owing, never parsed from the login page |
| 5 | Page checks. One ordered list for both transports; fix the `http_status` key and the "rate limited" match; a refusal and a PDF are not domain failures | Fixture pages through both transports give the same verdict |
| 6 | Review queues (datadesk). Each case selects on the pipeline's record; the doubt score and wire tests are removed or moved into the detector | Queue counts before and after; every removed row is one the pipeline now settles |
| 7 | Remove dead settings and duplicate phrase lists (`UNBLOCK_RATE_LIMIT_SECONDS`, `base_delay`, `max_backoff`, four challenge lists) | — |

## Effects to expect

- PR 1 slows anonymous HTTP fetching to the configured 5–15 s per publisher.
  That is the stated setting and is not what runs today.
- PR 3 changes which proxy some publishers leave through while the campus
  proxy is down; when it returns they go back to their assigned one.
- PR 6 shrinks the queues. A story the rules cannot settle still appears.

## Not in scope

- The batch count per housekeeping run (8 batches of at most 3 stories), which
  limits re-fetch throughput to about 14–24 logged-in stories a run.
- Sequential browser fetching: a wait for one publisher holds the whole batch.
- The campus proxy's tunnel itself.
