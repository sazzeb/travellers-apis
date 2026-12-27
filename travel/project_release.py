"""Public command-line entry point."""

from travel.analytics.projection import main, project, records

__all__ = ["main", "project", "records"]

if __name__ == "__main__":
    main()
