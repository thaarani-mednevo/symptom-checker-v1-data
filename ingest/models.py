from django.db import models

CATEGORIES = [("symptoms", "Symptoms"), ("questions", "Questions"), ("sources", "Sources"),
              ("information", "Information"), ("others", "Others (custom)")]
FORMATS = [("manual", "Manual text"), ("table", "Table (grid)"), ("wordstyle", "Word-style paragraph"),
           ("json", "JSON"), ("vector", "Vector JSON"), ("csv", "CSV"),
           ("pdf", "PDF"), ("docx", "Word (.docx)"), ("xlsx", "Excel (.xlsx)")]
RESPONSE_TYPES = [("single_choice", "Single choice"), ("multi_choice", "Multiple choice"),
                  ("yes_no", "Yes / No"), ("text", "Free text"), ("number", "Number")]
REVIEW_STATUS = [("pending", "Pending"), ("approved", "Approved"),
                 ("disapproved", "Disapproved"), ("edited", "Edited - re-approve")]


class Topic(models.Model):                       # e.g. "Breast"
    name = models.CharField(max_length=120, unique=True)
    class Meta: ordering = ["name"]
    def __str__(self): return self.name


class Subtopic(models.Model):                    # e.g. "Breast pain"
    topic    = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="subtopics")
    name     = models.CharField(max_length=120)
    keywords = models.TextField(blank=True, help_text="Extra detect keywords, comma-separated")
    review_saved = models.BooleanField(default=False)          # doctor "Save module" pannitaara
    saved_at     = models.DateTimeField(null=True, blank=True)
    class Meta:
        ordering = ["name"]
        unique_together = [("topic", "name")]
    def __str__(self): return f"{self.topic} > {self.name}"


class Item(models.Model):                        # one symptom / question / source / info line
    subtopic        = models.ForeignKey(Subtopic, on_delete=models.CASCADE, related_name="items")
    category        = models.CharField(max_length=30, choices=CATEGORIES, default="information")
    custom_category = models.CharField(max_length=80, blank=True)
    content         = models.TextField()
    order_index     = models.PositiveIntegerField(default=0)   # question ordering
    options         = models.JSONField(default=list, blank=True)  # question answer options (+follow-ups)
    vector          = models.JSONField(null=True, blank=True)
    source_format   = models.CharField(max_length=10, choices=FORMATS, default="manual")
    source_file     = models.CharField(max_length=255, blank=True)
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    # --- doctor review (Page 2): questions mattum ---
    response_type   = models.CharField(max_length=20, choices=RESPONSE_TYPES, blank=True)
    review_status   = models.CharField(max_length=12, choices=REVIEW_STATUS, default="pending")
    review_reason   = models.TextField(blank=True)
    review_original = models.JSONField(null=True, blank=True)   # edit-ku munnadi irundha original
    reviewed_at     = models.DateTimeField(null=True, blank=True)
    meta            = models.JSONField(default=dict, blank=True)   # qid, section, note, followup, rdoc

    class Meta:
        ordering = ["subtopic__topic__name", "subtopic__name", "category", "order_index", "id"]

    def save(self, *args, **kw):
        if self.category == "questions" and not self.response_type:
            self.response_type = "single_choice" if self.options else "text"
        super().save(*args, **kw)

    @property
    def label(self):
        return self.custom_category if self.category == "others" and self.custom_category else self.get_category_display()


class Release(models.Model):
    """Frozen, published snapshot. Symptom checker reads from latest Release only."""
    version    = models.PositiveIntegerField(unique=True)
    note       = models.CharField(max_length=255, blank=True)
    data       = models.JSONField()          # nested export snapshot
    item_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.CharField(max_length=120, default="doctor")

    class Meta: ordering = ["-version"]

    def __str__(self): return f"v{self.version} ({self.created_at:%Y-%m-%d})"

    @classmethod
    def latest(cls):
        return cls.objects.order_by("-version").first()

    @classmethod
    def next_version(cls):
        last = cls.objects.order_by("-version").first()
        return (last.version + 1) if last else 1


class Document(models.Model):
    """Original document uploaded by the doctor (kept as-is, private)."""
    file          = models.FileField(upload_to="documents/%Y/%m/")
    original_name = models.CharField(max_length=255)
    size          = models.PositiveIntegerField(default=0)
    items_added   = models.PositiveIntegerField(default=0)   # draft items extracted from it
    uploaded_by   = models.CharField(max_length=150, blank=True)
    uploaded_at   = models.DateTimeField(auto_now_add=True)

    class Meta: ordering = ["-uploaded_at"]

    def __str__(self): return self.original_name