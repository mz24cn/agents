"""Tests for ``accessories/`` — code that does not live in this environment.

Everything in this directory drives the accessory side of the project: the ASR
service, the OCR MCP server, the online debugger, the adb verification-code
reader.  Those processes run in their own environment (the ASR service runs on
a different machine entirely), so this directory is deliberately *not* part of
the default lane: ``testpaths`` in ``pytest.ini`` omits it, and running them is
an explicit ``pytest tests/accessories``.

The ASR tests load real model runtimes in-process, and a missing or damaged
native library does not fail politely there: ``import torch`` can abort the
interpreter (SIGABRT, exit 134) and take the whole pytest process down with it.
A normal ``pytest.importorskip`` cannot catch that, because the process dies
instead of raising.  So the gate is evaluated in a *child* process, and the
engine files are not collected at all when the gate fails.
"""

import subprocess
import sys
from pathlib import Path

# Files that construct a real ASR engine (funasr / whisper / qwen) in-process.
_ENGINE_PREFIX = "test_asr_"

# What the gate asks the child interpreter to import.  Kept deliberately small:
# the failure we are defending against is the native layer, not the pure-python
# accessory code, which is importable almost anywhere.
_GATE_SNIPPET = "import torch"

_gate_cache = {}


def torch_importable():
    """True when this environment can import the ASR engine stack.

    Runs in a subprocess on purpose: an aborting import must not be able to
    kill the pytest process that is asking the question.
    """
    if "ok" not in _gate_cache:
        try:
            proc = subprocess.run(
                [sys.executable, "-c", _GATE_SNIPPET],
                capture_output=True,
                timeout=600,
            )
            _gate_cache["ok"] = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _gate_cache["ok"] = False
    return _gate_cache["ok"]


def _is_engine_file(path):
    return Path(str(path)).name.startswith(_ENGINE_PREFIX)


def pytest_ignore_collect(collection_path, config):
    """Do not even import the engine tests where the engine stack is absent.

    ``collection_path`` is this pytest's hookspec name (8+/9); the older ``path``
    spelling was retired.
    """
    if _is_engine_file(collection_path) and not torch_importable():
        return True
    return None


def pytest_report_header(config):
    """Say out loud why the engine tests vanished, instead of going quiet."""
    if not torch_importable():
        return (
            "accessories: ASR engine tests are not collected here "
            "(this environment cannot import torch) - run them on the host "
            "that runs accessories/ASR"
        )
    return None
