"""Backward-compatible module alias to `clinical_eval_core.context_store`."""
import importlib
import sys

import harness.validate  # noqa: F401

sys.modules[__name__] = importlib.import_module("clinical_eval_core.context_store")
