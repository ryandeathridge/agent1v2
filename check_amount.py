import pandas as pd

def _clean_num(x):
    """Parse a dirty number string to float. Returns None if unparseable."""
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    s = str(x).strip()
    if s in ("", "nan", "None", "__REQUIRES_HUMAN__"):
        return None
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
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif has_comma:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) == 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        return float(s)
    except (ValueError, TypeError):
        return None


def fix_amounts(df, tol_pct=0.05):
    """
    Validate and repair the quantity / unit_price / amount triangle.

    Strategy:
      - amount is the primary source of truth (always present in source data)
      - Only act when ALL THREE values (qty, unit_price, amount) are present
      - If qty * unit_price differs from amount by more than tol_pct:
          the unit_price is likely truncated or corrupted.
          Recompute unit_price = round(amount / qty, 2) to restore consistency.
      - NEVER fill in null values (we cannot tell if null is intentional or injected)
      - Flag amount as __REQUIRES_HUMAN__ only if it is completely unparseable
    """
    changes = []
    for i, r in df.iterrows():
        try:
            qty = _clean_num(r["quantity"])
            up  = _clean_num(r["unit_price"])
            amt = _clean_num(r["amount"])

            if amt is None:
                df.at[i, "amount"] = "__REQUIRES_HUMAN__"
                continue

            # Only check consistency when all three are present
            if qty is None or up is None or qty == 0:
                continue

            expected = round(qty * up, 2)
            diff_pct = abs(expected - amt) / max(abs(amt), 1)

            if diff_pct > tol_pct:
                # unit_price is likely truncated/corrupted; recompute from amount
                corrected_up = round(amt / qty, 2)
                changes.append((i, "unit_price", r["unit_price"], corrected_up, "recalc_unit_price"))
                df.at[i, "unit_price"] = corrected_up

        except Exception:
            df.at[i, "amount"] = "__REQUIRES_HUMAN__"
    return df, changes
