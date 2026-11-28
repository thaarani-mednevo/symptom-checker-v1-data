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
             if i.category == "questions" else "")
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
        b = io.StringIO()
        w = csv.DictWriter(b, fieldnames=["id", "no", "topic", "subtopic", "category", "content", "order_index", "options"])
        w.writeheader(); w.writerows(rows)
        return _r("\ufeff" + b.getvalue(), "text/csv", "dataset.csv")
    if fmt == "xlsx":
        from openpyxl import Workbook
        wb = Workbook(); ws = wb.active
        ws.append(["id", "no", "topic", "subtopic", "category", "content", "order_index", "options"])
        for r in rows:
            ws.append(list(r.values()))
        b = io.BytesIO(); wb.save(b)
        return _r(b.getvalue(),
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "dataset.xlsx")
    if fmt == "docx":
        from docx import Document
        d = Document()
        for lv, tx in _lines(data):
            d.add_heading(tx, lv - 1) if lv < 4 else d.add_paragraph(tx, style="List Bullet")
        b = io.BytesIO(); d.save(b)
        return _r(b.getvalue(),
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "dataset.docx")
    if fmt == "pdf":
        from xml.sax.saxutils import escape
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph
        st = getSampleStyleSheet()
        sty = {1: "Heading1", 2: "Heading2", 3: "Heading4", 4: "Normal"}
        parts = [Paragraph(("• " if lv == 4 else "") + escape(tx), st[sty[lv]])
                 for lv, tx in _lines(data)]
        b = io.BytesIO()
        SimpleDocTemplate(b).build(parts or [Paragraph("Empty", st["Normal"])])
        return _r(b.getvalue(), "application/pdf", "dataset.pdf")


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