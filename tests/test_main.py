"""Starting the bridge as a process: by hand in a terminal, and over a pipe."""

import os
import signal
import subprocess
import sys

import pytest

COMMAND = [sys.executable, "-c", "from a2a_mcp_bridge import main; main()"]


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX pty")
def test_terminal_run_explains_itself_and_stops_on_ctrl_c():
    master, slave = os.openpty()
    proc = subprocess.Popen(
        COMMAND, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        first_line = proc.stderr.readline()
        assert b"waiting for an MCP client" in first_line
        # Let the SDK reach its blocking stdin read before interrupting.
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=5)
    finally:
        proc.kill()
        os.close(master)
        os.close(slave)
    assert proc.returncode == -signal.SIGINT
    assert out == b""
    assert b"Traceback" not in err


def test_piped_run_is_silent_and_exits_when_client_disconnects():
    result = subprocess.run(COMMAND, input=b"", capture_output=True, timeout=30)
    assert (result.returncode, result.stdout) == (0, b"")
    assert b"waiting for an MCP client" not in result.stderr
