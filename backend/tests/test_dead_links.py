"""Links that fail are remembered per country, so reruns don't wait on them again. No network:
read_document() is replaced by a fake that fails or succeeds as each test needs."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import read_document as rd
from common.paths import Workspace

URL = "https://example.org/report"


def status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", URL)
    return httpx.HTTPStatusError(f"HTTP {code}", request=request, response=httpx.Response(code, request=request))


@pytest.fixture
def fetch(monkeypatch, data_dir):
    """fetch["error"] is raised by the next read (None: the read succeeds); fetch["calls"] counts reads."""
    state = {"error": None, "calls": 0}

    def read(url, local_file=None):
        state["calls"] += 1
        if state["error"] is not None:
            raise state["error"]
        return {"source": url, "kind": "webpage", "title": "t", "pages": [{"page": None, "text": "some text"}]}

    monkeypatch.setattr(rd, "read_document", read)
    rd._dead_links.clear()
    yield state
    rd._dead_links.clear()


def age_entry(ws: Workspace, hours: float) -> None:
    """Pretend the remembered failure happened `hours` ago."""
    path = rd._dead_file(ws)
    entries = json.loads(path.read_text())
    entries[URL]["last"] = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    path.write_text(json.dumps(entries))
    rd._dead_links.clear()


def test_missing_page_is_skipped_on_later_runs_without_a_request(fetch):
    ws = Workspace.for_country("Cambodia")
    fetch["error"] = status_error(404)
    with pytest.raises(httpx.HTTPStatusError):
        rd.load_document(ws, URL)
    age_entry(ws, 48)  # a later run
    with pytest.raises(rd.DeadLink):
        rd.load_document(ws, URL)
    assert fetch["calls"] == 1


def test_refusing_site_is_reported_as_blocked(fetch):
    ws = Workspace.for_country("Cambodia")
    fetch["error"] = status_error(403)
    with pytest.raises(httpx.HTTPStatusError):
        rd.load_document(ws, URL)
    with pytest.raises(rd.BlockedBySite):
        rd.load_document(ws, URL)
    assert fetch["calls"] == 1


def test_timeout_is_skipped_for_the_run_then_tried_once_more(fetch):
    ws = Workspace.for_country("Cambodia")
    fetch["error"] = httpx.ReadTimeout("slow")
    with pytest.raises(httpx.ReadTimeout):
        rd.load_document(ws, URL)
    with pytest.raises(rd.DeadLink):  # same run: not waited on again
        rd.load_document(ws, URL)
    age_entry(ws, 48)  # next run: one more try
    with pytest.raises(httpx.ReadTimeout):
        rd.load_document(ws, URL)
    age_entry(ws, 48)  # failed twice on different runs: skipped from now on
    with pytest.raises(rd.DeadLink):
        rd.load_document(ws, URL)
    assert fetch["calls"] == 2


def test_link_that_opens_again_is_forgotten_and_old_failures_expire(fetch):
    ws = Workspace.for_country("Cambodia")
    fetch["error"] = status_error(404)
    with pytest.raises(httpx.HTTPStatusError):
        rd.load_document(ws, URL)
    age_entry(ws, (rd.DEAD_LINK_DAYS + 1) * 24)  # too old to trust: tried again
    fetch["error"] = None
    assert rd.load_document(ws, URL)["pages"]
    assert URL not in json.loads(rd._dead_file(ws).read_text())


def test_refresh_ignores_remembered_failures(fetch):
    ws = Workspace.for_country("Cambodia")
    fetch["error"] = status_error(404)
    with pytest.raises(httpx.HTTPStatusError):
        rd.load_document(ws, URL)
    fetch["error"] = None
    assert rd.load_document(ws, URL, use_cache=False)["pages"]
