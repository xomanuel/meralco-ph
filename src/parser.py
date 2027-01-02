"""MERALCO API - Residential Bills PDF Parser."""

import calendar
import io
import logging
import os
import re
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from typing import Literal, TypedDict
from urllib.parse import unquote, urljoin

import pdfplumber
from dateutil.relativedelta import relativedelta

logger = logging.getLogger(__name__)

PDF_BASE_URL = "https://meralcomain.s3.ap-southeast-1.amazonaws.com"
MERALCO_DOCUMENTS_BASE_URL = "https://www.meralco.com.ph/uploads/documents"
MERALCO_RATES_PAGE_URL = (
    "https://www.meralco.com.ph/residential/rates-and-charges"
)

PDF_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), ".cache", "pdf"
)

PdfRow = list[str | None]
Trend = Literal["up", "down", "stable"]


class ParsedRate(TypedDict):
    kwh: int
    rate: float


class RateEntry(TypedDict):
    kwh: int
    rate: float
    rate_change: float | None
    rate_change_percent: float | None
    trend: Trend | None


class MeralcoRatesMeta(TypedDict):
    timestamp: str
    source: str | None


class MeralcoRatesResult(TypedDict):
    success: bool
    error: str | None
    warning: str | None
    date: str | None
    generation_charge: float | None
    data: list[RateEntry] | None
    meta: MeralcoRatesMeta


class HistoricalMonth(TypedDict):
    date: str | None
    generation_charge: float | None
    data: list[RateEntry] | None


class HistoricalRatesResult(TypedDict):
    success: bool
    error: str | None
    months: list[HistoricalMonth] | None


class _ParsedMonth(TypedDict):
    entries: list[ParsedRate]
    generation_charge: float | None
    billing_date: str | None


class _PdfLinkParser(HTMLParser):
    """Collect links and their visible text from an HTML page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag.lower() != "a":
            return

        href = dict(attrs).get("href")
        if href:
            self._href = href
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._text)))
            self._href = None
            self._text = []


def get_pdf_url(target_date: datetime) -> str:
    """Generate the legacy S3 URL."""
    month = f"{target_date.month:02d}"
    year = target_date.year
    return (
        f"{PDF_BASE_URL}/{year}-{month}/"
        f"{month}-{year}_residential_bills.pdf"
    )


def get_document_pdf_url(target_date: datetime) -> str:
    """Generate the current Meralco document URL."""
    return (
        f"{MERALCO_DOCUMENTS_BASE_URL}/"
        f"{target_date.month:02d}-{target_date.year}-Residential-Bills-1.pdf"
    )


def get_regulatory_pdf_url(target_date: datetime) -> str:
    """Generate the regulatory rates folder URL (new site layout)."""
    return (
        f"{MERALCO_DOCUMENTS_BASE_URL}/regulatory/rates/"
        f"{target_date.year}-{target_date.month:02d}/"
        f"{target_date.month:02d}-{target_date.year}-residential-bills.pdf"
    )


def discover_residential_pdf_urls(target_date: datetime) -> list[str]:
    """Find Residential Bills PDFs for the requested month, newest first.

    Handles both the named-file layout (``MM-YYYY-Residential-Bills*.pdf``)
    and the hash-named ``source-delta`` layout, where the month is only
    visible in the link text.
    """
    try:
        with urllib.request.urlopen(
            MERALCO_RATES_PAGE_URL, timeout=30
        ) as response:
            html = response.read().decode("utf-8", errors="replace")
    except Exception as exc:
        logger.warning("Failed to read Meralco rates page: %s", exc)
        return []

    parser = _PdfLinkParser()
    parser.feed(html)

    target_month = (target_date.year, target_date.month)
    candidates: list[tuple[tuple[int, int], str]] = []

    for href, text in parser.links:
        label = unquote(f"{href} {text}").lower()

        if ".pdf" not in label:
            continue

        # Hash-named source-delta uploads: month is in the path, not the
        # filename. The download/parse loop filters out non-bills PDFs.
        if "source-delta" in label:
            date_match = re.search(r"(20\d{2})-(0[1-9]|1[0-2])-\d{2}", label)
            if not date_match:
                continue
            year = int(date_match.group(1))
            month = int(date_match.group(2))
            if (year, month) <= target_month:
                absolute_url = urljoin(MERALCO_RATES_PAGE_URL, href)
                candidates.append(((year, month), absolute_url))
            continue

        if "residential" not in label or "bill" not in label:
            continue

        match = re.search(r"(0[1-9]|1[0-2])[-_/](20\d{2})", label)
        if not match:
            continue

        month = int(match.group(1))
        year = int(match.group(2))
        document_month = (year, month)

        if document_month <= target_month:
            absolute_url = urljoin(MERALCO_RATES_PAGE_URL, href)
            candidates.append((document_month, absolute_url))

    if not candidates:
        logger.warning(
            "No Residential Bills PDF found on Meralco rates page"
        )
        return []

    candidates.sort(reverse=True)
    selected = [url for _, url in candidates]
    logger.info("Discovered Residential Bills PDFs: %s", selected)
    return selected


def discover_residential_pdf_url(target_date: datetime) -> str | None:
    """Newest Residential Bills PDF for the requested month."""
    urls = discover_residential_pdf_urls(target_date)
    return urls[0] if urls else None


def get_month_pdf_urls(target_date: datetime) -> list[str]:
    """Candidate PDF URLs for a month, in preference order."""
    urls: list[str] = list(discover_residential_pdf_urls(target_date))

    urls.append(get_document_pdf_url(target_date))
    urls.append(get_regulatory_pdf_url(target_date))
    urls.append(get_pdf_url(target_date))

    return urls


def get_month_pdf_url(target_date: datetime) -> str:
    """Use page discovery, then known URL patterns as fallbacks."""
    discovered = discover_residential_pdf_url(target_date)
    if discovered:
        return discovered

    return get_document_pdf_url(target_date)


NON_LIFELINE_MARKER = "For Non-Lifeline Customers"
GENERATION_CHARGE_HEADER = "generation charge"


def _last_non_lifeline_start(rows: list[PdfRow]) -> int | None:
    starts = [
        i
        for i, row in enumerate(rows)
        if row and (row[0] or "").strip() == NON_LIFELINE_MARKER
    ]
    return starts[-1] if starts else None


def _parse_number(cell: str | None) -> float | None:
    try:
        return float(
            (cell or "").strip().replace(" ", "").replace(",", "")
        )
    except ValueError:
        return None


def parse_residential_bills(rows: list[PdfRow]) -> list[ParsedRate]:
    """Extract per-kWh rates from the residential bills table."""
    start = _last_non_lifeline_start(rows)
    if start is None:
        return []

    result: list[ParsedRate] = []

    for row in rows[start + 1 :]:
        if not row:
            continue

        first = (row[0] or "").strip()
        if not first.isdigit():
            break

        rate = _parse_number(row[-1])
        if rate is None:
            continue

        result.append({"kwh": int(first), "rate": rate})

    return result


def parse_generation_charge(rows: list[PdfRow]) -> float | None:
    """Extract the generation charge from the table."""
    start = _last_non_lifeline_start(rows)
    if start is None:
        return None

    column = next(
        (
            i
            for row in rows
            for i, cell in enumerate(row)
            if " ".join((cell or "").split()).lower()
            == GENERATION_CHARGE_HEADER
        ),
        None,
    )

    if column is None:
        return None

    return next(
        (
            _parse_number(row[column])
            for row in rows[start + 1 :]
            if len(row) > column
            and (row[0] or "").strip().isdigit()
        ),
        None,
    )


def compute_rate_changes(
    current_entries: list[ParsedRate],
    previous_entries: list[ParsedRate] | None,
) -> list[RateEntry]:
    """Add changes and trend compared with the previous month."""
    previous_map = {
        entry["kwh"]: entry["rate"]
        for entry in (previous_entries or [])
    }

    result: list[RateEntry] = []

    for entry in current_entries:
        previous_rate = previous_map.get(entry["kwh"])

        if previous_rate is None:
            change = None
            percent = None
            trend = None
        else:
            change = round(entry["rate"] - previous_rate, 4)
            percent = (
                round((change / previous_rate) * 100, 2)
                if previous_rate
                else None
            )

            if change > 0:
                trend = "up"
            elif change < 0:
                trend = "down"
            else:
                trend = "stable"

        result.append(
            {
                "kwh": entry["kwh"],
                "rate": entry["rate"],
                "rate_change": change,
                "rate_change_percent": percent,
                "trend": trend,
            }
        )

    return result


def _get_cache_path(url: str) -> str:
    filename = url.rsplit("/", 1)[-1]
    return os.path.join(PDF_CACHE_DIR, filename)


def download_pdf(url: str) -> bytes | None:
    """Download a PDF with disk caching."""
    cache_path = _get_cache_path(url)

    if os.path.exists(cache_path):
        logger.info("Using cached PDF: %s", cache_path)
        with open(cache_path, "rb") as file:
            return file.read()

    try:
        logger.info("Downloading PDF: %s", url)
        os.makedirs(PDF_CACHE_DIR, exist_ok=True)

        request = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (meralco-ph)"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            pdf_bytes = response.read()

        with open(cache_path, "wb") as file:
            file.write(pdf_bytes)

        return pdf_bytes

    except Exception as exc:
        logger.error("Failed to download PDF from %s: %s", url, exc)
        return None


def _cleanup_old_pdfs(keep_urls: list[str]) -> None:
    if not os.path.exists(PDF_CACHE_DIR):
        return

    keep_filenames = {
        url.rsplit("/", 1)[-1]
        for url in keep_urls
    }

    for filename in os.listdir(PDF_CACHE_DIR):
        if filename.endswith(".pdf") and filename not in keep_filenames:
            filepath = os.path.join(PDF_CACHE_DIR, filename)
            logger.info("Cleaning up old cached PDF: %s", filename)
            os.remove(filepath)


_MONTH_INDEX = {
    name.lower(): index
    for index, name in enumerate(calendar.month_name)
    if name
}
_MONTH_INDEX.update({
    name[:3].lower(): index
    for index, name in enumerate(calendar.month_name)
    if name
})

MONTH_REGEX = re.compile(
    "(" + "|".join(
        name for name in calendar.month_name if name
    ) + r")\s+(\d{4})",
    re.IGNORECASE,
)

# Short forms like "May-26", "Jun-26", "Mar 26" used in newer bill PDFs.
SHORT_MONTH_REGEX = re.compile(
    "(" + "|".join(
        name[:3] for name in calendar.month_name if name
    ) + r")[- ](\d{2})",
    re.IGNORECASE,
)


def _format_short_billing_date(match: re.Match[str]) -> str:
    month = _MONTH_INDEX[match.group(1).lower()]
    year = 2000 + int(match.group(2))
    return f"{month:02d}/{year}"


def _format_billing_date(match: re.Match[str]) -> str:
    month = _MONTH_INDEX[match.group(1).lower()]
    year = int(match.group(2))
    return f"{month:02d}/{year}"


def _extract_billing_date(rows: list[PdfRow]) -> str | None:
    for row in rows:
        if not row:
            continue

        for cell in row:
            if not cell:
                continue

            match = MONTH_REGEX.search(str(cell))
            if match:
                return _format_billing_date(match)

            short = SHORT_MONTH_REGEX.search(str(cell))
            if short:
                return _format_short_billing_date(short)

    return None


def _parse_single_month(pdf_bytes: bytes) -> _ParsedMonth | None:
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            if not pdf.pages:
                return None

            tables = pdf.pages[0].extract_tables()
            if not tables:
                return None

            rows: list[PdfRow] = [
                row
                for table in tables
                for row in table
            ]

            entries = parse_residential_bills(rows)
            if not entries:
                return None

            billing_date = _extract_billing_date(rows)

            if not billing_date:
                page_text = pdf.pages[0].extract_text() or ""
                match = MONTH_REGEX.search(page_text)

                if match:
                    billing_date = _format_billing_date(match)
                else:
                    short = SHORT_MONTH_REGEX.search(page_text)
                    if short:
                        billing_date = _format_short_billing_date(short)

            return {
                "entries": entries,
                "generation_charge": parse_generation_charge(rows),
                "billing_date": billing_date,
            }

    except Exception as exc:
        logger.error("Error parsing PDF: %s", exc)
        return None


def get_meralco_rates() -> MeralcoRatesResult:
    """Fetch current and previous month rates."""
    now = datetime.now()

    meta: MeralcoRatesMeta = {
        "timestamp": now.isoformat(),
        "source": None,
    }

    current_url = get_month_pdf_url(now)
    current_bytes = download_pdf(current_url)
    current_parsed = (
        _parse_single_month(current_bytes)
        if current_bytes
        else None
    )

    warning: str | None = None

    if not current_parsed:
        logger.warning(
            "Current month failed, trying previous month..."
        )

        previous_month = now - relativedelta(months=1)
        current_url = get_month_pdf_url(previous_month)
        current_bytes = download_pdf(current_url)
        current_parsed = (
            _parse_single_month(current_bytes)
            if current_bytes
            else None
        )

        if not current_parsed:
            return {
                "success": False,
                "error": (
                    "Could not find rate information for "
                    "current or previous month"
                ),
                "warning": None,
                "date": None,
                "generation_charge": None,
                "data": None,
                "meta": meta,
            }

        warning = (
            f"{now.strftime('%B %Y')} rates not yet available. "
            f"Using {previous_month.strftime('%B %Y')} rates instead."
        )

        previous_for_diff = previous_month - relativedelta(months=1)

    else:
        previous_for_diff = now - relativedelta(months=1)

    previous_url = get_month_pdf_url(previous_for_diff)
    previous_bytes = download_pdf(previous_url)
    previous_parsed = (
        _parse_single_month(previous_bytes)
        if previous_bytes
        else None
    )

    previous_entries = (
        previous_parsed["entries"]
        if previous_parsed
        else None
    )

    entries_with_changes = compute_rate_changes(
        current_parsed["entries"],
        previous_entries,
    )

    meta["source"] = current_url

    _cleanup_old_pdfs([current_url, previous_url])

    return {
        "success": True,
        "error": None,
        "warning": warning,
        "date": current_parsed["billing_date"],
        "generation_charge": current_parsed["generation_charge"],
        "data": entries_with_changes,
        "meta": meta,
    }


def get_historical_rates(months: int = 12) -> HistoricalRatesResult:
    """Fetch rates for the last `months` months (newest first).

    Each month is parsed from its residential bills PDF. Months whose
    PDF cannot be found or parsed are skipped. Rate changes are computed
    against the previous month when available.
    """
    if months < 1:
        return {
            "success": False,
            "error": "months must be >= 1",
            "months": None,
        }

    now = datetime.now()
    fetched_urls: list[str] = []
    history: list[HistoricalMonth] = []

    for offset in range(months):
        target = now - relativedelta(months=offset)
        parsed_month: _ParsedMonth | None = None
        used_url: str | None = None

        for url in get_month_pdf_urls(target):
            pdf_bytes = download_pdf(url)
            if not pdf_bytes:
                continue

            parsed = _parse_single_month(pdf_bytes)
            if parsed:
                parsed_month = parsed
                used_url = url
                break

            logger.warning(
                "Failed to parse PDF for %s at %s",
                target.strftime("%Y-%m"),
                url,
            )

        if not parsed_month:
            logger.warning(
                "No PDF available for %s, skipping",
                target.strftime("%Y-%m"),
            )
            continue

        fetched_urls.append(used_url or "")
        history.append(
            {
                "date": parsed_month["billing_date"],
                "generation_charge": parsed_month["generation_charge"],
                "data": parsed_month["entries"],
            }
        )

    if not history:
        return {
            "success": False,
            "error": "No historical rate data available",
            "months": None,
        }

    # Compute month-over-month changes (newest month vs older month).
    for index, month in enumerate(history):
        previous = history[index + 1] if index + 1 < len(history) else None
        month["data"] = compute_rate_changes(
            month["data"] or [],
            previous["data"] if previous else None,
        )

    _cleanup_old_pdfs(fetched_urls)

    return {
        "success": True,
        "error": None,
        "months": history,
    }


def main() -> None:
    import json

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    logger.info("Fetching MERALCO electricity rates...")
    rates = get_meralco_rates()
    print(json.dumps(rates, indent=2, default=str))


if __name__ == "__main__":
    main()
