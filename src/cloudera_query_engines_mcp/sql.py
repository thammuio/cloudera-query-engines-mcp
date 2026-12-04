"""Small SQL helpers: a read-only check and safe identifier quoting.

The read-only check is a guard rail for the agent, not a security boundary.
Real access control is what Ranger grants the connecting user.
"""

import re

READ_ONLY_STARTS = {"select", "with", "from", "show", "describe", "desc", "explain", "values"}
# These can only ever read, whatever words follow (SHOW CREATE TABLE, SHOW GRANT ...).
ALWAYS_READ_ONLY = {"show", "describe", "desc"}

# Checked anywhere in the statement, because "WITH ... INSERT" and
# "EXPLAIN ANALYZE <write>" start with a harmless keyword but still write.
WRITE_KEYWORDS = {
    "insert", "update", "delete", "merge", "upsert", "create", "drop", "alter",
    "truncate", "load", "grant", "revoke", "msck", "export", "import", "refresh", "call",
    "optimize", "vacuum",
}  # fmt: skip
# Trino table functions that send a raw statement to another system, e.g.
# TABLE(pg.system.query(query => 'DELETE ...')): the statement hides inside a string.
_PASS_THROUGH = re.compile(r"\.\s*(query|raw_query|execute)\s*\(")

# Comments, string literals and `quoted identifiers`: text that is not SQL keywords.
# A line comment ends at \n or \r: both engines treat either as a line break, so anything
# after "--\r" is live SQL and must stay visible to the check.
_NOT_CODE = re.compile(r"--[^\n\r]*|/\*.*?\*/|'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`", re.DOTALL)
_IDENTIFIER = re.compile(r"[A-Za-z0-9_]+")


class SqlError(ValueError):
    """The statement or identifier was rejected before reaching the engine."""


def check_statement(sql: str, allow_writes: bool) -> str:
    """Return the statement ready to run, or raise SqlError.

    Always: exactly one statement. Unless writes are allowed: read-only statements only.
    """
    code = _NOT_CODE.sub(" ", sql).strip().rstrip(";").strip()
    if not code:
        raise SqlError("Empty statement")
    if ";" in code:
        raise SqlError("Only one statement per call")
    if not allow_writes:
        lowered = re.sub(r"\b\d+\.(?=[a-z_])", "0 ", code.lower())  # "1.insert" is a number, then INSERT
        # Whole words only (so `load1` is not LOAD), skipping names after a dot (`t.update`).
        words = re.findall(r"(?<![.\w])[a-z_][a-z0-9_]*", lowered)
        if not words or words[0] not in READ_ONLY_STARTS:
            raise SqlError(
                "Server is read-only: only SELECT, WITH, FROM, SHOW, DESCRIBE, EXPLAIN and VALUES are allowed. "
                "Start the server with --allow-writes to change that."
            )
        blocked = WRITE_KEYWORDS.intersection(words)
        if blocked and words[0] not in ALWAYS_READ_ONLY:
            raise SqlError(f"Server is read-only: statement contains {', '.join(sorted(blocked)).upper()}")
        if (
            words.count("analyze") > 1
        ):  # EXPLAIN ANALYZE runs the statement: fine for a query, not for ANALYZE
            raise SqlError("Server is read-only: statement contains ANALYZE")
        if _PASS_THROUGH.search(lowered):
            raise SqlError("Server is read-only: pass-through table functions are not allowed")
    return sql.strip().rstrip(";").strip()


def quote(*parts: str, char: str = "`") -> str:
    """Quote a dotted name: quote("db", "tbl") -> `db`.`tbl` (Trino uses char='"')."""
    for part in parts:
        if not _IDENTIFIER.fullmatch(part or ""):
            raise SqlError(f"Invalid name '{part}': only letters, digits and underscores are allowed")
    return ".".join(f"{char}{part}{char}" for part in parts)
