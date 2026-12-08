"""The order `apod images rebuild` builds the images in: each after the images it is built on.

apod-broker images-order [--list] NAME FILE [NAME FILE]...: prints the names, one per line, each
after those its Containerfile FILE uses. An image uses another when a FROM, a COPY --from or a RUN
--mount's from= names it (NAME or localhost/NAME, untagged or :latest; a FROM's ${ARG} takes the
default of an ARG before the first FROM), unless the name is one of its own stages or itself.
Otherwise the order given stays. Images that use each other in a loop: exit 2, unless --list
(the listing then warns and keeps the given order).
"""
import re
import shlex
import sys

HEREDOC = re.compile(r"<<(-?)([\"']?)([A-Za-z_][A-Za-z0-9_]*)\2")
VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-+]([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")


def instructions(text):
    """The Containerfile's instructions, each as one string: comments and blank lines left out,
    continued lines joined, heredoc bodies skipped (their lines aren't instructions)."""
    lines = text.splitlines()
    escape = "\\"
    for line in lines:  # parser directives: comments at the very top
        m = re.match(r"\s*#\s*(\w+)\s*=\s*(\S+)", line)
        if not m:
            break
        if m.group(1).lower() == "escape" and m.group(2) in ("\\", "`"):
            escape = m.group(2)
    i, n = 0, len(lines)
    while i < n:
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        parts = []
        while line.endswith(escape):
            parts.append(line[:-1])
            line = ""
            while i < n:
                nxt = lines[i].strip()
                i += 1
                if nxt and not nxt.startswith("#"):
                    line = nxt
                    break
            if not line:
                break
        parts.append(line)
        inst = " ".join(parts)
        for m in HEREDOC.finditer(inst):  # each heredoc's body ends at a line that is its word
            while i < n and (lines[i].lstrip("\t") if m.group(1) else lines[i]).rstrip("\r") != m.group(3):
                i += 1
            i += 1
        yield inst


def words(s):
    try:
        return shlex.split(s, comments=False)
    except ValueError:
        return s.split()


def uses(text):
    """The image references a Containerfile uses, with the names of its own stages."""
    args, refs, stages, seen_from = {}, [], set(), False
    for inst in instructions(text):
        w = words(inst)
        if not w:
            continue
        kw, rest = w[0].upper(), w[1:]
        if kw == "ARG" and not seen_from:
            for a in rest:
                k, eq, v = a.partition("=")
                if eq:
                    args[k] = v
        elif kw == "FROM":
            seen_from = True
            rest = [x for x in rest if not x.startswith("--")]
            if not rest:
                continue
            ref = VAR.sub(lambda m: args.get(m.group(1) or m.group(3)) or (m.group(2) or ""), rest[0])
            refs.append(ref)
            if len(rest) >= 3 and rest[1].upper() == "AS":
                stages.add(rest[2].lower())
        elif kw in ("COPY", "ADD", "RUN"):
            for x in rest:
                if not x.startswith("--"):
                    break
                if x.startswith("--from="):
                    refs.append(x[len("--from="):])
                elif x.startswith("--mount="):
                    for kv in x[len("--mount="):].split(","):
                        k, _, v = kv.partition("=")
                        if k == "from":
                            refs.append(v)
    return refs, stages


def deps(name, text, known):
    refs, stages = uses(text)
    out = []
    for r in refs:
        if r.lower() in stages:
            continue
        r = r.removeprefix("localhost/").removesuffix(":latest")
        if r and r != name and r in known and r not in out:
            out.append(r)
    return out


def order(names, dep):
    """names, each after those of dep[name] that are in names; (order, []) or (None, the loop)."""
    placed, out = set(), []
    while len(out) < len(names):
        nxt = next((n for n in names if n not in placed
                    and all(d in placed or d not in names for d in dep[n])), None)
        if nxt is None:
            left = [n for n in names if n not in placed]
            while True:  # leave out those that only use the loop: no image left uses them
                used = {d for n in left for d in dep[n]}
                keep = [n for n in left if n in used]
                if keep == left:
                    return None, left
                left = keep
        placed.add(nxt)
        out.append(nxt)
    return out, []


def main(argv):
    listing = argv[:1] == ["--list"]
    if listing:
        argv = argv[1:]
    if not argv or len(argv) % 2:
        print("usage: apod-broker images-order [--list] NAME FILE [NAME FILE]...", file=sys.stderr)
        return 2
    names, files = argv[0::2], argv[1::2]
    dep = {}
    for n, f in zip(names, files):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                dep[n] = deps(n, fh.read(), set(names))
        except OSError as e:
            print(f"apod: images: can't read {f}: {e.strerror}", file=sys.stderr)
            dep[n] = []
    out, loop = order(names, dep)
    if out is None:
        msg = (f"apod: images: {' '.join(loop)} are built on each other in a loop "
               "(FROM, COPY --from or RUN --mount from=): no order builds them")
        print(msg + (" (listed in name order)" if listing else ""), file=sys.stderr)
        if not listing:
            return 2
        out = names
    print("\n".join(out))
    return 0
