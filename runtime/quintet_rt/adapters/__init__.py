"""Adapter lookup. Real adapters are adapters/<harness>.py exposing `Adapter`; `fake` is for tests."""
import importlib
import os

from ..config import HARNESSES
from ..policy import Blocked


def fake_enabled():
    """Hermetic test switch: every harness name uses the scripted fake. Needs both variables; doctor warns."""
    return os.environ.get("QUINTET_RT_TESTING") == "1" and os.environ.get("QUINTET_RT_FAKE_ADAPTER") == "1"


def get(harness):
    if harness not in HARNESSES:
        raise Blocked("unknown harness %r" % (harness,))
    if fake_enabled():
        from . import fake
        return fake.Adapter(harness)
    try:
        mod = importlib.import_module("%s.%s" % (__name__, harness))
    except ImportError:
        raise Blocked("no runtime adapter installed for harness %r" % harness)
    return mod.Adapter()
