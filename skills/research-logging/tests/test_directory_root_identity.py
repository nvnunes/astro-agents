"""Directory-root identity is explicit, digest-free, and lifecycle-compatible."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import research_log_data as DATA
from log_commands import data as DATA_COMMANDS
from log_commands.context import resolve_entry, resolve_log
from log_commands.model import DataUpdateArguments
from log_commands.reproduction_work_plan import ReproductionPlan
from reproduction_planning_test_support import _Fixture, prepare_plan
from research_log_cli_test_support import run_log, run_pyrun_process
from test_log_command_sync import fixture, sync
from test_log_evidence_sync import evidence, set_results
from test_research_log_validation_commands import _context, _discover
from test_research_log_validation_engine import (
    _convert_result_to_bundle,
    _evaluate,
    _log,
    _replace_bundle_with_pyrun_state,
    _replace_with_pyrun_state,
)
from validation.fingerprint_cache import FingerprintCache
from validation.pyrun_state import PyrunCommand, load_pyrun_state


class DirectoryRootIdentityTests(unittest.TestCase):
    def test_evidence_registration_defaults_to_root_and_reads_only_selected_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            logical, entry, document = fixture(
                root, "./pyrun --cid build -- scripts/build.py"
            )
            native = root / "native"
            native.mkdir()
            (native / "value.json").write_text('{"value":7}')
            (native / "opaque").symlink_to(native / "missing-payload")
            set_results(
                document,
                "`7`<!-- eid:number source=native/value.json "
                "select=/value render=integer -->",
            )
            result = evidence(
                logical,
                "sync",
                "--id",
                "number",
                "--add-origin-directory",
                f"native={native}",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            resource = DATA.load_data_file(
                entry / "data.json", entry_root=entry
            ).by_name["native"]
            self.assertEqual(resource.identity.as_dict(), {"mode": "root"})

    def test_reasserting_legacy_directory_serializes_byte_complete_without_downgrading(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            logical, entry, _ = fixture(
                root, './pyrun --cid build -- scripts/build.py --input-dir "<source>"'
            )
            native = root / "native"
            native.mkdir()
            (native / "payload.txt").write_text("retained")
            path = entry / "data.json"
            path.write_text(
                json.dumps(
                    {
                        "schema": DATA.DATA_SCHEMA,
                        "inputs": [
                            {
                                "name": "source",
                                "kind": "directory",
                                "origin": True,
                                "location": str(native),
                            }
                        ],
                    }
                )
            )
            result = sync(logical, "--add-origin-directory", f"source={native}")
            self.assertEqual(result.returncode, 0, result.stderr)
            resource = json.loads(path.read_text())["inputs"][0]
            self.assertEqual(resource["identity"], {"algorithm": "directory-sha256-v1"})

    def test_validation_preserves_member_evidence_checks_for_a_root_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            summary, document = _log(root)
            _, member, opaque = _convert_result_to_bundle(document)
            identity = _replace_bundle_with_pyrun_state(
                document, requires_reproduction=False
            )
            entry = document.parent
            fields = json.loads((entry / "data.json").read_text())
            next(item for item in fields["inputs"] if item["name"] == "results")[
                "identity"
            ] = {"mode": "root"}
            (entry / "data.json").write_text(json.dumps(fields))
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            execution = state.commands["model"].executions[identity]
            updated = replace(
                execution,
                observed=replace(
                    execution.observed,
                    outputs=(("data/bundle", DATA.Fingerprint("root")),),
                ),
            )
            state.path.write_text(
                replace(
                    state,
                    commands={"model": PyrunCommand({identity: updated})},
                ).serialized()
            )
            original_open = Path.open

            def checked_open(path, *args, **kwargs):
                if path == opaque:
                    raise AssertionError("root policy read an unselected payload")
                return original_open(path, *args, **kwargs)

            with mock.patch.object(Path, "open", checked_open):
                evaluation = _evaluate(summary)
                self.assertFalse(evaluation.attempt.findings)
                member.write_text("success_rate\n0.100\n")
                changed = _evaluate(summary)
            self.assertTrue(changed.attempt.findings)

    def test_validation_covers_root_input_members_without_fingerprinting_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            summary, document = _log(root)
            identity = _replace_with_pyrun_state(
                document,
                ("--input-catalog", "<catalog>", "--output-data", "data/results.csv"),
            )
            entry = document.parent
            catalog = entry / "data/catalog.csv"
            catalog.unlink()
            catalog.mkdir()
            (catalog / "payload.bin").write_bytes(b"opaque")
            fields = json.loads((entry / "data.json").read_text())
            fields["inputs"][0].update(kind="directory", identity={"mode": "root"})
            (entry / "data.json").write_text(json.dumps(fields))
            state = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            execution = state.commands["model"].executions[identity]
            updated = replace(
                execution,
                observed=replace(
                    execution.observed, inputs=(("catalog", DATA.Fingerprint("root")),)
                ),
            )
            state.path.write_text(
                replace(
                    state,
                    commands={"model": PyrunCommand({identity: updated})},
                ).serialized()
            )
            with mock.patch.object(
                DATA, "_hash_directory", side_effect=AssertionError("payload hash")
            ):
                evaluation = _evaluate(summary)
            self.assertFalse(evaluation.attempt.findings)
            self.assertGreater(evaluation.metrics["directory_root_observations"], 0)

    def test_root_inputs_round_trip_through_existing_reproduction_preparation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = _Fixture(root)
            entry = fixture.entry(1)
            raw, output = entry.root / "data/raw", entry.root / "data/output.txt"
            raw.write_text("seed")
            output.write_text("result")
            fixture.write_data(
                entry,
                [
                    fixture.item(entry, "raw", raw, origin=True),
                    fixture.item(entry, "output", output, origin=False),
                ],
            )
            fixture.evidence(entry, "output")
            identity, execution = fixture.execution(
                entry, "build", {"raw": raw}, {"output": output}
            )
            raw.unlink()
            raw.mkdir()
            (raw / "payload.bin").write_bytes(b"opaque")
            fields = json.loads((entry.root / "data.json").read_text())
            fields["inputs"][0].update(kind="directory", identity={"mode": "root"})
            (entry.root / "data.json").write_text(json.dumps(fields))
            execution = replace(
                execution,
                observed=replace(
                    execution.observed, inputs=(("raw", DATA.Fingerprint("root")),)
                ),
            )
            fixture.write_pyrun(entry, [(identity, execution)])
            with mock.patch.object(
                DATA, "_hash_directory", side_effect=AssertionError("payload hash")
            ):
                plan = prepare_plan(fixture, entry)
            self.assertTrue(plan.commands)
            self.assertTrue(
                any(
                    row["role"] == "input" and row["fingerprint"] == {"mode": "root"}
                    for row in plan.materials
                )
            )
            self.assertEqual(
                ReproductionPlan.from_json(plan.serialized().encode()), plan
            )

    def test_legacy_omission_remains_complete_and_writes_explicit_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory).resolve()
            (entry / "data/raw").mkdir(parents=True)
            payload = entry / "data/raw/result.txt"
            payload.write_text("first")
            declaration = {
                "schema": DATA.DATA_SCHEMA,
                "inputs": [
                    {
                        "name": "raw",
                        "kind": "directory",
                        "origin": True,
                        "location": "data/raw",
                    }
                ],
            }
            path = entry / "data.json"
            path.write_text(json.dumps(declaration))
            data = DATA.load_data_file(path, entry_root=entry)
            resource = data.by_name["raw"]
            self.assertEqual(
                resource.identity.as_dict(), {"algorithm": "directory-sha256-v1"}
            )
            first = DATA.observe_fingerprint(resource).fingerprint
            payload.write_text("second")
            self.assertNotEqual(first, DATA.observe_fingerprint(resource).fingerprint)
            rewritten = json.loads(data.canonical_json())
            self.assertEqual(
                rewritten["inputs"][0]["identity"], resource.identity.as_dict()
            )
            self.assertEqual(
                DATA.parse_fingerprint(first.as_dict(), "legacy", kind="directory"),
                first,
            )

    def test_root_observation_and_cache_never_read_or_enumerate_descendants(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "raw").mkdir()
            payload = root / "raw/payload.bin"
            payload.write_bytes(b"first")
            resource = DATA.build_root_directory(
                "raw", "raw", entry_root=root, origin=True
            )
            with (
                mock.patch.object(
                    DATA,
                    "_hash_directory",
                    side_effect=AssertionError("recursive hash"),
                ),
                mock.patch.object(
                    DATA,
                    "_hash_file_observation",
                    side_effect=AssertionError("payload read"),
                ),
                mock.patch.object(
                    DATA.os, "scandir", side_effect=AssertionError("recursive scan")
                ),
                FingerprintCache(root, writable=True) as cache,
            ):
                first = DATA.observe_fingerprint(resource)
                payload.write_bytes(b"changed")
                self.assertEqual(
                    first.fingerprint, cache.observe_resource(resource).fingerprint
                )
                self.assertEqual(cache.metrics.file_hashes, 0)
            self.assertEqual(first.fingerprint.as_dict(), {"mode": "root"})
            self.assertIsNone(first.fingerprint.digest)
            self.assertFalse(first.entries)
            self.assertEqual(
                DATA.parse_fingerprint(first.fingerprint.as_dict(), "raw"),
                first.fingerprint,
            )
            self.assertNotEqual(
                resource.observation_identity,
                replace(
                    resource, identity=DATA.ResourceIdentity("directory-sha256-v1")
                ).observation_identity,
            )
            with mock.patch.object(DATA.os, "access", return_value=False):
                with self.assertRaisesRegex(DATA.DataContractError, "root_unreadable"):
                    DATA.observe_fingerprint(resource)
            payload.unlink()
            (root / "raw").rmdir()
            with self.assertRaisesRegex(DATA.DataContractError, "data.target.missing"):
                DATA.observe_fingerprint(resource)

    def test_root_is_directory_only_and_cannot_carry_content_claims(self):
        for value in (
            {"mode": "root", "digest": "a" * 64},
            {"mode": "root", "algorithm": "sha256"},
            {"mode": "unknown"},
        ):
            with self.subTest(value=value):
                with self.assertRaises(DATA.DataContractError):
                    DATA.parse_fingerprint(value, "bad", kind="directory")
                with self.assertRaises(DATA.DataContractError):
                    DATA.parse_resource_identity(value, "bad", kind="directory")
        for kind in ("file", "git-repository"):
            with self.subTest(kind=kind):
                with self.assertRaises(DATA.DataContractError):
                    DATA.parse_fingerprint({"mode": "root"}, "bad", kind=kind)
                with self.assertRaises(DATA.DataContractError):
                    DATA.parse_resource_identity({"mode": "root"}, "bad", kind=kind)

    def test_static_discovery_keeps_root_inputs_and_atomic_output_bundles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            context = _context(root)
            for name in ("source", "result"):
                (context.entry_root / "data" / name).mkdir(parents=True)
            resources = tuple(
                DATA.build_root_directory(
                    name,
                    f"data/{name}",
                    entry_root=context.entry_root,
                    origin=name == "source",
                )
                for name in ("source", "result")
            )
            context = _context(root, resources)
            with mock.patch(
                "validation.commands.bounded_descendants",
                side_effect=AssertionError("descendants"),
            ):
                found = _discover(
                    './pyrun scripts/run.py --input-dir "<source>" '
                    '--output-dir "<result>"',
                    context,
                )
            self.assertFalse(found.failures)
            invocation = found.invocations[0]
            self.assertEqual(len(invocation.inputs), 1)
            self.assertEqual(len(invocation.outputs), 1)
            self.assertEqual(
                {item.mechanism for item in invocation.collections},
                {"root", "directory"},
            )
            self.assertEqual(
                invocation.outputs[0].input_resource.identity.as_dict(),
                {"mode": "root"},
            )

    def test_registration_execution_and_identity_updates_preserve_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            logical, entry, _ = fixture(
                root,
                './pyrun --cid build -- scripts/build.py --input-dir "<source>" '
                '--output-dir "<result>"',
            )
            source = root / "native"
            source.mkdir()
            (source / "payload.bin").write_bytes(b"opaque")
            (source / "unused-link").symlink_to(source / "payload.bin")
            registered = sync(
                logical,
                "--add-origin-directory",
                f"source={source}",
                "--add-generated-directory",
                "result=data/result",
            )
            self.assertEqual(registered.returncode, 0, registered.stderr)
            data = DATA.load_data_file(entry / "data.json", entry_root=entry)
            self.assertTrue(
                all(item.identity.as_dict() == {"mode": "root"} for item in data.inputs)
            )
            before = (entry / "data.json").read_bytes()
            again = sync(logical, "--add-origin-directory", f"source={source}")
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((entry / "data.json").read_bytes(), before)
            (entry / "scripts/build.py").write_text(
                "import argparse\nfrom pathlib import Path\n"
                "p=argparse.ArgumentParser()\np.add_argument('--input-dir')\np.add_argument('--output-dir')\n"
                "a=p.parse_args()\nt=Path(a.output_dir)\nt.mkdir()\n(t/'result.json').write_text('{\"value\":7}')\n"
            )
            pyrun = Path(__file__).resolve().parents[1] / "scripts/pyrun"
            (entry / "pyrun").symlink_to(pyrun)
            executed = run_pyrun_process(
                entry,
                "--cid",
                "build",
                "--",
                "scripts/build.py",
                "--input-dir",
                "<source>",
                "--output-dir",
                "<result>",
            )
            self.assertEqual(executed.returncode, 0, executed.stderr)
            saved = load_pyrun_state(
                entry / "pyrun.json", entry_root=entry, project_root=root
            )
            execution = next(iter(saved.commands["build"].executions.values()))
            self.assertFalse(execution.requires_reproduction)
            self.assertEqual(
                dict(execution.observed.inputs)["source"].as_dict(), {"mode": "root"}
            )
            self.assertEqual(
                dict(execution.observed.outputs)["data/result"].as_dict(),
                {"mode": "root"},
            )
            history = (entry / "pyrun.json").read_bytes()
            (source / "unused-link").unlink()
            changed = run_log(
                root,
                "data",
                "update",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "source",
                "--identity",
                "byte-complete",
            )
            self.assertEqual(changed.returncode, 0, changed.stderr)
            self.assertEqual((entry / "pyrun.json").read_bytes(), history)
            reset = run_log(
                root,
                "data",
                "update",
                "--path",
                str(logical),
                "--entry",
                "e001",
                "source",
                "--identity",
                "root",
            )
            self.assertEqual(reset.returncode, 0, reset.stderr)
            self.assertEqual((entry / "pyrun.json").read_bytes(), history)

    def test_legacy_identity_update_to_root_does_not_hash_the_old_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            logical, entry, _ = fixture(
                root, './pyrun --cid build -- scripts/build.py --input-dir "<source>"'
            )
            source = root / "native"
            source.mkdir()
            path = entry / "data.json"
            path.write_text(
                json.dumps(
                    {
                        "schema": DATA.DATA_SCHEMA,
                        "inputs": [
                            {
                                "name": "source",
                                "kind": "directory",
                                "origin": True,
                                "location": str(source),
                            }
                        ],
                    }
                )
            )
            context = resolve_entry(resolve_log(logical), "e001")
            with mock.patch.object(
                DATA, "_hash_directory", side_effect=AssertionError("payload hash")
            ):
                result = DATA_COMMANDS.update(
                    context,
                    DataUpdateArguments("source", None, None, ("root",), False),
                )
            self.assertTrue(result.changed)
            self.assertEqual(
                DATA.load_data_file(path, entry_root=entry)
                .by_name["source"]
                .identity.as_dict(),
                {"mode": "root"},
            )
