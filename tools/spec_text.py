"""Reading the specification's Markdown: shared by extract_model.py (the release the lab shows) and next.py (the draft of
the next version)."""
import re


def clean(md):
    md = re.sub(r"<!--.*?-->", "", md, flags=re.S)
    md = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", md)
    md = md.replace("**", "")
    md = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", md)
    md = md.replace("\\<", "<").replace("\\[", "[").replace("\\*", "*").replace("`", "")
    return md.strip()


def section(text, name):
    m = re.search(rf"^## {re.escape(name)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def prose(md):
    """Paragraphs and bullets of a Markdown section, without tables."""
    blocks = []
    for block in re.split(r"\n\s*\n", md):
        lines = [re.sub(r"^\s*>\s?", "", l) for l in block.split("\n") if not l.lstrip().startswith("|")]
        text = clean("\n".join(lines))
        if text:
            blocks.append(text)
    return blocks


def constraints(text):
    out = {}
    for k, v in re.findall(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*$", section(text, "Content Constraints"), re.M):
        if k == "Constraint" or set(k) <= set("-: "):
            continue
        out[k] = clean(v)
    return out


def requirements(text):
    """The Requirements section, line by line and exactly as written: lead sentences, bullets with their depth,
    sub-headings and tables. Each keeps its line number in the file, so the history can say which pull request last
    changed it."""
    out, inside, table = [], False, None
    for i, line in enumerate(text.split("\n"), 1):
        if re.match(r"^## Requirements", line):
            inside = True
            continue
        if inside and re.match(r"^#{1,2} ", line):
            break
        if not inside:
            continue
        if line.lstrip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(set(c) <= set(":- ") for c in cells):
                continue  # the row under a table's header
            if table is None:
                table = {"table": [], "line": i}
                out.append(table)
            table["table"].append(cells)
            continue
        table = None
        if not line.strip():
            continue
        m = re.match(r"^(\s*)[*-] (.*)$", line)
        if m:
            out.append({"depth": len(m.group(1).expandtabs(2)) // 2, "md": m.group(2).strip(), "line": i})
        elif line.startswith("###"):
            out.append({"heading": line.lstrip("# ").strip(), "line": i})
        else:
            out.append({"depth": -1, "md": line.strip(), "line": i})
    return out


def allowed_values(text):
    """The Allowed Values table, any width: header row first, then one row per value."""
    rows = [[clean(c.strip()) for c in line.strip().strip("|").split("|")]
            for line in section(text, "Allowed Values").split("\n") if line.lstrip().startswith("|")]
    return [r for r in rows if not all(set(c) <= set(":- ") for c in r)]
