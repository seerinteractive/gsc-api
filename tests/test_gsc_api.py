"""Offline tests for gsc_api.py (no network, no credentials). From the gsc-api folder, run:
python -m pytest tests -q
"""
import argparse
import datetime as dt
import json
import os
import stat
import warnings

import pytest

import gsc_api


def _pull(argv, today=None):
    return gsc_api.Pull.from_args(gsc_api.build_parser().parse_args(argv), today=today)


class FakeResp:
    def __init__(self, status, payload, text=None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeSession:
    """Serves `total` rows in pages; records every request body."""

    def __init__(self, total=0, status=200, error=None):
        self.total, self.status, self.error, self.bodies = total, status, error, []

    def post(self, url, json, timeout):
        self.bodies.append(json)
        if self.status != 200:
            return FakeResp(self.status, {"error": {"message": self.error}})
        start, limit = json["startRow"], json["rowLimit"]
        n = max(0, min(limit, self.total - start))
        rows = [{"keys": [f"https://x.com/{start + i}"], "clicks": 1, "impressions": 10, "ctr": 0.1}
                for i in range(n)]
        return FakeResp(200, {"rows": rows} if rows else {})


# ---------------------------------------------------------------- request building

def test_ai_body_has_scope_type_dims_and_filter():
    p = _pull(["query", "sc-domain:x.com", "--ai", "--dims", "date,page",
               "--start", "2026-11-01", "--end", "2026-11-30", "--filter", "page:contains:/blog/"])
    assert p.body() == {
        "startDate": "2026-11-01", "endDate": "2026-11-30", "type": "web", "dataState": "final",
        "rowLimit": 1000, "startRow": 0, "scope": "generativeAi", "dimensions": ["date", "page"],
        "dimensionFilterGroups": [{"groupType": "and", "filters": [
            {"dimension": "page", "operator": "contains", "expression": "/blog/"}]}],
    }


def test_overall_body_omits_scope():
    p = _pull(["query", "sc-domain:x.com"])
    assert p.scope == "overall" and "scope" not in p.body()


@pytest.mark.parametrize("argv", [
    ["sc-domain:x.com", "--dims", "date,page"], ["--dims", "date,page", "sc-domain:x.com"]])
def test_dims_comma_list_before_or_after_site(argv):
    p = _pull(["query", *argv])
    assert p.dims == ("date", "page") and p.site == "sc-domain:x.com"


def test_unknown_dimension_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        gsc_api.build_parser().parse_args(["query", "sc-domain:x.com", "--dims", "date,url"])
    assert e.value.code == 2 and "unknown dimension" in capsys.readouterr().err


def test_default_window_is_28_days_ending_3_days_ago():
    p = _pull(["query", "sc-domain:x.com"])
    assert p.end == dt.date.today() - dt.timedelta(days=3)
    assert (p.end - p.start).days == 27


@pytest.mark.parametrize("state,days", [("all", 28), ("hourly_all", 10)])
def test_fresh_data_states_default_to_ending_today(state, days):
    today = dt.date(2026, 12, 9)
    p = _pull(["query", "sc-domain:x.com", "--data-state", state], today=today)
    assert p.end == today and (p.end - p.start).days == days - 1


def test_filter_expression_may_contain_colons():
    f = gsc_api.parse_filter("page:includingRegex:^https://x.com/(a|b)")
    assert f["expression"] == "^https://x.com/(a|b)"


@pytest.mark.parametrize("spec", ["page:contains", "url:contains:x", "page:like:x"])
def test_bad_filters_rejected(spec):
    with pytest.raises(argparse.ArgumentTypeError):
        gsc_api.parse_filter(spec)


def test_ai_share_sends_ai_type_as_type():
    p = _pull(["ai-share", "sc-domain:x.com", "--ai-type", "discover"])
    assert p.type == "discover" and p.scope == "generativeAi"


def test_ai_scope_rejects_image_type():
    p = _pull(["query", "sc-domain:x.com", "--ai", "--type", "image"])
    with pytest.raises(gsc_api.CliError, match="web, webMultimodal, discover"):
        gsc_api.validate(p)


def test_ai_warnings_for_early_dates_and_query_dim():
    p = _pull(["query", "sc-domain:x.com", "--ai", "--dims", "query", "--start", "2026-05-01", "--end", "2026-06-01"])
    notes = gsc_api.validate(p)
    assert any("2026-05-18" in n for n in notes)
    assert any("query-level" in n for n in notes)


def test_hour_without_hourly_all_warns():
    assert any("hourly_all" in n for n in gsc_api.validate(_pull(["query", "sc-domain:x.com", "--dims", "hour"])))
    p = _pull(["query", "sc-domain:x.com", "--dims", "hour", "--data-state", "hourly_all"])
    assert gsc_api.validate(p) == []


def test_site_url_is_fully_encoded():
    assert _pull(["query", "sc-domain:x.com"]).url.endswith("/sites/sc-domain%3Ax.com/searchAnalytics/query")
    assert "https%3A%2F%2Fwww.x.com%2F" in _pull(["query", "https://www.x.com/"]).url


# ---------------------------------------------------------------- paging and errors

def test_all_pages_through_every_row():
    s = FakeSession(total=25003)
    rows, truncated = gsc_api.fetch_rows(s, _pull(["query", "sc-domain:x.com", "--ai", "--all"]))
    assert len(rows) == 25003 and not truncated
    assert [b["startRow"] for b in s.bodies] == [0, 25000]


def test_without_all_reports_truncation():
    pull = _pull(["query", "sc-domain:x.com", "--row-limit", "10"])
    rows, truncated = gsc_api.fetch_rows(FakeSession(total=50), pull)
    assert len(rows) == 10 and truncated


def test_api_error_names_scope_rejection():
    s = FakeSession(status=400, error='Invalid JSON payload received. Unknown name "scope"')
    with pytest.raises(gsc_api.CliError, match="may not have reached"):
        gsc_api.fetch_rows(s, _pull(["query", "sc-domain:x.com", "--ai"]))


def test_other_400s_mentioning_scope_get_no_scope_hint():
    msg = gsc_api.api_error(FakeResp(400, {"error": {"message": "Dimension query is not supported with scope AI"}}))
    assert "rejected the `scope` field" not in msg


def test_403_insufficient_scope_gets_login_hint():
    s = FakeSession(status=403, error="Request had insufficient authentication scopes.")
    with pytest.raises(gsc_api.CliError, match="application-default login"):
        gsc_api.fetch_rows(s, _pull(["query", "sc-domain:x.com"]))


@pytest.mark.parametrize("status,message,expected", [
    (403, "The searchconsole.googleapis.com API requires a quota project, which is not set by default.",
     "set-quota-project"),
    (403, "Google Search Console API has not been used in project p before or it is disabled.", "isn't enabled"),
    (403, "Caller does not have required permission to use project p.", "Cloud project you own"),
    (403, "User does not have sufficient permission for site 'sc-domain:x.com'.", "no access to this property"),
    (429, "Quota exceeded. Insufficient tokens for quota.", "quota exceeded"),
])
def test_error_hints_are_distinct(status, message, expected):
    with pytest.raises(gsc_api.CliError, match=expected):
        gsc_api.fetch_rows(FakeSession(status=status, error=message), _pull(["query", "sc-domain:x.com"]))


@pytest.mark.parametrize("payload,text", [
    ({"error": "invalid_grant"}, '{"error": "invalid_grant"}'),
    (["not", "an", "object"], '["not", "an", "object"]'),
    (ValueError("not json"), "<html>Bad Gateway</html>"),
])
def test_api_error_survives_odd_bodies(payload, text):
    assert text in gsc_api.api_error(FakeResp(502, payload, text))


def test_non_json_success_is_a_clean_error():
    with pytest.raises(gsc_api.CliError, match="isn't JSON"):
        gsc_api.call_api(lambda url, **k: FakeResp(200, ValueError("x"), "<html>"), "https://x")


# ---------------------------------------------------------------- shaping and output

def test_join_share_complete_results_treat_missing_as_zero():
    all_rows = [{"keys": ["a"], "clicks": 100, "impressions": 1000}, {"keys": ["b"], "clicks": 50, "impressions": 400}]
    ai_rows = [{"keys": ["a"], "clicks": 20, "impressions": 300, "ctr": 0.0667}]
    recs = {r["page"]: r for r in gsc_api.join_share(all_rows, ai_rows, ["page"])}
    assert recs["a"]["ai_click_share"] == pytest.approx(0.2)
    assert recs["a"]["ai_impression_share"] == pytest.approx(0.3)
    assert recs["b"]["ai_clicks"] == 0 and recs["b"]["ai_click_share"] == 0


def test_join_share_truncated_ai_leaves_missing_blank():
    all_rows = [{"keys": ["b"], "clicks": 50, "impressions": 400}]
    recs = gsc_api.join_share(all_rows, [], ["page"], ai_truncated=True)
    assert recs[0]["ai_clicks"] is None and recs[0]["ai_click_share"] is None


def test_join_share_pre_launch_hours_are_blank():
    all_rows = [{"keys": ["2026-05-17T23:00:00-07:00"], "clicks": 5, "impressions": 50}]
    recs = gsc_api.join_share(all_rows, [], ["hour"])
    assert recs[0]["ai_clicks"] is None


def test_render_formats_percent_and_blank():
    recs = [{"date": "2026-11-01", "clicks": 1234.0, "ctr": 0.01234, "ai_click_share": None}]
    out = gsc_api.render(recs, ["date", "clicks", "ctr", "ai_click_share"], "table")
    assert "1,234" in out and "1.23%" in out


# ---------------------------------------------------------------- auth helpers

def test_token_cache_is_per_client_and_private(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    a, b = gsc_api.token_path("client-a"), gsc_api.token_path("client-b")
    assert a != b and a.parent == tmp_path / "gsc-api"
    gsc_api.write_private(a, "{}")
    if os.name != "nt":
        assert stat.S_IMODE(a.stat().st_mode) == 0o600


def test_client_secrets_must_be_a_desktop_client(tmp_path):
    web = tmp_path / "web.json"
    web.write_text(json.dumps({"web": {"client_id": "x"}}), encoding="utf-8")
    with pytest.raises(gsc_api.CliError, match="Desktop app"):
        gsc_api.read_client_id(str(web))
    nulled = tmp_path / "null.json"
    nulled.write_text(json.dumps({"installed": {"client_id": None}}), encoding="utf-8")
    with pytest.raises(gsc_api.CliError, match="Desktop app"):
        gsc_api.read_client_id(str(nulled))
    with pytest.raises(gsc_api.CliError, match="Could not read"):
        gsc_api.read_client_id(str(tmp_path / "missing.json"))
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"installed": {"client_id": "abc"}}), encoding="utf-8")
    assert gsc_api.read_client_id(str(ok)) == "abc"


def test_quota_project_suppresses_adc_no_quota_project_warning(tmp_path, monkeypatch):
    import google.auth._cloud_sdk as _cloud_sdk
    from google.oauth2.credentials import Credentials

    adc_file = tmp_path / "adc.json"
    adc_file.write_text(json.dumps({
        "client_id": _cloud_sdk.CLOUD_SDK_CLIENT_ID,
        "client_secret": "fake-secret",
        "refresh_token": "fake-token",
        "type": "authorized_user",
    }), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_file))
    for var in ("GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT"):
        monkeypatch.delenv(var, raising=False)

    def fake_refresh(self, request):
        self.token = "fake-token"

    monkeypatch.setattr(Credentials, "refresh", fake_refresh)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        session = gsc_api.get_session(quota_project="my-quota-proj")
    assert caught == []
    assert session.credentials.quota_project_id == "my-quota-proj"


def test_client_secrets_applies_quota_project(monkeypatch):
    from google.oauth2.credentials import Credentials

    creds = Credentials(
        token="tok",
        refresh_token="ref",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="cid",
        client_secret="sec",
    )
    monkeypatch.setattr(gsc_api, "_installed_app_creds", lambda path: creds)
    session = gsc_api.get_session(client_secrets="client.json", quota_project="my-quota-proj")
    assert session.credentials.quota_project_id == "my-quota-proj"


# ---------------------------------------------------------------- end to end

def test_dry_run_needs_no_credentials(capsys, monkeypatch):
    monkeypatch.setattr(gsc_api, "get_session", lambda *a, **k: pytest.fail("dry run must not authenticate"))
    assert gsc_api.main(["ai-share", "sc-domain:x.com", "--dims", "date", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert out.count("POST ") == 2 and '"scope": "generativeAi"' in out


class ScopedSession:
    """Answers sites.list and searchanalytics.query; generativeAi returns a fraction of overall."""

    def __init__(self):
        self.bodies = []

    def get(self, url, timeout):
        return FakeResp(200, {"siteEntry": [
            {"siteUrl": "sc-domain:x.com", "permissionLevel": "siteOwner"},
            {"siteUrl": "sc-creator-profile:youtube.com/@x", "permissionLevel": "siteFullUser",
             "platformProperty": {"platform": "youtube", "handle": "@x"}},
        ]})

    def post(self, url, json, timeout):
        self.bodies.append(json)
        ai = json.get("scope") == "generativeAi"
        dims = json.get("dimensions", [])
        if dims == ["date"]:
            keys = ["2026-05-17", "2026-05-18", "2026-05-19"]
        elif dims == ["page"]:
            keys = ["https://x.com/a", "https://x.com/b", "https://x.com/é"]
        else:
            keys = [None]
        rows = []
        for i, k in enumerate(keys):
            if ai and k == "2026-05-17":
                continue  # the API has no AI rows before 2026-05-18
            clicks = (10 if ai else 100) * (i + 1)
            row = {"clicks": clicks, "impressions": clicks * 10, "ctr": 0.1}
            if not ai:
                row["position"] = 4.2
            if k is not None:
                row["keys"] = [k]
            rows.append(row)
        return FakeResp(200, {"rows": rows})


@pytest.fixture
def scoped(monkeypatch):
    s = ScopedSession()
    monkeypatch.setattr(gsc_api, "get_session", lambda *a, **k: s)
    return s


@pytest.mark.parametrize("fmt", ["table", "csv", "json"])
def test_sites_end_to_end(scoped, capsys, fmt):
    assert gsc_api.main(["sites", "--format", fmt]) == 0
    out = capsys.readouterr().out
    assert "sc-creator-profile:youtube.com/@x" in out and "youtube" in out


@pytest.mark.parametrize("fmt", ["table", "csv", "json"])
def test_query_ai_end_to_end(scoped, capsys, fmt):
    assert gsc_api.main(["query", "sc-domain:x.com", "--ai", "--dims", "page", "--format", fmt]) == 0
    out = capsys.readouterr().out
    assert "https://x.com/b" in out and "position" not in out
    assert scoped.bodies[0]["scope"] == "generativeAi"


def test_ai_share_totals_end_to_end(scoped, capsys):
    assert gsc_api.main(["ai-share", "sc-domain:x.com", "--format", "json"]) == 0
    recs = json.loads(capsys.readouterr().out)
    assert len(recs) == 1 and recs[0]["ai_click_share"] == pytest.approx(0.1)
    assert [b.get("scope") for b in scoped.bodies] == [None, "generativeAi"]


def test_ai_share_by_date_leaves_pre_launch_days_blank(scoped, capsys):
    argv = ["ai-share", "sc-domain:x.com", "--dims", "date", "--start", "2026-05-17", "--end", "2026-05-19"]
    assert gsc_api.main(argv + ["--format", "json"]) == 0
    recs = {r["date"]: r for r in json.loads(capsys.readouterr().out)}
    assert recs["2026-05-17"]["ai_clicks"] is None and recs["2026-05-17"]["ai_click_share"] is None
    assert recs["2026-05-18"]["ai_click_share"] is not None
    assert list(recs) == ["2026-05-17", "2026-05-18", "2026-05-19"]


def test_ai_share_table_and_out_file(scoped, capsys, tmp_path):
    out_file = tmp_path / "share.csv"
    assert gsc_api.main(["ai-share", "sc-domain:x.com", "--dims", "page", "--format", "csv",
                         "--out", str(out_file)]) == 0
    raw = out_file.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "CSV needs a BOM so Excel on Windows reads it as UTF-8"
    text = raw.decode("utf-8-sig")
    assert text.splitlines()[0].startswith("page,all_clicks,ai_clicks,ai_click_share")
    assert "https://x.com/é" in text and "\r" not in text
    assert gsc_api.main(["ai-share", "sc-domain:x.com", "--dims", "page"]) == 0
    assert "ai_click_share" in capsys.readouterr().out


def test_unwritable_out_file_is_a_clean_error(scoped, capsys, tmp_path):
    assert gsc_api.main(["sites", "--out", str(tmp_path / "no-such-dir" / "x.csv")]) == 1
    assert "Could not write" in capsys.readouterr().err


def test_network_errors_are_clean(monkeypatch, capsys):
    class Down:
        def post(self, url, json, timeout):
            raise ConnectionError("Max retries exceeded")

    monkeypatch.setattr(gsc_api, "get_session", lambda *a, **k: Down())
    assert gsc_api.main(["query", "sc-domain:x.com"]) == 1
    assert "could not reach Google" in capsys.readouterr().err
