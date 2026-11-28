import io, json, os, re
from django.contrib import messages
from django.db import transaction
from django.urls import reverse
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import Item, Topic, Subtopic, Release, CATEGORIES, FORMATS
from .parsers import parse, fold_questions, question_lines
from .exporters import nested, export, release_export, assign_ids
from .flow import step, knowledge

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
            "name": i.subtopic.name, "edit": reverse("editor", args=[i.subtopic_id]),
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
                    raise ValueError("Topic venum (fill Topic, or put a 'Topic:' line in your text).")
                with transaction.atomic():
                    for it in fold_questions(items):
                        sub = _sub(it["topic"], it.get("subtopic") or "General")
                        oi = Item.objects.filter(subtopic=sub, category="questions").count() \
                            if it["category"] == "questions" else 0
                        Item.objects.create(subtopic=sub, category=it["category"],
                                            custom_category=it.get("custom_category", ""),
                                            content=it["content"], options=it.get("options", []),
                                            order_index=oi, source_format=fmt, source_file=src)
                        created += 1
            except Exception as e:
                errors.append(f"{src or 'text'}: {e}")
        if created:
            messages.success(request, f"{created} item(s) added aagiduchu (Draft).")
        if errors:
            messages.error(request, "Upload fail: " + " | ".join(errors))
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
        "unpublished": _unpublished_count(),
    })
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
# 3. Sub-topic editor
# ---------------------------------------------------------------------------

def editor(request, sub_id):
    sub = get_object_or_404(Subtopic.objects.select_related("topic"), pk=sub_id)
    # red_flags is stored as category="others", custom_category="red_flags"
    # We handle it as a dedicated 6th textarea box in the template
    CAT_KEYS = ["symptoms", "questions", "sources", "information", "others"]

    if request.method == "POST":
        act = request.POST.get("action", "save")

        if act == "rename_sub":
            new_name = request.POST.get("sub_name", "").strip()
            new_topic = request.POST.get("topic_name", "").strip()
            if new_name:
                sub.name = new_name
            if new_topic and new_topic != sub.topic.name:
                t = Topic.objects.filter(name__iexact=new_topic).first() \
                    or Topic.objects.create(name=new_topic)
                sub.topic = t
            sub.keywords = request.POST.get("keywords", "").strip()
            sub.save()
            messages.success(request, "Sub-topic updated.")
            return redirect("editor", sub_id=sub.id)

        if act == "delete_sub":
            topic = sub.topic
            sub.delete()
            # delete topic if empty
            if not topic.subtopics.exists():
                topic.delete()
            messages.success(request, "Sub-topic deleted.")
            return redirect("dataset")

        if act == "delete_topic":
            topic = sub.topic
            topic.subtopics.all().delete()
            topic.delete()
            messages.success(request, f"Topic '{topic.name}' and all sub-topics deleted.")
            return redirect("dataset")

        if act == "move_item":
            item_id = request.POST.get("item_id")
            new_sub_id = request.POST.get("new_sub_id")
            if item_id and new_sub_id:
                Item.objects.filter(pk=item_id, subtopic=sub).update(subtopic_id=new_sub_id)
            return redirect("editor", sub_id=sub.id)

        if act == "reorder":
            # AJAX: ids[]=1&ids[]=3&ids[]=2  (questions only)
            ids = request.POST.getlist("ids[]")
            for idx, iid in enumerate(ids):
                Item.objects.filter(pk=iid, subtopic=sub, category="questions").update(order_index=idx)
            return JsonResponse({"ok": True})

        if act == "delete_item":
            Item.objects.filter(pk=request.POST.get("item_id"), subtopic=sub).delete()
            messages.success(request, "Item deleted.")
            return redirect("editor", sub_id=sub.id)

        # default: save all boxes
        # Template sends: symptoms, questions, sources, information, red_flags, others
        # red_flags box → stored as category="others", custom_category="red_flags"
        # others box    → stored as category="others", custom_category="others"
        for cat in CAT_KEYS:
            lines = [l.strip() for l in request.POST.get(cat, "").splitlines() if l.strip()]
            rows = [{"category": cat, "content": l} for l in lines]
            if cat == "questions":
                rows = fold_questions(rows)
            Item.objects.filter(subtopic=sub, category=cat).delete()
            for idx, r in enumerate(rows):
                Item.objects.create(subtopic=sub, category=cat,
                                    custom_category="", content=r["content"],
                                    options=r.get("options", []),
                                    order_index=idx, source_format="manual")

        # red_flags box — stored separately so they don't collide with "others"
        Item.objects.filter(subtopic=sub, category="others", custom_category="red_flags").delete()
        rf_lines = [l.strip() for l in request.POST.get("red_flags", "").splitlines() if l.strip()]
        for idx, line in enumerate(rf_lines):
            Item.objects.create(subtopic=sub, category="others",
                                custom_category="red_flags", content=line,
                                order_index=idx, source_format="manual")

        messages.success(request, "Sub-topic saved to Draft.")
        return redirect("editor", sub_id=sub.id)

    # GET: build context
    items_by_cat = {c: [] for c in CAT_KEYS}
    items_by_cat["red_flags"] = []
    for i in sub.items.order_by("category", "order_index", "id"):
        if i.category == "others" and i.custom_category == "red_flags":
            items_by_cat["red_flags"].append(i)
        else:
            items_by_cat[i.category].append(i)

    # text for each textarea (one line per item, questions in doctor's order)
    text_by_cat = {}
    for cat in list(CAT_KEYS) + ["red_flags"]:
        text_by_cat[cat] = "\n".join(
            ln for it in items_by_cat[cat]
            for ln in (question_lines(it.content, it.options) if cat == "questions" else [it.content]))

    all_subtopics = Subtopic.objects.select_related("topic").exclude(pk=sub.id)
    return render(request, "ingest/editor.html", {
        "sub":            sub,
        "items_by_cat":   items_by_cat,
        "text_by_cat":    text_by_cat,
        "all_subtopics":  all_subtopics,
        "cat_labels":     dict(CATEGORIES),
        "unpublished":    _unpublished_count(),
        "latest_release": Release.latest(),
    })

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

def download(request):
    from django.http import Http404, HttpResponse
    from django.utils.text import slugify
    import zipfile

    latest = Release.latest()
    formats = [("json", "JSON (nested)"), ("flat_json", "JSON (flat)"), ("vector", "Vector JSON"),
               ("csv", "CSV"), ("xlsx", "Excel"), ("docx", "Word"), ("pdf", "PDF")]
    topics = latest.data.get("topics", []) if latest else []

    fmt, key = request.GET.get("fmt"), request.GET.get("topic", "__all__")
    if fmt and latest:
        rel, label = latest, "all-topics"
        if key != "__all__":
            sel = [t for t in topics if t["name"] == key]
            if not sel:
                raise Http404("Topic not found in the live release")
            rel.data = {"topics": sel}                  # in memory only, never saved
            label = slugify(key, allow_unicode=True) or "topic"

        def one(f):
            r = release_export(rel, f)
            ext = r["Content-Disposition"].split('filename="')[1].rstrip('"').rsplit(".", 1)[-1]
            r["Content-Disposition"] = f'attachment; filename="{label}_{f}_v{latest.version}.{ext}"'
            return r

        if fmt == "zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for f, _ in formats:
                    try:
                        r = one(f)
                        z.writestr(r["Content-Disposition"].split('filename="')[1].rstrip('"'), r.content)
                    except Exception:
                        continue                          # skip a format that fails, keep the rest
            resp = HttpResponse(buf.getvalue(), content_type="application/zip")
            resp["Content-Disposition"] = f'attachment; filename="{label}_v{latest.version}.zip"'
            return resp
        return one(fmt)

    rows = [{"name": "All topics", "key": "__all__",
             "subs": sum(len(t.get("subtopics", [])) for t in topics)}]
    rows += [{"name": t["name"], "key": t["name"], "subs": len(t.get("subtopics", []))} for t in topics]
    return render(request, "ingest/download.html", {
        "latest": latest, "rows": rows, "formats": formats,
        "unpublished": _unpublished_count(),
    })
# ---------------------------------------------------------------------------
# 7. Delete helpers (topic/subtopic via dataset page)
# ---------------------------------------------------------------------------

@require_POST
def delete_item(request):
    item = get_object_or_404(Item, pk=request.POST.get("item_id"))
    item.delete()
    messages.success(request, "Item deleted.")
    return redirect(request.POST.get("next", "dataset"))


@require_POST
def delete_subtopic(request):
    sub = get_object_or_404(Subtopic, pk=request.POST.get("sub_id"))
    name = str(sub)
    count = sub.items.count()
    topic = sub.topic
    sub.delete()
    if not topic.subtopics.exists():
        topic.delete()
    messages.success(request, f"'{name}' and {count} items deleted.")
    return redirect("dataset")


@require_POST
def delete_topic(request):
    topic = get_object_or_404(Topic, pk=request.POST.get("topic_id"))
    name  = topic.name
    count = Item.objects.filter(subtopic__topic=topic).count()
    Item.objects.filter(subtopic__topic=topic).delete()
    topic.subtopics.all().delete()
    topic.delete()
    messages.success(request, f"Topic '{name}' and {count} items deleted.")
    return redirect("dataset")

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
        return JsonResponse({"error": "no_release", "message": "Publish panna release onnume illa."}, status=404)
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

import json, re
from django.http import JsonResponse
from django.views.decorators.http import require_POST


@require_POST
def add_questions(request):
    """Save questions + options (+ follow-ups) from the builder. Stored as normal question lines:
       'Question | opt1, opt2'   and   '> opt => Follow-up | x, y'"""
    from .models import Item, Topic, Subtopic
    try:
        p = json.loads(request.body or "{}")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)

    tname = (p.get("topic") or "").strip()
    sname = (p.get("subtopic") or "").strip() or "General"
    if not tname:
        return JsonResponse({"ok": False, "error": "Topic venum."}, status=400)

    clean = lambda s: str(s or "").replace("|", "/").replace("\n", " ").strip()
    opts  = lambda a: [x for x in (re.sub(r"[,;]", " ", clean(o)).strip() for o in (a or [])) if x]

    lines = []
    for r in p.get("questions", []):
        q = clean(r.get("q"))
        if not q:
            continue
        o = opts(r.get("opts"))
        lines.append(q + (" | " + ", ".join(o) if o else ""))
        for f in r.get("fu", []):
            fo, fq = clean(f.get("opt")), clean(f.get("q"))
            if fo and fq:
                fopts = opts(f.get("opts"))
                lines.append("> " + fo + " => " + fq + (" | " + ", ".join(fopts) if fopts else ""))
    if not lines:
        return JsonResponse({"ok": False, "error": "Question type pannunga."}, status=400)

    t = Topic.objects.filter(name__iexact=tname).first() or Topic.objects.create(name=tname)
    sub = Subtopic.objects.filter(topic=t, name__iexact=sname).first() \
        or Subtopic.objects.create(topic=t, name=sname)
    start = Item.objects.filter(subtopic=sub, category="questions").count()
    rows = fold_questions([{"category": "questions", "content": l} for l in lines])
    for i, r in enumerate(rows):
        Item.objects.create(subtopic=sub, category="questions", custom_category="",
                            content=r["content"], options=r.get("options", []),
                            order_index=start + i)
    return JsonResponse({"ok": True, "saved": len(rows)})