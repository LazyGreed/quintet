"""Adapter lookup. Real adapters are adapters/<harness>.py exposing `Adapter`; `fake` is for tests."""
import importlib
import os

from ..config import HARNESSES
from ..policy import Blocked


def get(harness):
    if harness not in HARNESSES:
        raise Blocked("unknown harness %r" % (harness,))
    # Hermetic test switch, set by the operator environment only: every harness name uses the scripted fake.
    if os.environ.get("QUINTET_RT_FAKE_ADAPTER") == "1":
        from . import fake
        return fake.Adapter(harness)
    try:
        mod = importlib.import_module("%s.%s" % (__name__, harness))
    except ImportError:
        raise Blocked("no runtime adapter installed for harness %r" % harness)
    return mod.Adapter()
