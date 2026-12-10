"""Release failure/recovery tests without network, Docker, tokens, or purchases."""

import ast
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("release", Path(__file__).parents[1] / "release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

OLD = "a" * 40
NEW = "b" * 40
DIGEST = "sha256:" + "c" * 64
OLD_IMAGE = release.IMAGE + "@sha256:" + "d" * 64
NEW_IMAGE = release.IMAGE + "@" + DIGEST
IMAGE_ID = "sha256:" + "e" * 64


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(patch.stopall)
        patch.object(release, "ROOT", self.root).start()
        for directory in ("state", "shared", "releases/" + OLD, "releases/" + NEW):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.env = self.root / "shared/.env"
        self.env.write_text("BOT_TOKEN=placeholder\nDATABASE_URL=placeholder\n")
        self.env.chmod(0o600)
        self.previous = {"revision": OLD, "image": OLD_IMAGE, "released_at": "2026-12-10"}
        release.atomic_json(self.root / "state/release.json", self.previous)
        release.switch_current(self.root / "releases" / OLD)
        self.events = []

    def fake_run(self, command, *, phase, **kwargs):
        self.events.append((phase, command, kwargs))
        if phase == "previous-image schema compatibility":
            return '{"healthy": true}'
        if phase == "application image retention inventory":
            return ""
        return ""

    def deploy_patches(self):
        prepare = patch.object(
            release, "prepare", return_value=(self.root / "releases" / NEW, NEW_IMAGE, IMAGE_ID)
        ).start()
        backup = patch.object(release, "backup").start()
        run = patch.object(release, "run", side_effect=self.fake_run).start()
        healthy = patch.object(release, "wait_healthy", return_value="container-id").start()
        patch.object(release, "image_info", return_value={"Id": IMAGE_ID}).start()
        return prepare, backup, run, healthy

    def archive(self, entries):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, kind, value in entries:
                member = tarfile.TarInfo(name)
                member.type = kind
                if kind == tarfile.REGTYPE:
                    content = value.encode()
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
                else:
                    member.linkname = value
                    archive.addfile(member)
        return stream.getvalue()

    def test_command_validates_exact_revision_digest_actor_and_no_shell(self):
        for action in ("deploy", "prepare"):
            self.assertEqual(release.parse_command(f"{action} {NEW} {DIGEST} SomeMedic")[0], action)
        self.assertEqual(release.parse_command("status")[0], "status")
        for command in (
            "bash",
            "status; id",
            f"deploy latest {DIGEST} actor",
            f"deploy {NEW} latest actor",
            f"deploy {NEW} {DIGEST} actor;id",
            f"deploy {NEW} {DIGEST} actor extra",
            f"deploy {NEW} {DIGEST} $(id)",
        ):
            with self.subTest(command=command), self.assertRaises(release.ReleaseError):
                release.parse_command(command)

    def test_gateway_and_regressions_keep_ubuntu_python310_syntax(self):
        for path in (Path(release.__file__), Path(__file__)):
            ast.parse(path.read_text(), filename=str(path), feature_version=(3, 10))

    def test_backup_applies_disk_limits_and_explicit_shared_env(self):
        with patch.object(release, "run", side_effect=self.fake_run):
            release.backup(self.root / "releases" / NEW, release.environment(NEW_IMAGE))
        _, command, arguments = self.events[0]
        self.assertEqual(command[command.index("--keep") + 1], "3")
        self.assertEqual(command[command.index("--max-total-bytes") + 1], "536870912")
        self.assertEqual(command[command.index("--min-free-bytes") + 1], "5368709120")
        self.assertEqual(arguments["env"]["TG_SMM_ENV_FILE"], str(self.env))

    def test_archive_rejects_traversal_absolute_symlinks_hardlinks_and_secrets(self):
        root = "tg-smm-" + NEW
        for name, kind, target in (
            (root + "/../outside", tarfile.REGTYPE, "bad"),
            ("/absolute", tarfile.REGTYPE, "bad"),
            (root + "/link", tarfile.SYMTYPE, "/etc"),
            (root + "/link", tarfile.LNKTYPE, "/etc"),
            (root + "/.env", tarfile.REGTYPE, "bad"),
            (root + "/.env.server", tarfile.REGTYPE, "bad"),
        ):
            target_dir = self.root / "extract"
            target_dir.mkdir(exist_ok=True)
            archive = self.archive(
                [(root + "/safe", tarfile.REGTYPE, "safe"), (name, kind, target)]
            )
            with self.subTest(name=name), self.assertRaises(release.ReleaseError):
                release.extract_source(archive, NEW, target_dir)
            self.assertEqual(list(target_dir.iterdir()), [])

    def test_archive_accepts_regular_release_files_and_example_env(self):
        target = self.root / "extract"
        target.mkdir()
        archive = self.archive(
            [
                (f"tg-smm-{NEW}/compose.yaml", tarfile.REGTYPE, "services: {}"),
                (f"tg-smm-{NEW}/.env.example", tarfile.REGTYPE, "BOT_TOKEN="),
            ]
        )
        release.extract_source(archive, NEW, target)
        self.assertEqual((target / "compose.yaml").read_text(), "services: {}")

    def test_env_must_be_private_regular_file_and_is_never_rewritten(self):
        original = self.env.read_bytes()
        digest = release.env_digest()
        self.assertEqual(len(digest), 64)
        self.assertEqual(self.env.read_bytes(), original)
        self.env.chmod(0o644)
        with self.assertRaises(release.ReleaseError):
            release.env_digest()
        self.env.unlink()
        self.env.symlink_to(self.root / "other")
        with self.assertRaises(release.ReleaseError):
            release.env_digest()

    def test_compose_uses_fixed_project_shared_env_and_immutable_override(self):
        command = release.compose(self.root / "releases" / NEW)
        self.assertEqual(command[command.index("--project-name") + 1], "tg-smm")
        self.assertEqual(command[command.index("--env-file") + 1], str(self.env))
        with patch.dict("os.environ", {"DATABASE_URL": "untrusted-ssh-value"}):
            environment = release.environment(NEW_IMAGE)
        self.assertNotIn("DATABASE_URL", environment)
        self.assertEqual(environment["TG_SMM_DEPLOY_IMAGE"], NEW_IMAGE)

    def test_deploy_lock_excludes_second_deployment(self):
        with release.deployment_lock():
            with self.assertRaises(release.ReleaseError):
                with release.deployment_lock():
                    self.fail("second deployment acquired the lock")

    def test_success_stops_only_bot_then_migrates_starts_and_commits(self):
        self.deploy_patches()
        original = self.env.read_bytes()
        result = release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        phases = [item[0] for item in self.events]
        self.assertEqual(
            phases[:3], ["stop previous bot", "database migration", "start candidate bot"]
        )
        self.assertTrue(all("down" not in item[1] for item in self.events))
        migration = self.events[1][1]
        self.assertIn("--no-deps", migration)
        self.assertNotIn("--no-build", migration)  # Not an option of Compose run.
        self.assertEqual(self.env.read_bytes(), original)
        self.assertEqual(result["result"], "deployed")
        self.assertEqual(release.current_state()["revision"], NEW)
        self.assertEqual(result["previous_revision"], OLD)

    def test_preflight_failure_never_stops_previous_or_modifies_state(self):
        prepare, backup, run, _ = self.deploy_patches()
        prepare.side_effect = release.ReleaseError("candidate invalid")
        with self.assertRaises(release.ReleaseError):
            release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        backup.assert_not_called()
        run.assert_not_called()
        self.assertEqual(release.current_state(), self.previous)

    def test_backup_failure_preserves_running_previous(self):
        _, backup, run, _ = self.deploy_patches()
        backup.side_effect = release.ReleaseError("disk headroom insufficient")
        with self.assertRaises(release.ReleaseError):
            release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        run.assert_not_called()
        self.assertEqual(release.current_state(), self.previous)

    def test_env_change_before_stop_blocks_switch(self):
        _, backup, run, _ = self.deploy_patches()
        backup.side_effect = lambda *_: self.env.write_text("changed-externally")
        with self.assertRaises(release.ReleaseError):
            release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        run.assert_not_called()

    def test_migration_failure_restarts_compatible_previous_without_db_restore(self):
        _, _, run, _ = self.deploy_patches()

        def commands(command, **kwargs):
            if kwargs["phase"] == "database migration":
                self.events.append((kwargs["phase"], command, kwargs))
                raise release.ReleaseError("migration failed")
            return self.fake_run(command, **kwargs)

        run.side_effect = commands
        with self.assertRaisesRegex(release.ReleaseError, "compatible version restarted"):
            release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        phases = [item[0] for item in self.events]
        self.assertLess(
            phases.index("stop failed candidate"),
            phases.index("previous-image schema compatibility"),
        )
        self.assertIn("restore compatible previous image", phases)
        self.assertNotIn("start candidate bot", phases)
        failure = json.loads((self.root / "state/last-failure.json").read_text())
        self.assertTrue(failure["previous_restarted"])
        self.assertFalse(failure["database_restored"])
        self.assertEqual(release.current_state(), self.previous)

    def test_incompatible_schema_keeps_both_bots_stopped_and_preserves_backup(self):
        _, _, run, _ = self.deploy_patches()

        def commands(command, **kwargs):
            if kwargs["phase"] == "database migration":
                raise release.ReleaseError("migration failed")
            if kwargs["phase"] == "previous-image schema compatibility":
                self.events.append((kwargs["phase"], command, kwargs))
                return '{"healthy": false}'
            return self.fake_run(command, **kwargs)

        run.side_effect = commands
        with self.assertRaisesRegex(release.ReleaseError, "no database restore attempted"):
            release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        self.assertNotIn("restore compatible previous image", [item[0] for item in self.events])
        self.assertEqual(release.current_state(), self.previous)

    def test_failed_candidate_health_stops_candidate_before_rollback(self):
        _, _, _, healthy = self.deploy_patches()
        healthy.side_effect = [release.ReleaseError("candidate unavailable"), "previous-container"]
        with self.assertRaisesRegex(release.ReleaseError, "compatible version restarted"):
            release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        phases = [item[0] for item in self.events]
        self.assertLess(phases.index("start candidate bot"), phases.index("stop failed candidate"))
        self.assertLess(
            phases.index("stop failed candidate"), phases.index("restore compatible previous image")
        )

    def test_retry_same_healthy_release_is_idempotent(self):
        self.deploy_patches()
        self.previous.update(revision=NEW, image=NEW_IMAGE)
        release.atomic_json(self.root / "state/release.json", self.previous)
        release.switch_current(self.root / "releases" / NEW)
        with patch.object(release, "backup") as backup:
            result = release.deploy(NEW, DIGEST, "SomeMedic", "ephemeral")
        self.assertEqual(result["result"], "already_running")
        self.assertEqual(self.events, [])
        backup.assert_not_called()

    def test_prepare_never_stops_migrates_backs_up_or_switches(self):
        with (
            patch.object(release, "prepare", return_value=(self.root, NEW_IMAGE, IMAGE_ID)),
            patch.object(release, "deploy") as deploy,
            patch.object(release, "backup") as backup,
        ):
            result = release.execute_command(f"prepare {NEW} {DIGEST} SomeMedic", "temporary_token")
        self.assertEqual(result["result"], "prepared")
        deploy.assert_not_called()
        backup.assert_not_called()
        self.assertEqual(release.current_state(), self.previous)

    def test_empty_token_requires_cached_digest_with_matching_revision(self):
        info = {
            "Id": IMAGE_ID,
            "Os": "linux",
            "Architecture": "amd64",
            "Config": {"Labels": {"org.opencontainers.image.revision": NEW}},
        }
        with (
            patch.object(release, "source_release", return_value=self.root),
            patch.object(release, "image_info", return_value=info),
            patch.object(release, "run", side_effect=self.fake_run),
        ):
            release.prepare(NEW, DIGEST, "SomeMedic", "")
        self.assertNotIn("immutable image pull", [item[0] for item in self.events])
        info["Config"]["Labels"]["org.opencontainers.image.revision"] = OLD
        with (
            patch.object(release, "source_release", return_value=self.root),
            patch.object(release, "image_info", return_value=info),
            self.assertRaises(release.ReleaseError),
        ):
            release.prepare(NEW, DIGEST, "SomeMedic", "")

    def test_registry_token_only_uses_stdin_and_temp_config_is_removed(self):
        info = {
            "Id": IMAGE_ID,
            "Os": "linux",
            "Architecture": "amd64",
            "Config": {"Labels": {"org.opencontainers.image.revision": NEW}},
        }
        with (
            patch.object(release, "source_release", return_value=self.root),
            patch.object(release, "image_info", return_value=info),
            patch.object(release, "run", side_effect=self.fake_run),
        ):
            release.prepare(NEW, DIGEST, "SomeMedic", "temporary_token")
        login = next(item for item in self.events if item[0] == "ephemeral registry login")
        self.assertEqual(login[2]["input"], b"temporary_token\n")
        self.assertTrue(all("temporary_token" not in " ".join(item[1]) for item in self.events))
        config = Path(login[1][login[1].index("--config") + 1])
        self.assertFalse(config.exists())

    def test_stale_polling_heartbeat_cannot_mark_new_container_ready(self):
        info = {
            "Id": "container",
            "Image": IMAGE_ID,
            "RestartCount": 0,
            "State": {
                "Running": True,
                "StartedAt": "2026-12-10T12:00:00.123456789Z",
                "Health": {"Status": "healthy"},
            },
        }
        with (
            patch.object(release, "container_info", return_value=info),
            patch.object(
                release,
                "run",
                side_effect=[
                    '{"healthy": true}',
                    "2026-12-10T11:59:59+00:00",
                ],
            ),
            patch.object(release.time, "monotonic", side_effect=[0, 0, 181]),
            patch.object(release.time, "sleep"),
            self.assertRaises(release.ReleaseError),
        ):
            release.wait_healthy([], {}, IMAGE_ID)

    def test_fresh_heartbeat_and_correct_image_mark_ready(self):
        info = {
            "Id": "container",
            "Image": IMAGE_ID,
            "RestartCount": 0,
            "State": {
                "Running": True,
                "StartedAt": "2026-12-10T12:00:00.123456789Z",
                "Health": {"Status": "healthy"},
            },
        }
        with (
            patch.object(release, "container_info", return_value=info),
            patch.object(
                release,
                "run",
                side_effect=[
                    '{"healthy": true}',
                    "2026-12-10T12:00:01+00:00",
                ],
            ),
        ):
            self.assertEqual(release.wait_healthy([], {}, IMAGE_ID), "container")

    def test_process_restart_or_wrong_image_never_becomes_ready(self):
        for image, restarts in (("wrong", 0), (IMAGE_ID, 1)):
            with (
                patch.object(
                    release,
                    "container_info",
                    return_value={
                        "Image": image,
                        "RestartCount": restarts,
                        "State": {"Running": True},
                    },
                ),
                patch.object(release.time, "monotonic", side_effect=[0, 0, 181]),
                patch.object(release.time, "sleep"),
                self.assertRaises(release.ReleaseError),
            ):
                release.wait_healthy([], {}, IMAGE_ID)

    def test_subprocess_failure_never_echoes_token_or_driver_error(self):
        with patch.object(
            release.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout=b"token_secret", stderr=b"password_secret"
            ),
        ):
            with self.assertRaises(release.ReleaseError) as error:
                release.run(["docker"], phase="safe phase", input=b"token_secret")
        self.assertEqual(str(error.exception), "safe phase: failed (exit 1)")

    def test_retention_preserves_current_previous_unowned_and_in_use_images(self):
        third = "f" * 40
        old_source = self.root / "releases" / third
        old_source.mkdir()
        release.atomic_json(old_source / ".release-source.json", {"revision": third})
        unowned = self.root / "releases" / ("1" * 40)
        unowned.mkdir()
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return "old-image unrelated-image" if "ls" in command else ""

        def image_info(identifier):
            return {
                "RepoTags": [
                    (release.IMAGE if identifier == "old-image" else "other/app") + ":old"
                ],
                "Config": {
                    "Labels": {
                        "org.opencontainers.image.source": "https://github.com/SomeMedic/tg-smm",
                        "org.opencontainers.image.revision": third,
                    }
                },
            }

        with (
            patch.object(release, "run", side_effect=run),
            patch.object(release, "image_info", side_effect=image_info),
        ):
            result = release.retain_releases(NEW, self.previous)
        self.assertFalse(old_source.exists())
        self.assertTrue(unowned.exists())
        self.assertTrue((self.root / "releases" / OLD).exists())
        self.assertTrue((self.root / "releases" / NEW).exists())
        self.assertEqual(result["images_removed"], 1)
        self.assertTrue(all("prune" not in command for command in calls))
        self.assertFalse(any("other/app:old" in command for command in calls))

    def job_fixture(self, command):
        identifier = "9" * 32
        directory = release.job_directory(identifier)
        directory.mkdir(mode=0o700, parents=True)
        release.atomic_json(directory / "request.json", {"command": command})
        return identifier, directory

    def test_gateway_submits_only_validated_request_and_token_over_fifo(self):
        commands, transfers = [], []

        def capture(command, **kwargs):
            commands.append(command)
            return ""

        with (
            patch.object(release, "run", side_effect=capture),
            patch.object(
                release,
                "write_pipe_token",
                side_effect=lambda path, token: transfers.append((path, token)),
            ),
            patch.object(release, "wait_job", return_value=0),
            patch.object(release.sys, "stdin", io.StringIO("temporary_token")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(release.main([f"deploy {NEW} {DIGEST} SomeMedic"]), 0)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][0], "systemd-run")
        self.assertIn("--run-job", commands[0])
        self.assertNotIn("temporary_token", " ".join(commands[0]))
        self.assertIn("StandardOutput=null", commands[0])
        self.assertIn("StandardError=null", commands[0])
        self.assertEqual(transfers[0][1], "temporary_token")
        self.assertEqual(transfers[0][0].stat().st_mode & 0o777, 0o600)
        for path in (self.root / "state/jobs").rglob("*.json"):
            self.assertNotIn("temporary_token", path.read_text())
        self.assertLess(release.JOB_RUNTIME_SECONDS + release.JOB_STOP_SECONDS, 45 * 60)

    def test_forced_original_command_cannot_invoke_internal_worker(self):
        with (
            patch.object(release, "durable_job") as submit,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(release.main(["--run-job " + "9" * 32]), 1)
            self.assertEqual(release.main(["probe not-a-job-id"]), 1)
        submit.assert_not_called()

    def test_worker_ignores_ssh_hangup_and_publishes_success(self):
        identifier, directory = self.job_fixture("probe " + "8" * 32)

        def action(*args):
            os.kill(os.getpid(), signal.SIGHUP)
            return {"result": "survived_hangup"}

        with (
            patch.object(release, "read_pipe_token", return_value=""),
            patch.object(release, "execute_command", side_effect=action),
        ):
            self.assertEqual(release.run_job(identifier), 0)
        self.assertEqual(
            json.loads((directory / "result.json").read_text())["output"]["result"],
            "survived_hangup",
        )

    def test_worker_supervisor_termination_records_safe_error(self):
        identifier, directory = self.job_fixture("probe " + "8" * 32)

        def action(*args):
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            patch.object(release, "read_pipe_token", return_value="temporary_token"),
            patch.object(release, "execute_command", side_effect=action),
        ):
            self.assertEqual(release.run_job(identifier), 1)
        result = (directory / "result.json").read_text()
        self.assertNotIn("temporary_token", result)
        self.assertIn("release unit termination requested", result)

    def test_termination_after_stop_uses_compatibility_checked_rollback(self):
        _, _, run, _ = self.deploy_patches()

        def commands(command, **kwargs):
            if kwargs["phase"] == "database migration":
                release.unit_stop(signal.SIGTERM, None)
            return self.fake_run(command, **kwargs)

        run.side_effect = commands
        with self.assertRaisesRegex(release.ReleaseError, "compatible version restarted"):
            release.deploy(NEW, DIGEST, "SomeMedic", "")
        phases = [item[0] for item in self.events]
        self.assertLess(
            phases.index("migration recovery inventory"),
            phases.index("previous-image schema compatibility"),
        )
        self.assertEqual(release.current_state(), self.previous)

    def test_interrupted_migration_must_stop_before_old_bot_starts(self):
        phases = []

        def commands(command, **kwargs):
            phases.append(kwargs["phase"])
            return "container" if kwargs["phase"] == "migration recovery inventory" else ""

        with patch.object(release, "run", side_effect=commands):
            release.stop_migration("tg-smm-migrate-" + "9" * 32)
        self.assertEqual(
            phases,
            [
                "migration recovery inventory",
                "stop interrupted migration",
                "migration recovery verification",
            ],
        )

    def test_detached_worker_completes_after_frontend_process_disappears(self):
        # Replace only PID1's launch transport with a real independent process.
        # The gateway, FIFO protocol, worker and persisted result are exercised.
        worker_code = """
import importlib.util, sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('release',sys.argv[1])
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
module.ROOT=Path(sys.argv[2])
sys.exit(module.run_job(sys.argv[3]))
"""
        frontend_code = """
import importlib.util, os, subprocess, sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('release',sys.argv[1])
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
module.ROOT=Path(sys.argv[2])
def launch(command, **kwargs):
    subprocess.Popen([sys.executable,'-c',sys.argv[3],sys.argv[1],sys.argv[2],command[-1]],
        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        start_new_session=True)
    return ''
module.run=launch
module.wait_job=lambda identifier: os._exit(0)
module.main(['probe '+'7'*32])
"""
        frontend = subprocess.run(
            [sys.executable, "-c", frontend_code, release.__file__, str(self.root), worker_code],
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(frontend.returncode, 0, frontend.stderr.decode())
        job = json.loads(frontend.stdout)["job"]
        result = release.job_directory(job) / "result.json"
        deadline = time.monotonic() + 10
        while not result.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(result.exists())
        self.assertEqual(json.loads(result.read_text())["output"]["result"], "probe_complete")
        self.assertFalse((result.parent / "token.pipe").exists())


if __name__ == "__main__":
    unittest.main()
