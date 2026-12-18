from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from enum import Enum
from typing import Any, Optional, TypeVar

import pandas as pd
from pydantic import ValidationError
from sqlmodel import SQLModel

from openbdf.lib.computed import fill_computed
from openbdf.lib.converters.lca_results import lca_results_wide_to_tall
from openbdf.lib.converters.translators import COMMON_CATEGORY_PROPERTIES, DocumentTranslator, PreprocessRule
from openbdf.lib.openbdf_tables import OpenBDFTables
from openbdf.lib.types.annotations import unwrap_optional
from openbdf.lib.types.fields import get_field_code
from openbdf.lib.types.values import parse_value, serialize_value
from openbdf.lib.validation.collect import _is_blank
from openbdf.lib.validation.errors import (
    DroppedLine,
    DuplicateFieldCode,
    ElementWithoutResult,
    OpenBDFValidationError,
    ResultIdConflict,
    ResultWithoutId,
    TypeMismatch,
    UnattachedResult,
    UnknownEnumValue,
    UnresolvedHeaderValue,
    findings_from_validation_error,
)
from openbdf.model.building_bill_materials_slim import BuildingBillMaterialsSlimRecordBase
from openbdf.model.enums.openbdf_enum import OpenBDFEnum
from openbdf.model.general_info import ProjectRecordBase
from openbdf.model.ingest import make_ingest_model
from openbdf.model.lca_results_full_tall import LCAResultsTallBase
from openbdf.model.lca_results_full_wide import LCAResultsWideFullBase
from openbdf.model.project_material_database import ProjectMaterialDatabaseBase
from openbdf.model.tables import (
    BuildingBillMaterialsSlimRecord,
    LCAResultsTallFullRecord,
    LCAResultsWideFullRecord,
    ProjectMaterialDatabaseRecord,
    ProjectRecord,
)

PROJECT_EXCLUDED_FIELDS = {"id", "bill_of_materials"}
BOM_EXCLUDED_FIELDS = {"id", "project_id", "project"}

# Result fields that identify or describe a row. Every other field holds a result value.
RESULT_KEY_FIELDS = frozenset({
    "element_id",
    "material_id",
    "lca_stage_module_submodule",
    "lca_stage",
    "lca_module",
    "lca_submodule",
    "process_year",
    "material_flow_type",
    "scenario_label",
})

RESULTS_EXCLUDED_FIELDS = {
    "id",
    "project_id",
    "project",
    "building_bill_materials_slim_record_id",
    "building_bill_materials_slim_record",
}

# Fields that take their value from the name of the filled column when no column maps to them.
HEADER_VALUE_FIELDS: dict[str, frozenset[str]] = {
    COMMON_CATEGORY_PROPERTIES["bom"]["name"]: frozenset({"common_material_name"}),
}


def build_field_code_to_name_map(
    model_cls: type[SQLModel],
    excluded_fields: Optional[set[str]] = None,
) -> dict[str, str]:
    """
    Build a mapping from field_code -> field_name for a model.
    """
    excluded_fields = excluded_fields or set()
    mapping: dict[str, str] = {}

    for field_name, field_info in model_cls.model_fields.items():
        if field_name in excluded_fields:
            continue
        field_code = get_field_code(field_name, field_info)
        mapping[field_code] = field_name

    return mapping


def project_to_dataframe(project: ProjectRecord | ProjectRecordBase) -> pd.DataFrame:
    """
    Convert a ProjectRecord into a dataframe with one row per attribute.

    Output columns:
    - field_code
    - field_name
    - attribute_name
    - value
    """
    rows: list[dict[str, Any]] = []
    fields = ProjectRecordBase.model_fields

    for field_name, field_info in fields.items():
        if field_name in PROJECT_EXCLUDED_FIELDS:
            continue

        rows.append({
            "field_code": get_field_code(field_name, field_info),
            "value": serialize_value(getattr(project, field_name, None)),
        })

    return pd.DataFrame(rows)


def bom_to_dataframe(
    items: list[BuildingBillMaterialsSlimRecord],
) -> pd.DataFrame:
    """
    Convert a list of BuildingBillMaterialsSlimRecord into a tabular dataframe.

    Columns use field_code values when available.
    """
    fields = BuildingBillMaterialsSlimRecord.model_fields

    included_fields: list[tuple[str, Any, str]] = []
    for field_name, field_info in fields.items():
        if field_name in BOM_EXCLUDED_FIELDS:
            continue
        field_code = get_field_code(field_name, field_info)
        included_fields.append((field_name, field_info, field_code))

    rows: list[dict[str, Any]] = []
    for item in items:
        row: dict[str, Any] = {}
        for field_name, _, field_code in included_fields:
            row[field_code] = serialize_value(getattr(item, field_name, None))
        rows.append(row)

    return pd.DataFrame(rows, columns=[field_code for _, _, field_code in included_fields])


ModelT = TypeVar("ModelT", bound=SQLModel)


def horizontal_to_dataframe(
    items: list[ModelT],
    model_cls: type[ModelT],
) -> pd.DataFrame:
    """
    Convert a list of BuildingBillMaterialsSlimRecord into a tabular dataframe.

    Columns use field_code values when available.
    """
    fields = model_cls.model_fields

    included_fields: list[tuple[str, Any, str]] = []
    for field_name, field_info in fields.items():
        field_code = get_field_code(field_name, field_info)
        included_fields.append((field_name, field_info, field_code))

    rows: list[dict[str, Any]] = []
    for item in items:
        row: dict[str, Any] = {}
        for field_name, _, field_code in included_fields:
            row[field_code] = serialize_value(getattr(item, field_name, None))
        rows.append(row)

    return pd.DataFrame(rows, columns=[field_code for _, _, field_code in included_fields])


def parse_finding(
    annotation: Any,
    raw_value: Any,
    field_code: str,
    source: str,
    row: int | None,
) -> OpenBDFValidationError:
    """Describe a cell that parse_value could not read as a field finding."""
    annotation, _ = unwrap_optional(annotation)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return UnknownEnumValue(f"Value {raw_value!r} is not a valid {annotation.__name__}", source=source, row=row)
    return TypeMismatch(
        f"Field {field_code} expects {getattr(annotation, '__name__', annotation)}", source=source, row=row
    )


def _header_value_plans(
    df: pd.DataFrame,
    fields: dict[str, Any],
    bound_fields: set[str],
    translator_category: str,
    document_translator: DocumentTranslator,
) -> list[tuple[str, Any, list[int]]]:
    """
    Plan the fields that no column maps to, but whose possible values name columns.

    A national sheet can carry an enum as a group of columns, one column per
    possible value, where the filled column names the value. The plan holds the
    field, its annotation and the positions of those columns.
    """
    plans: list[tuple[str, Any, list[int]]] = []
    for field_name in HEADER_VALUE_FIELDS.get(translator_category, frozenset()):
        if field_name in bound_fields or field_name not in fields:
            continue
        annotation, _ = unwrap_optional(fields[field_name].annotation)
        if not (isinstance(annotation, type) and issubclass(annotation, OpenBDFEnum)):
            continue
        known = set(document_translator.source_keys(annotation.__name__))
        positions = [position for position, column in enumerate(df.columns) if str(column) in known]
        if positions:
            plans.append((field_name, fields[field_name].annotation, positions))
    return plans


def _is_filled(value: Any) -> bool:
    """Return True for a cell that carries a value, counting zero as empty."""
    if value is None or pd.isna(value):
        return False
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ".")) != 0
        except ValueError:
            return bool(value.strip())
    return value != 0


def horizontal_from_dataframe(
    df: pd.DataFrame,
    model_cls: type[ModelT],
    translator_category: str,
    *,
    excluded_fields: set[str] | None = None,
    document_translator: DocumentTranslator | None = None,
    findings: list[OpenBDFValidationError] | None = None,
    drop_invalid: bool = False,
    rows: list[int] | None = None,
) -> list[ModelT]:
    """
    Build a list of model instances from a horizontal dataframe.
    If rows is given, it receives the sheet row of each returned instance.

    Dataframe columns are interpreted as field_code values.
    Unknown columns are ignored.

    Every row is read into an all-optional ingest model and then validated with
    model_cls. A row that fails validation is kept as read and its findings are
    added to the findings list, so one bad cell does not stop the pipeline.

    If drop_invalid is True, the rows that miss a required field are not kept and
    each of them is reported as an W005 warning.
    """
    if document_translator is None:
        document_translator = DocumentTranslator.default_openbdf_translator()
    if findings is None:
        findings = []

    fields = model_cls.model_fields
    code_to_name = build_field_code_to_name_map(
        model_cls,
        excluded_fields=excluded_fields,
    )
    name_to_code = {name: code for code, name in code_to_name.items()}
    ingest_cls = make_ingest_model(model_cls)

    # The column set is fixed for all rows, so translation, field resolution
    # and default parsing run once instead of once per row.
    column_plans: list[list[tuple[str, Any, PreprocessRule | None]]] = []
    seen_field_names: set[str] = set()
    for column in df.columns:
        column_plan: list[tuple[str, Any, PreprocessRule | None]] = []
        for translated_code in document_translator.translate(translator_category, str(column)):
            field_name = code_to_name.get(translated_code)
            if field_name is None:
                continue
            if field_name in seen_field_names:
                findings.append(
                    DuplicateFieldCode(
                        f"Field code {translated_code} is declared twice",
                        source=translator_category,
                    )
                )
            seen_field_names.add(field_name)
            column_plan.append((
                field_name,
                fields[field_name].annotation,
                document_translator.get_preprocess_rule(translator_category, field_name),
            ))
        column_plans.append(column_plan)

    header_plans = _header_value_plans(df, fields, seen_field_names, translator_category, document_translator)

    material_id_field = model_cls.model_fields.get("material_id")
    # A results sheet with no identifier column can pair with the bill of materials only by position.
    generate_material_ids = (
        material_id_field is not None
        and "material_id" not in seen_field_names
        and (material_id_field.is_required() or "element_id" not in seen_field_names)
    )
    material_id_columns = [
        position
        for position, column_plan in enumerate(column_plans)
        if any(field_name == "material_id" for field_name, _, _ in column_plan)
    ]
    # A bill of materials row with an empty material_id gets a row key, which fill_ids turns into a MAT-n.
    fill_empty_material_ids = (
        material_id_field is not None and material_id_field.is_required() and bool(material_id_columns)
    )
    generated_material_id_count = 0

    # parse_value returns only immutable scalars, so the parsed defaults can
    # be shared across all rows.
    default_plans: list[tuple[str, Any]] = []
    for field_code, default_field_name in code_to_name.items():
        default_value = document_translator.get_default(translator_category, field_code)
        if default_value is not None:
            default_plans.append((
                default_field_name,
                parse_value(fields[default_field_name].annotation, default_value, document_translator),
            ))

    items: list[ModelT] = []

    for row_index, row_values in zip(df.index, df.itertuples(index=False, name=None)):
        row = int(row_index) + 1
        kwargs: dict[str, Any] = {}
        row_findings: list[OpenBDFValidationError] = []
        failed_fields: set[str] = set()

        assignments: list[tuple[str, Any, PreprocessRule | None, Any]] = []
        for column_plan, raw_cell in zip(column_plans, row_values):
            for field_name, annotation, preprocess_rule in column_plan:
                assignments.append((field_name, annotation, preprocess_rule, raw_cell))

        for field_name, annotation, positions in header_plans:
            filled = [position for position in positions if _is_filled(row_values[position])]
            if len(filled) == 1:
                assignments.append((field_name, annotation, None, str(df.columns[filled[0]])))
                continue
            names = ", ".join(str(df.columns[position]).split("\n")[0] for position in filled)
            detail = f": {names}" if names else ""
            row_findings.append(
                UnresolvedHeaderValue(
                    f"Field {name_to_code.get(field_name, field_name)} needs exactly one filled column, "
                    f"found {len(filled)}{detail}",
                    source=translator_category,
                    row=row,
                )
            )

        for field_name, annotation, preprocess_rule, raw_cell in assignments:
            raw_value = raw_cell
            if preprocess_rule:
                result = preprocess_rule.execute(raw_value)
                if result.valid:
                    raw_value = result.value
                else:
                    raw_value = None

            try:
                kwargs[field_name] = parse_value(
                    annotation,
                    raw_value,
                    document_translator,
                )
            except (ValueError, ArithmeticError):
                kwargs[field_name] = None
                failed_fields.add(field_name)
                row_findings.append(
                    parse_finding(
                        annotation,
                        raw_value,
                        name_to_code.get(field_name, field_name),
                        translator_category,
                        row,
                    )
                )

        for field_name, default_parsed in default_plans:
            if kwargs.get(field_name) is not None:
                continue
            kwargs[field_name] = default_parsed

        if all(_is_blank(raw_cell) for raw_cell in row_values):
            continue

        if generate_material_ids:
            # One positional id per non-blank row. A row dropped by drop_invalid
            # still consumes an id, so the results rows keep their positional partner.
            generated_material_id_count += 1
            kwargs["material_id"] = f"MAT-{generated_material_id_count}"
        source_material_id = kwargs.get("material_id")
        if fill_empty_material_ids and not source_material_id:
            kwargs["material_id"] = f"row {row}"

        record = ingest_cls(**kwargs)
        try:
            # A None value means the sheet carries no value, so pydantic reports it
            # as a missing required field instead of a type mismatch.
            record = model_cls.model_validate(record.model_dump(exclude_none=True))
        except ValidationError as exc:
            row_findings.extend(
                findings_from_validation_error(
                    exc,
                    model_cls,
                    source=translator_category,
                    row=row,
                    skip_fields=frozenset(failed_fields),
                )
            )
            if drop_invalid and any(finding.code == "E001" for finding in row_findings):
                findings.append(
                    DroppedLine(
                        _dropped_line_message(row, source_material_id, row_findings),
                        material_id=kwargs.get("material_id"),
                        source=translator_category,
                        row=row,
                    )
                )
                continue

        findings.extend(row_findings)
        items.append(record)
        if rows is not None:
            rows.append(row)

    return items


def model_from_vertical_dataframe(
    project_df: pd.DataFrame,
    model_cls: type[ModelT],
    excluded_fields: set[str] | None = None,
    translator_category: str = COMMON_CATEGORY_PROPERTIES["project"]["name"],
    *,
    document_translator: DocumentTranslator | None = None,
    findings: list[OpenBDFValidationError] | None = None,
) -> ModelT:
    """
    Build a project model from a dataframe produced by project_to_dataframe().

    Expected columns:
    - field_code
    - value

    Extra columns are ignored.

    Every value is read into an all-optional ingest model and then validated with
    model_cls. A value that fails validation is kept as read and its findings are
    added to the findings list, so one bad cell does not stop the pipeline.
    """
    required_columns = {"field_code", "value"}
    missing = required_columns - set(project_df.columns)
    if missing:
        raise ValueError(f"Project dataframe is missing required columns: {sorted(missing)}")

    if document_translator is None:
        document_translator = DocumentTranslator.default_openbdf_translator()
    if findings is None:
        findings = []

    fields = model_cls.model_fields
    code_to_name = build_field_code_to_name_map(
        model_cls,
        excluded_fields=excluded_fields,
    )
    name_to_code = {name: code for code, name in code_to_name.items()}
    ingest_cls = make_ingest_model(model_cls)

    kwargs: dict[str, Any] = {}
    seen_field_names: set[str] = set()
    failed_fields: set[str] = set()
    field_rows: dict[str, int] = {}

    for row_index, row in project_df.iterrows():
        field_code = row["field_code"]
        row_number = int(row_index) + 1

        if pd.isna(field_code):
            continue

        field_codes = document_translator.translate(
            translator_category,
            str(field_code),
        )
        for field_code in field_codes:
            field_name = code_to_name.get(field_code)
            if field_name is None:
                continue

            if field_name in seen_field_names:
                findings.append(
                    DuplicateFieldCode(
                        f"Field code {field_code} is declared twice",
                        source=translator_category,
                        row=row_number,
                    )
                )
            seen_field_names.add(field_name)
            field_rows[field_name] = row_number

            annotation = fields[field_name].annotation
            try:
                kwargs[field_name] = parse_value(
                    annotation,
                    row["value"],
                    document_translator,
                )
            except (ValueError, ArithmeticError):
                kwargs[field_name] = None
                failed_fields.add(field_name)
                findings.append(
                    parse_finding(
                        annotation,
                        row["value"],
                        name_to_code.get(field_name, field_name),
                        translator_category,
                        row_number,
                    )
                )

    for field_code, field_name in code_to_name.items():
        if kwargs.get(field_name) is not None:
            continue
        default_value = document_translator.get_default(translator_category, field_code)
        if default_value is not None:
            field_info = fields[field_name]
            kwargs[field_name] = parse_value(
                field_info.annotation,
                default_value,
                document_translator,
            )

    record = ingest_cls(**kwargs)
    try:
        return model_cls.model_validate(record.model_dump(exclude_none=True))
    except ValidationError as exc:
        findings.extend(
            findings_from_validation_error(
                exc,
                model_cls,
                source=translator_category,
                row_by_field=field_rows,
                skip_fields=frozenset(failed_fields),
            )
        )
        return record


def project_from_dataframe(
    project_df: pd.DataFrame,
    document_translator: DocumentTranslator | None = None,
    *,
    findings: list[OpenBDFValidationError] | None = None,
) -> ProjectRecordBase:
    """
    Build a ProjectRecord from a dataframe produced by project_to_dataframe().

    Expected columns:
    - field_code
    - value

    Extra columns are ignored.
    """
    return model_from_vertical_dataframe(
        project_df,
        ProjectRecordBase,
        excluded_fields=PROJECT_EXCLUDED_FIELDS,
        translator_category=COMMON_CATEGORY_PROPERTIES["project"]["name"],
        document_translator=document_translator or DocumentTranslator(),
        findings=findings,
    )


def _dropped_line_message(row: int, material_id: Any, reasons: list[OpenBDFValidationError]) -> str:
    """Describe a dropped line and the reasons that made it invalid."""
    identifier = f" (material_id {material_id!r})" if material_id else ""
    return f"Row {row}: line dropped{identifier}: {'; '.join(reason.message for reason in reasons)}"


def bom_from_dataframe(
    bom_df: pd.DataFrame,
    document_translator: DocumentTranslator | None = None,
    *,
    findings: list[OpenBDFValidationError] | None = None,
    drop_invalid: bool = False,
) -> list[BuildingBillMaterialsSlimRecordBase]:
    """
    Build a list of BuildingBillMaterialsSlimRecordBase from a dataframe
    produced by bom_to_dataframe().

    If drop_invalid is True, lines that miss a required field are dropped
    and reported as W005 warnings.
    """
    if document_translator is None:
        document_translator = DocumentTranslator.default_openbdf_translator()
    return horizontal_from_dataframe(
        bom_df,
        BuildingBillMaterialsSlimRecordBase,
        COMMON_CATEGORY_PROPERTIES["bom"]["name"],
        excluded_fields=BOM_EXCLUDED_FIELDS,
        document_translator=document_translator,
        findings=findings,
        drop_invalid=drop_invalid,
    )


def project_material_database_from_dataframe(
    project_material_database_df: pd.DataFrame,
    document_translator: DocumentTranslator | None = None,
    *,
    findings: list[OpenBDFValidationError] | None = None,
) -> list[ProjectMaterialDatabaseBase]:
    """
    Build a list of ProjectMaterialDatabaseBase from a dataframe
    produced by the Project Material Database sheet.
    """
    return horizontal_from_dataframe(
        project_material_database_df,
        ProjectMaterialDatabaseBase,
        COMMON_CATEGORY_PROPERTIES["material_database"]["name"],
        document_translator=document_translator,
        findings=findings,
    )


def results_wide_from_dataframe(
    results_wide_df: pd.DataFrame,
    document_translator: DocumentTranslator | None = None,
    *,
    findings: list[OpenBDFValidationError] | None = None,
    rows: list[int] | None = None,
) -> list[LCAResultsWideFullBase]:
    """
    Build a list of LCAResultsWideFullBase from a dataframe produced
    by results_wide_to_dataframe().
    """
    return horizontal_from_dataframe(
        results_wide_df,
        LCAResultsWideFullBase,
        COMMON_CATEGORY_PROPERTIES["results_wide"]["name"],
        excluded_fields=RESULTS_EXCLUDED_FIELDS,
        document_translator=document_translator,
        findings=findings,
        rows=rows,
    )


ResultT = TypeVar("ResultT", LCAResultsWideFullRecord, LCAResultsTallFullRecord)


def link_results(
    results: list[ResultT],
    rows: Iterable[int],
    bill_of_materials: list[BuildingBillMaterialsSlimRecord],
    source: str,
    findings: list[OpenBDFValidationError],
    dropped_material_ids: frozenset[str] = frozenset(),
) -> list[tuple[ResultT, BuildingBillMaterialsSlimRecord | None]]:
    """
    Pair each result row with the bill of materials row of the same material_id, and fill the
    empty element_id of either side from the other.

    A row with no result value is skipped. A row with no identifier is dropped (E021), and so is
    a row of a dropped bill of materials line (W012). A row whose material_id is not in the bill
    of materials is kept without a link (W012). An element_id that differs from the one of the
    material row is E022.
    """
    bom_by_material = {bom.material_id: bom for bom in bill_of_materials}
    linked: list[tuple[ResultT, BuildingBillMaterialsSlimRecord | None]] = []
    for row, result in zip(rows, results, strict=True):
        if not _has_result_value(result):
            continue
        if not result.material_id and not result.element_id:
            findings.append(
                ResultWithoutId(
                    f"Row {row}: the result has no element_id and no material_id; the row was discarded",
                    source=source,
                    row=row,
                )
            )
            continue
        if result.material_id in dropped_material_ids:
            findings.append(
                UnattachedResult(
                    f"Row {row}: no bill of materials row has material_id {result.material_id!r}; "
                    "its line was dropped, so the result was discarded",
                    source=source,
                    row=row,
                )
            )
            continue
        bom = bom_by_material.get(result.material_id) if result.material_id else None
        if result.material_id and bom is None:
            findings.append(
                UnattachedResult(
                    f"Row {row}: no bill of materials row has material_id {result.material_id!r}",
                    source=source,
                    row=row,
                )
            )
        if bom is not None and result.element_id is None:
            result.element_id = bom.element_id
        elif bom is not None and bom.element_id is None:
            bom.element_id = result.element_id
        elif bom is not None and result.element_id != bom.element_id:
            findings.append(
                ResultIdConflict(
                    f"Row {row}: element_id {result.element_id!r} differs from {bom.element_id!r} "
                    f"of material_id {result.material_id!r} in the bill of materials",
                    source=source,
                    row=row,
                )
            )
        linked.append((result, bom))
    return linked


def _has_result_value(result: LCAResultsWideFullRecord | LCAResultsTallFullRecord) -> bool:
    return any(
        getattr(result, field_name) is not None
        for field_name in type(result).model_fields
        if field_name not in RESULT_KEY_FIELDS and field_name not in RESULTS_EXCLUDED_FIELDS
    )


def check_elements_without_result(
    bill_of_materials: list[BuildingBillMaterialsSlimRecord],
    results: list[LCAResultsWideFullRecord] | list[LCAResultsTallFullRecord],
) -> list[ElementWithoutResult]:
    """W013 for each bill of materials element_id that no result row carries. No results, no check."""
    if not results:
        return []
    result_elements = {result.element_id for result in results}
    missing = Counter(
        bom.element_id for bom in bill_of_materials if bom.element_id and bom.element_id not in result_elements
    )
    return [
        ElementWithoutResult(
            f"No LCA result row has element_id {element_id!r}, used by {count} bill of materials rows",
            source=COMMON_CATEGORY_PROPERTIES["bom"]["name"],
        )
        for element_id, count in missing.items()
    ]


def results_tall_from_dataframe(
    results_tall_df: pd.DataFrame,
    document_translator: DocumentTranslator | None = None,
    *,
    findings: list[OpenBDFValidationError] | None = None,
    rows: list[int] | None = None,
) -> list[LCAResultsTallBase]:
    """
    Build a list of LCAResultsTallBase from a dataframe produced
    by results_tall_to_dataframe().
    """
    return horizontal_from_dataframe(
        results_tall_df,
        LCAResultsTallBase,
        COMMON_CATEGORY_PROPERTIES["results_tall"]["name"],
        excluded_fields=RESULTS_EXCLUDED_FIELDS,
        document_translator=document_translator,
        findings=findings,
        rows=rows,
    )


def project_package_to_dataframes(
    project: ProjectRecord,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Convert a full ProjectRecord package into:
    - project dataframe
    - bill of materials dataframe
    """
    project_df = project_to_dataframe(project)
    bom_df = bom_to_dataframe(project.bill_of_materials or [])
    return project_df, bom_df


def project_package_from_tables(
    tables: OpenBDFTables,
    document_translator: DocumentTranslator | None = None,
    *,
    findings: list[OpenBDFValidationError] | None = None,
    draft: bool = False,
    drop_invalid: bool = False,
) -> ProjectRecord:
    """
    Reconstruct a ProjectRecord and attach its bill of materials from logical tables.

    In draft mode a missing project material database line is generated from the bill
    of materials, and so is every line when the sheet is missing. Every record is validated
    and its findings are added to the findings list, so the caller can report all of them
    and decide whether to export the file. The automatic fields are filled last, so the
    validation reads the derived values.

    If drop_invalid is True, bill of materials lines that miss a required
    field are dropped and a message is printed for each dropped line.
    """

    if document_translator is None:
        document_translator = DocumentTranslator.default_openbdf_translator()
    if findings is None:
        findings = []

    project_base = project_from_dataframe(tables.project, document_translator, findings=findings)
    bom_findings_start = len(findings)
    bill_of_materials_base = bom_from_dataframe(
        tables.bill_of_materials,
        document_translator,
        findings=findings,
        drop_invalid=drop_invalid,
    )

    project_material_database_base = (
        project_material_database_from_dataframe(
            tables.project_material_database,
            document_translator,
            findings=findings,
        )
        if tables.project_material_database is not None
        else []
    )

    project_material_database = [
        ProjectMaterialDatabaseRecord(**record.model_dump()) for record in project_material_database_base
    ]
    bill_of_materials = [BuildingBillMaterialsSlimRecord(**bom.model_dump()) for bom in bill_of_materials_base]
    dropped_material_ids = frozenset(
        finding.material_id
        for finding in findings[bom_findings_start:]
        if isinstance(finding, DroppedLine) and finding.material_id
    )

    results_wide: list[tuple[LCAResultsWideFullRecord, BuildingBillMaterialsSlimRecord | None]] = []
    if tables.results_wide is not None:
        wide_rows: list[int] = []
        results_wide = link_results(
            [
                LCAResultsWideFullRecord(**record.model_dump())
                for record in results_wide_from_dataframe(
                    tables.results_wide, document_translator, findings=findings, rows=wide_rows
                )
            ],
            wide_rows,
            bill_of_materials,
            COMMON_CATEGORY_PROPERTIES["results_wide"]["name"],
            findings,
            dropped_material_ids,
        )
        for result_wide, bom in results_wide:
            if bom is not None:
                bom.lca_results_full_record = result_wide

    results_tall: list[tuple[LCAResultsTallFullRecord, BuildingBillMaterialsSlimRecord | None]] = []
    if tables.results_tall is not None:
        tall_rows: list[int] = []
        results_tall = link_results(
            [
                LCAResultsTallFullRecord(**record.model_dump())
                for record in results_tall_from_dataframe(
                    tables.results_tall, document_translator, findings=findings, rows=tall_rows
                )
            ],
            tall_rows,
            bill_of_materials,
            COMMON_CATEGORY_PROPERTIES["results_tall"]["name"],
            findings,
            dropped_material_ids,
        )
    else:
        results_tall = [
            (result_tall, bom)
            for result_wide, bom in results_wide
            for result_tall in lca_results_wide_to_tall(result_wide, LCAResultsTallFullRecord)
        ]
    for result_tall, bom in results_tall:
        if bom is not None:
            bom.lca_results_tall_full_records.append(result_tall)
    findings.extend(check_elements_without_result(bill_of_materials, [result for result, _ in results_tall]))

    project = ProjectRecord(
        **project_base.model_dump(),
        bill_of_materials=bill_of_materials,
        project_material_database=project_material_database,
        lca_results_wide=[result for result, _ in results_wide],
        lca_results_tall=[result for result, _ in results_tall],
    )
    fill_computed(
        project,
        document_translator,
        findings=findings,
        generate_missing_lines=draft or tables.project_material_database is None,
    )

    return project
