"""Imported by every test module whose runs build a sandbox (esc_exec.sandbox): points `XDG_DATA_HOME` at a
throwaway directory for the whole test process, so sandbox homes never land in the developer's real
`~/.local/share/esc-ai/sandbox`."""
import atexit
import os
import shutil
import tempfile

if not os.environ.get("ESC_AI_TEST_DATA_HOME"):
    _data_home = tempfile.mkdtemp(prefix="esc-ai-test-data-")
    os.environ["ESC_AI_TEST_DATA_HOME"] = _data_home
    os.environ["XDG_DATA_HOME"] = _data_home
    atexit.register(shutil.rmtree, _data_home, True)
