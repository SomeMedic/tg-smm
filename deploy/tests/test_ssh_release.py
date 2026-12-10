"""Exercise the CI SSH boundary with a fake executable, never a remote host."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "ssh-release.sh"


class SSHReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.capture = self.directory / "capture.json"
        fake = self.directory / "ssh"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "args=sys.argv[1:]\n"
            "key=pathlib.Path(args[args.index('-i')+1])\n"
            "hosts=pathlib.Path(next(x.split('=',1)[1] for x in args if x.startswith('UserKnownHostsFile=')))\n"
            "pathlib.Path(os.environ['SSH_CAPTURE']).write_text(json.dumps({"
            "'args':args,'stdin':sys.stdin.read(),'key':str(key),'hosts':str(hosts),"
            "'key_mode':key.stat().st_mode & 0o777,'key_value':key.read_text()}))\n"
            "sys.exit(int(os.environ.get('SSH_EXIT','0')))\n"
        )
        fake.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": str(self.directory) + os.pathsep + os.environ["PATH"],
            "SSH_CAPTURE": str(self.capture),
            "GITHUB_SHA": "a" * 40,
            "IMAGE_DIGEST": "sha256:" + "b" * 64,
            "GITHUB_ACTOR": "SomeMedic",
            "DEPLOY_SSH_HOST": "192.0.2.10",
            "DEPLOY_SSH_PORT": "22",
            "DEPLOY_SSH_USER": "tg-smm-deploy",
            "DEPLOY_SSH_PRIVATE_KEY": "test-private-key",
            "DEPLOY_SSH_KNOWN_HOSTS": "test-known-host",
            "GHCR_TOKEN": "ephemeral-test-token",
        }

    def invoke(self, mode="deploy"):
        return subprocess.run(
            ["bash", str(SCRIPT), mode], env=self.env, capture_output=True, check=False
        )

    def test_strict_host_key_and_token_via_stdin_with_private_key_cleanup(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        captured = json.loads(self.capture.read_text())
        arguments = captured["args"]
        self.assertIn("StrictHostKeyChecking=yes", arguments)
        self.assertIn("IdentitiesOnly=yes", arguments)
        self.assertEqual(captured["stdin"], self.env["GHCR_TOKEN"] + "\n")
        self.assertNotIn(self.env["GHCR_TOKEN"], " ".join(arguments))
        self.assertEqual(captured["key_mode"], 0o600)
        self.assertFalse(Path(captured["key"]).exists())
        self.assertFalse(Path(captured["hosts"]).exists())
        self.assertNotIn(b"test-private-key", result.stdout + result.stderr)

    def test_failed_ssh_cleans_private_files_and_reports_failure(self):
        self.env["SSH_EXIT"] = "42"
        self.assertEqual(self.invoke().returncode, 42)
        captured = json.loads(self.capture.read_text())
        self.assertFalse(Path(captured["key"]).exists())

    def test_invalid_mode_revision_digest_host_and_user_never_reach_ssh(self):
        for key in ("GITHUB_SHA", "IMAGE_DIGEST", "DEPLOY_SSH_HOST", "DEPLOY_SSH_USER"):
            with self.subTest(key=key):
                original = self.env[key]
                self.env[key] = "bad; injected-command"
                self.assertNotEqual(self.invoke().returncode, 0)
                self.assertFalse(self.capture.exists())
                self.env[key] = original
        self.assertNotEqual(self.invoke("id").returncode, 0)
        self.assertFalse(self.capture.exists())

    def test_prepare_and_bot_actor_have_same_restricted_command_contract(self):
        self.env["GITHUB_ACTOR"] = "dependabot[bot]"
        self.assertEqual(self.invoke("prepare").returncode, 0)
        command = json.loads(self.capture.read_text())["args"][-1]
        self.assertEqual(
            command,
            f"prepare {self.env['GITHUB_SHA']} {self.env['IMAGE_DIGEST']} dependabot[bot]",
        )


if __name__ == "__main__":
    unittest.main()
