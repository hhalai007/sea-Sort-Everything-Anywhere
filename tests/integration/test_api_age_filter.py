"""C1: age/date filter over the API (validation, resolution, echo, pre-scan histogram, flow)."""
from __future__ import annotations

import hashlib
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import agefilter, config
from filesorter.api.app import create_app
from filesorter.db import repo
from filesorter.db.connection import connect

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "c1-token"
DAY = 86_400


def snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


class Api:
    def __init__(self, c: TestClient) -> None:
        self.c = c
        self._h: dict[str, str] | None = None

    def hdr(self) -> dict[str, str]:
        if self._h is None:
            tok = self.c.get("/api/csrf").json()["token"]
            self._h = {"X-CSRF-Token": tok, "Origin": BASE}
        return self._h

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, json=None):
        return self.c.post(url, json=json, headers=self.hdr())

    def wait(self, job_id: str, timeout: float = 30.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            j = self.get(f"/api/jobs/{job_id}").json()
            if j["status"] in ("completed", "failed", "cancelled"):
                return j
            time.sleep(0.02)
        raise AssertionError("job timeout")


@pytest.fixture
def api(tmp_path):
    app = create_app(config.Settings(), tmp_path / "db" / "t.db", port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        yield Api(c)


@pytest.fixture
def root(tree):
    now = time.time()
    r, _ = tree({
        "old1.pdf": {"content": "old-one", "mtime": now - 400 * DAY},
        "old2.pdf": {"content": "old-two", "mtime": now - 200 * DAY},
        "mid.pdf": {"content": "mid", "mtime": now - 60 * DAY},
        "new.pdf": {"content": "new", "mtime": now - 2 * DAY},
        "old.jpg": {"content": "jpg", "mtime": now - 400 * DAY},
    })
    return r


def post_scan(api: Api, root: Path, age_filter=None, **extra):
    body: dict = {"root": str(root), "ext_filter": {"mode": "all"}}
    if age_filter is not None:
        body["age_filter"] = age_filter
    body.update(extra)
    return api.post("/api/scans", body)


def on(**kw) -> dict:
    base = {"mode": "on", "time_field": "modified", "older_than": None, "newer_than": None,
            "date_from": None, "date_to": None}
    return base | kw


def finish(api: Api, r) -> int:
    assert r.status_code == 200, r.text
    assert api.wait(r.json()["job_id"])["status"] == "completed"
    return r.json()["scan_id"]


# ----------------------------------------------------------------------------- 422 matrix

BAD = {
    "from_after_to": on(date_from="2025-06-02", date_to="2025-06-01"),
    "feb30": on(date_from="2025-02-30"),
    "short_date": on(date_from="25-1-1"),
    "unpadded_date": on(date_from="2025-1-1"),
    "date_before_1980": on(date_from="1979-12-31"),
    "date_after_2099": on(date_to="2100-01-01"),
    "zero": on(older_than={"value": 0, "unit": "days"}),
    "negative": on(older_than={"value": -1, "unit": "days"}),
    "float": on(older_than={"value": 1.5, "unit": "days"}),
    "bool": on(older_than={"value": True, "unit": "days"}),
    "string_value": on(older_than={"value": "30", "unit": "days"}),
    "too_many_days": on(older_than={"value": 18251, "unit": "days"}),
    "too_many_weeks": on(older_than={"value": 2601, "unit": "weeks"}),
    "too_many_months": on(older_than={"value": 601, "unit": "months"}),
    "too_many_years": on(older_than={"value": 51, "unit": "years"}),
    "unknown_unit": on(older_than={"value": 3, "unit": "fortnights"}),
    "unknown_field": on(older_than={"value": 3, "unit": "days"}, time_field="accessed"),
    "on_without_condition": on(),
    "off_with_condition": {"mode": "off", "older_than": {"value": 3, "unit": "days"}},
    "unknown_key": on(older_than={"value": 3, "unit": "days"}, bogus=1),
    "unknown_amount_key": on(older_than={"value": 3, "unit": "days", "x": 1}),
    "empty_band": on(older_than={"value": 2, "unit": "years"},
                     newer_than={"value": 1, "unit": "years"}),
    "future_from": on(date_from="2099-01-01"),
    "bad_mode": {"mode": "maybe"},
    "not_an_object": "on",
    "datetime_not_date": on(date_from="2025-01-01T00:00:00"),
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_nonsense_is_422_on_scan_and_prescan(api, root, name):
    r = post_scan(api, root, BAD[name])
    assert r.status_code == 422, (name, r.text)
    p = api.post("/api/scans/prescan", {"root": str(root), "age_filter": BAD[name]})
    assert p.status_code == 422, (name, p.text)
    assert api.get("/api/scans").json() == []  # nothing was created


def test_created_unsupported_is_422(api, root, monkeypatch):
    monkeypatch.setattr(agefilter, "created_time_supported", lambda: False)
    r = post_scan(api, root, on(time_field="created", older_than={"value": 30, "unit": "days"}))
    assert r.status_code == 422 and "creation time" in r.text
    assert api.get("/api/scans").json() == []


# ----------------------------------------------------------------------------- storage/echo


def test_omitted_age_filter_stores_off(api, root):
    sid = finish(api, post_scan(api, root))
    d = api.get(f"/api/scans/{sid}").json()
    af = d["age_filter"]
    assert af["mode"] == "off" and af["lo_ns"] is None and af["hi_ns"] is None
    assert af["reference_ns"] is None and af["lo"] is None
    assert af["summary"] == "No age or date restriction."
    assert d["age_filtered_count"] == 0 and d["file_count"] == 5
    c = connect(api.c.app.state.db_path)
    try:
        assert repo.get_scan_age_filter(c, sid).mode.value == "off"
    finally:
        c.close()


def test_explicit_off_equals_omitted(api, root):
    sid = finish(api, post_scan(api, root, {"mode": "off"}))
    assert api.get(f"/api/scans/{sid}").json()["age_filter"]["mode"] == "off"


def test_on_stores_resolved_window_and_echoes_strings(api, root):
    before = time.time_ns()
    r = post_scan(api, root, on(older_than={"value": 90, "unit": "days"}))
    after = time.time_ns()
    sid = finish(api, r)
    created = r.json()["age_filter"]
    d = api.get(f"/api/scans/{sid}").json()
    af = d["age_filter"]
    assert af["mode"] == "on" and af["time_field"] == "modified"
    for k in ("lo_ns", "hi_ns", "reference_ns"):
        assert af[k] is None or isinstance(af[k], str)
    assert af["lo_ns"] is None and af["lo"] is None
    ref, hi = int(af["reference_ns"]), int(af["hi_ns"])
    assert before <= ref <= after
    assert hi == ref - 90 * DAY * 10**9  # strings parse back exactly
    assert af["reference"].endswith("Z") and af["hi"].endswith("Z")
    assert af["spec"]["older_than"] == {"value": 90, "unit": "days"}
    assert "last modified before" in af["summary"] and "left untouched" in af["summary"]
    assert created["hi_ns"] == af["hi_ns"] and created["summary"] == af["summary"]
    # the DB row (trusted source) holds the exact same numbers
    c = connect(api.c.app.state.db_path)
    try:
        flt = repo.get_scan_age_filter(c, sid)
    finally:
        c.close()
    assert (flt.mode.value, flt.lo_ns, flt.hi_ns, flt.reference_ns) == ("on", None, hi, ref)
    # list endpoint carries it too
    lst = api.get("/api/scans").json()
    assert lst[0]["age_filter"]["hi_ns"] == af["hi_ns"] and "age_filtered_count" in lst[0]


def test_no_raw_ns_numbers_in_json(api, root):
    sid = finish(api, post_scan(api, root, on(newer_than={"value": 5, "unit": "years"})))
    af = api.get(f"/api/scans/{sid}").json()["age_filter"]
    for k in ("lo", "hi", "reference", "lo_ns", "hi_ns", "reference_ns"):
        assert not isinstance(af[k], (int, float)), k


def test_local_date_range_resolves_to_local_midnights(api, root):
    sid = finish(api, post_scan(api, root, on(date_from="2020-03-01", date_to="2020-03-31")))
    af = api.get(f"/api/scans/{sid}").json()["age_filter"]
    lo = datetime.fromtimestamp(int(af["lo_ns"]) // 10**9)
    hi = datetime.fromtimestamp(int(af["hi_ns"]) // 10**9)
    assert lo == datetime(2020, 3, 1)  # local midnight, inclusive
    assert hi == datetime(2020, 4, 1)  # day after date_to, exclusive
    assert int(af["lo_ns"]) % 10**9 == 0


def test_timezone_hint_only_on_mismatch(api, root):
    off = int(datetime.now().astimezone().utcoffset().total_seconds() // 60)
    spec = on(older_than={"value": 30, "unit": "days"})
    other = off + 60 if off + 60 <= 840 else off - 60
    r = post_scan(api, root, spec | {"client_utc_offset_min": other})
    assert r.status_code == 200
    assert "time zone" in r.json()["age_filter"]["tz_hint"]
    finish(api, r)
    r2 = post_scan(api, root, spec | {"client_utc_offset_min": off})
    assert "tz_hint" not in r2.json()["age_filter"]
    finish(api, r2)
    assert post_scan(api, root, spec | {"client_utc_offset_min": 9999}).status_code == 422


# ----------------------------------------------------------------------------- immutability


def test_no_endpoint_changes_the_filter(api, root):
    sid = finish(api, post_scan(api, root, on(older_than={"value": 90, "unit": "days"})))
    before = api.get(f"/api/scans/{sid}").json()["age_filter"]
    for method, url in (("put", f"/api/scans/{sid}"), ("patch", f"/api/scans/{sid}"),
                        ("delete", f"/api/scans/{sid}")):
        r = api.c.request(method.upper(), url, json={"age_filter": {"mode": "off"}},
                          headers=api.hdr())
        assert r.status_code in (404, 405), (method, r.status_code)
    # replanning does not touch it either
    r = api.post(f"/api/scans/{sid}/plan", {"provider": "rules"})
    assert api.wait(r.json()["job_id"])["status"] == "completed"
    assert api.get(f"/api/scans/{sid}").json()["age_filter"] == before


# ----------------------------------------------------------------------------- flow


def test_prescan_histogram_matches_fixture_ages(api, root):
    snap = snapshot(root)
    r = api.post("/api/scans/prescan", {"root": str(root)})
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed"
    h = j["result"]["age_histogram"]
    assert h["buckets"] == list(agefilter.BUCKETS)
    assert isinstance(h["created_supported"], bool) and h["reference"].endswith("Z")
    by = {e["ext"]: e for e in h["by_ext"]}
    # buckets: unknown, lt_30d, d30_90d, d90d_6m, m6_1y, y1_2y, gt_2y
    assert by[".pdf"]["modified"] == [0, 1, 1, 0, 1, 1, 0]  # 2d, 60d, ~200d(6m-1y), 400d(1y-2y)
    assert by[".jpg"]["modified"] == [0, 0, 0, 0, 0, 1, 0]
    assert all(len(e["modified"]) == 7 and len(e["created"]) == 7 for e in h["by_ext"])
    assert j["result"]["age_filter"]["mode"] == "off"
    assert snapshot(root) == snap
    assert api.get("/api/scans").json() == []


def test_prescan_echoes_resolved_filter_without_restricting_census(api, root):
    r = api.post("/api/scans/prescan", {
        "root": str(root), "age_filter": on(older_than={"value": 90, "unit": "days"})})
    j = api.wait(r.json()["job_id"])
    assert j["result"]["total_files"] == 5  # census is unrestricted
    assert j["result"]["age_filter"]["mode"] == "on"
    assert j["result"]["age_filter"]["hi_ns"] is not None


def test_full_flow_older_than_90_days_lists_only_old_files(api, root):
    snap = snapshot(root)
    pre = api.wait(api.post("/api/scans/prescan", {"root": str(root)}).json()["job_id"])
    assert pre["status"] == "completed"
    sid = finish(api, post_scan(api, root, on(older_than={"value": 90, "unit": "days"})))
    d = api.get(f"/api/scans/{sid}").json()
    assert d["file_count"] == 3  # old1, old2, old.jpg
    assert d["age_filtered_count"] == 2  # mid, new
    r = api.post(f"/api/scans/{sid}/plan", {"provider": "rules"})
    assert api.wait(r.json()["job_id"])["status"] == "completed"
    items = api.get(f"/api/proposals?scan_id={sid}").json()["items"]
    assert {p["file_name"] for p in items} == {"old1.pdf", "old2.pdf", "old.jpg"}
    for p in items:
        assert p["file_created"] is None or p["file_created"].endswith("Z")
        assert p["file_modified"].endswith("Z")
        assert "file_mtime_ns" not in p and "file_btime_ns" not in p
    assert snapshot(root) == snap  # dry run


def test_age_counted_separately_from_extension_filter(api, root):
    r = api.post("/api/scans", {
        "root": str(root), "ext_filter": {"mode": "allow", "extensions": [".pdf"]},
        "age_filter": on(older_than={"value": 90, "unit": "days"})})
    sid = finish(api, r)
    d = api.get(f"/api/scans/{sid}").json()
    assert d["file_count"] == 2
    assert d["filtered_count"] == 1  # old.jpg: extension
    assert d["age_filtered_count"] == 2  # mid.pdf, new.pdf


def test_newer_than_and_range_band(api, root):
    sid = finish(api, post_scan(api, root, on(older_than={"value": 90, "unit": "days"},
                                              newer_than={"value": 300, "unit": "days"})))
    d = api.get(f"/api/scans/{sid}").json()
    assert d["file_count"] == 1  # only old2 (200 d)
    assert d["age_filtered_count"] == 4


def test_csrf_and_session_still_required(api, root, tmp_path):
    body = {"root": str(root), "ext_filter": {"mode": "all"},
            "age_filter": on(older_than={"value": 30, "unit": "days"})}
    app = create_app(config.Settings(), tmp_path / "db2" / "t.db", port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as anon:
        assert anon.post("/api/scans", json=body).status_code == 401
    with TestClient(app, base_url=BASE) as c:
        c.get(f"/?t={TOKEN}", follow_redirects=False)
        assert c.post("/api/scans", json=body).status_code == 403  # no CSRF
        tok = c.get("/api/csrf").json()["token"]
        r = c.post("/api/scans", json=body,
                   headers={"X-CSRF-Token": tok, "Origin": "http://evil.example"})
        assert r.status_code == 403
