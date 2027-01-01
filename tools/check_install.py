"""Smoke-test DI in a clean, isolated wheel or source installation."""

import argparse
from importlib import import_module
from importlib.resources import files
from importlib.util import find_spec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", choices=("wheel", "sdist"))
    args = parser.parse_args()
    legacy = ("cloudchaymber", "awhbitahl", "darc_cyty", "levytayshun")
    installed = [name for name in legacy if find_spec(name) is not None]
    if installed:
        raise SystemExit(f"Legacy providers installed: {installed}")
    if find_spec("vagrant_moses") is not None:
        raise SystemExit("Base installation pulled in Vagrant Moses")
    profiles = import_module("deity_informant.profiles")
    for name in ("c64", "spectrum48", "spectrum128", "vectrex", "atari2600", "atari7800"):
        profiles.builtin(name)
    package = import_module("deity_informant")
    if package.NATIVE != (args.artifact == "wheel"):
        raise SystemExit(f"Unexpected native extension status for {args.artifact}")
    if not files(package).joinpath("cgen/harness.c").is_file():
        raise SystemExit("Missing C replay harness")
    if package.NATIVE:
        import_module("deity_informant.cgen")
    for module in ("memory_adapter.extents", "wholeprog", "sleigh"):
        import_module(f"deity_informant.{module}")


if __name__ == "__main__":
    main()
