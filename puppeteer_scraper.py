#!/usr/bin/env python3
"""
montblanc-scraper — pyppeteer edition (secondary engine)
========================================================

The same scrape as playwright_scraper.py, driven through pyppeteer. It must
agree with its twins on exit codes, run status, and whether a run crashes or
spends money — the decisions that determine all three live in page_flow.py
and output_writer.finish_run(), so this file is browser plumbing and nothing
else.

    --mode category   (default)  /{locale}/{category-path}?start=N&sz=24
    --mode search                /{locale}/search?q=…&start=N&sz=24
    --mode product               one /{locale}/{slug}-MB{id}.html page,
                                 emitted as one row PER VARIANT

See playwright_scraper.py's header for what is different about this site —
the ungated datacenter access, the edge refusal that is a connection reset
rather than a page, the `ProductGroup` on detail pages, and the merchandised
default ordering this repo deliberately overrides.

Two things to know before choosing this engine:

  * **pyppeteer is effectively unmaintained** and its own README points at
    Playwright. It is here for parity, and for anyone who already has it.
  * **No --concurrency.** The Playwright engine is the one that fetches pages
    in parallel; the flag is accepted here and reported as ignored rather
    than silently doing nothing.

Unlike the Selenium engine, this one CAN authenticate a remote CDP endpoint
(`browserWSEndpoint` takes a full `ws://user:pass@host:port`) and a proxy
(`page.authenticate`).

Usage
-----
    python puppeteer_scraper.py \\
        --url "https://www.montblanc.com/en-us/writing-instruments" --pages 3

Requires: pip install -r requirements.txt -r requirements-puppeteer.txt
          (pyppeteer downloads its own Chromium on first run)
"""

import argparse
import asyncio
import concurrent.futures
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urlparse, urljoin, parse_qsl

# At module level, deliberately, and not inside the launch path where it
# started out. The offline suite guards `import puppeteer_scraper` behind
# try/except ImportError and REPORTS the skip, and CI's engine-smoke job fails
# on any reported skip — that whole mechanism only works if importing this
# module actually requires the driver. With the import hidden inside
# _Session.open(), the module imported cleanly with no pyppeteer installed at
# all, the group never skipped, and CI could not have noticed a broken import.
# It also let CI install pyppeteer 0.0.25 (a stub, resolved from an unpinned
# `pip install pyppeteer`) without anything failing, because nothing ever
# imported it.
from pyppeteer import launch, connect

from captcha_solver import (detect_recaptcha_v3, detect_recaptcha_in_page,
                            reconcile_detections, solve_recaptcha,
                            CaptchaUnsolvable, INJECT_TOKEN_JS)
from product_parser import (DEFAULT_LOCALE, DEFAULT_SORT, PAGE_SIZE, SORTS,
                            category_from_url, category_url,
                            detect_bot_challenge, is_product_url,
                            is_supported_url, locale_from_url,
                            locale_is_known, page_url, pages_available,
                            parse_listing, tiles_belong_elsewhere, parse_product_detail,
                            parse_products, product_link_count,
                            references_own_assets, search_url,
                            total_results)
from output_writer import (dedupe_by_key, finish_run, EXIT_API_ERROR,
                           SOURCE_DEFAULT)
import page_flow
from page_flow import MIN_CARD_MATCHES
from proxy_pool import (from_args as proxy_pool_from_args, mask, ROTATE_MODES,
                        ProxyError, split_credentials)
import env_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("puppeteer_scraper")

ITEM_LINK_SELECTOR = page_flow.READY_SELECTOR_LISTING

# The share of rows that must carry the columns Montblanc populates on every
# listing row. Measured over 192 listing rows on four categories
# (2026-09-17): title, url, sku, currency and image_url on 192 of 192.
#
# Deliberately NOT here: `price`, genuinely absent from the JSON-LD on 14 of
# those rows (the range-priced variant groups, recovered from the DOM), and
# `size`, a watch/belt attribute present on 12%.
CORE_FIELD_FLOOR = 99
CORE_FIELDS = ("title", "url", "sku", "currency")

# `image_url` is REPORTED but deliberately NOT floored, and that is a
# measurement rather than a shrug. Montblanc's ItemList can name a product
# whose grid tile the page does not render at all, and such an entry carries
# `"image": null` and `"brand": null` in the JSON-LD too — so there is
# nothing anywhere on the page to read. Measured on a live 4-page run:
# 1 row of 92 (MB127852M), which is under a 99% floor and is CORRECT DATA.
# A floor that fires on healthy pages teaches the reader to ignore floors.

# The share of rows that must carry a usable price. Both `jsonld` and
# `dom_range` count, so this fires on a parsing break rather than on the
# site's own variety.
PRICE_COVERAGE_FLOOR = 95

# A page holding less than this share of the page size is reported as thin.
# The size is the site's own `sz`, so the only legitimately short page is the
# last one of a listing.
THIN_PAGE_SHARE = 0.6


# Every await in this file goes through the bridge below with a timeout, so a
# hung remote call ends the operation instead of the run. pyppeteer provides
# no connect timeout of its own and its page methods' `timeout` option does
# not cover a browser that has stopped answering at all.
DEFAULT_OP_TIMEOUT = 120
CONNECT_TIMEOUT = 30


class _AsyncBridge:
    """Runs pyppeteer's coroutines on a private event loop, synchronously.

    Exists so this engine can reuse page_flow.py unchanged. That module holds
    the policy all three engines must share (how long to wait for
    challenge, when to scroll, when only a fresh session helps) and it is
    written against plain synchronous callables — which is the right shape for
    two of the three drivers. Bridging here keeps the policy in one place
    rather than growing an async copy of it that would drift.

    The second benefit is the one the family's rules actually require: every
    call gets an explicit, enforced timeout. `.result(timeout)` returns
    control even when the browser never answers, which is not something
    pyppeteer's own API offers.
    """

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, daemon=True,
                                        name="pyppeteer-loop")
        self._thread.start()

    def _serve(self):
        asyncio.set_event_loop(self.loop)
        # pyppeteer leaves CDP calls in flight when a browser closes, and the
        # loop then logs each one as "Future exception was never retrieved:
        # NetworkError('Protocol error Target.sendMessageToTarget: Target
        # closed.')" — at ERROR level, AFTER a successful run has printed its
        # results. Five of those under a "Saved 48 products" line read as a
        # failed run. Only that shape is swallowed; anything else still gets
        # the default handler, because silencing the loop wholesale would hide
        # real faults.
        self.loop.set_exception_handler(self._on_loop_exception)
        self.loop.run_forever()

    @staticmethod
    def _on_loop_exception(loop, context):
        # BOTH, not one or the other. asyncio puts its own words in
        # `message` ("Future exception was never retrieved") and the library's
        # in `exception` (a NetworkError about a closed CDP session), and an
        # `or` between them looks at the exception and never sees the message
        # — which is why these kept printing after they were "handled".
        message = " | ".join(
            str(context.get(k)) for k in ("exception", "message")
            if context.get(k))
        if any(m in message for m in (
                "Target closed", "Connection closed",
                # asyncio's own words when the loop stops with work in
                # flight. Emitted after a successful run; see close().
                "Task was destroyed but it is pending",
                "Future exception was never retrieved",
                # A CDP message addressed to a session that has gone away.
                # Routine over a remote browser: three of six captures of
                # this site had their target closed mid-scroll and succeeded
                # on the next attempt.
                "No session with given id",
                "Event loop is closed")):
            logger.debug("Ignoring teardown noise from pyppeteer: %s", message)
            return
        loop.default_exception_handler(context)

    def run(self, coro, timeout: Optional[float] = DEFAULT_OP_TIMEOUT):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError(
                f"pyppeteer call did not return within {timeout}s")

    def close(self):
        """Stop the loop, CANCELLING whatever it still has in flight.

        Stopping the loop outright leaves pyppeteer's own background tasks
        pending — its websocket reader and keepalive — and asyncio then prints
        "Task was destroyed but it is pending!" plus a traceback for each of
        them. That happens AFTER the output has been written, so the run is
        fine and the log looks like a crash. Four tracebacks under a
        successful run is how a reader learns to ignore the log.

        Cancelling first is the fix, and it has to happen ON the loop thread —
        `call_soon_threadsafe` is what gets it there.
        """
        def _cancel_and_stop():
            pending = [t for t in asyncio.all_tasks(self.loop)
                       if t is not asyncio.current_task(self.loop)]
            for task in pending:
                task.cancel()
            if pending:
                logger.debug("Cancelled %d pending pyppeteer task(s) on "
                             "teardown.", len(pending))
            self.loop.stop()

        self.loop.call_soon_threadsafe(_cancel_and_stop)
        self._thread.join(timeout=5)


@dataclass
class PageOutcome:
    """What one page produced. Mirrors playwright_scraper.PageOutcome."""
    page_num: int
    url: str
    final_url: Optional[str] = None
    products: List = field(default_factory=list)
    blocked_by: Optional[str] = None
    load_failed: bool = False
    state: Optional[str] = None
    # Montblanc's OWN arithmetic: the `result-count` printed above the grid
    # and how many pages the site will serve. These are what pages are
    # planned from.
    total_available: Optional[int] = None
    pages_available: Optional[int] = None
    # The CATEGORY'S OWN DEFAULT ordering, not what the site applied (it
    # does not publish that). See product_parser.default_sort_rule.
    sort_applied: Optional[str] = None

    @property
    def ok(self) -> bool:
        """Whether this page produced a trustworthy answer.

        `parse_failed` counts as NOT ok, and that is a fix rather than a
        tightening. The state was being set on every page and consulted on
        PAGE 1 ONLY, so the identical fault reported:

            page 1   stop_reason 'parser_found_nothing'  -> not complete
            page 2+  0 rows -> no fresh skus -> 'no_new_products' -> COMPLETE

        — a run that logged "failure in THIS parser" and then exited 0 saying
        the catalogue had ended. Putting it here means the sequential loop,
        the concurrent workers and the page-1 branch all see it through the
        one predicate they already share, instead of three places having to
        remember it separately.
        """
        return (not self.load_failed
                and self.blocked_by is None
                and self.state not in ("parse_failed", "not_found"))


# Every `scheme://user:pass@` in a string, however many times it occurs.
# Matching globally rather than once is the point: a driver's connection
# error can repeat the endpoint several times (the message plus a call log),
# so a masker that handled only the first occurrence would print the password
# the other times and look like it was working.
_CREDENTIALS_IN_URL_RE = re.compile(r"([a-z][a-z0-9+.\-]*://)[^\s/@]+:[^\s/@]+@",
                                    re.IGNORECASE)


def _mask_credentials(text: str) -> str:
    """`text` with any username:password in an embedded URL replaced.

    Takes arbitrary text, not just a URL, because the strings that most need
    this are exception messages with a URL inside them. The host and port are
    KEPT — which endpoint or exit a run used is the useful half of the line
    and is not the secret.
    """
    return _CREDENTIALS_IN_URL_RE.sub(r"\1***:***@", text or "")


def _chrome_ua(version: str) -> str:
    """A desktop-Chrome UA naming the browser's OWN real version.

    Not a hardcoded number: it drifts the moment a newer Chromium ships, and
    claiming an older Chrome than the JS engine and TLS handshake report is
    itself a mismatch a fingerprinter can key on. pyppeteer's
    `browser.version()` returns "HeadlessChrome/115.0.0.0"; the marketing
    part is what a real Chrome would send.
    """
    number = version.split("/")[-1] if "/" in version else version
    return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{number} Safari/537.36")


class _Session:
    """One pyppeteer browser + page, relaunchable onto a different exit.

    Same contract as the Playwright engine's _BrowserSession, including the
    rule that a rotation means a genuinely FRESH browser: cookies a bot
    manager issued against one exit, replayed from another, are a stronger
    signal than either address alone, so the cookie jar goes with the exit.
    """

    def __init__(self, bridge: _AsyncBridge, args, pool):
        self.bridge, self.args, self.pool = bridge, args, pool
        self.remote = bool(args.cdp_endpoint)
        self.browser = self.page = None

    def open(self):
        if self.remote:
            logger.info("Connecting to an existing browser over CDP: %s",
                        _mask_credentials(self.args.cdp_endpoint))
            # pyppeteer's browserWSEndpoint takes the full ws://user:pass@host
            # form and authenticates on the WebSocket upgrade, so an
            # authenticated Scraping Browser endpoint works here — unlike
            # Selenium's debuggerAddress, which has nowhere to put a password.
            try:
                self.browser = self.bridge.run(
                    connect(browserWSEndpoint=self.args.cdp_endpoint,
                            ignoreHTTPSErrors=True), timeout=CONNECT_TIMEOUT)
            except Exception as e:  # noqa: BLE001 — see below
                # The websockets library raises InvalidStatusCode here, and
                # its message is just "server rejected WebSocket connection:
                # HTTP 500" — which names neither the endpoint nor the
                # reason, and matched none of the patterns __main__ uses to
                # map a remote failure onto exit 5. A live profile run
                # therefore died with a raw traceback and exit 1, telling a
                # harness to go looking for a bug in this code when the real
                # answer is "wait, or use a different pid".
                #
                # Re-raised with the endpoint MASKED and the meaning spelled
                # out. HTTP 500 from cb.2captcha.com is overwhelmingly
                # `profile_locked`: a Scraping Browser profile allows ONE live
                # connection, and the run before this one may still hold it.
                raise RuntimeError(
                    "could not connect to --cdp-endpoint %s: %s\n"
                    "A Scraping Browser profile allows ONE live connection at "
                    "a time, so an HTTP 500 here usually means another run "
                    "still holds this `pid`. Wait for it to finish, or use a "
                    "different pid."
                    % (_mask_credentials(self.args.cdp_endpoint),
                       _mask_credentials(str(e)))) from None
            self.page = self.bridge.run(self.browser.newPage())
            return self

        # --lang really applies the locale rather than accepting the flag
        # and ignoring it. It does NOT decide which market is read — that
        # searched; that is find_country in the URL.
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage",
                       f"--lang={self.args.locale}"]
        launch_kwargs = {}
        if self.args.chromium_path:
            launch_kwargs["executablePath"] = self.args.chromium_path
            logger.info("Using the Chromium at %s instead of pyppeteer's own.",
                        self.args.chromium_path)
        credentials = None
        if self.pool:
            exit_url = self.pool.current
            # Credentials go through page.authenticate(), never onto the
            # command line: --proxy-server= becomes part of the browser's
            # argv, readable by anything that can run `ps`.
            scrubbed, credentials = split_credentials(exit_url)
            launch_args.append(f"--proxy-server={scrubbed}")
            logger.info("Using proxy exit %s", mask(exit_url))

        # handleSIGINT/TERM/HUP off, and not for tidiness: pyppeteer installs
        # signal handlers inside launch(), and `signal.signal` raises
        # "signal only works in main thread of the main interpreter" because
        # the event loop here lives on a worker thread. Teardown is handled by
        # _Session.close() in scrape()'s finally block instead, so nothing is
        # lost — the browser is still closed on both success and failure.
        self.browser = self.bridge.run(
            launch(headless=self.args.headless, args=launch_args,
                   ignoreHTTPSErrors=True, handleSIGINT=False,
                   handleSIGTERM=False, handleSIGHUP=False, **launch_kwargs),
            timeout=CONNECT_TIMEOUT * 2)
        self.page = self.bridge.run(self.browser.newPage())
        version = self.bridge.run(self.browser.version())
        self.bridge.run(self.page.setUserAgent(_chrome_ua(version)))
        self.bridge.run(self.page.setViewport({"width": 1600, "height": 1000}))
        if self.args.fingerprint:
            self._apply_fingerprint()
        if credentials:
            self.bridge.run(self.page.authenticate(
                {"username": credentials[0], "password": credentials[1]}))
        return self

    def _apply_fingerprint(self):
        """Apply a 2captcha fingerprint to this page.

        The SAME init script the Playwright and Selenium engines install,
        shared deliberately: two engines applying different halves of one
        fingerprint would be a contradiction of exactly the kind a
        fingerprint is meant to avoid.

        Never reached over --cdp-endpoint (the remote browser brings its own
        identity, and stacking a second is worse than none) — that branch
        returns before this is called.
        """
        from fingerprint_client import get_fingerprint, playwright_init_script
        fp = get_fingerprint(self.args.twocaptcha_key, tags=self.args.fp_tags,
                             country=self.args.fp_country)
        ua = (fp.get("userAgent") or {}).get("value")
        try:
            if ua:
                self.bridge.run(self.page.setUserAgent(ua))
            self.bridge.run(
                self.page.evaluateOnNewDocument(playwright_init_script(fp)))
            logger.info("Using 2captcha fingerprint %s (%s)", fp.get("id"),
                        fp.get("country"))
        except Exception as e:  # noqa: BLE001 — a fingerprint is not the run
            logger.warning("Could not apply the fingerprint (%s) — continuing "
                           "without it.", e)

    def relaunch(self):
        if self.remote:
            return
        try:
            self.bridge.run(self.browser.close(), timeout=30)
        except Exception as e:  # noqa: BLE001 — teardown must not mask the reason we're here
            logger.debug("Ignoring error while closing browser: %s", e)
        self.open()

    def close(self):
        """Close the page, and on a REMOTE browser disconnect from it too.

        The disconnect is not tidiness. Closing only the page leaves
        pyppeteer's websocket to the remote browser open, and when the
        bridge's event loop then shuts down, `websockets` unwinds its own
        connection outside a running loop — printing four "Exception ignored
        in: <coroutine …>" tracebacks AFTER the output has already been
        written. A successful run that ends in four tracebacks is how a
        reader learns to ignore the log, which is the same reasoning as
        _AsyncBridge.close()'s.

        The remote BROWSER is deliberately left running: it is not ours, and
        a Scraping Browser profile is reused across runs.
        """
        try:
            if self.remote:
                self.bridge.run(self.page.close(), timeout=30)
                self.bridge.run(self.browser.disconnect(), timeout=30)
            else:
                self.bridge.run(self.browser.close(), timeout=30)
        except Exception as e:  # noqa: BLE001
            logger.debug("Ignoring error during browser teardown: %s", e)


# ---------------------------------------------------------------------------
# page_flow, bound to pyppeteer
# ---------------------------------------------------------------------------
# Only "how to ask this driver" lives here; every decision about what to do
# with the answer is in page_flow.py so all three engines make it the same way.
def _driver(session):
    bridge, page = session.bridge, session.page

    def count(selector):
        return len(bridge.run(page.querySelectorAll(selector)))

    def sleep(ms):
        time.sleep(ms / 1000.0)

    def content():
        try:
            return bridge.run(page.content())
        except Exception as e:  # noqa: BLE001
            # A URL canonicalisation can navigate, so a snapshot can land
            # exactly on the document swap. None tells the caller to skip a
            # check rather than fail the run.
            logger.debug("content() unavailable (page navigating?): %s", e)
            return None

    def current_url():
        return page.url

    # Named OPERATIONS rather than JavaScript crossing the page_flow
    # boundary: pyppeteer takes `() => expr` while Selenium takes a function
    # body with an explicit `return`, so a shared module passing JS would
    # acquire one driver's dialect.
    #
    # No scroll primitive, and its absence is measured rather than forgotten:
    # Montblanc serves its whole result set in the first response. Mirrors the
    # other two engines.
    return {"count": count, "sleep": sleep, "content": content,
            "current_url": current_url}


def _content(session) -> Optional[str]:
    return _driver(session)["content"]()


def _parse_for_mode(html: str, url: str, args, page_num: int = 1):
    """(rows, listing) for this mode. `listing` is None in --mode product.

    `parse_product_detail` returns one row PER VARIANT — sixteen for a
    sixteen-nib pen — so the two modes already agree on shape and neither
    needs wrapping. What differs is that a product page has no listing-level
    arithmetic to report, hence the None.

    The two entry points are separate on purpose and it is not tidiness.
    A product page publishes `ProductGroup` and no `ItemList`, so calling
    the listing parser on one finds no structured data and then falls
    through to its tile path — which on a real product page returns the
    "you may also like" carousel as eighteen products, measured, in
    silence. `parse_products` refuses a detail page for that reason and
    `smoke_test.py` pins both directions.

    `page_num` is threaded through rather than defaulted, because `position`
    restarts at 1 on every page: without the page number beside it, a row
    from page 2 claims the same position as one from page 1 and the two are
    indistinguishable in the output. `smoke_test.py` asserts page+position
    is unique across a multi-page run for exactly that reason.
    """
    if args.mode == "product":
        rows = parse_product_detail(html, url, mode=args.mode, sort=args.sort)
        if args.category:
            for row in rows:
                row.category = args.category
        return rows, None
    listing = parse_listing(html, url, page=page_num, mode=args.mode,
                            sort=args.sort, page_size=args.page_size)
    if args.category:
        for row in listing.rows:
            row.category = args.category
    return listing.rows, listing


def _is_endpoint(url: str) -> bool:
    """Whether this address answers with JSON rather than a page.

    Always False on Montblanc, and the function is kept rather than deleted
    because `_snapshot` branches on it and a sibling repo's version of this
    file does have a JSON route. Returning a constant with the reason beside
    it is honest; silently dropping the branch would make the two engines
    diverge in shape for no reason.

    Montblanc's own front end does call a fragment endpoint
    (`…/Search-UpdateGrid?cgid=…&start=…&sz=…`) — checked,
    before assuming a browser was needed — but it answers with HTML tiles and
    NO JSON-LD, so it is read exactly like a page and the full-page route is
    preferred anyway for keeping structured data on every page.
    """
    return False


def _served_body(bridge, response) -> Optional[str]:
    """The navigation's own response body, or None if it cannot be read."""
    if response is None:
        return None
    try:
        return bridge.run(response.text())
    except Exception as e:  # noqa: BLE001 — a redirect or a dropped body
        logger.debug("Could not read the served document: %s", e)
        return None


def _snapshot(session, url: str):
    """What the parser is given for this address. Mirrors the other engines.

    A PAGE is read with `content()`. The ENDPOINT answers with JSON, which
    Chromium wraps in its own JSON-viewer markup, so reading the body text is
    the only way to get back what the server actually sent.
    """
    if _is_endpoint(url):
        try:
            return session.bridge.run(session.page.evaluate(
                "() => document.body.innerText")) or ""
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not read the endpoint response: %s", e)
            return None
    return _driver(session)["content"]()


def handle_captcha_if_present(session, args) -> bool:
    """Detect and solve a challenge. True if something was solved.

    Same two families, same order, same "detected is not blocking" rule as
    the Playwright engine — see its docstring for why the anchor count is
    checked here rather than after the readiness wait.
    """
    bridge, page = session.bridge, session.page
    html = _content(session)
    if html is None:
        return False

    selector = page_flow.ready_selector(args.mode)
    already_rendered = len(bridge.run(page.querySelectorAll(selector)))
    when_blocked = getattr(args, "solve_captcha", "when-blocked") == "when-blocked"

    html_challenge = detect_recaptcha_v3(html, page.url)
    runtime_challenge = detect_recaptcha_in_page(
        lambda js: bridge.run(page.evaluate(js)), page_url=page.url)
    challenge = reconcile_detections(html_challenge, runtime_challenge)
    if not challenge:
        return False
    if when_blocked and already_rendered > MIN_CARD_MATCHES:
        logger.info("%s detected via %s, but %d anchors are already on the "
                    "page — not solving it.", challenge.kind, challenge.source,
                    already_rendered)
        return False
    logger.warning("%s detected via %s (sitekey=%s) — attempting to solve.",
                   challenge.kind, challenge.source, challenge.sitekey)
    if not args.twocaptcha_key:
        logger.warning("No 2captcha API key, so this challenge cannot be solved.")
        return False
    try:
        token = solve_recaptcha(challenge, args.twocaptcha_key,
                                api_version=args.captcha_api,
                                min_score=args.min_score)
    except Exception as e:  # noqa: BLE001
        logger.error("Solving the challenge failed (%s).", e)
        return False
    bridge.run(page.evaluate(INJECT_TOKEN_JS, token))
    logger.info("Token injected. Reloading page to continue.")
    time.sleep(1.5)
    bridge.run(page.reload({"waitUntil": "domcontentloaded", "timeout": 60000}))
    return True


def _target_url(args) -> str:
    """The address this run actually fetches.

    Montblanc has no JSON endpoint to prefer over the rendered page — the
    structured data IS in the page, as a JSON-LD `ItemList` on a listing and
    a `ProductGroup` on a product — so this is the URL the user gave, with
    the run's page size and ordering applied to it.

    Applying them HERE rather than only to pages 2..N matters: page 1 under
    the site's own default ordering is a different set of products from page
    1 under `--sort price-asc` (0 of 24 in common, measured), so a run whose
    first page skipped the sort would hold one page of one sample and N-1
    pages of another.
    """
    if args.mode == "product":
        return args.url
    return page_url(args.url, 1, args.page_size, args.sort)


def _fetch_one_page(session, args, pool, page_num: int, url: str) -> PageOutcome:
    """Fetch and parse one page. Mirrors playwright_scraper._fetch_one_page.

    The retry/rotate/wait policy is page_flow's and finish_run's; what differs
    here is only the driver calls. Kept structurally parallel on purpose —
    the two files are meant to be diffable, because "all three engines agree"
    is checked by reading them side by side as well as by the smoke suite.
    """
    outcome = PageOutcome(page_num=page_num, url=url)
    bridge, page = session.bridge, session.page
    d = _driver(session)

    # See the Playwright engine for the measurement: without a pool there is
    # no exit to rotate to, but a plain re-fetch is what clears a block on a
    # Scraping Browser profile, so the budget is not zero.
    has_pool = bool(pool and len(pool) > 1)
    # `RETRY_ON_BLOCKED` is CONSULTED, not just documented. It was a
    # constant with a paragraph of justification that no engine read — a
    # policy statement nothing enforced, which is the same defect as dead
    # code that looks load-bearing. Setting it False now really does stop
    # the retry loop.
    block_retries = 0 if not page_flow.RETRY_ON_BLOCKED else (
        args.proxy_block_retries if has_pool
        else page_flow.BLOCK_RETRIES_WITHOUT_POOL)
    # Counted across the whole block-retry loop, not per attempt: a page that
    # keeps coming back as a challenge would otherwise buy one solve per
    # rotation, which is how a run quietly turns into a bill.
    budget = _SolveBudget(page_flow.SOLVES_PER_PAGE)
    html, state, load_failed = None, "ok", False
    # The document as served, before the site's script replaces the grid
    # (see page_flow.html_to_parse). Dropped once a solve replaces it.
    served_html = None

    for block_attempt in range(block_retries + 1):
        logger.info("Fetching page %d/%d: %s", page_num, args.pages, url)
        load_failed = False
        # The status of THIS navigation, handed to the classifier so a 404
        # reads as "not found" rather than as an empty catalogue.
        nav_status = None
        for attempt in range(1, args.retries + 1):
            try:
                response = bridge.run(page.goto(url, {"waitUntil": "domcontentloaded",
                                                      "timeout": 60000}))
                nav_status = response.status if response is not None else None
                served_html = _served_body(bridge, response)
                load_failed = False
                break
            except Exception as e:  # noqa: BLE001 — pyppeteer raises many types
                load_failed = True
                # pyppeteer surfaces a dead proxy as a page error whose text
                # carries Chromium's own name for it, exactly as Playwright
                # does; a timeout and an unusable exit want opposite
                # responses, so they are told apart by that text.
                text = str(e)
                if any(marker in text for marker in _PROXY_ERROR_MARKERS):
                    logger.warning("Exit %s is unusable (%s).",
                                   mask(pool.current) if pool else "(none)", text[:120])
                    break
                if attempt < args.retries:
                    pause = args.retry_delay * (2 ** (attempt - 1))
                    logger.warning("Failed to load %s (attempt %d/%d: %s) — "
                                   "retrying in %.1fs.", url, attempt,
                                   args.retries, text[:120], pause)
                    time.sleep(pause)

        # Only WITH a pool: without one there is no other exit to move to,
        # and `pool` may be None, so dereferencing it crashed a no-proxy run
        # with AttributeError (exit 1) on its first repeated load failure.
        if load_failed and has_pool and block_attempt < block_retries:
            logger.warning("Rotating away from %s after a load failure "
                           "(%d/%d).", mask(pool.current), block_attempt + 1,
                           block_retries)
            pool.advance("unusable exit or repeated load failure")
            session.relaunch()
            bridge, page = session.bridge, session.page
            d = _driver(session)
            continue
        if load_failed:
            break


        # Routed through the budget like every other purchase. This call used
        # to be unguarded, which is how one page bought three solves against
        # a limit of one.
        if budget.spend(lambda: handle_captcha_if_present(session, args)):
            time.sleep(1)
            served_html = None

        html = _snapshot(session, url) or ""
        state = page_flow.classify(html, nav_status, page.url)

        # Montblanc server-renders its data, so a listing is parseable in the
        # FIRST response. The wait below is only for the state that says the
        # served SOMETHING that is not the payload. Mirrors the other two
        # engines.
        if state == "unknown":
            wait_ms = page_flow.content_timeout_ms(args.mode)
            sel = page_flow.ready_selector(args.mode)
            need = page_flow.min_matches(args.mode)
            logger.info("Page %d is something Montblanc served (%d bytes, its own "
                        "assets referenced %d time(s)) but carries no listing "
                        "payload — waiting up to %.0fs rather than spending a "
                        "retry.", page_num, len(html),
                        references_own_assets(html), wait_ms / 1000.0)
            found = page_flow.wait_for_count(d["count"], sel, need, wait_ms,
                                             d["sleep"])
            if found < need:
                logger.info("Still nothing after %.0fs (%d match(es) for %s).",
                            wait_ms / 1000.0, found, sel)
            html = _snapshot(session, url) or html
            # Same document, so the navigation's status still applies (not
            # after a solve, which can replace the document).
            state = page_flow.classify(html, nav_status, page.url)

        # The paid path is reached only for state "captcha" — a rendered
        # widget, which IS a test. It is NOT reached for "blocked": an edge
        # refusal carries no widget, so a solve there would be a charge for
        # nothing. Mirrors the other two engines.
        #
        # The paid path is reached only for state "challenge", which no
        # capture of this site has ever produced. Wired up because a bot
        # manager can be switched on between deploys, and bounded by
        # SOLVES_PER_PAGE so a speculative path cannot become a bill.
        if page_flow.should_solve(state):
            if budget.spend(lambda: handle_captcha_if_present(session, args)):
                time.sleep(1)
                served_html = None
                html = _content(session) or html
                state = page_flow.classify(html, url=page.url)
                if state == "content":
                    logger.info("The solve was accepted — page %d is content "
                                "now.", page_num)
                else:
                    logger.warning("The solve was NOT accepted: page %d is "
                                   "still %s. The purchase is spent.",
                                   page_num, state)

        if not page_flow.should_retry(state):
            # "content" and "empty" are both final answers. An empty page is
            # a CORRECT one — a hub category has no grid — so retrying it
            # would re-confirm the same right answer, and rotating the exit
            # would blame an address for the URL it was given.
            break

        # Blocked or challenged. The ADDRESS is what was scored, not the URL,
        # so a different exit is the only thing that plausibly changes the
        # outcome.
        if block_attempt < block_retries:
            if has_pool:
                logger.warning("Page %d came back as %s from %s — retrying "
                               "from another exit (%d/%d).", page_num, state,
                               mask(pool.current), block_attempt + 1,
                               block_retries)
                pool.advance(f"{state} on page {page_num}")
                session.relaunch()
                bridge, page = session.bridge, session.page
                d = _driver(session)
            else:
                # No pool (and `pool` may be None), so nowhere else to go —
                # a plain re-fetch through the same access path, after a
                # pause. Not relaunched: over --cdp-endpoint a profile allows
                # one live connection and the retry builds on its cookies.
                pause = args.retry_delay * (block_attempt + 1)
                logger.warning("Page %d came back as %s — re-fetching through "
                               "the same access path in %.1fs (%d/%d).",
                               page_num, state, pause, block_attempt + 1,
                               block_retries)
                time.sleep(pause)

    if load_failed:
        logger.error("Gave up loading %s after %d attempt(s).", url, args.retries)
        outcome.load_failed = True
        return outcome

    outcome.state = state

    if state == "not_found":
        # The site answered that this address does not exist (HTTP 404, or
        # its own error page where the driver exposes no status). Not a
        # block — no exit or key changes it — and not an empty catalogue
        # either: nothing was read, so the run reports exit 5 (or 6 with
        # rows from other pages), never exit 4. Not retried, for the same
        # reason: the same URL gets the same answer.
        logger.error("Montblanc answered that %s does not exist (page %d). "
                     "Check the URL, locale and category path.", url, page_num)
        outcome.final_url = page.url
        return outcome

    if state == "blocked":
        # Mirrors playwright_scraper's twin of this block: an edge refusal
        # offers no widget and no sitekey, so what a reader needs is which
        # refusal arrived and what to try, not a captcha hint.
        debug_html = f"{args.out}_page{page_num}_debug.html"
        with open(debug_html, "w", encoding="utf-8") as f:
            f.write(html or "")
        assets = references_own_assets(html or "")
        logger.error(
            "Montblanc did not serve this request — %d bytes, its own asset "
            "host referenced %d time(s), saved to %s. There is no widget on "
            "it, so no key would help. Note what this is NOT: an ordinary "
            "datacenter address is served normally by this site (measured "
            "2026-09-17 from a Hetzner IP — listings, search and product "
            "pages all HTTP 200, no proxy, no key), so a refusal here is "
            "unusual rather than expected. Check the User-Agent first — the "
            "edge refuses `curl`, `python-requests` and friends outright — "
            "then try a different exit with --proxy or --cdp-endpoint. This "
            "is exit 3, distinct from a genuinely empty result (exit 4).%s",
            len(html or ""), assets, debug_html,
            (f" Tried {block_retries + 1} exit(s)." if has_pool
             else f" Re-fetched {block_retries + 1} time(s)."))
        outcome.blocked_by = "edge refusal" if html else "no-response"
        outcome.final_url = page.url
        return outcome

    # No readiness wait and no scroll on the content path, and their absence
    # is MEASURED rather than forgotten — see the "unknown" branch above.

    html, source = page_flow.html_to_parse(served_html, html, nav_status, url)
    logger.debug("Page %d parsed from the %s document.", page_num, source)

    if args.dump_html:
        dump_path = (args.dump_html if args.pages == 1
                     else f"{args.dump_html}.page{page_num}")
        with open(dump_path, "w", encoding="utf-8") as f:
            f.write(html)
        logger.info("Saved the snapshot the parser sees to %s (%d bytes).",
                    dump_path, len(html))

    # Only for a state page_flow already counts as BLOCKED. An EMPTY
    # page is a correct answer, and a live run of a /p/<slug> hub
    # reported exit 3 on a page the site had plainly served because the
    # hub's own performance script names `akamaihd.net`. Mirrors
    # playwright_scraper exactly.
    vendor = (detect_bot_challenge(html, url=page.url)
              if page_flow.counts_as_blocked(state) else None)
    if vendor:
        debug_html = f"{args.out}_page{page_num}_debug.html"
        with open(debug_html, "w", encoding="utf-8") as f:
            f.write(html)
        try:
            bridge.run(page.screenshot({"path": f"{args.out}_page{page_num}_debug.png",
                                        "fullPage": True}))
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not capture screenshot: %s", e)
        logger.error("Blocked by %s before parsing (%d bytes) — saved to %s. "
                     "This is exit 3, distinct from a genuinely empty result "
                     "(exit 4).", vendor, len(html), debug_html)
        outcome.blocked_by = vendor
        return outcome

    if not page_flow.should_parse(state):
        logger.info("Page %d came back as %s; nothing to parse.", page_num,
                    state)
        outcome.final_url = page.url
        return outcome

    products, listing = _parse_for_mode(html, page.url, args, page_num)
    if listing is not None and tiles_belong_elsewhere(listing):
        # The rows come from the JSON-LD and are right; what is missing is
        # every column that only the tile carries. Said loudly, because the
        # output alone looks normal.
        logger.warning(
            "Page %d: only %d of %d row(s) found their own tile among the "
            "%d on the page — the grid belongs to another slice, so stock, "
            "colour, collection and 'From' prices are null on this page. "
            "Re-run with --dump-html and compare the ItemList with the "
            "data-pid tiles.", page_num, listing.rows_with_tile or 0,
            len(listing.rows), listing.tiles_on_page or 0)
    logger.info("Parsed %d row(s) from page %d.", len(products), page_num)

    if listing is not None:
        outcome.total_available = listing.total_results
        outcome.pages_available = listing.pages_available
        outcome.sort_applied = listing.site_default_sort
        if page_num == 1:
            logger.info("Montblanc reports %s result(s) across %s page(s) of "
                        "%s. Asked for ordering %r; the category's own "
                        "default is %r.", listing.total_results,
                        listing.pages_available, listing.page_size,
                        listing.sort, listing.site_default_sort)
            if (listing.site_default_sort and listing.sort
                    and listing.sort != listing.site_default_sort):
                # Not a disagreement: Montblanc honours the `srule`, it just
                # never states which one it used (see
                # product_parser.default_sort_rule), so there is nothing to
                # compare against. This reports the OVERRIDE, because the
                # ordering decides which products are in the file at all.
                logger.info("That is an override: a visitor with no --sort "
                            "would get %r and a different set of products.",
                            listing.site_default_sort)

    # Tell a BROKEN PARSER apart from an EMPTY CATEGORY before anything
    # downstream reports "0 products" and sends the reader to check the URL.
    if not products and page_flow.looks_like_a_parse_failure(
            state, len(products), product_link_count(html or "")):
        links = product_link_count(html or "")
        dump = f"{args.out}_page{page_num}_debug.html"
        with open(dump, "w", encoding="utf-8") as f:
            f.write(html or "")
        logger.error(
            "Page %d links to %d product(s) and parsed to ZERO rows. "
            "Montblanc served this page — this is a failure in THIS parser, "
            "not an empty category and not a block. Saved to %s; the first "
            "thing to check is the JSON-LD (an ItemList that was renamed or "
            "dropped), then the tile markup. Reported as stop_reason "
            "'parser_found_nothing' so it cannot be read as a complete run.",
            page_num, links, dump)
        outcome.state = "parse_failed"

    if products:
        images = sum(1 for row in products if row.image_url)
        if images < len(products):
            logger.info("Page %d: %d/%d rows carry an image. Montblanc's own "
                        "ItemList sometimes names a product it renders no "
                        "tile for, and those entries have no image in the "
                        "JSON-LD either — so this is reported, not floored.",
                        page_num, images, len(products))

        for field_name in CORE_FIELDS:
            filled = sum(1 for row in products
                         if getattr(row, field_name, None) not in (None, "", []))
            share = 100.0 * filled / len(products)
            if share < CORE_FIELD_FLOOR:
                logger.warning(
                    "Only %.0f%% of page %d carries `%s`, against a measured "
                    "floor of %d%%. All 192 listing rows across four captured "
                    "categories had one, so this is the page shape moving "
                    "rather than the products being unusual.",
                    share, page_num, field_name, CORE_FIELD_FLOOR)

        priced = sum(1 for row in products if row.price is not None)
        ranged = sum(1 for row in products if row.price_source == "dom_range")
        price_share = 100.0 * priced / len(products)
        if price_share < PRICE_COVERAGE_FLOOR:
            logger.warning(
                "Only %.0f%% of page %d carries a price, against a measured "
                "floor of %d%%. Both the JSON-LD price and the DOM range "
                "count toward that, so a shortfall is a parsing break rather "
                "than the site's own variety.", price_share, page_num,
                PRICE_COVERAGE_FLOOR)

        if args.mode == "product":
            group = {row.variant_of for row in products if row.variant_of}
            logger.info("Product: %d variant(s) of %s, %d priced.",
                        len(products), next(iter(group), products[0].sku),
                        priced)
        else:
            in_stock = sum(1 for row in products if row.in_stock is True)
            logger.info("Page %d: %d row(s), %d priced (%d from a 'From' "
                        "range, a MINIMUM over a variant group rather than a "
                        "price), %d in stock.",
                        page_num, len(products), priced, ranged, in_stock)

    if not products:
        debug_html = f"{args.out}_page{page_num}_debug.html"
        with open(debug_html, "w", encoding="utf-8") as f:
            f.write(html)
        try:
            bridge.run(page.screenshot({"path": f"{args.out}_page{page_num}_debug.png",
                                        "fullPage": True}))
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not capture screenshot: %s", e)
        logger.warning("0 rows parsed — saved what the browser actually saw to "
                       "%s.", debug_html)

    outcome.products = products
    outcome.final_url = page.url
    return outcome


# Chromium's own names for "the proxy is the problem, not the site".
_PROXY_ERROR_MARKERS = (
    "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_PROXY_AUTH_UNSUPPORTED", "ERR_PROXY_AUTH_REQUESTED",
    "ERR_UNEXPECTED_PROXY_AUTH", "ERR_PROXY_CERTIFICATE_INVALID",
)


class _SolveBudget:
    """Every paid solve on one page goes through here. One counter, checked
    BEFORE each purchase rather than beside one of them.

    This exists because the budget was previously enforced at ONE of the two
    call sites. `handle_captcha_if_present` runs twice per attempt — once
    before the page is classified, so a challenge is cleared before anything
    is judged, and once after, for the state that says the page really is
    gated — and only the second call was counted. Reproduced with the solver
    stubbed: **3 solver invocations against `SOLVES_PER_PAGE = 1`**, because
    the uncounted call repeats on every block-retry.

    Nothing about that is visible where a challenge is rare, which is why it
    survived: the counter looked enforced and the constant read like a limit.
    It is the familiar "a policy constant nothing reads", with a bill
    attached.

    The budget deliberately does NOT reset on rotation: a fresh exit is a
    reason to re-fetch, not a fresh allowance to spend.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.spent = 0

    def spend(self, solve) -> bool:
        """Run `solve()` if the budget allows, and count it. False if not."""
        if self.spent >= self.limit:
            logger.info("Not attempting another solve on this page: %d of %d "
                        "already bought. A challenge that survives a solved "
                        "token is not one this run can pass, and a second "
                        "solve is a second charge for the same answer.",
                        self.spent, self.limit)
            return False
        self.spent += 1
        return bool(solve())


def _failure_reason(outcome) -> str:
    """One name for why a page failed, used by every path in this engine.

    Three places decide a run's `stop_reason` from a failed page — the page-1
    branch, the sequential loop and the concurrent workers — and each one
    used to spell this inline. The parse-failure state reached only the first
    of the three, so the same fault was `parser_found_nothing` on page 1 and
    a COMPLETE run on page 2. One function, three callers, no third spelling.
    """
    if outcome.state == "parse_failed":
        return "parser_found_nothing"
    if outcome.state == "not_found":
        return "not_found"
    if outcome.load_failed:
        return "page_load_timeout"
    return f"blocked_{outcome.blocked_by}"


def scrape(args) -> int:
    outcomes: List[PageOutcome] = []
    seen_keys = set()
    blocked = False
    # All three modes are one row per product-at-a-location.
    dedupe_key = "sku"
    # Only --mode product is single-page. A SHOP FRONT paginates exactly like
    # a category listing — ?page=N, the same tiles — and treating it as
    # single-page made `--mode shop --pages 2` fetch one page and report
    # "complete", which is the silent-success failure this family exists to
    # avoid. Found on the first live shop run.
    stop_reason = "single_page_mode" if args.mode == "product" else "completed"

    pool = proxy_pool_from_args(args)
    if pool and args.cdp_endpoint:
        logger.warning("Ignoring --proxy/--proxy-file: with --cdp-endpoint the "
                       "remote browser has its own exit, and layering a second "
                       "proxy on top would contradict it.")
        pool = None
    if args.concurrency > 1:
        logger.warning("--concurrency is ignored in this engine: parallel page "
                       "fetching is implemented in playwright_scraper.py, "
                       "which is the primary engine. Running one page at a "
                       "time.")

    bridge = _AsyncBridge()
    session = None
    try:
        session = _Session(bridge, args, pool).open()

        target = _target_url(args)
        if target != args.url:
            logger.info("Applying --sort %s and --page-size %d to page 1 too: "
                        "%s", args.sort, args.page_size, target)

        first = _fetch_one_page(session, args, pool, 1, target)
        outcomes.append(first)

        if not first.ok:
            stop_reason = _failure_reason(first)
            blocked = first.blocked_by is not None
        elif args.mode != "product":
            seen_keys.update(p.sku for p in first.products if p.sku is not None)

            # Planned from Montblanc's OWN result count rather than chased
            # through next-links: the site prints it above the grid on page
            # 1, and its own sort links publish the `start`/`sz` convention
            # this rebuilds. Mirrors the other two engines.
            page_one = first.final_url or target
            wanted = page_flow.pages_to_plan(args.pages, first.pages_available)
            if wanted < args.pages:
                logger.info("Montblanc reports %s page(s) for this listing; "
                            "%d were asked for. Fetching %d.",
                            first.pages_available, args.pages, wanted)
                stop_reason = "page_cap_reached"
            planned = [page_url(page_one, n, args.page_size, args.sort)
                       for n in range(2, wanted + 1)]

            for index, url in enumerate(planned):
                page_num = index + 2
                if pool and pool.rotates_per_page():
                    pool.advance(f"per-page rotation, page {page_num}")
                    session.relaunch()

                outcome = _fetch_one_page(session, args, pool, page_num, url)
                outcomes.append(outcome)
                if not outcome.ok:
                    stop_reason = _failure_reason(outcome)
                    blocked = outcome.blocked_by is not None
                    break

                fresh_count = sum(1 for p in outcome.products
                                  if p.sku is None or p.sku not in seen_keys)
                seen_keys.update(p.sku for p in outcome.products
                                 if p.sku is not None)
                if not fresh_count:
                    logger.info("Page %d added no rows not already seen — "
                                "treating that as the end of the listing.",
                                page_num)
                    stop_reason = "no_new_products"
                    break

                if index + 1 < len(planned):
                    time.sleep(args.delay)
    finally:
        if session is not None:
            session.close()
        bridge.close()

    all_rows = []
    merged_seen = set()
    for oc in sorted(outcomes, key=lambda o: o.page_num):
        fresh = dedupe_by_key(oc.products, merged_seen, key=dedupe_key)
        if len(fresh) < len(oc.products):
            logger.info("Page %d: dropped %d duplicate row(s).",
                        oc.page_num, len(oc.products) - len(fresh))
        all_rows.extend(fresh)

    # Completeness, checked over the MERGED result rather than per page — a
    # per-page check cannot see a gap BETWEEN two pages, which is exactly
    # where a short page hides.
    #
    # NOT "pages x rows-per-page" as a hard expectation: the LAST page of a
    # listing is legitimately short. Mirrors the other two engines.
    total_available = next((o.total_available for o in outcomes
                            if o.total_available is not None), None)
    pages_available = next((o.pages_available for o in outcomes
                            if o.pages_available is not None), None)
    if args.mode != "product" and all_rows:
        counts = [(o.page_num, len(o.products)) for o in outcomes if o.ok]
        fullest = max((n for _, n in counts), default=0)
        thin = [(p, n) for p, n in counts
                if fullest and n < THIN_PAGE_SHARE * fullest]
        last_page = max((p for p, _ in counts), default=0)
        thin = [(p, n) for p, n in thin if p != last_page]
        if thin:
            logger.warning(
                "Page(s) %s came back much thinner than the fullest page "
                "(%d rows): %s. Montblanc serves a FIXED 15 per page.",
                ", ".join(str(p) for p, _ in thin), fullest,
                ", ".join("page %d: %d" % (p, n) for p, n in thin))
        if total_available:
            logger.info("Montblanc reports %d product(s) for this listing; this run "
                        "holds %d (%.1f%%).", total_available, len(all_rows),
                        100.0 * len(all_rows) / total_available)

    ok_pages = [o for o in outcomes if o.ok]
    failed_pages = [o.page_num for o in outcomes if not o.ok]
    final_url = (max(ok_pages, key=lambda o: o.page_num).final_url
                 if ok_pages else args.url)

    # One-per-run context, in the sidecar rather than repeated down a column.
    # Byte-identical in shape to the other two engines.
    extra = None
    if args.mode != "product":
        sorts_applied = sorted({o.sort_applied for o in outcomes
                                if o.sort_applied})
        extra = {"total_results": total_available,
                 "pages_available": pages_available,
                 "page_size": args.page_size,
                 "locale": locale_from_url(final_url or args.url),
                 "sort_requested": args.sort,
                 # What a visitor with no --sort would have got. NOT "what
                 # the site applied": Montblanc does not publish that.
                 "site_default_sort": sorts_applied[0] if len(sorts_applied) == 1
                                      else sorts_applied}
        # No `capped_by_site` / `reachable_max`: Montblanc imposes no page
        # cap (measured — 280 results, 240 + 24 + 16 = 280), so
        # `pages_available` already says everything they would, and
        # pages x page_size would OVERSTATE a short last page.

    return finish_run(all_rows, args.out, args.format, args.allow_empty,
                      blocked=blocked, stop_reason=stop_reason,
                      pages_requested=args.pages, pages_completed=len(ok_pages),
                      pages_failed=failed_pages, mode=args.mode,
                      source=SOURCE_DEFAULT,
                      start_url=args.url, final_url=final_url,
                      extra=extra)


def parse_args():
    p = argparse.ArgumentParser(
        description="Montblanc scraper (Playwright edition)")
    p.add_argument("--url", default=None,
                   help="A montblanc.com URL: a category listing "
                        "(/{locale}/bags/backpacks), a search "
                        "(/{locale}/search?q=…) or one product page "
                        "(/{locale}/{slug}-MB{id}.html) with --mode product. "
                        "Montblanc serves all 72 markets from ONE host with "
                        "the locale in the PATH, so there is no per-country "
                        "hostname. Optional: --query or --category build the "
                        "URL instead. Also read from MONTBLANC_URL in the "
                        "environment or in .env.")
    p.add_argument("--query", default=None, metavar="TEXT",
                   help="What to search for, e.g. 'fountain pen'. Builds a "
                        "/{locale}/search URL together with --locale, so a "
                        "run needs no hand-assembled URL. Ignored when --url "
                        "is given.")
    p.add_argument("--locale", default=None, metavar="LOCALE",
                   help="Which market to read, as Montblanc spells it in its "
                        "own paths: en-us, de-de, ja-jp, fr-fr (default "
                        "%s). This is NOT cosmetic and it is not the browser's "
                        "locale: it selects the storefront, and Montblanc SETS "
                        "its prices per market rather than converting them — "
                        "one backpack was EUR 2000 on en-fi, EUR 1900 on "
                        "de-de, GBP 1700 on en-gb and USD 1990 on en-us "
                        "(2026-09-17). REFUSED together with --url, because a "
                        "URL already carries its locale and a flag that "
                        "disagreed with it would silently read a different "
                        "market than the address names."
                        % DEFAULT_LOCALE)
    p.add_argument("--sort", choices=sorted(SORTS), default=DEFAULT_SORT,
                   help="Which ordering to ask Montblanc for (default "
                        "%(default)s). This is not cosmetic: it decides WHICH "
                        "products are in the file. Measured 2026-09-17 on "
                        "/en-fi/writing-instruments — page 1 under "
                        "'recommended' (the site's own default, a 30-day "
                        "sales-velocity rule) and page 1 under 'price-asc' "
                        "shared 0 of 24 products. price-asc is also the only "
                        "ordering that is STABLE between runs, which is what "
                        "a multi-page run and a price diff both need. Pass "
                        "'recommended' to reproduce what a visitor sees. The "
                        "site's own answer is read back from the page and "
                        "recorded on every row, so an ordering it ignored "
                        "shows up rather than being assumed.")
    p.add_argument("--page-size", type=int, default=PAGE_SIZE, metavar="N",
                   help="Products per page (default %(default)s, which is "
                        "Montblanc's own default and the value its sort links "
                        "are built with). Larger values are honoured — sz=48 "
                        "and sz=96 both work — at the cost of looking less "
                        "like a visitor.")
    p.add_argument("--mode", choices=["category", "search", "product"],
                   default="category",
                   help="category (default): a category listing page. "
                        "search: /{locale}/search?q=… — the same markup, "
                        "selected by keyword instead of by path. product: one "
                        "product page, which emits ONE ROW PER VARIANT out of "
                        "the page's ProductGroup — sixteen nib widths of a "
                        "Meisterstuck are sixteen rows, each with its own sku "
                        "and price, which is the question a detail page "
                        "exists to answer. --pages applies to the two listing "
                        "modes; there is one page to read in product mode.")
    p.add_argument("--category", default=None,
                   help="Either a category PATH to build a URL from "
                        "('bags/backpacks'), used when no --url is given, or "
                        "a label to tag output rows with. Rows otherwise "
                        "carry Montblanc's own `item_category` ('Fountain "
                        "Pens'), populated on 97%% of tiles measured, so the "
                        "column is filled without the flag.\n"
                        "NOTE the path is LOCALE-SPECIFIC and cannot be "
                        "ported between markets: /en-fi/bags/backpacks is a "
                        "real page and /de-de/bags/backpacks is an HTTP 404, "
                        "because German addresses it as /de-de/lederwaren/… "
                        "and Japanese percent-encodes its slugs.")
    p.add_argument("--pages", type=int, default=1,
                   help="Number of listing pages to fetch. Applies to --mode "
                        "category and --mode search; ignored in --mode "
                        "product. Page 1 prints the catalogue's own result "
                        "count, so a run PLANS against the site's arithmetic "
                        "rather than walking off the end. There is no page "
                        "cap on this site — asking past the last page is a "
                        "served, empty grid rather than an error — so a "
                        "request is limited only by what the category holds, "
                        "and the sidecar records both numbers.")
    p.add_argument("--delay", type=float, default=2.0, help="Delay between pages, seconds")
    p.add_argument("--concurrency", type=int, default=1, metavar="N",
                   help="Fetch pages through N parallel workers (default 1 — "
                        "unchanged sequential behaviour). Each worker runs its "
                        "own browser and holds its own proxy exit, so N>1 "
                        "without --proxy-file just sends N times the traffic "
                        "from one address. Ignored with --cdp-endpoint.")
    p.add_argument("--retries", type=int, default=3,
                   help="Attempts per page load before giving up (default 3). "
                        "The pause between attempts doubles each time. A page "
                        "that comes back EMPTY is not retried — see "
                        "page_flow.STATE_POLICY — because a hub page with no "
                        "products on it is a correct answer, not a fault.")
    p.add_argument("--retry-delay", type=float, default=2.0,
                   help="Seconds before the first page-load retry, doubling "
                        "thereafter (default 2.0)")
    p.add_argument("--format", choices=["json", "csv", "both"], default="both")
    p.add_argument("--out", default="montblanc_products", help="Output file prefix")
    p.add_argument("--proxy", default=None,
                   help="Proxy URL, e.g. http://ACCOUNT:PASSWORD@HOST:9999 "
                        "(2captcha.com/proxy)")
    p.add_argument("--proxy-file", default=None,
                   help="File with one proxy URL per line (# comments and blank "
                        "lines skipped) to rotate across. Wins over --proxy.")
    p.add_argument("--proxy-rotate", choices=list(ROTATE_MODES), default="per-run",
                   help="per-run (default): one exit for the whole run. per-page: "
                        "a new exit for every page — this is what spreads volume, "
                        "and it relaunches the browser each time so the session "
                        "does not follow the IP around.")
    p.add_argument("--proxy-shuffle", action="store_true",
                   help="Shuffle the pool at startup, so concurrent runs do not "
                        "all begin on the first exit in the file.")
    p.add_argument("--proxy-block-retries", type=int, default=2,
                   help="When a page comes back refused or behind a captcha, "
                        "retry it from this many OTHER exits before giving up "
                        "(default 2). Needs a pool of more than one; ignored "
                        "otherwise. No refusal has been observed on this site "
                        "from an ordinary datacenter address, so this is "
                        "insurance rather than a setting most runs need.")
    p.add_argument("--twocaptcha-key", default=None, help="2captcha.com API key")
    p.add_argument("--allow-empty", action="store_true",
                   help="Write output files even when 0 rows were found. Off by "
                        "default so a failed run can't overwrite a good result "
                        "with an empty one; exit code is 4 either way.")
    p.add_argument("--fingerprint", action="store_true",
                   help="Fetch a browser fingerprint from 2captcha's Fingerprint "
                        "API and apply it to the launched browser. Needs "
                        "--twocaptcha-key. Ignored with --cdp-endpoint, where the "
                        "Scraping Browser supplies its own.")
    # ONE OS-family tag, not a list — and the default is what makes
    # --fingerprint work at all. It shipped as "Windows,Chrome,Desktop" in
    # this family, which the API rejects with HTTP 400 ("Request parameters
    # are invalid"), so --fingerprint failed on every invocation. Measured
    # 2026-09-10: `Windows` succeeds, and `Windows,Chrome,Desktop`, `Chrome`
    # and `Desktop` each 400. fingerprint_client.py's own --tags help has
    # said so all along; the engines' default contradicted it.
    p.add_argument("--fp-tags", default="Windows",
                   help="ONE OS-family tag for the fingerprint filter: "
                        "Windows, Microsoft Windows or Android. NOT a list — "
                        "Chrome, Desktop and Mobile are each rejected by the "
                        "API with 400, and no combination is accepted. Use "
                        "--fp-country to narrow further. (default: Windows)")
    p.add_argument("--fp-country", default=None,
                   help="Fingerprint country, ISO 3166-1 alpha-2. Match it to "
                        "your proxy's exit country — a US fingerprint on a "
                        "German IP is a contradiction.")
    p.add_argument("--captcha-api", choices=["v2", "v1"], default="v2",
                   help="Which 2captcha solver API to use. v2 is the current "
                        "JSON API (api.2captcha.com/createTask); v1 is the "
                        "legacy in.php/res.php pair. Applies to both the image "
                        "captcha and reCAPTCHA.")
    p.add_argument("--solve-captcha", choices=["when-blocked", "always"],
                   default="when-blocked",
                   help="when-blocked (default): only pay to solve a "
                        "reCAPTCHA if the content is not already readable. "
                        "always: solve whenever one is detected. NO challenge "
                        "of any kind has been observed on this site — zero "
                        "reCAPTCHA, Turnstile, DataDome or PerimeterX markers "
                        "across every capture — so this path is wired up "
                        "because a bot manager can be switched on between "
                        "deploys, not because one is in the way today. It "
                        "also cannot touch the edge's own refusal, which "
                        "resets the connection rather than serving a page.")
    p.add_argument("--min-score", type=float, default=0.7,
                   help="reCAPTCHA v3 minimum score to request (0.3, 0.7 or 0.9 "
                        "— the API only accepts these three). Ignored for v2 "
                        "widgets.")
    p.add_argument("--cdp-endpoint", default=None,
                   help="Connect to an already-running browser over CDP instead "
                        "of launching Playwright's bundled Chromium, e.g. "
                        "ws://user:pass@host:port — the Scraping Browser API "
                        "endpoint, or any browser that exposes a CDP URL. "
                        "--proxy and --headless/--headful are ignored when this "
                        "is set.")
    p.add_argument("--dump-html", default=None, metavar="PATH",
                   help="Save the exact HTML the parser is given, on success as "
                        "well as failure. Useful when the row count is right but "
                        "a column comes back empty — see the README's \"Traps that look like bugs\".")
    p.add_argument("--chromium-path", default=None, metavar="PATH",
                   help="Use this Chromium/Chrome binary instead of the one "
                        "pyppeteer downloads on first run. Useful on a "
                        "machine that already has one, or where the download "
                        "is blocked.")
    p.add_argument("--headless", action="store_true", default=True)
    p.add_argument("--headful", dest="headless", action="store_false")
    args = p.parse_args()
    # Fill --twocaptcha-key / --cdp-endpoint / --proxy / --url from the
    # environment or .env when the flag was not given. An explicit flag wins.
    # What the user TYPED, captured before the environment fills anything
    # in. After `apply` a --url from MONTBLANC_URL is indistinguishable from
    # one on the command line, and judging the conflicts below on it made a
    # `.env` URL refuse --query and --locale, and silently replace the
    # category --category asked for (exit 0, the wrong category).
    typed_url = args.url
    env_config.apply(args)
    if args.url and not typed_url and (args.query or args.category or args.locale):
        # A URL from the environment is a DEFAULT target. A builder flag on
        # the command line is a more specific request, so it wins and the
        # environment's URL is set aside.
        logger.info("Ignoring MONTBLANC_URL from the environment: the "
                    "command line names its own target.")
        args.url = None

    # --url and the query flags are two ways to say the same thing, and only
    # one of them may win. Refused rather than merged: a --locale that
    # disagreed with the locale already in a URL would silently read a
    # different MARKET than the address names — and on this site that is a
    # different price, not just a different language. This is the family's
    # --country ban applied where it actually bites: there is
    # one host for all 72 markets, so the flag cannot contradict a HOSTNAME,
    # only a path segment, and this is where that is caught.
    if args.url and args.locale:
        p.error("--url already carries its locale (%r) and --locale would "
                "have to agree with it; nothing here checks that they do, and "
                "on this site disagreeing means a different price. Pass "
                "either a URL or --locale, not both."
                % (locale_from_url(args.url) or "none"))
    if args.url and args.query:
        p.error("--url already names what to fetch; --query would have to "
                "agree with it. Pass either a URL or --query, not both.")

    locale = args.locale or DEFAULT_LOCALE
    if not locale_is_known(locale):
        # A WARNING, not an error. The captured locale set omits whichever
        # market the capture itself was served in, so it is incomplete by
        # exactly the entry you are most likely to be using — an allowlist
        # here refused `en-fi`, the locale this site geo-redirects a Finnish
        # visitor to. See product_parser.KNOWN_LOCALES.
        logger.warning("%r was not in the captured country-selector set. That "
                       "set is known to omit the locale it was captured from, "
                       "so this may well be real — continuing. If the market "
                       "does not exist, Montblanc answers HTTP 404 and the "
                       "run will report that rather than guessing.", locale)

    if not args.url and args.query:
        if args.mode == "product":
            p.error("--mode product needs a --url: a product is one page at "
                    "one address, and --query describes a search.")
        args.mode = "search"
        args.url = search_url(args.query, locale, sort=args.sort,
                              page_size=args.page_size)
        logger.info("Built the search URL from --query: %s", args.url)
    elif not args.url and args.category:
        # `--category` is doing double duty — a path to build a URL from when
        # there is no --url, and a label to tag rows with when there is. That
        # is the family's flag and this is the reading that makes it useful
        # on a site whose category paths ARE the addresses.
        args.url = category_url(args.category, locale, sort=args.sort,
                                page_size=args.page_size)
        logger.info("Built the listing URL from --category: %s", args.url)

    if not args.url:
        p.error("no --url given and no --query/--category: pass a "
                "montblanc.com URL, or --query 'fountain pen', or --category "
                "'bags/backpacks'. MONTBLANC_URL in the environment or in "
                ".env works too.")

    supported, why = is_supported_url(args.url)
    if not supported:
        # Refused rather than attempted. This parser reads Montblanc's own
        # JSON-LD and its `-MB{id}.html` URL shape; pointing it at another
        # site would not fail loudly, it would return zero rows and look like
        # an empty result. The REASON is given, because "is not a
        # Montblanc site" about a host that plainly is one sends the reader
        # hunting a typo they did not make.
        p.error(f"{args.url!r} {why}.")

    if args.mode == "product" and not is_product_url(args.url):
        p.error(f"--mode product expects a product URL ending in "
                f"-MB{{id}}.html; {args.url!r} is not one. A category "
                f"listing is --mode category.")
    if args.mode != "product" and is_product_url(args.url):
        p.error(f"{args.url!r} is a single product page. Use --mode product "
                f"for it — which reads its whole variant table — or pass a "
                f"category or /search URL.")

    if args.mode == "product" and args.pages != 1:
        # Said out loud rather than silently ignored: a user who passed
        # --pages 5 expects five pages of something.
        logger.warning("--pages %d is ignored in --mode product: there is one "
                       "page to read. It still emits one row per variant, so "
                       "the output is not one row. The run status will say "
                       "single_page_mode.", args.pages)
        args.pages = 1
    if args.mode == "product" and args.sort != DEFAULT_SORT:
        logger.warning("--sort is ignored in --mode product: one product's "
                       "variant table has no ordering to ask for.")
    if args.page_size < 1:
        p.error("--page-size must be at least 1")
    if args.retries < 1:
        # `range(1, args.retries + 1)` is empty for 0 and for negatives, so
        # the navigation loop never runs: the engine reports the page as
        # BLOCKED, 39 bytes, and prints advice about the site refusing us —
        # for a request it never sent. Presenting a non-request as a site
        # refusal is exactly the "never present a guess as a fact" rule, so
        # this is refused at the CLI rather than fixed up silently.
        p.error("--retries must be at least 1 (it counts ATTEMPTS, not extra "
                "retries, so 1 means 'try once and do not retry'). %d would "
                "skip the navigation entirely and then report the page as "
                "blocked." % args.retries)
    if args.pages < 1:
        p.error("--pages must be at least 1")
    if args.concurrency < 1:
        p.error("--concurrency must be at least 1 (it counts workers)")
    # Negative pauses and budgets are refused rather than clamped: a negative
    # delay reached time.sleep() as a ValueError mid-run, and a negative
    # block-retry count silently meant "no retries".
    for flag, value in (("--delay", args.delay),
                        ("--retry-delay", args.retry_delay),
                        ("--proxy-block-retries", args.proxy_block_retries)):
        if value < 0:
            p.error("%s must be 0 or more, got %s" % (flag, value))
    return args


if __name__ == "__main__":
    args = parse_args()
    if args.fingerprint and not args.twocaptcha_key:
        logger.error("--fingerprint needs --twocaptcha-key (the Fingerprint "
                     "API uses the same key, though it's a separate "
                     "subscription from solving).")
        sys.exit(2)
    if args.fingerprint and args.cdp_endpoint:
        logger.warning("--fingerprint is ignored with --cdp-endpoint: the "
                       "remote browser supplies its own.")
    try:
        sys.exit(scrape(args))
    except ProxyError as e:
        logger.error("%s", e)
        sys.exit(2)
    except Exception as e:
        # A remote browser that will not accept the connection is a REMOTE
        # API failure (exit 5), not a crash in this code (exit 1) and not bad
        # usage (exit 2). The distinction earns its keep on the commonest
        # one: `profile_locked` means another run still holds this `pid`, and
        # a harness that sees exit 1 goes looking for a bug in the scraper
        # instead of waiting or passing a different pid.
        text = _mask_credentials(str(e))
        if ("profile_locked" in text or "connect to --cdp-endpoint" in text
                or "rejected WebSocket connection" in text):
            logger.error("%s", text)
            sys.exit(EXIT_API_ERROR)
        raise
