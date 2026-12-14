"""
OtherMCP/job_liveness.py

Checks whether a job posting URL is still live. Learned from user feedback:
~27% of the jobs emailed as READY_TO_APPLY were later marked DELETED because the
posting page showed "not found" / "job deleted" (closed Greenhouse boards,
filled Workday/Oracle requisitions, removed Wellfound/Ashby listings).

Principle: FAIL OPEN. A job is only reported DEAD on definitive evidence.
Timeouts, bot-blocks (403/429), 5xx, TLS errors, unfamiliar page shapes all
return UNKNOWN, and callers must treat UNKNOWN as "keep the job".

Signatures (verified against real DELETED records):
  - Greenhouse (job-boards.greenhouse.io, boards.greenhouse.io, grnh.se):
        a closed job redirects to  /<board>?error=true  (HTTP 200, board index page)
  - Wellfound:  HTTP 410 "Page no longer available"
  - Ashby / Lever / most others: HTTP 404
  - Oracle HCM (CandidateExperience): page is JS-only, so ask the public REST API
        recruitingCEJobRequisitionDetails; a closed requisition returns items=[]
  - Workday (myworkdayjobs.com): page is JS-only, so ask the public CXS JSON API;
        HTTP 404 means gone (403/other => UNKNOWN, WAF-dependent)
"""

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Literal, NamedTuple, Optional
from urllib.parse import parse_qs, quote, urlparse

import requests

LivenessStatus = Literal["ALIVE", "DEAD", "UNKNOWN"]


class Liveness(NamedTuple):
    status: LivenessStatus
    reason: str


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
}
_TIMEOUT = 12  # seconds per request
_HEAD_BYTES = 65536  # enough to reach <title> without downloading whole SPA bundles

# Phrases that identify a "this job is gone" page when it is served with HTTP 200.
# Matched against <title> / first <h1> only — never the body — so a JD that merely
# contains the words "no longer" can't be misclassified.
_DEAD_PAGE_RX = re.compile(
    r"(job|position|posting|page|requisition|role|opening)\s+(was\s+|is\s+|has\s+been\s+)?"
    r"(not\s+found|no\s+longer\s+(available|exists?|open|accepting)|(been\s+)?(closed|expired|removed|filled|deleted))"
    r"|no\s+longer\s+(available|accepting\s+applications)"
    r"|page\s+no\s+longer\s+available"
    r"|\b(404|410)\b.*not\s+found"
    r"|oops.*(job|position).*(gone|not found)",
    re.IGNORECASE,
)
_TITLE_RX = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RX = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TAG_RX = re.compile(r"<[^>]+>")


def _is_greenhouse(host: str) -> bool:
    """True for Greenhouse-hosted boards (job-boards./boards.greenhouse.io) and the grnh.se shortener."""
    return host.endswith("greenhouse.io") or host == "grnh.se"


def _check_oracle_hcm(parsed) -> Optional[Liveness]:
    """Oracle Recruiting Cloud: .../sites/<CX_n>/job/<id>  or  .../sites/<CX_n>/requisitions/preview/<id>"""
    m = re.search(r"/sites/([^/]+)/(?:job|requisitions/preview)/(\d+)", parsed.path)
    if not m:
        return None
    site, req_id = m.group(1), m.group(2)
    api = (
        f"{parsed.scheme}://{parsed.netloc}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
        f"?finder=ById;Id=%22{quote(req_id)}%22,siteNumber={quote(site)}&onlyData=true"
    )
    resp = requests.get(api, headers=_HEADERS, timeout=_TIMEOUT)
    if resp.status_code != 200:
        return Liveness("UNKNOWN", f"Oracle HCM API HTTP {resp.status_code}")
    items = resp.json().get("items")
    if isinstance(items, list):
        return Liveness("ALIVE", "Oracle requisition open") if items else Liveness("DEAD", "Oracle requisition no longer listed")
    return Liveness("UNKNOWN", "Oracle HCM API returned unexpected shape")


def _check_workday(parsed) -> Optional[Liveness]:
    """Workday: /[locale/]<site>/job/<location>/<slug>  ->  /wday/cxs/<tenant>/<site>/job/<location>/<slug>"""
    m = re.match(r"^/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)(/job/.+)$", parsed.path)
    if not m:
        return None
    tenant = parsed.netloc.split(".")[0]
    api = f"{parsed.scheme}://{parsed.netloc}/wday/cxs/{tenant}/{m.group(1)}{m.group(2)}"
    resp = requests.get(api, headers={**_HEADERS, "Accept": "application/json"}, timeout=_TIMEOUT)
    if resp.status_code == 404:
        return Liveness("DEAD", "Workday posting returns 404")
    if resp.status_code == 200:
        return Liveness("ALIVE", "Workday posting found")
    return Liveness("UNKNOWN", f"Workday API HTTP {resp.status_code}")


def _check_generic(url: str) -> Liveness:
    resp = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT, allow_redirects=True, stream=True)
    try:
        final = resp.url or url
        final_parsed = urlparse(final)
        if _is_greenhouse(final_parsed.netloc.lower()) and parse_qs(final_parsed.query).get("error") == ["true"]:
            return Liveness("DEAD", "Greenhouse redirected to board index with error=true")
        if resp.status_code in (404, 410):
            return Liveness("DEAD", f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            return Liveness("UNKNOWN", f"HTTP {resp.status_code}")

        head = next(resp.iter_content(_HEAD_BYTES), b"").decode(resp.encoding or "utf-8", errors="ignore")
        for rx in (_TITLE_RX, _H1_RX):
            m = rx.search(head)
            if m:
                text = re.sub(r"\s+", " ", _TAG_RX.sub(" ", m.group(1))).strip()
                if _DEAD_PAGE_RX.search(text):
                    return Liveness("DEAD", f"Page says: '{text[:80]}'")
        return Liveness("ALIVE", "HTTP 200")
    finally:
        resp.close()


def check_job_url(url: Optional[str]) -> Liveness:
    """Classifies one job URL as ALIVE / DEAD / UNKNOWN. Never raises."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return Liveness("UNKNOWN", "no usable URL")
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()

        verdict: Optional[Liveness] = None
        if "oraclecloud.com" in host:
            verdict = _check_oracle_hcm(parsed)
        elif host.endswith("myworkdayjobs.com"):
            verdict = _check_workday(parsed)
        return verdict or _check_generic(url)
    except Exception as e:  # network errors, TLS errors, bad JSON ... => fail open
        return Liveness("UNKNOWN", f"{type(e).__name__}: {str(e)[:80]}")


def check_job_urls(urls: List[str], max_workers: int = 8) -> Dict[str, Liveness]:
    """Concurrent version; returns {url: Liveness}."""
    unique = list(dict.fromkeys(u for u in urls if u))
    if not unique:
        return {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(unique))) as ex:
        return dict(zip(unique, ex.map(check_job_url, unique)))
