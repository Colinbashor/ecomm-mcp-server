"""Shared plumbing for the Amazon Vendor Central (1P) connectors.

A brand can be hybrid on Amazon: one SP-API app authorized in BOTH a Vendor
Central and a Seller Central account, so two refresh tokens. Everything here reads the
VENDOR token, `SPAPI_VENDOR_REFRESH_TOKEN`.
`warehouse/connectors/amazon_orders._access_token` is hard-wired to the seller
token `SPAPI_REFRESH_TOKEN`. The one other caller of `access_token()` here is
`warehouse/brand_analytics.py`: when the brand is registered to the vendor
account, Brand Analytics runs on the vendor token (SPAPI_BA_ACCOUNT=vendor). A vendor call made with the seller token is a 403, and
a seller call made with the vendor token is a 403 too (verified 2026-11-30),
so mixing them up fails loudly rather than returning the wrong account's data.

Consumers:
  * amazon_vendor_sync.py              Vendor Retail Analytics reports (Reports API)
  * amazon_vendor_po_sync.py           purchase orders (Vendor Orders API, read-only)
  * amazon_vendor_remittance_sync.py   payments + deductions (Finance Remittance API, read-only)
  * amazon_vendor_forecast_sync.py     demand forecast (Reports API, no date range)
  * amazon_vendor_kiosk_sync.py        weekly analytics (Data Kiosk; its own query runner)
  * warehouse/brand_analytics.py       Brand Analytics reports (token only, via SPAPI_BA_ACCOUNT)

Every outbound call goes through `warehouse.net.request` (retries resets, 429
and 5xx). See docs/amazon-vendor.md for the report options, the retention
floor and the traps.
"""
from __future__ import annotations

import gzip
import json
import os
import time

from warehouse import net

HOSTS = {
    "NA": "https://sellingpartnerapi-na.amazon.com",
    "EU": "https://sellingpartnerapi-eu.amazon.com",
    "FE": "https://sellingpartnerapi-fe.amazon.com",
}
TOKEN_URL = "https://api.amazon.com/auth/o2/token"
REQUIRED_ENV = ("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET",
                "SPAPI_VENDOR_REFRESH_TOKEN", "SPAPI_MARKETPLACE_ID")

POLL_EVERY_SEC = 20
# Vendor reports finished in 1-6 min on 2026-11-30, but the Reports queue is
# shared and can sit far longer under load; poll well past that.
DEFAULT_TIMEOUT_MIN = 45
# A backfill submits many reports; after net.request's own 429 retries a
# still-empty createReport bucket gets this many 60 s waits before we give up.
CREATE_ATTEMPTS = 8

_token: dict[str, float | str] = {"value": "", "expires_at": 0.0}


class ReportFatal(RuntimeError):
    """Report finished FATAL. The message carries the document's errorDetails."""


class ReportNotYetAvailable(ReportFatal):
    """FATAL because the range runs past the last day Amazon has published.

    Vendor reports do NOT return a short pull for an unpublished day: the
    whole request fails, with this reason, even if six of seven days exist
    (verified 2026-11-30). Callers step the end date back and ask again."""


class ReportOutOfRange(ReportFatal):
    """FATAL because the range is past the maximum lookback (or otherwise a
    'prohibited date range'). Amazon uses ONE message for both an
    out-of-retention start and a WEEK range that is not Sun-Sat; for the DAY
    period this script always asks for, it means retention."""


class ReportCancelled(RuntimeError):
    """Amazon CANCELLED the report: no data for this window."""


def missing_env() -> list[str]:
    return [k for k in REQUIRED_ENV if not os.environ.get(k)]


def host() -> str:
    return HOSTS[os.environ.get("SPAPI_REGION", "NA").upper()]


def marketplace_id() -> str:
    return os.environ["SPAPI_MARKETPLACE_ID"]


def access_token() -> str:
    """LWA access token for the VENDOR account (cached ~58 min)."""
    if _token["value"] and time.time() < float(_token["expires_at"]):
        return str(_token["value"])
    resp = net.request("POST", TOKEN_URL, data={
        "grant_type": "refresh_token",
        "refresh_token": os.environ["SPAPI_VENDOR_REFRESH_TOKEN"],
        "client_id": os.environ["SPAPI_CLIENT_ID"],
        "client_secret": os.environ["SPAPI_CLIENT_SECRET"],
    }, timeout=60)
    if resp.status_code != 200:
        # Never echo the body verbatim: LWA errors are short, but keep secrets
        # out of logs on principle.
        raise RuntimeError(f"LWA token exchange (vendor) failed: HTTP {resp.status_code}")
    data = resp.json()
    _token["value"] = data["access_token"]
    _token["expires_at"] = time.time() + int(data.get("expires_in", 3600)) - 120
    return data["access_token"]


def _headers() -> dict:
    return {"x-amz-access-token": access_token(), "Content-Type": "application/json",
            "Accept": "application/json"}


def get_json(path: str, params: dict | None = None, sleep=None) -> dict:
    """GET an SP-API path with the vendor token. Raises on a non-200.

    getReportDocument shares createReport's tight bucket (~1/min after a
    burst): during a backfill a 429 outlasted net.request's ~70 s of retries
    and failed a finished report (2026-11-30). So a 429 that survives those
    gets the same one-minute waits createReport does."""
    sleep = sleep or time.sleep
    for attempt in range(CREATE_ATTEMPTS):
        resp = net.request("GET", f"{host()}{path}", headers=_headers(), params=params,
                           timeout=60)
        if resp.status_code == 429 and attempt < CREATE_ATTEMPTS - 1:
            sleep(60)
            continue
        break
    if resp.status_code != 200:
        raise RuntimeError(f"SP-API GET {path} HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


# ---- Reports API: create -> poll -> download --------------------------------

def create_report(report_type: str, start: str | None, end: str | None,
                  options: dict | None = None) -> str:
    """Submit one report for the inclusive day range [start, end]; return reportId.
    start/end None omits the range (GET_VENDOR_FORECASTING_REPORT takes none:
    it always returns the latest forecast).

    createReport throttles hard (about one a minute sustained); net.request
    already retries a 429 with backoff, and one more outer wait covers a
    bucket that is still empty after that."""
    body: dict = {"reportType": report_type, "marketplaceIds": [marketplace_id()]}
    if start:
        body["dataStartTime"] = f"{start}T00:00:00Z"
    if end:
        body["dataEndTime"] = f"{end}T23:59:59Z"
    if options:
        body["reportOptions"] = options
    for attempt in range(CREATE_ATTEMPTS):
        resp = net.request("POST", f"{host()}/reports/2021-06-30/reports",
                           headers=_headers(), json=body, timeout=60)
        if resp.status_code == 429 and attempt < CREATE_ATTEMPTS - 1:
            time.sleep(60)
            continue
        if resp.status_code not in (200, 202):
            raise RuntimeError(f"{report_type} create HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json()["reportId"]
    raise RuntimeError(f"{report_type} create throttled (429) after retries")


def download_document(doc_id: str) -> dict:
    """Fetch, gunzip (by magic bytes, not metadata) and parse a report document."""
    # The document URL is presigned and short-lived. If retries outlast it
    # (seen after the machine woke from sleep on 2026-12-01: ConnectionErrors,
    # then 403), fetch a fresh URL once instead of failing a finished report.
    for attempt in range(2):
        meta = get_json(f"/reports/2021-06-30/documents/{doc_id}")
        resp = net.request("GET", meta["url"], timeout=300)
        if resp.status_code != 403:
            break
    if resp.status_code != 200:
        raise RuntimeError(f"report document download HTTP {resp.status_code}")
    raw = resp.content
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw)


def _fatal(report_type: str, status: dict) -> ReportFatal:
    doc_id = status.get("reportDocumentId")
    reason = f"FATAL with no document ({status.get('processingStatus')})"
    if doc_id:
        try:
            body = download_document(doc_id)
            reason = str(body.get("errorDetails") or body)[:500]
        except Exception as exc:  # noqa: BLE001 -- best-effort reason
            reason = f"FATAL; could not read error document: {exc}"
    low = reason.lower()
    if "not yet available" in low:
        cls: type[ReportFatal] = ReportNotYetAvailable
    elif "prohibited date range" in low or "maximum lookback" in low:
        cls = ReportOutOfRange
    else:
        cls = ReportFatal
    return cls(f"{report_type} FATAL: {reason}")


def check_report(report_type: str, report_id: str) -> tuple[str, str | None]:
    """One status poll -> ('PENDING'|'DONE', doc_id). Raises on FATAL/CANCELLED."""
    try:
        st = get_json(f"/reports/2021-06-30/reports/{report_id}")
    except RuntimeError:
        return "PENDING", None  # a poll that failed is not a failed report
    status = st.get("processingStatus")
    if status == "DONE":
        return "DONE", st["reportDocumentId"]
    if status == "CANCELLED":
        raise ReportCancelled(f"{report_type} {report_id} CANCELLED (no data)")
    if status == "FATAL":
        raise _fatal(report_type, st)
    return "PENDING", None


def wait_report(report_type: str, report_id: str,
                timeout_min: int = DEFAULT_TIMEOUT_MIN,
                sleep=time.sleep) -> dict:
    """Poll one report to terminal and return its parsed document."""
    deadline = time.time() + timeout_min * 60
    while time.time() < deadline:
        sleep(POLL_EVERY_SEC)
        status, doc_id = check_report(report_type, report_id)
        if status == "DONE":
            return download_document(doc_id)
    raise TimeoutError(f"{report_type} {report_id} did not finish within {timeout_min} min")


def run_report(report_type: str, start: str | None, end: str | None, options: dict | None = None,
               timeout_min: int = DEFAULT_TIMEOUT_MIN, sleep=time.sleep) -> dict:
    report_id = create_report(report_type, start, end, options)
    return wait_report(report_type, report_id, timeout_min, sleep)
