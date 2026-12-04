"""Cloudera AI Workbench Application entry point.

In Workbench: Applications -> New Application -> Script: app/server.py
Configuration comes from the project's (or the Application's) environment variables,
for example:

    AUTH=knox  KNOX_HOST=knox.example.com  KNOX_TOPOLOGY=cdp-proxy-token

Workbench gives the port in CDSW_APP_PORT and expects the app on 127.0.0.1.
The MCP endpoint is then https://<subdomain>.<workbench-domain>/mcp
"""

import importlib
import os
import subprocess
import sys

PROJECT_ROOT = (
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if "__file__" in globals() else os.getcwd()
)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))

try:
    from cloudera_query_engines_mcp.server import run_workbench_app
except ImportError:
    # First start in a fresh pod: install the dependencies, then try again.
    requirements = os.path.join(PROJECT_ROOT, "requirements.txt")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", requirements])
    # Make Python look again: find the packages just installed, and forget any half-loaded
    # or older copies (a runtime image may ship an older `mcp`).
    importlib.invalidate_caches()
    for name in [m for m in sys.modules if m.split(".")[0] in ("mcp", "cloudera_query_engines_mcp")]:
        del sys.modules[name]
    from cloudera_query_engines_mcp.server import run_workbench_app

run_workbench_app()
