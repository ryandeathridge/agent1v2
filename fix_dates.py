import re
import pandas as pd
from datetime import datetime, timedelta
from dateutil import parser as dateutil_parser

EXCEL_EPOCH = datetime(1899, 12, 30)

_D_MON_FMTS = [
    "%d-%b-%y", "%d-%b-%Y",
    "%d %B %Y", "%d %b %Y",
    "%d-%B-%Y", "%d-%B-%y",
    # space-separated short: '4-Jul-25'
]


def _fy_from_date(date_obj, fy_start_month=7):
    """Compute financial year label from a datetime (same logic as generate_clean.py)."""
    if date_obj.month >= fy_start_month:
        return f"FY{date_obj.year}"
    else:
        return f"FY{date_obj.year - 1}"


def _try_swap_month_day(s):
    """
    For a slash/dash separated date where both day and month <= 12 (ambiguous),
    return the alternative interpretation with month and day swapped.
    Returns a datetime or None.
    """
    sep = "/" if "/" in s else "-"
    parts = s.replace("-", "/").split("/")
    if len(parts) != 3:
        return None
    try:
        # swap first two parts
        swapped = f"{parts[1]}{sep}{parts[0]}{sep}{parts[2]}"
        return dateutil_parser.parse(swapped, dayfirst=True)
    except Exception:
        return None


def parse_date(val, idx):
    """
    Parse a potentially dirty date value to ISO 8601 YYYY-MM-DD string.

    Handling order (most-specific first to avoid ambiguity):
      1. Already a datetime / Timestamp object -> format directly
      2. Excel serial number (5-digit integer string)
      3. ISO format YYYY-MM-DD  -> return as-is (NO dayfirst, unambiguous)
      4. Compact YYYYMMDD       -> strptime directly
      5. d-Mon-yy / d Month YYYY patterns
      6. Everything else -> dateutil with dayfirst=True (AU convention)
    Returns a tuple (iso_str, is_ambiguous_slash) where is_ambiguous_slash=True
    means the date was a DD/MM or MM/DD ambiguous slash format.
    """
    if val is None:
        return None, False
    if isinstance(val, (datetime,)):
        return val.strftime("%Y-%m-%d"), False
    try:
        if isinstance(val, pd.Timestamp):
            return val.strftime("%Y-%m-%d"), False
    except Exception:
        pass

    s = str(val).strip()
    # Strip trailing time component (e.g. '2025-06-03 00:00:00')
    s = re.sub(r"\s+\d{1,2}:\d{2}.*", "", s).strip()

    if not s or s.lower() in ("nan", "none", "nat", ""):
        return None, False

    # 1. Excel serial number (5 digits, no letters)
    if re.fullmatch(r"\d{5}", s):
        try:
            dt = EXCEL_EPOCH + timedelta(days=int(s))
            return dt.strftime("%Y-%m-%d"), False
        except Exception:
            return "__REQUIRES_HUMAN__", False

    # 2. ISO YYYY-MM-DD  - do NOT use dayfirst; the format is unambiguous
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            datetime.strptime(s, "%Y-%m-%d")  # validate
            return s, False
        except ValueError:
            return "__REQUIRES_HUMAN__", False

    # 3. Compact YYYYMMDD
    if re.fullmatch(r"\d{8}", s):
        try:
            dt = datetime.strptime(s, "%Y%m%d")
            return dt.strftime("%Y-%m-%d"), False
        except ValueError:
            return "__REQUIRES_HUMAN__", False

    # 4. d-Mon-yy / d Month YYYY patterns (unambiguous - named month)
    for fmt in _D_MON_FMTS:
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y-%m-%d"), False
        except ValueError:
            continue

    # 5. All remaining ambiguous formats - use AU convention (dayfirst=True)
    # Detect whether this is a slash/dash format with both parts <= 12 (ambiguous)
    slash_match = re.fullmatch(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", s)
    is_ambiguous = False
    if slash_match:
        d1, d2 = int(slash_match.group(1)), int(slash_match.group(2))
        if d1 <= 12 and d2 <= 12:
            is_ambiguous = True

    try:
        dt = dateutil_parser.parse(s, dayfirst=True)
        return dt.strftime("%Y-%m-%d"), is_ambiguous
    except Exception:
        return "__REQUIRES_HUMAN__", False


def fix_dates(df, fy_start_month=7, date_range_start=None, date_range_end=None):
    """
    Fix date column in df. Uses multiple disambiguation signals for ambiguous slash dates:
      1. Financial year cross-check (existing): if dayfirst parse gives wrong FY, try swap.
      2. Date range validation (new): if one interpretation falls outside the company's
         operational date range, prefer the in-range interpretation. This is especially
         useful for dates near the start/end of the company's data window.
    """
    changes = []
    has_fy = "financial_year" in df.columns

    # Parse date range bounds once
    dt_range_start = None
    dt_range_end = None
    if date_range_start:
        try:
            dt_range_start = datetime.strptime(str(date_range_start)[:10], "%Y-%m-%d")
        except Exception:
            pass
    if date_range_end:
        try:
            dt_range_end = datetime.strptime(str(date_range_end)[:10], "%Y-%m-%d")
        except Exception:
            pass

    dates = list(df["date"])
    fy_vals = list(df["financial_year"]) if has_fy else [None] * len(df)
    result_dates = []

    for i, (v, fy_val) in enumerate(zip(dates, fy_vals)):
        parsed, is_ambiguous = parse_date(v, i)

        # If ambiguous slash date, apply disambiguation signals
        if is_ambiguous and parsed and parsed != "__REQUIRES_HUMAN__":
            s_clean = re.sub(r"\s+\d{1,2}:\d{2}.*", "", str(v).strip()).strip()
            dt_swapped = _try_swap_month_day(s_clean)
            swapped_str = dt_swapped.strftime("%Y-%m-%d") if dt_swapped else None

            resolved = False

            # Signal 1: FY cross-check (existing logic)
            if has_fy and pd.notna(fy_val):
                try:
                    dt_parsed = datetime.strptime(parsed, "%Y-%m-%d")
                    computed_fy = _fy_from_date(dt_parsed, fy_start_month)
                    expected_fy = str(fy_val).strip()

                    if computed_fy != expected_fy and swapped_str:
                        computed_fy_swap = _fy_from_date(dt_swapped, fy_start_month)
                        if computed_fy_swap == expected_fy:
                            parsed = swapped_str
                            resolved = True
                except Exception:
                    pass

            # Signal 2: Date range validation (new)
            # If one interpretation falls outside the company date range, prefer the other
            if not resolved and swapped_str and (dt_range_start or dt_range_end):
                try:
                    dt_dayfirst = datetime.strptime(parsed, "%Y-%m-%d")
                    dt_swap = datetime.strptime(swapped_str, "%Y-%m-%d")

                    # Check in-range status for each interpretation
                    def _in_range(dt):
                        if dt_range_start and dt < dt_range_start:
                            return False
                        if dt_range_end and dt > dt_range_end:
                            return False
                        return True

                    dayfirst_in = _in_range(dt_dayfirst)
                    swap_in = _in_range(dt_swap)

                    if dayfirst_in and not swap_in:
                        pass  # keep dayfirst (already parsed)
                    elif swap_in and not dayfirst_in:
                        parsed = swapped_str  # use swapped interpretation
                except Exception:
                    pass

        new = parsed if parsed is not None else v
        if str(new) != str(v):
            changes.append((i, "date", v, new, "standardized"))
        result_dates.append(new)

    df["date"] = result_dates
    return df, changes
