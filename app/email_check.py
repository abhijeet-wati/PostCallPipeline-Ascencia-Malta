"""Two simple clean-ups for the email the AI pulled out of a call transcript.

1. Numbers: spoken numbers become digits
   "abhijeet one nine nine five at gmail dot com" -> abhijeet1995@gmail.com
   "double five" -> 55, "nineteen ninety five" -> 1995, "twenty one" -> 21
2. Gmail: garbled Gmail domains become gmail.com
   gmial.com, gmai.com, gamil.com, gmail.co, gmail.con, "g mail", "gee mail" -> gmail.com

Also: spoken symbols ("at the rate" -> @, "dot" -> .), spaces and capital letters.
"""
import re

_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
          "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_REPEAT = {"double": 2, "triple": 3}

_SYMBOLS = [
    (r"\bat\s+the\s+rate\s+of\b", "@"), (r"\bat\s+the\s+rate\b", "@"), (r"\bat\s+rate\b", "@"),
    (r"\bat\b", "@"), (r"\bdot\b", "."), (r"\bunderscore\b", "_"), (r"\b(dash|hyphen)\b", "-"),
    (r"\b(g|gee|jee|ji)[\s-]*mail\b", "gmail"),
]

# Gmail misspellings seen from speech-to-text (plus anything within 2 letters of "gmail" starting with g/j)
_GMAIL_LIKE = {"gmail", "gmai", "gmial", "gamil", "gmal", "gmil", "gmaill", "gnail", "gemail", "gmali", "jmail", "geemail", "jeemail"}


def _words_to_digits(text: str) -> str:
    """Turn runs of number words into digits, leaving every other word alone."""
    words = text.split()
    out, i = [], 0
    while i < len(words):
        w = words[i]
        if w in _REPEAT and i + 1 < len(words) and (words[i + 1] in _UNITS or words[i + 1].isdigit()):
            digit = str(_UNITS.get(words[i + 1], words[i + 1]))
            out.append(digit * _REPEAT[w]); i += 2; continue
        if w in _TENS:
            value = _TENS[w]
            if i + 1 < len(words) and words[i + 1] in _UNITS and _UNITS[words[i + 1]] > 0:
                value += _UNITS[words[i + 1]]; i += 1
            out.append(str(value)); i += 1; continue
        if w in _TEENS:
            out.append(str(_TEENS[w])); i += 1; continue
        if w in _UNITS:
            out.append(str(_UNITS[w])); i += 1; continue
        out.append(w); i += 1
    return " ".join(out)


def _distance(a: str, b: str) -> int:
    d = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(b) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (a[i - 1] != b[j - 1]))
            prev = cur
    return d[-1]


def _looks_like_gmail(domain: str) -> bool:
    base = domain.split(".")[0]
    return base in _GMAIL_LIKE or (base[:1] in ("g", "j") and "mail" in base and _distance(base, "gmail") <= 2)


def clean_email(raw: str | None) -> str | None:
    """Clean an email from a call. Returns None if it doesn't look like an email at all."""
    if not raw:
        return None
    s = raw.strip().lower()
    s = re.sub(r"^(mailto:|email\s*(id|address)?\s*(is|:)?)\s*", "", s)
    if " " in s:  # spoken form: translate words before removing spaces
        s = _words_to_digits(s)
        if "@" not in s:
            for pattern, repl in _SYMBOLS:
                s = re.sub(pattern, repl, s)
        else:
            s = re.sub(r"\bdot\b", ".", s)
            s = re.sub(r"\b(g|gee|jee|ji)[\s-]*mail\b", "gmail", s)
    s = re.sub(r"\s+", "", s).strip(".,;:!?\"'()[]<>")
    s = re.sub(r"\.{2,}", ".", s).replace(".@", "@").replace("@.", "@")
    local, at, domain = s.partition("@")
    if not at or not local or not domain:
        return None
    if _looks_like_gmail(domain):
        return f"{local}@gmail.com"
    return s if "." in domain else None