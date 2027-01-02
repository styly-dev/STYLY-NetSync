"""Tests for --transform-broadcast-rate, from the command line to the server."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from loguru import logger

from styly_netsync.server import main


def _rate_given_to_server(*cli_args: str) -> float:
    """Run main() with a stand-in server and return the rate it was created with."""
    with (
        patch("sys.argv", ["styly-netsync-server", "--no-server-discovery", *cli_args]),
        patch("styly_netsync.server.NetSyncServer") as mock_server,
    ):
        # main() runs until it is interrupted; a failing start() ends it at once.
        mock_server.return_value.start.side_effect = SystemExit(1)
        try:
            with pytest.raises(SystemExit):
                main()
        finally:
            # main() reconfigures loguru onto pytest's captured stderr.
            logger.remove()

    rate: float = mock_server.call_args.kwargs["config"].transform_broadcast_rate
    return rate


@pytest.mark.parametrize(
    ("cli_args", "expected"),
    [
        ([], 10),
        (["--transform-broadcast-rate", "30"], 30),
        (["--transform-broadcast-rate", "0.5"], 0.5),
    ],
)
def test_rate_reaches_the_server(cli_args: list[str], expected: float) -> None:
    assert _rate_given_to_server(*cli_args) == expected


def test_cli_rate_wins_over_config_file(tmp_path: Path) -> None:
    config_file = tmp_path / "user.toml"
    config_file.write_text("transform_broadcast_rate = 20\n")

    from_file = ["--config", str(config_file)]
    assert _rate_given_to_server(*from_file) == 20
    assert _rate_given_to_server(*from_file, "--transform-broadcast-rate", "30") == 30


@pytest.mark.parametrize(
    ("value", "exit_code", "message"),
    [
        ("0", 1, "must be between 0.5 and 60 Hz"),
        ("61", 1, "must be between 0.5 and 60 Hz"),
        ("nan", 1, "must be between 0.5 and 60 Hz"),
        ("fast", 2, "invalid float value"),
    ],
)
def test_invalid_rate_stops_the_server_from_starting(
    value: str, exit_code: int, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch(
            "sys.argv", ["styly-netsync-server", f"--transform-broadcast-rate={value}"]
        ),
        patch("styly_netsync.server.NetSyncServer") as mock_server,
        pytest.raises(SystemExit) as excinfo,
    ):
        main()

    assert excinfo.value.code == exit_code
    mock_server.assert_not_called()
    output = capsys.readouterr()
    assert message in output.out + output.err
