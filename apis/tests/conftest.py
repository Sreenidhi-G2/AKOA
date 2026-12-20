"""Tests run against the three-service fake cluster in tests/fakes.py, whatever AKOA_SERVICES is on your machine
and whatever the default in config.py is. Set before any test module imports the app."""
import os

os.environ["AKOA_SERVICES"] = "frontend,backend,db-service"
os.environ.pop("AKOA_EXECUTION_MODE", None)  # tests must never inherit a live setting
