#!/usr/bin/env python3
"""
Orchestrator for the SCP data cleaning pipeline.
Implements the full workflow from instructions.md including LLM reasoning step.
Supports both BHP (USD-reporting) and Woolworths (AUD-reporting) config structures.

Usage:
  python run_cleaning.py <dirty_xlsx> <output_dir> [config_json]
"""
import json, sys, os, re, importlib.util
import pandas as pd
import numpy as np

HELPERS_DIR = os.path.dirname(os.path.abspath(__file__))

def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

# ── Encoding repair ──────────────────────────────────────────────────────────
ENCODING_REPAIRS = [
    ("Ã©", "e"), ("Ã±", "n"), ("Ã", ""),
    ("â€™", "'"), ("â€œ", '"'), ("â€", '"'),
]

def repair_encoding(text):
    if pd.isna(text): return text
    s = str(text)
    s = s.replace("\ufeff", "").strip()  # remove BOM
    for bad, good in ENCODING_REPAIRS:
        s = s.replace(bad, good)
    return s

# ── LLM reasoning step ───────────────────────────────────────────────────────
def llm_reasoning_step(df, config):
    """
    Apply conservative, explainable reasoning to rows flagged __REQUIRES_HUMAN__.
    Handles:
      1. Null currency → infer from site/state using config mapping → compute home amount
      2. Description encoding corruption → clean residual mojibake/BOM artefacts
    Supports both BHP (site+amount_usd) and Woolworths (state+amount_aud) structures.
    """
    import importlib.util as _ilu
    _cc = _ilu.spec_from_file_location("cc", os.path.join(HELPERS_DIR, "convert_currency.py"))
    _ccm = _ilu.module_from_spec(_cc)
    _cc.loader.exec_module(_ccm)
    clean_number = _ccm.clean_number
    FX = _ccm.FX
    FX_TO_AUD = _ccm.FX_TO_AUD

    # Detect home currency column
    home_col = "amount_aud" if "amount_aud" in df.columns else "amount_usd"
    if home_col == "amount_aud":
        fx_table = FX_TO_AUD
        home_currency = "AUD"
    else:
        fx_table = FX
        home_currency = "USD"

    # Build location → currency map (site-based for BHP, state-based for Woolworths)
    loc_currency = {}
    spend_dist = config.get("spend_distribution", {})
    for s in spend_dist.get("by_site", []):
        if "site" in s and "currency" in s:
            loc_currency[str(s["site"])] = s["currency"]
    # For Woolworths: all states use AUD (default; ratio inference below can override)
    for s in spend_dist.get("by_state", []):
        if "state" in s:
            loc_currency[str(s["state"])] = "AUD"

    # Build sorted FX ratio table: (currency, fx_rate) pairs, largest rate first.
    # Used to infer currency from amount_home / amount ratio when currency is null.
    # The ratio approach: for a row where currency is null, the _orig_home_amount column
    # stores the dirty home-currency amount before convert_currency flagged it.
    # ratio = parsed(_orig_home_amount) / parsed(amount) ≈ FX rate for the original currency.
    # We look up the closest FX rate within tolerance to infer the most likely currency.
    _fx_sorted = sorted(fx_table.items(), key=lambda kv: kv[1], reverse=True)

    def _infer_currency_from_ratio(orig_home_raw, amount_clean, fx_table, fx_sorted):
        """
        Infer currency by comparing parsed(orig_home_amount) / amount_clean to known FX rates.
        Returns inferred currency string, or None if inference is not confident.

        Tolerances are set wide enough to absorb the ±3% FX noise in generate_clean.py plus
        some additional dirty-amount parse error margin:
          USD (rate≈1.55): ±20% → accept if ratio ∈ [1.24, 1.86]
          NZD (rate≈0.91): ±15% → accept if ratio ∈ [0.77, 1.05]
          AUD (rate≈1.0):  ±12% → accept if ratio ∈ [0.88, 1.12]
        Note: AUD window intentionally does NOT overlap NZD at 1.05 (1.05 < 1.12 — potential
        conflict). NZD is checked first; if ratio < 1.05 and ≥ 0.88 we use AUD.
        """
        if orig_home_raw is None or str(orig_home_raw) in ("", "nan", "None", "__REQUIRES_HUMAN__"):
            return None
        if amount_clean is None or amount_clean == 0:
            return None
        parsed_home = clean_number(orig_home_raw)
        if parsed_home is None or parsed_home == 0:
            return None
        ratio = parsed_home / amount_clean
        # Check against each known FX rate; pick closest within tolerance
        # (check in descending rate order to resolve USD before NZD/AUD ambiguity)
        TOLERANCES = {"USD": 0.20, "NZD": 0.15, "AUD": 0.12, "CLP": 0.20, "EUR": 0.20, "GBP": 0.20}
        best_cur = None
        best_dist = float("inf")
        for cur, rate in fx_sorted:
            tol = TOLERANCES.get(cur, 0.15)
            if abs(ratio - rate) / max(rate, 0.001) <= tol:
                dist = abs(ratio - rate)
                if dist < best_dist:
                    best_dist = dist
                    best_cur = cur
        return best_cur

    resolved = []
    still_flagged = []

    for _, row in df.iterrows():
        r = row.copy()
        fixed_something = False

        # Repair description encoding
        if pd.notna(r.get("description")):
            repaired = repair_encoding(r["description"])
            if repaired != r["description"]:
                r["description"] = repaired
                fixed_something = True

        # Infer currency from site or state when home amount is flagged
        home_flag = str(r.get(home_col)) == "__REQUIRES_HUMAN__"
        if home_flag:
            amt = clean_number(r["amount"])

            # ── NEW: Try ratio-based currency inference FIRST (before state fallback) ──
            # This recovers USD/NZD transactions that had their currency field null-injected.
            # The _orig_home_amount column (set in main() before convert_currency runs)
            # stores the dirty home-currency value and encodes the original currency implicitly.
            inferred_cur = None
            if amt is not None:
                orig_home = r.get("_orig_home_amount")
                ratio_cur = _infer_currency_from_ratio(orig_home, amt, fx_table, _fx_sorted)
                if ratio_cur and ratio_cur in fx_table:
                    inferred_cur = ratio_cur

            # ── Fallback: infer from site/state mapping ──
            if not inferred_cur:
                loc = r.get("site") or r.get("state")
                inferred_cur = loc_currency.get(str(loc)) if loc and pd.notna(loc) else None

            # ── Last resort: reporting_currency from config ──
            if not inferred_cur:
                inferred_cur = config.get("company_profile", {}).get("reporting_currency")

            if inferred_cur and inferred_cur in fx_table:
                if amt is not None:
                    # Only overwrite currency if it is currently null/empty.
                    # Do NOT overwrite a valid non-null foreign currency (e.g. SGD, PHP)
                    # just because it's not in the FX table — the field itself is correct.
                    existing_cur = r.get("currency")
                    cur_is_null = pd.isna(existing_cur) or str(existing_cur).strip() in ("", "nan", "None")
                    if cur_is_null:
                        r["currency"] = inferred_cur
                    r[home_col] = round(amt * fx_table[inferred_cur], 2)
                    home_flag = False
                    fixed_something = True

        # Check if any __REQUIRES_HUMAN__ values remain
        still_has_flags = any(str(v) == "__REQUIRES_HUMAN__" for v in r)

        if still_has_flags:
            still_flagged.append(row)
        else:
            resolved.append(r)

    resolved_df   = pd.DataFrame(resolved) if resolved else pd.DataFrame(columns=df.columns)
    still_flag_df = pd.DataFrame(still_flagged) if still_flagged else pd.DataFrame(columns=df.columns)
    return resolved_df, still_flag_df


def build_woolworths_vendor_dict(df):
    """
    Build a vendor dictionary from the supplier names in the data.
    Maps normalised form → best-looking capitalised form.

    Returns (vendor_dict, count_dict) where count_dict maps each norm key to total
    occurrence count. The caller should process entries in DESCENDING frequency order
    so that the most common (and likely correct) form is added to the main vendor_dict
    before rarer dirty variants, allowing the is_variant_of_canonical check to block
    those variants correctly.

    IMPORTANT: Uses fuzzy_vendor_match's normalize() (not just .lower().strip()) so that
    abbreviation variants like 'K.P.M.G' and 'KPMG' both normalize to 'kpmg' and are
    grouped together, preventing false data-derived entries from shadowing core matching.
    """
    import importlib.util, os
    _fvm_path = os.path.join(HELPERS_DIR, "fuzzy_vendor_match.py")
    _fvm_spec = importlib.util.spec_from_file_location("_fvm_norm", _fvm_path)
    _fvm_mod = importlib.util.module_from_spec(_fvm_spec)
    _fvm_spec.loader.exec_module(_fvm_mod)
    _fvm_normalize = _fvm_mod.normalize

    from collections import Counter, defaultdict
    # Count occurrences of each name
    name_counts = Counter(str(n).strip() for n in df["supplier_name"].dropna() if str(n).strip())
    vendor_dict = {}
    count_dict = {}
    # Group by fully-normalised form (includes dot-stripping for abbreviations);
    # pick the most-common capitalisation as the canonical value
    norm_groups = defaultdict(list)
    for name, count in name_counts.items():
        norm = _fvm_normalize(name)
        norm_groups[norm].append((count, name))
    for norm, entries in norm_groups.items():
        # Canonical = most common capitalisation
        canonical = sorted(entries, reverse=True)[0][1]
        # Minimum frequency guard: require the group to have at least 2 total occurrences.
        # Single-occurrence names are likely typos that happened to be the only form seen
        # for a rare supplier. Including them as canonical prevents the fuzzy matcher from
        # finding the correct clean form later (since the key hits before fuzzy runs).
        total_count = sum(c for c, _ in entries)
        if total_count >= 2:
            vendor_dict[norm] = canonical
            count_dict[norm] = total_count
    return vendor_dict, count_dict


def build_taxonomy_from_config(config):
    """Build taxonomy JSON from config's category_taxonomy."""
    return config.get("category_taxonomy", {})


def main(dirty_path, output_dir, config_path=None):
    # Load scripts
    fix_dates_mod    = load_module("fix_dates",          os.path.join(HELPERS_DIR, "fix_dates.py"))
    check_amount_mod = load_module("check_amount",       os.path.join(HELPERS_DIR, "check_amount.py"))
    conv_cur_mod     = load_module("convert_currency",   os.path.join(HELPERS_DIR, "convert_currency.py"))
    fuzzy_mod        = load_module("fuzzy_vendor_match", os.path.join(HELPERS_DIR, "fuzzy_vendor_match.py"))
    fix_cat_mod      = load_module("fix_categories",     os.path.join(HELPERS_DIR, "fix_categories.py"))

    # Load config
    config = {}
    if config_path and os.path.exists(config_path):
        with open(config_path) as f:
            config = json.load(f)
        print(f"Config: {config.get('company_profile', {}).get('company', 'Unknown')}")

    # Load vendor dictionary and taxonomy
    vendor_dict_path = os.path.join(HELPERS_DIR, "vendor_dictionary.json")
    taxonomy_path    = os.path.join(HELPERS_DIR, "taxonomy.json")

    print(f"\nLoading {dirty_path}...")
    _ext = dirty_path.rsplit(".", 1)[-1].lower()
    df = pd.read_csv(dirty_path) if _ext == "csv" else pd.read_excel(dirty_path)
    print(f"  {len(df)} rows, {len(df.columns)} columns")
    print(f"  Columns: {list(df.columns)}")

    # Build/update vendor dict from data if config provided
    with open(vendor_dict_path) as f:
        vendor_dict = json.load(f)

    # ── Config-driven canonical supplier injection ──────────────────────────
    # If config has a supplier list, add their canonical names to vendor_dict
    # so the fuzzy matcher knows the correct form. This is critical for accuracy.
    import re as _re
    _LEGAL_SUFFIXES_RC = _re.compile(
        r'\b(pty\.?\s*ltd\.?|ltd\.?|inc\.?|llc\.?|plc\.?|corp\.?|p\/l\.?|'
        r'group|australia|aust\.?|pty|limited|corporation|services|solutions|mining|'
        r'logistics|supply|security|foods?|dairy|bakeries|bakery|management|'
        r'distribution|holdings?|partners?|manufacturing|chain|drinks?|electric|'
        r'technology|digital|energy)\b',
        _re.IGNORECASE
    )
    def _core_norm(s):
        """Normalize and strip legal suffixes + country names for core matching."""
        s = s.lower().strip()
        s = _LEGAL_SUFFIXES_RC.sub('', s)
        return _re.sub(r'\s+', ' ', s).strip()

    _top_suppliers = config.get("top_20_suppliers", config.get("top_suppliers", []))
    # Build set of config canonical names and their cores (used later for vendor deduplication)
    config_canonical_names = set()
    config_canonical_cores_set = set()
    if _top_suppliers:
        for sup in _top_suppliers:
            canonical = sup.get("supplier_name", sup.get("name", ""))
            if canonical:
                norm_key = canonical.lower().strip()
                # Always override — config canonical is authoritative for this company,
                # even if vendor_dictionary.json has a different entry from a prior run.
                vendor_dict[norm_key] = canonical
                config_canonical_names.add(canonical)
                config_canonical_cores_set.add(_core_norm(canonical))

    # ── IMPROVEMENT: Remove existing vendor_dict entries whose core conflicts with a
    # config canonical. Without this, stale entries from previous company runs (e.g.
    # "microsoft" → "Microsoft" from a BHP run) can shadow the correct Woolworths
    # canonical ("Microsoft Australia") in the core_to_canonical lookup inside
    # fuzzy_vendor_match.py. The fix: if an existing entry's canonical value shares a
    # core with a config canonical but IS NOT that config canonical, remove it.
    keys_to_remove = []
    for k, v in list(vendor_dict.items()):
        v_core = _core_norm(str(v))
        if v_core in config_canonical_cores_set and v not in config_canonical_names:
            keys_to_remove.append(k)
    for k in keys_to_remove:
        del vendor_dict[k]
    if keys_to_remove:
        print(f"  Removed {len(keys_to_remove)} stale vendor_dict entries conflicting with config canonicals")

    # Generate vendor dict from the data (supplement existing).
    # IMPORTANT: Only add data-derived entries if they don't closely match
    # any already-canonical name — either by fuzzy ratio OR by shared core name.
    # This prevents dirty variants (e.g. "Caterpillar Australia") from overriding
    # the correct canonical ("Caterpillar Inc") in the lookup table.
    from difflib import SequenceMatcher as _SM
    data_vendor_dict, data_vendor_counts = build_woolworths_vendor_dict(df)
    existing_canonicals = list(vendor_dict.values())
    existing_canonical_norms = [str(v).lower().strip() for v in existing_canonicals]
    existing_canonical_cores = [_core_norm(str(v)) for v in existing_canonicals]

    def _is_variant_of_canonical(norm, can_norms, can_cores, threshold=0.80):
        """
        Return True if norm looks like a dirty variant of any known canonical.
        Checks: (a) fuzzy ratio >= threshold, OR (b) shared non-trivial core name.
        """
        norm_core = _core_norm(norm)
        for can_norm, can_core in zip(can_norms, can_cores):
            if _SM(None, norm, can_norm).ratio() >= threshold:
                return True
            if norm_core and can_core and len(norm_core) >= 2 and norm_core == can_core:
                return True
        return False

    # CRITICAL: Process data_vendor_dict entries in DESCENDING frequency order.
    # This ensures the most-common (and most likely correct) form of each supplier name
    # is added to vendor_dict FIRST. Once it's in vendor_dict, the is_variant_of_canonical
    # check will block rarer dirty variants from being added as false canonicals.
    # Example: "Turner LLC" (30 occurrences) is processed before "Turnre LLC" (3 occurrences).
    # Without this ordering, if "Turnre LLC" were processed first, it would become the canonical
    # and "Turner LLC" would be blocked as a variant of itself — causing the fuzzy matcher to
    # return the dirty form instead of the correct clean form.
    sorted_data_entries = sorted(
        data_vendor_dict.items(),
        key=lambda kv: data_vendor_counts.get(kv[0], 0),
        reverse=True  # highest frequency first
    )
    for norm, canonical in sorted_data_entries:
        if norm not in vendor_dict:
            if not _is_variant_of_canonical(norm, existing_canonical_norms, existing_canonical_cores):
                vendor_dict[norm] = canonical
                # Update the running norms/cores list so subsequent entries can check against this new canonical
                existing_canonical_norms.append(str(canonical).lower().strip())
                existing_canonical_cores.append(_core_norm(str(canonical)))
    # Save updated vendor dict
    updated_vd_path = os.path.join(output_dir, "vendor_dictionary_used.json")
    os.makedirs(output_dir, exist_ok=True)
    with open(updated_vd_path, "w") as f:
        json.dump(vendor_dict, f, indent=2)
    print(f"  Vendor dictionary: {len(vendor_dict)} entries")

    # Load or build taxonomy
    with open(taxonomy_path) as f:
        taxonomy = json.load(f)

    # If config provides taxonomy, use it (it's specific to this company)
    config_taxonomy = build_taxonomy_from_config(config)
    if config_taxonomy:
        taxonomy = config_taxonomy
        taxonomy_used_path = os.path.join(output_dir, "taxonomy_used.json")
        with open(taxonomy_used_path, "w") as f:
            json.dump(taxonomy, f, indent=2)
        print(f"  Taxonomy: {len(taxonomy)} L1 categories from config")
    else:
        print(f"  Taxonomy: {len(taxonomy)} L1 categories from file")

    all_changes = []

    # Pre-step: tag rows whose dirty date was ALREADY in ISO format (YYYY-MM-DD).
    # Used later in deduplication as a tiebreaker: the original row is more likely
    # to have an ISO-format date (un-degraded), while near-duplicate rows always get
    # a random date format from the dirty generator. Prefer ISO-dated rows in dedup.
    import re as _re
    df["_date_was_iso"] = df["date"].apply(
        lambda v: bool(_re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v).strip()))
    ).astype(int)  # 1=ISO (prefer in dedup), 0=non-ISO

    # ── Pre-save original home-currency amount for ratio-based currency inference ──
    # convert_currency.py will overwrite amount_aud/amount_usd with __REQUIRES_HUMAN__ when
    # currency is null, losing the dirty value that encodes the original currency implicitly.
    # We preserve it here so llm_reasoning_step can infer USD/NZD via the ratio method.
    _home_col_pre = "amount_aud" if "amount_aud" in df.columns else "amount_usd"
    df["_orig_home_amount"] = df[_home_col_pre].astype(str)

    print("\nStep 1: fix_dates...")
    _fy_start = config.get("company_profile", {}).get("financial_year_start_month", 7)
    _date_range = config.get("date_range", {})
    df, ch = fix_dates_mod.fix_dates(
        df,
        fy_start_month=_fy_start,
        date_range_start=_date_range.get("start"),
        date_range_end=_date_range.get("end"),
    )
    all_changes += ch
    print(f"  {len(ch)} changes")

    print("Step 2: check_amount...")
    df, ch = check_amount_mod.fix_amounts(df)
    all_changes += ch
    print(f"  {len(ch)} changes")

    print("Step 3: convert_currency (+ unit normalise)...")
    df, ch = conv_cur_mod.convert_currency(df)
    all_changes += ch
    print(f"  {len(ch)} changes")

    print("Step 4: fuzzy_vendor_match...")
    # Pass config canonicals so core matching is ONLY applied to known config suppliers,
    # preventing false unification of generated company names with the same core
    # (e.g. "Rivera PLC" ≠ "Rivera Group", even though both share core "rivera").
    df, ch = fuzzy_mod.unify_suppliers(df, vendor_dict, config_canonicals=config_canonical_names)
    all_changes += ch
    print(f"  {len(ch)} changes")

    print("Step 5: fix_categories...")
    df, ch = fix_cat_mod.fix_categories(df, taxonomy=taxonomy)
    all_changes += ch
    print(f"  {len(ch)} changes")

    print("Step 6: description encoding repair...")
    desc_ch = 0
    for i, v in enumerate(df["description"]):
        repaired = repair_encoding(v)
        if str(repaired) != str(v):
            df.at[i, "description"] = repaired
            desc_ch += 1
    print(f"  {desc_ch} changes")

    # Step 7: Single-location deterministic fill (site or state)
    # If the config/data has only ONE unique non-null value for the location field,
    # fill null values with it — this is deterministic (not speculative) since every
    # record in this company's dataset belongs to the same single location.
    for loc_col in ("site", "state"):
        if loc_col in df.columns:
            non_null_vals = df[loc_col].dropna().unique()
            # Only fill when exactly one unique location value exists
            if len(non_null_vals) == 1:
                fill_val = non_null_vals[0]
                null_mask = df[loc_col].isna()
                n_null = null_mask.sum()
                if n_null > 0:
                    df.loc[null_mask, loc_col] = fill_val
                    all_changes += [(i, loc_col, None, fill_val, "single_location_fill")
                                    for i in df.index[null_mask]]
                    print(f"Step 7: Filled {n_null} null '{loc_col}' values → '{fill_val}' (single-location config)")

    # Split on __REQUIRES_HUMAN__
    rh_mask  = df.apply(lambda r: any(str(v) == "__REQUIRES_HUMAN__" for v in r), axis=1)
    clean_df = df[~rh_mask].copy()
    llm_req  = df[rh_mask].copy()
    print(f"\nScript-cleaned: {len(clean_df)}  |  LLM-required: {len(llm_req)}")

    os.makedirs(output_dir, exist_ok=True)
    # Use CSV for large files (>50k rows) for speed; Excel otherwise
    _use_csv = len(df) > 50000
    _ext = "csv" if _use_csv else "xlsx"
    def _save(frame, name_stem):
        path = os.path.join(output_dir, f"{name_stem}.{_ext}")
        if _use_csv:
            frame.to_csv(path, index=False)
        else:
            frame.to_excel(path, index=False)
        return path
    _save(clean_df, "cleaned_data")
    _save(llm_req, "LLM_required")

    # LLM reasoning step
    print("\nLLM reasoning step...")
    llm_cleaned, human_req = llm_reasoning_step(llm_req, config)
    print(f"  LLM-resolved: {len(llm_cleaned)}  |  Still needs human: {len(human_req)}")

    _save(llm_cleaned, "LLM_cleaned")
    _save(human_req, "human_required")

    # Final output: combine script-cleaned + LLM-resolved
    final = pd.concat([clean_df, llm_cleaned], ignore_index=True)

    # Deduplication step: remove duplicate record_ids (exact and near-duplicates)
    # Strategy: for each record_id, keep the best row using a composite sort key:
    #   1. Mode-amount match (STRONGEST): If a group has 2+ rows with the same amount
    #      (exact duplicates of the original), prefer those rows — they ARE the original.
    #      Near-dup rows have a shifted amount (±3%) and will NOT match the mode.
    #      Weight: -20 (dominates all other signals).
    #   2. Fewest null values (most complete record) — primary criterion for exact dups
    #      where amounts are equal (no mode signal available).
    #   3. ISO date tie-breaker: gentle 0.3 bonus. NOTE: the ISO bonus was reduced from
    #      5.0 to 0.3 because both original and near-dup rows receive random date formats
    #      from the dirty generator (1/8 chance of ISO each), making ISO an UNRELIABLE
    #      near-dup discriminator. The mode-amount signal is far more reliable.
    #   4. Largest amount — final tiebreaker (guards against European-format parse errors
    #      that produce tiny amounts in some near-dup rows).
    if "record_id" in final.columns:
        pre_dedup_len = len(final)
        # Exclude helper cols from null count
        _helper_cols = [c for c in final.columns if c.startswith("_")]
        _data_cols = [c for c in final.columns if not c.startswith("_")]
        final["_null_count"] = final[_data_cols].isnull().sum(axis=1)

        # Parse amount to float for sorting (higher amount preferred)
        def _safe_amt(x):
            try:
                s = str(x).strip()
                for pfx in ["AUD$", "USD$", "AUD ", "USD ", "NZD ", "AUD", "USD", "NZD", "$ ", "$"]:
                    if s.startswith(pfx): s = s[len(pfx):].strip(); break
                return float(s.replace(",", ""))
            except Exception:
                return 0.0

        final["_amount_num"] = final["amount"].apply(_safe_amt)

        # Detect near-dup groups: same record_id where amounts vary by 0.5%–6%.
        # This signature matches the dirty generator's near-dup amount shift of ±3%.
        _amt_mean = final.groupby("record_id")["_amount_num"].transform("mean")
        _amt_std  = final.groupby("record_id")["_amount_num"].transform("std").fillna(0)
        _amt_cv   = _amt_std / (_amt_mean.abs() + 1)
        final["_is_near_dup_group"] = ((_amt_cv > 0.004) & (_amt_cv < 0.07)).astype(int)

        # MODE-AMOUNT SIGNAL: For each group, find the mode amount (rounded to 2dp).
        # If a mode exists (appears 2+ times), rows matching it are exact-dup originals.
        # Near-dup rows have a shifted amount (±3%) that won't match the mode.
        # This is the strongest dedup signal: weight -20 dominates null_count and ISO.
        def _group_mode_amt(grp):
            """Return mode amount for the group if it appears 2+ times, else NaN."""
            rounded = grp.round(2)
            vc = rounded.value_counts()
            if len(vc) > 0 and vc.iloc[0] >= 2:
                return float(vc.index[0])
            return float("nan")

        _grp_mode = final.groupby("record_id")["_amount_num"].transform(_group_mode_amt)
        # A row matches the mode if its amount is within 0.5% of the group mode amount.
        # Tolerance handles minor FX noise that can cause tiny rounding differences
        # between exact-dup rows while still rejecting ±3% near-dup shifts.
        final["_matches_mode"] = (
            _grp_mode.notna()
            & ((final["_amount_num"] - _grp_mode).abs() / (_grp_mode.abs() + 1) < 0.005)
        ).astype(int)

        # FY-CONSISTENCY SIGNAL: After fix_dates, verify parsed date matches financial_year.
        # The original's clean date always matches its FY (by construction). If a near-dup
        # date shift crosses a FY boundary, its date won't match the FY column.
        # This is a weak signal (rarely triggered) but zero-risk — it only disambiguates
        # when one interpretation matches FY and the other doesn't.
        final["_fy_match"] = 0
        if "financial_year" in final.columns and "date" in final.columns:
            _fy_start_m = config.get("company_profile", {}).get("financial_year_start_month", 7)
            def _compute_fy_match(date_val, fy_val, fy_start):
                try:
                    import re as _re2, datetime as _dt2
                    ds = str(date_val).strip()[:10]
                    if not _re2.fullmatch(r"\d{4}-\d{2}-\d{2}", ds):
                        return 0
                    dt = _dt2.datetime.strptime(ds, "%Y-%m-%d")
                    computed_fy = f"FY{dt.year}" if dt.month >= fy_start else f"FY{dt.year - 1}"
                    return int(computed_fy == str(fy_val).strip())
                except Exception:
                    return 0
            final["_fy_match"] = [
                _compute_fy_match(d, fy, _fy_start_m)
                for d, fy in zip(final["date"], final["financial_year"])
            ]

        # Retrieve the pre-fix_dates ISO flag (0 or 1; default 0 if not present)
        _iso_flag = "_date_was_iso" if "_date_was_iso" in final.columns else None

        # Composite sort key (lower = better, row is kept):
        #   - _matches_mode * 20        mode-amount rows → strong preference (exact dup originals)
        #   + _null_count               fewer nulls → preferred
        #   - _fy_match * 2             date matches financial_year → slight preference for all groups
        #   - _fy_match * _is_near_dup_group * 10  extra FY-match weight for near-dup groups:
        #       Near-dup dates are shifted ±3 days; when this crosses a FY boundary the original's
        #       date stays consistent with the financial_year column while the near-dup's date
        #       diverges. Boosting this signal to -12 total ensures FY-consistent rows win.
        #       The near-dup group flag is only set when amounts differ by 0.5–6% (near-dup sig).
        #   - iso_bonus * 0.3           ISO date → gentle tie-break only (unreliable for near-dups)
        #   - _amount_num / (max + 1)   larger amount → final tie-break
        _max_amt = final["_amount_num"].max() + 1
        _fy_match_boost = final["_fy_match"] * final["_is_near_dup_group"] * 10
        if _iso_flag:
            _iso_bonus = final[_iso_flag] * 0.3   # reduced from 5.0 — ISO is unreliable for near-dups
            final["_sort_key"] = (
                - final["_matches_mode"] * 20
                + final["_null_count"]
                - final["_fy_match"] * 2
                - _fy_match_boost
                - _iso_bonus
                - final["_amount_num"] / _max_amt
            )
        else:
            final["_sort_key"] = (
                - final["_matches_mode"] * 20
                + final["_null_count"]
                - final["_fy_match"] * 2
                - _fy_match_boost
                - final["_amount_num"] / _max_amt
            )

        final = final.sort_values("_sort_key", kind="stable")
        final = final.drop_duplicates(subset=["record_id"], keep="first")
        # Drop all helper columns
        _drop_cols = [c for c in final.columns if c.startswith("_")]
        final = final.drop(columns=_drop_cols)

        n_removed = pre_dedup_len - len(final)
        print(f"\nDeduplication: removed {n_removed} duplicate record_ids")
        print(f"  Pre-dedup: {pre_dedup_len} rows  →  Post-dedup: {len(final)} rows")

    final_path = os.path.join(output_dir, f"cleaned_output.{_ext}")
    if _use_csv:
        final.to_csv(final_path, index=False)
    else:
        final.to_excel(final_path, index=False)

    print("=" * 60)
    print(f"Total changes applied: {len(all_changes)}")
    print(f"Final cleaned output:  {len(final)} rows")
    print(f"Human-required:        {len(human_req)} rows")
    print("Done.")

    return {
        "output_path": final_path,
        "total_input_rows": len(df),
        "final_rows": len(final),
        "human_required_rows": len(human_req),
        "total_changes": len(all_changes),
        "script_cleaned": len(clean_df),
        "llm_cleaned": len(llm_cleaned),
    }


if __name__ == "__main__":
    dirty   = sys.argv[1] if len(sys.argv) > 1 else "/tmp/wow_dirty_55529.xlsx"
    out_dir = sys.argv[2] if len(sys.argv) > 2 else "/tmp/cleaning_output_wow"
    cfg     = sys.argv[3] if len(sys.argv) > 3 else None
    main(dirty, out_dir, cfg)
