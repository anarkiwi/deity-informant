"""Import each installed module that pyproject.toml does not tie to an extra."""

from importlib import import_module
from importlib.metadata import files
import sys
import tomllib


def modules(distribution):
    """Names of the Python sources and extension modules the distribution installs."""
    for file in files(distribution):
        if file.suffix in (".py", ".so"):
            parts = (*file.parts[:-1], file.name.partition(".")[0])
            yield ".".join(parts[: -1 if parts[-1] == "__init__" else None])


def imports(name):
    try:
        import_module(name)
    except ImportError:
        return False
    return True


def main():
    with open("pyproject.toml", "rb") as stream:
        project = tomllib.load(stream)
    extras = project["tool"]["boundaries"]["extras"]
    gated = {name for names in extras.values() for name in names}
    errors = sorted(
        f"{extra} is not an extra"
        for extra in extras.keys() - project["project"].get("optional-dependencies", {}).keys()
    )
    for name in sorted(set(modules(project["project"]["name"]))):
        needs_extra = any(f"{name}.".startswith(f"{prefix}.") for prefix in gated)
        if imports(name) == needs_extra and (name in gated or not needs_extra):
            errors.append(f"{name} {'imports without' if needs_extra else 'needs'} an extra")
        elif not needs_extra:
            print(name)
    sys.exit("\n".join(errors) or None)


if __name__ == "__main__":
    main()
