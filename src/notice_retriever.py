# requirements: lxml, beautifulsoup4

import logging
import time
import urllib.parse

import urllib3
from bs4 import BeautifulSoup, Tag
from urllib3.exceptions import InvalidHeader
from urllib3.util import Retry

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 6.1; Win64; x64; rv:47.0) Gecko/20100101 Firefox/47.0"
)
NOTICE_URL = "https://www.thegazette.co.uk/notice/"
NOTICE_FEED_URL_START = "https://www.thegazette.co.uk/all-notices/"
NOTICE_FEED_URL_END = "/notice/data.feed?categorycode-all=all&numberOfLocationSearches=1&location-distance-1=1&sort-by=latest-date&noticetypes=1101"
PAGE_SIZE = 5
MAX_ACCEPTED_RETRY_DELAY = 10
MIN_ACCEPTED_RETRY_DELAY = 3

HTTP_RETRIES = Retry(
    total=10,
    redirect=5,
    backoff_factor=0.1,
    status_forcelist=[500, 502, 503, 504, 506],
)
HTTP_HEADERS = {
    "User-Agent": USER_AGENT,
}

LOGGER = logging.getLogger(__name__)


class NoticeRetrievalError(Exception):
    """Raised when a Gazette response cannot be retrieved or parsed."""


def request_gazette(
    http: urllib3.PoolManager, url: str, resource: str
) -> urllib3.BaseHTTPResponse:
    # An empty 202 is not Gazette data. Only retry if the server explicitly
    # offers a short Retry-After, and never attempt to solve an access challenge.
    for attempt in range(2):
        response = http.request(
            "GET",
            url,
            headers=HTTP_HEADERS,
            timeout=4.0,
            retries=HTTP_RETRIES if attempt == 0 else False,
            redirect=attempt == 0,
        )
        action = (response.headers.get("x-amzn-waf-action") or "").strip().lower()
        if action in {"challenge", "captcha", "block"}:
            raise NoticeRetrievalError(
                f"{resource}: upstream access protection ({action}, HTTP {response.status})"
            )
        if response.status == 200:
            return response
        if response.status == 202:
            try:
                retry_after = HTTP_RETRIES.get_retry_after(response)
            except (InvalidHeader, ValueError):
                retry_after = None
            if (
                attempt == 0
                and retry_after is not None
                and retry_after <= MAX_ACCEPTED_RETRY_DELAY
            ):
                delay = max(MIN_ACCEPTED_RETRY_DELAY, retry_after)
                LOGGER.warning(
                    "%s: HTTP 202; retrying once after %s seconds", resource, delay
                )
                time.sleep(delay)
                continue
            raise NoticeRetrievalError(
                f"{resource}: upstream returned HTTP 202 instead of XML; "
                "verify authorised feed access if this persists"
            )
        raise NoticeRetrievalError(
            f"{resource}: request returned HTTP {response.status}"
        )
    raise AssertionError("unreachable request retry state")


def fetch_notice(http: urllib3.PoolManager, notice_id: str) -> str:
    res = request_gazette(
        http, f"{NOTICE_URL}{notice_id}/data.xml", f"Gazette notice {notice_id}"
    )

    # Parse the result as XML
    soup = BeautifulSoup(res.data, "xml")
    LOGGER.debug("Notice '%s': '%s'", notice_id, str(soup))

    # Find the element containing the notice text
    textEl = soup.find("div", {"about": "this:notifiableThing"}) or soup.find(
        "div", {"class": "content"}
    )
    if not textEl:
        LOGGER.error("Could not find notice text within notice xml: %s", str(soup))
        raise NoticeRetrievalError("Could not find notice text within notice xml")

    text = textEl.text
    text = " ".join(text.split())  # Remove excessive whitespace
    return text


def fetch_all_notices(http: urllib3.PoolManager, gazette: str, query: str, callback):
    LOGGER.debug(
        "Fetching feed from gazette '%s', with query '%s', and page sizes of %d",
        gazette,
        query,
        PAGE_SIZE,
    )

    # URL encode for addition to the URL
    query = urllib.parse.quote_plus(query)

    page_number = 1
    while True:
        feed_url = (
            f"{NOTICE_FEED_URL_START}{gazette}{NOTICE_FEED_URL_END}"
            f"&editon={gazette}&text={query}&results-page-size={PAGE_SIZE}"
            f"&results-page={page_number}"
        )
        res = request_gazette(
            http, feed_url, f"{gazette} Gazette feed page {page_number}"
        )

        # Parse the result as XML
        soup = BeautifulSoup(res.data, "xml")
        feed = soup.feed
        if feed is None:
            LOGGER.error(
                "Response for %s Gazette feed page %d did not contain a feed "
                "element (response prefix %r)",
                gazette,
                page_number,
                res.data[:1000],
            )
            raise NoticeRetrievalError("Could not find feed in response")
        LOGGER.debug("Page %d of feed: %s", page_number, str(soup))

        page_stop: str | None = None
        page_total: str | None = None
        for item in feed.children:
            if not isinstance(item, Tag):
                continue
            if item.name == "entry":
                notice_id = item.find("id")
                if not isinstance(notice_id, Tag) or notice_id.string is None:
                    LOGGER.error(
                        "Response for %s Gazette feed page %d contains an entry without an id",
                        gazette,
                        page_number,
                    )
                    raise NoticeRetrievalError("Could not find notice id in feed entry")
                callback({"id": notice_id.string})
            elif item.name in {"page-stop", "f:page-stop"}:
                page_stop = item.string
            elif item.name in {"total", "f:total"}:
                page_total = item.string

        # Check if there are any more pages
        if page_stop is None or page_total is None:
            LOGGER.error(
                "Response for %s Gazette feed page %d omitted pagination "
                "metadata (page-stop=%r, total=%r)",
                gazette,
                page_number,
                page_stop,
                page_total,
            )
            raise NoticeRetrievalError("Could not find feed pagination metadata")
        if int(page_stop) >= int(page_total):
            break
        page_number += 1


def get_notice_text(http: urllib3.PoolManager, notice_id: str) -> str:
    # The "id" field contains the notice id, but it is within a URL - have to remove the URL part before it
    ID_PREFIX = "https://www.thegazette.co.uk/id/notice/"
    id = notice_id
    if id.startswith(ID_PREFIX):
        id = id[len(ID_PREFIX) :]
    else:
        LOGGER.error("Unable to get notice id: %s", id)
        raise NoticeRetrievalError("Unable to get notice id")

    text = fetch_notice(http, id)
    LOGGER.debug("Fetched notice: %s", text)

    return text
