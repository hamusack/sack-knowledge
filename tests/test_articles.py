import json
import sqlite3
from contextlib import closing

import pytest

from sack_knowledge.__main__ import main
from sack_knowledge.query import Query


def test_article_cli_lifecycle(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    config_file = tmp_path / "test.toml"
    config_file.write_text("""
        [storage]
        database = "test.sqlite3"
        query_log = "test.jsonl"
        [limits]
        search = 2000
        get = 6000
        count = 2000
    """, encoding="utf-8")
    config = {
        "storage": {"database": "test.sqlite3", "query_log": "test.jsonl"},
        "embedding": {"cache": "unused-models"},
        "limits": {"search": 2000, "get": 6000, "count": 2000},
    }

    def cli(*args):
        monkeypatch.setattr("sys.argv", ["sack_knowledge", "--config", str(config_file), *args])
        assert main() == 0
        return json.loads(capsys.readouterr().out)

    article = tmp_path / "example.md"
    old_term = "obsoleteindigowaterfall"
    new_term = "replacementcoppermeadow"
    article.write_text(f"# 試作記事\n旧版本文 {old_term}", encoding="utf-8")
    command = ("import-article", str(article), "--id", "sample", "--title", "Synthetic title", "--date", "2025-02-03")
    imported = cli(*command)
    identifier = imported["id"]
    assert imported["status"] == "imported"
    assert cli(*command) == {"id": identifier, "status": "unchanged"}
    with closing(sqlite3.connect("test.sqlite3")) as db, db:
        db.execute("DROP TABLE article_fts")
    assert cli(*command) == {"id": identifier, "status": "unchanged"}
    hit, = cli("search", "--target", "body", "--source", "article", "旧版本文")["items"]
    assert (hit["id"], hit["title"], hit["datetime"], hit["original_ref"]) == (
        identifier, "Synthetic title", "2025-02-03T00:00:00.000000+00:00", article.as_uri(),
    )
    assert cli("count", "source")["items"] == [{"key": "article", "label": "article", "count": 1}]
    with closing(sqlite3.connect("test.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM article_fts WHERE article_fts MATCH ?", (old_term,)).fetchone() == (1,)
    local = Query(config)

    article.write_text(f"# 試作記事\n新版本文 {new_term}", encoding="utf-8")
    assert cli(*command) == {"id": identifier, "status": "updated"}
    assert local.search(old_term, mode="fts")["total"] == 0
    assert local.search(new_term, mode="fts")["items"][0]["id"] == identifier
    with closing(sqlite3.connect("test.sqlite3")) as db:
        postings = "SELECT 'c:' || rowid FROM article_fts WHERE article_fts MATCH ?"
        assert db.execute(postings, (old_term,)).fetchall() == []
        assert db.execute(postings, (new_term,)).fetchall() == [(identifier,)]
    assert local.search("新版本文", target="body", start="2025-02-03")["total"] == 1
    assert local.search("新版本文", target="body", end="2025-02-03")["total"] == 0
    assert local.search("旧版本文", target="body")["total"] == 0
    assert local.search("新版本文", target="body")["items"][0]["id"] == identifier
    assert local.get([identifier])["items"][0]["body"] == f"# 試作記事\n新版本文 {new_term}"

    # Even an accidentally permissive allow-list entry cannot expose articles.
    with closing(sqlite3.connect("test.sqlite3")) as db, db:
        db.execute("INSERT INTO allow_list VALUES ('article', 'local', 1, 1)")
        record, = db.execute("SELECT id FROM records").fetchone()
    external = Query(config, default_external=True)
    for phase in ("imported", "refreshed"):
        if phase == "refreshed":
            result = cli("refresh")
            assert result["status"] == "success" and result["embedded"] == 0
        for mode in ("fts", "vector", "hybrid"):
            assert external.search("新版本文", mode=mode)["total"] == 0
        assert external.get([identifier, f"r:{record}"])["items"] == []
        assert external.count("source")["items"] == []
    assert cli("search", "--profile", "unknown", "--target", "body", "新版本文")["total"] == 0


@pytest.mark.parametrize(("name", "data", "date"), [
    ("example.md", b"\xff", "2025-02-03"),
    ("example.md", b"example", "2025-02-30"),
    ("example.txt", b"example", "2025-02-03"),
])
def test_invalid_article_does_not_create_database(tmp_path, monkeypatch, capsys, name, data, date):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "test.toml"
    config.write_text('[storage]\ndatabase = "test.sqlite3"\n', encoding="utf-8")
    article = tmp_path / name
    article.write_bytes(data)
    monkeypatch.setattr("sys.argv", [
        "sack_knowledge", "--config", str(config), "import-article",
        str(article), "--id", "sample", "--title", "Sample", "--date", date,
    ])
    assert main() == 1
    assert "import-article failed:" in capsys.readouterr().err
    assert not (tmp_path / "test.sqlite3").exists()
