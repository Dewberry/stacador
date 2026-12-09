"""Setuptools build hooks for the self-contained cdor test suite."""

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    """Copy the committed pytest suite beside the installed package, excluding generated and local-only data."""

    def run(self) -> None:
        """Build stacador, then add the files needed by `cdor test`."""
        super().run()
        root = Path(__file__).parent.resolve()
        suite = Path(self.build_lib) / "stacador" / "_test_suite"
        shutil.rmtree(suite, ignore_errors=True)
        suite.mkdir(parents=True)
        tests_root = root / "tests"

        def ignore(path: str, names: list[str]) -> set[str]:
            """Exclude caches, ignored local tests, and generated output from the bundled suite."""
            ignored = {name for name in names if name in {"__pycache__", ".pytest_cache"}}
            directory = Path(path)
            if directory == tests_root:
                ignored.add("tmp")
            elif directory == tests_root / "data":
                ignored.add("out_actual")
            return ignored

        if tests_root.is_dir():
            shutil.copytree(tests_root, suite / "tests", ignore=ignore, dirs_exist_ok=True)
        ignored = shutil.ignore_patterns("__pycache__", ".pytest_cache")
        shutil.copytree(root / "examples", suite / "examples", ignore=ignored, dirs_exist_ok=True)
        shutil.copytree(root / "src/stacador", suite / "src/stacador", ignore=ignored, dirs_exist_ok=True)
        (suite / "docs").mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / "docs/configuration.md", suite / "docs/configuration.md")


setup(cmdclass={"build_py": BuildPy})
