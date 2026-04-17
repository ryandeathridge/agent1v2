import re
from difflib import SequenceMatcher

# Punctuation / legal suffix normalization helpers
# Extended with domain-specific words common in procurement supplier names.
# These are stripped for core matching so abbreviations like "DHL" can match
# "DHL Supply Chain" and "Linfox" can match "Linfox Logistics".
_LEGAL_SUFFIXES = [
    r'\bpty\.?\s*ltd\.?\b', r'\bltd\.?\b', r'\binc\.?\b', r'\bllc\.?\b',
    r'\bplc\.?\b', r'\bcorp\.?\b', r'\bp\/l\.?\b', r'\bco\.?\b',
    r'\bgroup\b', r'\baustralia\b', r'\baust\.?\b', r'\bpty\b',
    r'\blimited\b', r'\bcorporation\b', r'\bservices\b', r'\bsolutions\b',
    # Domain-specific procurement words (added for better abbreviation matching)
    r'\blogistics\b', r'\bsupply\b', r'\bsecurity\b', r'\bfoods?\b',
    r'\bdairy\b', r'\bbakeries\b', r'\bbakery\b', r'\bmanagement\b',
    r'\bdistribution\b', r'\bholdings?\b', r'\bpartners?\b',
    r'\bmanufacturing\b', r'\bchain\b', r'\bdrinks?\b', r'\belectric\b',
    r'\btechnology\b', r'\bdigital\b', r'\bmining\b', r'\benergy\b',
]
_SUFFIX_RE = re.compile(r'(' + '|'.join(_LEGAL_SUFFIXES) + r')', re.IGNORECASE)


def normalize(name):
    """Full normalization: lowercase, strip, collapse whitespace.
    Also expands abbreviation dots: 'K.P.M.G' → 'kpmg', 'I.B.M' → 'ibm', 'D.H.L' → 'dhl'.
    """
    if name is None:
        return ''
    s = str(name).lower().strip()
    # Expand abbreviation dots: 'k.p.m.g' → 'kpmg' (single-letter segments separated by dots)
    s = re.sub(r'\b([a-z])\.([a-z])(?:\.([a-z]))*\.?',
               lambda m: m.group(0).replace('.', ''), s)
    # Collapse multiple spaces
    s = re.sub(r'\s+', ' ', s)
    return s


def normalize_core(name):
    """Normalize then also strip legal suffixes and punctuation for core matching."""
    s = normalize(name)
    # Remove legal suffixes
    s = _SUFFIX_RE.sub('', s).strip()
    # Remove trailing punctuation
    s = re.sub(r'[.,;:!?]+$', '', s).strip()
    return s


def similarity(a, b):
    """Standard-library string similarity. Returns value between 0 and 100."""
    return int(SequenceMatcher(None, a, b).ratio() * 100)


def unify_suppliers(df, vendor_dict, threshold=85, config_canonicals=None):
    """
    Unify supplier names using vendor_dictionary.json.

    Matching order:
    1. Exact normalized lookup against vendor_dict keys
    2. Exact normalized lookup against canonical values (handles case variants)
    3. Core-normalized lookup — ONLY against config_canonicals (avoids collapsing
       different generated companies with same core name, e.g. "Rivera PLC" vs "Rivera Group")
    4. Fuzzy match against all canonical keys (threshold=85)

    vendor_dict: dict mapping normalized dirty name → canonical name
    config_canonicals: set of canonical name strings from the company config's top_suppliers.
                       Core matching is ONLY applied for these known suppliers.
                       If None, fall back to old behaviour (core-match all entries).

    OPTIMIZED: Uses vectorized operations instead of iterrows() for performance.
    """
    import pandas as pd

    changes = []

    # Precompute lookup structures
    # key_to_canonical: normalized vendor_dict key → canonical value
    key_to_canonical = {normalize(k): v for k, v in vendor_dict.items()}

    # value_to_canonical: normalized canonical value → canonical value (for round-trip)
    value_to_canonical = {normalize(v): v for v in vendor_dict.values()}

    # core_to_canonical: core-normalized canonical → canonical (for suffix-stripped matching)
    # KEY FIX: only build core_to_canonical from config-authoritative canonicals.
    # This prevents data-derived company names (e.g. "Rivera PLC", "Rivera Group") from
    # collapsing into each other via shared core names.
    core_source = config_canonicals if config_canonicals else vendor_dict.values()
    core_to_canonical = {}
    for v in core_source:
        core = normalize_core(v)
        if core and core not in core_to_canonical:
            core_to_canonical[core] = v

    all_canonical_norms = list(value_to_canonical.keys())

    # Create a copy to avoid modifying the original during iteration
    df = df.copy()

    # Cache for fuzzy matches to avoid recomputing same names
    fuzzy_cache = {}

    # Vectorized approach: apply matching function to each supplier name
    def match_supplier(raw):
        if raw is None or (isinstance(raw, float) and pd.isna(raw)):
            return None

        raw_norm = normalize(raw)
        raw_core = normalize_core(raw)

        canonical = None

        # 1. Exact match against vendor_dict keys
        if raw_norm in key_to_canonical:
            canonical = key_to_canonical[raw_norm]

        # 2. Exact match against canonical values (handles case variants like "SIMPLOT AUSTRALIA")
        elif raw_norm in value_to_canonical:
            canonical = value_to_canonical[raw_norm]

        # 3. Core-normalized exact match (strips legal suffixes)
        elif raw_core and raw_core in core_to_canonical:
            canonical = core_to_canonical[raw_core]

        # 4. Fuzzy fallback (with intelligent caching and early-exit optimization)
        else:
            if raw_norm not in fuzzy_cache:
                best_score = 0
                best_match = None

                # Two-stage fuzzy matching for performance:
                # Stage 1: Check candidates with similar length first (most likely matches)
                # Stage 2: If no good match, check all canonical names
                raw_len = len(raw_norm)
                length_similar = [k for k in all_canonical_norms
                                 if abs(len(k) - raw_len) <= 10]  # Within 10 chars

                for k in length_similar:
                    score = similarity(raw_norm, k)
                    if score > best_score:
                        best_score = score
                        best_match = value_to_canonical[k]
                    # Early exit if perfect match found
                    if best_score >= 99:
                        break

                # If no good match in length-similar candidates, check all (if time permits)
                if best_score < threshold:
                    for k in all_canonical_norms:
                        if k not in length_similar:  # Skip already checked
                            score = similarity(raw_norm, k)
                            if score > best_score:
                                best_score = score
                                best_match = value_to_canonical[k]
                        # Limit iterations to avoid timeout
                        if best_score >= 95:
                            break

                if best_score >= threshold and best_match:
                    fuzzy_cache[raw_norm] = best_match
                else:
                    fuzzy_cache[raw_norm] = raw  # No match found; keep as-is

            canonical = fuzzy_cache[raw_norm]

        return canonical

    # Apply the matching function
    old_values = df["supplier_name"].copy()
    df["supplier_name"] = df["supplier_name"].apply(match_supplier)

    # Record changes
    changed_mask = df["supplier_name"] != old_values
    for i in df[changed_mask].index:
        changes.append(
            (i, "supplier_name", old_values[i], df.at[i, "supplier_name"], "vendor_fuzzy_stdlib")
        )

    return df, changes