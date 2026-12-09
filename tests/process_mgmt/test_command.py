"""Check what every `cdor` subcommand shares through the Command base class."""

import argparse
import logging

import pytest

from stacador.ops import cli
from stacador.process_mgmt.command import Command
from stacador.process_mgmt.summary import OperationSummary


class _Echo(Command):
    name = "echo"
    description = "Echo"
    logger = logging.getLogger("stacador.test.echo")

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--dryrun", action="store_true")

    def execute(self, arguments: argparse.Namespace, summary: OperationSummary) -> str:
        if arguments.catalog_path == "boom":
            raise ValueError("Object DNE: s3://bucket/key")
        return self.status(arguments)


def test_the_catalog_commands_are_registered_by_name() -> None:
    """Keep build, clear, and promote on the shared Command path."""
    assert sorted(cli.COMMANDS) == ["build", "clear", "promote"]
    assert all(isinstance(command, Command) and command.name == name for name, command in cli.COMMANDS.items())


def test_test_is_an_independent_pytest_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep cdor test outside the catalog command parser and its log-level option."""
    calls: list[list[str]] = []
    monkeypatch.setattr(cli.TEST_COMMAND, "run_args", lambda arguments: calls.append(arguments) or 0)

    assert cli.main(["test", "-q", "tests/core/test_semver.py"]) == 0
    assert calls == [["-q", "tests/core/test_semver.py"]]


def test_every_command_takes_the_catalog_path() -> None:
    """Add the shared argument before the command's own."""
    parser = argparse.ArgumentParser()
    _Echo().configure(parser)
    assert parser.parse_args(["catalog.yaml", "--dryrun"]).catalog_path == "catalog.yaml"


@pytest.mark.parametrize(("flags", "status"), [([], "completed"), (["--dryrun"], "validated")])
def test_status_follows_the_dry_run_flag(flags: list[str], status: str) -> None:
    """Report validated for a dry run and completed otherwise."""
    parser = argparse.ArgumentParser()
    _Echo().configure(parser)
    assert _Echo.status(parser.parse_args(["c.yaml", *flags])) == status


def test_run_returns_zero_and_logs_the_summary(caplog: pytest.LogCaptureFixture) -> None:
    """Log a Summary of Operation with the status the command returned."""
    parser = argparse.ArgumentParser()
    command = _Echo()
    command.configure(parser)
    with caplog.at_level(logging.INFO, logger=command.logger.name):
        assert command.run(parser.parse_args(["c.yaml"])) == 0
    assert "Operation: echo" in caplog.text and "Status: completed" in caplog.text


def test_run_reports_a_known_error_as_one_line_and_returns_one(caplog: pytest.LogCaptureFixture) -> None:
    """Return 1 and log a failure line, not a traceback, for the errors a command lists."""
    parser = argparse.ArgumentParser()
    command = _Echo()
    command.configure(parser)
    with caplog.at_level(logging.INFO, logger=command.logger.name):
        assert command.run(parser.parse_args(["boom"])) == 1
    assert "Echo failed: Object DNE: s3://bucket/key" in caplog.text
    assert "Status: failed" in caplog.text
