#!/usr/bin/env python3
"""Restricted production release gateway; Python 3.10+, standard library only.

Install a reviewed copy as root-owned /usr/local/sbin/tg-smm-release. The deploy
SSH key may invoke this gateway, never an unrestricted shell or Docker socket.
"""

import datetime as dt
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

ROOT = Path("/opt/tg-smm")
BACKUPS = Path("/var/backups/tg-smm")
IMAGE = "ghcr.io/somemedic/tg-smm"
REPOSITORY = "SomeMedic/tg-smm"
REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}(?:\[bot\])?")
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_SOURCE = 128 * 1024 * 1024
MAX_MEMBERS = 5000
HEALTH_TIMEOUT = 180
COMMAND_TIMEOUT = 30
PULL_TIMEOUT = 600
BACKUP_TIMEOUT = 300
MIGRATION_TIMEOUT = 180
STOP_TIMEOUT = 90
START_TIMEOUT = 60
JOB_RUNTIME_SECONDS = 2040
JOB_STOP_SECONDS = 600
TOKEN_PIPE_TIMEOUT = 30
JOB_ID = re.compile(r"[0-9a-f]{32}")
GATEWAY = "/usr/local/sbin/tg-smm-release"
HEARTBEAT_CODE = """
import asyncio
from app.config import Settings
from app.infra.db.session import create_database
from app.infra.db.models import PollState
async def check():
    settings = Settings()
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions() as session:
            row = await session.get(PollState, settings.bot_token.get_secret_value().split(':', 1)[0])
            print(row.committed_at.isoformat() if row else '')
    finally:
        await engine.dispose()
asyncio.run(check())
"""


class ReleaseError(Exception):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()  # noqa: UP017 - Ubuntu 22.04 Python 3.10


def timestamp(value):
    # Docker emits nanoseconds; Python 3.10 fromisoformat accepts microseconds.
    return dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00"))


def parse_command(command):
    try:
        arguments = shlex.split(command)
    except ValueError as exc:
        raise ReleaseError("invalid command") from exc
    if arguments == ["status"]:
        return ("status", None, None, None)
    if len(arguments) == 2 and arguments[0] == "probe" and JOB_ID.fullmatch(arguments[1]):
        return ("probe", arguments[1], None, None)
    if (
        len(arguments) != 4
        or arguments[0] not in {"prepare", "deploy"}
        or not REVISION.fullmatch(arguments[1])
        or not DIGEST.fullmatch(arguments[2])
        or not ACTOR.fullmatch(arguments[3])
    ):
        raise ReleaseError("allowed: prepare/deploy <revision> sha256:<digest> <actor>, or status")
    return tuple(arguments)


def run(command, *, phase, env=None, input=None, timeout=COMMAND_TIMEOUT):
    try:
        result = subprocess.run(
            command,
            input=input,
            capture_output=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseError(f"{phase}: executable unavailable or timed out") from exc
    if result.returncode:
        # Docker/Compose stderr can contain environment values or registry tokens.
        raise ReleaseError(f"{phase}: failed (exit {result.returncode})")
    return result.stdout.decode("utf-8").strip()


def environment(image):
    # Do not let an SSH environment silently override the shared .env settings.
    return {
        "PATH": os.environ.get(
            "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        ),
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "TG_SMM_ENV_FILE": str(ROOT / "shared" / ".env"),
        "TG_SMM_DEPLOY_IMAGE": image,
    }


def compose(directory):
    return [
        "docker",
        "compose",
        "--project-name",
        "tg-smm",
        "--project-directory",
        str(directory),
        "--env-file",
        str(ROOT / "shared" / ".env"),
        "--file",
        str(directory / "compose.yaml"),
        "--file",
        str(directory / "deploy" / "compose.production.yaml"),
    ]


def env_digest():
    path = ROOT / "shared" / ".env"
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ReleaseError("shared .env must be a private regular file (0600)")
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def deployment_lock():
    directory = ROOT / "state"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "deploy.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReleaseError("another release is running") from exc
        yield


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def current_state():
    path = ROOT / "state" / "release.json"
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text())
        if not REVISION.fullmatch(state["revision"]):
            raise ValueError
        if not state["image"].startswith(IMAGE + "@"):
            raise ValueError
        if not DIGEST.fullmatch(state["image"].split("@", 1)[1]):
            raise ValueError
        current = ROOT / "current"
        if (
            not current.is_symlink()
            or current.resolve() != (ROOT / "releases" / state["revision"]).resolve()
        ):
            raise ValueError
        return state
    except (ValueError, KeyError, TypeError) as exc:
        raise ReleaseError("current release metadata is inconsistent") from exc


def extract_source(archive, revision, destination):
    """Reject every unsafe entry before writing any member."""
    if len(archive) > MAX_ARCHIVE:
        raise ReleaseError("source archive exceeds size limit")
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as source:
            members = source.getmembers()
            if len(members) > MAX_MEMBERS or sum(m.size for m in members) > MAX_SOURCE:
                raise ReleaseError("source archive exceeds extraction limit")
            prefix = "tg-smm-" + revision
            names = set()
            for member in members:
                path = PurePosixPath(member.name)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or not path.parts
                    or path.parts[0] != prefix
                    or member.name in names
                    or not (member.isdir() or member.isfile())
                    or (path.name.startswith(".env") and path.name != ".env.example")
                ):
                    raise ReleaseError("unsafe source archive entry")
                names.add(member.name)
            for member in members:
                relative = PurePosixPath(member.name).relative_to(prefix)
                target = destination.joinpath(*relative.parts)
                if member.isdir():
                    target.mkdir(mode=0o755, parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    with source.extractfile(member) as stream, target.open("xb") as output:
                        shutil.copyfileobj(stream, output)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
    except (tarfile.TarError, OSError) as exc:
        raise ReleaseError("source archive could not be extracted") from exc


def source_release(revision):
    releases = ROOT / "releases"
    releases.mkdir(mode=0o755, parents=True, exist_ok=True)
    directory = releases / revision
    if directory.exists():
        marker = directory / ".release-source.json"
        if directory.is_symlink() or not marker.is_file():
            raise ReleaseError("existing release has no verified source marker")
        if json.loads(marker.read_text()).get("revision") != revision:
            raise ReleaseError("existing source revision does not match")
        return directory
    request = urllib.request.Request(
        f"https://codeload.github.com/{REPOSITORY}/tar.gz/{revision}",
        headers={"User-Agent": "tg-smm-release"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            archive = response.read(MAX_ARCHIVE + 1)
    except OSError as exc:
        raise ReleaseError("immutable release source download failed") from exc
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=releases) as temporary:
        staging = Path(temporary)
        extract_source(archive, revision, staging)
        required = ("compose.yaml", "deploy/compose.production.yaml", "deploy/backup.py")
        if any(not (staging / name).is_file() for name in required):
            raise ReleaseError("release source is missing deployment files")
        atomic_json(staging / ".release-source.json", {"revision": revision})
        os.rename(staging, directory)
    return directory


def image_info(image):
    return json.loads(run(["docker", "image", "inspect", image], phase="image verification"))[0]


def prepare(revision, digest, actor, token):
    image = IMAGE + "@" + digest
    directory = source_release(revision)
    if token:
        if len(token) > 16384 or any(character.isspace() for character in token):
            raise ReleaseError("invalid registry token")
        with tempfile.TemporaryDirectory(prefix="tg-smm-registry-") as temporary:
            docker = ["docker", "--config", temporary]
            run(
                docker + ["login", "ghcr.io", "--username", actor, "--password-stdin"],
                phase="ephemeral registry login",
                input=(token + "\n").encode(),
            )
            run(docker + ["pull", image], phase="immutable image pull", timeout=PULL_TIMEOUT)
    # An empty token is accepted only for an already present digest and correct label.
    info = image_info(image)
    if (
        (info.get("Config", {}).get("Labels") or {}).get("org.opencontainers.image.revision")
        != revision
        or info.get("Os") != "linux"
        or info.get("Architecture") != "amd64"
    ):
        raise ReleaseError("image revision or server platform does not match")
    env = environment(image)
    run(compose(directory) + ["config", "--quiet"], phase="candidate Compose validation", env=env)
    run(
        [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--entrypoint",
            "python",
            image,
            "-c",
            "import app.cli; import app.runtime; print('imports-ok')",
        ],
        phase="offline candidate import check",
        env=env,
    )
    return directory, image, info["Id"]


def container_info(command, env):
    container = run(command + ["ps", "--quiet", "bot"], phase="bot lookup", env=env)
    if not container or "\n" in container:
        raise ReleaseError("expected exactly one running bot")
    return json.loads(run(["docker", "inspect", container], phase="bot inspection"))[0]


def wait_healthy(command, env, image_id):
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        try:
            info = container_info(command, env)
            state = info["State"]
            if info["Image"] != image_id or info.get("RestartCount", 0):
                raise ReleaseError("candidate image changed or process restarted")
            if not state.get("Running"):
                raise ReleaseError("candidate process is not running")
            if state.get("Health", {}).get("Status") == "unhealthy":
                raise ReleaseError("candidate container is unhealthy")
            if state.get("Health", {}).get("Status") == "healthy":
                health = json.loads(
                    run(
                        command + ["exec", "-T", "bot", "tg-smm", "health", "--require-runtime"],
                        phase="runtime health",
                        env=env,
                        timeout=20,
                    )
                )
                heartbeat = run(
                    command + ["exec", "-T", "bot", "python", "-c", HEARTBEAT_CODE],
                    phase="new-process polling heartbeat",
                    env=env,
                    timeout=20,
                )
                started = timestamp(state["StartedAt"])
                committed = timestamp(heartbeat)
                if health.get("healthy") and committed >= started:
                    return info["Id"]
        except (ReleaseError, ValueError, KeyError, TypeError):
            pass
        time.sleep(2)
    raise ReleaseError("candidate did not become healthy with a new polling heartbeat")


def backup(directory, env):
    run(
        [
            sys.executable,
            str(directory / "deploy" / "backup.py"),
            "create",
            "--project-directory",
            str(directory),
            "--env-file",
            str(ROOT / "shared" / ".env"),
            "--project",
            "tg-smm",
            "--backup-directory",
            str(BACKUPS),
            "--keep",
            "3",
            "--max-total-bytes",
            "536870912",
            "--min-free-bytes",
            "5368709120",
        ],
        phase="verified pre-deployment database backup",
        env=env,
        timeout=BACKUP_TIMEOUT,
    )


def switch_current(directory):
    temporary = ROOT / "current.next"
    if temporary.is_symlink():
        temporary.unlink()
    temporary.symlink_to(directory, target_is_directory=True)
    os.replace(temporary, ROOT / "current")


def rollback(previous):
    if not previous:
        return False
    directory = ROOT / "releases" / previous["revision"]
    env = environment(previous["image"])
    command = compose(directory)
    try:
        compatibility = json.loads(
            run(
                command
                + ["run", "--rm", "--no-deps", "--pull", "never", "bot", "tg-smm", "health"],
                phase="previous-image schema compatibility",
                env=env,
                timeout=45,
            )
        )
        if not compatibility.get("healthy"):
            return False
        run(
            command + ["up", "--detach", "--no-deps", "--no-build", "bot"],
            phase="restore compatible previous image",
            env=env,
            timeout=START_TIMEOUT,
        )
        wait_healthy(command, env, image_info(previous["image"])["Id"])
        return True
    except (ReleaseError, ValueError, KeyError):
        return False


def deploy(revision, digest, actor, token):
    original_env = env_digest()
    previous = current_state()
    directory, image, image_id = prepare(revision, digest, actor, token)
    command, env = compose(directory), environment(image)
    if previous and previous["revision"] == revision and previous["image"] == image:
        wait_healthy(command, env, image_id)
        return {"result": "already_running", "revision": revision, "image": image}
    backup(directory, env)
    if env_digest() != original_env:
        raise ReleaseError("shared .env changed before switching; old bot preserved")
    switch_started = time.monotonic()
    stopped = False
    migration_attempted = False
    migration_name = "tg-smm-migrate-" + uuid.uuid4().hex
    try:
        # A failed stop has an uncertain outcome, so recovery must inspect/start
        # the previous compatible image even when Docker returned an error.
        stopped = True
        run(
            command + ["stop", "--timeout", "60", "bot"],
            phase="stop previous bot",
            env=env,
            timeout=STOP_TIMEOUT,
        )
        migration_attempted = True
        run(
            command
            + ["run", "--rm", "--no-deps", "--pull", "never", "--name", migration_name, "migrate"],
            phase="database migration",
            env=env,
            timeout=MIGRATION_TIMEOUT,
        )
        run(
            command + ["up", "--detach", "--no-deps", "--no-build", "bot"],
            phase="start candidate bot",
            env=env,
            timeout=START_TIMEOUT,
        )
        container = wait_healthy(command, env, image_id)
        if env_digest() != original_env:
            raise ReleaseError("shared .env changed during deployment")
        result = {
            "result": "deployed",
            "revision": revision,
            "image": image,
            "released_at": now(),
            "container_id": container,
            "env_sha256": original_env,
            "previous_revision": previous["revision"] if previous else None,
            "switch_to_ready_seconds": round(time.monotonic() - switch_started, 3),
        }
        switch_current(directory)
        atomic_json(ROOT / "state" / "release.json", result)
        try:
            result["retention"] = retain_releases(revision, previous)
        except (ReleaseError, OSError, ValueError, KeyError):
            result["retention"] = {"warnings": 1}
        return result
    except (ReleaseError, OSError, ValueError) as exc:
        recovered = False
        if stopped:
            try:
                run(
                    command + ["stop", "--timeout", "60", "bot"],
                    phase="stop failed candidate",
                    env=env,
                    timeout=STOP_TIMEOUT,
                )
                if migration_attempted:
                    stop_migration(migration_name)
                recovered = rollback(previous)
                if recovered:
                    switch_current(ROOT / "releases" / previous["revision"])
                    atomic_json(ROOT / "state" / "release.json", previous)
            except ReleaseError:
                pass
        failure = {
            "result": "failed",
            "revision": revision,
            "failed_at": now(),
            "previous_restarted": recovered,
            "database_restored": False,
            "reason": str(exc) if isinstance(exc, ReleaseError) else "local release state failure",
        }
        atomic_json(ROOT / "state" / "last-failure.json", failure)
        raise ReleaseError(
            "release failed; previous compatible version restarted"
            if recovered
            else "release failed; inspect last-failure.json and backup; no database restore attempted"
        ) from exc


def stop_migration(name):
    # Killing a Docker CLI does not necessarily stop its one-off container.
    # Establish its absence/stopped state before checking old-schema compatibility.
    identifier = run(
        ["docker", "ps", "--all", "--quiet", "--filter", "name=^/" + name + "$"],
        phase="migration recovery inventory",
    )
    if identifier:
        run(
            ["docker", "stop", "--timeout", "30", name],
            phase="stop interrupted migration",
            timeout=45,
        )
        remaining = run(
            ["docker", "ps", "--quiet", "--filter", "name=^/" + name + "$"],
            phase="migration recovery verification",
        )
        if remaining:
            raise ReleaseError("migration still running; previous bot not restarted")


def retain_releases(revision, previous):
    """Keep current + previous code/images; never use a global Docker prune."""
    keep = {revision}
    if previous:
        keep.add(previous["revision"])
    result = {"source_removed": 0, "images_removed": 0, "warnings": 0}
    for candidate in (ROOT / "releases").iterdir():
        if (
            not REVISION.fullmatch(candidate.name)
            or candidate.name in keep
            or candidate.is_symlink()
        ):
            continue
        try:
            marker = candidate / ".release-source.json"
            if (
                not marker.is_file()
                or json.loads(marker.read_text()).get("revision") != candidate.name
            ):
                continue
            shutil.rmtree(candidate)
            result["source_removed"] += 1
        except (OSError, ValueError):
            result["warnings"] += 1
    try:
        identifiers = set(
            run(
                ["docker", "image", "ls", "--no-trunc", "--quiet", IMAGE],
                phase="application image retention inventory",
            ).split()
        )
        for identifier in identifiers:
            info = image_info(identifier)
            labels = info.get("Config", {}).get("Labels", {}) or {}
            refs = (info.get("RepoTags") or []) + (info.get("RepoDigests") or [])
            if (
                labels.get("org.opencontainers.image.revision") in keep
                or labels.get("org.opencontainers.image.source")
                != "https://github.com/SomeMedic/tg-smm"
                or not refs
                or any(not ref.startswith((IMAGE + ":", IMAGE + "@")) for ref in refs)
            ):
                continue
            try:
                run(["docker", "image", "rm", *refs], phase="old application image retention")
                result["images_removed"] += 1
            except ReleaseError:
                result["warnings"] += 1  # In-use images are intentionally preserved.
    except (ReleaseError, ValueError, KeyError):
        result["warnings"] += 1
    return result


def execute_command(command, token):
    action, revision, digest, actor = parse_command(command)
    if action == "probe":
        # Harmless host acceptance: disconnect SSH and verify this result later.
        time.sleep(5)
        return {"result": "probe_complete", "nonce": revision}
    with deployment_lock():
        if action == "prepare":
            env_digest()
            _, image, _ = prepare(revision, digest, actor, token)
            return {"result": "prepared", "revision": revision, "image": image}
        if action == "deploy":
            return deploy(revision, digest, actor, token)
    raise ReleaseError("unsupported detached job")


def job_directory(identifier):
    if not JOB_ID.fullmatch(identifier):
        raise ReleaseError("invalid internal job identity")
    return ROOT / "state" / "jobs" / identifier


def read_pipe_token(path):
    """The job owns both FIFO ends so EOF before the writer connects is harmless."""
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        deadline = time.monotonic() + TOKEN_PIPE_TIMEOUT
        content = b""
        while time.monotonic() < deadline:
            if not select.select([descriptor], [], [], 0.5)[0]:
                continue
            content += os.read(descriptor, 16386 - len(content))
            if len(content) > 16385:
                raise ReleaseError("registry token exceeds size limit")
            if b"\n" in content:
                token = content.decode("ascii").strip()
                if len(token) > 16384 or any(character.isspace() for character in token):
                    raise ReleaseError("invalid registry token")
                return token
        raise ReleaseError("registry token was not delivered; no deployment started")
    finally:
        os.close(descriptor)
        path.unlink(missing_ok=True)


def write_pipe_token(path, token):
    deadline = time.monotonic() + TOKEN_PIPE_TIMEOUT
    while True:
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError as exc:
            if exc.errno not in {errno.ENXIO, errno.ENOENT} or time.monotonic() >= deadline:
                raise ReleaseError(
                    "detached worker did not accept token; no switch requested"
                ) from exc
            time.sleep(0.1)
    try:
        pending = (token + "\n").encode("ascii")
        while pending:
            if time.monotonic() >= deadline:
                raise ReleaseError("registry token pipe delivery timed out")
            if select.select([], [descriptor], [], 0.5)[1]:
                try:
                    pending = pending[os.write(descriptor, pending) :]
                except BlockingIOError:
                    continue
    finally:
        os.close(descriptor)


def unit_stop(signum, frame):
    # Route a supervised stop through the same compatibility-checked rollback.
    raise ReleaseError("release unit termination requested")


def run_job(identifier):
    directory = job_directory(identifier)
    previous_handlers = {}
    try:
        if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
            raise ReleaseError("internal job directory is not private")
        metadata = json.loads((directory / "request.json").read_text())
        parse_command(metadata["command"])
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous_handlers[signum] = signal.signal(signum, unit_stop)
        previous_handlers[signal.SIGHUP] = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        atomic_json(directory / "started.json", {"started_at": now(), "pid": os.getpid()})
        token = read_pipe_token(directory / "token.pipe")
        output = execute_command(metadata["command"], token)
        result = {"exit_code": 0, "output": output, "finished_at": now()}
    except (ReleaseError, OSError, ValueError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, ReleaseError) else "invalid detached release state"
        result = {
            "exit_code": 1,
            "output": {"result": "error", "reason": reason},
            "finished_at": now(),
        }
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
    atomic_json(directory / "result.json", result)
    return result["exit_code"]


def wait_job(identifier):
    path = job_directory(identifier) / "result.json"
    deadline = time.monotonic() + JOB_RUNTIME_SECONDS + JOB_STOP_SECONDS + 30
    while time.monotonic() < deadline:
        if path.is_file():
            result = json.loads(path.read_text())
            print(json.dumps(result["output"]), flush=True)
            return result["exit_code"]
        time.sleep(0.5)
    raise ReleaseError("detached release result unavailable; inspect server job state")


def durable_job(command, token):
    """The SSH process only submits/waits; PID 1 owns the actual transaction."""
    identifier = uuid.uuid4().hex
    directory = job_directory(identifier)
    directory.mkdir(mode=0o700, parents=True)
    atomic_json(directory / "request.json", {"command": command, "queued_at": now()})
    pipe = directory / "token.pipe"
    os.mkfifo(pipe, mode=0o600)
    run(
        [
            "systemd-run",
            "--quiet",
            "--collect",
            "--service-type=exec",
            "--unit",
            "tg-smm-release-" + identifier,
            "--property",
            f"RuntimeMaxSec={JOB_RUNTIME_SECONDS}",
            "--property",
            f"TimeoutStopSec={JOB_STOP_SECONDS}",
            "--property",
            "KillMode=control-group",
            "--property",
            "StandardOutput=null",
            "--property",
            "StandardError=null",
            GATEWAY,
            "--run-job",
            identifier,
        ],
        phase="start detached release supervisor",
        timeout=30,
    )
    write_pipe_token(pipe, token)
    print(json.dumps({"result": "running", "job": identifier}), flush=True)
    return wait_job(identifier)


def main(argv=None):
    os.umask(0o077)
    arguments = sys.argv[1:] if argv is None else argv
    try:
        # The forced SSH command forwards ONE argument; this two-argument path is
        # available only to the independently installed root-owned systemd unit.
        if len(arguments) == 2 and arguments[0] == "--run-job" and os.geteuid() == 0:
            return run_job(arguments[1])
        if len(arguments) != 1:
            raise ReleaseError("one restricted original-command argument is required")
        action, _, _, _ = parse_command(arguments[0])
        if action == "status":
            print(json.dumps({"release": current_state()}))
            return 0
        token = "" if action == "probe" else sys.stdin.read(16385).strip()
        if len(token) > 16384 or any(character.isspace() for character in token):
            raise ReleaseError("invalid registry token")
        return durable_job(arguments[0], token)
    except (ReleaseError, OSError, ValueError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, ReleaseError) else "invalid local release state"
        print(json.dumps({"result": "error", "reason": reason}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
