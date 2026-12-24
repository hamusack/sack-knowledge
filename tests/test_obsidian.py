import json
import os
import sqlite3
from contextlib import closing

import pytest

from sack_knowledge import obsidian
from sack_knowledge.__main__ import main
from sack_knowledge.articles import import_article
from sack_knowledge.embedding import awaiting_embeddings
from sack_knowledge.errors import LocalCommandError
from sack_knowledge.evaluation import build_word_index
from sack_knowledge.obsidian import sync_obsidian
from sack_knowledge.query import Query


@pytest.fixture
def vault_config(tmp_path):
    vault = tmp_path / "vault"
    for folder in ("selected/nested", "selected/.obsidian", "selected-other"):
        (vault / folder).mkdir(parents=True)
    return vault, {
        "obsidian": {"vault_root": str(vault), "folders": ["selected", "selected/nested"]},
        "storage": {"database": str(tmp_path / "test.sqlite3"), "query_log": str(tmp_path / "test.jsonl")},
        "limits": {"search": 2000, "get": 6000, "count": 2000},
    }


def test_manual_cli_filters_and_tracks_edits_and_removals(vault_config, tmp_path, monkeypatch, capsys):
    vault, config = vault_config
    config_file = tmp_path / "test.toml"
    config_file.write_text(f"""
        [storage]
        database = {json.dumps(config["storage"]["database"])}
        [obsidian]
        vault_root = {json.dumps(str(vault))}
        folders = ["selected", "selected/nested"]
    """, encoding="utf-8")
    note = vault / "selected/nested/sample.Markdown"
    note.write_text("# Synthetic\noriginalplum", encoding="utf-8")
    for path in ("root.md", "selected-other/sample.md", "selected/.hidden.md",
                 "selected/.obsidian/config.md", "selected/sample.txt"):
        (vault / path).write_text("blockedberry", encoding="utf-8")
    (vault / "selected/linked.md").symlink_to(vault / "root.md")
    (vault / "selected/linked-dir").symlink_to(vault / "selected-other", target_is_directory=True)
    os.mkfifo(vault / "selected/pipe.md")
    monkeypatch.setattr("sys.argv", ["sack_knowledge", "--config", str(config_file), "sync", "obsidian"])
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {"changed": 1, "unchanged": 0, "removed": 0, "withdrawn": 0}

    query = Query(config)
    hit, = query.search("originalplum", target="body", source="obsidian")["items"]
    assert hit["title"] == "sample"
    assert hit["original_ref"] == note.as_uri()
    assert query.search("blockedberry", target="body")["total"] == 0
    assert sync_obsidian(config)["unchanged"] == 1
    stamp = note.stat()
    note.write_text("# Synthetic\nreplacementpear", encoding="utf-8")
    os.utime(note, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert sync_obsidian(config)["changed"] == 1
    assert query.search("originalplum", target="body")["total"] == 0
    assert query.get([hit["id"]])["items"][0]["body"].endswith("replacementpear")
    assert query.search("replacementpear", target="body")["items"][0]["id"] == hit["id"]
    os.utime(note, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    assert sync_obsidian(config)["changed"] == 1
    assert sync_obsidian(config)["unchanged"] == 1
    note.unlink()
    assert sync_obsidian(config)["removed"] == 1
    assert query.get([hit["id"]])["items"] == []
    assert query.count("source")["items"] == []


def test_withdrawal_survives_scan_failure_and_empty_list(vault_config):
    vault, config = vault_config
    config["obsidian"]["folders"] = ["selected", "selected-other"]
    keep = vault / "selected/keep.md"
    keep.write_text("keepmango", encoding="utf-8")
    (vault / "selected-other/withdraw.md").write_text("withdrawpeach", encoding="utf-8")
    sync_obsidian(config)
    query = Query(config)
    kept, = query.search("keepmango", target="body")["items"]
    withdrawn, = query.search("withdrawpeach", target="body")["items"]
    keep.unlink()
    (vault / "selected/new.md").write_text("neworange", encoding="utf-8")
    (vault / "selected/z-bad.md").write_bytes(b"\xff")
    config["obsidian"]["folders"] = ["selected"]
    with pytest.raises(LocalCommandError, match="Could not complete"):
        sync_obsidian(config)
    assert query.get([kept["id"], withdrawn["id"]])["items"][0]["id"] == kept["id"]
    assert query.get([withdrawn["id"]])["items"] == []
    assert query.search("neworange", target="body")["total"] == 0
    assert query.search("withdrawpeach", target="body")["total"] == 0
    config["obsidian"]["folders"] = []
    config["obsidian"]["vault_root"] = str(vault / "missing")
    assert sync_obsidian(config)["withdrawn"] == 1
    assert query.get([kept["id"]])["items"] == []
    assert query.count("source")["items"] == []


@pytest.mark.parametrize("folder", ["", ".", "..", "selected/../selected-other", "/selected", ".obsidian"])
def test_rejects_invalid_scope(vault_config, folder):
    _, config = vault_config
    config["obsidian"]["folders"] = [folder]
    with pytest.raises(LocalCommandError, match="relative paths"):
        sync_obsidian(config)


def test_rejects_symlink_in_configured_path(vault_config):
    vault, config = vault_config
    (vault / "link").symlink_to(vault / "selected", target_is_directory=True)
    config["obsidian"]["folders"] = ["link/nested"]
    with pytest.raises(LocalCommandError, match="Could not complete"):
        sync_obsidian(config)
    assert Query(config).count("source")["items"] == []


def test_rejects_folder_replacement_during_scan(vault_config, tmp_path, monkeypatch):
    vault, config = vault_config
    config["obsidian"]["folders"] = ["selected-other"]
    folder = vault / "selected-other"
    (folder / "sample.md").write_text("syntheticorange", encoding="utf-8")
    original_notes = obsidian.notes

    def replace_folder(fd, path):
        folder.rename(tmp_path / "detached")
        folder.mkdir()
        return original_notes(fd, path)

    monkeypatch.setattr(obsidian, "notes", replace_folder)
    with pytest.raises(LocalCommandError, match="Could not complete"):
        sync_obsidian(config)
    assert Query(config).search("syntheticorange", target="body")["total"] == 0


def test_local_only_has_no_external_response_or_index_impact(vault_config, tmp_path):
    vault, config = vault_config
    article = tmp_path / "sample.md"
    article.write_text("sharedfruit", encoding="utf-8")
    import_article(config, article, "synthetic", "Sample", "2025-02-03")
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        for index, body in enumerate(("sharedfruit", "sharedfruit sharedfruit"), 1):
            record, = db.execute("""
                INSERT INTO records(source, account, source_id, kind, created_at, fetched_at, body,
                                    original_ref, channel_id, fingerprint)
                VALUES ('discord', 'synthetic', ?, 'message', '2025-02-03', '2025-02-03', ?, '', 'channel', ?)
                RETURNING id
            """, (str(index), body, str(index))).fetchone()
            chunk, = db.execute("""
                INSERT INTO chunks(first_record_id, starts_at, ends_at, body)
                VALUES (?, '2025-02-03', '2025-02-03', ?) RETURNING id
            """, (record, body)).fetchone()
            db.execute("INSERT INTO chunk_records VALUES (?, ?)", (chunk, record))
            db.execute("INSERT INTO chunk_fts(rowid, body) VALUES (?, ?)", (chunk, body))
        db.execute("INSERT INTO allow_list VALUES ('discord', 'synthetic', 1, 1)")
        rank_before = db.execute("SELECT rowid, rank FROM chunk_fts WHERE chunk_fts MATCH 'sharedfruit'").fetchall()

    external = Query(config, default_external=True)
    queries = [("sharedfruit", mode) for mode in ("fts", "hybrid", "vector")] + [("sh", "fts"), ("", "fts")]
    before = [external.search(term, mode=mode) for term, mode in queries]
    count_before = external.count("source")
    (vault / "selected/sample.md").write_text("sharedfruit localonlybanana", encoding="utf-8")
    sync_obsidian(config)
    query = Query(config)
    note, = query.search("localonlybanana", mode="fts")["items"]
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        record, account = db.execute("SELECT id, account FROM records WHERE source='obsidian'").fetchone()
        db.execute("INSERT INTO allow_list VALUES ('obsidian', ?, 1, 0)", (account,))
        assert db.execute("SELECT rowid, rank FROM chunk_fts WHERE chunk_fts MATCH 'sharedfruit'").fetchall() == rank_before
        assert awaiting_embeddings(db, None) == 2
    assert [external.search(term, mode=mode) for term, mode in queries] == before
    assert external.count("source") == count_before
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        db.execute("UPDATE allow_list SET external_ai=1 WHERE source='obsidian'")
    assert external.get([note["id"], f"r:{record}"]) == {"items": [], "has_more": False}
    assert query.search("localonlybanana", mode="fts", _include_articles=False)["total"] == 0
    assert query.search("localonlybanana", mode="vector", source="obsidian")["total"] == 0
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        build_word_index(db)
        assert db.execute("SELECT rowid FROM word_fts WHERE word_fts MATCH 'localonlybanana'").fetchall() == []
