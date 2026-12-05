import csv, io, json
from django.http import HttpResponse
from django.utils.text import slugify


sl = lambda x: slugify(x, allow_unicode=True)
PREFIX = {"symptoms": "S", "questions": "Q", "sources": "SRC", "information": "I",
          "red_flags": "R", "others": "O"}


def _group(i):
    if i.category == "others" and "red" in (i.custom_category or "").lower():
        return "red_flags"
    return i.category


def assign_ids(items):
    """Sets i.serial (1,2,3..) and i.uid (e.g. 'breast.breast-pain.Q1') on each item.
    Serial restarts per sub-topic + group. Always pass the FULL ordered list (not a filtered one)."""
    count = {}
    for i in items:
        t, s, g = i.subtopic.topic.name, i.subtopic.name, _group(i)
        count[(t, s, g)] = count.get((t, s, g), 0) + 1
        i.serial = count[(t, s, g)]
        i.uid = f"{sl(t)}.{sl(s)}.{PREFIX.get(g, 'O')}{i.serial}"
    return items


def _opt_ids(options, qid):
    out = []
    for o in options or []:
        d = {"label": o["label"]}
        fu = o.get("followup")
        if fu:
            fid = f"{qid}.{sl(o['label'].replace('/', ' '))}"
            d["followup"] = {"id": fid, "question": fu["question"],
                             "options": _opt_ids(fu.get("options"), fid)}
        out.append(d)
    return out


def nested(items):
    """Symptom-checker ready structure: topic > subtopic > symptoms/questions/sources/information/others.
    Items must already be ordered by order_index (questions) before calling."""
    out = {}
    assign_ids(items)
    for i in items:
        s = out.setdefault(i.subtopic.topic.name, {}).setdefault(
            i.subtopic.name, {
                "symptoms": [], "questions": [], "sources": [],
                "information": [], "red_flags": [], "others": {},
                "keywords": i.subtopic.keywords,
                "entries": {},          # NEW: same data with id / serial no / options
            })
        ent = {"id": i.uid, "no": i.serial, "text": i.content}
        if i.category == "questions":
            ent["options"] = _opt_ids(getattr(i, "options", None), i.uid)
            ent["response_type"] = getattr(i, "response_type", "") or ("single_choice" if ent["options"] else "text")
            m = getattr(i, "meta", None) or {}
            ent.update({k: v for k, v in (("question_id", m.get("qid")), ("source_id", m.get("qid")), ("section", m.get("section")),
                                           ("follow_up", m.get("followup"))) if v})
        g = _group(i)
        ekey = g if g != "others" else (i.custom_category or "others")
        s["entries"].setdefault(ekey, []).append(ent)
        if i.category == "others":
            key = (i.custom_category or "other").lower().replace(" ", "_")
            if "red" in key:
                s["red_flags"].append(i.content)
            else:
                s["others"].setdefault(i.custom_category or "other", []).append(i.content)
        else:
            s[i.category].append(i.content)
    return {
        "topics": [
            {
                "name": t, "slug": sl(t),
                "subtopics": [
                    dict(name=n, slug=sl(n), **{k: v for k, v in c.items() if k != "keywords"},
                         keywords=c.get("keywords", ""))
                    for n, c in subs.items()
                ]
            }
            for t, subs in out.items()
        ]
    }


def _flat(items):
    assign_ids(items)
    return [
        dict(id=i.uid, no=i.serial, topic=i.subtopic.topic.name, subtopic=i.subtopic.name,
             category=i.label, content=i.content, order_index=i.order_index,
             options=json.dumps(getattr(i, "options", None) or [], ensure_ascii=False)
             if i.category == "questions" else "",
             response_type=(getattr(i, "response_type", "") or "") if i.category == "questions" else "",
             question_id=(getattr(i, "meta", None) or {}).get("qid", ""),
             source_id=(getattr(i, "meta", None) or {}).get("qid", ""),
             section=(getattr(i, "meta", None) or {}).get("section", ""),
             follow_up=(getattr(i, "meta", None) or {}).get("followup", ""))
        for i in items
    ]


def _lines(data):
    """(level, text) lines for docx/pdf."""
    for t in data["topics"]:
        yield 1, t["name"]
        for s in t["subtopics"]:
            yield 2, s["name"]
            groups = [(k.title(), s[k]) for k in ("symptoms", "questions", "sources", "information", "red_flags")]
            groups += list(s.get("others", {}).items())
            for label, vals in groups:
                if not vals:
                    continue
                yield 3, label
                ents = {a["text"]: a for a in s.get("entries", {}).get(
                    label.lower().replace(" ", "_"), [])}
                for x in vals:
                    a = ents.get(x)
                    extra = ""
                    if a and a.get("options"):
                        extra = "  [" + ", ".join(o["label"] for o in a["options"]) + "]"
                    yield 4, (f'{a["id"]}  ' if a else "") + x + extra


# ---------------------------------------------------------------------------
# Master-review layout (same as the doctor's Master Review sheet): one row / block per question
# ---------------------------------------------------------------------------
RT_LABEL = {"single_choice": "Single-select", "multi_choice": "Multi-select", "yes_no": "Yes / No",
            "text": "Free text", "number": "Number"}
M_HEAD = ["S.No", "Module", "Section (as in doc)", "Source file", "Question ID",
          "Clinical relevance / source note (as in doc)", "Question (patient-facing)",
          "Response type", "Answer options", "Conditional follow-up and other text (as in doc)",
          "Doctor decision", "Doctor comments"]
M_KEYS = ["sno", "module", "section", "source_file", "qid", "note", "question",
          "rtype", "options_txt", "followup", "decision", "comment"]
M_WIDTH = [6, 26, 26, 28, 14, 44, 46, 16, 44, 60, 14, 40]


def _fu_text(i):
    """Conditional follow-up: doc-la irundha text irundha adhu, illana nested follow-ups-a list pannum."""
    m = getattr(i, "meta", None) or {}
    if m.get("followup"):
        return m["followup"]
    lines = []

    def walk(opts, depth):
        for o in opts or []:
            fu = o.get("followup")
            if fu:
                sub = [x["label"] for x in fu.get("options", [])]
                lines.append("    " * depth + f'If "{o["label"]}": {fu["question"]}'
                             + (f' [{", ".join(sub)}]' if sub else ""))
                walk(fu.get("options"), depth + 1)
    walk(getattr(i, "options", None), 0)
    return "\n".join(lines)


def qrows(items):
    """Question items -> list of dicts (master layout). Items must already be in document order."""
    assign_ids(items)
    out, n = [], 0
    for i in items:
        if i.category != "questions":
            continue
        n += 1
        m = getattr(i, "meta", None) or {}
        opts = [o["label"] for o in (getattr(i, "options", None) or [])]
        rt = getattr(i, "response_type", "") or ("single_choice" if opts else "text")
        st = getattr(i, "review_status", "") or ""
        orig = getattr(i, "review_original", None)
        comment = getattr(i, "review_reason", "") or ""
        if orig:
            comment = (comment + "\n" if comment else "") + "Edited. Original: " + orig.get("content", "")
        out.append(dict(
            sno=n, module=i.subtopic.name, topic=i.subtopic.topic.name,
            section=m.get("section", ""), source_file=getattr(i, "source_file", "") or "",
            qid=m.get("qid") or i.uid, sys_id=i.uid, note=m.get("note", ""), question=i.content,
            rtype=RT_LABEL.get(rt, rt), options=opts,
            options_txt="\n".join(f"{k}. {o}" for k, o in enumerate(opts, 1)),
            followup=_fu_text(i),
            decision={"approved": "Approved", "disapproved": "Disapproved", "edited": "Edited"}.get(st, ""),
            comment=comment))
    return out


def _others(items):
    """Question alla vera items (symptoms / info / sources / red flags ...)."""
    assign_ids(items)
    return [dict(topic=i.subtopic.topic.name, module=i.subtopic.name, category=i.label,
                 id=i.uid, text=i.content) for i in items if i.category != "questions"]


def _by_module(rows):
    """[(topic, module, [rows])] - order maaraama."""
    out = []
    for r in rows:
        if not out or out[-1][0] != r["topic"] or out[-1][1] != r["module"]:
            out.append((r["topic"], r["module"], []))
        out[-1][2].append(r)
    return out


DEC_COLOR = {"Approved": "166534", "Disapproved": "991B1B", "Edited": "92400E"}


def _summary(rows):
    """'3 questions · 2 approved · 1 disapproved' for module headings."""
    n = len(rows)
    a = sum(1 for r in rows if r["decision"] == "Approved")
    x = sum(1 for r in rows if r["decision"] == "Disapproved")
    return f"{n} question{'s' if n != 1 else ''} · {a} approved · {x} disapproved"


def _master_csv(items):
    q, o = qrows(items), _others(items)
    b = io.StringIO()
    cols = M_HEAD + ["Topic", "System ID"] + (["Category", "Other item text"] if o else [])
    w = csv.writer(b)
    w.writerow(cols)
    for r in q:
        w.writerow([r[k] for k in M_KEYS] + [r["topic"], r["sys_id"]] + (["Questions", ""] if o else []))
    for x in o:
        row = [""] * len(M_HEAD) + [x["topic"], x["id"], x["category"], x["text"]]
        row[1] = x["module"]
        w.writerow(row)
    return "﻿" + b.getvalue()


def _master_xlsx(items):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    q, o = qrows(items), _others(items)
    wb = Workbook(); ws = wb.active; ws.title = "Master Review"
    ws.append(M_HEAD)
    for r in q:
        ws.append([r[k] for k in M_KEYS])
    hf, hfill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3864")
    for c in ws[1]:
        c.font, c.fill, c.alignment = hf, hfill, Alignment(wrap_text=True, vertical="center")
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    for n, wd in enumerate(M_WIDTH):
        ws.column_dimensions[chr(65 + n)].width = wd
    ws.freeze_panes = "F2"                  # Question ID varaikkum freeze
    ws.auto_filter.ref = ws.dimensions
    if o:
        w2 = wb.create_sheet("Other items")
        w2.append(["Topic", "Module", "Category", "ID", "Text"])
        for x in o:
            w2.append([x["topic"], x["module"], x["category"], x["id"], x["text"]])
        for c in w2[1]:
            c.font, c.fill = hf, hfill
        for k, wd in zip("ABCDE", (22, 28, 16, 40, 90)):
            w2.column_dimensions[k].width = wd
        for row in w2.iter_rows(min_row=2):
            row[4].alignment = Alignment(wrap_text=True, vertical="top")
    b = io.BytesIO(); wb.save(b)
    return b.getvalue()


def _master_docx(items):
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.shared import Cm, Pt, RGBColor
    q, o = qrows(items), _others(items)
    d = Document()
    sec = d.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = sec.page_height, sec.page_width
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Cm(1.5))
    d.styles["Normal"].font.size = Pt(9.5)
    last_topic = None
    for topic, module, rows in _by_module(q):
        if topic != last_topic:
            d.add_heading(topic, 0 if last_topic is None else 1); last_topic = topic
        d.add_heading(f"{module}  ({_summary(rows)})", 2)
        t = d.add_table(rows=1, cols=5); t.style = "Light Grid Accent 1"
        for c, h in zip(t.rows[0].cells, ("Question ID", "Question", "Response type", "Answer options", "Doctor decision")):
            c.text = ""; c.paragraphs[0].add_run(h).bold = True
        for r in rows:
            cells = t.add_row().cells
            cells[0].text = r["qid"]
            cells[1].text = ""
            p = cells[1].paragraphs[0]; p.add_run(r["question"]).bold = True
            if r["section"]:
                cells[1].add_paragraph("Section: " + r["section"]).runs[0].italic = True
            cells[2].text = r["rtype"]
            cells[3].text = r["options_txt"] or "—"
            if r["followup"]:
                fp = cells[3].add_paragraph(); fp.add_run("Follow-up: ").bold = True; fp.add_run(r["followup"])
            cells[4].text = ""
            dr = cells[4].paragraphs[0].add_run(r["decision"] or "Pending"); dr.bold = True
            dr.font.color.rgb = RGBColor.from_string(DEC_COLOR.get(r["decision"], "475569"))
            if r["comment"]:
                cp = cells[4].add_paragraph(); cp.add_run("Comment: ").bold = True; cp.add_run(r["comment"])
        for row in t.rows:
            for c, w in zip(row.cells, (2.6, 8.2, 2.6, 8.6, 4.5)):
                c.width = Cm(w)
    if o:
        d.add_heading("Other items", 1)
        for x in o:
            d.add_paragraph(f'{x["module"]} · {x["category"]} · {x["text"]}', style="List Bullet")
    b = io.BytesIO(); d.save(b)
    return b.getvalue()


def _chunks(text, max_lines=16, width=150):
    """Neenda text-a chunk-a pirikkum (approx rendered lines <= max_lines) - PDF row page-ku mela pogaama irukka."""
    if not text:
        return []
    out, cur, n = [], [], 0
    for line in str(text).split("\n"):
        parts = [line[k:k + 400] for k in range(0, len(line), 400)] or [""]     # romba neenda single line-um split
        for ln in parts:
            est = max(1, -(-len(ln) // width))
            if cur and n + est > max_lines:
                out.append("\n".join(cur)); cur, n = [], 0
            cur.append(ln); n += est
    if cur:
        out.append("\n".join(cur))
    return out


def _master_pdf(items):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    q, o = qrows(items), _others(items)
    st = getSampleStyleSheet()
    cell = ParagraphStyle("cell", parent=st["Normal"], fontSize=8.5, leading=11)
    bold = ParagraphStyle("bold", parent=cell, fontName="Helvetica-Bold")
    head = ParagraphStyle("head", parent=bold, textColor=colors.white)
    esc = lambda x: escape(str(x or "")).replace("\n", "<br/>")
    parts, last_topic = [], None
    for topic, module, rows in _by_module(q):
        if topic != last_topic:
            parts.append(Paragraph(escape(topic), st["Title"])); last_topic = topic
        parts.append(Paragraph(f"{escape(module)} <font size=9 color='#64748b'>({escape(_summary(rows))})</font>", st["Heading2"]))
        data = [[Paragraph(h, head) for h in ("Question ID", "Question", "Response type", "Answer options", "Doctor decision")]]
        spans = []
        for r in rows:
            qtxt = f"<b>{esc(r['question'])}</b>" + (f"<br/><i>Section: {esc(r['section'])}</i>" if r["section"] else "")
            dec = (f"<font color='#{DEC_COLOR.get(r['decision'], '475569')}'><b>{esc(r['decision'] or 'Pending')}</b></font>"
                   + (f"<br/>{esc(r['comment'])}" if r["comment"] else ""))
            data.append([Paragraph(esc(r["qid"]), bold), Paragraph(qtxt, cell),
                         Paragraph(esc(r["rtype"]), cell), Paragraph(esc(r["options_txt"]) or "—", cell),
                         Paragraph(dec, cell)])
            # Follow-up romba neelama irukkum -> reportlab oru row-a split panna mudiyaadhu, so thaniya
            # chunk row-a (full width) pirichi podrom. Appo ethana perusa irundhalum page-ku mela pogaadhu.
            for n, chunk in enumerate(_chunks(r["followup"])):
                lab = "<b>Follow-up:</b><br/>" if n == 0 else ""
                data.append(["", Paragraph(lab + esc(chunk), cell), "", "", ""])
                spans.append(("SPAN", (1, len(data) - 1), (4, len(data) - 1)))
        t = Table(data, colWidths=[2.6 * cm, 8.2 * cm, 2.6 * cm, 8.6 * cm, 4.4 * cm], repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3864")),
                               ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")])] + spans))
        parts += [t, Spacer(1, 10)]
    if o:
        parts.append(Paragraph("Other items", st["Heading2"]))
        parts += [Paragraph("• " + esc(f'{x["module"]} · {x["category"]} · {x["text"]}'), cell) for x in o]
    b = io.BytesIO()
    SimpleDocTemplate(b, pagesize=landscape(A4), leftMargin=1.2 * cm, rightMargin=1.2 * cm,
                      topMargin=1.2 * cm, bottomMargin=1.2 * cm).build(parts or [Paragraph("Empty", st["Normal"])])
    return b.getvalue()


def export(items, fmt):
    data, rows = nested(items), _flat(items)
    if fmt == "json":
        return _r(json.dumps(data, ensure_ascii=False, indent=2), "application/json", "knowledge_base.json")
    if fmt == "flat_json":
        return _r(json.dumps(rows, ensure_ascii=False, indent=2), "application/json", "dataset_flat.json")
    if fmt == "vector":
        out = [dict(r, vector=i.vector) for r, i in zip(rows, items)]
        return _r(json.dumps(out, ensure_ascii=False), "application/json", "dataset_vectors.json")
    if fmt == "csv":
        return _r(_master_csv(items), "text/csv", "dataset.csv")
    if fmt == "xlsx":
        return _r(_master_xlsx(items),
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "dataset.xlsx")
    if fmt == "docx":
        return _r(_master_docx(items),
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "dataset.docx")
    if fmt == "pdf":
        return _r(_master_pdf(items), "application/pdf", "dataset.pdf")


def release_export(release, fmt):
    """Export from a frozen Release snapshot (data already nested JSON)."""
    data = release.data
    items_fake = []          # we build a minimal duck-typed list for flat/csv/xlsx

    class _FakeItem:
        def __init__(self, topic_name, sub_name, keywords, cat, custom, content, order, options=None):
            class _S:
                pass
            class _T:
                pass
            t = _T(); t.name = topic_name
            s = _S(); s.name = sub_name; s.topic = t; s.keywords = keywords
            self.subtopic = s
            self.category = cat
            self.custom_category = custom
            self.content = content
            self.order_index = order
            self.vector = None
            self.options = options or []

            @property
            def label(self_inner):
                return self_inner.custom_category if self_inner.category == "others" and self_inner.custom_category \
                    else dict(CATEGORIES_DISPLAY).get(self_inner.category, self_inner.category)

        @property
        def label(self):
            return self.custom_category if self.category == "others" and self.custom_category \
                else {"symptoms": "Symptoms", "questions": "Questions", "sources": "Sources",
                      "information": "Information", "others": "Others"}.get(self.category, self.category)

    for t in data.get("topics", []):
        for s in t.get("subtopics", []):
            kw = s.get("keywords", "")
            for cat in ("symptoms", "questions", "sources", "information", "red_flags"):
                for idx, c in enumerate(s.get(cat, [])):
                    opts = []
                    if cat == "questions":
                        ents = s.get("entries", {}).get("questions", [])
                        opts = ents[idx].get("options", []) if idx < len(ents) else []
                    fi = _FakeItem(t["name"], s["name"], kw, "others" if cat == "red_flags" else cat,
                                   "red_flags" if cat == "red_flags" else "", c, idx, opts)
                    items_fake.append(fi)
            for custom, vals in s.get("others", {}).items():
                for idx, c in enumerate(vals):
                    items_fake.append(_FakeItem(t["name"], s["name"], kw, "others", custom, c, idx))

    if fmt == "json":
        return _r(json.dumps(data, ensure_ascii=False, indent=2), "application/json",
                  f"release_v{release.version}.json")
    return export(items_fake, fmt)


def _r(data, ctype, name):
    r = HttpResponse(data, content_type=ctype)
    r["Content-Disposition"] = f'attachment; filename="{name}"'
    return r