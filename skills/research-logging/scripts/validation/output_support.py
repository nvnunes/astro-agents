"""Shared validation of current ``pyrun`` output-support signatures."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, NoReturn

from research_log_data import Fingerprint, InputResource

from .commands import Invocation
from .errors import MechanicalContractError
from .pyrun_outputs import (
    OutputSupport,
    PyrunOutputsFile,
    code_target_path,
    portable_output_path,
)
from .pyrun_state import (
    OutputOwnerIndex,
    PyrunExecution,
    PyrunFile,
    ResolvedExecutionOutput,
    associate_exact_execution,
    resolve_execution_output,
)


class OutputSupportValidationError(MechanicalContractError):
    """One exact current-output support failure."""


@dataclass(frozen=True)
class ResolvedOutputSupport:
    """The support identity covering one exact output or directory member."""

    subject: str
    key: str
    path: Path
    record: OutputSupport | None


@dataclass(frozen=True)
class ResolvedCodeSupport:
    """One logical code identity and its resolved regular-file target."""

    key: str
    path: Path
    resolved: Path


def supported_execution_output_directories(
    invocation: Invocation,
    state: PyrunFile,
    project_root: Path,
    owners: OutputOwnerIndex,
) -> tuple[str, ...]:
    """Return directory roots structurally owned by the exact execution.

    A matching directory observation establishes atomic ownership even when
    reproduction currentness cannot be established. No files are hashed here.
    """

    association = associate_exact_execution(
        state, invocation, project_root=project_root
    )
    if association is None:
        return ()
    observations = dict(association.execution.observed.outputs)
    supported = []
    for collection in invocation.collections:
        if (collection.direction, collection.mechanism) != ("output", "directory"):
            continue
        if collection.root is None:
            continue
        resolved = resolve_execution_output(
            invocation,
            collection.root,
            project_root=project_root,
            association=association,
            owners=owners,
        )
        observation = observations.get(resolved.key)
        if (
            resolved.association is not None
            and observation is not None
            and observation.algorithm in {"root", "directory-sha256-v1"}
        ):
            supported.append(collection.root)
    return tuple(supported)


def supported_legacy_output_directories(
    invocation: Invocation,
    support: PyrunOutputsFile,
    project_root: Path,
    current_inputs: Mapping[str, Fingerprint],
) -> tuple[str, ...]:
    """Return directory roots backed by matching legacy producer records."""

    supported = []
    for collection in invocation.collections:
        if (collection.direction, collection.mechanism) != ("output", "directory"):
            continue
        if collection.root is None:
            continue
        key = portable_output_path(
            collection.root,
            entry_root=support.entry_root,
            project_root=project_root,
        )
        record = support.outputs.get(key)
        if (
            record is not None
            and record.fingerprint.algorithm == "directory-sha256-v1"
            and not output_producer_mismatches(
                invocation,
                record,
                current_inputs=current_inputs,
                material=collection.root,
            )
        ):
            supported.append(collection.root)
    return tuple(supported)


def declared_output_resource(
    invocation: Invocation, path: Path
) -> InputResource | None:
    """Return the one declaration whose identity shape owns an output path."""

    canonical = path.resolve().as_posix()
    resources = {
        relationship.input_resource
        for relationship in invocation.outputs
        if relationship.input_resource is not None
        and relationship.input_resource.canonical_target == canonical
    }
    return next(iter(resources)) if len(resources) == 1 else None


def resolve_output_support(
    invocation: Invocation,
    material: str,
    *,
    entry_root: Path,
    project_root: Path,
    support: PyrunOutputsFile,
) -> ResolvedOutputSupport:
    """Resolve exact support, including an owning output-directory record."""

    material_path = Path(material).resolve()
    key = portable_output_path(
        material_path,
        entry_root=entry_root,
        project_root=project_root,
    )
    record = support.outputs.get(key)
    if record is not None:
        return ResolvedOutputSupport(material, key, material_path, record)
    covering = {
        Path(collection.root).resolve()
        for collection in invocation.collections
        if collection.direction == "output"
        and collection.mechanism == "directory"
        and collection.root is not None
        and _within(material_path, Path(collection.root).resolve())
    }
    if len(covering) > 1:
        _fail(
            "provenance.output.signature_unsupported",
            material,
            {"reason": "ambiguous_output_directory"},
        )
    if covering:
        path = next(iter(covering))
        key = portable_output_path(
            path,
            entry_root=entry_root,
            project_root=project_root,
        )
        return ResolvedOutputSupport(
            path.as_posix(), key, path, support.outputs.get(key)
        )
    return ResolvedOutputSupport(material, key, material_path, None)


def confirmed_output_record(
    invocation: Invocation,
    material: str,
    *,
    entry_root: Path,
    project_root: Path,
    support: PyrunOutputsFile,
) -> bool:
    """Return whether one exact producer output has a confirmed record."""

    resolved = resolve_output_support(
        invocation,
        material,
        entry_root=entry_root,
        project_root=project_root,
        support=support,
    )
    return resolved.record is not None and resolved.record.confirmed


def require_current_output_support(
    invocation: Invocation,
    resolved: ResolvedOutputSupport,
    *,
    current_output: Fingerprint,
    current_inputs: Mapping[str, Fingerprint],
    current_code: Mapping[str, Fingerprint] | None = None,
) -> OutputSupport:
    """Require one confirmed output record matching the current invocation."""

    material = resolved.subject
    key = resolved.key
    record = resolved.record
    if record is None:
        _fail(
            "provenance.output.unrecorded",
            material,
            {"output": key, "producer": invocation.identity},
        )
    if not record.confirmed:
        _fail(
            "provenance.output.reproduction_required",
            material,
            {"output": key, "producer": invocation.identity},
        )
    mismatches = output_producer_mismatches(
        invocation,
        record,
        current_inputs=current_inputs,
        material=material,
    )
    if record.fingerprint != current_output:
        mismatches.insert(0, "output_fingerprint")
    if current_code is not None and dict(record.code) != current_code:
        mismatches.append("code")
    if mismatches:
        _fail(
            "provenance.output.signature_mismatch",
            material,
            {
                "fields": mismatches,
                "output": key,
                "producer": invocation.identity,
            },
        )
    return record


def output_support_matches_invocation(
    invocation: Invocation,
    record: OutputSupport,
    *,
    current_inputs: Mapping[str, Fingerprint],
    material: str,
) -> bool:
    """Return whether stable authored fields associate support with a command."""

    try:
        expected_inputs = _output_signature_inputs(
            invocation, current_inputs=current_inputs, material=material
        )
    except OutputSupportValidationError:
        return False
    return (
        record.script.path == invocation.script_argument
        and _parameters_match(invocation, record.parameters)
        and set(dict(record.inputs)) == set(expected_inputs)
    )


def resolve_code_support(
    record: OutputSupport,
    *,
    entry_root: Path,
    subject: str,
) -> tuple[ResolvedCodeSupport, ...]:
    """Resolve one code mapping and reject unavailable or aliased targets."""

    return _resolve_code_support(record.code, entry_root=entry_root, subject=subject)


def _resolve_code_support(
    code: tuple[tuple[str, Fingerprint], ...],
    *,
    entry_root: Path,
    subject: str,
) -> tuple[ResolvedCodeSupport, ...]:
    result: list[ResolvedCodeSupport] = []
    identities: dict[str, str] = {}
    for key, _ in code:
        path = code_target_path(key, entry_root=entry_root)
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            _fail(
                "provenance.output.code_invalid",
                subject,
                {"code": key, "error": str(error), "reason": "unavailable"},
            )
        if not resolved.is_file():
            _fail(
                "provenance.output.code_invalid",
                subject,
                {"code": key, "reason": "not_regular_file"},
            )
        identity = resolved.as_posix()
        prior = identities.setdefault(identity, key)
        if prior != key:
            _fail(
                "provenance.output.code_invalid",
                subject,
                {
                    "code": sorted((prior, key)),
                    "reason": "duplicate_resolved_identity",
                },
            )
        result.append(ResolvedCodeSupport(key, path, resolved))
    return tuple(result)


def require_current_execution_output(
    invocation: Invocation,
    resolved: ResolvedExecutionOutput,
    *,
    current_output: Fingerprint,
    current_inputs: Mapping[str, Fingerprint],
) -> PyrunExecution:
    """Require current state associated with one exact command-owned output."""

    association = resolved.association
    if association is None:
        _fail(
            (
                "provenance.output.execution_unassociated"
                if resolved.owner is not None
                else "provenance.output.unrecorded"
            ),
            resolved.subject,
            {"output": resolved.key, "producer": invocation.identity},
        )
    execution = association.execution
    if execution.requires_reproduction:
        _fail(
            "provenance.output.reproduction_required",
            resolved.subject,
            {"output": resolved.key, "producer": invocation.identity},
        )
    observed = dict(execution.observed.outputs).get(resolved.key)
    if observed is None:
        _fail(
            "provenance.output.execution_unassociated",
            resolved.subject,
            {"output": resolved.key, "producer": invocation.identity},
        )
    mismatches: list[str] = []
    if observed != current_output:
        mismatches.append("output_fingerprint")
    expected_inputs = _output_signature_inputs(
        invocation, current_inputs=current_inputs, material=resolved.subject
    )
    if dict(execution.observed.inputs) != expected_inputs:
        mismatches.append("inputs")
    if mismatches:
        _fail(
            "provenance.output.signature_mismatch",
            resolved.subject,
            {
                "fields": mismatches,
                "output": resolved.key,
                "producer": invocation.identity,
            },
        )
    return execution


def execution_output_support_dict(
    execution: PyrunExecution, invocation: Invocation, output: str
) -> dict[str, object]:
    """Return the compatibility result projection for one associated output.

    This is a generated-result representation, not a ``PyrunOutputsFile`` or
    an execution-state conversion used for validation. Pending executions
    preserve unavailable observations as ``None`` in this projection.
    """

    fingerprint = dict(execution.observed.outputs).get(output)
    if fingerprint is None and not execution.requires_reproduction:
        _fail(
            "provenance.output.execution_unassociated",
            output,
            {"output": output, "producer": invocation.identity},
        )
    script = execution.observed.script
    if script is None and not execution.requires_reproduction:
        _fail(
            "provenance.output.signature_mismatch",
            output,
            {"fields": ["script_fingerprint"], "producer": invocation.identity},
        )
    return {
        "effective_code": (
            execution.observed.effective_code.as_dict()
            if execution.observed.effective_code is not None
            else None
        ),
        "confirmed": not execution.requires_reproduction,
        "fingerprint": fingerprint.as_dict() if fingerprint is not None else None,
        "inputs": {name: value.as_dict() for name, value in execution.observed.inputs},
        "parameters": list(invocation.parameters),
        "script": (
            {
                "fingerprint": script.as_dict(),
                "path": execution.recipe.script,
            }
            if script is not None
            else None
        ),
    }


def output_producer_mismatches(
    invocation: Invocation,
    record: OutputSupport,
    *,
    current_inputs: Mapping[str, Fingerprint],
    material: str,
) -> list[str]:
    """Return producer-signature fields that disagree with one invocation."""

    expected_inputs = _output_signature_inputs(
        invocation, current_inputs=current_inputs, material=material
    )
    mismatches: list[str] = []
    if record.script.path != invocation.script_argument:
        mismatches.append("script")
    if not _parameters_match(invocation, record.parameters):
        mismatches.append("parameters")
    if dict(record.inputs) != expected_inputs:
        mismatches.append("inputs")
    return mismatches


def _parameters_match(invocation: Invocation, recorded: tuple[str, ...]) -> bool:
    """Match path-era support after a path-identical named-output migration."""

    if recorded in {invocation.parameters, invocation.recipe_parameters}:
        return True
    aliases = {
        f"<{relationship.input_resource.name}>": relationship.input_resource.location
        for relationship in invocation.outputs
        if relationship.input_resource is not None
        and not relationship.input_resource.origin
    }
    normalized = []
    for parameter in invocation.parameters:
        if parameter in aliases:
            normalized.append(aliases[parameter])
            continue
        if parameter.startswith("-") and "=" in parameter:
            prefix, value = parameter.split("=", 1)
            if value in aliases:
                normalized.append(f"{prefix}={aliases[value]}")
                continue
        normalized.append(parameter)
    return tuple(normalized) == recorded


def _output_signature_inputs(
    invocation: Invocation,
    *,
    current_inputs: Mapping[str, Fingerprint],
    material: str,
) -> Mapping[str, Fingerprint]:
    expected: dict[str, Fingerprint] = {}
    for relationship in invocation.inputs:
        resource = relationship.input_resource
        if resource is None:
            _fail(
                "provenance.output.signature_unsupported",
                material,
                {"input": relationship.path, "producer": invocation.identity},
            )
        observed = current_inputs.get(resource.name)
        if observed is None:
            _fail(
                "provenance.output.signature_unsupported",
                material,
                {
                    "input": resource.name,
                    "producer": invocation.identity,
                    "reason": "current_observation_missing",
                },
            )
        prior = expected.setdefault(resource.name, observed)
        if prior != observed:
            _fail(
                "provenance.output.signature_unsupported",
                material,
                {"input": resource.name, "reason": "conflicting_observation"},
            )
    return expected


def _fail(code: str, subject: str, observed: object) -> NoReturn:
    raise OutputSupportValidationError(
        code,
        subject,
        observed,
        "Pyrun Output Support Records",
    )


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
