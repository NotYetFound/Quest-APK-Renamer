import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from quest_renamer.infrastructure.process_runner import (
    CancellationToken,
    CommandFailed,
    CommandTimedOut,
    OperationCancelled,
    ProcessRunner,
    _private_launch,
    describe_command_failure,
)


class ProcessRunnerTests(unittest.TestCase):
    def test_private_arguments_are_removed_after_launch(self) -> None:
        secret = "dummy pass #123"
        for raw in (
            ("java", "-jar", "signer.jar", "--ksPass", secret),
            ("keytool", "-list", "-storepass", secret),
        ):
            with _private_launch(raw, {secret}) as argv:
                self.assertNotIn(secret, argv)
                path = Path(argv[-1].removeprefix("@"))
                self.assertIn(secret, path.read_text(encoding="utf-8"))
            self.assertFalse(path.exists())

    def test_output_is_streamed_and_returned(self) -> None:
        logged: list[str] = []
        result = ProcessRunner().run(
            [sys.executable, "-c", "print('ready')"],
            log=logged.append,
        )
        self.assertEqual(result.output, ("ready",))
        self.assertEqual(result.returncode, 0)
        self.assertTrue(any("ready" in line for line in logged))

    def test_secrets_are_removed_from_command_and_output(self) -> None:
        secret = "do-not-log-this"
        logged: list[str] = []
        result = ProcessRunner().run(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", secret],
            log=logged.append,
            secret_values={secret},
        )
        combined = "\n".join((*logged, *result.output))
        self.assertNotIn(secret, combined)
        self.assertIn("<hidden>", combined)

    def test_missing_apktool_resources_report_runtime_and_jar(self) -> None:
        lines = (
            "Could not load resource: /apktool.properties",
            "I: Using Apktool (unknown) on game.apk with 8 threads",
            'Exception in thread "main" java.lang.NullPointerException: inputStream',
            "at brut.androlib.res.Framework.getApkFile(SourceFile:46)",
        )
        logged: list[str] = []
        jar = "some folder/apktool.jar"
        with self.assertRaises(CommandFailed) as raised:
            ProcessRunner().run(
                [sys.executable, "-c", f"print(*{lines!r}, sep=chr(10)); raise SystemExit(1)",
                 "-jar", jar],
                log=logged.append,
            )
        self.assertIn("Copy support info", str(raised.exception))
        self.assertEqual(
            logged[-2:], [f"Java executable: {sys.executable}", f"Apktool JAR: {jar}"]
        )
        self.assertEqual(raised.exception.output, lines)
        self.assertEqual(describe_command_failure(lines[1:]), lines[2])
        self.assertEqual(describe_command_failure(lines[:2]), lines[1])

    def test_nonzero_exit_raises_a_typed_error(self) -> None:
        with self.assertRaises(CommandFailed) as raised:
            ProcessRunner().run([sys.executable, "-c", "print('reason'); raise SystemExit(4)"])
        self.assertEqual(raised.exception.returncode, 4)
        self.assertEqual(raised.exception.output, ("reason",))

    def test_cancellation_terminates_a_running_process(self) -> None:
        token = CancellationToken()
        timer = threading.Thread(
            target=lambda: (time.sleep(0.15), token.cancel()),
            daemon=True,
        )
        timer.start()
        started = time.monotonic()
        with self.assertRaises(OperationCancelled):
            ProcessRunner().run(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                token=token,
            )
        self.assertLess(time.monotonic() - started, 3)

    def test_deadline_terminates_a_running_process(self) -> None:
        started = time.monotonic()
        with self.assertRaises(CommandTimedOut) as raised:
            ProcessRunner().run(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=0.15,
            )
        self.assertEqual(raised.exception.timeout, 0.15)
        self.assertLess(time.monotonic() - started, 3)

    @unittest.skipIf(sys.platform.startswith("win"), "Unix process-group regression test")
    def test_deadline_terminates_child_processes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            marker = f"{temporary}/child-finished"
            child = "import pathlib,time,sys; time.sleep(.6); pathlib.Path(sys.argv[1]).touch()"
            parent = (
                "import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {child!r}, sys.argv[1]]); "
                "time.sleep(10)"
            )
            with self.assertRaises(CommandTimedOut):
                ProcessRunner().run(
                    [sys.executable, "-c", parent, marker],
                    timeout=0.15,
                )
            time.sleep(0.7)
            self.assertFalse(Path(marker).exists())


if __name__ == "__main__":
    unittest.main()
