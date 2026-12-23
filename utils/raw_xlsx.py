"""Download the RoadVision raw-video spreadsheet for a survey stretch."""

import os
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API_URL = "https://gis.roadvision.ai/api/raw-xlsx"
LIST_API_URL = f"{API_URL}/list"
TIMEOUT_SECONDS = 20
LIST_TIMEOUT_SECONDS = 5


class RawXlsxUnavailable(RuntimeError):
    """The matching raw XLSX is not ready or the upstream is temporarily down."""


def normalise_dn(value):
    """Day/night marker as the portal means it: ``"night"`` or ``""`` for day.

    RoadVision is not consistent about this field - the raw-XLSX inventory
    leaves it empty for a day survey while the defect-report inventory spells
    out ``"day"``.  Both mean the same thing, so both are accepted.
    """
    text = str(value or "").strip().casefold()
    if text in ("night", "n", "night_shift"):
        return "night"
    return ""


def normalise_label(value):
    """A RoadVision or survey label in upper case, without spaces or punctuation.

    The ampersand is kept: "3&4" and "34" are different stretches.
    """
    return re.sub(r"[^A-Za-z0-9&]", "", str(value or "")).upper()


def stretch_labels(*values):
    """The upper-case labels a section or UPC can be known by in RoadVision.

    A section such as ``7 & 33`` is listed as ``7&33`` (so ``733`` once the
    separators are removed), and it can also be a plain ``7`` or ``33``.  Each
    value therefore gives its whole label plus every part around ``&``.
    """
    labels = set()
    for value in values:
        text = str(value or "")
        # A combined UPC ("N/08086/01001/AS & N/02027/05010/AS") is one stretch
        # that only matches a file for the whole combination, so it is not split.
        # Plain section numbers ("7 & 33") are split, as before.
        parts = [text] if "/" in text else re.split(r"\s*&\s*", text)
        for part in [text, *parts]:
            label = normalise_label(part)
            if label:
                labels.add(label)
    return labels


def raw_xlsx_item_matches(item, section_no, upc_code, cycle_no, survey_type):
    """Whether one inventory entry is this survey's stretch and cycle."""
    if not isinstance(item, dict) or cycle_no is None:
        return False

    labels = stretch_labels(section_no, upc_code)
    if not labels:
        return False

    label = normalise_label(item.get("label"))
    try:
        item_cycle = int(item.get("cycle"))
    except (TypeError, ValueError):
        return False

    return label in labels and item_cycle == int(cycle_no)


def raw_xlsx_is_listed(section_no, upc_code, cycle_no, survey_type, files):
    """Whether the inventory contains this survey's stretch and cycle.

    The shift is ignored: RoadVision does not mark night files, so a file that
    is listed for the stretch and cycle counts for the survey.
    """
    if cycle_no is None:
        return False

    for item in files or []:
        if raw_xlsx_item_matches(item, section_no, upc_code, cycle_no, survey_type):
            return True

    return False


def list_raw_xlsx_files():
    """Return the RoadVision raw-XLSX inventory metadata.

    Cached briefly (see utils/ttl_cache.py): every dashboard load asks for it,
    and a slow or down RoadVision host must not hold each page for the timeout.
    """
    from utils.ttl_cache import cached_call

    return cached_call("rv_raw_xlsx_inventory", _fetch_raw_xlsx_files)


def _fetch_raw_xlsx_files():
    api_key = (os.getenv("RV_RAW_XLSX_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("RV_RAW_XLSX_API_KEY is not configured")

    request = Request(
        LIST_API_URL,
        headers={"X-API-Key": api_key, "Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=LIST_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RawXlsxUnavailable("RoadVision raw XLSX inventory is unavailable") from exc

    files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(files, list):
        raise RawXlsxUnavailable("RoadVision returned an invalid raw XLSX inventory")
    return files


def download_raw_xlsx(section_no, cycle_no, survey_type, inventory=None):
    """Return ``(xlsx_bytes, filename)`` for the survey's stretch and cycle.

    The filename is the one RoadVision lists for the file, so the attachment
    matches the RoadVision name.  Without a listing it is built by the portal.
    """
    api_key = (os.getenv("RV_RAW_XLSX_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("RV_RAW_XLSX_API_KEY is not configured")

    # RoadVision takes "7&33", not "7 & 33".
    stretch = re.sub(r"\s*&\s*", "&", str(section_no or "").strip())
    if not stretch or cycle_no is None:
        raise ValueError("A stretch number and cycle are required for the raw XLSX")

    is_night = str(survey_type or "").strip().casefold() == "night"
    params = {"stretch": stretch, "cycle": str(cycle_no)}

    request = Request(
        f"{API_URL}?{urlencode(params)}",
        headers={"X-API-Key": api_key},
    )
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            content = response.read()
    except HTTPError as exc:
        if exc.code not in (404, 502, 503, 504):
            raise
        raise RawXlsxUnavailable(
            f"RoadVision raw XLSX download failed for stretch {stretch}, "
            f"cycle {cycle_no}"
        ) from exc
    except (URLError, TimeoutError) as exc:
        raise RawXlsxUnavailable(
            f"RoadVision raw XLSX download failed for stretch {stretch}, "
            f"cycle {cycle_no}"
        ) from exc

    if not content.startswith(b"PK"):
        raise RawXlsxUnavailable(
            f"RoadVision returned an invalid raw XLSX for stretch {stretch}, "
            f"cycle {cycle_no}"
        )

    listed = next(
        (
            item
            for item in inventory or []
            if raw_xlsx_item_matches(item, section_no, None, cycle_no, survey_type)
            and item.get("file")
        ),
        None,
    )
    if listed is not None:
        return content, str(listed["file"])

    safe_stretch = re.sub(r"[^A-Za-z0-9_-]+", "_", stretch).strip("_")
    night_suffix = "_Night" if is_night else ""
    filename = f"Raw_Video_{safe_stretch}_Cycle{cycle_no}{night_suffix}.xlsx"
    return content, filename