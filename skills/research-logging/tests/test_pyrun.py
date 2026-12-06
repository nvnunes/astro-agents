from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from research_log_cli_test_support import (
    PROCESS_TIMEOUT_SECONDS,
    run_pyrun_process,
    run_pyrun_with_closed_stdout,
)

PYRUN = Path(__file__).resolve().parents[1] / "scripts" / "pyrun"
sys.path.insert(0, str(PYRUN.parent))
DATA = importlib.import_module("research_log_data")
RESERVATIONS = importlib.import_module("research_log_reservations")
LOADER = importlib.machinery.SourceFileLoader("research_logging_pyrun", str(PYRUN))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
PYRUN_MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[LOADER.name] = PYRUN_MODULE
LOADER.exec_module(PYRUN_MODULE)


def _parse_pyrun_arguments(arguments: list[str]):
    separator = [] if arguments and arguments[0].startswith("--") else ["--"]
    return PYRUN_MODULE.parse_pyrun_arguments(
        ["--cid", "test-command", *separator, *arguments]
        if "--cid" not in arguments
        else arguments
    )


def run(
    command: list[str],
    cwd: Path,
    *,
    environment_updates: dict[str, str] | None = None,
    add_default_cid: bool = True,
) -> subprocess.CompletedProcess[str]:
    if (
        add_default_cid
        and len(command) >= 2
        and Path(command[1]).name == "pyrun"
        and "--cid" not in command
    ):
        arguments = command[2:]
        separator = [] if arguments and arguments[0].startswith("--") else ["--"]
        command = [
            *command[:2],
            "--cid",
            "test-command",
            *separator,
            *arguments,
        ]
    environment = os.environ.copy()
    environment.pop("PYTHONHOME", None)
    if environment_updates is not None:
        environment.update(environment_updates)
    return subprocess.run(
        command,
        cwd=cwd,
        text=True,
        capture_output=True,
        env=environment,
        check=False,
        timeout=PROCESS_TIMEOUT_SECONDS,
    )


def make_repo(path: Path) -> Path:
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    return path.resolve()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def commit_source(repository: Path) -> str:
    source = repository / "tracked-source.txt"
    source.write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "add", source.name], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Research Log Tests",
            "-c",
            "user.email=research-log@example.invalid",
            "commit",
            "-m",
            "fixture",
        ],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repository, text=True
    ).strip()


def make_entry(root: Path, *, with_data: bool = True) -> Path:
    (root / "log.md").write_text("# Log\n", encoding="utf-8")
    entry = root / "log" / "entries" / "2026-05-01-e001-test-entry"
    (entry / "data").mkdir(parents=True)
    (entry / "scripts").mkdir()
    source = entry / "data" / "input.csv"
    source.write_text("value\n1\n", encoding="utf-8")
    (entry / "scripts" / "print_args.py").write_text(
        "import sys\nprint('\\n'.join(sys.argv[1:]))\n", encoding="utf-8"
    )
    (entry / "scripts" / "print_executable.py").write_text(
        "import sys\nprint(sys.executable)\n", encoding="utf-8"
    )
    if with_data:
        (entry / "data.json").write_text(
            json.dumps(
                {
                    "schema": "research-log-data/v6",
                    "inputs": [
                        {
                            "name": "input_csv",
                            "kind": "file",
                            "location": "data/input.csv",
                            "identity": {"algorithm": "sha256"},
                            "origin": True,
                        }
                    ],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return entry


def install_entry_runner(entry: Path) -> Path:
    runner = entry / "pyrun"
    runner.symlink_to(PYRUN)
    return runner


def install_project_python(root: Path) -> Path:
    interpreter = root / ".conda" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(Path(sys.executable))
    return interpreter


def add_directory_input(entry: Path, name: str, directory: Path) -> None:
    resource = DATA.build_local_input(
        name,
        "directory",
        directory.relative_to(entry).as_posix(),
        entry_root=entry,
        origin=True,
    )
    payload = json.loads((entry / "data.json").read_text(encoding="utf-8"))
    payload["inputs"].append(resource.as_dict())
    (entry / "data.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )


def execution_records(entry: Path) -> dict[str, dict[str, object]]:
    """Return the execution map published by one test entry."""

    return json.loads((entry / "pyrun.json").read_text(encoding="utf-8"))["commands"][
        "test-command"
    ]["executions"]


def execution_for_output(entry: Path, output: str) -> dict[str, object]:
    """Return the unique current execution that owns one output."""

    matches = [
        record
        for record in execution_records(entry).values()
        if output in record["recipe"]["outputs"]
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one owner for {output}, found {len(matches)}")
    return matches[0]


def recorded_outputs(entry: Path) -> set[str]:
    """Return every output identity owned by current execution state."""

    return {
        output
        for record in execution_records(entry).values()
        for output in record["recipe"]["outputs"]
    }


class PyrunResolutionTests(unittest.TestCase):
    def test_python_program_stem_defaults_to_cid(self) -> None:
        for script in (
            "scripts/model.py",
            "<log>/scripts/model.py",
            "/outside/research/model.py",
        ):
            with self.subTest(script=script):
                layout = PYRUN_MODULE.parse_pyrun_arguments([script, "--mode", "exact"])

                self.assertEqual(layout.cid, "model")
                self.assertEqual(layout.script, script)
                self.assertEqual(layout.script_arguments, ("--mode", "exact"))

    def test_explicit_cid_overrides_python_program_stem(self) -> None:
        for script in ("scripts/model.py", "scripts/model.sh", "scripts/model.v2.py"):
            with self.subTest(script=script):
                layout = PYRUN_MODULE.parse_pyrun_arguments(
                    ["--cid", "stable-model", "--", script]
                )

                self.assertEqual(layout.cid, "stable-model")

    def test_numeric_cid_resolves_to_full_python_program_id(self) -> None:
        cases = (("1", "model-1"), ("2", "model-2"), ("12", "model-12"))
        for number, expected in cases:
            with self.subTest(number=number):
                layout = PYRUN_MODULE.parse_pyrun_arguments(
                    ["--cid", number, "--", "<log>/scripts/model.py"]
                )

                self.assertEqual(layout.cid, expected)

    def test_numeric_cid_requires_canonical_number_and_python_stem(self) -> None:
        cases = (
            (["--cid", "0", "--", "scripts/model.py"], "canonical positive"),
            (["--cid", "02", "--", "scripts/model.py"], "canonical positive"),
            (["--cid", "2", "--", "scripts/model.sh"], "Python program name"),
            (["--cid", "2", "--", "scripts/model.v2.py"], "valid Python program stem"),
        )
        for arguments, message in cases:
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(PYRUN_MODULE.PyrunContractError, message),
            ):
                PYRUN_MODULE.parse_pyrun_arguments(arguments)

    def test_implicit_cid_requires_a_valid_python_program_stem(self) -> None:
        cases = (
            (["scripts/model.sh"], "cannot derive a command ID"),
            (["scripts/model.v2.py"], "stem is not a valid command ID"),
            (["scripts/.py"], "stem is not a valid command ID"),
        )
        for arguments, message in cases:
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(PYRUN_MODULE.PyrunContractError, message),
            ):
                PYRUN_MODULE.parse_pyrun_arguments(arguments)

    def test_runner_options_require_separator_with_implicit_cid(self) -> None:
        layout = PYRUN_MODULE.parse_pyrun_arguments(
            ["--exclusive", "--", "scripts/model.py"]
        )

        self.assertEqual(layout.cid, "model")
        self.assertTrue(layout.exclusive)
        with self.assertRaisesRegex(
            PYRUN_MODULE.PyrunContractError,
            "runner options require -- before the script",
        ):
            PYRUN_MODULE.parse_pyrun_arguments(["--exclusive", "scripts/model.py"])

    def test_implicit_cid_publishes_to_the_derived_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/print_args.py",
                    "--label",
                    "visible",
                ],
                cwd=entry,
                add_default_cid=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            state = json.loads((entry / "pyrun.json").read_text(encoding="utf-8"))
            self.assertEqual(set(state["commands"]), {"print_args"})

    def test_numeric_cid_publishes_to_the_full_derived_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--cid",
                    "2",
                    "--",
                    "scripts/print_args.py",
                    "--label",
                    "visible",
                ],
                cwd=entry,
                add_default_cid=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            state = json.loads((entry / "pyrun.json").read_text(encoding="utf-8"))
            self.assertEqual(set(state["commands"]), {"print_args-2"})

    def test_cid_is_runner_only_and_never_reaches_the_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--cid",
                    "private-command-id",
                    "--",
                    "scripts/print_args.py",
                    "--label",
                    "visible",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "--label\nvisible\n")
            self.assertNotIn("private-command-id", result.stdout)

    def test_environment_options_are_normalized_into_the_signature(self) -> None:
        first = _parse_pyrun_arguments(
            [
                "--env",
                "OMP_NUM_THREADS=2",
                "--env",
                "CUDA_VISIBLE_DEVICES=0",
                "--",
                "scripts/model.py",
                "--mode",
                "exact",
            ]
        )
        second = _parse_pyrun_arguments(
            [
                "--env",
                "CUDA_VISIBLE_DEVICES=0",
                "--env",
                "OMP_NUM_THREADS=2",
                "--",
                "scripts/model.py",
                "--mode",
                "exact",
            ]
        )

        self.assertEqual(first.environment, second.environment)
        self.assertEqual(first.parameters, second.parameters)
        self.assertEqual(
            first.parameters,
            (
                "--env",
                "CUDA_VISIBLE_DEVICES=0",
                "--env",
                "OMP_NUM_THREADS=2",
                "--",
                "--mode",
                "exact",
            ),
        )

    def test_environment_options_reject_invalid_and_runner_managed_names(self) -> None:
        cases = (
            ["--env", "missing", "--", "scripts/model.py"],
            ["--env", "MODE=one", "--env", "MODE=two", "--", "scripts/model.py"],
            ["--env", "MPLCONFIGDIR=/tmp/custom", "--", "scripts/model.py"],
            ["--env", "XDG_CACHE_HOME=/tmp/custom", "--", "scripts/model.py"],
            ["--env", "MODE=one", "scripts/model.py"],
        )
        for arguments in cases:
            with (
                self.subTest(arguments=arguments),
                self.assertRaises(PYRUN_MODULE.PyrunContractError),
            ):
                _parse_pyrun_arguments(arguments)

    def test_other_role_layout_is_normalized_and_not_persisted(self) -> None:
        first = _parse_pyrun_arguments(
            [
                "--other-inputs",
                "weights,catalog",
                "--other-outputs",
                "results",
                "--",
                "scripts/model.py",
                "--catalog",
                "<input_csv>",
                "--weights",
                "<input_csv>",
                "--results",
                "data/results.csv",
            ]
        )
        second = _parse_pyrun_arguments(
            [
                "--other-outputs",
                "results",
                "--other-inputs",
                "catalog,weights",
                "--",
                "scripts/model.py",
                "--catalog",
                "<input_csv>",
                "--weights",
                "<input_csv>",
                "--results",
                "data/results.csv",
            ]
        )

        self.assertEqual(first.roles, second.roles)
        self.assertEqual(first.parameters, second.parameters)
        self.assertEqual(
            first.parameters,
            (
                "--catalog",
                "<input_csv>",
                "--weights",
                "<input_csv>",
                "--results",
                "data/results.csv",
            ),
        )

    def test_other_roles_and_capture_have_distinct_signature_ownership(self) -> None:
        layout = _parse_pyrun_arguments(
            [
                "--other-outputs",
                "results",
                "--capture-stdout",
                "data/run.log",
                "--",
                "scripts/model.py",
                "--results",
                "data/results.csv",
            ]
        )

        self.assertEqual(
            layout.parameters,
            (
                "--capture-stdout",
                "data/run.log",
                "--",
                "--results",
                "data/results.csv",
            ),
        )
        self.assertEqual(
            layout.recipe_parameters,
            (
                "--capture-stdout",
                "data/run.log",
                "--",
                "--results",
                "data/results.csv",
            ),
        )

    def test_auto_reproduce_is_policy_outside_recipe_parameters(self) -> None:
        layout = _parse_pyrun_arguments(
            ["--auto-reproduce=false", "--", "scripts/model.py", "--mode", "exact"]
        )

        self.assertFalse(layout.auto_reproduce)
        self.assertEqual(layout.recipe_parameters, ("--mode", "exact"))
        self.assertEqual(layout.parameters, ("--mode", "exact"))
        for arguments in (
            ["--auto-reproduce=false", "scripts/model.py"],
            [
                "--auto-reproduce=false",
                "--auto-reproduce=false",
                "--",
                "scripts/model.py",
            ],
            ["--auto-reproduce=true", "--", "scripts/model.py"],
        ):
            with self.assertRaises(PYRUN_MODULE.PyrunContractError):
                _parse_pyrun_arguments(arguments)

    def test_exclusive_is_policy_outside_execution_identity(self) -> None:
        ordinary = _parse_pyrun_arguments(["scripts/model.py", "--mode", "exact"])
        exclusive = _parse_pyrun_arguments(
            ["--exclusive", "--", "scripts/model.py", "--mode", "exact"]
        )

        self.assertFalse(ordinary.exclusive)
        self.assertTrue(exclusive.exclusive)
        self.assertEqual(exclusive.recipe_parameters, ordinary.recipe_parameters)
        self.assertEqual(exclusive.parameters, ordinary.parameters)
        for arguments in (
            ["--exclusive", "scripts/model.py"],
            ["--exclusive", "--exclusive", "--", "scripts/model.py"],
            ["--exclusive=false", "--", "scripts/model.py"],
        ):
            with self.assertRaises(PYRUN_MODULE.PyrunContractError):
                _parse_pyrun_arguments(arguments)

    def test_explicit_environment_is_separate_from_capture_recipe_parameters(
        self,
    ) -> None:
        layout = _parse_pyrun_arguments(
            [
                "--env",
                "MODE=exact",
                "--capture-stdout",
                "data/run.log",
                "--",
                "scripts/model.py",
                "--mode",
                "exact",
            ]
        )

        self.assertEqual(layout.environment, (("MODE", "exact"),))
        self.assertEqual(
            layout.recipe_parameters,
            (
                "--capture-stdout",
                "data/run.log",
                "--",
                "--mode",
                "exact",
            ),
        )

    def test_resolves_project_log_file_directory_and_member_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            collection = entry / "data" / "collection"
            collection.mkdir()
            (collection / "member.npz").write_bytes(b"member")
            add_directory_input(entry, "collection", collection)

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-inputs",
                    "@3,@4,@5",
                    "--",
                    "scripts/print_args.py",
                    "<project>",
                    "<log>",
                    "<input_csv>",
                    "<collection>",
                    "<collection>/member.npz",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(),
                [
                    str(root),
                    str(root / "log"),
                    str((entry / "data" / "input.csv").resolve()),
                    str(collection.resolve()),
                    str((collection / "member.npz").resolve()),
                ],
            )

    def test_git_repository_requires_and_records_both_projections(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            commit = commit_source(root)
            entry = make_entry(root)
            resource = DATA.build_git_repository_input(
                "source-repository",
                root.as_posix(),
                commit,
                entry_root=entry,
            )
            payload = json.loads((entry / "data.json").read_text(encoding="utf-8"))
            payload["inputs"].append(resource.as_dict())
            (entry / "data.json").write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
            script = entry / "scripts" / "record_repository.py"
            script.write_text(
                "import argparse, json\n"
                "p=argparse.ArgumentParser()\n"
                "p.add_argument('--input-repository')\n"
                "p.add_argument('--input-commit')\n"
                "p.add_argument('--output-json'); a=p.parse_args()\n"
                "open(a.output_json, 'w').write(json.dumps({"
                "'repository': a.input_repository, 'commit': a.input_commit}))\n",
                encoding="utf-8",
            )

            for token in ("<source-repository>", "<source-repository:commit>"):
                incomplete = run(
                    [
                        sys.executable,
                        str(PYRUN),
                        "scripts/record_repository.py",
                        "--input-repository",
                        token,
                        "--output-json",
                        "data/repository.json",
                    ],
                    cwd=entry,
                )
                self.assertNotEqual(incomplete.returncode, 0)
                self.assertIn("data.git.projection_missing", incomplete.stderr)
                self.assertFalse((entry / "data" / "repository.json").exists())

            completed = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/record_repository.py",
                    "--input-repository",
                    "<source-repository>",
                    "--input-commit",
                    "<source-repository:commit>",
                    "--output-json",
                    "data/repository.json",
                ],
                cwd=entry,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            generated = json.loads(
                (entry / "data" / "repository.json").read_text(encoding="utf-8")
            )
            self.assertEqual(generated, {"repository": str(root), "commit": commit})
            support = execution_for_output(entry, "data/repository.json")
            self.assertEqual(
                support["observed"]["inputs"],
                {
                    "source-repository": {
                        "algorithm": DATA.GIT_COMMIT_ALGORITHM,
                        "digest": commit,
                    }
                },
            )

    def test_rejects_embedded_missing_and_unsafe_member_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            collection = entry / "data" / "collection"
            collection.mkdir()
            (collection / "member.npz").write_bytes(b"member")
            add_directory_input(entry, "collection", collection)
            commands = (
                "label=<input_csv>",
                "<missing>",
                "<collection>/../input.csv",
                "<collection>/missing.npz",
            )
            for argument in commands:
                result = run(
                    [
                        sys.executable,
                        str(PYRUN),
                        "scripts/print_args.py",
                        argument,
                    ],
                    cwd=entry,
                )
                self.assertNotEqual(result.returncode, 0, argument)
                self.assertNotIn("Traceback", result.stderr)

    def test_fingerprint_drift_blocks_execution_without_rewriting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            path = entry / "data.json"
            before = path.read_bytes()
            (entry / "data" / "input.csv").write_text("value\n2\n", encoding="utf-8")

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-inputs",
                    "@1",
                    "--",
                    "scripts/print_args.py",
                    "<input_csv>",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(path.read_bytes(), before)

    def test_rejects_legacy_mixed_parent_and_log_level_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            for path in (
                entry / "data.csv",
                entry.parent / "data.json",
                entry.parent.parent / "data.json",
            ):
                path.write_text("legacy\n", encoding="utf-8")
                result = run(
                    [sys.executable, str(PYRUN), "scripts/print_args.py", "plain"],
                    cwd=entry,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                path.unlink()


class PyrunOutputSupportTests(unittest.TestCase):
    def test_interrupt_waits_for_child_before_removing_scratch(self) -> None:
        for captured in (False, True):
            for ignore_termination in (False, True):
                with self.subTest(captured=captured, ignore=ignore_termination):
                    self._check_interrupted_child(captured, ignore_termination)

    def _check_interrupted_child(
        self, captured: bool, ignore_termination: bool
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            script = entry / "scripts/interruption.py"
            script.write_text(
                "import json, os, signal, sys, time\n"
                "from pathlib import Path\n"
                "ready = Path(sys.argv[1])\n"
                "scratch = Path(os.environ['TMPDIR'])\n"
                "def stopped(signum, frame):\n"
                " assert scratch.is_dir()\n"
                " ready.with_suffix('.stopped').write_text('scratch still present')\n"
                " sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN if "
                "sys.argv[2] == 'ignore' else stopped)\n"
                "ready.write_text(json.dumps([os.getpid(), str(scratch)]))\n"
                "while True: time.sleep(0.1)\n"
            )
            arguments = ["--capture-stdout", "data/run.log"] if captured else []
            arguments += [
                "--other-outputs",
                "@1",
                "--",
                "scripts/interruption.py",
                "data/ready.json",
                "ignore" if ignore_termination else "stop",
            ]
            ready = entry / "data/ready.json"
            child_pid = None
            with subprocess.Popen(
                [
                    sys.executable,
                    str(PYRUN),
                    "--cid",
                    "test-command",
                    *arguments,
                ],
                cwd=entry,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as runner:
                try:
                    deadline = time.monotonic() + 5
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(ready.exists(), "child failed to start")
                    child_pid, scratch = json.loads(ready.read_text())
                    runner.send_signal(signal.SIGINT)
                    self.assertNotEqual(runner.wait(timeout=10), 0)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(child_pid, 0)
                    self.assertFalse(Path(scratch).exists())
                    self.assertEqual(
                        ready.with_suffix(".stopped").exists(), not ignore_termination
                    )
                    self.assertFalse((entry / "pyrun.json").exists())
                finally:
                    if runner.poll() is None:
                        runner.kill()
                        runner.wait(timeout=5)
                    if child_pid is not None:
                        try:
                            os.kill(child_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_nested_execution_passes_absolute_outputs_and_fresh_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            nested = entry / "scripts/nested"
            nested.mkdir()
            (entry / "scripts/paths.py").write_text(
                "import json, os, sys, tempfile\n"
                "from pathlib import Path\n"
                "output = Path(sys.argv[1])\n"
                "assert output.is_absolute()\n"
                "assert Path(sys.argv[2]).is_absolute()\n"
                "scratch = Path(os.environ['TMPDIR'])\n"
                "assert list(scratch.iterdir()) == []\n"
                "with tempfile.NamedTemporaryFile() as handle:\n"
                " assert Path(handle.name).parent == scratch\n"
                "output.write_text(json.dumps([str(scratch), sys.argv[3]]))\n"
                "sys.exit(int(sys.argv[3]))\n"
            )
            paths = []
            for code in ("0", "7", "0"):
                result = run(
                    [
                        sys.executable,
                        str(PYRUN),
                        "--other-outputs",
                        "@1",
                        "--other-inputs",
                        "@2",
                        "--",
                        "scripts/paths.py",
                        "data/paths.json",
                        "<input_csv>",
                        code,
                    ],
                    cwd=nested,
                )
                self.assertEqual(result.returncode, int(code), result.stderr)
                scratch, observed = json.loads((entry / "data/paths.json").read_text())
                self.assertEqual(observed, code)
                self.assertEqual(Path(scratch).parent, Path("/private/tmp"))
                self.assertFalse(Path(scratch).exists())
                paths.append(scratch)
            self.assertEqual(len(set(paths)), len(paths))
            recipe = execution_for_output(entry, "data/paths.json")["recipe"]
            self.assertNotIn("TMPDIR", recipe["environment"])
            self.assertIn("data/paths.json", recipe["parameters"])

    def test_execution_receives_explicit_and_isolated_managed_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/environment.py").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "Path(sys.argv[1]).write_text(json.dumps({name: os.environ[name] "
                "for name in ('MODE', 'MPLCONFIGDIR', 'XDG_CACHE_HOME', "
                "'PYTHONPYCACHEPREFIX')}))\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--env",
                    "MODE=exact",
                    "--other-outputs",
                    "@1",
                    "--",
                    "scripts/environment.py",
                    "data/environment.json",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            observed = json.loads(
                (entry / "data/environment.json").read_text(encoding="utf-8")
            )
            self.assertEqual(observed["MODE"], "exact")
            self.assertNotEqual(
                observed["MPLCONFIGDIR"], os.environ.get("MPLCONFIGDIR")
            )
            self.assertNotEqual(
                observed["XDG_CACHE_HOME"], os.environ.get("XDG_CACHE_HOME")
            )
            for name in ("MPLCONFIGDIR", "XDG_CACHE_HOME", "PYTHONPYCACHEPREFIX"):
                cache = Path(observed[name])
                self.assertEqual(cache.parent.parent, Path("/private/tmp"))
                self.assertFalse(cache.parent.exists())
            record = execution_for_output(entry, "data/environment.json")
            self.assertEqual(record["recipe"]["environment"], {"MODE": "exact"})

    def test_auto_reproduce_policy_does_not_change_execution_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/build_slow.py").write_text(
                "from pathlib import Path\n"
                "import sys\n"
                "Path(sys.argv[2]).write_text(sys.argv[1], encoding='utf-8')\n",
                encoding="utf-8",
            )
            tail = [
                "scripts/build_slow.py",
                "value",
                "data/nonautomatic.txt",
            ]

            ordinary = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "@2",
                    "--",
                    *tail,
                ],
                cwd=entry,
            )
            self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
            identity = next(iter(execution_records(entry)))
            self.assertTrue(execution_records(entry)[identity]["auto_reproduce"])

            marked = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--auto-reproduce=false",
                    "--other-outputs",
                    "@2",
                    "--",
                    *tail,
                ],
                cwd=entry,
            )

            self.assertEqual(marked.returncode, 0, marked.stderr)
            self.assertEqual(set(execution_records(entry)), {identity})
            self.assertFalse(execution_records(entry)[identity]["auto_reproduce"])
            self.assertRegex(
                execution_records(entry)[identity]["last_run_at"],
                r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$",
            )

    def test_overlapping_parameter_member_is_rejected_without_state_loss(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/build_many.py").write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "p=argparse.ArgumentParser()\n"
                "p.add_argument('--output-file', action='append', default=[])\n"
                "a=p.parse_args()\n"
                "for value in a.output_file: Path(value).write_text(value)\n",
                encoding="utf-8",
            )

            outcomes = []
            for outputs in (
                ("data/first.txt", "data/shared.txt"),
                ("data/shared.txt", "data/third.txt"),
            ):
                command = [sys.executable, str(PYRUN), "scripts/build_many.py"]
                for output in outputs:
                    command.extend(("--output-file", output))
                result = run(command, cwd=entry)
                outcomes.append(result)

            self.assertEqual(outcomes[0].returncode, 0, outcomes[0].stderr)
            self.assertNotEqual(outcomes[1].returncode, 0)
            self.assertIn("output_ownership_overlap", outcomes[1].stderr)
            self.assertEqual(
                recorded_outputs(entry), {"data/first.txt", "data/shared.txt"}
            )
            self.assertEqual(len(execution_records(entry)), 1)

    def test_execution_releases_the_stable_entry_and_log_locks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/check_lock.py").write_text(
                """import argparse
import fcntl
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument('--results')
a = p.parse_args()
operations = Path.cwd().parents[1] / '.cache/research-log-operations'
states = []
for name in ('log.lock', 'entry-e001.lock'):
    lock = operations / name
    handle = lock.open('a+b')
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            states.append('locked')
        else:
            states.append('unlocked')
    finally:
        handle.close()
Path(a.results).write_text(','.join(states), encoding='utf-8')
""",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "results",
                    "--",
                    "scripts/check_lock.py",
                    "--results",
                    "data/lock-state.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (entry / "data/lock-state.txt").read_text(encoding="utf-8"),
                "unlocked,unlocked",
            )

    def test_ordinary_role_rejects_material_token_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_entry_runner(entry)
            result = run_pyrun_process(
                entry,
                "--other-parameters",
                "input-label",
                "--capture-stdout",
                "data/ordinary.txt",
                "--",
                "scripts/print_args.py",
                "--input-label",
                "<input_csv>",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires an input or output role", result.stderr)
            self.assertFalse((entry / "data/ordinary.txt").exists())
            self.assertFalse((entry / "pyrun.json").exists())

    def test_shared_input_token_requires_roles_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_entry_runner(entry)
            result = run_pyrun_process(
                entry,
                "--capture-stdout",
                "data/shared.txt",
                "--",
                "scripts/print_args.py",
                "--input",
                "<input_csv>",
                "--config",
                "<input_csv>",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires an input or output role", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse((entry / "data/shared.txt").exists())
            self.assertFalse((entry / "pyrun.json").exists())

    def test_other_roles_publish_support_without_entering_signature(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/build_other.py").write_text(
                """import argparse
p = argparse.ArgumentParser()
p.add_argument('--catalog')
p.add_argument('--results')
a = p.parse_args()
open(a.results, 'wb').write(open(a.catalog, 'rb').read())
""",
                encoding="utf-8",
            )
            command = [
                sys.executable,
                str(PYRUN),
                "--other-inputs",
                "catalog",
                "--other-outputs",
                "results",
                "--",
                "scripts/build_other.py",
                "--catalog",
                "<input_csv>",
                "--results",
                "data/results.csv",
            ]

            result = run(command, cwd=entry)

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/results.csv")
            self.assertEqual(
                record["recipe"]["parameters"],
                ["--catalog", "<input_csv>", "--results", "data/results.csv"],
            )
            self.assertEqual(set(record["observed"]["inputs"]), {"input_csv"})

    def test_other_role_overrides_a_misleading_automatic_role(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/override.py").write_text(
                """import argparse
p = argparse.ArgumentParser()
p.add_argument('--output-source')
p.add_argument('--result')
a = p.parse_args()
open(a.result, 'wb').write(open(a.output_source, 'rb').read())
""",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-inputs",
                    "output-source",
                    "--other-outputs",
                    "result",
                    "--",
                    "scripts/override.py",
                    "--output-source",
                    "<input_csv>",
                    "--result",
                    "data/result.csv",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(recorded_outputs(entry), {"data/result.csv"})

    def test_other_output_can_select_a_positional_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/positional_directory.py").write_text(
                """from pathlib import Path
import sys
target = Path(sys.argv[1])
target.mkdir()
(target / 'result.csv').write_text('value\\n1\\n', encoding='utf-8')
""",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "@1",
                    "--",
                    "scripts/positional_directory.py",
                    "data/results",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/results")
            self.assertEqual(
                record["observed"]["outputs"]["data/results"]["algorithm"],
                "directory-sha256-v1",
            )

    def test_absent_other_output_fails_without_publishing_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "result",
                    "--",
                    "scripts/print_args.py",
                    "--result",
                    "data/absent.csv",
                ],
                cwd=entry,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("declared output is missing", result.stderr)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_ambiguous_output_binding_fails_before_child_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            sentinel = entry / "ran.txt"
            (entry / "scripts/would_run.py").write_text(
                "from pathlib import Path\nPath('ran.txt').write_text('ran')\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "output",
                    "--",
                    "scripts/would_run.py",
                    "--output",
                    "data/result.csv",
                    "--reference",
                    "data/result.csv",
                ],
                cwd=entry,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("pyrun.output.binding_invalid", result.stderr)
            self.assertFalse(sentinel.exists())
            self.assertFalse((entry / "pyrun.json").exists())

    def test_noncanonical_output_alias_executes_and_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/write.py").write_text(
                "from pathlib import Path\n"
                "import sys\n"
                "Path(sys.argv[1]).write_text('result\\n')\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "@1",
                    "--",
                    "scripts/write.py",
                    "./data/result.csv",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/result.csv")
            self.assertEqual(record["recipe"]["parameters"], ["./data/result.csv"])

    def test_other_role_contract_rejects_invalid_forms_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            forms = (
                ["--other-inputs", "catalog", "scripts/print_args.py"],
                ["--other-inputs", "", "--", "scripts/print_args.py"],
                ["--other-inputs", "a, a", "--", "scripts/print_args.py"],
                ["--other-inputs", "a,a", "--", "scripts/print_args.py"],
                [
                    "--other-inputs",
                    "value",
                    "--other-inputs",
                    "other",
                    "--",
                    "scripts/print_args.py",
                    "--value",
                    "<input_csv>",
                    "--other",
                    "<input_csv>",
                ],
                [
                    "--other-inputs",
                    "value",
                    "--other-outputs",
                    "value",
                    "--",
                    "scripts/print_args.py",
                    "--value",
                    "<input_csv>",
                ],
                ["--other-outputs", "missing", "--", "scripts/print_args.py"],
            )
            for arguments in forms:
                with self.subTest(arguments=arguments):
                    result = run([sys.executable, str(PYRUN), *arguments], cwd=entry)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((entry / "pyrun.json").exists())

    def test_success_records_exact_output_support_and_failed_run_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/build.py").write_text(
                """import argparse
p = argparse.ArgumentParser()
p.add_argument('--input-data')
p.add_argument('--output-data')
p.add_argument('--fail', action='store_true')
a = p.parse_args()
if a.fail:
    raise SystemExit(3)
open(a.output_data, 'wb').write(open(a.input_data, 'rb').read())
""",
                encoding="utf-8",
            )
            command = [
                sys.executable,
                str(PYRUN),
                "scripts/build.py",
                "--input-data",
                "<input_csv>",
                "--output-data",
                "data/output.csv",
            ]

            result = run(command, cwd=entry)

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads((entry / "pyrun.json").read_text())
            self.assertEqual(payload["schema"], "research-log-pyrun/v7")
            record = execution_for_output(entry, "data/output.csv")
            self.assertIs(record["exclusive"], False)
            self.assertIs(record["requires_reproduction"], False)
            self.assertEqual(record["recipe"]["script"], "scripts/build.py")
            self.assertEqual(record["recipe"]["parameters"], command[3:])
            self.assertEqual(set(record["observed"]["inputs"]), {"input_csv"})
            self.assertEqual(
                record["observed"]["effective_code"]["algorithm"],
                "python-effective-code-sha256-v1",
            )
            self.assertEqual(
                record["observed"]["outputs"]["data/output.csv"]["digest"],
                digest(entry / "data/output.csv"),
            )

            before = (entry / "pyrun.json").read_bytes()
            failed = run([*command, "--fail"], cwd=entry)
            self.assertEqual(failed.returncode, 3)
            self.assertEqual((entry / "pyrun.json").read_bytes(), before)

    def test_log_relative_script_is_recorded_with_portable_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            log_script = entry.parent.parent / "scripts/build_shared.py"
            log_script.parent.mkdir()
            log_script.write_text(
                "from pathlib import Path\n"
                "Path('data/shared.txt').write_text('shared\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--other-outputs",
                    "@1",
                    "--",
                    "<log>/scripts/build_shared.py",
                    "data/shared.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/shared.txt")
            self.assertEqual(
                record["recipe"]["script"], "<log>/scripts/build_shared.py"
            )

    def test_unsupported_dynamic_import_records_no_fingerprint_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/dynamic_helper.py").write_text(
                "VALUE = 'dynamic'\n", encoding="utf-8"
            )
            (entry / "scripts/build_code.py").write_text(
                "import importlib\n"
                "from pathlib import Path\n"
                "dynamic = importlib.import_module('dynamic_helper')\n"
                "Path('data/code.txt').write_text(dynamic.VALUE)\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/build_code.py",
                    "--output-data",
                    "data/code.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/code.txt")
            self.assertIsNone(record["observed"]["effective_code"])
            self.assertEqual(result.stderr, "")

    def test_failed_run_retains_prior_effective_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            helper = entry / "scripts/helper.py"
            helper.write_text("VALUE = 'current'\n", encoding="utf-8")
            (entry / "scripts/build_transition.py").write_text(
                "from pathlib import Path\n"
                "import helper\n"
                "if Path('fail.flag').exists():\n    raise SystemExit(3)\n"
                "Path('data/transition.txt').write_text(helper.VALUE)\n",
                encoding="utf-8",
            )
            command = [
                sys.executable,
                str(PYRUN),
                "scripts/build_transition.py",
                "--output-data",
                "data/transition.txt",
            ]
            first = run(command, cwd=entry)
            self.assertEqual(first.returncode, 0, first.stderr)
            before = (entry / "pyrun.json").read_bytes()
            (entry / "fail.flag").write_text("fail\n", encoding="utf-8")

            failed = run(command, cwd=entry)

            self.assertEqual(failed.returncode, 3)
            self.assertEqual((entry / "pyrun.json").read_bytes(), before)

    def test_import_path_mutation_records_no_fingerprint_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            log = entry.parents[1]
            sibling = log / "entries/2026-05-02-e002-sibling"
            sibling.mkdir()
            (log / "shared_helper.py").write_text("VALUE = 'shared'\n")
            (sibling / "sibling_helper.py").write_text("VALUE = 'sibling'\n")
            storage = root / "relocated"
            storage.mkdir()
            (storage / "linked_helper.py").write_text("VALUE = 'linked'\n")
            (log / "linked").symlink_to(storage, target_is_directory=True)
            (entry / "scripts/build_scoped.py").write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "log = Path.cwd().parents[1]\n"
                "sys.path.insert(0, str(log))\n"
                "import shared_helper\n"
                f"sys.path.insert(0, str(log / 'entries/{sibling.name}'))\n"
                "import sibling_helper\n"
                "sys.path.insert(0, str(log / 'linked'))\n"
                "import linked_helper\n"
                "Path('data/scoped.txt').write_text("
                "shared_helper.VALUE + sibling_helper.VALUE + linked_helper.VALUE)\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/build_scoped.py",
                    "--output-data",
                    "data/scoped.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            observed = execution_for_output(entry, "data/scoped.txt")["observed"]
            self.assertIsNone(observed["effective_code"])
            self.assertEqual(result.stderr, "")

    def test_static_python_child_participates_in_effective_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/child_helper.py").write_text(
                "VALUE = 'child'\n", encoding="utf-8"
            )
            (entry / "scripts/child.py").write_text(
                "import child_helper\n", encoding="utf-8"
            )
            (entry / "scripts/build_children.py").write_text(
                "import subprocess, sys\n"
                "from pathlib import Path\n"
                "subprocess.run([sys.executable, 'scripts/child.py'], check=True)\n"
                "Path('data/children.txt').write_text('done')\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/build_children.py",
                    "--output-data",
                    "data/children.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            first = execution_for_output(entry, "data/children.txt")["observed"][
                "effective_code"
            ]
            self.assertIsNotNone(first)
            (entry / "scripts/child_helper.py").write_text(
                "VALUE = 'changed'\n", encoding="utf-8"
            )
            rerun = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/build_children.py",
                    "--output-data",
                    "data/children.txt",
                ],
                cwd=entry,
            )
            self.assertEqual(rerun.returncode, 0, rerun.stderr)
            second = execution_for_output(entry, "data/children.txt")["observed"][
                "effective_code"
            ]
            self.assertNotEqual(first, second)

    def test_preserves_imported_package_resource_access(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            entry = make_entry(root)
            package = entry / "scripts" / "resource_package"
            package.mkdir()
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "payload.txt").write_text("resource\n", encoding="utf-8")
            (entry / "scripts" / "read_resource.py").write_text(
                "from importlib.resources import files\n"
                "from pathlib import Path\n"
                "resource = files('resource_package').joinpath('payload.txt')\n"
                "value = resource.read_text()\n"
                "Path('data/resource.txt').write_text(value)\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/read_resource.py",
                    "--output-file",
                    "data/resource.txt",
                ],
                entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (entry / "data" / "resource.txt").read_text(encoding="utf-8"),
                "resource\n",
            )

    def test_spawn_and_fork_runs_record_effective_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/process_helper.py").write_text(
                "VALUE = 'process'\n", encoding="utf-8"
            )
            (entry / "scripts/process_worker.py").write_text(
                "def load():\n    import process_helper\n",
                encoding="utf-8",
            )
            (entry / "scripts/build_process.py").write_text(
                "import multiprocessing\n"
                "import sys\n"
                "from pathlib import Path\n"
                "from process_worker import load\n"
                "if __name__ == '__main__':\n"
                "    process = multiprocessing.get_context(sys.argv[1]).Process("
                "target=load)\n"
                "    process.start(); process.join()\n"
                "    if process.exitcode:\n        raise SystemExit(process.exitcode)\n"
                "    Path(sys.argv[2]).write_text('done')\n",
                encoding="utf-8",
            )
            methods = set(__import__("multiprocessing").get_all_start_methods())
            for method in ("spawn", "fork"):
                if method not in methods:
                    continue
                with self.subTest(method=method):
                    output = f"data/{method}.txt"
                    result = run(
                        [
                            sys.executable,
                            str(PYRUN),
                            "--other-outputs",
                            "@2",
                            "--",
                            "scripts/build_process.py",
                            method,
                            output,
                        ],
                        cwd=entry,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    effective_code = execution_for_output(entry, output)["observed"][
                        "effective_code"
                    ]
                    self.assertEqual(
                        effective_code["algorithm"],
                        "python-effective-code-sha256-v1",
                    )

    def test_changed_static_helper_publishes_no_support(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            helper = entry / "scripts/changing_helper.py"
            helper.write_text("VALUE = 'before'\n", encoding="utf-8")
            (entry / "scripts/change_code.py").write_text(
                "from pathlib import Path\n"
                "import changing_helper\n"
                "Path('data/changed.txt').write_text('done')\n"
                "Path('scripts/changing_helper.py').write_text("
                "\"VALUE = 'after'\\n\")\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/change_code.py",
                    "--output-data",
                    "data/changed.txt",
                ],
                cwd=entry,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("effective code changed during execution", result.stderr)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_process_exit_without_normal_shutdown_can_publish(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/skip_shutdown.py").write_text(
                "import os\n"
                "from pathlib import Path\n"
                "Path('data/skip.txt').write_text('done')\n"
                "os._exit(0)\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/skip_shutdown.py",
                    "--output-data",
                    "data/skip.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((entry / "pyrun.json").exists())

    def test_project_code_outside_the_current_log_participates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            project_scripts = root / "project_scripts"
            project_scripts.mkdir()
            helper = project_scripts / "project_helper.py"
            helper.write_text("VALUE = 'project'\n")
            script = project_scripts / "build_external.py"
            script.write_text(
                "from pathlib import Path\n"
                "import project_helper\n"
                "Path('data/external.txt').write_text(project_helper.VALUE)\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "<project>/project_scripts/build_external.py",
                    "--output-data",
                    "data/external.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/external.txt")
            before = record["observed"]["effective_code"]
            self.assertIsNotNone(before)
            helper.write_text("VALUE = 'changed'\n")
            rerun = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "<project>/project_scripts/build_external.py",
                    "--output-data",
                    "data/external.txt",
                ],
                cwd=entry,
            )
            self.assertEqual(rerun.returncode, 0, rerun.stderr)
            after = execution_for_output(entry, "data/external.txt")["observed"][
                "effective_code"
            ]
            self.assertNotEqual(before, after)

    def test_explicit_pythonpath_records_no_fingerprint_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            startup = root / "startup"
            startup.mkdir()
            marker = root / "sitecustomize-loaded.txt"
            (startup / "sitecustomize.py").write_text(
                "import os\n"
                "from pathlib import Path\n"
                "Path(os.environ['SITE_MARKER']).write_text('loaded')\n",
                encoding="utf-8",
            )
            (entry / "scripts/check_sitecustomize.py").write_text(
                "import sitecustomize\n"
                "from pathlib import Path\n"
                "Path('data/site.txt').write_text(sitecustomize.__file__)\n",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--env",
                    f"PYTHONPATH={startup}",
                    "--env",
                    f"SITE_MARKER={marker}",
                    "--",
                    "scripts/check_sitecustomize.py",
                    "--output-data",
                    "data/site.txt",
                ],
                cwd=entry,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertIsNone(
                execution_for_output(entry, "data/site.txt")["observed"][
                    "effective_code"
                ]
            )
            self.assertEqual(marker.read_text(), "loaded")
            self.assertEqual(
                Path((entry / "data/site.txt").read_text()).resolve(),
                (startup / "sitecustomize.py").resolve(),
            )

    def test_success_records_directory_output_support(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/build_directory.py").write_text(
                """import argparse
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument('--output-dir')
a = p.parse_args()
target = Path(a.output_dir)
target.mkdir()
(target / 'result.csv').write_text('value\\n1\\n', encoding='utf-8')
""",
                encoding="utf-8",
            )
            command = [
                sys.executable,
                str(PYRUN),
                "scripts/build_directory.py",
                "--output-dir",
                "data/trials",
            ]

            result = run(command, cwd=entry)

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "data/trials")
            self.assertIs(record["requires_reproduction"], False)
            self.assertEqual(
                record["observed"]["outputs"]["data/trials"]["algorithm"],
                "directory-sha256-v1",
            )
            self.assertEqual(record["recipe"]["parameters"], command[3:])

    def test_success_records_portable_project_file_and_directory_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/build_project.py").write_text(
                """import argparse
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument('--output-file')
p.add_argument('--output-dir')
a = p.parse_args()
file = Path(a.output_file)
file.parent.mkdir(parents=True, exist_ok=True)
file.write_text('value\\n1\\n', encoding='utf-8')
target = Path(a.output_dir)
target.mkdir(parents=True)
(target / 'member.csv').write_text('value\\n2\\n', encoding='utf-8')
""",
                encoding="utf-8",
            )
            command = [
                sys.executable,
                str(PYRUN),
                "scripts/build_project.py",
                "--output-file",
                "<project>/artifacts/result.csv",
                "--output-dir",
                "<project>/artifacts/trials",
            ]

            result = run(command, cwd=entry)

            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, "<project>/artifacts/result.csv")
            self.assertEqual(
                record["observed"]["outputs"]["<project>/artifacts/result.csv"][
                    "algorithm"
                ],
                "sha256",
            )
            self.assertEqual(
                record["observed"]["outputs"]["<project>/artifacts/trials"][
                    "algorithm"
                ],
                "directory-sha256-v1",
            )
            self.assertEqual(record["recipe"]["parameters"], command[3:])

    def test_cross_entry_external_storage_records_directory_and_capture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            project = parent / "project"
            project.mkdir()
            root = make_repo(project)
            entry = make_entry(root, with_data=False)
            owner = entry.parent / "2030-01-01-e008-owner"
            owner.mkdir()
            external = parent / "Data/log/e008/data"
            external.mkdir(parents=True)
            storage = root / "output/logs/log"
            storage.parent.mkdir(parents=True)
            storage.symlink_to(external.parent.parent, target_is_directory=True)
            (owner / "data").symlink_to(storage / "e008/data", target_is_directory=True)
            (entry / "scripts/build_external.py").write_text(
                "import argparse\nfrom pathlib import Path\n"
                "p = argparse.ArgumentParser()\np.add_argument('--output-dir')\n"
                "target = Path(p.parse_args().output_dir)\n"
                "target.mkdir()\n(target / 'result.csv').write_text('value\\n1\\n')\n"
                "print('completed')\n"
            )
            output = "<project>/output/logs/log/e008/data/results"
            capture = "<project>/output/logs/log/e008/data/stdout.log"
            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--capture-stdout",
                    capture,
                    "--",
                    "scripts/build_external.py",
                    "--output-dir",
                    output,
                ],
                cwd=entry,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            record = execution_for_output(entry, output)
            self.assertEqual(
                record["recipe"]["outputs"], {output: "directory", capture: "file"}
            )
            self.assertFalse(record["requires_reproduction"])
            self.assertEqual(set(record["observed"]["outputs"]), {output, capture})
            self.assertEqual((external / "stdout.log").read_text(), "completed\n")
            self.assertEqual(
                (external / "results/result.csv").read_text(), "value\n1\n"
            )

    def test_project_outputs_reject_nonportable_and_escaping_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            root = make_repo(root)
            entry = make_entry(root)
            outside = Path(directory) / "outside"
            outside.mkdir()
            (root / "escaped").symlink_to(outside, target_is_directory=True)
            (root / "aliased").symlink_to(root / "artifacts", target_is_directory=True)
            invalid = (
                str(root / "absolute.csv"),
                str(outside / "outside.csv"),
                "../../outside.csv",
                "<project>",
                "<project>/../outside.csv",
                "<project>//outside.csv",
                "<project>/escaped/outside.csv",
                "<project>/aliased/outside.csv",
            )

            for target in invalid:
                with self.subTest(target=target):
                    result = run(
                        [
                            sys.executable,
                            str(PYRUN),
                            "scripts/print_args.py",
                            "--output-data",
                            target,
                        ],
                        cwd=entry,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((entry / "pyrun.json").exists())

    def test_duplicate_entry_and_project_spellings_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            project_spelling = (
                "<project>/" + (entry / "data/output.csv").relative_to(root).as_posix()
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/print_args.py",
                    "--output-data",
                    "data/output.csv",
                    "--output-data",
                    project_spelling,
                ],
                cwd=entry,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate output target", result.stderr)

    def test_input_change_during_execution_publishes_no_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/mutate_input.py").write_text(
                """import argparse
p = argparse.ArgumentParser()
p.add_argument('--input-data')
p.add_argument('--output-data')
a = p.parse_args()
content = open(a.input_data, 'rb').read()
open(a.output_data, 'wb').write(content)
open(a.input_data, 'wb').write(b'value\\n2\\n')
""",
                encoding="utf-8",
            )

            result = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "scripts/mutate_input.py",
                    "--input-data",
                    "<input_csv>",
                    "--output-data",
                    "data/output.csv",
                ],
                cwd=entry,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("changed during execution", result.stderr)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_capture_options_mirror_and_record_stream_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            (entry / "scripts/streams.py").write_text(
                "import sys\nprint('out')\nprint('err', file=sys.stderr)\n",
                encoding="utf-8",
            )

            separate = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--cid",
                    "test-command",
                    "--capture-stdout",
                    "data/out.log",
                    "--capture-stderr",
                    "data/err.log",
                    "--",
                    "scripts/streams.py",
                ],
                cwd=entry,
            )

            self.assertEqual(separate.returncode, 0, separate.stderr)
            self.assertEqual(separate.stdout, "out\n")
            self.assertEqual(separate.stderr, "err\n")
            self.assertEqual((entry / "data/out.log").read_text(), "out\n")
            self.assertEqual((entry / "data/err.log").read_text(), "err\n")
            self.assertEqual(recorded_outputs(entry), {"data/err.log", "data/out.log"})
            self.assertEqual(
                execution_for_output(entry, "data/out.log")["recipe"]["parameters"],
                [
                    "--capture-stdout",
                    "data/out.log",
                    "--capture-stderr",
                    "data/err.log",
                    "--",
                ],
            )

            combined = run(
                [
                    sys.executable,
                    str(PYRUN),
                    "--capture-stdout-stderr",
                    "data/combined.log",
                    "--",
                    "scripts/streams.py",
                ],
                cwd=entry,
            )
            self.assertEqual(combined.returncode, 0, combined.stderr)
            self.assertIn("out\n", combined.stdout)
            self.assertIn("err\n", combined.stdout)
            self.assertEqual((entry / "data/combined.log").read_text(), combined.stdout)
            self.assertEqual(
                execution_for_output(entry, "data/combined.log")["recipe"][
                    "parameters"
                ],
                [
                    "--capture-stdout-stderr",
                    "data/combined.log",
                    "--",
                ],
            )

    def test_capture_contract_rejects_ambiguous_forms_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            forms = (
                ["--capture-stdout", "data/a.log", "scripts/print_args.py"],
                [
                    "--capture-stdout",
                    "data/a.log",
                    "--capture-stdout",
                    "data/b.log",
                    "--",
                    "scripts/print_args.py",
                ],
                [
                    "--capture-stdout",
                    "data/a.log",
                    "--capture-stderr",
                    "data/a.log",
                    "--",
                    "scripts/print_args.py",
                ],
                [
                    "--capture-stdout-stderr",
                    "data/a.log",
                    "--capture-stderr",
                    "data/b.log",
                    "--",
                    "scripts/print_args.py",
                ],
            )
            for arguments in forms:
                with self.subTest(arguments=arguments):
                    result = run([sys.executable, str(PYRUN), *arguments], cwd=entry)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((entry / "pyrun.json").exists())

    def test_closed_mirror_does_not_stop_capture_or_deadlock_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            byte_count = 8 * 1024 * 1024
            (entry / "scripts/large_stdout.py").write_text(
                f"import sys\nsys.stdout.buffer.write(b'x' * {byte_count})\n",
                encoding="utf-8",
            )
            install_entry_runner(entry)
            result = run_pyrun_with_closed_stdout(
                entry,
                "--cid",
                "test-command",
                "--capture-stdout",
                "data/run.log",
                "--",
                "scripts/large_stdout.py",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("stream mirror unavailable", result.stderr)
            self.assertEqual((entry / "data/run.log").stat().st_size, byte_count)
            self.assertTrue((entry / "pyrun.json").exists())

    def test_malformed_json_blocks_execution_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            path = entry / "data.json"
            path.write_text('{"schema":"x","schema":"y"}', encoding="utf-8")
            before = path.read_bytes()
            result = run(
                [sys.executable, str(PYRUN), "scripts/print_args.py", "plain"],
                cwd=entry,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_bytes(), before)

    def test_legacy_execution_state_blocks_execution_before_cutover(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            legacy = entry / "pyrun-outputs.json"
            legacy.write_text("{}\n", encoding="utf-8")
            script = entry / "scripts/write.py"
            script.write_text(
                "from pathlib import Path\nPath('data/ran.txt').write_text('ran')\n",
                encoding="utf-8",
            )

            result = run([sys.executable, str(PYRUN), "scripts/write.py"], cwd=entry)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires execution-state migration", result.stderr)
            self.assertFalse((entry / "data/ran.txt").exists())
            self.assertEqual(legacy.read_text(encoding="utf-8"), "{}\n")


class PyrunRuntimeTests(unittest.TestCase):
    def test_direct_launcher_bootstraps_before_loading_existing_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_entry_runner(entry)
            conda_python = install_project_python(root)
            (entry / "scripts/record_executable.py").write_text(
                "import argparse, sys\n"
                "from pathlib import Path\n"
                "p=argparse.ArgumentParser()\n"
                "p.add_argument('--output-data'); a=p.parse_args()\n"
                "Path(a.output_data).write_text(sys.executable, encoding='utf-8')\n",
                encoding="utf-8",
            )
            broken_bin = root / "broken-bin"
            broken_bin.mkdir()
            broken_python = broken_bin / "python3"
            broken_python.write_text("#!/bin/sh\nexit 91\n", encoding="utf-8")
            broken_python.chmod(0o755)
            inherited_path = os.environ.get("PATH", "")
            arguments = (
                "scripts/record_executable.py",
                "--output-data",
                "data/runner.txt",
            )

            unactivated = run_pyrun_process(
                entry,
                *arguments,
                environment_updates={
                    "PATH": os.pathsep.join((str(broken_bin), inherited_path))
                },
            )

            self.assertEqual(unactivated.returncode, 0, unactivated.stderr)
            self.assertEqual(
                (entry / "data/runner.txt").read_text(encoding="utf-8"),
                str(conda_python),
            )
            before = execution_records(entry)
            (execution_id,) = before

            activated = run_pyrun_process(
                entry,
                *arguments,
                environment_updates={
                    "CONDA_PREFIX": str(root / ".conda"),
                    "PATH": os.pathsep.join((str(conda_python.parent), inherited_path)),
                },
            )

            self.assertEqual(activated.returncode, 0, activated.stderr)
            after = execution_records(entry)
            self.assertEqual(tuple(after), (execution_id,))
            self.assertEqual(
                after[execution_id]["recipe"], before[execution_id]["recipe"]
            )

    def test_direct_launcher_recognizes_git_worktree_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            repository = temporary / "repository"
            repository.mkdir()
            make_repo(repository)
            commit_source(repository)
            root = (temporary / "worktree").resolve()
            subprocess.run(
                ["git", "worktree", "add", "--detach", str(root), "HEAD"],
                cwd=repository,
                check=True,
                capture_output=True,
            )
            self.assertTrue((root / ".git").is_file())
            entry = make_entry(root)
            install_entry_runner(entry)
            conda_python = install_project_python(root)
            broken_bin = root / "broken-bin"
            broken_bin.mkdir()
            broken_python = broken_bin / "python3"
            broken_python.write_text("#!/bin/sh\nexit 91\n", encoding="utf-8")
            broken_python.chmod(0o755)

            result = run_pyrun_process(
                entry,
                "scripts/print_executable.py",
                environment_updates={
                    "PATH": os.pathsep.join(
                        (str(broken_bin), os.environ.get("PATH", ""))
                    )
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(conda_python))

    def test_direct_launcher_falls_back_to_caller_python3(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_entry_runner(entry)
            caller_bin = root / "caller-bin"
            caller_bin.mkdir()
            caller_python = caller_bin / "python3"
            caller_python.symlink_to(Path(sys.executable))

            result = run_pyrun_process(
                entry,
                "scripts/print_executable.py",
                environment_updates={
                    "PATH": os.pathsep.join(
                        (str(caller_bin), os.environ.get("PATH", ""))
                    )
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                Path(result.stdout.strip()).resolve(), Path(sys.executable).resolve()
            )

    def test_direct_launcher_rejects_unusable_project_python(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_entry_runner(entry)
            conda_python = root / ".conda" / "bin" / "python"
            conda_python.parent.mkdir(parents=True)
            conda_python.write_text("not executable\n", encoding="utf-8")

            result = run_pyrun_process(entry, "scripts/print_executable.py")

            self.assertEqual(result.returncode, 2)
            self.assertEqual(
                result.stderr,
                f"pyrun: project Python is not executable: {conda_python}\n",
            )
            self.assertNotIn("Traceback", result.stderr)

    def test_direct_launcher_reports_missing_fallback_python(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_entry_runner(entry)
            empty_bin = root / "empty-bin"
            empty_bin.mkdir()

            result = run_pyrun_process(
                entry,
                "scripts/print_executable.py",
                environment_updates={"PATH": str(empty_bin)},
            )

            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stderr, "pyrun: supported python3 is unavailable\n")
            self.assertNotIn("Traceback", result.stderr)

    def test_direct_launcher_reports_missing_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = root / "pyrun"
            runner.symlink_to(PYRUN)

            result = run_pyrun_process(root)

            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stderr, "pyrun: could not resolve project root\n")
            self.assertNotIn("Traceback", result.stderr)

    def test_uses_project_conda_python_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            conda_python = root / ".conda" / "bin" / "python"
            conda_python.parent.mkdir(parents=True)
            conda_python.symlink_to(Path(sys.executable))
            result = run(
                [sys.executable, str(PYRUN), "scripts/print_executable.py"], cwd=entry
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(conda_python))

    def test_uses_runner_python_without_project_conda(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            result = run(
                [sys.executable, str(PYRUN), "scripts/print_executable.py"], cwd=entry
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                Path(result.stdout.strip()).resolve(), Path(sys.executable).resolve()
            )

    def test_rejects_theme_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            result = run(
                [sys.executable, str(PYRUN), "scripts/print_args.py", "<theme>"],
                cwd=entry,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("<theme> is no longer supported", result.stderr)


class PyrunRecoveryTests(unittest.TestCase):
    def test_zero_exit_with_lingering_child_recovers_without_rerunning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_project_python(root)
            install_entry_runner(entry)
            release = root / "release-child"
            (entry / "scripts/launch.py").write_text(
                "import pathlib, subprocess, sys, time\n"
                "bundle = pathlib.Path(sys.argv[1])\n"
                "bundle.mkdir(parents=True)\n"
                "(bundle / 'count.txt').write_text('1')\n"
                "(bundle / 'result.txt').write_text('partial')\n"
                "print('launcher finished', flush=True)\n"
                "subprocess.Popen(\n"
                "    [sys.executable,\n"
                "     str(pathlib.Path(__file__).with_name('finish.py')),\n"
                "     str(bundle / 'result.txt'), sys.argv[2],\n"
                "     str(bundle / 'ready.txt')],\n"
                "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                ")\n"
                "while not (bundle / 'ready.txt').exists(): time.sleep(0.02)\n",
                encoding="utf-8",
            )
            (entry / "scripts/finish.py").write_text(
                "import pathlib, sys, time\n"
                "pathlib.Path(sys.argv[3]).write_text('ready')\n"
                "deadline = time.monotonic() + 15\n"
                "while not pathlib.Path(sys.argv[2]).exists():\n"
                "    if time.monotonic() > deadline: sys.exit(1)\n"
                "    time.sleep(0.02)\n"
                "pathlib.Path(sys.argv[1]).write_text('complete')\n",
                encoding="utf-8",
            )

            failed = run_pyrun_process(
                entry,
                "--cid",
                "recoverable",
                "--other-outputs",
                "@1",
                "--capture-stdout",
                "data/stdout.log",
                "--other-inputs",
                "config",
                "--",
                "scripts/launch.py",
                "data/bundle",
                str(release),
                "--config",
                "<input_csv>",
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("worker descendants remain active", failed.stderr)
            reservations = list(
                (root / ".cache/research-log-operations").glob(
                    "ordinary-execution-*.json"
                )
            )
            self.assertEqual(len(reservations), 1)
            record = json.loads(reservations[0].read_text(encoding="utf-8"))
            self.assertIn(
                (entry / "data/input.csv").resolve().as_posix(), record["reads"]
            )
            worker_pid = record["worker_pid"]
            identity = record["identity"]
            candidate = reservations[0].with_name(
                f"ordinary-completion-{identity}.json"
            )
            try:
                self.assertTrue(candidate.is_file())
                self.assertFalse((entry / "pyrun.json").exists())
                active = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(active.returncode, 0)
                self.assertIn("worker to finish", active.stderr)
                unknown = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        "0" * 32,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(unknown.returncode, 0)
                self.assertIn("was not found; use the exact UUID", unknown.stderr)
                self.assertFalse((entry / "pyrun.json").exists())
                other_entry = root / "log/entries/2026-05-02-e002-other"
                other_entry.mkdir()
                install_entry_runner(other_entry)
                wrong_entry = run(
                    [
                        "/bin/sh",
                        str(other_entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=other_entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(wrong_entry.returncode, 0)
                self.assertIn("does not belong to entry", wrong_entry.stderr)
                release.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 10
                while True:
                    try:
                        os.killpg(worker_pid, 0)
                    except ProcessLookupError:
                        break
                    if time.monotonic() > deadline:
                        self.fail("controlled child did not finish")
                    time.sleep(0.02)
                self.assertEqual(
                    (entry / "data/bundle/result.txt").read_text(encoding="utf-8"),
                    "complete",
                )
                bundle = entry / "data/bundle"
                held = entry / "data/bundle-held"
                bundle.rename(held)
                missing = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(missing.returncode, 0)
                self.assertFalse((entry / "pyrun.json").exists())
                held.rename(bundle)
                capture = entry / "data/stdout.log"
                held_capture = entry / "data/stdout-held.log"
                capture.rename(held_capture)
                missing_capture = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(missing_capture.returncode, 0)
                held_capture.rename(capture)
                capture.rename(held_capture)
                capture.mkdir()
                wrong_kind = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(wrong_kind.returncode, 0)
                capture.rmdir()
                held_capture.rename(capture)
                command_markdown = entry / "e001.md"
                command_markdown.write_text(
                    "## Trial\n\n`Steps:`\n\n```bash\n"
                    "./pyrun --cid recoverable -- scripts/launch.py\n```\n"
                    "\n`Results:`\n\nChanged.\n",
                    encoding="utf-8",
                )
                self.assertTrue(
                    PYRUN_MODULE._command_markdown(
                        PYRUN_MODULE.EntryContext(
                            PYRUN_MODULE.LogContext(root / "log.md", root / "log"),
                            "e001",
                            entry,
                        ),
                        root,
                        "recoverable",
                    )
                )
                changed_command = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(changed_command.returncode, 0)
                self.assertIn("authority changed", changed_command.stderr)
                command_markdown.unlink()
                script = entry / "scripts/launch.py"
                original_script = script.read_bytes()
                script.write_bytes(original_script + b"# changed\n")
                changed_script = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertNotEqual(changed_script.returncode, 0)
                self.assertIn("script bytes changed", changed_script.stderr)
                script.write_bytes(original_script)
                (entry / "scripts/disjoint.py").write_text(
                    "import pathlib, sys\n"
                    "pathlib.Path(sys.argv[1]).write_text('independent')\n",
                    encoding="utf-8",
                )
                disjoint = run_pyrun_process(
                    entry,
                    "--cid",
                    "independent",
                    "--other-outputs",
                    "@1",
                    "--",
                    "scripts/disjoint.py",
                    "data/independent.txt",
                )
                self.assertEqual(disjoint.returncode, 0, disjoint.stderr)
                conflicting = run_pyrun_process(
                    entry,
                    "--cid",
                    "conflicting",
                    "--other-outputs",
                    "@1",
                    "--",
                    "scripts/disjoint.py",
                    "data/bundle/overwrite.txt",
                )
                self.assertNotEqual(conflicting.returncode, 0)
                self.assertIn("artifact.reservation.conflict", conflicting.stderr)
                conflicting_input = run_pyrun_process(
                    entry,
                    "--cid",
                    "conflicting-input",
                    "--other-outputs",
                    "@1",
                    "--",
                    "scripts/disjoint.py",
                    "data/input.csv",
                )
                self.assertNotEqual(conflicting_input.returncode, 0)
                self.assertIn("artifact.reservation.conflict", conflicting_input.stderr)
                other_state = (entry / "pyrun.json").read_bytes()
                context = PYRUN_MODULE.EntryContext(
                    PYRUN_MODULE.LogContext(root / "log.md", root / "log"),
                    "e001",
                    entry,
                )
                with mock.patch.object(
                    PYRUN_MODULE, "_state_digest", return_value="f" * 64
                ):
                    with self.assertRaisesRegex(
                        PYRUN_MODULE.RecoveryCandidateError,
                        "execution state changed",
                    ):
                        PYRUN_MODULE._recover(
                            [
                                str(entry / "pyrun"),
                                "recover",
                                "--reservation",
                                identity,
                                "--dry-run",
                            ],
                            root,
                            entry,
                            context,
                        )
                before = (candidate.read_bytes(), reservations[0].read_bytes())
                preview = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                        "--dry-run",
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertEqual((entry / "pyrun.json").read_bytes(), other_state)
                self.assertEqual(
                    (candidate.read_bytes(), reservations[0].read_bytes()), before
                )
                recover_argv = [
                    str(entry / "pyrun"),
                    "recover",
                    "--reservation",
                    identity,
                ]
                original_capture = capture.read_bytes()

                def change_capture(_interval):
                    capture.write_text("changed after first observation")

                with mock.patch.object(
                    PYRUN_MODULE.time, "sleep", side_effect=change_capture
                ):
                    with self.assertRaisesRegex(
                        PYRUN_MODULE.RecoveryCandidateError, "changed while checking"
                    ):
                        PYRUN_MODULE._recover(recover_argv, root, entry, context)
                capture.write_bytes(original_capture)
                self.assertEqual((entry / "pyrun.json").read_bytes(), other_state)
                with mock.patch.object(
                    PYRUN_MODULE,
                    "publish_execution_locked",
                    side_effect=OSError("simulated publication failure"),
                ):
                    with self.assertRaisesRegex(OSError, "publication failure"):
                        PYRUN_MODULE._recover(recover_argv, root, entry, context)
                self.assertEqual((entry / "pyrun.json").read_bytes(), other_state)
                self.assertTrue(candidate.exists())
                original_unlink = Path.unlink
                failed_cleanup = False

                def fail_candidate_unlink(path, *args, **kwargs):
                    nonlocal failed_cleanup
                    if path == candidate and not failed_cleanup:
                        failed_cleanup = True
                        raise OSError("simulated second-unlink failure")
                    return original_unlink(path, *args, **kwargs)

                with mock.patch.object(Path, "unlink", new=fail_candidate_unlink):
                    with self.assertRaisesRegex(
                        PYRUN_MODULE.RecoveryCandidateError,
                        "published, but reservation cleanup failed; retry",
                    ):
                        PYRUN_MODULE._recover(recover_argv, root, entry, context)
                self.assertTrue((entry / "pyrun.json").exists())
                self.assertTrue(candidate.exists())
                self.assertFalse(reservations[0].exists())
                orphan_before = (
                    candidate.read_bytes(),
                    (entry / "pyrun.json").read_bytes(),
                )
                orphan_preview = run(
                    [*recover_argv, "--dry-run"],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertEqual(orphan_preview.returncode, 0, orphan_preview.stderr)
                self.assertEqual(
                    (candidate.read_bytes(), (entry / "pyrun.json").read_bytes()),
                    orphan_before,
                )
                recovered = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        identity,
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                self.assertIn("already published", recovered.stdout)
                execution = next(
                    iter(
                        json.loads((entry / "pyrun.json").read_text())["commands"][
                            "recoverable"
                        ]["executions"].values()
                    )
                )
                self.assertIn("agent-confirmed-recovery", execution["runner"])
                decoded = PYRUN_MODULE.load_pyrun_state(
                    entry / "pyrun.json", entry_root=entry, project_root=root
                )
                self.assertEqual(
                    decoded.commands["recoverable"]
                    .executions[next(iter(decoded.commands["recoverable"].executions))]
                    .runner,
                    PYRUN_MODULE.PYRUN_RECOVERY_RUNNER,
                )
                self.assertEqual(
                    (entry / "data/bundle/count.txt").read_text(encoding="utf-8"),
                    "1",
                )
                self.assertFalse(candidate.exists())
                self.assertFalse(reservations[0].exists())
            finally:
                release.write_text("go", encoding="utf-8")

    def test_late_created_directory_kind_is_resolved_during_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_project_python(root)
            install_entry_runner(entry)
            release = root / "release-late"
            ready = root / "ready-late"
            (entry / "scripts/launch_late.py").write_text(
                "import pathlib, subprocess, sys, time\n"
                "pathlib.Path(sys.argv[1]).write_text('provisional')\n"
                "subprocess.Popen(\n"
                "    [sys.executable,\n"
                "     str(pathlib.Path(__file__).with_name('finish_late.py')),\n"
                "     sys.argv[1], sys.argv[2], sys.argv[3]],\n"
                "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                ")\n"
                "while not pathlib.Path(sys.argv[3]).exists(): time.sleep(0.02)\n",
                encoding="utf-8",
            )
            (entry / "scripts/finish_late.py").write_text(
                "import pathlib, sys, time\n"
                "pathlib.Path(sys.argv[3]).write_text('ready')\n"
                "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
                "output = pathlib.Path(sys.argv[1])\n"
                "output.unlink()\n"
                "output.mkdir()\n"
                "(output / 'result.txt').write_text('complete')\n",
                encoding="utf-8",
            )
            failed = run_pyrun_process(
                entry,
                "--cid",
                "late-directory",
                "--other-outputs",
                "@1",
                "--",
                "scripts/launch_late.py",
                "data/late",
                str(release),
                str(ready),
            )
            self.assertNotEqual(failed.returncode, 0)
            reservation = next(
                (root / ".cache/research-log-operations").glob(
                    "ordinary-execution-*.json"
                )
            )
            record = json.loads(reservation.read_text(encoding="utf-8"))
            candidate = reservation.with_name(
                f"ordinary-completion-{record['identity']}.json"
            )
            self.assertIsNone(
                json.loads(candidate.read_text(encoding="utf-8"))["recipe"]["outputs"][
                    "data/late"
                ]
            )
            try:
                release.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 10
                while True:
                    try:
                        os.killpg(record["worker_pid"], 0)
                    except ProcessLookupError:
                        break
                    if time.monotonic() > deadline:
                        self.fail("late directory writer did not finish")
                    time.sleep(0.02)
                recovered = run(
                    [
                        "/bin/sh",
                        str(entry / "pyrun"),
                        "recover",
                        "--reservation",
                        record["identity"],
                    ],
                    cwd=entry,
                    add_default_cid=False,
                )
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                execution = next(
                    iter(
                        json.loads((entry / "pyrun.json").read_text())["commands"][
                            "late-directory"
                        ]["executions"].values()
                    )
                )
                self.assertEqual(
                    execution["recipe"]["outputs"]["data/late"], "directory"
                )
            finally:
                release.write_text("go", encoding="utf-8")

    def test_nonzero_exit_creates_no_completion_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            install_project_python(root)
            install_entry_runner(entry)
            (entry / "scripts/fail.py").write_text(
                "raise SystemExit(3)\n", encoding="utf-8"
            )
            result = run_pyrun_process(
                entry,
                "--cid",
                "failed",
                "--capture-stdout",
                "data/fail.log",
                "--",
                "scripts/fail.py",
            )
            self.assertEqual(result.returncode, 3)
            self.assertEqual(
                list(
                    (root / ".cache/research-log-operations").glob(
                        "ordinary-completion-*.json"
                    )
                ),
                [],
            )
            self.assertFalse((entry / "pyrun.json").exists())

    def test_release_removes_abandoned_candidate_without_publication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            entry = make_entry(root)
            identity = "a" * 32
            record = PYRUN_MODULE.ArtifactReservation(
                identity,
                entry.resolve().as_posix(),
                "abandoned",
                (),
                ((entry / "data/output.txt").resolve().as_posix(),),
                99999999,
                None,
            )
            RESERVATIONS._publish(root, record)
            path = PYRUN_MODULE.publish_candidate(
                root,
                identity,
                {"reservation": identity},
            )
            self.assertEqual(
                RESERVATIONS.release_abandoned(root, entry, "abandoned", dry_run=True),
                1,
            )
            self.assertTrue(path.exists())
            self.assertEqual(
                RESERVATIONS.release_abandoned(root, entry, "abandoned", dry_run=False),
                1,
            )
            self.assertFalse(path.exists())
            self.assertFalse((entry / "pyrun.json").exists())

    def test_malformed_or_oversized_candidate_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory))
            identity = "b" * 32
            (root / ".cache/research-log-operations").mkdir(parents=True)
            path = PYRUN_MODULE.publish_candidate(
                root, identity, {"reservation": identity}
            )
            path.write_text("not-json", encoding="utf-8")
            with self.assertRaises(PYRUN_MODULE.RecoveryCandidateError):
                PYRUN_MODULE.load_candidate(root, identity)
            path.write_text("x" * (256 * 1024 + 1), encoding="utf-8")
            with self.assertRaises(PYRUN_MODULE.RecoveryCandidateError):
                PYRUN_MODULE.load_candidate(root, identity)


if __name__ == "__main__":
    unittest.main()
