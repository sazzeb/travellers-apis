"""Public command-line entry point."""

from travel.analytics.releases import COLUMNS, Source, build, main

__all__ = ["COLUMNS", "Source", "build", "main"]

if __name__ == "__main__":
    main()
