"""Drop this file in your symptom checker project.
Load the released knowledge base from the DataHub API or a downloaded JSON file.

The symptom checker always reads from the LATEST PUBLISHED RELEASE — never from the doctor's draft.

Usage:
    # From the live release API (recommended — always up-to-date):
    kb = KnowledgeBase.from_api("http://127.0.0.1:8000", api_key="your-key")

    # From a downloaded file (offline / fixed version):
    kb = KnowledgeBase.from_file("release_v3.json")

    # Get a specific sub-topic:
    sub = kb.get("breast-pain")        # by slug
    print(sub["symptoms"])
    print(sub["questions"])            # already in doctor's ordered sequence
    print(sub["red_flags"])            # always check these BEFORE sending to LLM

    # Search by free text:
    for s in kb.search("I have breast pain"):
        print(s["topic"], ">", s["name"])
"""
import json
import re
from urllib.request import Request, urlopen


class KnowledgeBase:
    def __init__(self, data):
        self.meta = data.get("_meta", {})
        self.version = self.meta.get("version", "unknown")
        self.published_at = self.meta.get("published_at", "")
        self.subs = {}                # slug → sub-topic dict (with topic name injected)
        for t in data.get("topics", []):
            for s in t["subtopics"]:
                self.subs[s["slug"]] = {**s, "topic": t["name"]}

    # ------------------------------------------------------------------
    # Constructors
    # ------------------------------------------------------------------

    @classmethod
    def from_file(cls, path="release_v1.json"):
        """Load from a downloaded release JSON file."""
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    @classmethod
    def from_api(cls, base="http://127.0.0.1:8000", api_key=None):
        """Load the latest published release directly from the DataHub API."""
        url = f"{base}/api/release/latest/"
        headers = {}
        if api_key:
            headers["X-API-Key"] = api_key
        req = Request(url, headers=headers)
        data = json.load(urlopen(req, timeout=10))
        if "error" in data:
            raise RuntimeError(f"DataHub API error: {data['error']} — {data.get('message','')}")
        return cls(data)

    @classmethod
    def from_api_version(cls, version, base="http://127.0.0.1:8000", api_key=None):
        """Load the release list and pick a specific version."""
        headers = {"X-API-Key": api_key} if api_key else {}
        req = Request(f"{base}/api/release/", headers=headers)
        releases = json.load(urlopen(req, timeout=10)).get("releases", [])
        match = next((r for r in releases if r["version"] == version), None)
        if not match:
            raise ValueError(f"Version {version} not found. Available: {[r['version'] for r in releases]}")
        # Download that version's JSON file from download page
        req2 = Request(f"{base}/download/?fmt=json&release_id={match.get('id', '')}", headers=headers)
        return cls(json.load(urlopen(req2, timeout=10)))

    # ------------------------------------------------------------------
    # Lookup helpers
    # ------------------------------------------------------------------

    def get(self, slug):
        """Get a sub-topic dict by slug. Returns None if not found.
        Dict keys: name, slug, topic, symptoms, questions, sources,
                   information, red_flags, others, keywords
        """
        return self.subs.get(slug)

    def all_slugs(self):
        return list(self.subs.keys())

    def search(self, text):
        """Return list of sub-topics whose name/topic/keywords appear in text."""
        t = text.lower()
        matched = []
        for s in self.subs.values():
            if s["name"].lower() in t or s["topic"].lower() in t:
                matched.append(s)
                continue
            for kw in re.split(r"[,\s]+", s.get("keywords", "")):
                if kw and kw.lower() in t:
                    matched.append(s)
                    break
        return matched

    # ------------------------------------------------------------------
    # Safety helper (use this BEFORE sending anything to LLM)
    # ------------------------------------------------------------------

    def check_red_flags(self, slug, patient_text):
        """Return list of triggered red-flag strings for a sub-topic.
        Call this BEFORE the LLM — if any red flags fire, skip LLM and
        immediately tell the patient to see a doctor.
        """
        sub = self.get(slug)
        if not sub:
            return []
        text_words = {w for w in re.findall(r"\w+", patient_text.lower()) if len(w) > 3}
        skip = {w for w in re.findall(r"\w+", (sub["name"] + " " + sub["topic"]).lower()) if len(w) > 3}
        return [r for r in sub.get("red_flags", [])
                if ({w for w in re.findall(r"\w+", r.lower()) if len(w) > 3} - skip) & text_words]

    # ------------------------------------------------------------------
    # Version info
    # ------------------------------------------------------------------

    def __repr__(self):
        return f"<KnowledgeBase v{self.version} — {len(self.subs)} sub-topics>"


# ------------------------------------------------------------------
# Quick test
# ------------------------------------------------------------------
if __name__ == "__main__":
    kb = KnowledgeBase.from_file("release_v1.json")
    print(repr(kb))
    for s in kb.search("I have breast pain since 2 days"):
        print(f"\n{s['topic']} > {s['name']}")
        print("  symptoms:  ", s["symptoms"])
        print("  questions: ", s["questions"])
        print("  red_flags: ", s["red_flags"])
        # Always check red flags before LLM
        triggered = kb.check_red_flags(s["slug"], "I have breast pain since 2 days with a lump")
        if triggered:
            print("  ⚠️ RED FLAGS TRIGGERED:", triggered)
