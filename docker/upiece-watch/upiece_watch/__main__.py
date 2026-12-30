import sys

from . import app

if __name__ == "__main__":
    if sys.argv[1:] == ["healthcheck"]:
        sys.exit(app.healthcheck())
    sys.exit(app.main())
