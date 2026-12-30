from __future__ import annotations
import re

PLACEHOLDER = "***REDACTED***"

# Whole-match secrets: the entire match is replaced by PLACEHOLDER. Applied in this order, the JWT and PEM
# passes sit between the groups (see redact()).
_WHOLE_FIRST = [
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ASIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{35}"),
    re.compile(r"sk_live_[0-9a-zA-Z]{24,}"),
]
_WHOLE_MIDDLE = [
    re.compile(r"github_pat_[A-Za-z0-9_]{22,}"),
    re.compile(r"gh[posru]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
]
_WHOLE_LAST = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9_/-]{10,}"),
]

# JWT: each maximal run of dot-separated base64url segments (3 or more) is matched once. The callback
# redacts from the first "eyJ" in the run to the end of the run, when two dots follow it. The lookbehind
# allows a match only at the head of a run or right after a dot, so every character is scanned O(1) times.
# A JWT glued to a preceding character (%3D, %20, _, letters) is still caught: the prefix is kept.
_JWT_RUN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2,}")

# PEM private key: find each BEGIN, then the next END with a cursor that only advances. An unmatched BEGIN
# redacts to the end of the text (fail closed), so no pattern backtracks across the whole text.
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")

# Keyword rules: only group "v" is replaced. A leading scheme word (Bearer/Basic/token) is kept.
# The prefix is unbounded (each word run is scanned once); the suffix must stay bounded,
# because an unbounded suffix makes "password-" * n quadratic.
# The separator guard [:=](?![=>]) keeps "=>" (hash rocket) from being read as "=" + value ">".
_KEYWORD = r"(?:password|passwd|pwd|secret|token|api[_-]?key|credential|private[_-]?key|authorization|bearer)"
# Quotes may be escaped (JSON or shell text inside a string literal): every quote accepts backslashes before it.
_KEY = r"(?i)\b[A-Za-z0-9_]*?" + _KEYWORD + r"[A-Za-z0-9_-]{0,120}" + r"""(?:\\*["'])?\]?\s*(?:=>|:=|[:=](?![=>]))\s*"""
# Optional Python/JS string-literal prefix (b, r, u, f, rb, ...) before a quote; it is kept.
_LIT = r"(?:[bBrRuUfF]{1,2})?"

_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.\-]{0,30}://(?P<v>[^\s:/@]*:[^\s/]+)@")
_DQ = re.compile(_KEY + _LIT + r'(?P<bs>\\*)"(?P<v>[^"\r\n]+)"')
_SQ = re.compile(_KEY + _LIT + r"(?P<bs>\\*)'(?P<v>[^'\r\n]+)'")
# Key and opening quote of an unclosed value, or of a closed one the closed-quote rules skipped.
_UNCLOSED = re.compile(_KEY + r"""(?P<q>[bBrRuUfF]{0,2}\\*["'])""")
_EOL = re.compile(r"[\r\n]")
# Unquoted value: a bare literal prefix followed by a quote is left to the quoted rules.
_UQ = re.compile(_KEY + r"(?P<s>(?:bearer|basic|token)\s+)?(?P<v>(?![bBrRuUfF]{1,2}\\*[\"']|\\+[\"'])[^\s\"']+)")

# Code-like unquoted values left alone, matched exactly against the whole run:
# a call with no args or an opening paren; a dotted chain rooted at a known code/config prefix;
# an exact literal (None, null, true, ...); an exact simple type annotation (str, Optional[int], ...).
_TYPES = r"(?:str|int|bytes|bool|float|Any|Optional\[(?:str|int|bytes|bool|float|Any)\])"
_CODE = re.compile(
    r"[A-Za-z_][\w.]*\(\)?[,;]?"
    r"|(?:self|this|os|process|config|cfg|settings|env|ENV|request|params|args|opts|options|secrets|vault)\.[\w.]*"
    r"|(?:None|null|true|false|True|False|undefined)[,;)]*"
    r"|" + _TYPES + r"[,):=\]]*"
)

# A keyword assignment inside a quoted value means the quote pairing is unreliable: redact to end of line.
_NESTED = re.compile(r"(?i)" + _KEYWORD + r"""[A-Za-z0-9_-]{0,120}(?:\\*["'])?\]?\s*[:=]""")
_SCHEME_WORD = re.compile(r"(?i)(?:bearer|basic|token)\s+")
_NOISE = re.compile(r"""[\s"'`,;)}\]>]|\*\*\*REDACTED\*\*\*""")
_ALNUM = re.compile(r"[A-Za-z0-9]")


def _split_scheme(body: str) -> tuple[str, str]:
    m = _SCHEME_WORD.match(body)
    keep = m.group(0) if m else ""
    return keep, body[len(keep) :]


def _rest_is_noise(rest: str) -> bool:
    return _NOISE.sub("", rest) == ""


def _already_redacted(value: str) -> bool:
    # True when the value holds a placeholder and nothing alphanumeric besides it.
    return PLACEHOLDER in value and not _ALNUM.search(value.replace(PLACEHOLDER, ""))


def _replace_group(m: re.Match[str], group: str, new: str) -> str:
    whole = m.group(0)
    base = m.start()
    return whole[: m.start(group) - base] + new + whole[m.end(group) - base :]


def _sub_quoted(pattern: re.Pattern[str], text: str) -> tuple[str, int]:
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        v = m.group("v")
        stripped = v.rstrip("\\")
        run = len(v) - len(stripped)
        opener_run = len(m.group("bs"))
        # The regex stopped at the first quote. It is the real closer only when its backslash run equals the
        # opener's and, after a plain opener, it is not the first half of a doubled quote ('' or ""); otherwise
        # _UNCLOSED decides. (After an escaped opener a quote right after the closer is the enclosing string's.)
        doubled = opener_run == 0 and m.string[m.end() : m.end() + 1] == m.group(0)[-1]
        if run != opener_run or doubled:
            return m.group(0)
        # The backslashes before the closing quote belong to the closer, not the value.
        v_body, v_tail = stripped, v[len(stripped) :]
        if _NESTED.search(v_body):
            # Leave it for _UNCLOSED, which redacts to the end of the line.
            return m.group(0)
        keep, rest = _split_scheme(v_body)
        if _rest_is_noise(rest):
            return m.group(0)
        count += 1
        return _replace_group(m, "v", keep + PLACEHOLDER + v_tail)

    return pattern.sub(repl, text), count


def _find_closer(text: str, start: int, end: int, qc: str, opener_run: int) -> int:
    # The closer is the first quote whose preceding backslash run is as long as the opener's. A quote with a
    # different run is an escaped quote inside the value, and after a plain opener a doubled quote is skipped SQL style.
    # The cursor only moves forward and each backslash run is counted once, so the scan is linear.
    pos = start
    while True:
        i = text.find(qc, pos, end)
        if i < 0:
            return -1
        j = i
        while j > pos and text[j - 1] == "\\":
            j -= 1
        if i - j == opener_run:
            if opener_run or text[i + 1 : i + 2] != qc:
                return i
            pos = i + 2
        else:
            pos = i + 1


# (start, end, kept scheme word): text[start:end] becomes the kept word plus PLACEHOLDER.
_Span = tuple[int, int, str]


def _quoted_spans(text: str, every_value: bool) -> list[_Span]:
    # every_value=False takes only the first match on each line; True goes on after each closing quote.
    spans: list[_Span] = []
    pos = 0
    line_end = -1
    while True:
        m = _UNCLOSED.search(text, pos)
        if m is None:
            return spans
        start = m.end()
        if start > line_end:
            # Looked up once per line, so many values on one line do not rescan it.
            eol = _EOL.search(text, start)
            line_end = eol.start() if eol else len(text)
        qc = m.group("q")[-1]
        opener_run = m.group("q").count("\\")
        closer = _find_closer(text, start, line_end, qc, opener_run)
        # A quote directly followed by a letter or digit is an apostrophe inside the value, not a closer.
        is_closer = closer >= 0 and not (closer + 1 < line_end and text[closer + 1].isalnum())
        body = ""
        if is_closer:
            # With an escaped opener the backslashes in front of the closing quote belong to the closer.
            body = text[start:closer].rstrip("\\") if opener_run else text[start:closer]
        if is_closer and not _NESTED.search(body):
            # Closed by a quote of the same type: redact only the body and leave the rest of the line to later rules.
            pos = closer + 1 if every_value else line_end
        else:
            # Unclosed, or a keyword assignment inside: redact to the end of the line.
            body = text[start:line_end]
            pos = line_end
        keep, rest = _split_scheme(body)
        if not _rest_is_noise(rest):
            spans.append((start, start + len(body), keep))


def _apply(text: str, spans: list[_Span]) -> str:
    # Overlapping spans are merged, so everything any of them covers is redacted.
    merged: list[_Span] = []
    for start, end, keep in sorted(spans):
        if merged and start < merged[-1][1]:
            first, last, kept = merged[-1]
            merged[-1] = (first, max(last, end), kept if start >= first + len(kept) else "")
        else:
            merged.append((start, end, keep))
    parts: list[str] = []
    copied = 0
    for start, end, keep in merged:
        parts += (text[copied:start], keep, PLACEHOLDER)
        copied = end
    parts.append(text[copied:])
    return "".join(parts)


def _sub_unclosed(text: str) -> tuple[str, int]:
    spans = _quoted_spans(text, every_value=False)
    return _apply(text, spans), len(spans)


def _sub_url(text: str) -> tuple[str, int]:
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        # Only the password part (after the first ":") decides whether the value is already redacted.
        if _already_redacted(m.group("v").split(":", 1)[1]):
            return m.group(0)
        count += 1
        return _replace_group(m, "v", PLACEHOLDER)

    return _URL.sub(repl, text), count


def _unquoted_spans(text: str) -> list[_Span]:
    spans: list[_Span] = []
    for m in _UQ.finditer(text):
        v = m.group("v")
        # The whole run is decided here, so a value that runs on into the next key=value pair is redacted too.
        if not (_already_redacted(v) or _CODE.fullmatch(v)):
            spans.append((*m.span("v"), ""))
    return spans


def _sub_unquoted_and_later_quoted(text: str) -> tuple[str, int]:
    # Both rules read the same text and their spans are applied together, so neither changes what the other matches.
    spans = _unquoted_spans(text) + _quoted_spans(text, every_value=True)
    return _apply(text, spans), len(spans)


def _sub_jwt(text: str) -> tuple[str, int]:
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        run = m.group(0)
        i = run.find("eyJ")
        # The first "eyJ" starts a JWT only when two dots follow it; otherwise the run is plain text.
        if i < 0 or run.count(".", i) < 2:
            return run
        count += 1
        return run[:i] + PLACEHOLDER

    return _JWT_RUN.sub(repl, text), count


def _sub_pem(text: str) -> tuple[str, int]:
    parts: list[str] = []
    count = 0
    pos = 0
    while True:
        begin = _PEM_BEGIN.search(text, pos)
        if begin is None:
            break
        count += 1
        parts.append(text[pos : begin.start()])
        parts.append(PLACEHOLDER)
        end = _PEM_END.search(text, begin.end())
        if end is None:
            # Unmatched BEGIN: fail closed, redact everything after it.
            pos = len(text)
            break
        pos = end.end()
    parts.append(text[pos:])
    return "".join(parts), count


def _simple(patterns: list[re.Pattern[str]]):
    def step(text: str) -> tuple[str, int]:
        count = 0
        for pat in patterns:
            text, n = pat.subn(PLACEHOLDER, text)
            count += n
        return text, count

    return step


def redact(text: str) -> tuple[str, int]:
    count = 0
    out = text
    for step in (
        _simple(_WHOLE_FIRST),
        _sub_jwt,
        _simple(_WHOLE_MIDDLE),
        _sub_pem,
        _simple(_WHOLE_LAST),
    ):
        out, n = step(out)
        count += n
    for step in (
        _sub_url,
        lambda t: _sub_quoted(_DQ, t),
        lambda t: _sub_quoted(_SQ, t),
        _sub_unclosed,
        _sub_unquoted_and_later_quoted,
    ):
        out, n = step(out)
        count += n
    return out, count
