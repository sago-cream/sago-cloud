import fcntl
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

main = runpy.run_path("scripts/prune-docker-images")["main"]
CORE = "ghcr.io/sago-cream/minisago:sha-"
WORKER = "ghcr.io/sago-cream/minisago-worker:sha-"


class ImageRetention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        (self.state / "lock").touch()
        for n in range(1, 6):
            sha = str(n) * 40
            (self.state / f"{sha}.json").write_text(json.dumps({
                "commit": sha, "updatedAt": f"2026-01-0{n}T00:00:00Z",
                "status": "failed" if n == 5 else "complete",
            }))
        self.images = [f"{CORE}{str(n)*40} id{n}" for n in range(1, 6)]
        self.images += [f"{CORE}{'a'*40} id3", f"{CORE}short id6",
                        f"{WORKER}{'4'*40} worker", f"{WORKER}{'1'*40} old",
                        f"other:sha-{'a'*40} other"]
        self.used = [f"true {CORE}{'4'*40} id4", "false alias:latest id2"]
        self.docker = Mock(side_effect=self.respond)

    def respond(self, *args):
        if args[0] == "ps":
            return ["running", "stopped"]
        if args[:2] == ("container", "inspect"):
            return self.used
        if args[:2] == ("image", "ls"):
            return self.images
        self.assertEqual(args[:2], ("image", "rm"))

    def execute(self, *args):
        with patch.dict(main.__globals__, docker=self.docker), patch("sys.argv", ["cleanup", *args]):
            main(self.state)
        return [call.args for call in self.docker.call_args_list if call.args[:2] == ("image", "rm")]

    def test_preview_then_apply(self):
        self.assertEqual(self.execute(), [])
        self.assertEqual(self.execute("--apply"), [
            ("image", "rm", CORE + "1"*40), ("image", "rm", CORE + "5"*40)])

    def test_rollback_running(self):
        self.used[0] = f"true {CORE}{'3'*40} id3"
        self.assertEqual(self.execute("--apply"), [])

    def test_only_one_success(self):
        self.images = self.images[3:5]
        self.assertEqual(self.execute("--apply"), [])

    def test_deployment_in_progress(self):
        with (self.state / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.execute("--apply")
            self.docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
