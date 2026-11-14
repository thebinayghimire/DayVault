"""Allow ``python -m dayvault`` to run the command line interface."""

from dayvault.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
