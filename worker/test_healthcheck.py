import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from healthcheck import lock_is_held, lock_path_from_env, main


class WorkerHealthcheckTest(unittest.TestCase):
    def test_missing_lock_file_is_not_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(lock_is_held(Path(tmp) / "catalog-worker.lock"))

    def test_unlocked_file_is_not_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "catalog-worker.lock"
            lock.write_text("")
            self.assertFalse(lock_is_held(lock))

    def test_lock_held_by_another_process_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "catalog-worker.lock"
            script = (
                "import fcntl, sys, time\n"
                "handle = open(sys.argv[1], 'w')\n"
                "fcntl.flock(handle, fcntl.LOCK_EX)\n"
                "print('ready', flush=True)\n"
                "time.sleep(30)\n"
            )
            holder = subprocess.Popen(
                [sys.executable, "-c", script, str(lock)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                self.assertTrue(lock_is_held(lock))
            finally:
                holder.terminate()
                holder.wait(timeout=5)
                holder.stdout.close()
                holder.stderr.close()

    def test_lock_path_uses_config_directory_from_environment(self):
        with mock.patch.dict(os.environ, {"MUSIC_CONFIG_DIR": "/srv/config"}):
            self.assertEqual(lock_path_from_env(), Path("/srv/config/catalog-worker.lock"))

    def test_main_returns_zero_when_worker_lock_is_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "catalog-worker.lock"
            lock.write_text("")
            handle = lock.open("r+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with mock.patch.dict(os.environ, {"MUSIC_CONFIG_DIR": tmp}):
                    self.assertEqual(main(), 0)
            finally:
                handle.close()

    def test_main_returns_one_when_worker_lock_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MUSIC_CONFIG_DIR": tmp}):
                self.assertEqual(main(), 1)


if __name__ == "__main__":
    unittest.main()
