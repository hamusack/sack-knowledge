import argparse
import json
from pathlib import Path

from . import Config, Intake


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scan")
    commands.add_parser("status")
    delete = commands.add_parser("delete")
    delete.add_argument("recording_id")
    args = parser.parse_args()
    try:
        intake = Intake(Config.load(args.config))
        if args.command == "delete":
            intake.delete(args.recording_id)
        else:
            result = intake.scan() if args.command == "scan" else intake.status()
            print(json.dumps(result))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
