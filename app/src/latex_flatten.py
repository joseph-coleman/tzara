# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flatten an arXiv LaTeX source tree into one file pandoc converts faithfully.

Stdlib only and self-contained: doc_ingest ships this module's SOURCE into the
jupyterserver kernel, where the e-print is unpacked and pandoc runs. Keep it free
of Tzara imports.

pandoc reads LaTeX well but leaves four things a wiki page cannot use, each fixed
here BEFORE conversion because only the source knows the answer:
  citations   \\citep{key} needs the author-year or number from the .bbl's
              \\bibitem labels; citeproc cannot read a thebibliography.
  references  \\ref{fig:x} needs LaTeX's counters, which pandoc does not emulate.
  graphics    PDF/EPS figures are not browser images; EPS usually has a PDF twin.
  figure*     pandoc 3 drops the caption of a starred float.
"""

import json
import os
import re

_COMMENT = re.compile(r"(?<!\\)%.*$", re.M)
_INPUT = re.compile(r"\\(?:input|include|subfile)\s*\{([^}]+)\}")
_GRAPHICSPATH = re.compile(r"\\graphicspath\s*\{((?:\{[^}]*\}\s*)+)\}")
_GRAPHICS = re.compile(r"\\includegraphics\s*(?:\[[^\]]*\])?\s*\{([^}]+)\}")
_CITE = re.compile(
    r"\\(?P<cmd>(?:[Cc]ite(?:t|p|alt|alp|author|year|yearpar|num)?"
    r"|[Pp]arencite|[Tt]extcite|[Aa]utocite|footcite)\*?)"
    r"\s*(?:\[(?P<o1>[^\]]*)\])?\s*(?:\[(?P<o2>[^\]]*)\])?\s*\{(?P<keys>[^}]*)\}")
_REF = re.compile(r"\\(?P<cmd>ref|eqref|autoref|cref|Cref|pageref)\*?\s*\{(?P<keys>[^}]*)\}")
_DISPLAY_MATH = re.compile(r"\$\$(.+?)\$\$", re.S)
_MATH_LABEL = re.compile(r"\\label\s*\{[^}]*\}")

WEB_IMAGE_EXT = (".png", ".jpg", ".jpeg")
RASTER_EXT = (".pdf",)

_EQ_ENVS = ("equation", "align", "eqnarray", "gather", "multline", "flalign")
_REF_NAMES = {"section": "Section", "figure": "Figure", "table": "Table", "equation": "Eq."}


def strip_comments(tex: str) -> str:
    return _COMMENT.sub("", tex)


def read_tree(root: str) -> dict:
    """Relative path -> text for every .tex/.bbl/.sty under root."""
    texts = {}
    for base, _dirs, names in os.walk(root):
        for name in names:
            if name.lower().endswith((".tex", ".bbl", ".sty")):
                path = os.path.join(base, name)
                rel = os.path.relpath(path, root).replace(os.sep, "/")
                with open(path, "rb") as fh:
                    raw = fh.read()
                try:
                    texts[rel] = raw.decode("utf-8")
                except UnicodeDecodeError:
                    texts[rel] = raw.decode("latin-1")
    return texts


def find_mains(texts: dict, root: str) -> list:
    """Top-level .tex files in document order. arXiv's 00README.json declares them
    (every one of 20 recent e-prints sampled carried it); with several, arXiv
    concatenates their PDFs in list order, paper first. Without it, the largest
    file with \\documentclass and a document body."""
    try:
        with open(os.path.join(root, "00README.json"), encoding="utf-8") as fh:
            declared = [e.get("filename") for e in json.load(fh).get("sources", [])
                        if e.get("usage") == "toplevel"]
        declared = [p for p in declared if p in texts]
        if declared:
            return declared
    except (OSError, ValueError, AttributeError):
        pass
    mains = [p for p, t in texts.items() if p.endswith(".tex")
             and "\\documentclass" in strip_comments(t) and "\\begin{document}" in t]
    return [max(mains, key=lambda p: len(texts[p]))] if mains else []


def flatten(texts: dict, path: str, depth: int = 0) -> str:
    """Inline \\input/\\include recursively. Paths resolve from the main file's
    folder, as LaTeX does. A missing file is dropped, as LaTeX would error."""
    body = strip_comments(texts[path])
    here = os.path.dirname(path)

    def sub(m):
        name = m.group(1).strip()
        for cand in (name, name + ".tex"):
            key = os.path.normpath(os.path.join(here, cand)).replace(os.sep, "/")
            if key in texts and depth < 12:
                return flatten(texts, key, depth + 1)
        return ""

    return _INPUT.sub(sub, body)


_PREAMBLE_DROP = re.compile(
    r"^[ \t]*\\(?:usepackage|RequirePackage|DeclareUnicodeCharacter|usetikzlibrary"
    r"|pgf[A-Za-z]*|setcounter|IfFileExists)\b.*$", re.M)
_USEPACKAGE = re.compile(r"\\(?:usepackage|RequirePackage)\s*(?:\[[^\]]*\])?\s*\{([^}]*)\}")
_MACRO_DEF = re.compile(
    r"^[ \t]*\\(?:(?:re)?newcommand|providecommand|DeclareMathOperator|def)\b.*$", re.M)
# The command a _MACRO_DEF line defines: \newcommand{\x}, \newcommand*\x, \def\x.
_DEFINED_NAME = re.compile(r"\\[A-Za-z]+\*?\s*\{?\s*\\([A-Za-z]+)")
# Commands pandoc reads as document structure. A style file only redefines them
# for layout, and its one-line guard (`\providecommand{\section}{}`, a no-op in
# TeX when the command exists) survives the "@" filter while the real definition
# does not - pandoc honors the guard and every \section expands to nothing.
_PANDOC_STRUCTURE = frozenset({
    "part", "chapter", "section", "subsection", "subsubsection", "paragraph",
    "subparagraph", "maketitle", "title", "author", "date", "thanks", "abstract",
    "caption", "footnote", "label", "ref", "cite", "appendix", "bibliography",
})


_AA_ABSTRACT_PARTS = ("Context", "Aims", "Methods", "Results", "Conclusions")


def abstract_command_to_env(tex: str) -> str:
    """A&A's structured \\abstract{context}{aims}{methods}{results}{conclusions}
    (or a one-argument \\abstract{...}) -> the abstract environment pandoc reads.
    As a command, pandoc drops it entirely."""
    m = re.search(r"\\abstract\s*(?=\{)", tex)
    if not m:
        return tex
    j, args = m.end(), []
    while len(args) < 5:
        while j < len(tex) and tex[j].isspace():
            j += 1
        if j >= len(tex) or tex[j] != "{":
            break
        arg, j = _group(tex, j, "{", "}")
        args.append(arg.strip())
    if len(args) == 5:
        body = " ".join(f"\\emph{{{label}.}} {a}" for label, a in zip(_AA_ABSTRACT_PARTS, args) if a)
    else:
        body = " ".join(args)
    return tex[:m.start()] + "\\begin{abstract}" + body + "\\end{abstract}" + tex[j:]


def _defined(line: str) -> str:
    m = _DEFINED_NAME.match(line.strip())
    return m.group(1) if m else ""


def clean_preamble(tex: str, texts: dict) -> str:
    """Drop preamble lines pandoc cannot use; keep the macros local packages define.

    pandoc reads a \\usepackage'd .sty when one sits beside the document, and the
    low-level TeX in journal templates (acl.sty, arxiv.sty) hung it past 120 s on
    2 of 22 papers. Filtered, both converted in 0.3 s. A local macros.sty is also
    common and carries the math shorthands the body needs, so its one-line macro
    definitions are kept in place of the \\usepackage, except those of commands
    pandoc reads as structure (_PANDOC_STRUCTURE)."""
    cut = tex.find("\\begin{document}")
    if cut < 0:
        return tex
    pre, body = tex[:cut], tex[cut:]
    local = []
    for m in _USEPACKAGE.finditer(pre):
        for name in m.group(1).split(","):
            sty = texts.get(name.strip() + ".sty")
            if sty:
                local += [ln.strip() for ln in _MACRO_DEF.findall(strip_comments(sty))
                          # "@" marks package internals, the TeX that hangs pandoc
                          if ln.count("{") == ln.count("}") and "@" not in ln
                          and _defined(ln) not in _PANDOC_STRUCTURE]
    pre = _PREAMBLE_DROP.sub("", pre)
    return pre + "\n".join(local) + "\n" + body


_BIBLIOGRAPHY = re.compile(r"\\bibliography\s*\{([^}]*)\}(\{\})?")
_ADDBIBRESOURCE = re.compile(r"\\addbibresource\s*(?:\[[^\]]*\])?\s*\{([^}]*)\}")


def _bib_files(tex: str, files: set) -> list:
    """The .bib files a document names, matched case-insensitively as on arXiv."""
    lower = {f.lower(): f for f in files}
    names = [n.strip() for m in _BIBLIOGRAPHY.finditer(tex) for n in m.group(1).split(",")]
    names += [m.group(1).strip() for m in _ADDBIBRESOURCE.finditer(tex)]
    found = []
    for n in names:
        for cand in (n, n + ".bib"):
            hit = lower.get(cand.lower())
            if hit and hit not in found:
                found.append(hit)
                break
    return found


def inline_bbl(tex: str, texts: dict, main: str, files=frozenset()):
    """Resolve where the bibliography comes from. Returns (tex, kind, bib_files):
      inline   \\bibitem already in the source
      bibtex   a .bbl (\\bibitem or Harvard \\harvarditem) spliced in where
               \\bibliography was
      bib      no .bbl, but .bib files: pandoc --citeproc formats them. Newer arXiv
               sources often ship only .bib (9 of 22 in a 2026 cross-field sample)
      biblatex / none   nothing parseable; citations stay unresolved."""
    tex = re.sub(r"\\bibliographystyle\s*\{[^}]*\}", "", tex)
    bbl = texts.get(os.path.splitext(main)[0] + ".bbl")
    if bbl is None:
        bbls = [p for p in texts if p.endswith(".bbl")]
        bbl = texts[bbls[0]] if len(bbls) == 1 else None
    if "\\bibitem" in tex or "\\harvarditem" in tex:
        return harvard_to_bibitem(_BIBLIOGRAPHY.sub("", tex)), "inline", []
    if bbl is not None and ("\\bibitem" in bbl or "\\harvarditem" in bbl):
        bbl = harvard_to_bibitem(strip_comments(bbl))
        if _BIBLIOGRAPHY.search(tex):
            return _BIBLIOGRAPHY.sub(lambda _m: bbl, tex, count=1), "bibtex", []
        return tex.replace("\\end{document}", bbl + "\n\\end{document}"), "bibtex", []
    bibs = _bib_files(tex, files)
    if bibs:
        return _BIBLIOGRAPHY.sub("", tex), "bib", bibs
    return tex, "biblatex" if bbl is not None and "\\entry" in bbl else "none", []


def _group(s: str, i: int, open_: str, close: str):
    """(content, index after) of the balanced group opening at s[i]. Brackets
    inside braces do not count, so [\\citeauthoryear{a [b]}{c}{d}] parses."""
    depth, brace, j = 0, 0, i
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if open_ != "{":
            brace += (c == "{") - (c == "}")
        if brace == 0 or open_ == "{":
            if c == open_:
                depth += 1
            elif c == close:
                depth -= 1
                if depth == 0:
                    return s[i + 1:j], j + 1
        j += 1
    return s[i + 1:], len(s)


def _brace_args(s: str) -> list:
    args, i = [], 0
    while True:
        while i < len(s) and s[i].isspace():
            i += 1
        if i >= len(s) or s[i] != "{":
            return args
        arg, i = _group(s, i, "{", "}")
        args.append(arg)


def _balanced(s: str) -> str:
    """Brace-balanced or brace-free: an unbalanced fragment spliced into the body
    unbalances the whole document for pandoc."""
    return s if s.count("{") == s.count("}") else s.replace("{", "").replace("}", "")


def _label(label, n: int):
    """(kind, author-or-number, year) from a \\bibitem optional label."""
    if label is None:
        return ("num", str(n), None)
    lab = label.replace("\\protect", "").replace("\\citenamefont", "").strip()
    # REVTeX wraps the whole label in one brace group: [{Hobbs et al.(2010)}].
    if lab.startswith("{"):
        inner, end = _group(lab, 0, "{", "}")
        if end == len(lab):
            lab = inner.strip()
    k = lab.find("\\citeauthoryear")
    if k >= 0:
        args = _brace_args(lab[k + len("\\citeauthoryear"):])
        if len(args) >= 3:
            return ("ay", _balanced(args[1].strip()), _balanced(args[2].strip()))
        if len(args) == 2:
            return ("ay", _balanced(args[0].strip()), _balanced(args[1].strip()))
    m = re.match(r"^(.*?)\(([^()]*)\)(.*)$", lab, re.S)
    if m and m.group(1).strip():
        return ("ay", _balanced(m.group(1).strip()), _balanced(m.group(2).strip()))
    return ("label", _balanced(lab), None)


def harvard_to_bibitem(tex: str) -> str:
    """\\harvarditem[Short]{Long}{Year}{key} (agsm and other Harvard .bst) ->
    \\bibitem[Short(Year)]{key}: one label grammar for the resolver, and pandoc
    renders \\bibitem entries but not \\harvarditem."""
    out, i = [], 0
    for m in re.finditer(r"\\harvarditem\b\s*", tex):
        if m.start() < i:
            continue
        j, short = m.end(), None
        if j < len(tex) and tex[j] == "[":
            short, j = _group(tex, j, "[", "]")
        args = []
        while len(args) < 3:
            while j < len(tex) and tex[j].isspace():
                j += 1
            if j >= len(tex) or tex[j] != "{":
                break
            arg, j = _group(tex, j, "{", "}")
            args.append(arg)
        if len(args) < 3:
            continue
        long_, year, key = args
        out.append(tex[i:m.start()])
        out.append(f"\\bibitem[{short if short is not None else long_}({year})]{{{key}}}")
        i = j
    return "".join(out) + tex[i:]


def parse_bibitems(tex: str) -> dict:
    items, n = {}, 0
    for m in re.finditer(r"\\bibitem\b\s*", tex):
        i, label = m.end(), None
        if i < len(tex) and tex[i] == "[":
            label, i = _group(tex, i, "[", "]")
        while i < len(tex) and tex[i].isspace():
            i += 1
        if i >= len(tex) or tex[i] != "{":
            continue
        key, _i = _group(tex, i, "{", "}")
        n += 1
        items[key.strip()] = _label(label, n)
    return items


def resolve_citations(tex: str, items: dict):
    """Rewrite cite commands in the body as text. Returns (tex, cited, resolved),
    counting keys. The bibliography itself is left for pandoc to render."""
    cut = tex.find("\\begin{thebibliography}")
    body, tail = (tex[:cut], tex[cut:]) if cut >= 0 else (tex, "")
    stats = [0, 0]

    def render(m):
        cmd = m.group("cmd").rstrip("*").lower()
        o1, o2 = m.group("o1"), m.group("o2")
        pre, post = (o1, o2) if o2 is not None else (None, o1)
        keys = [k.strip() for k in m.group("keys").split(",") if k.strip()]
        found = [items.get(k) for k in keys]
        stats[0] += len(keys)
        stats[1] += sum(1 for f in found if f)
        post_s = f", {post}" if post else ""
        pre_s = f"{pre} " if pre else ""
        if not any(f and f[0] == "ay" for f in found):
            marks = [f[1] if f else k for k, f in zip(keys, found)]
            return f"[{pre_s}{', '.join(marks)}{post_s}]"
        parts = []
        for k, f in zip(keys, found):
            a, y = (f[1], f[2]) if f and f[0] == "ay" else ((f[1] if f else k), "")
            if cmd == "citeauthor":
                parts.append(a)
            elif cmd in ("citeyear", "citeyearpar"):
                parts.append(y)
            elif cmd in ("cite", "citet", "textcite"):
                parts.append(f"{a} ({y})" if y else a)
            elif cmd == "citealp":
                parts.append(f"{a}, {y}" if y else a)
            else:
                parts.append(f"{a} {y}".strip())
        text = "; ".join(parts)
        if cmd in ("citep", "parencite", "autocite", "citeyearpar", "footcite"):
            return f"({pre_s}{text}{post_s})"
        return f"{pre_s}{text}{post_s}"

    return _CITE.sub(render, body) + tail, stats[0], stats[1]


def number_labels(tex: str) -> dict:
    """label -> (kind, number) by emulating LaTeX's counters: sections (and
    appendix letters), figures, tables, equations, and \\newtheorem environments
    including shared counters and per-section numbering. Approximate by design:
    a wrong number is visible; an unresolved one is "??"."""
    theorems = {}                     # env -> (counter, title, within)
    for m in re.finditer(r"\\newtheorem\*?\s*\{(\w+)\}\s*(?:\[(\w+)\])?\s*\{([^}]*)\}"
                         r"\s*(?:\[(\w+)\])?", tex):
        env, shared, title, within = m.groups()
        theorems[env] = (shared or env, title.strip(), within)
    sec = [0, 0, 0]
    appendix = False
    count = {"figure": 0, "table": 0, "equation": 0}
    stack = []                        # open numbered envs: (kind, number)
    labels = {}
    token = re.compile(
        r"\\(?P<sec>section|subsection|subsubsection)(?P<star>\*?)\s*(?:\[[^\]]*\])?\s*\{"
        r"|\\(?P<app>appendix)\b"
        r"|\\begin\s*\{(?P<beg>[A-Za-z]+)(?P<bstar>\*?)\}"
        r"|\\end\s*\{(?P<end>[A-Za-z]+)\*?\}"
        r"|\\label\s*\{(?P<label>[^}]*)\}"
        r"|(?P<nl>\\\\)|\\(?P<nonum>nonumber|notag)\b")

    def sec_str(depth):
        head = chr(ord("A") + sec[0] - 1) if appendix and sec[0] > 0 else str(sec[0])
        return ".".join([head] + [str(x) for x in sec[1:depth + 1]])

    def thm_number(counter, within):
        count[counter] = count.get(counter, 0) + 1
        return f"{sec_str(0)}.{count[counter]}" if within else str(count[counter])

    for m in token.finditer(tex):
        if m.group("sec"):
            if m.group("star"):
                continue
            depth = ("section", "subsection", "subsubsection").index(m.group("sec"))
            sec[depth] += 1
            for d in range(depth + 1, 3):
                sec[d] = 0
            if depth == 0:
                for env, (counter, _t, within) in theorems.items():
                    if within == "section":
                        count[counter] = 0
            stack = [s for s in stack if s[0] != "section"] + [("section", sec_str(depth))]
        elif m.group("app"):
            appendix, sec = True, [0, 0, 0]
        elif m.group("beg"):
            env, starred = m.group("beg"), bool(m.group("bstar"))
            if env in ("figure", "table"):
                count[env] += 1
                stack.append((env, str(count[env])))
            elif env in _EQ_ENVS and not starred:
                count["equation"] += 1
                stack.append(("equation", str(count["equation"])))
            elif env in theorems:
                counter, title, within = theorems[env]
                stack.append((title, thm_number(counter, within)))
        elif m.group("end"):
            env = m.group("end")
            kind = env if env in ("figure", "table") else "equation" if env in _EQ_ENVS \
                else theorems[env][1] if env in theorems else None
            for k in range(len(stack) - 1, -1, -1):
                if stack[k][0] == kind:
                    del stack[k]
                    break
        elif m.group("nl"):
            if stack and stack[-1][0] == "equation":
                count["equation"] += 1
                stack[-1] = ("equation", str(count["equation"]))
        elif m.group("nonum"):
            if stack and stack[-1][0] == "equation":
                count["equation"] -= 1
        elif m.group("label"):
            if stack:
                labels[m.group("label").strip()] = stack[-1]
    return labels


def resolve_refs(tex: str, labels: dict):
    """Rewrite \\ref-family commands as text. Returns (tex, refs, resolved)."""
    stats = [0, 0]

    def render(m):
        cmd = m.group("cmd")
        out = []
        whole = m.group("keys").strip()
        # A label may itself contain commas (\label{eq: S(P,X)}); only split a
        # multi-key \cref when the whole string is not a label.
        keys = [whole] if whole in labels else [k.strip() for k in whole.split(",") if k.strip()]
        for key in keys:
            stats[0] += 1
            hit = labels.get(key)
            if hit:
                stats[1] += 1
            kind, num = hit if hit else (None, "??")
            if cmd == "eqref":
                out.append(f"({num})")
            elif cmd in ("autoref", "cref", "Cref") and kind:
                name = _REF_NAMES.get(kind, kind)
                out.append(f"{name} ({num})" if kind == "equation" else f"{name} {num}")
            else:
                out.append(num)
        return ", ".join(out)

    return _REF.sub(render, tex), stats[0], stats[1]


def unwrap_subfigures(tex: str) -> str:
    """\\subfigure[cap]{body} / \\subfloat[cap]{body} -> body, then the sub-caption
    as text. pandoc drops both commands together with the images inside them."""
    out, i = [], 0
    for m in re.finditer(r"\\sub(?:figure|float)\b\s*", tex):
        if m.start() < i:
            continue
        j, caps = m.end(), []
        while j < len(tex) and tex[j] == "[":
            cap, j = _group(tex, j, "[", "]")
            caps.append(cap)
        while j < len(tex) and tex[j].isspace():
            j += 1
        if j >= len(tex) or tex[j] != "{":
            continue
        body, j = _group(tex, j, "{", "}")
        out.append(tex[i:m.start()])
        out.append(body + (f" {caps[-1]}" if caps and caps[-1].strip() else ""))
        i = j
    return "".join(out) + tex[i:]


def figure_caption(body: str, pos: int) -> str:
    """The \\caption of the figure environment enclosing `pos`, or "". Captions are
    the context an image description is written against."""
    begin = body.rfind("\\begin{figure", 0, pos)
    if begin < 0 or body.rfind("\\end{figure", begin, pos) >= 0:
        return ""
    end = body.find("\\end{figure", pos)
    k = body.find("\\caption", begin, end if end >= 0 else len(body))
    if k < 0:
        return ""
    j = k + len("\\caption")
    while j < len(body) and body[j].isspace():
        j += 1
    if j < len(body) and body[j] == "[":
        _short, j = _group(body, j, "[", "]")
        while j < len(body) and body[j].isspace():
            j += 1
    if j >= len(body) or body[j] != "{":
        return ""
    caption, _j = _group(body, j, "{", "}")
    caption = re.sub(r"\\label\s*\{[^}]*\}", "", caption)
    return re.sub(r"\s+", " ", caption).strip()


def plan_graphics(tex: str, files: set):
    """Point \\includegraphics at browser images. Returns (tex, plan, missing):
    plan is [(source rel path, output name, caption)]; a .pdf source is rasterized
    by the caller. EPS has no converter here, but arXiv sources usually carry a
    PDF twin."""
    roots = [""]
    gp = _GRAPHICSPATH.search(tex)
    if gp:
        roots += [p.strip().rstrip("/") + "/" for p in re.findall(r"\{([^}]*)\}", gp.group(1))]
    lower = {f.lower(): f for f in files}
    plan, chosen, missing = [], {}, [0]

    def pick(name):
        stem, ext = os.path.splitext(name)
        exts = [ext] if ext.lower() in WEB_IMAGE_EXT + RASTER_EXT else []
        if ext.lower() in (".eps", ".ps"):
            exts = list(WEB_IMAGE_EXT + RASTER_EXT)
        elif not exts:
            stem, exts = name, list(WEB_IMAGE_EXT + RASTER_EXT)
        for root in roots:
            for e in exts:
                hit = lower.get(os.path.normpath(root + stem + e).replace(os.sep, "/").lower())
                if hit:
                    return hit
        return None

    def sub(m):
        src = pick(m.group(1).strip())
        if src is None:
            missing[0] += 1
            return ""
        if src not in chosen:
            ext = ".png" if src.lower().endswith(RASTER_EXT) else os.path.splitext(src)[1].lower()
            chosen[src] = f"figure-{len(chosen) + 1:02d}{ext}"
            plan.append((src, chosen[src], figure_caption(m.string, m.start())))
        return "\\includegraphics{" + chosen[src] + "}"

    # Body only: graphics in the preamble live in macros (ORCID icons, logos)
    # and are decoration, not content.
    cut = max(tex.find("\\begin{document}"), 0)
    tex = tex[:cut] + _GRAPHICS.sub(sub, unwrap_subfigures(tex[cut:]))
    tex = re.sub(r"\\(begin|end)\s*\{(figure|table)\*\}", r"\\\1{\2}", tex)
    return tex, plan, missing[0]


def prepare(root: str) -> dict:
    """Everything before pandoc. Returns {tex (None if no main file), graphics
    plan, extra pandoc args, stats}. Citations from .bib files are counted here
    but resolved by pandoc's citeproc, which reports misses on stderr."""
    texts = read_tree(root)
    mains = find_mains(texts, root)
    main = mains[0] if mains else None
    if main is None:
        return {"tex": None, "plan": [], "pandoc_args": [], "stats": {"reason": "no main .tex"}}
    files = set()
    for base, _dirs, names in os.walk(root):
        for name in names:
            files.add(os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/"))
    tex = abstract_command_to_env(clean_preamble(flatten(texts, main), texts))
    tex, bib, bib_files = inline_bbl(tex, texts, main, files)
    items = parse_bibitems(tex)
    if bib == "bib":
        cited = sum(len([k for k in m.group("keys").split(",") if k.strip()])
                    for m in _CITE.finditer(tex))
        cited_ok = None
        pandoc_args = ["--citeproc", "--metadata=reference-section-title:References"]
        pandoc_args += [f"--bibliography={b}" for b in bib_files]
    else:
        tex, cited, cited_ok = resolve_citations(tex, items)
        pandoc_args = []
    # LaTeX prints the heading itself (\refname), so sources never contain one;
    # without it every reference chunks under the last section.
    tex = tex.replace("\\begin{thebibliography}",
                      "\\section*{References}\n\\begin{thebibliography}", 1)
    tex, refs, refs_ok = resolve_refs(tex, number_labels(tex))
    tex, plan, missing = plan_graphics(tex, files)
    kinds = {}
    for kind, _a, _y in items.values():
        kinds[kind] = kinds.get(kind, 0) + 1
    return {"tex": tex, "plan": plan, "pandoc_args": pandoc_args, "stats": {
        "main": main, "supplements_skipped": len(mains) - 1, "bib": bib, "bibitems": kinds,
        "cites": cited, "cites_resolved": cited_ok,
        "refs": refs, "refs_resolved": refs_ok,
        "graphics": len(plan) + missing, "graphics_missing": missing,
    }}


def tidy_title(md: str) -> str:
    """The template's **title** paragraph as one clean bold line: \\\\ breaks in a
    title arrive as a trailing backslash, a \\textbf title doubles the markers, and
    padded markers (** Title **) do not render as bold at all."""
    if not md.startswith("**"):
        return md
    end = md.find("\n\n")
    head, rest = (md, "") if end < 0 else (md[:end], md[end:])
    title = re.sub(r"\\\n", " ", head).replace("\n", " ")
    title = re.sub(r"\s+", " ", title.strip().strip("*")).strip()
    return f"**{title}**{rest}" if title else rest.lstrip()


def tidy_markdown(md: str) -> str:
    """After pandoc: a clean title line, display math on its own lines (Tzara's $$
    block rule) and no \\label inside it (KaTeX rejects \\label)."""
    md = tidy_title(md)

    def block(m):
        inner = _MATH_LABEL.sub("", m.group(1)).strip()
        return f"\n\n$$\n{inner}\n$$\n\n"
    md = _DISPLAY_MATH.sub(block, md)
    return re.sub(r"\n{3,}", "\n\n", md).strip() + "\n"


PANDOC_ARGS = [
    "-f", "latex",
    "-t", "markdown"
    "-simple_tables-multiline_tables-grid_tables-link_attributes-header_attributes"
    "-fenced_code_attributes-inline_code_attributes-bracketed_spans-native_divs"
    "-native_spans-fenced_divs-raw_attribute-raw_html-raw_tex-smart-citations"
    "-superscript-subscript+pipe_tables",
    "--markdown-headings=atx", "--wrap=none",
]

# pandoc files \title, \author and the abstract as metadata and drops them unless
# standalone. The abstract is the paper's most retrievable paragraph, so render it
# as its own top-level section beside the paper's own \section headings.
PANDOC_TEMPLATE = """$if(title)$**$title$**

$endif$$if(author)$*$for(author)$$author$$sep$, $endfor$*

$endif$$if(abstract)$# Abstract

$abstract$

$endif$$body$
"""


def pandoc_template_args(path: str) -> list:
    """Write the template to `path`; the pandoc args that use it."""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(PANDOC_TEMPLATE)
    return ["--standalone", f"--template={path}"]
