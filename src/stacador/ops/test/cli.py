"""The `cdor test` subcommand."""

import os
import shutil
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory


class TestCommand:
    """Run the test suite bundled with the installed stacador package."""

    name = "test"
    description = "Run the bundled pytest suite"

    def run_args(self, pytest_args: list[str]) -> int:
        """Show pytest help or run its bundled suite from any working directory."""
        import pytest

        if pytest_args in (["-h"], ["--help"]):
            print("usage: cdor test [pytest options] [tests/path.py::test_name]\n")
            try:
                return int(pytest.main(["--help"]))
            except BrokenPipeError:
                return 0
        resource = files("stacador") / "_test_suite"
        with TemporaryDirectory(prefix="stacador-tests-") as temp:
            suite = Path(temp) / "suite"
            if resource.is_dir():
                shutil.copytree(str(resource), suite)
            else:
                self._copy_checkout(suite)
            pytest_args = list(pytest_args)
            if pytest_args[:1] == ["--"]:
                pytest_args.pop(0)
            explicit_targets = any(argument.partition("::")[0].startswith("tests/") for argument in pytest_args)
            pytest_args = [self._bundle_path(argument, suite) for argument in pytest_args]
            targets = [] if explicit_targets else [str(suite / "tests")]
            previous = Path.cwd()
            try:
                os.chdir(suite)
                return pytest.main(["--rootdir", str(suite), "-rfEs", *targets, *pytest_args])
            finally:
                os.chdir(previous)

    @staticmethod
    def _copy_checkout(suite: Path) -> None:
        """Build a suite-shaped copy from source checkout directories."""
        root = next(
            (parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file()),
            None,
        )
        if root is None:
            raise RuntimeError("Could not find the source checkout root")
        tests_root = root / "tests"

        def ignore(path: str, names: list[str]) -> set[str]:
            ignored = {name for name in names if name in {"__pycache__", ".pytest_cache"}}
            if Path(path) == tests_root:
                ignored.update({"out_actual", "tmp"})
            return ignored

        suite.mkdir()
        shutil.copytree(tests_root, suite / "tests", ignore=ignore)
        shutil.copytree(root / "examples", suite / "examples", ignore=ignore)
        shutil.copytree(root / "src/stacador", suite / "src/stacador", ignore=ignore)
        (suite / "docs").mkdir()
        shutil.copy2(root / "docs/configuration.md", suite / "docs/configuration.md")

    @staticmethod
    def _bundle_path(argument: str, suite: Path) -> str:
        """Resolve repository-style test paths against the temporary suite."""
        path, marker, test = argument.partition("::")
        if not path.startswith("tests/"):
            return argument
        bundled = suite / path
        return f"{bundled}{marker}{test}"
