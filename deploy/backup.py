#!/usr/bin/env python3
"""Local PostgreSQL backups; no third-party host Python packages required."""

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = re.compile(r"backup-\d{8}T\d{12}Z\Z")
UTC = dt.timezone.utc  # noqa: UP017 -- operator host supports Python 3.10.
MAX_TOTAL_BYTES = 512 * 1024**2


class BackupError(Exception):
    pass


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_backup(directory):
    """Verify the complete pair; reject symlinks and unsafe manifest paths."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise BackupError("backup must be a real directory")
    manifest_path = directory / "manifest.json"
    dump = directory / "database.dump"
    if manifest_path.is_symlink() or dump.is_symlink():
        raise BackupError("symlinks are not accepted")
    try:
        manifest = json.loads(manifest_path.read_text())
        timestamp = dt.datetime.fromisoformat(manifest["created_at"])
        if timestamp.tzinfo is None or manifest["format_version"] != 1:
            raise ValueError
        if manifest["filename"] != "database.dump":
            raise ValueError
        if dump.stat().st_size <= 0 or dump.stat().st_size != manifest["size_bytes"]:
            raise ValueError
        if sha256(dump) != manifest["sha256"]:
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise BackupError("backup manifest/size/checksum validation failed") from exc
    return manifest


def valid_backups(directory):
    result = []
    for candidate in directory.iterdir():
        if not NAME.fullmatch(candidate.name):
            continue
        try:
            manifest = verify_backup(candidate)
        except BackupError:
            continue  # Keep damaged copies for investigation, never silently delete them.
        result.append((dt.datetime.fromisoformat(manifest["created_at"]), candidate, manifest))
    return sorted(result, key=lambda item: item[0], reverse=True)


def directory_bytes(directory):
    """Count every regular file, including manifests and unrecognized leftovers."""
    if Path(directory).is_symlink():
        raise BackupError("backup directory must not be a symlink")
    total = 0
    for root, directories, files in os.walk(directory, followlinks=False):
        for name in directories + files:
            path = Path(root) / name
            if path.is_symlink():
                raise BackupError("symlinks are not accepted in the backup directory")
            if path.is_file():
                total += path.stat().st_size
    return total


def retain(directory, keep, *, max_total_bytes=MAX_TOTAL_BYTES):
    if keep < 1 or max_total_bytes < 1:
        raise BackupError("retention must preserve at least one valid backup")
    backups = valid_backups(directory)
    total = directory_bytes(directory)
    # Never delete the newest good copy, damaged copies, or unrecognized files.
    removable = sum(directory_bytes(path) for _, path, _ in backups[1:])
    if total - removable > max_total_bytes:
        raise BackupError("protected backup files exceed size limit; manual review required")
    remaining = len(backups)
    for _, old, _ in reversed(backups[1:]):
        if remaining <= keep and total <= max_total_bytes:
            break
        size = directory_bytes(old)
        shutil.rmtree(old)
        total -= size
        remaining -= 1


def run(command, *, phase, stdin=None, stdout=subprocess.PIPE, env=None, max_stdout_bytes=None):
    if max_stdout_bytes is not None:
        return run_limited(
            command,
            phase=phase,
            stdin=stdin,
            stdout=stdout,
            env=env,
            max_stdout_bytes=max_stdout_bytes,
        )
    try:
        result = subprocess.run(
            command, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, env=env
        )
    except OSError as exc:
        raise BackupError(f"{phase}: executable unavailable") from exc
    if result.returncode:
        # Docker/driver stderr may contain credentials; retain a safe phase and exit code.
        raise BackupError(
            f"{phase} failed (exit {result.returncode}); inspect redacted service logs"
        )
    return result.stdout


def run_limited(command, *, phase, stdin, stdout, env, max_stdout_bytes):
    """Stop pg_dump before its output can consume the configured disk budget."""
    try:
        process = subprocess.Popen(
            command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
        )
    except OSError as exc:
        raise BackupError(f"{phase}: executable unavailable") from exc
    try:
        size = 0
        assert process.stdout is not None
        while chunk := process.stdout.read(64 * 1024):
            size += len(chunk)
            if size > max_stdout_bytes:
                raise BackupError(f"{phase} exceeds backup size limit; previous copies preserved")
            stdout.write(chunk)
        if process.wait():
            raise BackupError(f"{phase} failed; inspect redacted service logs")
        return b""
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process.stdout is not None:
            process.stdout.close()


def compose_command(args):
    project_dir = Path(args.project_directory).resolve()
    env_file = Path(args.env_file).resolve() if args.env_file else project_dir / ".env"
    command = [
        "docker",
        "compose",
        "--project-directory",
        str(project_dir),
        "--env-file",
        str(env_file),
    ]
    if args.project:
        command += ["--project-name", args.project]
    return command + ["--file", str(project_dir / "compose.yaml")]


def sql(compose, query, *, phase):
    return (
        run(
            compose
            + [
                "exec",
                "-T",
                "db",
                "sh",
                "-eu",
                "-c",
                'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -v ON_ERROR_STOP=1 '
                '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "$1"',
                "sh",
                query,
            ],
            phase=phase,
        )
        .decode()
        .strip()
    )


def create(args):
    if Path(args.backup_directory).is_symlink():
        raise BackupError("backup directory must not be a symlink")
    directory = Path(args.backup_directory).resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise BackupError("backup directory must not be a symlink")
    os.chmod(directory, 0o700)
    compose = compose_command(args)
    with (directory / ".backup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("another backup is already running") from exc
        for candidate in directory.iterdir():
            if NAME.fullmatch(candidate.name):
                verify_backup(candidate)  # A damaged copy requires review, not more accumulation.
        previous = valid_backups(directory)
        max_total_bytes = getattr(args, "max_total_bytes", MAX_TOTAL_BYTES)
        protected_bytes = directory_bytes(directory) - sum(
            directory_bytes(path) for _, path, _ in previous
        )
        available_bytes = max_total_bytes - protected_bytes
        if available_bytes <= 0:
            raise BackupError("protected backup files exceed size limit; manual review required")
        required = max(args.min_free_bytes, previous[0][2]["size_bytes"] * 2 if previous else 0)
        if shutil.disk_usage(directory).free < required:
            raise BackupError("insufficient free disk for backup; previous copies preserved")
        timestamp = dt.datetime.now(UTC)
        with tempfile.TemporaryDirectory(prefix=".incomplete-", dir=directory) as temporary:
            staging = Path(temporary)
            dump = staging / "database.dump"
            with dump.open("wb") as stream:
                run(
                    compose
                    + [
                        "exec",
                        "-T",
                        "db",
                        "sh",
                        "-eu",
                        "-c",
                        'export PGPASSWORD="$POSTGRES_PASSWORD"; exec pg_dump '
                        '--format=custom --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
                    ],
                    phase="pg_dump",
                    stdout=stream,
                    max_stdout_bytes=available_bytes,
                )
                stream.flush()
                os.fsync(stream.fileno())
            if not dump.stat().st_size:
                raise BackupError("empty dump; previous copies preserved")
            if dump.stat().st_size > available_bytes:
                raise BackupError("new dump exceeds backup size limit; previous copies preserved")
            with dump.open("rb") as stream:
                run(
                    compose + ["exec", "-T", "db", "pg_restore", "--list"],
                    phase="archive directory validation",
                    stdin=stream,
                )
            schema = sql(
                compose,
                "SELECT version_num FROM alembic_version ORDER BY version_num",
                phase="schema metadata",
            )
            container = (
                run(compose + ["ps", "--quiet", "bot"], phase="release lookup").decode().strip()
            )
            image = "bot-not-running"
            if container:
                image = (
                    run(
                        ["docker", "inspect", "--format", "{{.Image}}", container],
                        phase="release image lookup",
                    )
                    .decode()
                    .strip()
                )
            manifest = {
                "format_version": 1,
                "created_at": timestamp.isoformat(),
                "completed_at": dt.datetime.now(UTC).isoformat(),
                "filename": "database.dump",
                "size_bytes": dump.stat().st_size,
                "sha256": sha256(dump),
                "schema_versions": schema.splitlines(),
                "release_image_id": image,
            }
            with (staging / "manifest.json").open("w") as stream:
                json.dump(manifest, stream, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            verify_backup(staging)
            if directory_bytes(staging) > available_bytes:
                raise BackupError("new backup exceeds size limit; previous copies preserved")
            final = directory / timestamp.strftime("backup-%Y%m%dT%H%M%S%fZ")
            os.rename(staging, final)  # Atomic publication of dump + manifest together.
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            retain(directory, args.keep, max_total_bytes=max_total_bytes)
            print(
                json.dumps(
                    {
                        "backup": str(final),
                        "size_bytes": manifest["size_bytes"],
                        "sha256": manifest["sha256"],
                        "total_bytes": directory_bytes(directory),
                    }
                )
            )


def check(args):
    directory = Path(args.backup_directory).resolve()
    if not directory.is_dir():
        raise BackupError("no backup directory")
    candidates = sorted((p for p in directory.iterdir() if NAME.fullmatch(p.name)), reverse=True)
    for candidate in candidates:
        verify_backup(candidate)
    backups = valid_backups(directory)
    if not backups:
        raise BackupError("no valid backup")
    age = (dt.datetime.now(UTC) - backups[0][0]).total_seconds()
    if age < -300 or age > args.max_age_hours * 3600:
        raise BackupError("latest valid backup is stale or clock is incorrect")
    if shutil.disk_usage(directory).free < args.min_free_bytes:
        raise BackupError("backup filesystem free space is below threshold")
    total = directory_bytes(directory)
    if total > getattr(args, "max_total_bytes", MAX_TOTAL_BYTES):
        raise BackupError("backup directory exceeds size limit; manual review required")
    if len(backups) > args.keep:
        raise BackupError("backup count exceeds retention limit")
    print(
        json.dumps(
            {
                "latest": str(backups[0][1]),
                "age_hours": round(age / 3600, 2),
                "valid_copies": len(backups),
                "total_bytes": total,
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "check", "verify"])
    parser.add_argument("--project-directory", default=".")
    parser.add_argument("--env-file")
    parser.add_argument("--project")
    parser.add_argument("--backup-directory", default="/var/backups/tg-smm")
    parser.add_argument("--keep", type=int, default=3)
    parser.add_argument("--max-total-bytes", type=int, default=MAX_TOTAL_BYTES)
    parser.add_argument("--max-age-hours", type=float, default=26)
    parser.add_argument("--min-free-bytes", type=int, default=5 * 1024**3)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if (
            args.keep < 1
            or args.max_total_bytes < 1
            or args.max_age_hours <= 0
            or args.min_free_bytes < 0
        ):
            raise BackupError("invalid retention, age or free space threshold")
        if args.action == "create":
            create(args)
        elif args.action == "check":
            check(args)
        else:
            print(json.dumps(verify_backup(Path(args.backup_directory)), indent=2))
    except (BackupError, OSError) as exc:
        print(f"BACKUP ALERT: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
