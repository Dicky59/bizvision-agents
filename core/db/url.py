import os
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def normalize_db_url(url: str) -> str:
    """Make a libpq-style URL (e.g. from Neon) acceptable to asyncpg.

    ``sslmode=require`` becomes ``ssl=require``; ``channel_binding`` is dropped
    because asyncpg rejects it. URLs without these params are returned unchanged.
    """
    parts = urlsplit(url)
    if not parts.query:
        return url
    params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "channel_binding":
            continue
        if key == "sslmode":
            key = "ssl"
        params.append((key, value))
    return urlunsplit(parts._replace(query=urlencode(params)))


def mask_db_url(url: str) -> str:
    """The URL's shape with user and password replaced: safe to print."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme}://***:***@{host}{port}{parts.path}{query}"


def neon_endpoint_id(url: str) -> str:
    """The Neon endpoint id (`ep-…`): the first label of the host."""
    return (urlsplit(url).hostname or "").split(".", 1)[0]


def check_direct_url(url: str) -> list[str]:
    """Why this normalized URL is not a direct Neon connection for alembic; empty if it is."""
    problems: list[str] = []
    parts = urlsplit(url)
    if parts.scheme != "postgresql+asyncpg":
        problems.append("the scheme is not postgresql+asyncpg")
    host = parts.hostname or ""
    if not host:
        problems.append("no host")
    elif not host.endswith(".neon.tech"):
        problems.append("the host is not a neon.tech host")
    if neon_endpoint_id(url).endswith("-pooler"):
        problems.append("a -pooler host: use the direct connection string")
    elif host and not neon_endpoint_id(url).startswith("ep-"):
        problems.append("the host does not start with an endpoint id (ep-...)")
    if not parts.password:
        problems.append("no password in the string")
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    for leftover in ("sslmode", "channel_binding"):
        if leftover in params:
            problems.append(f"{leftover} is still in the query")
    if params.get("ssl") != "require":
        problems.append("no ssl=require in the query")
    return problems


def main() -> int:
    """For scripts/neon-url.sh: reads ALEMBIC_DATABASE_URL from the environment (never argv),
    prints the masked shape to stderr and the endpoint id to stdout; exit 1 on a problem."""
    raw = os.environ.get("ALEMBIC_DATABASE_URL", "")
    try:
        url = normalize_db_url(raw)
        shape = mask_db_url(url)
        problems = check_direct_url(url)
    except ValueError:  # e.g. a non-numeric port; the message could quote the input
        print("STOP: the string is not a valid URL", file=sys.stderr)
        return 1
    print(f"alembic will use: {shape}", file=sys.stderr)
    if problems:
        for p in problems:
            print(f"STOP: {p}", file=sys.stderr)
        return 1
    print(neon_endpoint_id(url))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
