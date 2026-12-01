"""Read-only SQL guard for ad-hoc queries (ported from fusion-query-mcp).

Every free-form statement must pass :func:`check_sql` / :func:`enforce`
before it reaches the database. On EBS this is defence in depth: the query
also runs as a read-only DB account inside ``SET TRANSACTION READ ONLY`` and
is always rolled back, so the account's grants remain the real boundary.

The guard reasons about a *comment-stripped, literal-masked* view of the
statement:

* comments (``-- ...`` and ``/* ... */``) are removed, and
* the contents of string literals — ordinary ``'...'`` literals with ``''``
  escaping, national ``N'...'`` literals and Oracle's alternative
  ``q'[...]'`` quoting — are replaced by spaces of the *same length*.

Masking preserves character offsets, so any match found in the masked text can
be sliced verbatim out of the original text for reporting. That is what makes
``SELECT 'please DELETE this' AS NOTE FROM DUAL`` pass while
``SELECT x FROM t WHERE y = 1; DROP TABLE t`` is rejected.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import Final, Optional

from ebs_query_mcp.models import GuardResult, SqlGuardError

logger = logging.getLogger(__name__)

__all__ = [
    "ALLOWED_LEADING_KEYWORDS",
    "FORBIDDEN_KEYWORDS",
    "check_sql",
    "enforce",
    "extract_table_identifiers",
    "like_to_regex",
    "mask_string_literals",
    "strip_sql_comments",
]

# --------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------

#: Statements may only begin with one of these keywords.
ALLOWED_LEADING_KEYWORDS: Final[tuple[str, ...]] = ("SELECT", "WITH")

#: Standalone word tokens that make a statement non-read-only.
FORBIDDEN_KEYWORDS: Final[tuple[str, ...]] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "MERGE",
    "DROP",
    "ALTER",
    "CREATE",
    "GRANT",
    "REVOKE",
    "TRUNCATE",
    "EXECUTE",
    "CALL",
    "LOCK",
    "COMMIT",
    "ROLLBACK",
)

_FORBIDDEN_RE: Final = re.compile(
    r"\b(?:" + "|".join(FORBIDDEN_KEYWORDS) + r")\b", re.IGNORECASE
)
#: DBMS_* / UTL_* packages can reach the network, files or other sessions.
_FORBIDDEN_PACKAGE_RE: Final = re.compile(r"\b(?:DBMS_\w+|UTL_\w+)", re.IGNORECASE)

_IDENT_CHARS: Final[frozenset[str]] = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$#"
)

#: Closing delimiters for Oracle's alternative quoting mechanism.
_QQ_CLOSERS: Final[dict[str, str]] = {"[": "]", "{": "}", "<": ">", "(": ")"}
_QQUOTE_OPEN_RE: Final = re.compile(r"[nN]?[qQ]'(.)", re.DOTALL)

_WS_RE: Final = re.compile(r"\s*")
_FIRST_TOKEN_RE: Final = re.compile(r"\s*([A-Za-z_$#][A-Za-z0-9_$#]*|\S)")

_IDENT_RE: Final = re.compile(
    r'(?:"[^"]*"|[A-Za-z_$#][A-Za-z0-9_$#]*)'
    r'(?:\s*\.\s*(?:"[^"]*"|[A-Za-z_$#][A-Za-z0-9_$#]*))*'
)
_FROM_JOIN_RE: Final = re.compile(r"\b(?:FROM|JOIN)\b", re.IGNORECASE)

#: Words that can follow FROM/JOIN but are never a table name.
_TABLE_STOP_WORDS: Final[frozenset[str]] = frozenset(
    {
        "AS",
        "CONNECT",
        "CROSS",
        "FETCH",
        "FULL",
        "GROUP",
        "HAVING",
        "INNER",
        "INTERSECT",
        "JOIN",
        "JSON_TABLE",
        "LATERAL",
        "LEFT",
        "MINUS",
        "MODEL",
        "NATURAL",
        "OFFSET",
        "ON",
        "ONLY",
        "ORDER",
        "OUTER",
        "PARTITION",
        "PIVOT",
        "RIGHT",
        "SAMPLE",
        "SELECT",
        "SET",
        "START",
        "TABLE",
        "THE",
        "UNION",
        "UNPIVOT",
        "USING",
        "VERSIONS",
        "WHERE",
        "WITH",
        "XMLTABLE",
    }
)

#: Words that end the FROM list when scanning past an ON/USING condition.
#: JOIN keywords terminate too — ``_FROM_JOIN_RE`` picks those up on its own
#: pass, so continuing through them would double-count.
_FROM_LIST_TERMINATORS: Final[frozenset[str]] = frozenset(
    {
        "CONNECT",
        "CROSS",
        "FETCH",
        "FULL",
        "GROUP",
        "HAVING",
        "INNER",
        "INTERSECT",
        "JOIN",
        "LEFT",
        "MINUS",
        "MODEL",
        "NATURAL",
        "OFFSET",
        "ORDER",
        "RIGHT",
        "START",
        "UNION",
        "WHERE",
    }
)

_WORD_RE: Final = re.compile(r"[A-Za-z_$#][A-Za-z0-9_$#]*")

_ALIAS_RE: Final = re.compile(
    r'(?:\s+AS)?\s+("[^"]*"|[A-Za-z_$#][A-Za-z0-9_$#]*)\s*$', re.IGNORECASE
)
_BARE_COLUMN_RE: Final = re.compile(
    r"[A-Za-z_$#][A-Za-z0-9_$#]*(?:\s*\.\s*[A-Za-z_$#][A-Za-z0-9_$#]*){0,2}"
)
_SIMPLE_ALIAS_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]*")

_MAX_QUOTED_EXPR = 80


# --------------------------------------------------------------------------
# Lexing: comments, string literals, quoted identifiers
# --------------------------------------------------------------------------


def _scan_quoted(sql: str, start: int, quote: str) -> int:
    """Return the index just past the quoted run beginning at ``start``.

    Doubled quotes (``''`` / ``""``) are escapes, not terminators. An
    unterminated run swallows the rest of the string, which is the safe
    direction: nothing after it can be mistaken for executable SQL.
    """
    n = len(sql)
    j = start + 1
    while j < n:
        if sql[j] == quote:
            if j + 1 < n and sql[j + 1] == quote:
                j += 2
                continue
            return j + 1
        j += 1
    return n


def _scan_spans(sql: str) -> list[tuple[int, int, str]]:
    """Locate comments, string literals and quoted identifiers.

    Returns ``(start, end, kind)`` triples with ``kind`` in
    ``{"line_comment", "block_comment", "literal", "dquote"}``. Spans never
    overlap and are returned in source order.
    """
    spans: list[tuple[int, int, str]] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]

        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i + 2)
            end = n if j < 0 else j  # keep the newline itself
            spans.append((i, end, "line_comment"))
            i = end
            continue

        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            end = n if j < 0 else j + 2
            spans.append((i, end, "block_comment"))
            i = end
            continue

        if ch in "qQnN" and (i == 0 or sql[i - 1] not in _IDENT_CHARS):
            m = _QQUOTE_OPEN_RE.match(sql, i)
            if m is not None:
                delim = m.group(1)
                closer = _QQ_CLOSERS.get(delim, delim)
                j = sql.find(closer + "'", m.end())
                end = n if j < 0 else j + 2
                spans.append((i, end, "literal"))
                i = end
                continue

        if ch == "'":
            end = _scan_quoted(sql, i, "'")
            spans.append((i, end, "literal"))
            i = end
            continue

        if ch == '"':
            end = _scan_quoted(sql, i, '"')
            spans.append((i, end, "dquote"))
            i = end
            continue

        i += 1
    return spans


def strip_sql_comments(sql: str) -> str:
    """Remove ``--`` line comments and ``/* block comments */``.

    String literals are preserved verbatim, so a ``--`` or ``/*`` inside a
    literal is left alone. Each removed comment is replaced by a single space
    so that tokens on either side stay separated.
    """
    if not sql:
        return ""
    out: list[str] = []
    last = 0
    for start, end, kind in _scan_spans(sql):
        if kind not in ("line_comment", "block_comment"):
            continue
        out.append(sql[last:start])
        out.append(" ")
        last = end
    out.append(sql[last:])
    return "".join(out)


def mask_string_literals(
    sql: str,
    *,
    mask_quoted_identifiers: bool = True,
    keep_quote_delimiters: bool = False,
) -> str:
    """Blank out literal (and optionally quoted-identifier) content.

    The returned string has exactly the same length as ``sql`` — masked
    characters become spaces (newlines are kept so line structure survives) —
    which means offsets found in the mask can be used directly against the
    original text.

    ``keep_quote_delimiters`` retains the surrounding ``"`` of a quoted
    identifier while still blanking its contents. The alias scanner needs that:
    with the quotes gone, ``AS "Total Amount"`` masks down to ``AS`` followed by
    whitespace, and the scanner would happily read ``AS`` itself as the alias.
    """
    if not sql:
        return ""
    chars = list(sql)
    for start, end, kind in _scan_spans(sql):
        if kind == "dquote" and not mask_quoted_identifiers:
            continue
        lo, hi = start, end
        if keep_quote_delimiters and kind == "dquote" and end - start >= 2:
            lo, hi = start + 1, end - 1
        for k in range(lo, hi):
            if chars[k] != "\n":
                chars[k] = " "
    return "".join(chars)


# --------------------------------------------------------------------------
# Deny-list helpers
# --------------------------------------------------------------------------


@lru_cache(maxsize=256)
def like_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a SQL ``LIKE`` pattern to a case-insensitive regex.

    ``%`` becomes ``.*`` (any run of characters) and ``_`` becomes ``.``
    (exactly one character); every other character is matched literally. Use
    with :meth:`re.Pattern.fullmatch`.
    """
    out: list[str] = []
    for ch in pattern:
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(re.escape(ch))
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


def _clean_identifier(raw: str) -> str:
    parts = [p.strip().strip('"') for p in raw.split(".")]
    return ".".join(p for p in parts if p)


def _skip_join_condition(masked: str, pos: int, n: int) -> int:
    """Walk past an ``ON`` / ``USING`` condition to the next table in the list.

    Oracle permits an old-style comma list after an ANSI join
    (``FROM a JOIN b ON b.id = a.id, c``). Without this the trailing ``c`` never
    reaches the deny-list scan.

    Returns the index just past the separating comma, or ``-1`` when the FROM
    list ends first.
    """
    depth = 0
    i = pos
    while i < n:
        ch = masked[i]
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            if depth == 0:
                return -1  # we closed the enclosing inline view
            depth -= 1
            i += 1
        elif ch == "," and depth == 0:
            return i + 1
        elif ch in _IDENT_CHARS:
            word_m = _WORD_RE.match(masked, i)
            if word_m is None:  # a digit or $ that starts no word
                i += 1
                continue
            if depth == 0 and word_m.group(0).upper() in _FROM_LIST_TERMINATORS:
                return -1
            i = word_m.end()
        else:
            i += 1
    return -1


def extract_table_identifiers(sql: str) -> list[str]:
    """Best-effort list of identifiers referenced after ``FROM`` / ``JOIN``.

    Handles comma-separated FROM lists, optional ``AS`` aliases and
    ``owner.table`` forms. Inline views (``FROM (SELECT ...)``) contribute
    nothing directly — their own ``FROM`` clauses are picked up separately.
    String literals are ignored, so ``'PAY_X'`` is never treated as a table.
    """
    masked = mask_string_literals(sql, mask_quoted_identifiers=False)
    n = len(masked)
    found: list[str] = []

    for m in _FROM_JOIN_RE.finditer(masked):
        pos = m.end()
        while True:
            pos = _WS_RE.match(masked, pos).end()
            if pos >= n or masked[pos] == "(":
                break
            ident_m = _IDENT_RE.match(masked, pos)
            if ident_m is None:
                break
            raw = ident_m.group(0)
            head = raw.split(".")[0].strip().strip('"').upper()
            if head in _TABLE_STOP_WORDS:
                break
            cleaned = _clean_identifier(raw)
            if cleaned:
                found.append(cleaned)
            pos = ident_m.end()

            pos = _WS_RE.match(masked, pos).end()
            if pos < n and masked[pos] == ",":
                pos += 1
                continue

            # Optional alias, optionally introduced by AS.
            alias_m = _IDENT_RE.match(masked, pos)
            if alias_m is not None:
                word = alias_m.group(0).strip().strip('"')
                if word.upper() == "AS":
                    after = _WS_RE.match(masked, alias_m.end()).end()
                    alias_m = _IDENT_RE.match(masked, after)
                    if alias_m is not None:
                        pos = alias_m.end()
                elif word.split(".")[0].upper() not in _TABLE_STOP_WORDS:
                    pos = alias_m.end()

            pos = _WS_RE.match(masked, pos).end()
            if pos < n and masked[pos] == ",":
                pos += 1
                continue

            # ``FROM a JOIN b ON <cond>, c`` -- step over the join condition so
            # the comma-listed table behind it still reaches the deny-list.
            joiner = _WORD_RE.match(masked, pos)
            if joiner is not None and joiner.group(0).upper() in ("ON", "USING"):
                resumed = _skip_join_condition(masked, joiner.end(), n)
                if resumed >= 0:
                    pos = resumed
                    continue
            break
    return found


def _deny_hit(
    identifiers: list[str], patterns: list[str]
) -> Optional[tuple[str, str]]:
    """Return ``(identifier, pattern)`` for the first deny-list match."""
    for ident in identifiers:
        candidates = [ident]
        if "." in ident:
            tail = ident.rsplit(".", 1)[1]
            if tail:
                candidates.append(tail)
        for pattern in patterns:
            if not pattern:
                continue
            rx = like_to_regex(pattern)
            for candidate in candidates:
                if rx.fullmatch(candidate):
                    return ident, pattern
    return None


# --------------------------------------------------------------------------
# Alias sanity (warnings only)
# --------------------------------------------------------------------------


def _short(text: str) -> str:
    if len(text) <= _MAX_QUOTED_EXPR:
        return text
    return text[: _MAX_QUOTED_EXPR - 3] + "..."


def _select_list_span(masked: str) -> Optional[tuple[int, int]]:
    """Span of the top-level select list, or ``None`` when it is unclear."""
    lead = re.match(r"\s*SELECT\b", masked, re.IGNORECASE)
    if lead is None:
        return None
    start = lead.end()
    modifier = re.match(r"\s*(?:DISTINCT|UNIQUE|ALL)\b", masked[start:], re.IGNORECASE)
    if modifier is not None:
        start += modifier.end()

    depth = 0
    i = start
    n = len(masked)
    while i < n:
        ch = masked[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0 and ch in "fF":
            if (masked[i - 1] not in _IDENT_CHARS if i else True) and re.match(
                r"FROM\b", masked[i:], re.IGNORECASE
            ):
                return (start, i) if i > start else None
        i += 1
    return None


def _split_top_level(
    masked: str, start: int, end: int
) -> Optional[list[tuple[int, int]]]:
    """Split the select list on depth-0 commas; ``None`` when unbalanced."""
    depth = 0
    items: list[tuple[int, int]] = []
    cursor = start
    for i in range(start, end):
        ch = masked[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
        elif ch == "," and depth == 0:
            items.append((cursor, i))
            cursor = i + 1
    if depth != 0:
        return None
    items.append((cursor, end))
    return items


def _alias_warnings(stripped: str, masked: str) -> list[str]:
    """Warn about select items whose result column name is not a simple name.

    Result columns become XML element names in the BI Publisher payload, so an
    expression without a plain ``[A-Za-z][A-Za-z0-9_]*`` alias produces either
    an ugly or an outright unparsable document. This is advisory only — it
    never rejects — and it stays silent whenever the select list cannot be
    split with confidence.
    """
    span = _select_list_span(masked)
    if span is None:
        return []
    items = _split_top_level(masked, span[0], span[1])
    if not items:
        return []

    # Same length as `masked`, but quoted identifiers keep their delimiters so
    # the alias regex can still see that an alias is there at all.
    alias_mask = mask_string_literals(stripped, keep_quote_delimiters=True)

    warnings: list[str] = []
    for raw_start, raw_end in items:
        a, b = raw_start, raw_end
        while a < b and stripped[a].isspace():
            a += 1
        while b > a and stripped[b - 1].isspace():
            b -= 1
        if a >= b:
            return []  # empty select item -> we misparsed; stay quiet

        item_text = re.sub(r"\s+", " ", stripped[a:b]).strip()
        if item_text == "*" or item_text.endswith(".*"):
            continue

        alias: Optional[str] = None
        alias_m = _ALIAS_RE.search(alias_mask[a:b])
        if alias_m is not None:
            alias = stripped[a + alias_m.start(1) : a + alias_m.end(1)]

        if alias is None:
            if _BARE_COLUMN_RE.fullmatch(item_text):
                continue
            warnings.append(
                f"Select item '{_short(item_text)}' has no simple alias; result "
                "columns become XML element names, so add an alias like "
                f"{_short(item_text)} AS COLUMN_NAME."
            )
            continue

        bare_alias = alias.strip()
        if len(bare_alias) >= 2 and bare_alias[0] == '"' and bare_alias[-1] == '"':
            bare_alias = bare_alias[1:-1]
        if not _SIMPLE_ALIAS_RE.fullmatch(bare_alias):
            warnings.append(
                f"Select item '{_short(item_text)}' has the alias '{bare_alias}', "
                "which is not a simple [A-Za-z][A-Za-z0-9_]* name; result columns "
                "become XML element names, so rename it to something like "
                "TOTAL_AMOUNT."
            )
    return warnings


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def projection_aliases(sql: str) -> Optional[list[str]]:
    """The result-column names of the top-level select list, in order.

    Returns ``None`` when the list cannot be split with confidence (``*``
    projections, unbalanced parens, no top-level ``FROM``) — callers that need
    the names, such as the report-authoring builder, must then be given them
    explicitly rather than guessing. Subquery aliases never leak in: only the
    depth-0 select list is read, which is exactly the set of names BI Publisher
    turns into XML elements.
    """
    stripped = strip_sql_comments(sql)
    masked = mask_string_literals(stripped, mask_quoted_identifiers=True)

    # A WITH clause hides the main SELECT from _select_list_span, whose CTE
    # bodies are all parenthesised -- so the first depth-0 SELECT after WITH
    # is the one whose projections become the XML elements.
    offset = 0
    with_lead = re.match(r"\s*WITH\b", masked, re.IGNORECASE)
    if with_lead is not None:
        depth = 0
        i = with_lead.end()
        n = len(masked)
        while i < n:
            ch = masked[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return None
            elif depth == 0 and ch in "sS":
                if masked[i - 1] not in _IDENT_CHARS and re.match(
                    r"SELECT\b", masked[i:], re.IGNORECASE
                ):
                    offset = i
                    break
            i += 1
        if offset == 0:
            return None

    span = _select_list_span(masked[offset:])
    if span is None:
        return None
    span = (span[0] + offset, span[1] + offset)
    items = _split_top_level(masked, span[0], span[1])
    if not items:
        return None

    alias_mask = mask_string_literals(stripped, keep_quote_delimiters=True)
    names: list[str] = []
    for raw_start, raw_end in items:
        a, b = raw_start, raw_end
        while a < b and stripped[a].isspace():
            a += 1
        while b > a and stripped[b - 1].isspace():
            b -= 1
        if a >= b:
            return None
        item_text = re.sub(r"\s+", " ", stripped[a:b]).strip()
        if item_text == "*" or item_text.endswith(".*"):
            return None  # cannot know the column names without the dictionary

        alias_m = _ALIAS_RE.search(alias_mask[a:b])
        if alias_m is not None:
            name = stripped[a + alias_m.start(1) : a + alias_m.end(1)].strip()
            if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
                name = name[1:-1]
            names.append(name)
            continue
        if _BARE_COLUMN_RE.fullmatch(item_text):
            names.append(item_text.split(".")[-1].strip())
            continue
        return None  # an unaliased expression -- its name is Oracle's to invent
    return names


def _reject(
    reason: str,
    *,
    offending_token: Optional[str] = None,
    matched_pattern: Optional[str] = None,
) -> GuardResult:
    logger.debug("sql_guard rejected statement: %s", reason)
    return GuardResult(
        allowed=False,
        reason=reason,
        offending_token=offending_token,
        matched_pattern=matched_pattern,
        warnings=[],
    )


def check_sql(
    sql: str,
    *,
    denied_table_patterns: Optional[list[str]] = None,
    max_sql_chars: Optional[int] = None,
) -> GuardResult:
    """Inspect ``sql`` for read-only and deny-list compliance.

    Never raises for a policy violation: the verdict is always returned as a
    :class:`~fusion_query_mcp.models.GuardResult`. When ``allowed`` is true the
    ``warnings`` list may still carry advisory alias findings.
    """
    if not sql or not sql.strip():
        return _reject(
            "Rejected: no SQL statement was provided. Send a single read-only "
            "statement that starts with SELECT or WITH."
        )

    if max_sql_chars is not None and len(sql) > max_sql_chars:
        return _reject(
            f"Rejected: the statement is {len(sql)} characters long, which "
            f"exceeds the {max_sql_chars}-character limit. Narrow the "
            "projection to the columns you actually need, drop unused CTEs, or "
            "split it into several smaller queries."
        )

    stripped = strip_sql_comments(sql)
    masked = mask_string_literals(stripped, mask_quoted_identifiers=True)

    if not masked.strip():
        return _reject(
            "Rejected: the statement contains no SQL outside comments. Send a "
            "single read-only statement that starts with SELECT or WITH."
        )

    # Rule 2 — at most one statement, and only a trailing ';'.
    for pos, ch in enumerate(masked):
        if ch != ";":
            continue
        if masked[pos + 1 :].strip():
            return _reject(
                "Rejected: the statement contains a ';' followed by more SQL, so "
                "it is more than one statement. This server runs exactly one "
                "read-only statement per call; send only the SELECT.",
                offending_token=";",
            )

    # Rule 3 — forbidden write/DDL tokens and PL/SQL packages.
    kw = _FORBIDDEN_RE.search(masked)
    if kw is not None:
        token = stripped[kw.start() : kw.end()]
        return _reject(
            f"Rejected: the statement contains the forbidden token '{token}'. "
            "This server is read-only; only SELECT and WITH statements are "
            "permitted.",
            offending_token=token,
        )
    pkg = _FORBIDDEN_PACKAGE_RE.search(masked)
    if pkg is not None:
        token = stripped[pkg.start() : pkg.end()]
        return _reject(
            f"Rejected: the statement references the PL/SQL package '{token}'. "
            "DBMS_* and UTL_* calls are not permitted; rewrite the query using "
            "plain SQL expressions.",
            offending_token=token,
        )

    # Rule 1 — the statement must start with SELECT or WITH.
    first_m = _FIRST_TOKEN_RE.match(masked)
    first_token = stripped[first_m.start(1) : first_m.end(1)] if first_m else ""
    if first_token.upper() not in ALLOWED_LEADING_KEYWORDS:
        shown = first_token or sql.strip()[:20]
        return _reject(
            f"Rejected: the statement starts with '{shown}'. This server is "
            "read-only; rewrite it as a SELECT (or WITH ... SELECT) statement.",
            offending_token=first_token or None,
        )

    # Rule 4 — deny-listed tables.
    if denied_table_patterns:
        hit = _deny_hit(extract_table_identifiers(stripped), list(denied_table_patterns))
        if hit is not None:
            identifier, pattern = hit
            return _reject(
                f"Rejected: the statement references '{identifier}', which is "
                f"blocked by the deny-list pattern '{pattern}'. Query a "
                "different table, or ask an administrator to adjust "
                "security.denied_table_patterns in config.yaml.",
                offending_token=identifier,
                matched_pattern=pattern,
            )

    # (The Fusion alias-sanity rule is not needed here: results come back as
    # cursor columns, not XML element names.)
    return GuardResult(
        allowed=True,
        reason=None,
        offending_token=None,
        matched_pattern=None,
        warnings=[],
    )


def enforce(
    sql: str,
    *,
    denied_table_patterns: Optional[list[str]] = None,
    max_sql_chars: Optional[int] = None,
) -> GuardResult:
    """Like :func:`check_sql`, but raise :class:`SqlGuardError` when rejected."""
    result = check_sql(
        sql,
        denied_table_patterns=denied_table_patterns,
        max_sql_chars=max_sql_chars,
    )
    if not result.allowed:
        raise SqlGuardError(result)
    return result
