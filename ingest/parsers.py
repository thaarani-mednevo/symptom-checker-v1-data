import csv, io, json, os
VALID = {"symptoms", "questions", "sources", "information", "others"}
KEYS = {"options", "title", "topic", "subtitle", "subtopic", "category", "custom_category", "content", "information", "text", "vector", "embedding"}

def _norm(row, d):
    row = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    content = row.get("content") or row.get("information") or row.get("text") or ""
    if not content:
        extra = {k: v for k, v in row.items() if k not in KEYS and v not in (None, "")}
        content = json.dumps(extra, ensure_ascii=False) if extra else ""
    if isinstance(content, (dict, list)): content = json.dumps(content, ensure_ascii=False)
    cat = str(row.get("category") or d["category"]).strip().lower()
    custom = row.get("custom_category") or d["custom_category"]
    if cat not in VALID: custom, cat = cat, "others"
    vec = row.get("vector") or row.get("embedding")
    if isinstance(vec, str):
        try: vec = json.loads(vec)
        except ValueError: vec = None
    opts = row.get("options")
    if isinstance(opts, str): opts = split_opts(opts)
    opts = [{"label": o} if isinstance(o, str) else o for o in (opts or [])]
    return dict(options=opts, topic=str(row.get("topic") or row.get("title") or d["topic"] or "Untitled"),
                subtopic=str(row.get("subtopic") or row.get("subtitle") or d["subtopic"] or "General"),
                category=cat, custom_category=custom or "", content=str(content), vector=vec)

def _json(f, d):
    data = json.loads(f.read().decode("utf-8-sig"))
    if isinstance(data, dict): data = data.get("records") or data.get("data") or [data]
    return [_norm(r, d) for r in data if isinstance(r, dict)]

def _csv(f, d):
    return [_norm(r, d) for r in csv.DictReader(io.StringIO(f.read().decode("utf-8-sig")))]

def _xlsx(f, d):
    from openpyxl import load_workbook
    ws = load_workbook(f, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    if not rows: return []
    head = [str(h or "").strip() for h in rows[0]]
    return [_norm(dict(zip(head, r)), d) for r in rows[1:] if any(c is not None for c in r)]

def _text_entry(text, f, d):
    t = dict(d); t["topic"] = d["topic"] or os.path.splitext(f.name)[0]
    return [_norm({"content": text}, t)]

def _pdf(f, d):
    from pypdf import PdfReader
    return _text_entry("\n".join(p.extract_text() or "" for p in PdfReader(f).pages), f, d)

def _docx(f, d):
    from docx import Document
    return _text_entry("\n".join(p.text for p in Document(f).paragraphs), f, d)

PARSERS = {"json": _json, "vector": _json, "csv": _csv, "xlsx": _xlsx, "pdf": _pdf, "docx": _docx}

def parse(upload, fmt, defaults):
    return PARSERS[fmt](upload, defaults)


# ---------------------------------------------------------------------------
# Question options + follow-ups
#   Where is the lump? | head, neck, breast, abdomen
#   > neck => Which part of the neck? | front, back, under the jaw
#   > breast => Which breast? | left, right, both
#   >> front => (2nd-level follow-up, optional)
# ---------------------------------------------------------------------------
import re
_FU = re.compile(r"^(>+)\s*(.+?)\s*=>\s*(.+)$")

def split_opts(s):
    return [o.strip() for o in re.split(r"[,;]", s or "") if o.strip()]

def parse_q(text):
    q, _, o = text.partition("|")
    return q.strip(), split_opts(o)

def fold_questions(items):
    """items: list of dicts (category, content, ...). Question lines starting with '>' are
    merged into the previous question's options as follow-ups. Returns new list."""
    out, cur, levels = [], None, []
    for it in items:
        if it.get("category") != "questions":
            out.append(it); cur, levels = None, []; continue
        txt = (it.get("content") or "").strip()
        m = _FU.match(txt)
        if m and cur is not None:
            depth = min(len(m.group(1)), len(levels))
            labels = split_opts(m.group(2))
            q, opts = parse_q(m.group(3))
            nxt = []
            for plist in levels[depth - 1]:
                for lab in labels:
                    tgt = next((o for o in plist if o["label"].lower() == lab.lower()), None)
                    if tgt is None:
                        tgt = {"label": lab}; plist.append(tgt)
                    fu = {"question": q, "options": [{"label": o} for o in opts]}
                    tgt["followup"] = fu
                    nxt.append(fu["options"])
            levels = levels[:depth] + [nxt]
            continue
        q, opts = parse_q(txt)
        options = [{"label": o} for o in opts] or it.get("options") or []
        cur = dict(it, content=q, options=options)
        levels = [[cur["options"]]]
        out.append(cur)
    return out

def _fu_lines(options, depth):
    for o in options or []:
        fu = o.get("followup")
        if fu:
            opts = ", ".join(x["label"] for x in fu.get("options", []))
            yield f'{">" * depth} {o["label"]} => {fu["question"]}' + (f" | {opts}" if opts else "")
            yield from _fu_lines(fu.get("options"), depth + 1)

def question_lines(content, options):
    """Inverse of fold_questions: Item -> editor text lines."""
    opts = ", ".join(o["label"] for o in options or [])
    yield content + (f" | {opts}" if opts else "")
    yield from _fu_lines(options, 1)