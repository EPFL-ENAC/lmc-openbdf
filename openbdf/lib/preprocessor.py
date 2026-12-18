"""Preprocessors split a dataset into collections of files that openbdf opens one by one."""

from __future__ import annotations

import importlib.util
import inspect
import os
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Sequence


class PreprocessorError(ValueError):
    """The preprocessor file, class or result does not satisfy the Preprocessor contract."""


class Preprocessor(ABC):
    """Base class of a preprocessor. A preprocessor file defines exactly one subclass."""

    @abstractmethod
    def run(self, inputs: list[Path], output_dir: Path) -> dict[str, list[Path]]:
        """Write the collections into output_dir and return their files by collection name.

        Each collection is opened as one document. Its name is the stem of its output workbook.
        Raise ValueError when the inputs are not valid.
        """


def load_preprocessor(path: Path | str) -> Preprocessor:
    """Load the Preprocessor subclass of a .py file and return an instance of it."""
    path = Path(path)
    if path.suffix != ".py" or not path.is_file():
        raise PreprocessorError(f"{path}: not a .py file")

    module_name = f"openbdf_preprocessor_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise PreprocessorError(f"{path}: cannot load the module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)

    classes = [
        value
        for value in vars(module).values()
        if isinstance(value, type)
        and issubclass(value, Preprocessor)
        and value is not Preprocessor
        and value.__module__ == module_name
    ]
    if len(classes) != 1:
        raise PreprocessorError(f"{path}: expected exactly one Preprocessor subclass, found {len(classes)}")
    cls = classes[0]
    if inspect.isabstract(cls):
        raise PreprocessorError(f"{path}: {cls.__name__} does not implement run")

    parameters = list(inspect.signature(cls.run).parameters.values())[1:]
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if [parameter.name for parameter in parameters[:2]] != ["inputs", "output_dir"] or any(
        parameter.kind not in positional for parameter in parameters[:2]
    ):
        raise PreprocessorError(f"{path}: {cls.__name__}.run must start with the parameters (inputs, output_dir)")
    variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    required = [
        parameter.name
        for parameter in parameters[2:]
        if parameter.default is inspect.Parameter.empty and parameter.kind not in variadic
    ]
    if required:
        raise PreprocessorError(f"{path}: {cls.__name__}.run parameters {required} need a default value")
    return cls()


def run_preprocessor(
    preprocessor: Preprocessor, inputs: Sequence[Path | str], output_dir: Path | str
) -> dict[str, list[Path]]:
    """Run the preprocessor and check its result: collection names that are file names, files that exist."""
    collections = preprocessor.run([Path(file) for file in inputs], Path(output_dir))
    if not isinstance(collections, dict):
        raise PreprocessorError(f"run must return a dict, got {type(collections).__name__}")

    checked: dict[str, list[Path]] = {}
    for name, files in collections.items():
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or any(separator and separator in name for separator in ("/", os.sep, os.altsep))
        ):
            raise PreprocessorError(f"Collection name {name!r} is not a valid file name")
        if not isinstance(files, (list, tuple)) or not files:
            raise PreprocessorError(f"Collection {name!r} must be a non-empty list of files")
        if not all(isinstance(file, (str, os.PathLike)) for file in files):
            raise PreprocessorError(f"Collection {name!r} must contain only paths")
        missing = [str(file) for file in files if not Path(file).is_file()]
        if missing:
            raise PreprocessorError(f"Collection {name!r} has files that do not exist: {missing}")
        checked[name] = [Path(file) for file in files]
    return checked
