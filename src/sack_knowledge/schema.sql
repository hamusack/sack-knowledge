CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, activity TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, starts_at TEXT NOT NULL, ends_at TEXT, title TEXT
);
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL, account TEXT NOT NULL, source_id TEXT NOT NULL,
    kind TEXT NOT NULL, created_at TEXT NOT NULL, fetched_at TEXT NOT NULL,
    edited_at TEXT, title TEXT, body TEXT NOT NULL, activity TEXT,
    deleted INTEGER NOT NULL DEFAULT 0, original_ref TEXT NOT NULL,
    channel_id TEXT NOT NULL, fingerprint TEXT NOT NULL, reply_source_id TEXT,
    project_id INTEGER REFERENCES projects(id), event_id INTEGER REFERENCES events(id),
    UNIQUE(source, account, source_id)
);
CREATE INDEX IF NOT EXISTS record_channel ON records(source, account, channel_id, deleted, created_at, id);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_record_id INTEGER NOT NULL UNIQUE REFERENCES records(id),
    starts_at TEXT NOT NULL, ends_at TEXT NOT NULL, body TEXT NOT NULL,
    embedding BLOB, embedding_model TEXT, embedding_dimension INTEGER, embedding_key TEXT
);
CREATE TABLE IF NOT EXISTS chunk_records (
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    record_id INTEGER NOT NULL REFERENCES records(id),
    PRIMARY KEY(chunk_id, record_id)
);
CREATE INDEX IF NOT EXISTS chunk_membership ON chunk_records(record_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(body, tokenize='trigram');
CREATE TABLE IF NOT EXISTS persons (
    id INTEGER PRIMARY KEY, display_name TEXT NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS person_aliases (
    source TEXT NOT NULL, source_id TEXT NOT NULL, person_id INTEGER NOT NULL REFERENCES persons(id),
    PRIMARY KEY(source, source_id)
);
CREATE TABLE IF NOT EXISTS project_assignment_rules (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL,
    project_id INTEGER NOT NULL REFERENCES projects(id)
);
CREATE TABLE IF NOT EXISTS record_person_links (
    record_id INTEGER NOT NULL REFERENCES records(id), person_id INTEGER NOT NULL REFERENCES persons(id),
    role TEXT NOT NULL, PRIMARY KEY(record_id, person_id, role)
);
CREATE TABLE IF NOT EXISTS record_sender_names (
    record_id INTEGER PRIMARY KEY REFERENCES records(id),
    display_name TEXT
);
CREATE TABLE IF NOT EXISTS record_relations (
    record_id INTEGER NOT NULL REFERENCES records(id), related_record_id INTEGER NOT NULL REFERENCES records(id),
    kind TEXT NOT NULL, PRIMARY KEY(record_id, related_record_id, kind)
);
CREATE TABLE IF NOT EXISTS ai_extracted_items (
    id INTEGER PRIMARY KEY, target_kind TEXT NOT NULL, target_id INTEGER NOT NULL,
    body TEXT NOT NULL, evidence_ids TEXT NOT NULL, model TEXT NOT NULL,
    generated_at TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('valid','invalid','pending'))
);
CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY, corrected_at TEXT NOT NULL, target TEXT NOT NULL, rule TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT NOT NULL, account TEXT NOT NULL, token TEXT,
    last_success TEXT, last_error TEXT, PRIMARY KEY(source, account)
);
CREATE TABLE IF NOT EXISTS held_deletions (
    record_id INTEGER PRIMARY KEY REFERENCES records(id)
);
CREATE TABLE IF NOT EXISTS allow_list (
    source TEXT NOT NULL, target TEXT NOT NULL, local_storage INTEGER NOT NULL,
    external_ai INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(source, target)
);

CREATE TABLE IF NOT EXISTS summary_inputs (
    item_id INTEGER NOT NULL REFERENCES ai_extracted_items(id) ON DELETE CASCADE,
    record_id INTEGER NOT NULL,
    PRIMARY KEY(item_id, record_id)
);
CREATE INDEX IF NOT EXISTS summary_input_record ON summary_inputs(record_id);
CREATE INDEX IF NOT EXISTS ai_extracted_target ON ai_extracted_items(target_kind, target_id);

CREATE TRIGGER IF NOT EXISTS summary_record_changed AFTER UPDATE OF
    id, source, account, source_id, kind, created_at, edited_at, title, body, activity,
    deleted, original_ref, channel_id, fingerprint, reply_source_id, project_id, event_id ON records
WHEN (OLD.id, OLD.source, OLD.account, OLD.source_id, OLD.kind, OLD.created_at, OLD.edited_at,
      OLD.title, OLD.body, OLD.activity, OLD.deleted, OLD.original_ref, OLD.channel_id, OLD.fingerprint,
      OLD.reply_source_id, OLD.project_id, OLD.event_id) IS NOT
     (NEW.id, NEW.source, NEW.account, NEW.source_id, NEW.kind, NEW.created_at, NEW.edited_at,
      NEW.title, NEW.body, NEW.activity, NEW.deleted, NEW.original_ref, NEW.channel_id, NEW.fingerprint,
      NEW.reply_source_id, NEW.project_id, NEW.event_id)
BEGIN
    UPDATE ai_extracted_items SET state='invalid'
    WHERE id IN (SELECT item_id FROM summary_inputs WHERE record_id=OLD.id) AND state<>'invalid';
END;

CREATE TRIGGER IF NOT EXISTS summary_record_removed AFTER DELETE ON records
BEGIN
    UPDATE ai_extracted_items SET state='invalid'
    WHERE id IN (SELECT item_id FROM summary_inputs WHERE record_id=OLD.id) AND state<>'invalid';
END;

CREATE TRIGGER IF NOT EXISTS summary_record_replaced AFTER INSERT ON records
BEGIN
    UPDATE ai_extracted_items SET state='invalid'
    WHERE id IN (SELECT item_id FROM summary_inputs WHERE record_id=NEW.id) AND state<>'invalid';
END;

CREATE TRIGGER IF NOT EXISTS summary_person_unlinked AFTER DELETE ON record_person_links
WHEN NOT EXISTS (
    SELECT 1 FROM record_person_links WHERE record_id=OLD.record_id AND person_id=OLD.person_id
)
BEGIN
    UPDATE ai_extracted_items SET state='invalid'
    WHERE target_kind='person' AND target_id=OLD.person_id AND state<>'invalid'
      AND id IN (SELECT item_id FROM summary_inputs WHERE record_id=OLD.record_id);
END;

CREATE TRIGGER IF NOT EXISTS summary_person_reassigned AFTER UPDATE OF record_id, person_id ON record_person_links
WHEN NOT EXISTS (
    SELECT 1 FROM record_person_links WHERE record_id=OLD.record_id AND person_id=OLD.person_id
)
BEGIN
    UPDATE ai_extracted_items SET state='invalid'
    WHERE target_kind='person' AND target_id=OLD.person_id AND state<>'invalid'
      AND id IN (SELECT item_id FROM summary_inputs WHERE record_id=OLD.record_id);
END;

CREATE TRIGGER IF NOT EXISTS summary_permission_changed AFTER UPDATE OF source, target, local_storage ON allow_list
WHEN OLD.local_storage=1 AND (NEW.source, NEW.target, NEW.local_storage) IS NOT (OLD.source, OLD.target, 1)
    AND OLD.source IN ('discord', 'gmail', 'calendar')
BEGIN
    UPDATE ai_extracted_items SET state='invalid' WHERE state<>'invalid' AND id IN (
        SELECT i.item_id FROM summary_inputs i JOIN records r ON r.id=i.record_id
        WHERE r.source=OLD.source AND r.account=OLD.target
    );
END;

CREATE TRIGGER IF NOT EXISTS summary_permission_removed AFTER DELETE ON allow_list
WHEN OLD.local_storage=1 AND OLD.source IN ('discord', 'gmail', 'calendar')
BEGIN
    UPDATE ai_extracted_items SET state='invalid' WHERE state<>'invalid' AND id IN (
        SELECT i.item_id FROM summary_inputs i JOIN records r ON r.id=i.record_id
        WHERE r.source=OLD.source AND r.account=OLD.target
    );
END;

CREATE TRIGGER IF NOT EXISTS summary_permission_inserted AFTER INSERT ON allow_list
WHEN NEW.local_storage<>1 AND NEW.source IN ('discord', 'gmail', 'calendar')
BEGIN
    UPDATE ai_extracted_items SET state='invalid' WHERE state<>'invalid' AND id IN (
        SELECT i.item_id FROM summary_inputs i JOIN records r ON r.id=i.record_id
        WHERE r.source=NEW.source AND r.account=NEW.target
    );
END;
