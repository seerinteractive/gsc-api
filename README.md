# gsc-api

A command-line tool for the Google Search Console API, including the generative AI performance data
Google added on 2026-12-09 (AI Overviews / AI Mode clicks and impressions, plus platform properties).
Announcement: https://developers.google.com/search/blog/2026/12/search-console-api-ai-platforms

It needs Python 3.9 or newer. Examples use PowerShell on Windows; they work the same in macOS/Linux
shells (use `python3` if `python` isn't found).

## Setup (once)

### 1. Install

```powershell
py -m pip install -r requirements.txt     # Windows. Elsewhere: python3 -m pip install -r requirements.txt
```

Run it from this folder as `py gsc_api.py ...` (`python3 gsc_api.py ...` on macOS/Linux), as in the examples
below. Optional: `pipx install .` makes a `gsc-api` command you can run from anywhere instead.

If `python` opens the Microsoft Store, use `py`, or turn off the "App execution aliases" for Python in
Windows Settings.

### 2. A Google Cloud project with the Search Console API enabled

Google bills API usage (it's free here) to a "quota project", which must be a Cloud project you can use.
Create one at https://console.cloud.google.com/projectcreate, then enable the API:
https://console.cloud.google.com/apis/library/searchconsole.googleapis.com

The commands below refer to it as `$projectId`. Set it once per PowerShell window:

```powershell
$projectId = 'your-project-id'   # replace with your Cloud project ID
```

### 3. Sign in: pick one

**A. gcloud (Application Default Credentials).** Install the [gcloud CLI](https://cloud.google.com/sdk/docs/install), then:

```powershell
gcloud auth application-default login "--scopes=https://www.googleapis.com/auth/webmasters.readonly,https://www.googleapis.com/auth/cloud-platform"
gcloud auth application-default set-quota-project $projectId
```

- Quote the whole `--scopes=...` flag. Unquoted, PowerShell splits the value at the comma.
- Logging in again clears the quota project, so run `set-quota-project` again after every login.
  Or pass `--quota-project $projectId` on each command.
- If PowerShell says "running scripts is disabled", run `gcloud.cmd` instead of `gcloud`, or run
  `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

**B. Your own OAuth client (no gcloud).** In the same Cloud project:

1. Set up the OAuth consent screen (External, Testing) and add your Google account as a test user.
2. Create an OAuth client ID of type **Desktop app** and download its JSON.
3. Pass it on each command: `py gsc_api.py sites --client-secrets client.json --quota-project $projectId`

The first run opens a browser to sign in. The token is cached per client in your user profile,
`%APPDATA%\gsc-api\` on Windows (protected by your profile's permissions) and `~/.config/gsc-api/` elsewhere
(mode 600). Delete that folder to sign out.

## Commands

```powershell
py gsc_api.py sites                                           # properties you can read, incl. platform properties
py gsc_api.py ai-share sc-domain:example.com                  # all of Search vs AI features, last 28 days of final data
py gsc_api.py ai-share sc-domain:example.com --dims date --start 2026-05-18
py gsc_api.py query sc-domain:example.com --ai --dims date,page --format csv --out ai-pages.csv
py gsc_api.py query sc-domain:example.com --ai --dims page --all --format csv --out ai-pages-all.csv
py gsc_api.py query sc-domain:example.com --filter 'page:includingRegex:/(blog|news)/'
py gsc_api.py query sc-domain:example.com --ai --dry-run      # print the request without signing in
```

Run `py gsc_api.py query -h` (or `sites -h`, `ai-share -h`) to see every option.

## PowerShell notes

- `--dims date,page` works unquoted when you run `py gsc_api.py` or `gsc-api`. The comma only needs quoting
  for PowerShell-script commands such as `gcloud`, which is why the `--scopes=...` flag above is quoted.
- Wrap `--filter` values in **single quotes** when they contain `|`, `(`, `)`, `{`, `}` or `$`.
  PowerShell treats those characters as syntax, and expands `$` inside double quotes.
- Save files with `--out`, not `>`. In Windows PowerShell 5.1, `>` writes UTF-16 and garbles non-English
  URLs. CSVs written with `--out` include a byte-order mark, so Excel opens them as UTF-8.
- If Excel shows everything in one column (decimal-comma locales), use Data > From Text/CSV and pick
  comma as the delimiter.

## What the AI data does and doesn't include

- AI data is available from 2026-05-18 onward. Earlier days come back blank in `ai-share`, not as zero.
- AI data works only with `--type web`, `webMultimodal` or `discover` (`--ai-type` in `ai-share`).
- It has clicks, impressions and CTR. There is no position and no query-level breakdown.
- "Overall" includes the AI features, so `ai-share` reports AI as a share of the whole.
- The API returns the top rows, not a guaranteed complete set, even with `--all`. Page-level sums run
  slightly above the site totals.
- Hourly data: use `--dims hour --data-state hourly_all`. With `--data-state all` or `hourly_all` the
  default window ends today instead of three days ago.

## Troubleshooting

| Error mentions | Fix |
| --- | --- |
| `requires a quota project` | `set-quota-project`, or pass `--quota-project` |
| `has not been used in project` / `disabled` | Enable the Search Console API on that project |
| `permission to use project` | Use a Cloud project you own as the quota project |
| `insufficient authentication scopes` | Sign in again with the `--scopes=...` command above |
| `CERTIFICATE_VERIFY_FAILED` | A corporate proxy is inspecting traffic; get its root certificate from IT and set `$env:REQUESTS_CA_BUNDLE` to that file |

Rate limits (429) and Google server errors (5xx) are retried automatically with backoff.

## Tests

Offline, with no credentials needed. From this folder:

```powershell
py -m pip install pytest
py -m pytest -q
```

## License

MIT. See [LICENSE](LICENSE).
