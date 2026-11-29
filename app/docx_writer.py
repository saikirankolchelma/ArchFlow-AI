"""Renders a project into one Word (.docx) document.

The document holds everything the Markdown docs do (requirements, reviews, flows, architecture, data model, API,
decisions, build plan) plus, for every hand-drawn diagram, a walkthrough of each node: its type, description,
where it comes from and where it leads. Word cannot draw Mermaid, so the browser renders each diagram to a PNG
(see `diagram_sources`) and sends the images along; a diagram without an image falls back to its Mermaid source.
"""

import base64
import binascii
import io
import re
import struct

from . import storage
from .docs_writer import SHAPE_NAMES, _data, _s, colorize

try:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Emu, Pt, RGBColor
except ImportError:  # pragma: no cover - reported to the user by build_docx
    Document = None


class DocxUnavailable(RuntimeError):
    pass


MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_IMAGE_BYTES = 15 * 1024 * 1024
PNG_SIG = b"\x89PNG\r\n\x1a\n"
KIND_TITLES = {"flow": "Hand-drawn flows", "architecture": "Hand-drawn architecture diagrams", "other": "Other diagrams"}
KIND_NAMES = {"flow": "Flow", "architecture": "Architecture", "other": "Diagram"}

# Page geometry (A4 with 2 cm margins) and the largest box a diagram image may fill.
MARGIN = 2.0
IMG_MAX_W_CM = 17.0
IMG_MAX_H_CM = 21.0
EXPORT_SCALE = 2  # the browser renders diagrams at 2x for sharpness


# ---------------------------------------------------------------- diagram sources (shared with the browser)

def _diagram_list(project: dict, diagram_id: str | None = None) -> list[dict]:
    ds = project.get("diagrams", [])
    if diagram_id:
        return [d for d in ds if d.get("id") == diagram_id]
    return ds


def diagram_sources(project: dict, diagram_id: str | None = None) -> list[dict]:
    """Every diagram the document will show, as {key, title, mermaid}. The browser renders each to a PNG and
    posts it back under the same key."""
    out = []

    def add(key: str, title: str, code: str):
        code = (code or "").strip()
        if code:
            out.append({"key": key, "title": title, "mermaid": colorize(code)})

    if not diagram_id:
        for i, f in enumerate(_data(project, "flows").get("flows", []) or []):
            add(f"flow:{i}", f"{f.get('id', '')} {f.get('name', '')}".strip(), f.get("mermaid"))
        arch = _data(project, "architecture")
        add("arch:system", "System diagram", arch.get("diagram_mermaid"))
        add("arch:deployment", "Deployment", (arch.get("deployment") or {}).get("diagram_mermaid"))
        add("arch:er", "Data model", (arch.get("data_model") or {}).get("er_mermaid"))
    for d in _diagram_list(project, diagram_id):
        add(f"diagram:{d.get('id')}", d.get("name") or "Diagram", d.get("mermaid"))
    return out


def decode_images(images: dict) -> dict[str, bytes]:
    """{key: "data:image/png;base64,..."} -> {key: png bytes}; anything that is not a PNG is dropped."""
    out = {}
    for key, value in (images or {}).items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        b64 = value.split(",", 1)[1] if value.startswith("data:") else value
        if len(b64) > MAX_IMAGE_BYTES * 4 // 3 + 4:
            continue
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            continue
        if raw.startswith(PNG_SIG) and len(raw) > 24:
            out[key] = raw
    return out


# ---------------------------------------------------------------- low-level helpers

_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_INLINE = re.compile(r"(\*\*[^*\n]+\*\*|`[^`\n]+`)")


def _t(v) -> str:
    """Any JSON value as plain text that is safe to put in the document XML."""
    return _BAD_XML.sub("", _s(v))


def _one_line(v) -> str:
    return re.sub(r"\s+", " ", _t(v)).strip()


def _runs(p, text: str, size=None, bold=False, italic=False, color=None):
    """Add text to a paragraph, turning **bold** and `code` into formatted runs."""
    for part in _INLINE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            r = p.add_run(part[2:-2])
            r.bold = True
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            r = p.add_run(part[1:-1])
            r.font.name = "Consolas"
            r.bold = bold
        else:
            r = p.add_run(part)
            r.bold = bold
        r.italic = italic
        if size:
            r.font.size = size
        if color:
            r.font.color.rgb = color
    return p


def _text(doc, value, italic=False):
    """Write free text: blank lines start new paragraphs, "- item" blocks become bullet lists."""
    text = _t(value).replace("\r", "").strip()
    if not text:
        return
    bullet = re.compile(r"^\s*([-*•]|\d+[.)])\s+")
    for block in re.split(r"\n\s*\n", text):
        plain: list[str] = []
        for ln in (ln for ln in block.split("\n") if ln.strip()):
            if bullet.match(ln):
                if plain:
                    _runs(doc.add_paragraph(), "\n".join(plain), italic=italic)
                    plain = []
                _runs(doc.add_paragraph(style="List Bullet"), bullet.sub("", ln), italic=italic)
            else:
                plain.append(ln.strip())
        if plain:
            _runs(doc.add_paragraph(), "\n".join(plain), italic=italic)


def _kv(doc, label: str, value):
    value = _t(value).strip()
    if not value:
        return
    p = doc.add_paragraph()
    p.add_run(f"{label}: ").bold = True
    _runs(p, value)
    p.paragraph_format.space_after = Pt(2)


def _lead(doc, label: str):
    """A bold lead-in line ("Tasks:") for the list that follows."""
    p = doc.add_paragraph()
    p.add_run(f"{label}:").bold = True
    p.paragraph_format.space_after = Pt(2)


def _bullets(doc, items, prefix: str = ""):
    items = [i for i in (items or []) if i]
    for i in items:
        _runs(doc.add_paragraph(style="List Bullet"), prefix + _t(i))
    return bool(items)


def _muted(doc, text: str):
    p = doc.add_paragraph()
    _runs(p, text, italic=True, color=RGBColor(0x6B, 0x72, 0x80))


def _set_cell(cell, value, bold=False, size=Pt(9)):
    cell.text = ""
    lines = _t(value).replace("\r", "").split("\n")
    p = cell.paragraphs[0]
    for i, ln in enumerate(lines):
        if i:
            p = cell.add_paragraph()
        _runs(p, ln, size=size, bold=bold)
        p.paragraph_format.space_after = Pt(0)


def _shade(cell, hex_fill: str):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_fill)
    tc_pr.append(shd)


def _table(doc, rows: list, cols: list[tuple[str, str]]) -> bool:
    rows = [r for r in (rows or []) if r]
    if not rows:
        return False
    table = doc.add_table(rows=1, cols=len(cols))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        b = OxmlElement(f"w:{edge}")
        b.set(qn("w:val"), "single")
        b.set(qn("w:sz"), "4")
        b.set(qn("w:color"), "BFC5D2")
        borders.append(b)
    table._tbl.tblPr.append(borders)
    for cell, (_, label) in zip(table.rows[0].cells, cols):
        _set_cell(cell, label, bold=True)
        _shade(cell, "E8EEF8")
    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    header = OxmlElement("w:tblHeader")
    header.set(qn("w:val"), "true")
    tr_pr.append(header)
    for r in rows:
        cells = table.add_row().cells
        for cell, (key, _) in zip(cells, cols):
            _set_cell(cell, r.get(key) if isinstance(r, dict) else r)
    doc.add_paragraph().paragraph_format.space_after = Pt(0)
    return True


def _field(paragraph, instr: str, placeholder: str):
    """A Word field (TOC, PAGE, ...) that Word fills in when the document opens."""
    def run_with(child):
        r = OxmlElement("w:r")
        r.append(child)
        paragraph._p.append(r)

    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    run_with(begin)
    it = OxmlElement("w:instrText")
    it.set(qn("xml:space"), "preserve")
    it.text = instr
    run_with(it)
    sep = OxmlElement("w:fldChar")
    sep.set(qn("w:fldCharType"), "separate")
    run_with(sep)
    t = OxmlElement("w:t")
    t.text = placeholder
    run_with(t)
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run_with(end)


def _update_fields_on_open(doc):
    """Ask Word to fill the table of contents and page numbers when the file is opened."""
    settings = doc.settings.element
    flag = OxmlElement("w:updateFields")
    flag.set(qn("w:val"), "true")
    # Keep schema order: updateFields goes before these elements when they exist.
    for tag in ("w:hdrShapeDefaults", "w:footnotePr", "w:endnotePr", "w:compat", "w:docVars", "w:rsids"):
        anchor = settings.find(qn(tag))
        if anchor is not None:
            anchor.addprevious(flag)
            return
    settings.append(flag)


def _png_size(png: bytes) -> tuple[int, int]:
    return struct.unpack(">II", png[16:24])


def _figure(doc, images: dict, key: str, caption: str, code: str | None):
    png = images.get(key)
    if png:
        w_px, h_px = _png_size(png)
        if w_px and h_px:
            # Natural size: rendered at 2x on a 96 dpi screen. Shrink to fit the page, never enlarge.
            nat_w = w_px / EXPORT_SCALE / 96 * 2.54
            nat_h = h_px / EXPORT_SCALE / 96 * 2.54
            k = min(1.0, IMG_MAX_W_CM / nat_w, IMG_MAX_H_CM / nat_h)
            try:
                doc.add_picture(io.BytesIO(png), width=Cm(nat_w * k), height=Cm(nat_h * k))
                doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                cap = doc.add_paragraph()
                _runs(cap, caption, size=Pt(9), italic=True, color=RGBColor(0x6B, 0x72, 0x80))
                cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
                return
            except Exception:  # unreadable image: fall back to the source below
                pass
    code = (code or "").strip()
    if code:
        _muted(doc, f"{caption}: the diagram image could not be rendered, so its Mermaid source is shown instead.")
        p = doc.add_paragraph()
        r = p.add_run(_t(code))
        r.font.name = "Consolas"
        r.font.size = Pt(8)


def _page_break(doc):
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


# ---------------------------------------------------------------- document shell

def _new_document(header_text: str):
    if Document is None:
        raise DocxUnavailable("Word export needs the python-docx package. Run: pip install -r requirements.txt")
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Cm(MARGIN))
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.paragraph_format.space_after = Pt(6)

    hp = sec.header.paragraphs[0]
    _runs(hp, header_text, size=Pt(8), color=RGBColor(0x6B, 0x72, 0x80))
    hp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    fp = sec.footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fp.add_run("Page ").font.size = Pt(8)
    _field(fp, "PAGE", "1")
    return doc


def _title_page(doc, title: str, subtitle: str, lines: list[str]):
    doc.add_paragraph(_t(title), style="Title")
    doc.add_paragraph(_t(subtitle), style="Subtitle")
    for ln in lines:
        _muted(doc, ln)


def _contents(doc):
    # Styled like a heading but not one, so the table of contents does not list itself.
    title = doc.add_paragraph()
    _runs(title, "Contents", size=Pt(16), bold=True, color=RGBColor(0x2F, 0x54, 0x96))
    _field(doc.add_paragraph(), 'TOC \\o "1-3" \\h \\z \\u',
           "Right-click here and choose Update Field to build the table of contents.")
    _update_fields_on_open(doc)
    _page_break(doc)


# ---------------------------------------------------------------- hand-drawn diagrams

def _walk_order(nodes: list[dict], edges: list[dict]) -> list[dict]:
    """Nodes in reading order: breadth-first from the entry points (no incoming arrow, Start shapes first)."""
    by_id = {n["id"]: n for n in nodes}
    outs: dict[str, list[str]] = {i: [] for i in by_id}
    indeg = dict.fromkeys(by_id, 0)
    for e in edges:
        a, b = e.get("from"), e.get("to")
        if a in by_id and b in by_id and a != b:
            outs[a].append(b)
            indeg[b] += 1
    pos = {n["id"]: (n.get("y") or 0, n.get("x") or 0) for n in nodes}
    rank = {"terminal": 0, "actor": 1}
    roots = sorted((i for i in by_id if indeg[i] == 0), key=lambda i: (rank.get(by_id[i].get("type"), 2), pos[i]))
    order, seen = [], set()

    def visit(start: str):
        seen.add(start)
        queue = [start]
        while queue:
            i = queue.pop(0)
            order.append(by_id[i])
            for j in sorted(outs[i], key=pos.get):
                if j not in seen:
                    seen.add(j)
                    queue.append(j)

    for i in roots + sorted(by_id, key=pos.get):  # then anything only reachable through a cycle
        if i not in seen:
            visit(i)
    return order


def _label(n: dict) -> str:
    return _one_line(n.get("label")) or n.get("id", "")


def _diagram_detail(doc, project: dict, d: dict, images: dict, level: int):
    """One hand-drawn diagram: description, image, a walkthrough of every node, notes, connections, review."""
    is_arch = d.get("kind") == "architecture"
    graph = d.get("graph") or {}
    nodes = [n for n in graph.get("nodes", []) if n.get("id")]
    edges = [e for e in graph.get("edges", []) if e.get("from") and e.get("to")]
    by_id = {n["id"]: n for n in nodes}
    steps = [n for n in _walk_order(nodes, edges) if n.get("type") != "note"]
    notes = [n for n in nodes if n.get("type") == "note"]

    _text(doc, d.get("description"))
    if not nodes and not (d.get("mermaid") or "").strip():
        _muted(doc, "This diagram is empty.")
        return

    def count(n: int, word: str) -> str:
        return f"{n} {word}{'' if n == 1 else 's'}"

    counts = [count(len(steps), "component" if is_arch else "step"), count(len(edges), "connection")]
    if notes:
        counts.append(count(len(notes), "note"))
    _muted(doc, " · ".join(counts) + (f" · last edited {d['updated'][:10]}" if d.get("updated") else ""))
    _figure(doc, images, f"diagram:{d.get('id')}", d.get("name") or "Diagram", d.get("mermaid"))

    if steps:
        doc.add_heading("Components" if is_arch else "Step-by-step walkthrough", level=level)
        num = {n["id"]: i for i, n in enumerate(steps, 1)}

        def ref(node_id: str) -> str:
            n = by_id.get(node_id)
            if not n:
                return node_id
            return f"{num[node_id]}. {_label(n)}" if node_id in num else _label(n)

        for n in steps:
            doc.add_heading(f"{num[n['id']]}. {_label(n)}", level=min(level + 1, 9))
            _kv(doc, "Type", SHAPE_NAMES.get(n.get("type"), n.get("type") or "Process"))
            if n.get("description"):
                _text(doc, n["description"])
            else:
                _muted(doc, "No description yet.")
            incoming = [e for e in edges if e["to"] == n["id"] and e["from"] in by_id]
            outgoing = [e for e in edges if e["from"] == n["id"] and e["to"] in by_id]
            if incoming:
                _kv(doc, "Receives from" if is_arch else "Comes from", "; ".join(
                    ref(e["from"]) + (f" (“{_one_line(e['label'])}”)" if e.get("label") else "")
                    for e in incoming))
            if outgoing:
                p = doc.add_paragraph()
                p.add_run("Sends to:" if is_arch else ("Branches:" if n.get("type") == "decision" else "Next:")).bold = True
                p.paragraph_format.space_after = Pt(2)
                for e in outgoing:
                    lbl = _one_line(e.get("label"))
                    if n.get("type") == "decision" and lbl:
                        line = f"If “{lbl}” → {ref(e['to'])}"
                    else:
                        line = ref(e["to"]) + (f" (“{lbl}”)" if lbl else "")
                    _runs(doc.add_paragraph(style="List Bullet"), line)
            elif not is_arch:
                _kv(doc, "Next", "End of this path.")

    if notes:
        doc.add_heading("Notes", level=level)
        for n in notes:
            p = doc.add_paragraph(style="List Bullet")
            _runs(p, _t(n.get("label") or "").replace("\n", " "), bold=True)
            if n.get("description"):
                _runs(p, " — " + _t(n["description"]))

    if edges:
        doc.add_heading("Connections", level=level)
        _table(doc, [{"from": _label(by_id[e["from"]]), "label": e.get("label") or "", "to": _label(by_id[e["to"]])}
                     for e in edges if e["from"] in by_id and e["to"] in by_id],
               [("from", "From"), ("label", "Condition / label"), ("to", "To")])

    review = (d.get("review") or {}).get("data") or {}
    if review:
        doc.add_heading("Architect review", level=level)
        _text(doc, review.get("summary"))
        _table(doc, review.get("issues"), [("severity", "Severity"), ("description", "Issue"), ("suggestion", "Suggestion")])
        if review.get("suggestions"):
            _lead(doc, "Suggestions")
            _bullets(doc, review["suggestions"])


def _manual_diagrams(doc, project: dict, images: dict, kind: str) -> bool:
    ds = [d for d in project.get("diagrams", []) if d.get("kind", "flow") == kind
          or (kind == "other" and d.get("kind") not in KIND_TITLES)]
    if not ds:
        return False
    doc.add_heading(KIND_TITLES[kind], level=1)
    for d in ds:
        doc.add_heading(d.get("name") or "Untitled diagram", level=2)
        _diagram_detail(doc, project, d, images, level=3)
    return True


# ---------------------------------------------------------------- AI stage sections

def _overview(doc, project: dict):
    r = _data(project, "requirements")
    doc.add_heading("Overview", level=1)
    if r:
        _text(doc, r.get("summary"))
        if r.get("problem_statement"):
            doc.add_heading("Problem statement", level=2)
            _text(doc, r["problem_statement"])
        if r.get("goals"):
            doc.add_heading("Goals", level=2)
            _bullets(doc, r["goals"])
        if r.get("out_of_scope"):
            doc.add_heading("Out of scope", level=2)
            _bullets(doc, r["out_of_scope"])
    if project.get("idea"):
        doc.add_heading("Original brief", level=2)
        _text(doc, project["idea"])
    if not r and not project.get("idea"):
        _muted(doc, "No brief or requirements yet.")


def _requirements(doc, project: dict):
    r = _data(project, "requirements")
    if not r:
        return
    doc.add_heading("Requirements", level=1)
    if r.get("personas"):
        doc.add_heading("Personas", level=2)
        for p in r["personas"]:
            doc.add_heading(_one_line(p.get("name")) or "Persona", level=3)
            _text(doc, p.get("description"))
            if p.get("needs"):
                _lead(doc, "Needs")
                _bullets(doc, p["needs"])
    frs = r.get("functional_requirements") or []
    if frs:
        doc.add_heading("Functional requirements", level=2)
        _table(doc, frs, [("id", "ID"), ("title", "Title"), ("priority", "Priority"), ("description", "Description")])
        if any(fr.get("acceptance_criteria") for fr in frs):
            doc.add_heading("Acceptance criteria", level=3)
            for fr in frs:
                if fr.get("acceptance_criteria"):
                    p = doc.add_paragraph()
                    p.add_run(f"{_one_line(fr.get('id'))} – {_one_line(fr.get('title'))}").bold = True
                    p.paragraph_format.space_after = Pt(2)
                    _bullets(doc, fr["acceptance_criteria"])
    if r.get("non_functional_requirements"):
        doc.add_heading("Non-functional requirements", level=2)
        _table(doc, r["non_functional_requirements"],
               [("id", "ID"), ("category", "Category"), ("description", "Description"), ("metric", "Metric")])
    for key, title in (("constraints", "Constraints"), ("assumptions", "Assumptions"), ("open_questions", "Open questions")):
        if r.get(key):
            doc.add_heading(title, level=2)
            _bullets(doc, r[key])
    if r.get("glossary"):
        doc.add_heading("Glossary", level=2)
        _table(doc, r["glossary"], [("term", "Term"), ("definition", "Definition")])


def _verdict(doc, r: dict):
    if r.get("verdict") or r.get("score") not in (None, ""):
        p = doc.add_paragraph()
        p.add_run("Verdict: ").bold = True
        p.add_run(_one_line(r.get("verdict")))
        if r.get("score") not in (None, ""):
            p.add_run("    Score: ").bold = True
            p.add_run(f"{_one_line(r.get('score'))}/10")
    _text(doc, r.get("summary"))


ISSUE_COLS = [("severity", "Severity"), ("area", "Area"), ("description", "Issue"),
              ("suggestion", "Suggestion"), ("related", "Related")]


def _requirements_review(doc, project: dict):
    r = _data(project, "requirements_review")
    if not r:
        return
    doc.add_heading("Requirements review", level=1)
    _verdict(doc, r)
    if r.get("strengths"):
        doc.add_heading("Strengths", level=2)
        _bullets(doc, r["strengths"])
    if r.get("issues"):
        doc.add_heading("Issues", level=2)
        _table(doc, r["issues"], ISSUE_COLS)
    if r.get("missing_requirements"):
        doc.add_heading("Missing requirements", level=2)
        _table(doc, r["missing_requirements"], [("title", "Capability"), ("why", "Why")])
    if r.get("questions_for_stakeholders"):
        doc.add_heading("Questions for stakeholders", level=2)
        _bullets(doc, r["questions_for_stakeholders"])
    if r.get("flow_suggestions"):
        doc.add_heading("Suggested flows", level=2)
        _table(doc, r["flow_suggestions"], [("name", "Flow"), ("why", "Why"), ("related", "Related")])


def _flows(doc, project: dict, images: dict):
    r = _data(project, "flows")
    flows = r.get("flows") or []
    if not flows:
        return
    doc.add_heading("Flows", level=1)
    _table(doc, flows, [("id", "ID"), ("name", "Flow"), ("type", "Type"), ("trigger", "Trigger")])
    for i, f in enumerate(flows):
        doc.add_heading(f"{_one_line(f.get('id'))} {_one_line(f.get('name'))}".strip() or f"Flow {i + 1}", level=2)
        _text(doc, f.get("description"))
        _kv(doc, "Type", f.get("type"))
        _kv(doc, "Actors", f.get("actors"))
        _kv(doc, "Trigger", f.get("trigger"))
        _figure(doc, images, f"flow:{i}", f"{_one_line(f.get('name'))} flow", f.get("mermaid"))
        if f.get("steps"):
            doc.add_heading("Steps", level=3)
            _table(doc, f["steps"], [("n", "#"), ("actor", "Actor"), ("action", "Action"),
                                     ("details", "Details"), ("covers", "Covers")])
        if f.get("edge_cases"):
            doc.add_heading("Edge cases", level=3)
            _bullets(doc, f["edge_cases"])
    if r.get("coverage_notes"):
        doc.add_heading("Coverage notes", level=2)
        _text(doc, r["coverage_notes"])


def _architecture(doc, project: dict, images: dict):
    a = _data(project, "architecture")
    if not a:
        return
    doc.add_heading("Architecture", level=1)
    _kv(doc, "Style", a.get("style"))
    _text(doc, a.get("summary"))
    if a.get("diagram_mermaid"):
        doc.add_heading("System diagram", level=2)
        _figure(doc, images, "arch:system", "System architecture", a.get("diagram_mermaid"))
    if a.get("components"):
        doc.add_heading("Components", level=2)
        for c in a["components"]:
            doc.add_heading(_one_line(c.get("name")) or "Component", level=3)
            for key, label in (("type", "Type"), ("responsibility", "Responsibility"), ("technology", "Technology"),
                               ("interfaces", "Interfaces"), ("covers", "Covers")):
                _kv(doc, label, c.get(key))
    if a.get("tech_stack"):
        doc.add_heading("Tech stack", level=2)
        _table(doc, a["tech_stack"], [("layer", "Layer"), ("choice", "Choice"), ("reason", "Reason"),
                                      ("alternatives", "Alternatives")])
    if a.get("nfr_strategies"):
        doc.add_heading("Non-functional strategies", level=2)
        _table(doc, a["nfr_strategies"], [("concern", "Concern"), ("approach", "Approach"), ("related", "Related")])
    dep = a.get("deployment") or {}
    if dep:
        doc.add_heading("Deployment", level=2)
        _text(doc, dep.get("description"))
        _kv(doc, "Environments", dep.get("environments"))
        _figure(doc, images, "arch:deployment", "Deployment", dep.get("diagram_mermaid"))
    if a.get("improvements"):
        doc.add_heading("Suggested improvements", level=2)
        _table(doc, a["improvements"], [("title", "Improvement"), ("description", "Description"),
                                        ("impact", "Impact"), ("effort", "Effort")])
    if a.get("risks"):
        doc.add_heading("Risks", level=2)
        _table(doc, a["risks"], [("risk", "Risk"), ("mitigation", "Mitigation")])


def _data_model(doc, project: dict, images: dict):
    dm = _data(project, "architecture").get("data_model") or {}
    if not dm:
        return
    doc.add_heading("Data model", level=1)
    _figure(doc, images, "arch:er", "Entity relationship diagram", dm.get("er_mermaid"))
    for e in dm.get("entities") or []:
        doc.add_heading(_one_line(e.get("name")) or "Entity", level=2)
        _text(doc, e.get("description"))
        _table(doc, e.get("fields"), [("name", "Field"), ("type", "Type"), ("notes", "Notes")])


def _api(doc, project: dict):
    api = _data(project, "architecture").get("api") or []
    if not api:
        return
    doc.add_heading("API", level=1)
    _table(doc, api, [("method", "Method"), ("path", "Path"), ("description", "Description"), ("auth", "Auth")])
    if any(x.get("request") or x.get("response") for x in api):
        doc.add_heading("Request and response details", level=2)
        for x in api:
            if not (x.get("request") or x.get("response")):
                continue
            p = doc.add_paragraph()
            r = p.add_run(f"{_one_line(x.get('method'))} {_one_line(x.get('path'))}".strip())
            r.bold = True
            r.font.name = "Consolas"
            p.paragraph_format.space_after = Pt(2)
            _kv(doc, "Request", x.get("request"))
            _kv(doc, "Response", x.get("response"))


def _decisions(doc, project: dict):
    decisions = _data(project, "architecture").get("decisions") or []
    if not decisions:
        return
    doc.add_heading("Architecture decisions", level=1)
    for d in decisions:
        doc.add_heading(f"{_one_line(d.get('id'))}: {_one_line(d.get('title'))}".strip(": "), level=2)
        _kv(doc, "Context", d.get("context"))
        _kv(doc, "Decision", d.get("decision"))
        if d.get("alternatives"):
            _lead(doc, "Alternatives considered")
            _bullets(doc, d["alternatives"])
        _kv(doc, "Consequences", d.get("consequences"))


def _architecture_review(doc, project: dict):
    r = _data(project, "architecture_review")
    if not (r.get("verdict") or r.get("summary") or r.get("issues") or r.get("coverage_gaps")):
        return
    doc.add_heading("Architecture review", level=1)
    _verdict(doc, r)
    if r.get("issues"):
        doc.add_heading("Issues", level=2)
        _table(doc, r["issues"], ISSUE_COLS)
    if r.get("coverage_gaps"):
        doc.add_heading("Requirement coverage gaps", level=2)
        _table(doc, r["coverage_gaps"], [("requirement", "Requirement"), ("gap", "Gap")])


def _plan(doc, project: dict):
    r = _data(project, "architecture_review")
    plan = r.get("implementation_plan") or []
    guide = r.get("coding_guide") or {}
    if plan:
        doc.add_heading("Implementation plan", level=1)
        for m in plan:
            doc.add_heading(_one_line(m.get("milestone")) or "Milestone", level=2)
            _kv(doc, "Goal", m.get("goal"))
            if m.get("tasks"):
                _lead(doc, "Tasks")
                _bullets(doc, m["tasks"], prefix="☐ ")
            _kv(doc, "Covers", m.get("covers"))
            _kv(doc, "Done when", m.get("done_when"))
    if guide:
        doc.add_heading("Coding guide", level=1)
        if guide.get("folder_structure"):
            doc.add_heading("Repository layout", level=2)
            p = doc.add_paragraph()
            r_ = p.add_run(_t(guide["folder_structure"]))
            r_.font.name = "Consolas"
            r_.font.size = Pt(8.5)
        if guide.get("getting_started"):
            doc.add_heading("Getting started", level=2)
            for i, s in enumerate(guide["getting_started"], 1):
                _runs(doc.add_paragraph(), f"{i}. {_t(s)}")
        if guide.get("conventions"):
            doc.add_heading("Conventions", level=2)
            _bullets(doc, guide["conventions"])
        if guide.get("testing_strategy"):
            doc.add_heading("Testing", level=2)
            _text(doc, guide["testing_strategy"])


def _status(doc, project: dict):
    stages = project.get("stages") or {}
    if not stages:
        return
    doc.add_heading("Appendix: generation status", level=1)
    _table(doc, [{"stage": k, "status": v.get("status", ""),
                  "model": " / ".join(x for x in (v.get("provider"), v.get("model")) if x),
                  "updated": (v.get("updated") or "")[:19].replace("T", " ")} for k, v in stages.items()],
           [("stage", "Stage"), ("status", "Status"), ("model", "Provider / model"), ("updated", "Updated")])


# ---------------------------------------------------------------- entry point

def build_docx(project: dict, images: dict | None = None, diagram_id: str | None = None) -> bytes:
    """The full project as a .docx, or just one hand-drawn diagram when `diagram_id` is given."""
    images = decode_images(images or {})
    name = _one_line(project.get("name")) or "Project"
    today = storage.now()[:10]

    if diagram_id:
        d = next((x for x in project.get("diagrams", []) if x.get("id") == diagram_id), None)
        if d is None:
            raise KeyError(diagram_id)
        doc = _new_document(f"{name} · {_one_line(d.get('name'))}")
        _title_page(doc, d.get("name") or "Diagram",
                    f"{KIND_NAMES.get(d.get('kind'), 'Diagram')} · {name}", [f"Generated by ArchFlow AI on {today}"])
        _diagram_detail(doc, project, d, images, level=1)
    else:
        doc = _new_document(name)
        req = _data(project, "requirements")
        _title_page(doc, name, "Architecture & flow documentation", [f"Generated by ArchFlow AI on {today}"])
        if req.get("summary") or project.get("idea"):
            _text(doc, req.get("summary") or project.get("idea"))
        _page_break(doc)
        _contents(doc)
        _overview(doc, project)
        _requirements(doc, project)
        _requirements_review(doc, project)
        _flows(doc, project, images)
        _manual_diagrams(doc, project, images, "flow")
        _architecture(doc, project, images)
        _manual_diagrams(doc, project, images, "architecture")
        _data_model(doc, project, images)
        _api(doc, project)
        _decisions(doc, project)
        _manual_diagrams(doc, project, images, "other")
        _architecture_review(doc, project)
        _plan(doc, project)
        _status(doc, project)

    doc.core_properties.title = name
    doc.core_properties.subject = "Architecture & flow documentation"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
