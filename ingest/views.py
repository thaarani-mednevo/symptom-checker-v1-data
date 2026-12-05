import io, json, os, re
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import Item, Topic, Subtopic, Release, Document, CATEGORIES, FORMATS, RESPONSE_TYPES, REVIEW_STATUS
from .parsers import parse, fold_questions, question_lines
from .exporters import nested, export, release_export, assign_ids

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _sub(topic_name, sub_name):
    t = Topic.objects.filter(name__iexact=topic_name).first() \
        or Topic.objects.create(name=topic_name)
    return Subtopic.objects.filter(topic=t, name__iexact=sub_name).first() \
        or Subtopic.objects.create(topic=t, name=sub_name)


def _unpublished_count():
    """Count items changed vs latest release (by content, not timestamps)."""
    last = Release.latest()
    items = list(_draft_items())
    if not last:
        return len(items)
    # flatten draft: (topic, subtopic, category, content) tuples
    draft = {(i.subtopic.topic.name, i.subtopic.name,
              "red_flags" if (i.category == "others" and i.custom_category == "red_flags") else i.category,
              i.content + (_osig(i.options) if i.category == "questions" else "")) for i in items}
    # flatten release
    rel = set()
    for t in last.data.get("topics", []):
        for s in t.get("subtopics", []):
            for cat in ("symptoms", "questions", "sources", "information", "red_flags"):
                qents = s.get("entries", {}).get("questions", [])
                for n, c in enumerate(s.get(cat, [])):
                    if cat == "questions":
                        c += _osig(qents[n].get("options", []) if n < len(qents) else [])
                    rel.add((t["name"], s["name"], cat, c))
            for cc, vals in s.get("others", {}).items():
                for c in vals:
                    rel.add((t["name"], s["name"], "others", c))
    return len(draft ^ rel)


def _osig(options):
    """Signature of options (labels + follow-ups, ids stripped) for the unpublished-change count."""
    def strip(os_):
        return [{"label": o["label"], **({"followup": {"question": o["followup"]["question"],
                 "options": strip(o["followup"].get("options", []))}} if o.get("followup") else {})}
                for o in os_ or []]
    s = json.dumps(strip(options), sort_keys=True, ensure_ascii=False)
    return "" if s == "[]" else "||" + s


def _draft_items():
    return Item.objects.select_related("subtopic__topic").order_by(
        "subtopic__topic__name", "subtopic__name", "category", "order_index", "id")


def _auth(request):
    key = os.environ.get("DATAHUB_API_KEY")
    return not key or request.headers.get("X-API-Key") == key

# ---------------------------------------------------------------------------
# 1. Upload
# ---------------------------------------------------------------------------

UP_LABELS = {"symptom": "symptoms", "symptoms": "symptoms", "question": "questions", "questions": "questions",
             "red flag": "red_flags", "red flags": "red_flags", "red_flag": "red_flags", "red_flags": "red_flags",
             "information": "information", "info": "information", "source": "sources", "sources": "sources"}
FILE_FMT = {"json": "json", "csv": "csv", "xlsx": "xlsx", "pdf": "pdf", "docx": "docx", "txt": "text", "md": "text"}

def _save_items(items, fmt, src):
    """Create Items from parsed rows. Same Question ID already irundha skip (re-upload duplicate aagaadhu)."""
    n = 0
    for it in fold_questions(items):
        sub = _sub(it["topic"], it.get("subtopic") or "General")
        extra = dict(it.get("extra") or {})
        qid = (extra.get("meta") or {}).get("qid")
        if qid and Item.objects.filter(category="questions", meta__qid=qid).exists():
            continue
        oi = Item.objects.filter(subtopic=sub, category="questions").count() \
            if it["category"] == "questions" else 0
        Item.objects.create(subtopic=sub, category=it["category"],
                            custom_category=it.get("custom_category", ""),
                            content=it["content"], options=it.get("options", []),
                            order_index=oi, source_format=fmt, source_file=src, **extra)
        n += 1
    return n

def _row(topic, sub, cat, content):
    custom = ""
    if cat == "red_flags":
        cat, custom = "others", "red_flags"
    return dict(topic=topic, subtopic=sub or "General", category=cat,
                custom_category=custom, content=content, vector=None)


def _parse_labelled(text, d):
    """Labelled text: 'Symptoms:' on its own line or 'Label: text'. Also 'Topic:' / 'Sub-topic:' lines.
    Lines with no label go into the chosen category."""
    topic, sub, cat = d["topic"], d["subtopic"], d["category"] or "information"
    out = []
    for raw in text.splitlines():
        line = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s+", "", raw.strip())
        if not line:
            continue
        bare = line.rstrip(":：").strip().lower()
        if bare in UP_LABELS:                              # label alone on its line
            cat = UP_LABELS[bare]
            continue
        m = re.match(r"^([A-Za-z_ \-]+?)\s*[:：]\s*(.*)$", line)
        if m:
            key, rest = m.group(1).strip().lower().replace("-", " "), m.group(2).strip()
            if key == "topic":
                topic = rest; continue
            if key in ("sub topic", "subtopic"):
                sub = rest; continue
            if key in UP_LABELS:
                cat = UP_LABELS[key]
                if rest:
                    out.append(_row(topic, sub, cat, rest))
                continue
        out.append(_row(topic, sub, cat, line))
    return out


def _parse_text(text, d):
    """Paste box / .txt: JSON, tab table, or labelled + plain lines."""
    s = text.strip()
    if s and s[0] in "[{":
        try:
            return parse(io.BytesIO(s.encode("utf-8")), "json", d)
        except ValueError:
            pass
    rows = s.splitlines()
    if rows and "\t" in rows[0]:
        heads = [h.strip().lower().replace(" ", "_") for h in rows[0].split("\t")]
        if all(h in UP_LABELS.values() for h in heads):
            return _parse_table("\n".join(["\t".join(heads)] + rows[1:]), d)
    return _parse_labelled(text, d)


def _parse_file(f, d):
    ext = f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ""
    fmt = FILE_FMT.get(ext)
    if not fmt:
        raise ValueError("unsupported file type")
    if fmt == "text":
        base = f.name.rsplit(".", 1)[0]
        return "manual", _parse_text(f.read().decode("utf-8-sig", "replace"), dict(d, topic=d["topic"] or base))
    items = parse(f, fmt, d)
    if fmt in ("pdf", "docx") and items:                 # whole text came back as one entry → split by labels
        t = items[0]
        items = _parse_labelled(t["content"], dict(d, topic=t["topic"], subtopic=t["subtopic"]))
    return fmt, items


def _tree():
    """Data for the 'Your data' browser panel on the Add page."""
    out = {}
    for i in _draft_items():
        subs = out.setdefault(i.subtopic.topic.name, {})
        s = subs.setdefault(i.subtopic.name, {
            "name": i.subtopic.name,
            "sec": {"symptoms": [], "questions": [], "red_flags": [], "information": [], "sources": [], "others": {}}})
        sec = s["sec"]
        if i.category == "others":
            if i.custom_category == "red_flags":
                sec["red_flags"].append(i.content)
            else:
                sec["others"].setdefault(i.custom_category or "other", []).append(i.content)
        elif i.category == "questions":
            sec["questions"].extend(question_lines(i.content, i.options))
        else:
            sec[i.category].append(i.content)
    return [{"name": t, "subs": list(subs.values())} for t, subs in out.items()]


def upload(request):
    if request.method == "POST":
        d = {k: request.POST.get(k, "").strip() for k in ("topic", "subtopic", "category", "custom_category")}
        d["category"] = d["category"] or "information"
        batches, errors = [], []                          # batches: (items, source_format, source_file)
        try:
            if request.POST.get("content", "").strip():
                batches.append((_parse_text(request.POST["content"], d), "manual", ""))
            for key, cat in (("sec_symptoms", "symptoms"), ("sec_questions", "questions"),
                             ("sec_red_flags", "red_flags"), ("sec_information", "information"),
                             ("sec_sources", "sources")):
                lines = [l.strip() for l in request.POST.get(key, "").splitlines() if l.strip()]
                if lines:
                    batches.append(([_row(d["topic"], d["subtopic"], cat, l) for l in lines], "manual", ""))
        except Exception as e:
            errors.append(str(e))
        for f in request.FILES.getlist("file"):
            try:
                fmt, items = _parse_file(f, d)
                batches.append((items, fmt, f.name))
            except Exception as e:
                errors.append(f"{f.name}: {e}")

        created = 0
        for items, fmt, src in batches:
            try:
                if any(not str(i.get("topic") or "").strip() for i in items):
                    raise ValueError("Topic is required (fill in Topic, or add a 'Topic:' line in your text).")
                with transaction.atomic():
                    created += _save_items(items, fmt, src)
            except Exception as e:
                errors.append(f"{src or 'text'}: {e}")
        if created:
            messages.success(request, f"{created} item(s) added to draft.")
        if errors:
            messages.error(request, "Upload failed: " + " | ".join(errors))
        if not created and not errors:
            messages.error(request, "Nothing to add — type something, fill a box, or choose a file.")
        nxt = request.POST.get("next", "")
        return redirect(nxt if nxt.startswith("/") else "upload")

    return render(request, "ingest/upload.html", {
        "categories":  CATEGORIES,
        "formats":     FORMATS,
        "accept":      ".docx,.xlsx,.csv,.json,.pdf,.txt,.md",
        "topics":      Topic.objects.all(),
        "subtopics":   Subtopic.objects.select_related("topic"),
        "tree":        _tree(),
        "documents":   Document.objects.all()[:50],
        "uploads":     _upload_list(),
    })


def _upload_list():
    """Upload pannina files (source_file) + ovvonnula evlo items / review aagiduchu - Undo-ku."""
    return list(Item.objects.exclude(source_file="").values("source_file").annotate(
        n=Count("id"),
        q=Count("id", filter=Q(category="questions")),
        reviewed=Count("id", filter=Q(category="questions") & ~Q(review_status="pending")),
        last=Max("created_at")).order_by("-last"))


@require_POST
def undo_upload(request):
    """Undo upload: andha file-la irundhu vandha ella items-um remove, appuram empty aana module / topic-um remove.
    (Published Releases frozen snapshot - adhu maaraadhu.)"""
    name = request.POST.get("file", "")
    items = Item.objects.filter(source_file=name) if name else Item.objects.none()
    nxt = request.POST.get("next", "")
    back = nxt if nxt.startswith("/") else "upload"
    if not items.exists():
        messages.error(request, f"No items found for '{name}' (it may have already been undone).")
        return redirect(back)
    with transaction.atomic():
        sub_ids = set(items.values_list("subtopic_id", flat=True))
        topic_ids = set(Subtopic.objects.filter(pk__in=sub_ids).values_list("topic_id", flat=True))
        n = items.count()
        items.delete()
        Subtopic.objects.filter(pk__in=sub_ids, items__isnull=True).delete()
        Topic.objects.filter(pk__in=topic_ids, subtopics__isnull=True).delete()
        doc = Document.objects.filter(original_name=name).order_by("-uploaded_at").first()
        if doc:                                           # original file copy-um remove
            doc.file.delete(save=False)
            doc.delete()
    messages.success(request, f"↩ Undo complete: '{name}' - {n} item(s) removed.")
    return redirect(back)


MAX_DOC_MB = 25


@require_POST
def upload_document(request):
    d = {"topic": request.POST.get("topic", "").strip(), "subtopic": request.POST.get("subtopic", "").strip(),
         "category": "information", "custom_category": ""}
    extract = request.POST.get("extract") == "on"
    files = request.FILES.getlist("document")
    if not files:
        messages.error(request, "No document selected. Please choose a file.")
        return redirect("upload")
    saved, added, errors = 0, 0, []
    for f in files:
        ext = f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ""
        if ext not in FILE_FMT:
            errors.append(f"{f.name}: unsupported file type"); continue
        if f.size > MAX_DOC_MB * 1024 * 1024:
            errors.append(f"{f.name}: file is larger than {MAX_DOC_MB} MB"); continue
        created = 0
        if extract:
            try:
                fmt, items = _parse_file(f, d)
                if any(not str(i.get("topic") or "").strip() for i in items):
                    raise ValueError("Topic is required (fill in Topic, or add a 'Topic:' line in the document)")
                with transaction.atomic():
                    created += _save_items(items, fmt, f.name)
            except Exception as e:
                errors.append(f"{f.name}: could not extract data ({e}). Document saved only.")
            f.seek(0)
        Document.objects.create(file=f, original_name=f.name, size=f.size, items_added=created,
                                uploaded_by=request.user.get_username())
        saved += 1
        added += created
    if saved:
        messages.success(request, f"{saved} document(s) saved" + (f", {added} item(s) added to draft." if extract else "."))
    if errors:
        messages.error(request, " | ".join(errors))
    return redirect("upload")


def document_download(request, doc_id):
    doc = get_object_or_404(Document, pk=doc_id)
    try:
        return FileResponse(doc.file.open("rb"), as_attachment=True, filename=doc.original_name)
    except FileNotFoundError:
        raise Http404("File not found on disk")


@require_POST
def document_delete(request, doc_id):
    doc = get_object_or_404(Document, pk=doc_id)
    doc.file.delete(save=False)
    doc.delete()
    messages.success(request, "Document deleted (draft items are kept).")
    return redirect("upload")


def _parse_table(raw, d):
    """Grid input: first line = headers (category names), subsequent lines = data rows."""
    rows = [r for r in raw.splitlines() if r.strip()]
    if not rows:
        return []
    sep = "\t" if "\t" in rows[0] else ","
    headers = [h.strip().lower() for h in rows[0].split(sep)]
    out = []
    for row in rows[1:]:
        cells = [c.strip() for c in row.split(sep)]
        for h, c in zip(headers, cells):
            if c:
                cat = h if h in {v for v, _ in CATEGORIES} else "others"
                out.append(dict(d, subtopic=d["subtopic"] or "General", category=cat,
                                custom_category="" if cat != "others" else h,
                                content=c, vector=None))
    return out


def _parse_wordstyle(raw, d):
    """Paragraph input: auto-detect category from prefixes like 'Symptoms:', 'Q:', etc."""
    CAT_MAP = {"symptom": "symptoms", "question": "questions", "q": "questions",
               "source": "sources", "ref": "sources", "info": "information",
               "information": "information", "red": "others", "flag": "others"}
    current_cat = d.get("category") or "information"
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([a-zA-Z _]+)\s*[:：]\s*(.+)$", line)
        if m:
            prefix, content = m.group(1).strip().lower(), m.group(2).strip()
            current_cat = CAT_MAP.get(prefix, "information")
            if content:
                out.append(dict(d, subtopic=d["subtopic"] or "General", category=current_cat,
                                custom_category="red_flags" if current_cat == "others" else "",
                                content=content, vector=None))
        else:
            out.append(dict(d, subtopic=d["subtopic"] or "General", category=current_cat,
                            custom_category="", content=line, vector=None))
    return out

# ---------------------------------------------------------------------------
# 2. Dataset overview
# ---------------------------------------------------------------------------

def dataset(request):
    qs = _draft_items()
    q_str = request.GET.get("q", "")
    t_id  = request.GET.get("topic", "")
    c_id  = request.GET.get("category", "")
    if q_str:
        qs = qs.filter(Q(content__icontains=q_str)
                       | Q(subtopic__name__icontains=q_str)
                       | Q(subtopic__topic__name__icontains=q_str))
    if t_id:
        qs = qs.filter(subtopic__topic_id=t_id)
    if c_id:
        qs = qs.filter(category=c_id)
    full = {i.pk: (i.serial, i.uid) for i in assign_ids(list(_draft_items()))}   # ids from FULL list
    tree = {}
    for i in qs:
        i.serial, i.uid = full[i.pk]
        tree.setdefault(i.subtopic.topic, {}).setdefault(i.subtopic, {}).setdefault(i.label, []).append(i)
    return render(request, "ingest/dataset.html", {
        "tree": tree, "total": qs.count(),
        "categories": CATEGORIES,
        "topics": Topic.objects.all(),
        "g": request.GET,
        "unpublished": _unpublished_count(),
        "latest_release": Release.latest(),
    })

# ---------------------------------------------------------------------------
# 2b. Module picker: choose Topic -> Sub-topic, see all its questions
# ---------------------------------------------------------------------------

def _q_json(q):
    """One question -> dict for the Review / Download pages."""
    m = q.meta or {}
    return {"id": q.id, "uid": getattr(q, "uid", ""), "qid": m.get("qid", ""),
            "section": m.get("section", ""), "note": m.get("note", ""),
            "followup": m.get("followup", ""), "rdoc": m.get("rdoc", ""),
            "text": q.content, "options": [o["label"] for o in q.options or []],
            "followups": list(_followups(q.options)),
            "rtype": q.response_type, "status": q.review_status, "reason": q.review_reason,
            "orig": q.review_original}

def _followups(options, depth=1):
    """Flatten nested follow-up questions into display rows."""
    for o in options or []:
        fu = o.get("followup")
        if fu:
            yield {"depth": depth, "when": o["label"], "question": fu["question"],
                   "options": [x["label"] for x in fu.get("options", [])]}
            yield from _followups(fu.get("options"), depth + 1)


def modules(request):
    """PAGE 2 - Review. Topic > Module (sub-topic) > questions -> approve / disapprove / edit -> Save module."""
    fsel = request.GET.get("file", "")
    files = list(Item.objects.filter(category="questions").exclude(source_file="")
                 .values_list("source_file", flat=True).distinct().order_by("source_file"))
    qs = Item.objects.filter(category="questions").select_related("subtopic__topic") \
        .order_by("subtopic__topic__name", "subtopic_id", "order_index", "id")      # document order
    full = {i.pk: i.uid for i in assign_ids(list(_draft_items()))}
    if fsel:
        qs = qs.filter(source_file=fsel)
    tree = {}
    for q in qs:
        q.uid = full.get(q.pk, "")
        key = (q.subtopic_id, q.subtopic.name, q.subtopic.review_saved)
        tree.setdefault(q.subtopic.topic.name, {}).setdefault(key, []).append(_q_json(q))
    data = [{"topic": t, "subs": [{"id": sid, "name": sn, "saved": sv, "questions": qq}
                                   for (sid, sn, sv), qq in subs.items()]}
            for t, subs in tree.items()]
    return render(request, "ingest/modules.html", {
        "data": data, "files": files, "fsel": fsel, "rtypes": RESPONSE_TYPES,
    })


@require_POST
def save_module(request, sub_id):
    """POST JSON {"action": "save" | "reopen"}. Save: ella question-um approved illa disapproved aaganum."""
    from django.utils import timezone
    sub = get_object_or_404(Subtopic, pk=sub_id)
    try:
        act = json.loads(request.body or "{}").get("action")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)
    if act == "reopen":
        sub.review_saved, sub.saved_at = False, None
    elif act == "save":
        qs = sub.items.filter(category="questions")
        left = qs.exclude(review_status__in=("approved", "disapproved")).count()
        if left:
            return JsonResponse({"ok": False, "error": f"{left} question(s) are still pending or edited. Please approve or disapprove them."}, status=400)
        if not qs.filter(review_status="approved").exists():
            return JsonResponse({"ok": False, "error": "There are no approved questions."}, status=400)
        sub.review_saved, sub.saved_at = True, timezone.now()
    else:
        return JsonResponse({"ok": False, "error": "Unknown action."}, status=400)
    sub.save()
    return JsonResponse({"ok": True, "saved": sub.review_saved})


@require_POST
def review_item(request, item_id):
    """POST JSON: {"action": "approve"|"disapprove"|"edit", "reason", "question", "options":[..], "rtype"}
    approve    : -> approved
    disapprove : reason venum -> disapproved
    edit       : edited question/options/response type save -> edited (user marupadiyum approve pannanum)"""
    from django.utils import timezone
    item = get_object_or_404(Item, pk=item_id, category="questions")
    if item.subtopic.review_saved:
        return JsonResponse({"ok": False, "error": "This module is already saved. Reopen it before making changes."}, status=400)
    try:
        p = json.loads(request.body or "{}")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)
    act, reason = p.get("action"), (p.get("reason") or "").strip()

    if act == "approve":
        item.review_status, item.review_reason = "approved", ""
    elif act == "disapprove":
        if not reason:
            return JsonResponse({"ok": False, "error": "A reason is required to disapprove."}, status=400)
        item.review_status, item.review_reason = "disapproved", reason
    elif act == "edit":
        text = " ".join(str(p.get("question") or "").split())
        labels = [l for l in (" ".join(str(o).split()) for o in p.get("options") or []) if l]
        rtype = p.get("rtype") or item.response_type
        if not text:
            return JsonResponse({"ok": False, "error": "Question cannot be empty."}, status=400)
        if rtype not in dict(RESPONSE_TYPES):
            return JsonResponse({"ok": False, "error": "Invalid response type."}, status=400)
        if rtype in ("single_choice", "multi_choice") and len(labels) < 2:
            return JsonResponse({"ok": False, "error": "Choice types need at least 2 options."}, status=400)
        if rtype == "yes_no" and not labels:
            labels = ["Yes", "No"]
        if rtype in ("text", "number"):
            labels = []
        if item.review_original is None:            # doctor original-ah oru thadava mattum save
            item.review_original = {"content": item.content, "response_type": item.response_type,
                                    "options": [o["label"] for o in item.options or []]}
        old_fu = {o["label"]: o["followup"] for o in item.options or [] if o.get("followup")}
        item.content, item.response_type = text, rtype
        item.options = [dict({"label": l}, **({"followup": old_fu[l]} if l in old_fu else {})) for l in labels]
        if "followup" in p:
            item.meta = dict(item.meta or {}, followup=str(p.get("followup") or "").strip())
        item.review_status, item.review_reason = "edited", reason or item.review_reason
    else:
        return JsonResponse({"ok": False, "error": "Unknown action."}, status=400)

    item.reviewed_at = timezone.now()
    item.save()
    return JsonResponse({"ok": True, "q": _q_json(item)})
# ---------------------------------------------------------------------------
# 4. Review & Publish
# ---------------------------------------------------------------------------

def publish(request):
    items   = list(_draft_items())
    latest  = Release.latest()
    version = Release.next_version()

    # --- review checks ---
    warnings, errors = [], []
    sub_data = {}
    for i in items:
        sub_data.setdefault(i.subtopic, {"symptoms": [], "questions": [], "red_flags": [], "others": []})
        if i.category == "others" and "red" in (i.custom_category or "").lower():
            sub_data[i.subtopic]["red_flags"].append(i)
        elif i.category in sub_data[i.subtopic]:
            sub_data[i.subtopic][i.category].append(i)

    for sub, d in sub_data.items():
        if not d["symptoms"]:
            warnings.append(f"⚠️ {sub}: No symptoms defined.")
        if not d["questions"]:
            warnings.append(f"⚠️ {sub}: No questions defined.")
        if not d["red_flags"]:
            warnings.append(f"🔴 {sub}: No red flags (safety risk). Add Others → 'red_flags'.")
        if not Item.objects.filter(subtopic=sub, category="information").exists():
            warnings.append(f"🟡 {sub}: No information text.")

    # duplicate check
    seen_content = {}
    for i in items:
        key = (i.subtopic_id, i.category, i.content.strip().lower())
        if key in seen_content:
            warnings.append(f"🔁 Duplicate: '{i.content[:60]}' in {i.subtopic.name}")
        seen_content[key] = True

    unpublished = _unpublished_count()

    if request.method == "POST":
        note = request.POST.get("note", "").strip()
        force = request.POST.get("force") == "1"
        red_flag_subs = [s for s, d in sub_data.items() if not d["red_flags"]]
        if red_flag_subs and not force:
            return render(request, "ingest/publish.html", {
                "warnings": warnings, "errors": errors,
                "version": version, "latest": latest,
                "total": len(items), "unpublished": unpublished,
                "confirm_red": True,
                "red_flag_subs": [s.name for s in red_flag_subs],
                "note": note,
            })
        # snapshot
        snapshot = nested(items)
        rel = Release.objects.create(
            version=version, note=note,
            data=snapshot, item_count=len(items),
            created_by="doctor",
        )
        messages.success(request, f"✅ Published as v{rel.version} — {len(items)} items.")
        return redirect("download")

    return render(request, "ingest/publish.html", {
        "warnings": warnings, "errors": errors,
        "version": version, "latest": latest,
        "total": len(items), "unpublished": unpublished,
        "sub_data": sub_data,
    })

# ---------------------------------------------------------------------------
# 5. Discard / Rollback
# ---------------------------------------------------------------------------

@require_POST
def discard(request):
    """Restore draft Items from last Release snapshot."""
    last = Release.latest()
    if not last:
        messages.error(request, "No published release to restore from.")
        return redirect("dataset")
    # wipe current draft
    Item.objects.all().delete()
    Subtopic.objects.all().delete()
    Topic.objects.all().delete()
    # re-create from snapshot
    _load_snapshot(last.data)
    messages.success(request, f"Draft reset to v{last.version}.")
    return redirect("dataset")


@require_POST
def rollback(request):
    """Make an older Release the new live release (creates new release copying old data)."""
    rel_id = request.POST.get("release_id")
    old    = get_object_or_404(Release, pk=rel_id)
    version = Release.next_version()
    note = f"Rollback to v{old.version} — {old.note or 'no note'}"
    Release.objects.create(version=version, note=note,
                           data=old.data, item_count=old.item_count,
                           created_by="doctor")
    messages.success(request, f"Rolled back to v{old.version}. New live version: v{version}.")
    return redirect("download")


def _load_snapshot(data):
    """Re-create Items from a release snapshot dict."""
    for t_data in data.get("topics", []):
        topic = Topic.objects.create(name=t_data["name"])
        for s_data in t_data.get("subtopics", []):
            sub = Subtopic.objects.create(topic=topic, name=s_data["name"],
                                          keywords=s_data.get("keywords", ""))
            for cat in ("symptoms", "questions", "sources", "information", "red_flags"):
                ents = s_data.get("entries", {}).get(cat, [])
                for idx, content in enumerate(s_data.get(cat, [])):
                    custom = "red_flags" if cat == "red_flags" else ""
                    opts = ents[idx].get("options", []) if cat == "questions" and idx < len(ents) else []
                    Item.objects.create(subtopic=sub,
                                        category="others" if cat == "red_flags" else cat,
                                        custom_category=custom, content=content, options=opts,
                                        order_index=idx, source_format="manual")
            for custom_cat, vals in s_data.get("others", {}).items():
                for idx, content in enumerate(vals):
                    Item.objects.create(subtopic=sub, category="others",
                                        custom_category=custom_cat, content=content,
                                        order_index=idx, source_format="manual")

# ---------------------------------------------------------------------------
# 6. Download
# ---------------------------------------------------------------------------

APPROVED_ONLY = ("json", "flat_json", "vector")     # knowledge-base files: approved questions only

DL_FORMATS = [("json", "JSON (nested)"), ("flat_json", "JSON (flat)"), ("vector", "Vector JSON"),
              ("csv", "CSV"), ("xlsx", "Excel"), ("docx", "Word"), ("pdf", "PDF")]


def download(request):
    """PAGE 3 - saved modules only. Topic-oda single file (e.g. cardio.json) ella modules-um saved aana unlock aagum.
    ?part=1 -> saved modules mattum. Approved questions mattum export aagum."""
    from django.http import HttpResponse
    from django.utils.text import slugify
    import zipfile

    fmt, key, part = request.GET.get("fmt"), request.GET.get("topic", ""), request.GET.get("part") == "1"
    sub = request.GET.get("sub", "")          # single module download (sub-topic id)
    items = list(_draft_items())

    if fmt:
        pool = [i for i in items if i.subtopic.topic.name == key]
        if sub:
            pool = [i for i in pool if str(i.subtopic_id) == sub]
        if not pool:
            raise Http404("Topic / module not found")
        if sub and not pool[0].subtopic.review_saved:
            messages.error(request, "This module is not saved yet. Save it on the Review page.")
            from urllib.parse import quote
            return redirect(f"{request.path}?show={quote(key)}")
        if not part and not sub and not all(i.subtopic.review_saved for i in pool):
            messages.error(request, "Save all modules before downloading.")
            return redirect("download")
        # decided = approved + disapproved questions (+ all other items) of SAVED modules.
        # Review formats (csv/xlsx/docx/pdf) carry the doctor's decision + reason; JSON formats stay approved-only.
        decided = [i for i in pool if i.subtopic.review_saved
                   and (i.category != "questions" or i.review_status in ("approved", "disapproved"))]
        approved = [i for i in decided if i.category != "questions" or i.review_status == "approved"]
        key_fn = lambda i: (i.subtopic_id, i.category, i.order_index, i.id)           # document order
        decided.sort(key=key_fn); approved.sort(key=key_fn)
        keep = decided
        if not keep:
            messages.error(request, "No saved modules. Save a module on the Review page.")
            return redirect("download")
        label = slugify(f"{key} {pool[0].subtopic.name}" if sub else key, allow_unicode=True) or "topic"

        def one(f):
            r = export(list(approved if f in APPROVED_ONLY else decided), f)
            ext = r["Content-Disposition"].split('filename="')[1].rstrip('"').rsplit(".", 1)[-1]
            suffix = {"flat_json": "_flat", "vector": "_vector"}.get(f, "")
            r["Content-Disposition"] = f'attachment; filename="{label}{suffix}.{ext}"'
            return r

        if fmt == "zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for f, _ in DL_FORMATS:
                    try:
                        r = one(f)
                        z.writestr(r["Content-Disposition"].split('filename="')[1].rstrip('"'), r.content)
                    except Exception:
                        continue
            resp = HttpResponse(buf.getvalue(), content_type="application/zip")
            resp["Content-Disposition"] = f'attachment; filename="{label}.zip"'
            return resp
        return one(fmt)

    # ---- page ----
    assign_ids(items)
    topics, final = {}, {}
    for i in items:
        s = topics.setdefault(i.subtopic.topic.name, {}).setdefault(
            i.subtopic_id, {"id": i.subtopic_id, "name": i.subtopic.name, "saved": i.subtopic.review_saved, "q": 0, "ok": 0, "no": 0})
        if i.category != "questions":
            continue
        s["q"] += 1
        if i.review_status == "approved":
            s["ok"] += 1
        elif i.review_status == "disapproved":
            s["no"] += 1
        if i.subtopic.review_saved and i.review_status in ("approved", "disapproved"):
            final.setdefault(i.subtopic.topic.name, {}).setdefault(
                (i.subtopic_id, i.subtopic.name), []).append(_q_json(i))
    rows = []
    for tname, subs in topics.items():
        mods = [m for _, m in sorted(subs.items(), key=lambda kv: kv[0])]
        done = sum(m["saved"] for m in mods)
        rows.append({"name": tname, "file": slugify(tname, allow_unicode=True) or "topic", "mods": mods,
                     "done": done, "total": len(mods), "pending": len(mods) - done,
                     "q": sum(m["q"] for m in mods), "ok": sum(m["ok"] for m in mods),
                     "all": done == len(mods)})
    # ---- filter: main module (topic) + status ----
    fshow, fstat = request.GET.get("show", ""), request.GET.get("status", "")
    # Main module = question irukkura topic mattum (e.g. Cardio). Question illaadha topic-ellam (0 questions) default-ah maraichidum
    show_empty = request.GET.get("empty") == "1"
    empty_rows = [r for r in rows if not sum(m["q"] for m in r["mods"])]
    if not show_empty:
        rows = [r for r in rows if sum(m["q"] for m in r["mods"])]
    topic_opts = [{"name": r["name"], "done": r["done"], "total": r["total"]} for r in rows]   # dropdown (filter-ku munnadi)
    if fshow:
        rows = [r for r in rows if r["name"] == fshow]
    if fstat == "ready":
        rows = [r for r in rows if r["all"]]
    elif fstat == "pending":
        rows = [r for r in rows if not r["all"]]
    shown = {r["name"] for r in rows}
    return render(request, "ingest/download.html", {
        "rows": rows, "formats": DL_FORMATS,
        "topic_opts": topic_opts, "n_empty": len(empty_rows), "show_empty": show_empty, "fshow": fshow, "fstat": fstat, "total_topics": len(topic_opts),
        "final": [{"topic": t, "subs": [{"name": sn, "questions": qq}
                                         for (sid, sn), qq in sorted(subs.items(), key=lambda kv: kv[0][0])]}
                  for t, subs in final.items() if t in shown],
    })
# ---------------------------------------------------------------------------
# 8. Flow / Test chat
# ---------------------------------------------------------------------------

def flow(request):
    st = request.session.get("flow") or {"sub": None, "asked": 0, "answers": [], "history": []}
    if request.method == "POST":
        if request.POST.get("reset"):
            request.session.pop("flow", None)
            request.session.pop("trace", None)
            return redirect("flow")
        msg = request.POST.get("msg", "").strip()
        if msg:
            if not st["sub"] and request.POST.get("sub"):
                st["sub"] = int(request.POST["sub"])
            reply, trace = step(st, msg, st["history"])
            st["history"] += [{"role": "user", "text": msg}, {"role": "assistant", "text": reply}]
            request.session["flow"] = st
            request.session["trace"] = trace
        return redirect("flow")
    sub, sref = None, st.get("sub")
    if isinstance(sref, int) or (isinstance(sref, str) and sref.isdigit()):
        sub = Subtopic.objects.select_related("topic").filter(id=int(sref)).first()
    elif isinstance(sref, (list, tuple)) and len(sref) == 2:          # [topic name, sub-topic name]
        sub = Subtopic.objects.select_related("topic").filter(topic__name=sref[0], name=sref[1]).first()
    kb  = knowledge(sub) if sub else None
    return render(request, "ingest/flow.html", {
        "st":        st,
        "sub":       sub,
        "kb":        kb,
        "trace":     request.session.get("trace") or {},
        "subtopics": Subtopic.objects.select_related("topic"),
        "llm":       bool(os.environ.get("GROQ_API_KEY")),
        "unpublished": _unpublished_count(),
        "latest_release": Release.latest(),
    })

# ---------------------------------------------------------------------------
# 9. APIs
# ---------------------------------------------------------------------------

def api_release_latest(request):
    """GET /api/release/latest/ → latest published frozen snapshot."""
    if not _auth(request):
        return JsonResponse({"error": "unauthorized"}, status=401)
    rel = Release.latest()
    if not rel:
        return JsonResponse({"error": "no_release", "message": "No release has been published yet."}, status=404)
    data = dict(rel.data)
    data["_meta"] = {
        "version": rel.version, "note": rel.note,
        "item_count": rel.item_count,
        "published_at": rel.created_at.isoformat(),
    }
    return JsonResponse(data, json_dumps_params={"ensure_ascii": False})


def api_release_list(request):
    """GET /api/release/ → list of all releases (no data payload, just metadata)."""
    if not _auth(request):
        return JsonResponse({"error": "unauthorized"}, status=401)
    rels = [{"version": r.version, "note": r.note,
             "item_count": r.item_count, "published_at": r.created_at.isoformat()}
            for r in Release.objects.order_by("-version")]
    return JsonResponse({"releases": rels})


def api_dataset(request):
    """GET /api/dataset/ → live draft (not released). Internal use only."""
    if not _auth(request):
        return JsonResponse({"error": "unauthorized"}, status=401)
    qs = _draft_items()
    if request.GET.get("topic"):
        qs = qs.filter(subtopic__topic_id=request.GET["topic"])
    return JsonResponse(nested(list(qs)), json_dumps_params={"ensure_ascii": False})


def api_lookup(request):
    """GET /api/lookup/?q=breast pain → released sub-topics matching query."""
    if not _auth(request):
        return JsonResponse({"error": "unauthorized"}, status=401)
    rel = Release.latest()
    if not rel:
        return JsonResponse({"error": "no_release"}, status=404)
    q = request.GET.get("q", "").lower()
    matched = {
        "topics": [
            {"name": t["name"], "slug": t["slug"],
             "subtopics": [s for s in t["subtopics"]
                           if q in s["name"].lower() or q in t["name"].lower()]}
            for t in rel.data.get("topics", [])
        ]
    }
    matched["topics"] = [t for t in matched["topics"] if t["subtopics"]]
    return JsonResponse(matched, json_dumps_params={"ensure_ascii": False})