#!/usr/bin/env python3
"""Restore into a new isolated Compose project. Never starts Telegram polling."""

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from backup import BackupError, compose_command, run, verify_backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup_directory")
    parser.add_argument("--project-directory", default=".")
    parser.add_argument(
        "--env-file", required=True, help="Separate env with dummy credentials/tokens"
    )
    parser.add_argument(
        "--project",
        default="tg-smm-restore-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S"),
    )
    args = parser.parse_args()
    if not re.fullmatch(r"tg-smm-restore-[a-z0-9-]+", args.project):
        parser.error("project must be a new tg-smm-restore-* project")
    project_dir = Path(args.project_directory).resolve()
    env_file = Path(args.env_file).resolve()
    if env_file == project_dir / ".env" or not env_file.is_file():
        parser.error("use an existing separate recovery env file, never production .env")
    backup_dir = Path(args.backup_directory).resolve()
    started = time.monotonic()
    os.umask(0o077)
    try:
        manifest = verify_backup(backup_dir)
        env = os.environ.copy()
        env["TG_SMM_ENV_FILE"] = str(env_file)
        env["RECOVERY_MODE"] = "read_only"
        compose = compose_command(args) + [
            "--file",
            str(project_dir / "deploy/compose.restore.yaml"),
        ]
        config = json.loads(
            run(compose + ["config", "--format", "json"], phase="recovery config", env=env)
        )
        bot = config["services"]["bot"]
        db = config["services"]["db"]["environment"]
        database_url = urlparse(bot["environment"]["DATABASE_URL"])
        if database_url.hostname != "db" or database_url.path != "/" + db["POSTGRES_DB"]:
            raise BackupError("recovery DATABASE_URL must target the isolated db service")
        if bot["environment"]["RECOVERY_MODE"] != "read_only":
            raise BackupError("recovery mode is not externally forced")
        for network in bot["networks"]:
            if not config["networks"][network].get("internal"):
                raise BackupError("recovery service has an egress network")
        # Refuse reuse, including a stopped earlier restore and an orphaned volume.
        if run(
            [
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--filter",
                f"label=com.docker.compose.project={args.project}",
            ],
            phase="project collision check",
            env=env,
        ).strip():
            raise BackupError("recovery project already has containers; use a new name")
        if run(
            [
                "docker",
                "volume",
                "ls",
                "--quiet",
                "--filter",
                f"label=com.docker.compose.project={args.project}",
            ],
            phase="volume collision check",
            env=env,
        ).strip():
            raise BackupError("recovery project already has a volume; use a new name")
        run(
            compose + ["up", "--detach", "--wait", "--wait-timeout", "90", "db"],
            phase="start isolated db",
            env=env,
        )
        with (backup_dir / "database.dump").open("rb") as stream:
            run(
                compose
                + [
                    "exec",
                    "-T",
                    "db",
                    "sh",
                    "-eu",
                    "-c",
                    'export PGPASSWORD="$POSTGRES_PASSWORD"; exec pg_restore --exit-on-error '
                    '--single-transaction --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
                ],
                phase="restore archive",
                stdin=stream,
                env=env,
            )
        # All one-off application processes inherit read_only and an internal-only network.
        for command in [
            ["migrate"],
            ["freeze-restored", "--confirm-recovery"],
            ["health"],
            ["acceptance"],
        ]:
            output = run(
                compose + ["run", "--rm", "--no-deps", "bot", "tg-smm"] + command,
                phase="recovery " + command[0],
                env=env,
            )
            print(output.decode().strip())
        report = {
            "project": args.project,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "backup_sha256": manifest["sha256"],
            "recovery_mode": "read_only",
            "egress_networks": 0,
            "polling_started": False,
            "remaining_work": "Review restored business totals and post-backup provider gap before enabling production.",
        }
        print(json.dumps(report, indent=2))
        print(
            "Isolated database retained for review; stop it with the matching Compose project after review."
        )
    except (BackupError, OSError, KeyError, ValueError) as exc:
        print(
            f"RESTORE CHECK FAILED: {exc}; isolated resources are retained for diagnosis",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
