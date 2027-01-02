#!/usr/bin/env python3
"""Every internal link in the documents, resolved: the file, and the anchor.

A link a reader cannot follow is a link the tree does not have.  This walks
``docs/**/*.md`` and ``README.md``, takes every ``[text](target)`` naming a file of
the tree or an anchor, and checks that the file exists and that a ``#anchor``
names a heading of it --
GitHub's own slug: lower case, punctuation dropped, spaces to hyphens,
duplicates suffixed ``-1``, ``-2``.  A target with neither a path separator nor
a file extension is pseudocode in a document, not a link.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = ("http:", "https:", "mailto:")
SUFFIXES = {".md", ".json", ".py", ".yml", ".yaml", ".sh", ".txt", ".toml"}


def links(text):
    """``(label, target)`` of each ``[label](target)`` in ``text``."""
    parts = text.split("](")
    for before, after in zip(parts, parts[1:]):
        _, opened, label = before.rpartition("[")
        target, closed, _ = after.partition(")")
        plain = not {"]", "^"} & set(label) and target.split() == [target]
        if opened and closed and plain:
            yield label, target


def names_file(target):
    """Whether ``target`` has a path separator or a document's extension."""
    return "/" in target or Path(target).suffix in SUFFIXES


def slug(text):
    """A heading's GitHub anchor: its text, lowered, punctuation out, spaces in."""
    for label, target in list(links(text)):
        text = text.replace(f"[{label}]({target})", label)
    kept = (c for c in text.lower() if c.isalnum() or c == "-" or c.isspace())
    return "-".join("".join(kept).split())


def headings(text):
    """The text of each Markdown heading."""
    for line in text.splitlines():
        title = line.lstrip("#")
        if 0 < len(line) - len(title) < 7 and title[:1].isspace():
            yield title.strip()


def anchors(path):
    """Every anchor a file offers, duplicates numbered as GitHub numbers them."""
    seen, out = {}, set()
    for head in headings(path.read_text()):
        s = slug(head)
        n = seen.get(s, 0)
        seen[s] = n + 1
        out.add(s if not n else "%s-%d" % (s, n))
    return out


def check(documents):
    """One line per broken link: the file, the link and what is missing."""
    bad = []
    for src in documents:
        for _, target in links(src.read_text()):
            if target.startswith(SKIP):
                continue
            name, _, anchor = target.partition("#")
            if name and not names_file(name):
                continue  # `tick0cmd[newfx](A=newparam[X])` is a program, not a link
            dest = (src.parent / name).resolve() if name else src
            if not dest.is_file():
                bad.append("%s -> %s: no such file" % (src.relative_to(ROOT), target))
            elif anchor and anchor not in anchors(dest):
                bad.append("%s -> %s: no such anchor" % (src.relative_to(ROOT), target))
    return bad


def references(sources):
    """Resolve section references in package docstrings and comments."""
    for src in sources:
        for number, line in enumerate(src.read_text().splitlines(), 1):
            for reference in line.split("docs/")[1:]:
                name, sep, title = reference.replace("``", "").partition(".md, *")
                section, end, _ = title.partition("*")
                if sep and end:
                    path = ROOT / "docs" / (name + ".md")
                    if not path.is_file() or slug(section) not in anchors(path):
                        yield f"{src}:{number} -> {path}#{slug(section)}"


def files():
    """The documents this repository publishes: ``docs/**/*.md`` and the README."""
    return sorted((ROOT / "docs").rglob("*.md")) + [ROOT / "README.md"]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="doclinks.py", description=__doc__.splitlines()[0])
    ap.parse_args(argv)
    got = files()
    bad = check(got)
    bad.extend(references((ROOT / "deity_informant").rglob("*.py")))
    for line in bad:
        print(line)
    print("%d documents, %d broken links" % (len(got), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
