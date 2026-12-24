from .errors import LocalCommandError


def google_account_binding(db, account):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='google_account_bindings'").fetchone():
        row = db.execute("SELECT email FROM google_account_bindings WHERE account=?", (account,)).fetchone()
        if row is not None:
            if not isinstance(row[0], str) or not row[0]:
                raise LocalCommandError("Invalid stored Google account binding")
            return row[0]
    return None


def require_google_reader_binding(reader, account, email):
    if email is not None:
        from .google_readers import GoogleReadOnlyReader

        if type(reader) is not GoogleReadOnlyReader:
            raise LocalCommandError("A bound Google account requires a GoogleReadOnlyReader")
        reader.require_account_binding(account, email)


def ensure_permission_revision(db):
    if not any(row[1] == "permission_revision" for row in db.execute("PRAGMA table_info(allow_list)")):
        db.execute("ALTER TABLE allow_list ADD COLUMN permission_revision INTEGER NOT NULL DEFAULT 0")


def profile(config, name, *, default_external=False):
    if name is None:
        return ("external" if default_external else "local"), default_external
    entries = config.get("profiles", {})
    entry = entries.get(name) if isinstance(entries, dict) else None
    if isinstance(entry, dict) and type(entry.get("external")) is bool:
        return name, entry["external"]
    return "external", True


def visible_record(alias="r", *, external=False):
    local_only = f"{alias}.source NOT IN ('article', 'calendar', 'gmail', 'obsidian', 'plaud') AND " if external else ""
    permission = "AND a.external_ai=1" if external else ""
    unrestricted = "" if external else f"{alias}.source NOT IN ('discord', 'calendar', 'gmail') OR "
    return f"""{local_only}{alias}.deleted=0 AND ({unrestricted}EXISTS (
        SELECT 1 FROM allow_list a
        WHERE a.source={alias}.source AND a.target={alias}.account AND a.local_storage=1 {permission}
    ))"""


def visible_chunk(alias="c", *, external=False):
    anchor = f"""EXISTS (
        SELECT 1 FROM records anchor
        WHERE anchor.id={alias}.first_record_id AND {visible_record("anchor", external=external)}
    )"""
    if not external:
        return anchor
    members = f"SELECT 1 FROM chunk_records member WHERE member.chunk_id={alias}.id"
    return f"""{anchor} AND EXISTS ({members}) AND NOT EXISTS (
        {members} AND NOT EXISTS (
            SELECT 1 FROM records candidate
            WHERE candidate.id=member.record_id AND {visible_record("candidate", external=True)}
        )
    )"""
