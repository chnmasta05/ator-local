import json
import threading
import urllib.error
import urllib.request

import pytest

from ator_local import db
from ator_local.config import Settings
from ator_local.extract import extract
from ator_local.server import build_match, make_server

from conftest import zlib_record


@pytest.fixture
def server(tmp_path, site):
    settings = Settings(data_dir=tmp_path / "data", site_dir=site, port=0, rate_limit_per_min=5)
    conn = db.connect(settings.db_path)
    recs = [extract(zlib_record(i, f"Ocean Theory {i}"), "zlib3_records", "k")[0] for i in range(30)]
    db.write_batch(conn, recs, [])
    settings.status_path.write_text(json.dumps({"state": "idle", "records": 30}))
    httpd = make_server(settings, host="127.0.0.1")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def get(url):
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_search_page_loads_overlay(server):
    code, html = get(server + "/search/")
    assert code == 200 and '<script src="/ator-local.js"></script>\n</body>' in html
    code, js = get(server + "/ator-local.js")
    assert code == 200 and "API_BASE = window.location.origin" in js
    assert get(server + "/")[1] == "<html>dashboard</html>"
    assert get(server + "/healthz") == (200, "ok\n")


def test_search_api_and_paging(server):
    code, body = get(server + "/api/search?q=ocean&limit=10&offset=0")
    data = json.loads(body)
    assert code == 200 and len(data["results"]) == 10 and data["has_more"] and data["ranked"]
    assert data["results"][0]["isbn"] == "9788418858505"
    assert json.loads(get(server + "/api/search?q=ocean&limit=10&offset=25")[1])["has_more"] is False


def test_bad_queries_and_rate_limit(server):
    assert get(server + "/api/search?q=%22%3A*%28%29")[0] == 400
    assert get(server + "/api/search?q=ocean&limit=abc")[0] == 400
    codes = [get(server + "/api/search?q=theory")[0] for _ in range(4)]
    assert codes[-1] == 429


def test_status(server):
    s = json.loads(get(server + "/api/status")[1])
    assert s["search_ready"] and s["db_bytes"] > 0


def test_build_match():
    assert build_match("Dune  frank-herbert") == '"Dune" "frank" "herbert"'
    assert build_match("0-306-40615-2") == '"9780306406157"'
    assert build_match("三体 2") == '"三 体" "2"'
    with pytest.raises(ValueError):
        build_match("  ** ")
