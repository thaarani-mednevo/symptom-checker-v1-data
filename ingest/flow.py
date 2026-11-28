"""Symptom-checker flow.
- Reads from the latest PUBLISHED Release snapshot (frozen JSON).
- Falls back to live draft Items only if no release exists yet.
- Red flags are ALWAYS rule-checked — never left to the LLM.
- If GROQ_API_KEY is set, Groq phrases the conversation using ONLY the doctor's data.
"""
import json, os, re
from urllib.request import Request, urlopen

from .exporters import sl, _opt_ids

SYSTEM_PROMPT = """You are a careful symptom-checker assistant.
Use ONLY the doctor-prepared knowledge below — do not add, invent, or omit anything.
Rules:
  • Ask ONE short question per turn, taken in order from QUESTIONS; skip already-asked ones.
  • A question may have "options" (show them as choices). If the chosen option has a "followup",
    ask that follow-up question next, then continue with the remaining QUESTIONS in order.
  • Reply in the patient's language (Tamil, English, etc.).
  • After all questions are answered: summarise matching SYMPTOMS, give INFORMATION, cite SOURCES.
  • Never diagnose; always advise consulting a doctor.
  • The current data version is {version}.

KNOWLEDGE (sub-topic: {name}):
{kb}"""

# ---------------------------------------------------------------------------
# Knowledge extraction helpers
# ---------------------------------------------------------------------------

def _words(t):
    return {w for w in re.findall(r"\w+", (t or "").lower()) if len(w) > 3}


def _kb_from_subtopic_obj(sub):
    """Build knowledge dict from live Item objects (draft fallback)."""
    k = {"symptoms": [], "questions": [], "sources": [],
         "information": [], "red_flags": [], "others": {}, "q_entries": []}
    for i in sub.items.order_by("order_index", "id"):
        if i.category == "questions":
            qid = f"{sl(sub.topic.name)}.{sl(sub.name)}.Q{len(k['q_entries']) + 1}"
            k["q_entries"].append({"id": qid, "text": i.content,
                                   "options": _opt_ids(i.options, qid)})
        if i.category == "others":
            key = (i.custom_category or "other").lower()
            if "red" in key:
                k["red_flags"].append(i.content)
            else:
                k["others"].setdefault(i.custom_category or "other", []).append(i.content)
        else:
            k[i.category].append(i.content)
    return k


def _kb_from_snapshot(sub_data):
    """Build knowledge dict from a release snapshot sub-topic dict."""
    qs = sub_data.get("questions", [])
    ents = sub_data.get("entries", {}).get("questions") \
        or [{"id": "", "text": q, "options": []} for q in qs]      # old releases = no options
    return {
        "q_entries":   ents,
        "symptoms":    sub_data.get("symptoms", []),
        "questions":   qs,
        "sources":     sub_data.get("sources", []),
        "information": sub_data.get("information", []),
        "red_flags":   sub_data.get("red_flags", []),
        "others":      sub_data.get("others", {}),
    }


# Public function used by views.py flow template context
def knowledge(sub):
    """Return kb dict for a Subtopic object (used by test-flow view)."""
    return _kb_from_subtopic_obj(sub) if sub else {}


# ---------------------------------------------------------------------------
# Release-aware data loading
# ---------------------------------------------------------------------------

def _get_release_data():
    """Returns (snapshot_dict_or_None, version_str).
    snapshot is the full nested dict from Release.data, or None if no release."""
    from .models import Release
    rel = Release.latest()
    if rel:
        return rel.data, f"v{rel.version}"
    return None, "draft"


def _detect_from_snapshot(text, snapshot):
    """Find best matching sub-topic from release snapshot."""
    low, tw = text.lower(), _words(text)
    best, best_score = None, 0
    for t in snapshot.get("topics", []):
        for s in t.get("subtopics", []):
            sc = (10 if s["name"].lower() in low else 0)
            sc += (3 if t["name"].lower() in low else 0)
            sc += 2 * len(tw & _words(s["name"]))
            # keyword boost
            for kw in re.split(r"[,\s]+", s.get("keywords", "")):
                if kw and kw.lower() in low:
                    sc += 5
            sc += len(tw & _words(" ".join(s.get("symptoms", []))))
            if sc > best_score:
                best, best_score = {"topic": t["name"], "sub": s}, sc
    return best


def _detect_from_db(text):
    """Fallback: find best matching Subtopic from live Items."""
    from .models import Subtopic
    low, tw = text.lower(), _words(text)
    best, best_score = None, 0
    for s in Subtopic.objects.select_related("topic").prefetch_related("items"):
        sc = (10 if s.name.lower() in low else 0)
        sc += (3 if s.topic.name.lower() in low else 0)
        sc += 2 * len(tw & _words(s.name))
        # keyword boost
        for kw in re.split(r"[,\s]+", s.keywords or ""):
            if kw and kw.lower() in low:
                sc += 5
        sc += len(tw & _words(" ".join(i.content for i in s.items.all() if i.category == "symptoms")))
        if sc > best_score:
            best, best_score = s, sc
    return best


# ---------------------------------------------------------------------------
# LLM call (Groq)
# ---------------------------------------------------------------------------

def _llm(sub_name, kb, history, msg, version):
    msgs = [{"role": "system", "content": SYSTEM_PROMPT.format(
                name=sub_name, kb=json.dumps(kb, ensure_ascii=False), version=version)}]
    msgs += [{"role": h["role"], "content": h["text"]} for h in history]
    msgs += [{"role": "user", "content": msg}]
    body = json.dumps({
        "model":       os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "temperature": 0.2,
        "messages":    msgs,
    }).encode()
    req = Request(
        "https://api.groq.com/openai/v1/chat/completions", body,
        {"Authorization": "Bearer " + os.environ["GROQ_API_KEY"],
         "Content-Type": "application/json", "User-Agent": "datahub/1.0"})
    return json.load(urlopen(req, timeout=30))["choices"][0]["message"]["content"]


# ---------------------------------------------------------------------------
# Question options / follow-ups
# ---------------------------------------------------------------------------

def _match_option(msg, options):
    low = msg.strip().lower()
    for o in options:
        if o["label"].lower() == low:
            return o
    for o in sorted(options, key=lambda x: -len(x["label"])):     # patient typed a sentence
        if o["label"].lower() in low:
            return o
    return None


def _next_question(state, kb):
    """Follow-up queue first, then next main question in doctor's order."""
    if state.get("queue"):
        return state["queue"].pop(0)
    ents = kb["q_entries"]
    if state["asked"] < len(ents):
        e = ents[state["asked"]]
        state["asked"] += 1
        return {"id": e.get("id", ""), "question": e["text"], "options": e.get("options", [])}
    return None


# ---------------------------------------------------------------------------
# Main step function
# ---------------------------------------------------------------------------

def step(state, msg, history):
    """
    state keys: sub (slug|id|None), asked (int), answers ([str]), source ("release"|"draft")
    Returns: (reply_str, trace_dict)
    """
    state.setdefault("answers", [])
    state.setdefault("asked", 0)
    state.setdefault("source", "release")
    state["answers"].append(msg)

    snapshot, version = _get_release_data()

    # --- detect sub-topic ---
    if not state.get("sub"):
        if snapshot:
            match = _detect_from_snapshot(msg, snapshot)
            if match:
                state["sub"]    = match["sub"]["slug"]
                state["source"] = "release"
                sub_data        = match["sub"]
                topic_name      = match["topic"]
            else:
                names = ", ".join(
                    s["name"] for t in snapshot.get("topics", [])
                    for s in t.get("subtopics", []))[:200]
                return (f"Entha problem pathi sollunga? Available: {names}",
                        {"mode": "rule", "matched": [], "red": [], "version": version})
        else:
            # no release → use live draft
            s = _detect_from_db(msg)
            if not s:
                from .models import Subtopic
                names = ", ".join(Subtopic.objects.values_list("name", flat=True)[:12])
                return (f"Entha problem pathi sollunga? (available: {names})",
                        {"mode": "rule", "matched": [], "red": [], "version": "draft"})
            state["sub"]    = s.id
            state["source"] = "draft"

    # --- load kb ---
    if state["source"] == "release" and snapshot:
        # find sub in snapshot by slug
        slug = state["sub"]
        sub_data, topic_name = None, ""
        for t in snapshot.get("topics", []):
            for s in t.get("subtopics", []):
                if s["slug"] == slug:
                    sub_data, topic_name = s, t["name"]
                    break
        if not sub_data:
            state["sub"] = None
            return step(state, msg, history)   # re-detect
        kb       = _kb_from_snapshot(sub_data)
        sub_name = sub_data["name"]
    else:
        # draft fallback
        from .models import Subtopic
        sub      = Subtopic.objects.select_related("topic").get(id=state["sub"])
        kb       = _kb_from_subtopic_obj(sub)
        sub_name = sub.name
        topic_name = sub.topic.name

    all_text = " ".join(state["answers"])
    skip     = _words(sub_name) | _words(topic_name)

    # --- RED FLAG check (always rule-based, never LLM) ---
    red = [r for r in kb["red_flags"] if (_words(r) - skip) & _words(msg)]
    matched = [x for x in kb["symptoms"] if (_words(x) - skip) & _words(all_text)]
    trace = {
        "mode":    "rule",
        "matched": matched,
        "red":     red,
        "asked":   state["asked"],
        "version": version,
        "source":  state["source"],
    }

    if red:
        return ("⚠️ Idhu urgent aa irukkalam. Udane doctor / emergency care ah contact pannunga.\n"
                "Red flag: " + "; ".join(red), trace)

    # --- LLM mode ---
    if os.environ.get("GROQ_API_KEY"):
        try:
            reply = _llm(sub_name, kb, history, msg, version)
            trace["mode"] = f"LLM-Groq ({version})"
            return reply, trace
        except Exception as e:
            trace["llm_error"] = str(e)

    # --- Rule mode: handle answer to the previous option-question ---
    cur = state.get("current")
    if cur:
        state.setdefault("answered", {})[cur.get("id") or cur["question"]] = msg
        if cur.get("options"):
            opt = _match_option(msg, cur["options"])
            if not opt:                                   # not a valid choice → ask again
                trace["options"], trace["qid"] = [o["label"] for o in cur["options"]], cur.get("id", "")
                return "Please choose one of the options.\n" + cur["question"], trace
            if opt.get("followup"):
                state.setdefault("queue", []).insert(0, opt["followup"])
        state["current"] = None

    # --- Rule mode: ask next question ---
    q = _next_question(state, kb)
    if q:
        state["current"] = q
        trace["asked"] = state["asked"]
        trace["qid"] = q.get("id", "")
        trace["options"] = [o["label"] for o in q.get("options", [])]
        return q["question"], trace

    # --- Summary ---
    out = ["Nandri. Summary:"]
    out.append("Matching symptoms: " + (", ".join(matched) or "none matched"))
    out += ["ℹ️ " + i for i in kb["information"]]
    if kb["sources"]:
        out.append("Sources: " + "; ".join(kb["sources"]))
    out.append(f"\n(Data {version}. This is not a diagnosis — please consult a doctor.)")
    return "\n".join(out), trace