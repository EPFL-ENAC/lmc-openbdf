from pathlib import Path

import pytest
from openpyxl import load_workbook
from test_open import fill_required_horizontal, fill_required_vertical
from typer.testing import CliRunner

from openbdf.cli.save import save_openbdf_to_xlsx
from openbdf.lib.preprocessor import Preprocessor, PreprocessorError, load_preprocessor, run_preprocessor
from openbdf.main import app
from openbdf.model.building_bill_materials_slim import BuildingBillMaterialsSlimRecordBase
from openbdf.model.general_info import ProjectRecordBase
from openbdf.model.lca_results_full_wide import LCAResultsWideFullBase

runner = CliRunner()

HEADER = "from openbdf.lib.preprocessor import Preprocessor\n"

COPY_PREPROCESSOR = (
    HEADER
    + """import shutil


class CopyPreprocessor(Preprocessor):
    def run(self, inputs, output_dir, limit=None):
        collections = {}
        for path in inputs:
            target = output_dir / path.stem / path.name
            target.parent.mkdir()
            shutil.copy(path, target)
            collections[path.stem] = [target]
        return collections
"""
)


def write_module(tmp_path: Path, source: str) -> Path:
    path = tmp_path / "preprocessor.py"
    path.write_text(source)
    return path


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("", "exactly one Preprocessor subclass, found 0"),
        (
            HEADER
            + "class A(Preprocessor):\n    def run(self, inputs, output_dir): ...\n"
            + "class B(Preprocessor):\n    def run(self, inputs, output_dir): ...\n",
            "exactly one Preprocessor subclass, found 2",
        ),
        (HEADER + "class A(Preprocessor):\n    pass\n", "does not implement run"),
        (HEADER + "class A(Preprocessor):\n    def run(self, files, output_dir): ...\n", "(inputs, output_dir)"),
        (HEADER + "class A(Preprocessor):\n    def run(self, inputs, output_dir, limit): ...\n", "need a default"),
    ],
)
def test_load_preprocessor_rejects_a_class_that_breaks_the_contract(tmp_path: Path, source: str, message: str):
    with pytest.raises(PreprocessorError, match=message.replace("(", r"\(").replace(")", r"\)")):
        load_preprocessor(write_module(tmp_path, source))


def test_load_preprocessor_accepts_extra_parameters_with_defaults(tmp_path: Path):
    assert type(load_preprocessor(write_module(tmp_path, COPY_PREPROCESSOR))).__name__ == "CopyPreprocessor"


class Returns(Preprocessor):
    def __init__(self, result):
        self.result = result

    def run(self, inputs: list[Path], output_dir: Path) -> dict[str, list[Path]]:
        return self.result


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ([], "must return a dict"),
        ({"a/b": ["{file}"]}, "not a valid file name"),
        ({"..": ["{file}"]}, "not a valid file name"),
        ({"a": []}, "non-empty list"),
        ({"a": [1]}, "only paths"),
        ({"a": ["{missing}"]}, "do not exist"),
    ],
)
def test_run_preprocessor_rejects_an_invalid_result(tmp_path: Path, result, message: str):
    file = tmp_path / "file.xlsx"
    file.touch()
    if isinstance(result, dict):
        result = {
            name: [p.format(file=file, missing=tmp_path / "missing") if isinstance(p, str) else p for p in paths]
            for name, paths in result.items()
        }
    with pytest.raises(PreprocessorError, match=message):
        run_preprocessor(Returns(result), [], tmp_path)


def test_run_preprocessor_returns_paths(tmp_path: Path):
    file = tmp_path / "file.xlsx"
    file.touch()
    assert run_preprocessor(Returns({"a": [str(file)]}), [], tmp_path) == {"a": [file]}


def write_collection_inputs(tmp_path: Path) -> list[Path]:
    """A valid document "good" and a document "bad" with reject findings."""
    bad = tmp_path / "bad.xlsx"
    save_openbdf_to_xlsx(bad, None)

    good = tmp_path / "good.xlsx"
    save_openbdf_to_xlsx(good, None)
    workbook = load_workbook(good)
    fill_required_vertical(workbook["General Information"], ProjectRecordBase)
    bom = workbook["Bill of Materials"]
    fill_required_horizontal(bom, BuildingBillMaterialsSlimRecordBase)
    bom_codes = {cell.value: cell.column for cell in bom[2] if cell.value}
    bom.cell(row=9, column=bom_codes["material_id"], value="MAT-1")
    bom.cell(row=9, column=bom_codes["custom_material_name"], value="Concrete C30/37")
    bom.cell(row=9, column=bom_codes["material_weight_kg"], value=100)
    wide = workbook["LCA Result (Wide)"]
    fill_required_horizontal(wide, LCAResultsWideFullBase)
    wide_codes = {cell.value: cell.column for cell in wide[2] if cell.value}
    wide.cell(row=9, column=wide_codes["material_id"], value="MAT-1")
    workbook.remove(workbook["Project Material Database"])
    workbook.save(good)
    return [good, bad]


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_open_command_opens_each_collection_and_reports_the_failed_ones(tmp_path: Path, jobs: str):
    preprocessor = write_module(tmp_path, COPY_PREPROCESSOR)
    inputs = write_collection_inputs(tmp_path)
    output_dir = tmp_path / "out"
    kept = tmp_path / "kept"

    result = runner.invoke(
        app,
        [
            "open",
            *map(str, inputs),
            "-p",
            str(preprocessor),
            "-o",
            str(output_dir),
            "--keep-preprocessed",
            str(kept),
            "--jobs",
            jobs,
        ],
    )

    assert result.exit_code == 1
    assert "== good ==" in result.output
    assert "== bad ==" in result.output
    assert "Saved 1 of 2 collections." in result.output
    assert "Failed: bad" in result.output
    assert sorted(path.name for path in output_dir.iterdir()) == ["good.xlsx"]
    assert (kept / "bad" / "bad.xlsx").is_file()


def test_open_command_reports_a_preprocessor_error(tmp_path: Path):
    preprocessor = write_module(
        tmp_path,
        HEADER
        + "class A(Preprocessor):\n    def run(self, inputs, output_dir):\n        raise ValueError('need 3 files')\n",
    )
    workbook = tmp_path / "a.xlsx"
    workbook.touch()

    result = runner.invoke(app, ["open", str(workbook), "-p", str(preprocessor)])

    assert result.exit_code == 1
    assert "Error: need 3 files" in result.output


def test_open_command_rejects_jobs_without_preprocessor(tmp_path: Path):
    workbook = tmp_path / "a.xlsx"
    workbook.touch()

    result = runner.invoke(app, ["open", str(workbook), "--jobs", "2"])

    assert result.exit_code == 1
    assert "require --preprocessor" in result.output
