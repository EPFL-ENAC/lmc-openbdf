from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from openbdf.lib.converters.lca_results import STAGES, derive_lca_stage_chain, lca_results_wide_to_tall
from openbdf.model.enums.lca import LCAStageOrModuleOrSubModule
from openbdf.model.tables import (
    LCAResultsTallFullRecord,
    LCAResultsWideFullRecord,
)


def wide_result(*, material_id: str | None = "mat-1", **values: Any) -> LCAResultsWideFullRecord:
    fields: dict[str, Any] = {
        "material_id": material_id,
        "gwp_total_a1_a3": Decimal(1),
        "gwp_total_total": Decimal(999),
        "building_bill_materials_slim_record_id": 42,
        **values,
    }
    return LCAResultsWideFullRecord(**fields)


def test_maps_all_supported_stages_in_stable_order():
    stage_values: dict[str, Any] = {
        f"gwp_f_{suffix}": Decimal(index) for index, (_, suffix) in enumerate(STAGES, start=1)
    }

    results = lca_results_wide_to_tall(
        wide_result(**stage_values),
        LCAResultsTallFullRecord,
    )

    assert [result.lca_stage_module_submodule for result in results] == [stage for stage, _ in STAGES]
    assert [result.gwp_f for result in results] == [Decimal(index) for index in range(1, len(STAGES) + 1)]


def test_combines_indicators_for_the_same_stage_and_omits_empty_stages():
    exact_value = Decimal("2.500")
    results = lca_results_wide_to_tall(
        wide_result(
            gwp_f_a4=exact_value,
            odp_a4=Decimal("0.003"),
            penrt_b6=Decimal(0),
            ap_c2=Decimal("7.25"),
        ),
        LCAResultsTallFullRecord,
    )

    assert [result.lca_stage_module_submodule for result in results] == [
        LCAStageOrModuleOrSubModule.A1_A3,
        LCAStageOrModuleOrSubModule.A4,
        LCAStageOrModuleOrSubModule.B6,
        LCAStageOrModuleOrSubModule.C2,
    ]
    assert results[1].gwp_f is exact_value
    assert results[1].odp == Decimal("0.003")
    assert results[1].ap is None
    assert results[2].penrt == Decimal(0)
    assert results[3].ap == Decimal("7.25")


def test_ignores_overall_summary_fields():
    results = lca_results_wide_to_tall(
        wide_result(odp_total=Decimal(123)),
        LCAResultsTallFullRecord,
    )

    assert len(results) == 1
    assert results[0].lca_stage_module_submodule is LCAStageOrModuleOrSubModule.A1_A3
    assert results[0].odp is None


def test_derives_lca_stage_module_and_submodule_from_the_enum_parent_chain():
    results = lca_results_wide_to_tall(
        wide_result(gwp_total_a5=Decimal(2), gwp_total_a5_1=Decimal(3)),
        LCAResultsTallFullRecord,
    )

    by_stage = {result.lca_stage_module_submodule: result for result in results}

    stage_row = by_stage[LCAStageOrModuleOrSubModule.A1_A3]
    assert stage_row.lca_stage is LCAStageOrModuleOrSubModule.A1_A3
    assert stage_row.lca_module is None
    assert stage_row.lca_submodule is None

    module_row = by_stage[LCAStageOrModuleOrSubModule.A5]
    assert module_row.lca_stage is LCAStageOrModuleOrSubModule.A4_A5
    assert module_row.lca_module is LCAStageOrModuleOrSubModule.A5
    assert module_row.lca_submodule is None

    submodule_row = by_stage[LCAStageOrModuleOrSubModule.A5_1]
    assert submodule_row.lca_stage is LCAStageOrModuleOrSubModule.A4_A5
    assert submodule_row.lca_module is LCAStageOrModuleOrSubModule.A5
    assert submodule_row.lca_submodule is LCAStageOrModuleOrSubModule.A5_1
    assert submodule_row.gwp_total == Decimal(3)
    assert submodule_row.gwp_f is None


@pytest.mark.parametrize("record_id", [42, None])
def test_copies_identifiers_without_attaching_relationships(record_id: int | None):
    wide = wide_result(element_id="ELM-1", building_bill_materials_slim_record_id=record_id)
    wide_before = wide.model_dump()

    results = lca_results_wide_to_tall(wide, LCAResultsTallFullRecord)

    assert all(result.element_id == "ELM-1" for result in results)
    assert all(result.material_id == "mat-1" for result in results)
    assert all(result.building_bill_materials_slim_record_id == record_id for result in results)
    assert all(result.building_bill_materials_slim_record is None for result in results)
    assert wide.model_dump() == wide_before


def test_converts_an_element_result_without_material_id():
    results = lca_results_wide_to_tall(wide_result(material_id=None, element_id="ELM-1"), LCAResultsTallFullRecord)

    assert [(result.element_id, result.material_id) for result in results] == [("ELM-1", None)]


def test_every_parent_category_is_a_member_of_the_same_enum():
    for member in LCAStageOrModuleOrSubModule:
        parent = member.parent_category
        assert parent is None or isinstance(parent, LCAStageOrModuleOrSubModule)


def test_stage_module_submodule_chain_from_parent_categories():
    assert derive_lca_stage_chain(LCAStageOrModuleOrSubModule.A5_1) == (
        LCAStageOrModuleOrSubModule.A4_A5,
        LCAStageOrModuleOrSubModule.A5,
        LCAStageOrModuleOrSubModule.A5_1,
    )
    assert derive_lca_stage_chain(LCAStageOrModuleOrSubModule.A1_A3) == (
        LCAStageOrModuleOrSubModule.A1_A3,
        None,
        None,
    )
