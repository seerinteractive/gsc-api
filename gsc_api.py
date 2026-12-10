#!/usr/bin/env python3
"""gsc-api - pull Search Console data, including generative AI performance, from the API.

On 2026-12-09 Google added a `scope` body parameter to searchanalytics.query:
    scope "overall"       the default: all of Search, with AI features included
    scope "generativeAi"  AI features only. It works only with type web, webMultimodal or discover.
Generative AI data starts 2026-05-18. It returns clicks, impressions and ctr, with no position and
no query-level breakdown. Platform properties (YouTube, Instagram, TikTok, X) show up in `sites` as
sc-creator-profile:... and can be queried like any other property.
Source: https://developers.google.com/search/blog/2026/12/search-console-api-ai-platforms

Auth uses Application Default Credentials with the read-only Search Console scope. One-time setup:
    gcloud auth application-default login "--scopes=https://www.googleapis.com/auth/webmasters.readonly,https://www.googleapis.com/auth/cloud-platform"
Quote the whole flag: unquoted, PowerShell splits the value at the comma.
To use your own OAuth client (Desktop app) instead, pass --client-secrets path/to/client.json. The
token is cached per client under %APPDATA%\\gsc-api\\ on Windows, ~/.config/gsc-api/ elsewhere.

The REST endpoint is called directly, not through googleapiclient. The client library's bundled
discovery document may predate the `scope` parameter.

Usage:
    gsc-api sites
    gsc-api query sc-domain:example.com --ai --dims date
    gsc-api query sc-domain:example.com --ai --dims page --all --format csv --out ai-pages.csv
    gsc-api ai-share sc-domain:example.com --dims date
    gsc-api ai-share sc-domain:example.com --ai-type discover
    gsc-api query sc-domain:example.com --ai --dry-run     # print the request, no auth
(`python gsc_api.py ...` works the same without installing.)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote

API = "https://www.googleapis.com/webmasters/v3"
SCOPE_RO = "https://www.googleapis.com/auth/webmasters.readonly"
TYPES = ("web", "webMultimodal", "discover", "image", "video", "news", "googleNews")
AI_TYPES = ("web", "webMultimodal", "discover")
DIMENSIONS = ("date", "hour", "query", "page", "country", "device", "searchAppearance")
FILTER_DIMS = ("query", "page", "country", "device", "searchAppearance")
OPERATORS = ("equals", "notEquals", "contains", "notContains", "includingRegex", "excludingRegex")
DATA_STATES = ("final", "all", "hourly_all")
AI_DATA_START = dt.date(2026, 5, 18)
MAX_ROWS = 25000
FINAL_DATA_LAG_DAYS = 3
DEFAULT_DAYS = 28
HOURLY_DEFAULT_DAYS = 10
RETRY_STATUSES = (429, 500, 502, 503, 504)
FIX_ADC = ('gcloud auth application-default login "--scopes='
           'https://www.googleapis.com/auth/webmasters.readonly,https://www.googleapis.com/auth/cloud-platform"')
FIX_DEPS = ("Missing Python packages. From the gsc-api folder, run:\n  "
            f"{'py' if os.name == 'nt' else 'python3'} -m pip install -r requirements.txt")


class CliError(Exception):
    pass


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def config_dir() -> Path:
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "gsc-api"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gsc-api"


def login_hint() -> str:
    return (f"Log in again with the Search Console scope:\n  {FIX_ADC}\n"
            f"(With --client-secrets, delete the cached token in {config_dir()} and run again.)")


# ---------------------------------------------------------------- auth

def get_session(client_secrets: str | None = None, quota_project: str | None = None):
    try:
        import google.auth
        from google.auth.exceptions import DefaultCredentialsError, RefreshError, TransportError
        from google.auth.transport.requests import AuthorizedSession, Request
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
    except ImportError as e:
        raise CliError(FIX_DEPS) from e

    try:
        if client_secrets:
            creds = _installed_app_creds(client_secrets)
            if quota_project:
                creds = creds.with_quota_project(quota_project)
        else:
            try:
                creds, _ = google.auth.default(scopes=[SCOPE_RO], quota_project_id=quota_project)
            except DefaultCredentialsError as e:
                raise CliError(f"No Application Default Credentials found. Run:\n  {FIX_ADC}") from e
        if not creds.valid:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                raise CliError(f"Google rejected the saved credentials ({e}).\n{login_hint()}") from e
    except TransportError as e:
        raise CliError(f"Could not reach Google to sign in ({e}). Check your connection, VPN or proxy.") from e

    session = AuthorizedSession(creds)
    # searchanalytics.query is a read, so retrying the POST on quota/backend errors is safe.
    retry = Retry(total=5, backoff_factor=2, status_forcelist=RETRY_STATUSES,
                  allowed_methods=frozenset({"GET", "POST"}), raise_on_status=False)
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def token_path(client_id: str) -> Path:
    return config_dir() / f"token-{hashlib.sha256(client_id.encode()).hexdigest()[:12]}.json"


def read_client_id(client_secrets: str) -> str:
    try:
        client_id = json.loads(Path(client_secrets).read_text(encoding="utf-8"))["installed"]["client_id"]
        if not isinstance(client_id, str) or not client_id:
            raise ValueError("client_id")
        return client_id
    except OSError as e:
        raise CliError(f"Could not read --client-secrets file: {e}") from e
    except (ValueError, KeyError, TypeError) as e:
        raise CliError(not_desktop_client(client_secrets)) from e


def not_desktop_client(client_secrets: str) -> str:
    return (f"{client_secrets} is not an OAuth client JSON for a Desktop app. In the Cloud console, "
            "create an OAuth client ID of type 'Desktop app' and download its JSON.")


def write_private(path: Path, text: str) -> None:
    """Write a file only the current user can read (the token holds a refresh token)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)  # an existing file keeps its old mode through os.open


def _installed_app_creds(client_secrets: str):
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as e:
        raise CliError(FIX_DEPS) from e

    cache = token_path(read_client_id(client_secrets))
    creds = None
    if cache.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(cache), [SCOPE_RO])
        except ValueError:
            creds = None  # unreadable or incomplete cache: sign in again
    if creds and not creds.valid and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            creds = None  # revoked or expired grant: sign in again
    if not creds or not creds.valid:
        try:
            flow = InstalledAppFlow.from_client_secrets_file(client_secrets, [SCOPE_RO])
        except ValueError as e:
            raise CliError(not_desktop_client(client_secrets)) from e
        creds = flow.run_local_server(port=0, prompt="consent")  # consent makes Google return a refresh token
    write_private(cache, creds.to_json())
    return creds


# ---------------------------------------------------------------- api errors

def _error_message(resp) -> str:
    try:
        payload = resp.json()
    except ValueError:
        return resp.text
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict) and err.get("message"):
        return err["message"]
    return resp.text


def _error_hint(status: int, msg: str) -> str:
    low = msg.lower()
    if status == 401 or (status == 403 and "insufficient authentication scopes" in low):
        return f"The credentials lack the Search Console scope. {login_hint()}"
    if status == 403 and "requires a quota project" in low:
        return ("No quota project is set on your credentials. Set one once with\n"
                "  gcloud auth application-default set-quota-project <your-project-id>\n"
                "or pass --quota-project <your-project-id> on each call.")
    if status == 403 and ("has not been used in project" in low or "it is disabled" in low):
        return ("The Search Console API isn't enabled on this quota project. Enable it in the Cloud console\n"
                "  https://console.cloud.google.com/apis/library/searchconsole.googleapis.com\n"
                "or pass --quota-project <a project where it is enabled>.")
    if status == 403 and "permission to use project" in low:
        return ("Your account can't bill API usage to that quota project. Use a Cloud project you own, with the\n"
                "Search Console API enabled: --quota-project <your-project-id>.")
    if status == 403:
        return "The signed-in Google account has no access to this property. Run `sites` to see what it can read."
    if status == 429:
        return "Search Console API quota exceeded, even after retries. Wait a few minutes, or pull fewer rows."
    if status == 400 and re.search(r"""["']scope["']""", msg):
        return ("The API rejected the `scope` field. This tool sends Google's documented sample value "
                "\"generativeAi\"; the API description spells the enum GENERATIVE_AI. Or the release may not "
                "have reached this endpoint yet.")
    return ""


def api_error(resp) -> str:
    msg = _error_message(resp)
    hint = _error_hint(resp.status_code, msg)
    return f"Search Console API {resp.status_code}: {msg}" + (f"\n{hint}" if hint else "")


def call_api(send, url: str, **kwargs) -> dict:
    """Send one request with `send` (session.get or session.post) and return the JSON body."""
    resp = send(url, timeout=120, **kwargs)
    if resp.status_code != 200:
        raise CliError(api_error(resp))
    try:
        return resp.json()
    except ValueError as e:
        raise CliError(f"Search Console API returned a response that isn't JSON from {url}") from e


# ---------------------------------------------------------------- requests

@dataclass(frozen=True)
class Pull:
    """One searchanalytics.query request, before paging."""
    site: str
    start: dt.date
    end: dt.date
    type: str = "web"
    scope: str = "overall"
    data_state: str = "final"
    dims: tuple[str, ...] = ()
    filters: tuple[dict, ...] = ()
    row_limit: int = 1000
    fetch_all: bool = False

    @classmethod
    def from_args(cls, args: argparse.Namespace, today: dt.date | None = None) -> Pull:
        today = today or dt.date.today()
        end = args.end or (today - dt.timedelta(days=FINAL_DATA_LAG_DAYS) if args.data_state == "final" else today)
        days = HOURLY_DEFAULT_DAYS if args.data_state == "hourly_all" else DEFAULT_DAYS
        start = args.start or end - dt.timedelta(days=days - 1)
        return cls(site=args.site, start=start, end=end, type=args.type, scope=args.scope,
                   data_state=args.data_state, dims=tuple(args.dims),
                   filters=tuple(args.filter or ()), row_limit=args.row_limit, fetch_all=args.all)

    @property
    def url(self) -> str:
        return f"{API}/sites/{quote(self.site, safe='')}/searchAnalytics/query"

    @property
    def page_size(self) -> int:
        return MAX_ROWS if self.fetch_all else self.row_limit

    def body(self, start_row: int = 0) -> dict:
        body = {
            "startDate": self.start.isoformat(),
            "endDate": self.end.isoformat(),
            "type": self.type,
            "dataState": self.data_state,
            "rowLimit": self.page_size,
            "startRow": start_row,
        }
        if self.scope != "overall":
            body["scope"] = self.scope  # sent only when needed, so plain pulls don't depend on the new field
        if self.dims:
            body["dimensions"] = list(self.dims)
        if self.filters:
            body["dimensionFilterGroups"] = [{"groupType": "and", "filters": list(self.filters)}]
        return body


def validate(pull: Pull) -> list[str]:
    """Raise on requests the API is documented to reject; return warnings for the rest."""
    notes = []
    if pull.start > pull.end:
        raise CliError(f"--start {pull.start} is after --end {pull.end}.")
    if not 1 <= pull.row_limit <= MAX_ROWS:
        raise CliError(f"--row-limit must be 1-{MAX_ROWS}.")
    if "hour" in pull.dims and pull.data_state != "hourly_all":
        notes.append("Google pairs the hour dimension with --data-state hourly_all; "
                     f"expect an error or no rows with {pull.data_state}.")
    if pull.scope == "generativeAi":
        if pull.type not in AI_TYPES:
            raise CliError(f"Generative AI data exists only for type {', '.join(AI_TYPES)} (got {pull.type}).")
        if pull.start < AI_DATA_START:
            notes.append(f"Generative AI data starts {AI_DATA_START}; days before that return no AI rows.")
        if "query" in pull.dims:
            notes.append("Google says generative AI data has no query-level breakdown; "
                         "expect an error or no rows with the query dimension.")
    return notes


def fetch_rows(session, pull: Pull) -> tuple[list[dict], bool]:
    """Return (rows, truncated). truncated=True means the row limit was hit without --all."""
    rows, start_row = [], 0
    while True:
        batch = call_api(session.post, pull.url, json=pull.body(start_row)).get("rows", [])
        rows.extend(batch)
        if len(batch) < pull.page_size:
            return rows, False
        if not pull.fetch_all:
            return rows, True
        start_row += len(batch)


def list_sites(session) -> list[dict]:
    out = []
    for s in call_api(session.get, f"{API}/sites").get("siteEntry", []):
        pp = s.get("platformProperty") or {}
        out.append({"site": s.get("siteUrl"), "permission": s.get("permissionLevel"),
                    "platform": pp.get("platform", ""), "handle": pp.get("handle", "")})
    return sorted(out, key=lambda r: r["site"] or "")


# ---------------------------------------------------------------- shaping

def flatten(rows: list[dict], dims) -> list[dict]:
    out = []
    for r in rows:
        rec = dict(zip(dims, r.get("keys", [])))
        rec["clicks"] = r.get("clicks", 0)
        rec["impressions"] = r.get("impressions", 0)
        rec["ctr"] = r.get("ctr")
        if "position" in r:
            rec["position"] = r["position"]
        out.append(rec)
    return out


def _metric(row, field, complete):
    if row is not None:
        return row.get(field, 0)
    return 0 if complete else None  # absent from a truncated result means unknown, not zero


def _ratio(num, den):
    if num is None or not den:
        return None
    return num / den


def join_share(all_rows: list[dict], ai_rows: list[dict], dims,
               all_truncated: bool = False, ai_truncated: bool = False) -> list[dict]:
    """Line up overall and generativeAi rows on their keys and compute AI share."""
    def key(r):
        return tuple(r.get("keys", []))

    ai_by_key = {key(r): r for r in ai_rows}
    all_by_key = {key(r): r for r in all_rows}
    keys = list(all_by_key) + [k for k in ai_by_key if k not in all_by_key]
    out = []
    for k in keys:
        rec = dict(zip(dims, k))
        # Days before AI data exists are a gap, not zero AI traffic. Hour keys start with the date.
        day = (rec.get("date") or rec.get("hour") or "")[:10]
        ai_complete = not ai_truncated and not (day and day < AI_DATA_START.isoformat())
        a, g = all_by_key.get(k), ai_by_key.get(k)
        all_c, ai_c = _metric(a, "clicks", not all_truncated), _metric(g, "clicks", ai_complete)
        all_i, ai_i = _metric(a, "impressions", not all_truncated), _metric(g, "impressions", ai_complete)
        rec.update({
            "all_clicks": all_c, "ai_clicks": ai_c, "ai_click_share": _ratio(ai_c, all_c),
            "all_impressions": all_i, "ai_impressions": ai_i, "ai_impression_share": _ratio(ai_i, all_i),
            "ai_ctr": g.get("ctr") if g else None,
        })
        out.append(rec)
    return out


def sort_records(records: list[dict], dims, metric: str) -> list[dict]:
    if "date" in dims or "hour" in dims:
        field = "hour" if "hour" in dims else "date"
        return sorted(records, key=lambda r: r.get(field) or "")
    return sorted(records, key=lambda r: -(r.get(metric) or 0))


# ---------------------------------------------------------------- output

def _cell(col, v):
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        if col.endswith(("ctr", "share")):
            return f"{v:.2%}"
        if col == "position":
            return f"{v:.1f}"
        return f"{v:,.0f}"
    s = str(v)
    return s if len(s) <= 90 else s[:87] + "..."


def render(records: list[dict], columns: list[str], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(records, indent=2, ensure_ascii=False) + "\n"
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(records)
        return buf.getvalue()
    cells = [[_cell(c, r.get(c)) for c in columns] for r in records]
    widths = [max([len(c)] + [len(row[i]) for row in cells]) for i, c in enumerate(columns)]
    numeric = [bool(records) and all(isinstance(r.get(c), (int, float)) or r.get(c) is None for r in records)
               for c in columns]

    def line(vals):
        return "  ".join(v.rjust(w) if n else v.ljust(w) for v, w, n in zip(vals, widths, numeric)).rstrip()

    out = [line(columns), line(["-" * w for w in widths])] + [line(r) for r in cells]
    return "\n".join(out) + "\n"


def output(records: list[dict], columns: list[str], args: argparse.Namespace) -> None:
    text = render(records, columns, args.format)
    if not args.out:
        sys.stdout.write(text)
        return
    p = Path(args.out).resolve()
    # A BOM makes Excel on Windows read the CSV as UTF-8 instead of the local code page.
    encoding = "utf-8-sig" if args.format == "csv" else "utf-8"
    try:
        with open(p, "w", encoding=encoding, newline="") as f:
            f.write(text)
    except OSError as e:
        raise CliError(f"Could not write {p}: {e.strerror}. If it's open in Excel, close it and run again.") from e
    print(f"wrote {p}", file=sys.stderr)


# ---------------------------------------------------------------- commands

def _fetch(args: argparse.Namespace, pulls: list[Pull]) -> list[tuple[list[dict], bool]] | None:
    """Validate, honour --dry-run (returns None), then fetch each pull in order."""
    for pull in pulls:
        for note in validate(pull):
            warn(note)
    if args.dry_run:
        for pull in pulls:
            print(f"POST {pull.url}")
            print(json.dumps(pull.body(), indent=2))
        return None
    session = get_session(args.client_secrets, args.quota_project)
    return [fetch_rows(session, pull) for pull in pulls]


def cmd_sites(args: argparse.Namespace) -> int:
    records = list_sites(get_session(args.client_secrets, args.quota_project))
    output(records, ["site", "permission", "platform", "handle"], args)
    print(f"{len(records)} properties", file=sys.stderr)
    return 0


def cmd_query(args: argparse.Namespace) -> int:
    pull = Pull.from_args(args)
    results = _fetch(args, [pull])
    if results is None:
        return 0
    [(rows, truncated)] = results
    records = sort_records(flatten(rows, pull.dims), pull.dims, "clicks")
    columns = list(pull.dims) + ["clicks", "impressions", "ctr"]
    if any("position" in r for r in records):
        columns.append("position")
    output(records, columns, args)
    print(f"{len(records)} rows | scope={pull.scope} type={pull.type} {pull.start}..{pull.end} "
          f"dataState={pull.data_state}", file=sys.stderr)
    if truncated:
        warn(f"hit the row limit ({pull.row_limit}); more rows may exist. Use --all to page through them.")
    if not records and pull.scope == "generativeAi":
        warn("no rows. Google returns none when the property had no generative AI impressions in the range.")
    return 0


def cmd_ai_share(args: argparse.Namespace) -> int:
    ai = Pull.from_args(args)
    results = _fetch(args, [replace(ai, scope="overall"), ai])
    if results is None:
        return 0
    [(all_rows, all_trunc), (ai_rows, ai_trunc)] = results
    records = sort_records(join_share(all_rows, ai_rows, ai.dims, all_trunc, ai_trunc), ai.dims, "all_clicks")
    columns = list(ai.dims) + ["all_clicks", "ai_clicks", "ai_click_share",
                               "all_impressions", "ai_impressions", "ai_impression_share", "ai_ctr"]
    output(records, columns, args)
    print(f"{len(all_rows)} overall rows, {len(ai_rows)} generativeAi rows | type={ai.type} "
          f"{ai.start}..{ai.end} dataState={ai.data_state}", file=sys.stderr)
    if all_trunc or ai_trunc:
        warn("a pull hit the row limit, so blank cells mean 'not in the top rows', not zero. Use --all.")
    if not ai_rows:
        warn("no generativeAi rows. Google returns none when the property had no AI impressions in the range.")
    return 0


# ---------------------------------------------------------------- cli

def _date(s: str) -> dt.date:
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {s!r}") from None


def _dims(s: str) -> list[str]:
    dims = [d.strip() for d in s.split(",") if d.strip()]
    bad = [d for d in dims if d not in DIMENSIONS]
    if bad:
        raise argparse.ArgumentTypeError(f"unknown dimension(s) {bad}; choose from {', '.join(DIMENSIONS)}")
    return dims


def parse_filter(spec: str) -> dict:
    parts = spec.split(":", 2)
    if len(parts) != 3 or not parts[2]:
        raise argparse.ArgumentTypeError(f"must look like dimension:operator:expression, got {spec!r}")
    dim, op, expr = parts
    if dim not in FILTER_DIMS:
        raise argparse.ArgumentTypeError(f"dimension must be one of {', '.join(FILTER_DIMS)}, got {dim!r}")
    if op not in OPERATORS:
        raise argparse.ArgumentTypeError(f"operator must be one of {', '.join(OPERATORS)}, got {op!r}")
    return {"dimension": dim, "operator": op, "expression": expr}


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--client-secrets", metavar="FILE",
                        help="OAuth client JSON (Desktop app); use instead of Application Default Credentials")
    common.add_argument("--quota-project", metavar="PROJECT_ID",
                        help="Google Cloud project to bill API quota to (overrides the ADC file)")
    common.add_argument("--format", choices=["table", "csv", "json"], default="table")
    common.add_argument("--out", metavar="FILE",
                        help="write output to this file instead of stdout (CSV gets a BOM so Excel reads it)")

    pull = argparse.ArgumentParser(add_help=False)
    pull.add_argument("site", help="property, e.g. sc-domain:example.com, https://www.example.com/, "
                                   "or sc-creator-profile:... (see `sites`)")
    pull.add_argument("--start", type=_date, help=f"YYYY-MM-DD (default: {DEFAULT_DAYS} days ending --end; "
                                                  f"{HOURLY_DEFAULT_DAYS} with hourly_all)")
    pull.add_argument("--end", type=_date, help=f"YYYY-MM-DD (default: today minus {FINAL_DATA_LAG_DAYS} days "
                                                "for final data, today otherwise)")
    pull.add_argument("--dims", type=_dims, default=[], metavar="DIM[,DIM...]",
                      help=f"comma list of {', '.join(DIMENSIONS)}")
    pull.add_argument("--filter", type=parse_filter, action="append", metavar="DIM:OP:EXPR",
                      help=f"repeatable; OP is one of {', '.join(OPERATORS)}. e.g. page:contains:/blog/ "
                           "(in PowerShell, wrap regex filters in single quotes)")
    pull.add_argument("--row-limit", type=int, default=1000, help=f"rows per request, 1-{MAX_ROWS} (default 1000)")
    pull.add_argument("--all", action="store_true",
                      help=f"keep paging, {MAX_ROWS} rows per request, until the API stops returning rows "
                           "(Google returns top rows, not a guaranteed complete set)")
    pull.add_argument("--data-state", choices=DATA_STATES, default="final")
    pull.add_argument("--dry-run", action="store_true", help="print the request body and exit; no auth")

    p = argparse.ArgumentParser(prog="gsc-api", description="Search Console API, including generative AI data.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sites", parents=[common], help="list properties, including platform properties"
                   ).set_defaults(func=cmd_sites)
    q = sub.add_parser("query", parents=[common, pull], help="searchanalytics.query")
    q.add_argument("--type", choices=TYPES, default="web")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--scope", choices=["overall", "generativeAi"], default="overall")
    g.add_argument("--ai", dest="scope", action="store_const", const="generativeAi",
                   help="shorthand for --scope generativeAi")
    q.set_defaults(func=cmd_query)
    s = sub.add_parser("ai-share", parents=[common, pull], help="overall vs generativeAi side by side")
    s.add_argument("--ai-type", dest="type", choices=AI_TYPES, default="web")
    s.set_defaults(func=cmd_ai_share, scope="generativeAi")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
    except OSError as e:  # requests' network errors are OSErrors
        print(f"error: could not reach Google ({e}). Check your connection, VPN or proxy.", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
