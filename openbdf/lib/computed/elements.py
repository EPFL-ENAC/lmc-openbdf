"""Derive the element ids, and the harmonised storey and element classification fields of every bill of materials row."""

from __future__ import annotations

import re
from typing import Any, Optional

from openbdf.lib.converters.translators import (
    COMMON_CATEGORY_PROPERTIES,
    FLOOR_LEVEL_CATEGORY,
    DocumentTranslator,
    PreprocessRule,
)
from openbdf.lib.validation.errors import OpenBDFValidationError
from openbdf.model.enums.buildings import AboveBelowGround
from openbdf.model.enums.element_classifications import OpenBDFBuildingElementClassification
from openbdf.model.tables import ProjectRecord

from .write import mapped_value, report_missing, write_automatic

BOM_SHEET = COMMON_CATEGORY_PROPERTIES["bom"]["name"]
ABOVE_BELOW_CATEGORY = AboveBelowGround.__name__

# The @INT rule is the parser's own way to take the number out of a label such as 'OG 2'.
INT_RULE = PreprocessRule.fromString("@INT")


def fill_ids(project: ProjectRecord, field_name: str, prefix: str) -> None:
    """
    Replace every value of field_name that is not in the form <prefix>-n with a <prefix>-n, the same
    for the same key in all sheets. Keys compare after trimming, with case. New numbers follow the
    highest <prefix>-n given, in the order of first appearance: bill of materials, wide results, tall results.
    """
    pattern = re.compile(rf"{prefix}-([0-9]+)")
    records = [
        record
        for sheet in ("bill_of_materials", "lca_results_wide", "lca_results_tall")
        for record in getattr(project, sheet, None) or []
    ]
    keys = [value.strip() if (value := getattr(record, field_name)) else None for record in records]
    highest = max((int(match.group(1)) for key in keys if key and (match := pattern.fullmatch(key))), default=0)
    new_ids: dict[str, str] = {}
    for record, key in zip(records, keys):
        if not key:
            setattr(record, field_name, None)
            continue
        if pattern.fullmatch(key) is None and key not in new_ids:
            highest += 1
            new_ids[key] = f"{prefix}-{highest}"
        setattr(record, field_name, new_ids.get(key, key))


def fill_bill_of_materials_elements(
    project: ProjectRecord,
    document_translator: DocumentTranslator | None,
    findings: list[OpenBDFValidationError],
) -> None:
    """Fill common_floor_level, common_above_below_ground and bec_openbdf, and never guess."""
    if document_translator is None:
        return

    missing_floor: set[Any] = set()
    missing_bec: set[Any] = set()

    for row in project.bill_of_materials:
        level, floor_unmapped = _floor_level(row.custom_floor_level, document_translator)
        if floor_unmapped:
            missing_floor.add(row.custom_floor_level)

        position, position_unmapped = mapped_value(
            Optional[AboveBelowGround],
            row.custom_floor_level,
            document_translator,
            ABOVE_BELOW_CATEGORY,
        )
        if level is not None and position is not None and level != 0:
            level = -abs(level) if position is AboveBelowGround.BELOW else abs(level)

        write_automatic(
            row,
            "common_floor_level",
            level,
            findings,
            source=BOM_SHEET,
            warn_missing=False,
            unmapped=floor_unmapped,
        )
        write_automatic(
            row,
            "common_above_below_ground",
            position if position is not None else _position(level),
            findings,
            source=BOM_SHEET,
            warn_missing=False,
            unmapped=position_unmapped,
        )

        bec, bec_unmapped = mapped_value(
            Optional[OpenBDFBuildingElementClassification],
            row.bec_custom,
            document_translator,
            OpenBDFBuildingElementClassification.__name__,
        )
        if bec_unmapped:
            missing_bec.add(row.bec_custom)
        write_automatic(
            row,
            "bec_openbdf",
            bec,
            findings,
            source=BOM_SHEET,
            warn_missing=False,
            unmapped=bec_unmapped,
        )

    report_missing(missing_floor | missing_bec, findings, source=BOM_SHEET)


def _floor_level(label: str | None, translator: DocumentTranslator) -> tuple[int | None, bool]:
    """Return the OpenBDF floor number of a storey label and whether that label has no mapping."""
    if label is None:
        return None, False

    translated = translator.translate(FLOOR_LEVEL_CATEGORY, label)[0]
    try:
        return int(float(str(translated))), False
    except (TypeError, ValueError):
        pass

    if translated != label:
        # The sheet matched the label and left the number out, so the label states no number.
        return None, False

    parsed = INT_RULE.execute(label)
    if parsed.valid:
        return int(parsed.value), False
    return None, True


def _position(level: int | None) -> AboveBelowGround | None:
    """Return the above/below position of a floor number. Ground level is above the natural ground."""
    if level is None:
        return None
    return AboveBelowGround.BELOW if level < 0 else AboveBelowGround.ABOVE
