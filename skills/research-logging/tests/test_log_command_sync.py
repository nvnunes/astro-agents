from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from log_commands import command_sync as command_sync_module
from log_commands import graph_state, materials
from log_commands.context import resolve_entry, resolve_log
from log_commands.model import ActionError, CommandSyncArguments
from research_log_cli_test_support import (
    PROCESS_TIMEOUT_SECONDS,
    run_log,
    run_pyrun_process,
)
from research_log_data import DATA_SCHEMA, load_data_file
from research_log_reservations import reserve_execution
from validation.fingerprint_cache import FingerprintCache
from validation.pyrun_state import load_pyrun_state


def fixture(root: Path, command: str) -> tuple[Path, Path, Path]:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    logical = root / "docs/study"
    entry = logical / "entries/2030-01-01-e001-test"
    (entry / "scripts").mkdir(parents=True)
    (entry / "data").mkdir()
    summary = root / "docs/study.md"
    summary.write_text(
        "# Study\n\n## Entries\n\n"
        "- `2030-01-01` [Test](study/entries/2030-01-01-e001-test/e001.md)\n",
        encoding="utf-8",
    )
    document = entry / "e001.md"
    document.write_text(
        "# Test\n\n## Execution\n\n`Steps:`\n\n```bash\n"
        + command
        + "\n```\n\n`Results:`\n\nPending.\n",
        encoding="utf-8",
    )
    (entry / "scripts/build.py").write_text("raise RuntimeError('never run')\n")
    return logical, entry, document


def sync(logical: Path, *extra: str):
    return run_log(
        logical.parent,
        "command",
        "sync",
        "--path",
        str(logical),
        "--entry",
        "e001",
        "--cid",
        "build",
        *extra,
    )


def preserved_material(entry: Path) -> dict[Path, bytes]:
    evidence = entry / "evidence.json"
    evidence.write_text(
        json.dumps({"schema": "research-log-evidence/v5", "records": []}),
        encoding="utf-8",
    )
    retained = entry / "data/preserved.txt"
    retained.write_text("retained\n", encoding="utf-8")
    return {path: path.read_bytes() for path in (evidence, retained)}


class LogCommandSyncTests(unittest.TestCase):
    def test_sync_registers_cross_entry_output_in_external_log_storage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            logical, entry, _ = fixture(
                project, './pyrun --cid build -- scripts/build.py --output "<result>"'
            )
            owner = entry.parent / "2030-01-01-e008-owner"
            owner.mkdir()
            (owner / "e008.md").write_text("# Owner\n")
            summary = logical.parent / "study.md"
            summary.write_text(
                summary.read_text()
                + f"- `2030-01-01` [Owner](study/entries/{owner.name}/e008.md)\n"
            )
            external = root / "Data/study/e008/data"
            external.mkdir(parents=True)
            storage = project / "output/logs/study"
            storage.parent.mkdir(parents=True)
            storage.symlink_to(external.parent.parent, target_is_directory=True)
            (owner / "data").symlink_to(storage / "e008/data", target_is_directory=True)
            generated = f"result=../{owner.name}/data/result.csv"
            preview = sync(logical, "--add-generated", generated, "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertFalse((entry / "pyrun.json").exists())
            result = sync(logical, "--add-generated", generated)
            self.assertEqual(result.returncode, 0, result.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=project
            )
            execution = next(iter(state.commands["build"].executions.values()))
            key = "<project>/output/logs/study/e008/data/result.csv"
            self.assertEqual(execution.recipe.outputs, ((key, "file"),))
            self.assertEqual(execution.recipe.parameters, ("--output", key))
            self.assertTrue(execution.requires_reproduction)
            self.assertFalse((external / "result.csv").exists())
            before = (entry / "pyrun.json").read_bytes()
            again = sync(logical)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((entry / "pyrun.json").read_bytes(), before)

    def test_sync_preserves_unselected_shared_output_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "worktree"
            project.mkdir()
            logical, entry, document = fixture(
                project, './pyrun --cid build -- scripts/build.py --output "<bank>"'
            )
            result = sync(
                logical, "--add-generated", f"bank={project / 'output/bank.csv'}"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            original = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=project
            )
            shared = root / "shared-output"
            shared.mkdir()
            (project / "output").symlink_to(shared, target_is_directory=True)
            # A migrated declaration retains the original storage location.
            data_path = entry / "data.json"
            data = json.loads(data_path.read_text())
            data["inputs"][0]["location"] = str(shared / "bank.csv")
            data_path.write_text(json.dumps(data))
            document.write_text(
                document.read_text()
                + "\n## New\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid new -- scripts/build.py --output "<result>"\n```\n'
                + "\n`Results:`\n\nPending.\n"
            )

            result = run_log(
                logical.parent, "command", "sync", "--path", str(logical),
                "--entry", "e001", "--cid", "new",
                "--add-generated", "result=data/new.csv"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            current = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=project
            )
            self.assertEqual(current.commands["build"], original.commands["build"])
            self.assertIn("new", current.commands)
            # Selecting the old write still enforces today's output boundary.
            self.assertNotEqual(sync(logical).returncode, 0)
            document.write_text(document.read_text().split("\n## New\n")[0])
            result = run_log(
                logical.parent, "command", "sync", "--path", str(logical),
                "--entry", "e001", "--delete", "new"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            current = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=project
            )
            self.assertEqual(current.commands["build"], original.commands["build"])
            self.assertNotIn("new", current.commands)

    def test_deleted_outputs_share_one_consumer_scan_per_phase(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root, "./pyrun --cid build -- scripts/build.py"
            )
            self.assertEqual(sync(logical).returncode, 0)
            document.write_text("# Test\n\nNo commands.\n", encoding="utf-8")
            context = resolve_entry(resolve_log(logical), "e001")
            arguments = CommandSyncArguments(
                cids=(),
                renames=(),
                deletions=("build",),
                add_origins=(),
                add_origin_directories=(),
                add_origin_git=(),
                add_generated=(),
                add_generated_directories=(),
                add_from_entries=(),
                target_changes=(),
                stale_execution_deletions=(),
                dry_run=True,
            )
            outputs = {
                (entry / "data/first.txt").as_posix(),
                (entry / "data/second.txt").as_posix(),
            }
            with (
                mock.patch.object(
                    command_sync_module, "_deleted_outputs", return_value=outputs
                ),
                mock.patch.object(
                    graph_state,
                    "inspect_log_materials",
                    wraps=graph_state.inspect_log_materials,
                ) as inspect,
            ):
                command_sync_module.sync_command(context, arguments)
            self.assertEqual(inspect.call_count, 2)

    def test_consumer_scan_reuses_cached_directory_and_one_observation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --input "<source>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid other -- scripts/build.py --input "<source>"\n'
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            bundle = entry / "data/bundle"
            bundle.mkdir()
            source = bundle / "source.txt"
            source.write_text("first\n", encoding="utf-8")
            self.assertEqual(
                sync(
                    logical, "--add-origin-directory", "source=data/bundle"
                ).returncode,
                0,
            )
            data = load_data_file(entry / "data.json", entry_root=entry)
            with FingerprintCache(root, writable=True) as cache:
                cache.observe_resource(data.by_name["source"])

            observe = FingerprintCache.observe_resource
            observed: list[str] = []

            def count_observation(cache: FingerprintCache, resource):
                observed.append(resource.name)
                return observe(cache, resource)

            with (
                mock.patch.object(
                    FingerprintCache, "observe_resource", count_observation
                ),
                mock.patch(
                    "validation.fingerprint_cache.observe_file_content",
                    side_effect=AssertionError("cached content was rehashed"),
                ),
            ):
                materials.inspect_log_materials(resolve_log(logical))
            self.assertEqual(observed, ["source"])

            source.write_text("changed\n", encoding="utf-8")
            with mock.patch.object(
                FingerprintCache, "observe_resource", count_observation
            ):
                materials.inspect_log_materials(resolve_log(logical))
            self.assertEqual(observed, ["source", "source"])

    def test_redundant_input_on_outputless_command_skips_producer_index(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                './pyrun --cid build -- scripts/build.py --input "<source>"',
            )
            (entry / "data/source.csv").write_text("value\n1\n", encoding="utf-8")
            added = sync(logical, "--add-origin", "source=data/source.csv")
            self.assertEqual(added.returncode, 0, added.stderr)
            before = {
                name: (entry / name).read_bytes()
                for name in ("data.json", "pyrun.json")
            }
            context = resolve_entry(resolve_log(logical), "e001")
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    with mock.patch.object(
                        command_sync_module,
                        "build_producer_index",
                        side_effect=AssertionError("unneeded producer index"),
                    ):
                        result = command_sync_module.sync_command(
                            context,
                            CommandSyncArguments(
                                cids=("build",),
                                renames=(),
                                deletions=(),
                                add_origins=("source=data/source.csv",),
                                add_origin_directories=(),
                                add_origin_git=(),
                                add_generated=(),
                                add_generated_directories=(),
                                add_from_entries=(),
                                target_changes=(),
                                stale_execution_deletions=(),
                                dry_run=dry_run,
                            ),
                        )
                    self.assertFalse(result.changed)
                    self.assertEqual(
                        {
                            name: (entry / name).read_bytes()
                            for name in ("data.json", "pyrun.json")
                        },
                        before,
                    )

    def test_multiple_selected_commands_share_one_declaration_and_target_change(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --input "<source>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid other -- scripts/build.py --input "<source>"\n'
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            first = entry / "data/first.csv"
            second = entry / "data/second.csv"
            first.write_text("value\n1\n", encoding="utf-8")
            second.write_text("value\n2\n", encoding="utf-8")
            self.assertEqual(
                sync(
                    logical,
                    "--cid",
                    "other",
                    "--add-origin",
                    "source=data/first.csv",
                ).returncode,
                0,
            )
            refused = sync(logical, "--change-target", "source=data/second.csv")
            self.assertEqual(refused.returncode, 2)
            self.assertIn("command.sync.target.shared", refused.stderr)
            changed = sync(
                logical,
                "--cid",
                "other",
                "--change-target",
                "source=data/second.csv",
            )
            self.assertEqual(changed.returncode, 0, changed.stderr)
            item = json.loads((entry / "data.json").read_text(encoding="utf-8"))[
                "inputs"
            ][0]
            self.assertEqual(item["location"], "data/second.csv")
            third = entry / "data/third.csv"
            third.write_text("value\n3\n", encoding="utf-8")
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n``<!-- eid:preview source=source select=/value -->\n",
                encoding="utf-8",
            )
            blocked = sync(
                logical,
                "--cid",
                "other",
                "--change-target",
                "source=data/third.csv",
            )
            self.assertEqual(blocked.returncode, 2)
            self.assertIn("command.sync.target.shared", blocked.stderr)

    def test_one_invalid_selected_command_prevents_every_registry_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, _ = fixture(root, "./pyrun scripts/build.py --count 1")
            refused = sync(logical, "--cid", "missing", "--dry-run")
            self.assertEqual(refused.returncode, 2)
            self.assertFalse((entry / "data.json").exists())
            self.assertFalse((entry / "pyrun.json").exists())
            refused = sync(logical, "--cid", "missing")
            self.assertEqual(refused.returncode, 2)
            self.assertFalse((entry / "data.json").exists())
            self.assertFalse((entry / "pyrun.json").exists())

    def test_conflicting_renames_fail_before_publication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, _ = fixture(root, "./pyrun scripts/build.py --count 1")
            refused = sync(
                logical, "--rename", "old=build", "--rename", "another=build"
            )
            self.assertEqual(refused.returncode, 2)
            self.assertIn("command.sync.selection.conflict", refused.stderr)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_malformed_old_command_fence_cannot_be_deleted_or_renamed(self) -> None:
        for explicit in (False, True):
            with (
                self.subTest(explicit=explicit),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                invocation = (
                    "./pyrun --cid build -- scripts/build.py --count 1"
                    if explicit
                    else "./pyrun scripts/build.py --count 1"
                )
                logical, entry, document = fixture(root, invocation)
                self.assertEqual(sync(logical).returncode, 0)
                before = (entry / "pyrun.json").read_bytes()
                document.write_text(
                    document.read_text(encoding="utf-8").replace(
                        "--count 1", "--count 1 --label 'unterminated"
                    )
                    + "\n## Replacement\n\n`Steps:`\n\n```bash\n"
                    + "./pyrun --cid make -- scripts/build.py --count 1\n"
                    + "```\n\n`Results:`\n\nPending.\n",
                    encoding="utf-8",
                )
                for selector in (("--delete", "build"), ("--rename", "build=make")):
                    with self.subTest(selector=selector):
                        result = run_log(
                            root,
                            "command",
                            "sync",
                            "--path",
                            str(logical),
                            "--entry",
                            "e001",
                            *selector,
                        )
                        self.assertEqual(result.returncode, 2)
                        self.assertIn("command.sync.markdown_present", result.stderr)
                        self.assertEqual((entry / "pyrun.json").read_bytes(), before)

    def test_mixed_failed_fence_retains_implicit_old_cid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                "./pyrun scripts/build.py --count 1",
            )
            self.assertEqual(sync(logical).returncode, 0)
            before = (entry / "pyrun.json").read_bytes()
            document.write_text(
                document.read_text(encoding="utf-8").replace(
                    "./pyrun scripts/build.py --count 1",
                    "./pyrun --cid other -- scripts/build.py --count 2\n"
                    "./pyrun scripts/build.py --count 1 --label 'unterminated",
                ),
                encoding="utf-8",
            )
            rejected = run_log(
                root,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--delete",
                "build",
            )
            self.assertEqual(rejected.returncode, 2)
            self.assertIn("command.sync.markdown_present", rejected.stderr)
            self.assertEqual((entry / "pyrun.json").read_bytes(), before)

    def test_batch_rename_and_delete_are_one_preview_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --output "<built>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid other -- scripts/build.py --output "<discarded>"\n'
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            self.assertEqual(
                sync(logical, "--add-generated", "built=data/built.txt").returncode,
                0,
            )
            self.assertEqual(
                run_log(
                    root,
                    "command",
                    "sync",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "--cid",
                    "other",
                    "--add-generated",
                    "discarded=data/discarded.txt",
                ).returncode,
                0,
            )
            original_state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            before = {
                name: (entry / name).read_bytes()
                for name in ("data.json", "pyrun.json")
            }
            retained = entry / "data/discarded.txt"
            retained.write_text("keep\n", encoding="utf-8")
            document.write_text(
                document.read_text(encoding="utf-8")
                .replace("--cid build", "--cid make")
                .split("\n## Other\n", 1)[0]
                + "\n",
                encoding="utf-8",
            )
            args = (
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--rename",
                "build=make",
                "--delete",
                "other",
            )
            preview = run_log(root, *args, "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(
                {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                },
                before,
            )
            applied = run_log(root, *args)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            self.assertEqual(set(state.commands), {"make"})
            self.assertEqual(
                state.commands["make"].executions,
                original_state.commands["build"].executions,
            )
            data = json.loads((entry / "data.json").read_text(encoding="utf-8"))
            self.assertEqual({item["name"] for item in data["inputs"]}, {"built"})
            self.assertEqual(retained.read_text(encoding="utf-8"), "keep\n")
            unchanged = run_log(root, *args)
            self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
            self.assertFalse(json.loads(unchanged.stdout)["changed"])

    def test_selected_consumer_edit_and_producer_delete_share_one_sync(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --output "<built>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Consumer\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid consume -- scripts/build.py --input "<built>"\n'
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            first = sync(
                logical,
                "--cid",
                "consume",
                "--add-generated",
                "built=data/built.txt",
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            document.write_text(
                "# Test\n\n## Consumer\n"
                + document.read_text(encoding="utf-8").split("\n## Consumer\n", 1)[1],
                encoding="utf-8",
            )
            still_used = run_log(
                root,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--cid",
                "consume",
                "--delete",
                "build",
                "--dry-run",
            )
            self.assertEqual(still_used.returncode, 2)
            self.assertIn("command.sync.outputs_in_use", still_used.stderr)
            document.write_text(
                document.read_text(encoding="utf-8").replace(
                    '--input "<built>"', "--count 2"
                ),
                encoding="utf-8",
            )
            args = (
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--cid",
                "consume",
                "--delete",
                "build",
                "--delete-stale-executions",
                "consume",
            )
            before = {
                name: (entry / name).read_bytes()
                for name in ("data.json", "pyrun.json")
            }
            preview = run_log(root, *args, "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(
                {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                },
                before,
            )
            applied = run_log(root, *args)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse((entry / "data.json").exists())
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            self.assertEqual(set(state.commands), {"consume"})
            again = run_log(root, *args)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertFalse(json.loads(again.stdout)["changed"])

    def test_renamed_consumer_edit_and_producer_delete_share_one_sync(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --output "<built>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Consumer\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid consume -- scripts/build.py --input "<built>"\n'
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            first = sync(
                logical,
                "--cid",
                "consume",
                "--add-generated",
                "built=data/built.txt",
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            document.write_text(
                "# Test\n\n## Consumer\n"
                + document.read_text(encoding="utf-8")
                .split("\n## Consumer\n", 1)[1]
                .replace("--cid consume", "--cid process")
                .replace('--input "<built>"', "--count 2"),
                encoding="utf-8",
            )
            args = (
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--rename",
                "consume=process",
                "--delete",
                "build",
                "--delete-stale-executions",
                "process",
            )
            preview = run_log(root, *args, "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            applied = run_log(root, *args)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertFalse((entry / "data.json").exists())
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            self.assertEqual(set(state.commands), {"process"})
            self.assertTrue(
                all(
                    "built" not in execution.recipe.inputs
                    for execution in state.commands["process"].executions.values()
                )
            )
            again = run_log(root, *args)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertFalse(json.loads(again.stdout)["changed"])

    def test_retargeted_replacement_and_old_producer_delete_share_one_sync(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --output "<built>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Consumer\n\n`Steps:`\n\n```bash\n"
                + './pyrun --cid consume -- scripts/build.py --input "<built>"\n'
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            first = sync(
                logical,
                "--cid",
                "consume",
                "--add-generated",
                "built=data/old.txt",
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            old_output = entry / "data/old.txt"
            old_output.write_text("retained\n", encoding="utf-8")
            document.write_text(
                document.read_text(encoding="utf-8").replace(
                    "--cid build", "--cid make"
                ),
                encoding="utf-8",
            )
            args = (
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--cid",
                "make",
                "--cid",
                "consume",
                "--delete",
                "build",
                "--change-target",
                "built=data/new.txt",
                "--delete-stale-executions",
                "consume",
            )
            before = {
                name: (entry / name).read_bytes()
                for name in ("data.json", "pyrun.json")
            }
            preview = run_log(root, *args, "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(
                {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                },
                before,
            )
            applied = run_log(root, *args)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            data = json.loads((entry / "data.json").read_text(encoding="utf-8"))
            self.assertEqual(data["inputs"][0]["location"], "data/new.txt")
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            self.assertEqual(set(state.commands), {"make", "consume"})
            self.assertEqual(old_output.read_text(encoding="utf-8"), "retained\n")
            again = run_log(root, *args)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertFalse(json.loads(again.stdout)["changed"])

    def test_late_unselected_consumer_blocks_producer_delete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --output "<built>"',
            )
            created = sync(logical, "--add-generated", "built=data/built.txt")
            self.assertEqual(created.returncode, 0, created.stderr)
            before = {
                name: (entry / name).read_bytes()
                for name in ("data.json", "pyrun.json")
            }
            document.write_text("# Test\n\nNo commands.\n", encoding="utf-8")
            entry_context = resolve_entry(resolve_log(logical), "e001")
            arguments = CommandSyncArguments(
                cids=(),
                renames=(),
                deletions=("build",),
                add_origins=(),
                add_origin_directories=(),
                add_origin_git=(),
                add_generated=(),
                add_generated_directories=(),
                add_from_entries=(),
                target_changes=(),
                stale_execution_deletions=(),
                dry_run=False,
            )
            prepare = command_sync_module._prepare_command

            def add_late_consumer(*args):
                prepared = prepare(*args)
                document.write_text(
                    '# Test\n\n## Late\n\n`Steps:`\n\n```bash\n'
                    './pyrun --cid late -- scripts/build.py --input "<built>"\n'
                    '```\n\n`Results:`\n\nPending.\n',
                    encoding="utf-8",
                )
                return prepared

            with mock.patch.object(
                command_sync_module,
                "_prepare_command",
                side_effect=add_late_consumer,
            ):
                with self.assertRaises(ActionError) as caught:
                    command_sync_module.sync_command(entry_context, arguments)
            self.assertEqual(caught.exception.code, "command.sync.outputs_in_use")
            self.assertEqual(
                {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                },
                before,
            )

    def test_retained_origin_output_allows_obsolete_producer_deletion(self) -> None:
        for kind, member in (
            ("file", ""),
            ("directory", "/sample.json"),
            ("directory", ""),
        ):
            with (
                self.subTest(kind=kind, member=member),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                logical, entry, document = fixture(
                    root,
                    './pyrun --cid build -- scripts/build.py --output "<built>"',
                )
                consumer = (
                    "\n## Consumer\n\n`Steps:`\n\n```bash\n"
                    "./pyrun --cid consume -- scripts/build.py "
                    f'--input "<built>{member}"\n'
                    "```\n\n`Results:`\n\nPending.\n"
                )
                document.write_text(document.read_text() + consumer)
                location = "data/built" if kind == "directory" else "data/built.json"
                output = entry / location
                if kind == "directory":
                    output.mkdir()
                artifact = output / "sample.json" if kind == "directory" else output
                artifact.write_text('{"value": 3}\n')
                generated_flag = (
                    "--add-generated-directory"
                    if kind == "directory"
                    else "--add-generated"
                )
                first = sync(
                    logical, "--cid", "consume", generated_flag, f"built={location}"
                )
                self.assertEqual(first.returncode, 0, first.stderr)
                changed = run_log(
                    root,
                    "data",
                    "update",
                    "built",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "--boundary",
                    "origin",
                    "--acknowledge-shared",
                )
                self.assertEqual(changed.returncode, 0, changed.stderr)
                source = "built/sample.json" if kind == "directory" else "built"
                document.write_text(
                    "# Test\n"
                    + consumer.replace(
                        "Pending.",
                        f"Value ``<!-- eid:value source={source} "
                        "select=/value render=integer -->.",
                    )
                )
                evidence = run_log(
                    root,
                    "evidence",
                    "sync",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "--id",
                    "value",
                )
                self.assertEqual(evidence.returncode, 0, evidence.stderr)
                before = {
                    path: path.read_bytes()
                    for path in (
                        entry / "data.json",
                        entry / "pyrun.json",
                        entry / "evidence.json",
                        artifact,
                        document,
                    )
                }
                original_state = load_pyrun_state(
                    entry / "pyrun.json", entry_root=entry, project_root=root
                )
                args = (
                    "command",
                    "sync",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "--delete",
                    "build",
                )
                preview = run_log(root, *args, "--dry-run")
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertEqual({p: p.read_bytes() for p in before}, before)
                applied = run_log(root, *args)
                self.assertEqual(applied.returncode, 0, applied.stderr)
                data = load_data_file(entry / "data.json", entry_root=entry)
                self.assertTrue(data.by_name["built"].origin)
                self.assertEqual(
                    (entry / "data.json").read_bytes(), before[entry / "data.json"]
                )
                self.assertEqual(artifact.read_bytes(), before[artifact])
                self.assertEqual(
                    (entry / "evidence.json").read_bytes(),
                    before[entry / "evidence.json"],
                )
                self.assertEqual(document.read_bytes(), before[document])
                state = load_pyrun_state(
                    entry / "pyrun.json", entry_root=entry, project_root=root
                )
                self.assertEqual(set(state.commands), {"consume"})
                self.assertEqual(
                    state.commands["consume"], original_state.commands["consume"]
                )

    def test_generated_alias_still_blocks_retained_origin_producer_deletion(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root, './pyrun --cid build -- scripts/build.py --output "<built>"'
            )
            artifact = entry / "data/built.json"
            artifact.write_text('{"value": 3}\n')
            first = sync(logical, "--add-generated", "built=data/built.json")
            self.assertEqual(first.returncode, 0, first.stderr)
            changed = run_log(
                root,
                "data",
                "update",
                "built",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--boundary",
                "origin",
                "--acknowledge-shared",
            )
            self.assertEqual(changed.returncode, 0, changed.stderr)
            document.write_text("# Test\n\nNo commands.\n")
            consumer = logical / "entries/2030-01-02-e002-consumer"
            summary = logical.with_suffix(".md")
            summary.write_text(
                summary.read_text() + "- `2030-01-02` [Consumer]"
                "(study/entries/2030-01-02-e002-consumer/e002.md)\n"
            )
            (consumer / "scripts").mkdir(parents=True)
            (consumer / "scripts/consume.py").write_text(
                "raise RuntimeError('never run')\n"
            )
            (consumer / "e002.md").write_text(
                "# Consumer\n\n## Execution\n\n`Steps:`\n\n```bash\n"
                './pyrun scripts/consume.py --input "<alias>"\n'
                "```\n\n`Results:`\n\nPending.\n"
            )
            alias = (
                load_data_file(entry / "data.json", entry_root=entry)
                .by_name["built"]
                .as_dict()
            )
            alias.update(
                name="alias",
                origin=False,
                location="../2030-01-01-e001-test/data/built.json",
            )
            registry = consumer / "data.json"
            registry.write_text(json.dumps({"schema": DATA_SCHEMA, "inputs": [alias]}))
            before = {
                path: path.read_bytes()
                for path in (
                    entry / "data.json",
                    entry / "pyrun.json",
                    artifact,
                    registry,
                )
            }
            args = (
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--delete",
                "build",
            )
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    rejected = run_log(
                        root, *args, *(("--dry-run",) if dry_run else ())
                    )
                    self.assertEqual(rejected.returncode, 2, rejected.stderr)
                    self.assertIn("command.sync.outputs_in_use", rejected.stderr)
                    self.assertIn("e002: consume", rejected.stderr)
                    self.assertEqual({p: p.read_bytes() for p in before}, before)
            consumer_document = consumer / "e002.md"
            consumer_document.write_text(
                "# Consumer\n\n## Result\n\n`Steps:`\n\nRead the artifact.\n\n"
                "`Results:`\n\n"
                "Value ``<!-- eid:alias-artifact source=alias "
                "select=/value render=integer -->.\n"
            )
            evidence = run_log(
                root, "evidence", "sync", "--path", str(logical),
                "--entry", "e002", "--id", "alias-artifact",
            )
            self.assertEqual(evidence.returncode, 0, evidence.stderr)
            rejected = run_log(root, *args, "--dry-run")
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertIn("command.sync.outputs_in_use", rejected.stderr)
            self.assertIn("alias-artifact", rejected.stderr)
            evidence_bytes = (consumer / "evidence.json").read_bytes()
            alias["origin"] = True
            registry.write_text(json.dumps({"schema": DATA_SCHEMA, "inputs": [alias]}))
            applied = run_log(root, *args)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertEqual(artifact.read_bytes(), before[artifact])
            self.assertEqual((consumer / "evidence.json").read_bytes(), evidence_bytes)

    def test_origin_member_does_not_release_generated_output_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root, './pyrun --cid build -- scripts/build.py --output "<built>"'
            )
            output = entry / "data/built"
            output.mkdir()
            artifact = output / "sample.json"
            artifact.write_text('{"value": 3}\n')
            first = sync(logical, "--add-generated-directory", "built=data/built")
            self.assertEqual(first.returncode, 0, first.stderr)
            document.write_text(
                "# Test\n\n## Consumer\n\n`Steps:`\n\n```bash\n"
                './pyrun --cid consume -- scripts/build.py --input "<sample>"\n'
                "```\n\n`Results:`\n\nPending.\n"
            )
            before = {
                path: path.read_bytes()
                for path in (entry / "data.json", entry / "pyrun.json", artifact)
            }
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    rejected = run_log(
                        root,
                        "command",
                        "sync",
                        "--path",
                        str(logical),
                        "--entry",
                        "e001",
                        "--cid",
                        "consume",
                        "--delete",
                        "build",
                        "--add-origin",
                        "sample=data/built/sample.json",
                        *(("--dry-run",) if dry_run else ()),
                    )
                    self.assertEqual(rejected.returncode, 2, rejected.stderr)
                    self.assertIn("command.sync.outputs_in_use", rejected.stderr)
                    self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_rename_only_does_not_rewrite_unchanged_data_registry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root, './pyrun --cid build -- scripts/build.py --input "<source>"'
            )
            (entry / "data/source.csv").write_text("value\n1\n")
            self.assertEqual(
                sync(logical, "--add-origin", "source=data/source.csv").returncode,
                0,
            )
            data_path = entry / "data.json"
            data_bytes = data_path.read_bytes()
            data_stat = data_path.stat()
            document.write_text(
                document.read_text(encoding="utf-8").replace(
                    "--cid build", "--cid make"
                ),
                encoding="utf-8",
            )
            applied = run_log(
                root,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--rename",
                "build=make",
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertEqual(data_path.read_bytes(), data_bytes)
            self.assertEqual(data_path.stat().st_ino, data_stat.st_ino)
            self.assertEqual(data_path.stat().st_mtime_ns, data_stat.st_mtime_ns)
            self.assertEqual(
                {Path(path).resolve() for path in json.loads(applied.stdout)["paths"]},
                {(entry / "pyrun.json").resolve()},
            )

    def test_one_cid_acknowledges_all_stale_parameter_executions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                "for case in H J K; do\n"
                '  ./pyrun --cid build -- scripts/build.py --case "$case"\n'
                "done",
            )
            self.assertEqual(sync(logical).returncode, 0)
            document.write_text(
                document.read_text(encoding="utf-8").replace("H J K", "L"),
                encoding="utf-8",
            )
            preview = sync(logical, "--delete-stale-executions", "build", "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            records = json.loads(preview.stdout)["records"]
            stale = [
                record for record in records if record.get("deleted_stale_execution")
            ]
            self.assertEqual(len(stale), 3)
            applied = sync(logical, "--delete-stale-executions", "build")
            self.assertEqual(applied.returncode, 0, applied.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            self.assertEqual(len(state.commands["build"].executions), 1)

    def test_rename_with_changed_parameters_needs_one_aggregate_acknowledgement(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root, "./pyrun --cid build -- scripts/build.py --count 1"
            )
            self.assertEqual(sync(logical).returncode, 0)
            document.write_text(
                document.read_text(encoding="utf-8")
                .replace("--cid build", "--cid make")
                .replace("--count 1", "--count 2"),
                encoding="utf-8",
            )
            command = (
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--rename",
                "build=make",
            )
            refused = run_log(root, *command)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("command.sync.execution.deletion_required", refused.stderr)
            accepted = run_log(
                root,
                *command,
                "--delete-stale-executions",
                "make",
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            self.assertEqual(set(state.commands), {"make"})
            self.assertEqual(len(state.commands["make"].executions), 1)

    def test_pinned_git_origin_allows_outputs_beneath_repository_locator(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                "./pyrun --other-inputs baseline-commit -- scripts/build.py "
                '--baseline-repository-input "<baseline>" '
                '--baseline-commit "<baseline:commit>" --output-dir "<result>"',
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                + "./pyrun --cid other -- scripts/build.py --output data/other.txt\n"
                + "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            (root / "tracked.txt").write_text("baseline\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", "tracked.txt"],
                cwd=root,
                check=True,
                timeout=PROCESS_TIMEOUT_SECONDS,
            )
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
                cwd=root,
                check=True,
                capture_output=True,
                timeout=PROCESS_TIMEOUT_SECONDS,
            )
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=root,
                text=True,
                timeout=PROCESS_TIMEOUT_SECONDS,
            ).strip()
            arguments = (
                "--add-origin-git",
                f"baseline={commit}:{root}",
                "--add-generated-directory",
                "result=data/generated",
            )

            with reserve_execution(
                root, entry, "other", (), (entry / "data/other.txt",)
            ):
                reservations = tuple(
                    (root / ".cache/research-log-operations").glob(
                        "ordinary-execution-*.json"
                    )
                )
                reservation_bytes = {path: path.read_bytes() for path in reservations}
                preview = sync(logical, *arguments, "--dry-run")

                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertFalse((entry / "data.json").exists())
                self.assertFalse((entry / "pyrun.json").exists())
                published = sync(logical, *arguments)
                self.assertEqual(published.returncode, 0, published.stderr)
                resources = {
                    item["name"]: item
                    for item in json.loads(
                        (entry / "data.json").read_text(encoding="utf-8")
                    )["inputs"]
                }
                self.assertEqual(resources["baseline"]["identity"]["commit"], commit)
                self.assertEqual(resources["baseline"]["kind"], "git-repository")
                before = {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                }
                repeated = sync(logical, *arguments)
                self.assertEqual(repeated.returncode, 0, repeated.stderr)
                self.assertEqual(
                    {name: (entry / name).read_bytes() for name in before}, before
                )
                self.assertFalse((entry / "data/generated").exists())

                mirror = root / "mirror"
                subprocess.run(
                    ["git", "clone", "--quiet", str(root), str(mirror)],
                    check=True,
                    capture_output=True,
                    timeout=PROCESS_TIMEOUT_SECONDS,
                )
                retargeted = run_log(
                    root,
                    "data",
                    "update",
                    "baseline",
                    "--target",
                    f"{commit}:{mirror}",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                )
                self.assertEqual(retargeted.returncode, 0, retargeted.stderr)
                document.write_text(
                    document.read_text(encoding="utf-8")
                    .replace("<baseline>", "<renamed>")
                    .replace("<baseline:commit>", "<renamed:commit>"),
                    encoding="utf-8",
                )
                rename_arguments = (
                    "data",
                    "rename",
                    "baseline",
                    "renamed",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                )
                before_rename = {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                }
                rename_preview = run_log(root, *rename_arguments, "--dry-run")
                self.assertEqual(rename_preview.returncode, 0, rename_preview.stderr)
                self.assertEqual(
                    {name: (entry / name).read_bytes() for name in before_rename},
                    before_rename,
                )
                renamed = run_log(root, *rename_arguments)
                self.assertEqual(renamed.returncode, 0, renamed.stderr)
                state = load_pyrun_state(
                    entry / "pyrun.json", entry_root=entry, project_root=root
                )
                for execution in state.commands["build"].executions.values():
                    self.assertIn("<renamed>", execution.recipe.parameters)
                    self.assertIn("<renamed:commit>", execution.recipe.parameters)
                    self.assertEqual(execution.recipe.inputs, ("renamed",))
                renamed_resources = json.loads(
                    (entry / "data.json").read_text(encoding="utf-8")
                )["inputs"]
                self.assertNotIn(
                    "baseline", {item["name"] for item in renamed_resources}
                )
                renamed_resource = next(
                    item for item in renamed_resources if item["name"] == "renamed"
                )
                self.assertEqual(renamed_resource["identity"]["commit"], commit)
                self.assertEqual(
                    {path: path.read_bytes() for path in reservations},
                    reservation_bytes,
                )

    def test_live_file_and_directory_origins_still_reject_recorded_producers(
        self,
    ) -> None:
        for kind in ("file", "directory"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                logical, entry, document = fixture(
                    Path(directory), './pyrun scripts/build.py --input "<source>"'
                )
                source = entry / "data/source"
                if kind == "directory":
                    source.mkdir()
                    (source / "member.txt").write_text("source\n", encoding="utf-8")
                    output = "data/source/member.txt"
                else:
                    source.write_text("source\n", encoding="utf-8")
                    output = "data/source"
                document.write_text(
                    document.read_text(encoding="utf-8")
                    + "\n## Producer\n\n`Steps:`\n\n```bash\n"
                    + f"./pyrun --cid other -- scripts/build.py --output {output}\n"
                    + "```\n\n`Results:`\n\nPending.\n",
                    encoding="utf-8",
                )
                flag = (
                    "--add-origin-directory" if kind == "directory" else "--add-origin"
                )

                original = document.read_bytes()
                before = preserved_material(entry)
                before.update(
                    (path, path.read_bytes())
                    for path in source.rglob("*")
                    if path.is_file()
                )
                if source.is_file():
                    before[source] = source.read_bytes()
                for dry_run in (True, False):
                    with self.subTest(dry_run=dry_run):
                        result = sync(
                            logical,
                            flag,
                            "source=data/source",
                            *(("--dry-run",) if dry_run else ()),
                        )
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("command.sync.origin.produced", result.stderr)
                        self.assertIn("e001/other", result.stderr)
                        self.assertIn("--add-generated", result.stderr)
                        self.assertEqual(document.read_bytes(), original)
                        self.assertEqual(
                            {path: path.read_bytes() for path in before}, before
                        )
                        self.assertFalse((entry / "data.json").exists())
                        self.assertFalse((entry / "pyrun.json").exists())

    def test_help_exposes_only_sync(self) -> None:
        family = run_log(Path.cwd(), "command", "--help")
        action = run_log(Path.cwd(), "command", "sync", "--help")
        self.assertEqual(family.returncode, 0, family.stderr)
        self.assertEqual(action.returncode, 0, action.stderr)
        self.assertIn("sync", family.stdout)
        self.assertNotIn("rename", family.stdout)
        self.assertNotIn("delete", family.stdout)
        for flag in (
            "--cid",
            "--rename",
            "--delete",
            "--add-origin",
            "--add-origin-directory",
            "--add-origin-git",
            "--add-generated",
            "--add-generated-directory",
            "--add-from-entry",
            "--change-target",
            "--delete-stale-executions",
            "--dry-run",
        ):
            self.assertIn(flag, action.stdout)

    def test_cid_help_and_missing_error_explain_effective_identity(self) -> None:
        help_result = run_log(Path.cwd(), "command", "sync", "--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("effective CID", help_result.stdout)
        self.assertIn("program stem", help_result.stdout)
        self.assertIn("stem-N", help_result.stdout)

        commands = (
            ("./pyrun scripts/build.py --count 1", "build-2"),
            ("./pyrun --cid 2 -- scripts/build.py --count 1", "build"),
            (
                "./pyrun --cid publish-results -- scripts/build.py --count 1",
                "build",
            ),
            ("./pyrun --cid build -- scripts/build.py | tee output.txt", "build"),
        )
        for command, requested in commands:
            with (
                self.subTest(command=command),
                tempfile.TemporaryDirectory() as directory,
            ):
                logical, entry, document = fixture(Path(directory), command)
                original = document.read_bytes()
                before = preserved_material(entry)
                for dry_run in (True, False):
                    with self.subTest(dry_run=dry_run):
                        result = run_log(
                            logical.parent,
                            "command",
                            "sync",
                            "--path",
                            str(logical),
                            "--entry",
                            "e001",
                            "--cid",
                            requested,
                            *(("--dry-run",) if dry_run else ()),
                        )
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("command.sync.cid.missing", result.stderr)
                        self.assertIn(requested, result.stderr)
                        self.assertIn("effective CID", result.stderr)
                        self.assertIn("Markdown", result.stderr)
                        self.assertEqual(document.read_bytes(), original)
                        self.assertEqual(
                            {path: path.read_bytes() for path in before}, before
                        )
                        self.assertFalse((entry / "data.json").exists())
                        self.assertFalse((entry / "pyrun.json").exists())

    def test_retired_lifecycle_and_exact_execution_flags_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, _ = fixture(root, "./pyrun scripts/build.py --count 1")
            for args in (
                (
                    "command",
                    "rename",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "old",
                    "new",
                ),
                (
                    "command",
                    "delete",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "--cid",
                    "build",
                ),
                (
                    "command",
                    "sync",
                    "--path",
                    str(logical),
                    "--entry",
                    "e001",
                    "--cid",
                    "build",
                    "--delete-execution",
                    "old",
                ),
            ):
                with self.subTest(args=args):
                    rejected = run_log(root, *args)
                    self.assertEqual(rejected.returncode, 2)
                    self.assertIn("cli.arguments.invalid", rejected.stderr)
                    self.assertFalse((entry / "pyrun.json").exists())
                    self.assertFalse((entry / "data.json").exists())
        self.assertEqual(run_log(Path.cwd(), "pyrun", "--help").returncode, 2)

    def test_dry_run_has_two_diffs_and_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --count 2",
            )
            before = {
                path.relative_to(Path(directory)): path.read_bytes()
                for path in Path(directory).rglob("*")
                if path.is_file()
            }
            result = sync(logical, "--dry-run")
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(len(payload["records"]), 3)
            self.assertTrue(all("diff" in item for item in payload["records"][:2]))
            after = {
                path.relative_to(Path(directory)): path.read_bytes()
                for path in Path(directory).rglob("*")
                if path.is_file()
            }
            self.assertEqual(after, before)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_unsupported_effective_code_is_a_structured_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --count 2",
            )
            (entry / "scripts/build.py").write_text(
                "import importlib\nimportlib.import_module('helper')\n",
                encoding="utf-8",
            )

            result = sync(logical)

            self.assertEqual(result.returncode, 0, result.stderr)
            warnings = [
                item
                for item in json.loads(result.stdout)["records"]
                if item.get("status") == "warning"
            ]
            self.assertEqual(len(warnings), 1)
            self.assertEqual(
                warnings[0]["code"],
                "command.sync.effective_code.unsupported",
            )
            self.assertEqual(warnings[0]["construct"], "dynamic_import")
            self.assertIn(
                "reproduction will select this command on every incremental plan",
                warnings[0]["consequence"],
            )
            self.assertIn("run pyrun after repairing", warnings[0]["consequence"])
            self.assertTrue((entry / "pyrun.json").is_file())

    def test_log_shared_import_is_supported_without_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --count 2",
            )
            log_scripts = entry.parent.parent / "scripts"
            log_scripts.mkdir()
            (log_scripts / "shared_helper.py").write_text(
                "VALUE = 2\n",
                encoding="utf-8",
            )
            (entry / "scripts/build.py").write_text(
                "from shared_helper import VALUE\nprint(VALUE)\n",
                encoding="utf-8",
            )

            result = sync(logical)

            self.assertEqual(result.returncode, 0, result.stderr)
            records = json.loads(result.stdout)["records"]
            self.assertFalse(any(item.get("status") == "warning" for item in records))
            self.assertTrue((entry / "pyrun.json").is_file())

    def test_effective_code_operational_failure_warns_and_syncs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --count 2",
            )
            (entry / "scripts/build.py").write_text("if:\n", encoding="utf-8")

            result = sync(logical)

            self.assertEqual(result.returncode, 0, result.stderr)
            warnings = [
                item
                for item in json.loads(result.stdout)["records"]
                if item.get("status") == "warning"
            ]
            self.assertEqual(len(warnings), 1)
            self.assertEqual(
                warnings[0]["code"],
                "command.sync.effective_code.unavailable",
            )
            self.assertEqual(warnings[0]["construct"], "effective_code.syntax_invalid")
            self.assertEqual(warnings[0]["line"], 1)
            self.assertIn(
                "reproduction will select this command on every incremental plan",
                warnings[0]["consequence"],
            )
            self.assertIn("repair the analysis failure", warnings[0]["consequence"])
            self.assertTrue((entry / "pyrun.json").is_file())

    def test_implicit_cid_selects_the_python_program_owner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun scripts/build.py --count 2",
            )

            result = sync(logical)

            self.assertEqual(result.returncode, 0, result.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            self.assertEqual(set(state.commands), {"build"})

    def test_generated_directory_bootstraps_and_runs_through_pyrun(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun scripts/build.py --output "<result>"',
            )
            document_text = document.read_text(encoding="utf-8")
            document.write_text(document_text, encoding="utf-8")
            (entry / "scripts/build.py").write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--output', required=True)\n"
                "args = parser.parse_args()\n"
                "target = Path(args.output)\n"
                "target.mkdir(parents=True, exist_ok=True)\n"
                "(target / 'value.txt').write_text('made\\n')\n",
                encoding="utf-8",
            )
            (entry / "pyrun").symlink_to(
                Path(__file__).resolve().parents[1] / "scripts/pyrun"
            )

            synchronized = sync(
                logical,
                "--add-generated-directory",
                "result=data/generated",
            )

            self.assertEqual(synchronized.returncode, 0, synchronized.stderr)
            data = json.loads((entry / "data.json").read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "research-log-data/v6")
            self.assertEqual(data["inputs"][0]["kind"], "directory")
            self.assertFalse((entry / "data/generated").exists())

            executed = run_pyrun_process(
                entry,
                "--cid",
                "build",
                "--",
                "scripts/build.py",
                "--output",
                "<result>",
            )
            self.assertEqual(executed.returncode, 0, executed.stderr)
            self.assertEqual(
                (entry / "data/generated/value.txt").read_text(encoding="utf-8"),
                "made\n",
            )

    def test_declaration_ensure_is_additive_idempotent_and_conflict_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, _ = fixture(
                root,
                './pyrun scripts/build.py --input "<source>" --output "<result>"',
            )
            source = entry / "data/source.csv"
            source.write_text("value\n1\n", encoding="utf-8")
            created = sync(
                logical,
                "--add-origin",
                "source=data/source.csv",
                "--add-generated",
                "result=data/result.csv",
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            data_path = entry / "data.json"
            seeded = json.loads(data_path.read_text(encoding="utf-8"))
            result_item = next(
                item for item in seeded["inputs"] if item["name"] == "result"
            )
            result_item["reproduction_comparison"] = {
                "contract": "research-log-evidence-scoped-comparison/1",
                "profile": "evidence",
            }
            data_path.write_text(
                json.dumps(seeded, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            before = {
                name: (entry / name).read_bytes()
                for name in ("data.json", "pyrun.json")
            }

            repeated = sync(
                logical,
                "--add-origin",
                f"source={source}",
                "--add-generated",
                "result=data/result.csv",
            )
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            self.assertEqual(
                {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                },
                before,
            )
            omitted = sync(logical)
            self.assertEqual(omitted.returncode, 0, omitted.stderr)

            conflict = sync(
                logical,
                "--add-generated",
                "source=data/other.csv",
                "--dry-run",
            )
            self.assertEqual(conflict.returncode, 2)
            self.assertIn("command.sync.declaration.conflict", conflict.stderr)
            diagnostic = json.loads(conflict.stdout.splitlines()[-1])
            record = diagnostic["records"][0]
            self.assertEqual(record["name"], "source")
            self.assertNotEqual(record["maintained"], record["requested"])
            self.assertEqual(
                {
                    name: (entry / name).read_bytes()
                    for name in ("data.json", "pyrun.json")
                },
                before,
            )

    def test_numeric_cid_resolves_before_full_owner_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid 2 -- scripts/build.py --count 2",
            )

            result = run_log(
                logical.parent,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--cid",
                "build-2",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            self.assertEqual(set(state.commands), {"build-2"})

    def test_full_override_selects_a_cid_different_from_the_program_stem(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid publish-results -- scripts/build.py --count 2",
            )

            result = run_log(
                logical.parent,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--cid",
                "publish-results",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            self.assertEqual(set(state.commands), {"publish-results"})

    def test_numeric_cid_distinguishes_multiple_invocations_of_one_program(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                "./pyrun scripts/build.py --count 1",
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Second execution\n\n`Steps:`\n\n```bash\n"
                "./pyrun --cid 2 -- scripts/build.py --count 2\n"
                "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )

            first = sync(logical)
            second = run_log(
                logical.parent,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--cid",
                "build-2",
            )

            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            self.assertEqual(set(state.commands), {"build", "build-2"})

    def test_explicit_file_directory_git_and_cross_entry_add_forms(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, producer, _ = fixture(
                root,
                './pyrun scripts/build.py --output "<shared>"',
            )
            self.assertEqual(
                sync(logical, "--add-generated", "shared=data/shared.csv").returncode,
                0,
            )
            consumer = logical / "entries/2030-01-02-e002-consumer"
            (consumer / "scripts").mkdir(parents=True)
            (consumer / "data/origin-dir").mkdir(parents=True)
            (consumer / "data/input.csv").write_text("value\n1\n", encoding="utf-8")
            (consumer / "scripts/consume.py").write_text("pass\n", encoding="utf-8")
            (consumer / "e002.md").write_text(
                "# Consumer\n\n## Execution\n\n`Steps:`\n\n```bash\n"
                "./pyrun --cid consume -- scripts/consume.py "
                '--input-file "<input>" --input-directory "<origin_dir>" '
                '--input-repository "<repository>" '
                '--input-commit "<repository:commit>" '
                '--input-shared "<shared>"\n'
                "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            summary = logical.parent / "study.md"
            summary.write_text(
                summary.read_text(encoding="utf-8") + "- `2030-01-02` [Consumer]"
                "(study/entries/2030-01-02-e002-consumer/e002.md)\n",
                encoding="utf-8",
            )
            tracked = root / "tracked.txt"
            tracked.write_text("tracked\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", tracked.name],
                cwd=root,
                check=True,
                timeout=PROCESS_TIMEOUT_SECONDS,
            )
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
                cwd=root,
                check=True,
                capture_output=True,
                timeout=PROCESS_TIMEOUT_SECONDS,
            )
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=root,
                text=True,
                timeout=PROCESS_TIMEOUT_SECONDS,
            ).strip()
            result = run_log(
                logical.parent,
                "command",
                "sync",
                "--path",
                str(logical),
                "--entry",
                "e002",
                "--cid",
                "consume",
                "--add-origin",
                "input=data/input.csv",
                "--add-origin-directory",
                "origin_dir=data/origin-dir",
                "--add-origin-git",
                f"repository={commit}:{root}",
                "--add-from-entry",
                "shared=e001",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            items = {
                item["name"]: item
                for item in json.loads(
                    (consumer / "data.json").read_text(encoding="utf-8")
                )["inputs"]
            }
            self.assertEqual(items["input"]["kind"], "file")
            self.assertEqual(items["origin_dir"]["kind"], "directory")
            self.assertEqual(items["repository"]["kind"], "git-repository")
            self.assertEqual(items["shared"], {"from_entry": "e001", "name": "shared"})
            self.assertEqual(producer.name, "2030-01-01-e001-test")

    def test_target_change_preserves_identity_and_rejects_shared_consumers(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, document = fixture(
                root,
                './pyrun scripts/build.py --input "<source>"',
            )
            for name in ("old", "new"):
                target = entry / f"data/{name}"
                target.mkdir()
                (target / "manifest.json").write_text("{}\n", encoding="utf-8")
            (entry / "data.json").write_text(
                json.dumps(
                    {
                        "schema": "research-log-data/v6",
                        "inputs": [
                            {
                                "identity": {
                                    "algorithm": "identity-files-sha256-v1",
                                    "files": ["manifest.json"],
                                },
                                "kind": "directory",
                                "location": "data/old",
                                "name": "source",
                                "origin": True,
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            changed = sync(logical, "--change-target", "source=data/new")
            self.assertEqual(changed.returncode, 0, changed.stderr)
            item = json.loads((entry / "data.json").read_text(encoding="utf-8"))[
                "inputs"
            ][0]
            self.assertEqual(item["location"], "data/new")
            self.assertEqual(item["identity"]["files"], ["manifest.json"])

            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                './pyrun --cid other -- scripts/build.py --input "<source>"\n'
                "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            refused = sync(
                logical,
                "--change-target",
                "source=data/old",
                "--dry-run",
            )
            self.assertEqual(refused.returncode, 2)
            self.assertIn("command.sync.target.shared", refused.stderr)
            record = json.loads(refused.stdout.splitlines()[-1])["records"][0]
            self.assertEqual(record["command_consumers"], ["other"])
            self.assertEqual(record["owner"], "log data update")

    def test_wrong_add_kind_fails_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logical, entry, _ = fixture(
                root,
                './pyrun scripts/build.py --input "<source>"',
            )
            (entry / "data/source").mkdir()
            wrong_kind = sync(
                logical,
                "--add-origin",
                "source=data/source",
                "--dry-run",
            )
            self.assertEqual(wrong_kind.returncode, 2)
            self.assertIn("data.kind.conflict", wrong_kind.stderr)
            record = json.loads(wrong_kind.stdout.splitlines()[-1])["records"][0]
            self.assertEqual(record["required"], "file")
            self.assertFalse((entry / "data.json").exists())
            self.assertFalse((entry / "pyrun.json").exists())

    def test_shared_target_change_lists_command_evidence_and_entry_consumers(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory), './pyrun scripts/build.py --output "<result>"'
            )
            self.assertEqual(
                sync(logical, "--add-generated", "result=data/result.json").returncode,
                0,
            )
            document.write_text(
                document.read_text(encoding="utf-8")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                './pyrun --cid other -- scripts/build.py --input "<result>"\n'
                "```\n\n`Results:`\n\nPending.\n",
                encoding="utf-8",
            )
            (entry / "evidence.json").write_text(
                json.dumps(
                    {
                        "schema": "research-log-evidence/v5",
                        "records": [
                            {
                                "id": "value",
                                "document": "entries/2030-01-01-e001-test/e001.md",
                                "kind": "statistic",
                                "sources": [
                                    {
                                        "source": "<result>",
                                        "locator": {"select": [["value"]]},
                                    }
                                ],
                                "transformation": None,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            referencing = logical / "entries/2030-01-02-e002-reference"
            referencing.mkdir()
            (referencing / "e002.md").write_text("# Reference\n", encoding="utf-8")
            (referencing / "data.json").write_text(
                json.dumps(
                    {
                        "schema": "research-log-data/v6",
                        "inputs": [{"from_entry": "e001", "name": "result"}],
                    }
                ),
                encoding="utf-8",
            )

            same = sync(logical, "--change-target", "result=data/result.json")
            self.assertEqual(same.returncode, 0, same.stderr)
            refused = sync(
                logical,
                "--change-target",
                "result=data/moved.json",
                "--dry-run",
            )

            self.assertEqual(refused.returncode, 2)
            record = json.loads(refused.stdout.splitlines()[-1])["records"][0]
            self.assertEqual(record["command_consumers"], ["other"])
            self.assertEqual(record["evidence_consumers"], ["value"])
            self.assertEqual(
                record["cross_entry_consumers"], ["2030-01-02-e002-reference"]
            )
            self.assertEqual(record["owner"], "log data update")

    def test_missing_name_shows_file_and_directory_declaration_forms(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory), './pyrun scripts/build.py --output "<result>"'
            )

            refused = sync(logical, "--dry-run")

            self.assertEqual(refused.returncode, 2)
            record = json.loads(refused.stdout.splitlines()[-1])["records"][0]
            self.assertEqual(record["name"], "result")
            self.assertEqual(
                record["required_flags"],
                [
                    "--add-generated result=PATH",
                    "--add-generated-directory result=PATH",
                ],
            )
            self.assertFalse((entry / "data.json").exists())

    def test_missing_generated_producer_names_the_bootstrap_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                './pyrun scripts/build.py --input "<generated>"',
            )
            original = document.read_bytes()
            before = preserved_material(entry)
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    refused = sync(
                        logical,
                        "--add-generated",
                        "generated=data/generated.csv",
                        *(("--dry-run",) if dry_run else ()),
                    )
                    self.assertEqual(refused.returncode, 2)
                    self.assertIn("producer.missing", refused.stderr)
                    self.assertIn("<generated>", refused.stderr)
                    self.assertIn("--add-generated", refused.stderr)
                    self.assertIn("same sync", refused.stderr)
                    self.assertIn("--add-origin", refused.stderr)
                    if dry_run:
                        record = json.loads(refused.stdout.splitlines()[-1])[
                            "records"
                        ][0]
                        self.assertEqual(record["name"], "generated")
                        self.assertEqual(record["owner"], "log command sync")
                    self.assertEqual(document.read_bytes(), original)
                    self.assertEqual(
                        {path: path.read_bytes() for path in before}, before
                    )
                    self.assertFalse((entry / "data.json").exists())
                    self.assertFalse((entry / "pyrun.json").exists())

    def test_malformed_registry_requires_direct_repair_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory), "./pyrun scripts/build.py --count 1"
            )
            (entry / "data.json").write_text('{"schema":', encoding="utf-8")
            before = (entry / "data.json").read_bytes()
            malformed = sync(logical, "--dry-run")
            self.assertEqual(malformed.returncode, 2)
            self.assertIn("command.sync.registry.invalid", malformed.stderr)
            repair = json.loads(malformed.stdout.splitlines()[-1])["records"][0]
            self.assertEqual(repair["required_action"], "direct Repair")
            self.assertEqual((entry / "data.json").read_bytes(), before)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_success_creates_pending_no_output_member_without_observing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --count 2",
            )
            with (
                mock.patch(
                    "validation.commands._observe_script",
                    side_effect=AssertionError("must not observe script"),
                ),
                mock.patch(
                    "validation.commands.observe_fingerprint",
                    side_effect=AssertionError("must not observe inputs"),
                ),
            ):
                result = sync(logical)
            self.assertEqual(result.returncode, 0, result.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            execution = next(iter(state.commands["build"].executions.values()))
            self.assertTrue(execution.requires_reproduction)
            self.assertIsNone(execution.observed.script)
            self.assertEqual(execution.observed.inputs, ())
            self.assertEqual(execution.observed.outputs, ())

    def test_combined_declarations_and_policy_update(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py "
                '--input "<source>" --output "<result>"',
            )
            source = entry / "data/source.csv"
            source.write_text("value\n1\n")
            created = sync(
                logical,
                "--add-origin",
                f"source={source}",
                "--add-generated",
                "result=data/result.csv",
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            data = json.loads((entry / "data.json").read_text())
            self.assertEqual(
                [item["name"] for item in data["inputs"]], ["result", "source"]
            )
            before = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            identity, old = next(iter(before.commands["build"].executions.items()))
            document.write_text(
                document.read_text().replace(
                    "--cid build --",
                    "--cid build --auto-reproduce=false --exclusive --",
                )
            )
            updated = sync(logical)
            self.assertEqual(updated.returncode, 0, updated.stderr)
            after = (
                load_pyrun_state(
                    entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
                )
                .commands["build"]
                .executions[identity]
            )
            self.assertFalse(after.auto_reproduce)
            self.assertTrue(after.exclusive)
            self.assertEqual(after.observed, old.observed)
            self.assertEqual(after.requires_reproduction, old.requires_reproduction)

    def test_stale_member_requires_exact_retirement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                "for case in H J; do\n"
                '  ./pyrun --cid build -- scripts/build.py --case "$case"\n'
                "done",
            )
            first = sync(logical)
            self.assertEqual(first.returncode, 0, first.stderr)
            document.write_text(document.read_text().replace("H J", "J K"))
            refused = sync(logical)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("command.sync.execution.deletion_required", refused.stderr)
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            stale = next(
                identity
                for identity, execution in state.commands["build"].executions.items()
                if "H" in execution.recipe.parameters
            )
            retired = sync(logical, "--delete-stale-executions", "build")
            self.assertEqual(retired.returncode, 0, retired.stderr)
            current = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=Path(directory)
            )
            self.assertNotIn(stale, current.commands["build"].executions)

    def test_redundant_stale_acknowledgement_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun scripts/build.py --count 1",
            )
            self.assertEqual(sync(logical).returncode, 0)
            identity = next(
                iter(
                    load_pyrun_state(
                        entry / "pyrun.json",
                        entry_root=entry,
                        project_root=Path(directory),
                    )
                    .commands["build"]
                    .executions
                )
            )

            accepted = sync(
                logical,
                "--delete-stale-executions",
                "build",
                "--dry-run",
            )

            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn(identity, (entry / "pyrun.json").read_text())

    def test_stale_dry_run_returns_exact_retry_flags_without_diagnostic_write(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                "for case in H J; do\n"
                '  ./pyrun --cid build -- scripts/build.py --case "$case"\n'
                "done",
            )
            self.assertEqual(sync(logical).returncode, 0)
            document.write_text(document.read_text().replace("H J", "J K"))
            before = tuple(sorted(path.as_posix() for path in logical.rglob("*")))
            refused = sync(logical, "--dry-run")
            self.assertEqual(refused.returncode, 2)
            payload = json.loads(refused.stdout.splitlines()[-1])
            records = payload["records"]
            self.assertEqual(len(records), 1)
            self.assertEqual(
                records[0]["retry_flag"],
                "--delete-stale-executions build",
            )
            after = tuple(sorted(path.as_posix() for path in logical.rglob("*")))
            self.assertEqual(after, before)

    def test_second_file_failure_rolls_back_both_registries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                './pyrun --cid build -- scripts/build.py --input "<source>" --count 1',
            )
            source = entry / "data/source.csv"
            source.write_text("value\n1\n")
            self.assertEqual(
                sync(logical, "--add-origin", f"source={source}").returncode, 0
            )
            (entry / "data/changed.csv").write_text("value\n2\n")
            document.write_text(document.read_text().replace("--count 1", "--count 2"))
            before = {
                name: (entry / name).read_bytes()
                for name in ("e001.md", "data.json", "pyrun.json")
                if (entry / name).exists()
            }
            from log_commands import storage

            original = storage.atomic_write_text
            calls = 0

            def fail_second(path: Path, text: str) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("fixture second publication failure")
                original(path, text)

            with mock.patch(
                "log_commands.storage.atomic_write_text", side_effect=fail_second
            ):
                failed = sync(
                    logical,
                    "--delete-stale-executions",
                    "build",
                    "--change-target",
                    "source=data/changed.csv",
                )
            self.assertEqual(failed.returncode, 2)
            self.assertIn("fixture second publication failure", failed.stderr)
            self.assertGreaterEqual(calls, 2)
            after = {
                name: (entry / name).read_bytes()
                for name in ("e001.md", "data.json", "pyrun.json")
                if (entry / name).exists()
            }
            self.assertEqual(after, before)

    def test_unrelated_parse_failure_is_not_reported_or_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --count 1",
            )
            split = entry / "e001a.md"
            split.write_text(
                "# Split\n\n## Broken\n\n`Steps:`\n\n```bash\n"
                "./pyrun --cid unrelated -- scripts/build.py | tee output.txt\n"
                "```\n\n`Results:`\n\nUnavailable.\n"
            )
            summary = logical.parent / "study.md"
            summary.write_text(
                summary.read_text().replace(
                    ")\n", ")\n  [Split](study/entries/2030-01-01-e001-test/e001a.md)\n"
                )
            )
            result = sync(logical)
            self.assertEqual(result.returncode, 0, result.stderr)
            records = json.loads(result.stdout)["records"]
            self.assertFalse(
                any(item.get("status") == "unrelated-failure" for item in records)
            )
            selected = sync(logical, "--cid", "unrelated")
            self.assertEqual(selected.returncode, 2)

    def test_validation_still_reports_unsupported_command_fence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, _, _ = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py | tee output.txt",
            )
            validated = run_log(
                logical.parent,
                "validate",
                "run",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--format",
                "json",
            )
            self.assertEqual(validated.returncode, 0, validated.stderr)
            findings = run_log(
                logical.parent,
                "validate",
                "list",
                "findings",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "--format",
                "json",
            )
            self.assertEqual(findings.returncode, 0, findings.stderr)
            self.assertIn(
                "invocation.command.unsupported",
                {item["code"] for item in json.loads(findings.stdout)["items"]},
            )

    def test_competing_producer_blocks_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --output data/result.csv",
            )
            document.write_text(
                document.read_text() + "\n## Other\n\n`Steps:`\n\n```bash\n"
                "./pyrun --cid other -- scripts/build.py --output data/result.csv\n"
                "```\n\n`Results:`\n\nPending.\n"
            )
            result = sync(logical)
            self.assertEqual(result.returncode, 2)
            self.assertIn("command.sync.producer.ambiguous", result.stderr)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_rejected_competing_output_blocks_selected_sync(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                "./pyrun --cid build -- scripts/build.py --output data/result.csv",
            )
            document.write_text(
                document.read_text() + "\n## Broken\n\n`Steps:`\n\n```bash\n"
                "./pyrun --cid other -- scripts/build.py "
                "--output data/result.csv | tee x\n"
                "```\n\n`Results:`\n\nPending.\n"
            )
            result = sync(logical)
            self.assertEqual(result.returncode, 2)
            self.assertIn("command.sync.producer.unresolved", result.stderr)
            self.assertFalse((entry / "pyrun.json").exists())

    def test_removed_command_local_rename_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            logical, entry, document = fixture(
                Path(directory),
                './pyrun --cid build -- scripts/build.py --input "<source>"',
            )
            source = entry / "data/source.csv"
            source.write_text("value\n1\n")
            self.assertEqual(
                sync(logical, "--add-origin", f"source={source}").returncode, 0
            )
            document.write_text(
                document.read_text().replace("<source>", "<renamed>")
                + "\n## Other\n\n`Steps:`\n\n```bash\n"
                './pyrun --cid other -- scripts/build.py --input "<source>"\n'
                "```\n\n`Results:`\n\nPending.\n"
            )
            refused = sync(logical, "--rename", "source=renamed")
            self.assertEqual(refused.returncode, 2)
            self.assertIn("command.sync.cid.missing", refused.stderr)
            data = json.loads((entry / "data.json").read_text())
            self.assertEqual(data["inputs"][0]["name"], "source")


if __name__ == "__main__":
    unittest.main()
