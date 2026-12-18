from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from functools import cache
from typing import Any

from openbdf.lib.types.fields import field_metadata
from openbdf.lib.validation.errors import (
    AggregateAndSubModulesBothFilled,
    DeclaredIndicatorWithoutResults,
    MinorTotalSumMismatch,
    ModuleDInTotal,
    OpenBDFValidationError,
    ResultsWithoutIndicatorDeclaration,
    TotalSumMismatch,
)
from openbdf.model.enums.lca import LCIAMethodology
from openbdf.model.lca_results import (
    AC_STAGE_SUFFIXES,
    AGGREGATE_CHILDREN,
    GWP_TOTAL_STAGES,
    INDICATORS,
    STAGE_DISPLAY_BY_SUFFIX,
    SUB_MODULE_CHILDREN,
)
from openbdf.model.lca_results_full_wide import LCAResultsWideFullBase

WIDE_SHEET = "LCA Result (Wide)"
TALL_SHEET = "LCA Result (Tall)"

# A tall row names its stage with the enum value, a wide column with a suffix. The wide
# naming is the reference, so the suffix is resolved once for both sheets.
_SUFFIX_BY_STAGE = {stage.value: suffix for stage, suffix in GWP_TOTAL_STAGES}
# The whole-life total column has no tall row of its own.
_TALL_SUFFIXES = frozenset(_SUFFIX_BY_STAGE.values())

# The specification names a tolerance without giving a value, so a relative deviation of
# 1 per cent is the working choice. Below 5 per cent the mismatch is W011, at or above it E019.
_RELATIVE_TOLERANCE = Decimal("0.01")
_MINOR_DEVIATION = Decimal("0.05")


def result_units(project: Any) -> list[tuple[str, Any, list[Any]]]:
    """
    Return (label, wide row, tall rows) for each material and each element that carries results.

    A result row linked to a bill of materials row belongs to that material. Another result row
    belongs to its element, or to its material_id when it has no element_id. A material row of an
    element with results of its own is left out, because the element carries its results.
    """
    unlinked: dict[str, list[Any]] = defaultdict(lambda: [None, []])
    for wide in getattr(project, "lca_results_wide", None) or []:
        if getattr(wide, "building_bill_materials_slim_record", None) is None:
            unlinked[_unit_label(wide)][0] = wide
    for tall in getattr(project, "lca_results_tall", None) or []:
        if getattr(tall, "building_bill_materials_slim_record", None) is None:
            unlinked[_unit_label(tall)][1].append(tall)

    units = [
        (
            f"material {material.material_id}",
            material.lca_results_full_record,
            material.lca_results_tall_full_records or [],
        )
        for material in project.bill_of_materials
        if material.lca_results_full_record is not None
        or material.lca_results_tall_full_records
        or f"element {getattr(material, 'element_id', None)}" not in unlinked
    ]
    units.extend((label, wide, tall) for label, (wide, tall) in unlinked.items())
    return units


def _unit_label(result: Any) -> str:
    return f"element {result.element_id}" if result.element_id else f"material {result.material_id}"


def check_stage_totals(project: Any) -> list[OpenBDFValidationError]:
    """
    E017 to E019 and W011, on the wide results of each material or element. An aggregate stage
    and its sub-modules must not carry values beside each other, and the total column must
    match the sum over the modules A to C, with module D left out.
    """
    findings: list[OpenBDFValidationError] = []
    for label, wide, _ in result_units(project):
        if wide is None:
            continue
        for indicator in INDICATORS:
            code = indicator.code
            suffixes = {suffix for suffix, _ in wide_blocks().get(code, ()) if suffix and suffix != "total"}
            values = {suffix: getattr(wide, f"{code}_{suffix}", None) for suffix in suffixes}
            findings.extend(_check_stage_coexistence(label, code, values))
            findings.extend(_check_total(code, wide, values))
    return findings


def _check_stage_coexistence(label: str, code: str, values: dict[str, Any]) -> list[OpenBDFValidationError]:
    findings: list[OpenBDFValidationError] = []
    for aggregate, children in AGGREGATE_CHILDREN.items():
        if values.get(aggregate) is None:
            continue
        filled = [child for child in children if values.get(child) is not None]
        if filled:
            names = ", ".join(STAGE_DISPLAY_BY_SUFFIX.get(child, child) for child in filled)
            findings.append(
                AggregateAndSubModulesBothFilled(
                    f"Module {STAGE_DISPLAY_BY_SUFFIX.get(aggregate, aggregate)} and its sub-modules {names} "
                    f"are both populated for {label}",
                    source=WIDE_SHEET,
                )
            )
    return findings


def _check_total(
    code: str,
    wide: Any,
    values: dict[str, Any],
) -> list[OpenBDFValidationError]:
    total_code = f"{code}_total"
    total = getattr(wide, total_code, None)
    if total is None:
        return []
    ac_sum = _sum_ac_stages(values)
    if ac_sum is None:
        return []
    deviation = _relative_deviation(total, ac_sum)
    if deviation <= _RELATIVE_TOLERANCE:
        return []
    with_d = ac_sum + (values.get("d") or 0)
    if _relative_deviation(total, with_d) <= _RELATIVE_TOLERANCE:
        return [ModuleDInTotal("Module D must not be added to the whole-life total", source=WIDE_SHEET)]
    message = f"{total_code} is {total}, the modules sum to {ac_sum}"
    mismatch = MinorTotalSumMismatch if deviation < _MINOR_DEVIATION else TotalSumMismatch
    return [mismatch(message, source=WIDE_SHEET)]


def _sum_ac_stages(values: dict[str, Any]) -> Decimal | None:
    """Sum the modules A to C. An aggregate column stands in for its empty sub-modules."""
    stage_values: list[Decimal] = []
    for suffix in AC_STAGE_SUFFIXES:
        if suffix not in values:
            continue
        value = values[suffix]
        if value is None:
            value = _sum_children(suffix, values)
        if value is not None:
            stage_values.append(value)
    return sum(stage_values, Decimal(0)) if stage_values else None


def _sum_children(suffix: str, values: dict[str, Any]) -> Decimal | None:
    children = AGGREGATE_CHILDREN.get(suffix) or SUB_MODULE_CHILDREN.get(suffix)
    if children is None:
        return None
    child_values = [values[child] for child in children if values.get(child) is not None]
    return sum(child_values, Decimal(0)) if child_values else None


def _relative_deviation(value: Decimal, reference: Decimal) -> Decimal:
    """Return how far the value is from the reference, relative to the reference."""
    if value == reference:
        return Decimal(0)
    if reference == 0:
        return Decimal("Infinity")
    return abs(value - reference) / abs(reference)


@cache
def wide_blocks() -> dict[str, tuple[tuple[str, str], ...]]:
    """
    Map each indicator code to the (suffix, reference alignment) pairs of its wide columns.

    Indicator codes are not prefix free (`ap` matches `ap_ae_*`), so the longest code wins.
    """
    codes = sorted((indicator.code for indicator in INDICATORS), key=len, reverse=True)
    blocks: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for field in LCAResultsWideFullBase.model_fields.values():
        extra = field_metadata(field)
        field_code = extra.get("field_code") or ""
        code = next((code for code in codes if field_code == code or field_code.startswith(f"{code}_")), None)
        if code is None:
            continue
        blocks[code].append((field_code[len(code) + 1 :], extra.get("reference_alignment") or ""))

    return {code: tuple(columns) for code, columns in blocks.items()}


def check_declared_results(project: Any) -> list[OpenBDFValidationError]:
    """
    Compare the lca_<indicator>_declared flags of the project with the LCA results of its materials.

    A declared indicator must fill every result column whose reference alignment contains the
    chosen LCIA methodology, an undeclared indicator must fill none of them. The check is
    skipped when no methodology is given, and an empty flag means unknown.
    """
    methodology = getattr(project, "lcia_methodology", None)
    if methodology is None:
        return []

    findings: list[OpenBDFValidationError] = []
    for label, wide, tall in result_units(project):
        for indicator in INDICATORS:
            declared = getattr(project, f"lca_{indicator.code}_declared", None)
            if declared is None:
                continue
            findings.extend(
                _check_indicator(
                    label=label,
                    code=indicator.code,
                    declared=declared,
                    methodology=methodology,
                    wide=wide,
                    tall=tall,
                )
            )

    return findings


def _check_indicator(
    label: str,
    code: str,
    declared: bool,
    methodology: LCIAMethodology,
    wide: Any,
    tall: list[Any],
) -> list[OpenBDFValidationError]:
    columns = wide_blocks().get(code, ())
    aligned = [suffix for suffix, alignment in columns if methodology.value in alignment]

    wide_values = {suffix: getattr(wide, f"{code}_{suffix}", None) for suffix in dict.fromkeys(s for s, _ in columns)}
    tall_values = {
        suffix: getattr(row, code, None)
        for row in tall
        if (suffix := _SUFFIX_BY_STAGE.get(str(row.lca_stage_module_submodule))) is not None
    }

    findings: list[OpenBDFValidationError] = []
    if declared:
        missing = [suffix for suffix in aligned if wide_values.get(suffix) is None]
        if missing:
            findings.append(
                DeclaredIndicatorWithoutResults(
                    f"Indicator {code} is declared but carries no result in {', '.join(missing)} for {label}",
                    source=WIDE_SHEET,
                )
            )
        missing_tall = [suffix for suffix in aligned if suffix in _TALL_SUFFIXES and tall_values.get(suffix) is None]
        if missing_tall:
            findings.append(
                DeclaredIndicatorWithoutResults(
                    f"Indicator {code} is declared but carries no result in {', '.join(missing_tall)} for {label}",
                    source=TALL_SHEET,
                )
            )
    else:
        undeclared = [suffix for suffix, value in wide_values.items() if value is not None]
        if undeclared:
            findings.append(
                ResultsWithoutIndicatorDeclaration(
                    f"Indicator {code} carries a result in {', '.join(undeclared)} but is not declared for {label}",
                    source=WIDE_SHEET,
                )
            )
        undeclared_tall = [suffix for suffix, value in tall_values.items() if value is not None]
        if undeclared_tall:
            findings.append(
                ResultsWithoutIndicatorDeclaration(
                    f"Indicator {code} carries a result in {', '.join(undeclared_tall)} "
                    f"but is not declared for {label}",
                    source=TALL_SHEET,
                )
            )
    return findings
