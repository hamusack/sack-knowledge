import argparse
import sys
from pathlib import Path

from .config import load_config
from .errors import LocalCommandError
from .query import Query, encode
from .sync import sync


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="local/config.toml")
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--target", choices=("summary", "body"))
    search.add_argument("--position", type=int, default=0)
    search.add_argument("--mode", choices=("fts", "vector", "hybrid"))
    get = commands.add_parser("get")
    get.add_argument("ids", nargs="+")
    get.add_argument("--neighbors", type=int, default=0)
    count = commands.add_parser("count")
    count.add_argument("group_by", choices=("month", "person", "project", "source"))
    for command in (search, count):
        for field in ("start", "end", "person", "project", "source"):
            command.add_argument(f"--{field}")
    mcp = commands.add_parser("mcp")
    for command in (search, get, count, mcp):
        command.add_argument("--profile")
    commands.add_parser("embed")
    commands.add_parser("refresh")
    commands.add_parser("calendar-permissions", help="Apply the Calendar allow-list offline")
    commands.add_parser("gmail-permissions", help="Apply the Gmail allow-list offline")
    enroll = commands.add_parser("google-enroll", help="Authorize one configured Google account")
    enroll.add_argument("account", help="Stable Google account alias")
    enroll.add_argument("--renew", action="store_true", help="Replace the grant for the same account")
    backup_command = commands.add_parser("backup")
    backup_mode = backup_command.add_mutually_exclusive_group()
    backup_mode.add_argument("--init", action="store_const", const="init", dest="mode")
    backup_mode.add_argument("--verify", action="store_const", const="verify", dest="mode")
    commands.add_parser("eval").add_argument("questions", nargs="?", default="local/questions.jsonl")
    sync_command = commands.add_parser("sync")
    sync_command.add_argument("source", choices=("discord", "gmail", "calendar", "obsidian", "plaud"))
    sync_command.add_argument("--account", help="Required Google account alias")
    sync_command.add_argument("--calendar", help="Required concrete Calendar ID for Calendar sync")
    sync_command.add_argument("--confirm-deletions", action="store_true")
    article = commands.add_parser(
        "import-article",
        help="Import one UTF-8 Markdown article for local search",
        description="Import one article, then use search --target body --source article to find it locally.",
    )
    article.add_argument("file", type=Path, help="Path to one Markdown file")
    article.add_argument("--id", dest="article_id", required=True, help="Stable article ID to reuse when updating")
    article.add_argument("--title", required=True, help="Article title")
    article.add_argument("--date", required=True, help="Article date in YYYY-MM-DD format")
    options = vars(parser.parse_args())
    command = options.pop("command")
    if command == "sync":
        source = options["source"]
        if source in ("discord", "obsidian", "plaud"):
            if options["account"] is not None or options["calendar"] is not None:
                sync_command.error("Google target options require Gmail or Calendar")
            if source != "discord" and options["confirm_deletions"]:
                sync_command.error("--confirm-deletions requires Discord")
        elif (options["account"] is None or options["confirm_deletions"]
              or (source == "calendar") != (options["calendar"] is not None)):
            sync_command.error("Google sync requires --account and Calendar sync also requires --calendar")
    try:
        config_path = options.pop("config")
        config = load_config(config_path)
        if command == "mcp":
            from .mcp_server import server

            server(config, profile_name=options["profile"]).run(transport="stdio")
            return 0
        if command == "sync":
            if source == "discord":
                result = sync(config, confirm_deletions=options["confirm_deletions"])
            elif source == "obsidian":
                from .obsidian import sync_obsidian

                result = sync_obsidian(config)
            elif source == "plaud":
                from .plaud import sync_plaud

                result = sync_plaud(config)
            else:
                from .google_oauth import sync_google

                result = sync_google(config, source, options["account"], options["calendar"])
        elif command == "google-enroll":
            from .google_oauth import enroll_google

            result = enroll_google(config, **options)
        elif command == "import-article":
            from .articles import import_article

            result = import_article(config, **options)
        elif command == "embed":
            from .embedding import embed

            result = embed(config)
        elif command == "refresh":
            from .refresh import refresh

            result = refresh(config)
        elif command == "calendar-permissions":
            from .calendar import apply_calendar_permissions

            result = apply_calendar_permissions(config)
        elif command == "gmail-permissions":
            from .gmail_sync import apply_gmail_permissions

            result = apply_gmail_permissions(config)
        elif command == "backup":
            from .backup import backup

            result = backup(config, mode=options["mode"] or "backup", config_path=config_path)
        elif command == "eval":
            from .evaluation import evaluate, table

            questions = Path(options["questions"]).resolve()
            if not questions.is_relative_to(Path("local").resolve()):
                raise ValueError("Use a question file under local/")
            print(table(evaluate(config, questions)))
            return 0
        else:
            result = getattr(Query(config, profile_name=options.pop("profile")), command)(**options)
        print(encode(result))
        if command == "sync" and source == "discord" and result["deletions_held"]:
            return 1
        if command == "refresh" and result["status"] == "failed":
            return 1
        if command == "backup" and result.get("matches_live") is False:
            return 1
    except LocalCommandError as error:
        print(f"{command} failed: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"{command} failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
