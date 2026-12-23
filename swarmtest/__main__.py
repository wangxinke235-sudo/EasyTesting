"""Allow `python -m swarmtest`."""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
