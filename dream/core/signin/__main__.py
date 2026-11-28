"""python -m dream.core.signin signin <provider> [--code] [--open] | signout <provider> | status"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
