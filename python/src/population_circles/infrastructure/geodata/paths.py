from pathlib import Path

# This is the checkout default for maintainer commands. Installed workflows pass their support
# root explicitly instead of discovering it from the private Python package location.
REPO_ROOT = Path(__file__).resolve().parents[5]
