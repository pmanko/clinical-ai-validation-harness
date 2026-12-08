"""Backward-compatible alias to `clinical_eval_core.common.stats`."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module("clinical_eval_core.common.stats")
