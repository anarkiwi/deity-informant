"""Check that the manifests among the paths on stdin, such as ``git ls-files`` prints, leave
family packages unpinned, share one version and get Dependabot updates. Dependabot updates the
members of a Cargo workspace with its root."""

from pathlib import Path
import sys
import tomllib

import yaml

FAMILY = (
    "deity-informant",
    "dejennings",
    "dezorkify",
    "gateburner",
    "jennings",
    "llvm-irbridge",
    "pyfixturecache",
    "pysayme",
    "pystoneburner",
    "stoneburner",
)
SEPARATORS = str.maketrans(dict.fromkeys("\"',;()", " "))


def ecosystem(path):
    """The Dependabot ecosystem and directory that update a manifest, if it is one."""
    name, directory = path.name, Path("/", path.parent).as_posix()
    if directory == "/.github/workflows":
        return "github-actions", "/"
    if name == "pyproject.toml" or "requirements" in name and path.suffix == ".txt":
        return "pip", directory
    if name == "Cargo.toml":
        return "cargo", directory
    if "Dockerfile" in name:
        return "docker", directory
    return None


def member(path, updated):
    """Whether a Cargo.toml is a member of a workspace whose root gets updates."""
    for root in path.parent.parents:
        manifest = root / "Cargo.toml"
        if ("cargo", Path("/", root).as_posix()) in updated and manifest.is_file():
            workspace = tomllib.loads(manifest.read_text(encoding="utf-8")).get("workspace", {})
            inner = path.parent.relative_to(root)
            if any(
                len(Path(pattern).parts) == len(inner.parts) and inner.match(pattern)
                for pattern in workspace.get("members", ())
            ):
                return True
    return False


def pins(text):
    """Exact version requirements on family packages."""
    for token in text.translate(SEPARATORS).split():
        name, pinned, _ = token.lstrip("[").partition("==")
        if pinned and name.partition("[")[0].lower().replace("_", "-").startswith(FAMILY):
            yield token


def version(data):
    """The version a pyproject.toml or Cargo.toml states itself, if it does."""
    table = data.get("project") or data.get("package") or data.get("workspace", {}).get("package")
    found = (table or {}).get("version")
    return {found} if isinstance(found, str) else set()


def main():
    updates = yaml.safe_load(Path(".github/dependabot.yml").read_bytes())["updates"]
    updated = {
        (update["package-ecosystem"], f"/{directory.strip('/')}")
        for update in updates
        for directory in update.get("directories", [update.get("directory", "/")])
    }
    errors, versions = [], set()
    for path in sorted(map(Path, sys.stdin.read().splitlines())):
        if not (found := ecosystem(path)):
            continue
        text = path.read_text(encoding="utf-8")
        errors += [f"{path}: {pin} pins a family package" for pin in pins(text)]
        if found not in updated and not (found[0] == "cargo" and member(path, updated)):
            errors.append(f"{path}: no Dependabot entry for {found}")
        if path.suffix == ".toml" and path.parent == Path():
            versions |= version(tomllib.loads(text))
    if len(versions) > 1:
        errors.append(f"versions differ: {sorted(versions)}")
    sys.exit("\n".join(errors) or None)


if __name__ == "__main__":
    main()
