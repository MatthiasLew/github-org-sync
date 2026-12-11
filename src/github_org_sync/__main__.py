import sys

from github_org_sync.cli import main

if __name__ == "__main__":
    argv = sys.argv[1:]
    if getattr(sys, "frozen", False) and not argv:
        argv = ["gui"]
    sys.exit(main(argv))
