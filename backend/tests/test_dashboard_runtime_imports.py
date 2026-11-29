"""Smoke tests for dashboard page imports from the deployed Streamlit script directory."""

from pathlib import Path
import subprocess
import sys


def test_dashboard_views_import_from_dashboard_runtime_directory() -> None:
    """Sibling dashboard modules must import when Streamlit runs from dashboard/."""
    dashboard_dir = Path(__file__).resolve().parents[2] / "dashboard"
    result = subprocess.run(
        [sys.executable, "-c", "import sys, types; sys.modules[\'streamlit\'] = types.ModuleType(\'streamlit\'); from views import ai_scan, advanced_screener"],
        cwd=dashboard_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
