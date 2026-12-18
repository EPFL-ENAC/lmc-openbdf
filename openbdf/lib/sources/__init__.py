from pathlib import Path
from typing import Sequence

from openbdf.lib.sources.excel_source import DuplicateSheetNamesError, ExcelSheetSource
from openbdf.lib.sources.parquet_source import ParquetSheetSource
from openbdf.lib.sources.source import CompositeSheetSource, SheetSource

__all__ = [
    "CompositeSheetSource",
    "DuplicateSheetNamesError",
    "ExcelSheetSource",
    "ParquetSheetSource",
    "SheetSource",
    "sheet_source",
]


def sheet_source(files: Sequence[Path | str]) -> ExcelSheetSource | ParquetSheetSource | CompositeSheetSource:
    """Return one source for Excel and parquet files. Each parquet file is one sheet named by its file stem."""
    parquet_files = [file for file in files if Path(file).suffix.lower() == ".parquet"]
    excel_files = [file for file in files if Path(file).suffix.lower() != ".parquet"]
    if excel_files and parquet_files:
        return CompositeSheetSource([ExcelSheetSource(excel_files), ParquetSheetSource(parquet_files)])
    return ParquetSheetSource(parquet_files) if parquet_files else ExcelSheetSource(excel_files)
