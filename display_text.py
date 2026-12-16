"""Display text for the page: proper-cased names, locations, counties and areas.

A line-for-line port of the helpers the page used to run in JavaScript, so the build computes each string once.
"""
import re

KEEP_UPPER = {"N", "S", "E", "W", "NE", "NW", "SE", "SW", "NNE", "NNW", "SSE", "SSW", "ENE", "ESE", "WNW", "WSW",
              "L", "R", "TX", "US", "IH", "FM", "SH", "CR", "RR", "RM", "LP", "SL", "TCEQ", "II", "III", "IV", "LLC",
              # acronyms found in the filed facility names (LNG, LPG and NGL are fuels; the rest are company or plant names)
              "LNG", "LPG", "NGL", "USA", "BP", "BASF", "DCP", "XTO", "HEB", "AEP", "TXU", "WWTP"}
MINOR_WORDS = {"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the", "then", "to", "with"}

WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9.'-]*")
LETTER = re.compile(r"[A-Za-z]")
ORDINAL = re.compile(r"\d+(st|nd|rd|th)", re.ASCII)
HIGHWAY = re.compile(r"(tx|fm|ih|us|sh|cr|rr|rm|lp|sl|bu|sp|pr|i|sr)-?\d", re.ASCII)
LEADING_DIGIT = re.compile(r"\d", re.ASCII)
MC_WORD = re.compile(r"MC[A-Z]")


def _cap(x):
    return x[0].upper() + x[1:].lower() if x else x


def proper_case(text):
    """Title-case text filed in capitals; text that is already mixed case is returned unchanged."""
    letters = LETTER.findall(str(text))
    if not letters or sum(1 for c in letters if c == c.upper()) / len(letters) < 0.8:
        return text
    first = True

    def fix(match):
        nonlocal first
        w = match.group(0)
        low = w.lower()
        was_first, first = first, False
        if ORDINAL.fullmatch(low):
            return low
        if HIGHWAY.match(low):
            return w.upper()
        if LEADING_DIGIT.match(w):
            return low
        if w in KEEP_UPPER:
            return w
        if low in ("mi", "ft"):
            return low
        if not was_first and low in MINOR_WORDS:
            return low
        if MC_WORD.match(w):
            return "Mc" + w[2] + w[3:].lower()
        return "-".join(_cap(part) for part in w.split("-"))

    return WORD.sub(fix, text).replace("(S)", "(s)")


def county_name(text):
    """County as filed ('DEWITT', 'MCLENNAN', 'VAN ZANDT') in reading form."""
    def fix(x):
        if x == "DEWITT":
            return "DeWitt"
        if len(x) > 2 and x.startswith("MC"):
            return "Mc" + x[2] + x[3:].lower()
        return _cap(x)
    return " ".join(fix(x) for x in str(text or "").split(" "))


def area_name(region):
    """TCEQ area label ('REGION 07 - MIDLAND') as 'Midland area'; the filing code stays in the data."""
    place = re.sub(r"^REGION \d+ - ", "", str(region or ""), flags=re.ASCII)
    return " ".join(w if w == "DFW" else _cap(w) for w in place.split(" ")) + " area"
