from django.contrib import admin
from .models import Topic, Subtopic, Item, Release

class SubtopicInline(admin.TabularInline):
    model = Subtopic
    extra = 0

@admin.register(Topic)
class TopicAdmin(admin.ModelAdmin):
    inlines = [SubtopicInline]

class ItemInline(admin.TabularInline):
    model = Item
    extra = 0
    fields = ("category", "custom_category", "content", "order_index")

@admin.register(Subtopic)
class SubtopicAdmin(admin.ModelAdmin):
    inlines = [ItemInline]
    list_filter = ["topic"]
    search_fields = ["name"]

@admin.register(Release)
class ReleaseAdmin(admin.ModelAdmin):
    list_display = ("version", "note", "item_count", "created_at", "created_by")
    readonly_fields = ("version", "data", "item_count", "created_at", "created_by")
