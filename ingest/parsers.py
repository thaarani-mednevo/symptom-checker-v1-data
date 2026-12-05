import csv, io, json, os, re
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

# ---------------------------------------------------------------------------
# Headings-based tables (CSV / Excel)
#   Heading names are matched loosely, so all of these work:
#     Topic | Module | Main topic          -> topic
#     Sub-topic | Subtopic | Sub topic     -> sub-topic
#     Symptoms / Questions / Red flags / Information / Sources  -> one column per category
#   A cell may hold several lines (one item per line). Blank Topic / Sub-topic cells
#   repeat the value above (merged-cell style).
# ---------------------------------------------------------------------------
_HEAD = {"topic": "topic", "module": "topic", "main topic": "topic", "maintopic": "topic", "title": "topic",
         "subtopic": "subtopic", "sub topic": "subtopic", "sub module": "subtopic", "submodule": "subtopic",
         "subtitle": "subtopic",
         "symptom": "symptoms", "symptoms": "symptoms", "question": "questions", "questions": "questions",
         "red flag": "red_flags", "red flags": "red_flags", "redflags": "red_flags",
         "info": "information", "information": "information", "source": "sources", "sources": "sources"}
_CAT_COLS = ("symptoms", "questions", "red_flags", "information", "sources")


def _head(k):
    k = re.sub(r"[\s_\-]+", " ", str(k).strip().lower())
    return _HEAD.get(k, k)


def _table(rows, d):
    """rows: list of dicts keyed by the file's headings."""
    out, last_t, last_s = [], "", ""
    for raw in rows:
        row = {}
        for k, v in raw.items():
            if k is None: continue
            if isinstance(v, str): v = v.strip()
            row[_head(k)] = v
        if not any(v not in (None, "") for v in row.values()): continue
        if "topic" in row:
            if row["topic"] in (None, ""): row["topic"] = last_t
            elif row["topic"] != last_t: last_t, last_s = row["topic"], ""
        if "subtopic" in row:
            if row["subtopic"] in (None, ""): row["subtopic"] = last_s
            else: last_s = row["subtopic"]
        wide = [c for c in _CAT_COLS if row.get(c) not in (None, "")]
        flat = row.get("content") or row.get("text") or row.get("category")   # old one-item-per-row layout
        if wide and not flat:
            base = {k: v for k, v in row.items() if k in ("topic", "subtopic")}
            for c in wide:
                for line in str(row[c]).splitlines():
                    line = line.strip()
                    if c != "questions" or not line.startswith(">"):       # '>' = follow-up line, keep as is
                        line = re.sub(r"^(?:[-*\u2022]+|\d+[.)])\s+", "", line)
                    if line:
                        out.append(_norm(dict(base, category=c, content=line), d))
        else:
            out.append(_norm(row, d))
    return out

# ---------------------------------------------------------------------------
# "Master Review" sheet: one row per question.
#   Module -> sub-topic. Topic = Topic box, else file name ("Cardiovascular_Module_Master_Review" -> "Cardiovascular")
# ---------------------------------------------------------------------------
def _is_master(rows):
    ks = {re.sub(r"\s+", " ", str(k or "").strip().lower()) for k in (rows[0] if rows else {})}
    return "question id" in ks and any(k.startswith("question (") for k in ks)


def _topic_from_name(name):
    base = re.sub(r"[_\-]+", " ", os.path.splitext(os.path.basename(name or ""))[0])
    base = re.sub(r"\b(module|master|review|questions?|dataset|data)\b", " ", base, flags=re.I)
    return " ".join(base.split()).title() or "Untitled"


def _opts_cell(s):
    out = []
    for line in str(s or "").splitlines():
        line = re.sub(r"^\s*(?:\d+[.)]|[-*\u2022]+)\s*", "", line).strip().rstrip(".").strip()
        if line:
            out.append({"label": line})
    return out


def _rtype(raw, has_opts):
    s = str(raw or "").lower()
    if "multi" in s:
        t = "multi_choice"
    elif "single" in s or "relationship" in s:
        t = "single_choice"
    elif "numer" in s:
        t = "number"
    elif "text" in s:
        t = "text"
    else:
        t = "single_choice" if has_opts else "text"
    if has_opts and t in ("text", "number"):        # options irundha adhuve answer
        t = "single_choice"
    return t


def _master(rows, d, fname):
    topic = d["topic"] or _topic_from_name(fname)
    out = []
    for raw in rows:
        r = {re.sub(r"\s+", " ", str(k or "").strip().lower()): v for k, v in raw.items()}
        cell = lambda *pre: next((str(v).strip() for k, v in r.items()
                                  if v not in (None, "") and k.startswith(pre)), "")
        q = " ".join(cell("question (").strip("\u201c\u201d\" ").split()).replace("|", "/")
        if not q:
            continue                                   # note-only rows (patient question illa)
        opts = _opts_cell(cell("answer options"))
        rdoc = cell("response type")
        decision, comment = cell("doctor decision").lower(), cell("doctor comments")
        status = "approved" if decision.startswith("approv") else \
                 "disapproved" if decision.startswith(("disapprov", "reject")) else "pending"
        out.append({"topic": topic, "subtopic": cell("module") or d["subtopic"] or "General",
                    "category": "questions", "custom_category": "", "content": q,
                    "options": opts, "vector": None,
                    "extra": {"response_type": _rtype(rdoc, bool(opts)), "review_status": status,
                              "review_reason": comment if status == "disapproved" else "",
                              "meta": {"qid": cell("question id"), "section": cell("section"),
                                       "note": cell("clinical"), "followup": cell("conditional"),
                                       "rdoc": rdoc}}})
    return out

def _csv(f, d):
    rows = list(csv.DictReader(io.StringIO(f.read().decode("utf-8-sig"))))
    return _master(rows, d, getattr(f, "name", "")) if _is_master(rows) else _table(rows, d)

def _xlsx(f, d):
    from openpyxl import load_workbook
    ws = load_workbook(f, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    if not rows: return []
    head = [str(h or "").strip() for h in rows[0]]
    recs = [dict(zip(head, r)) for r in rows[1:] if any(c is not None for c in r)]
    return _master(recs, d, getattr(f, "name", "")) if _is_master(recs) else _table(recs, d)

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