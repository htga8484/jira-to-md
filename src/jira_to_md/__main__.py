"""
Module entry point — makes `python -m jira_to_md ...` work.

This is the same function the `jira-to-md` console script invokes
(registered in pyproject.toml as `jira-to-md = "jira_to_md.cli:main"`).
The `python -m` form is useful when the console script isn't on the
user's PATH (e.g. inside an unactivated virtual environment).
"""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
