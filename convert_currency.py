import pandas as pd

# FX rates to USD (mid-range approximate).
# AUD: 1 AUD ≈ 0.65 USD (BHP convention: amounts reported in USD)
# NZD: 1 NZD ≈ 0.60 USD
# CLP: 1 CLP ≈ 0.0011 USD
# XOF: West African CFA franc (Senegal/Woodside operations) ≈ 0.0017 USD
# MXN: Mexican Peso (Woodside Trion) ≈ 0.058 USD
FX = {
    "AUD": 0.65,
    "USD": 1.0,
    "CLP": 0.0011,
    "NZD": 0.60,
    "EUR": 1.08,
    "GBP": 1.26,
    "XOF": 0.0017,
    "MXN": 0.058,
}

# For Woolworths (AUD-reporting): FX to AUD
FX_TO_AUD = {
    "AUD": 1.0,
    "USD": 1.55,
    "NZD": 0.91,
    "CLP": 0.0018,
    "EUR": 1.66,
    "GBP": 1.94,
}

# Reverse map of generate_dirty.py UNIT_VARIANTS: dirty variant → canonical
# IMPORTANT: Only map clearly non-canonical dirty variants. Do NOT add "item" here because
# "ITEM" is a valid canonical unit code in some configs (e.g. Woodside). Mapping "item" → EA
# incorrectly converts valid ITEM codes to EA and hurts accuracy.
# Per instructions: "each, pcs, piece, items, no." → EA (not "item" singular).
UNIT_NORMALISE = {
    # EA
    "each": "EA", "pcs": "EA", "piece": "EA", "items": "EA", "no.": "EA",
    # L
    "litre": "L", "litres": "L", "ltr": "L",
    # T
    "tonne": "T", "tonnes": "T", "mt": "T",
    # KG
    "kg": "KG", "kgs": "KG", "kilogram": "KG",
    # HR
    "hour": "HR", "hours": "HR", "hr": "HR", "hrs": "HR", "hrs": "HR",
    # M
    "metre": "M", "metres": "M", "mtr": "M",
    # M2
    "sqm": "M2", "sq m": "M2", "square metres": "M2",
    # M3
    "m3": "M3", "cubic metres": "M3", "cbm": "M3",
    # DAY
    "day": "DAY", "days": "DAY",
    # LS
    "lump sum": "LS", "lumpsum": "LS", "l/s": "LS",
}


def clean_number(x):
    """
    Parse a potentially dirty number string to float.
    Handles currency prefixes, US format (1,234.56) and European format (1.234,56).
    Returns None for unparseable values.
    """
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    s = str(x).strip()
    if s in ("", "nan", "None", "__REQUIRES_HUMAN__"):
        return None
    # Remove currency prefixes (longer strings first)
    for prefix in ["AUD$", "USD$", "AUD ", "USD ", "CLP ", "AUD", "USD", "CLP", "$ ", "$", "€", "£"]:
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
            break
    if not s:
        return None
    has_dot   = "." in s
    has_comma = "," in s
    if has_dot and has_comma:
        if s.rfind(",") > s.rfind("."):
            # European: "25.190,99" → "25190.99"
            s = s.replace(".", "").replace(",", ".")
        else:
            # US: "1,234.56" → "1234.56"
            s = s.replace(",", "")
    elif has_comma:
        parts = s.split(",")
        # Two digits after single comma → decimal separator
        if len(parts) == 2 and len(parts[1]) == 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        return float(s)
    except (ValueError, TypeError):
        return None


def normalise_unit(val):
    """Map a dirty unit variant to its canonical form. Returns unchanged if unknown."""
    if pd.isna(val):
        return val
    s = str(val).strip()
    return UNIT_NORMALISE.get(s.lower(), s)  # preserve case for already-canonical values


def convert_currency(df):
    """
    1. Normalise 'amount' column to clean float.
    2. Normalise 'unit_price' column to clean float (same dirty format).
    3. Recalculate home-currency amount column (amount_usd or amount_aud).
    4. Normalise 'unit' column to canonical code.

    Detects whether the dataframe uses amount_usd (BHP-style, USD-reporting)
    or amount_aud (Woolworths-style, AUD-reporting) and applies the correct FX.
    """
    changes = []

    # Detect which home-currency column exists
    if "amount_aud" in df.columns:
        home_col = "amount_aud"
        fx_table = FX_TO_AUD
        home_currency = "AUD"
    else:
        home_col = "amount_usd"
        fx_table = FX
        home_currency = "USD"

    for i, r in df.iterrows():
        # --- Normalise amount ---
        raw_amt = r["amount"]
        amt = clean_number(raw_amt)
        if amt is None:
            df.at[i, "amount"] = "__REQUIRES_HUMAN__"
        elif str(raw_amt) != str(amt):
            changes.append((i, "amount", raw_amt, amt, "amount_clean"))
            df.at[i, "amount"] = amt

        # --- Normalise unit_price ---
        raw_up = r.get("unit_price")
        if pd.notna(raw_up) and str(raw_up) != "__REQUIRES_HUMAN__":
            up = clean_number(raw_up)
            if up is not None and str(raw_up) != str(up):
                changes.append((i, "unit_price", raw_up, up, "unit_price_clean"))
                df.at[i, "unit_price"] = up

        # --- Normalise unit ---
        raw_unit = r.get("unit")
        if pd.notna(raw_unit):
            canonical = normalise_unit(raw_unit)
            if canonical != raw_unit:
                changes.append((i, "unit", raw_unit, canonical, "unit_normalise"))
                df.at[i, "unit"] = canonical

        # --- Recalculate home-currency amount ---
        cur = str(r.get("currency", "")).strip().upper() if pd.notna(r.get("currency")) else None
        if amt is None or not cur or cur not in fx_table:
            df.at[i, home_col] = "__REQUIRES_HUMAN__"
            continue
        home_amt = round(amt * fx_table[cur], 2)
        changes.append((i, home_col, r.get(home_col), home_amt, "fx_convert"))
        df.at[i, home_col] = home_amt

    return df, changes
