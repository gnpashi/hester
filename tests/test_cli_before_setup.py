"""Server commands that need the mailbox say so before setup, instead of crashing."""

from agent.__main__ import main


def test_log_rules_and_export_before_setup(tmp_path, capsys):
    missing = str(tmp_path / "config.yaml")
    for argv in (["log", "--config", missing], ["rules", "list", "--config", missing],
                 ["export", "--out", "-", "--config", missing]):
        assert main(argv) == 1
        assert "isn't set up yet" in capsys.readouterr().err
