"""Backward-compatible module alias to `clinical_eval_core.corpus_alignment`."""
import importlib
import sys

import harness.validate  # noqa: F401

sys.modules[__name__] = importlib.import_module("clinical_eval_core.corpus_alignment")
