import subprocess

import pytest

from hardwaretest.ui import utils


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("mce", [True, False])
def test_kernel_journal_permissions(tmp_path, monkeypatch, readable, mce):
    journal = tmp_path / "journalctl"
    sudo = tmp_path / "sudo"
    journal.write_text(
        '#!/bin/sh\nif [ "$2" = "-q" ]; then\n'
        + ('echo "{}"\n' if readable else 'exit 1\n')
        + 'else echo "$@"; fi\n'
    )
    sudo.write_text('#!/bin/sh\necho sudo\nshift\nexec "$@"\n')
    for binary in (journal, sudo):
        binary.chmod(0o755)
    monkeypatch.setattr(utils, "_has_journalctl", lambda: True)
    monkeypatch.setattr(utils.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(utils.shutil, "which", lambda name, path=None: str(tmp_path / name))
    command = utils.build_mcelog_command() if mce else utils.build_klog_command()
    output = subprocess.check_output(command, text=True, timeout=3)
    assert output.split() == ([] if readable else ["sudo"]) + [
        "--no-pager", "-k", "-n", "50", "-f",
    ] + (["-g", "[Mm][Cc][Ee]"] if mce else [])
