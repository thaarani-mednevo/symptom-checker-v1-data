from django.urls import path
from . import views

urlpatterns = [
    # --- doctor workflow ---
    path("",                    views.upload,              name="upload"),
    path("dataset/",            views.dataset,             name="dataset"),
    path("editor/<int:sub_id>/",views.editor,              name="editor"),
    path("publish/",            views.publish,             name="publish"),
    path("download/",           views.download,            name="download"),
    path("flow/",               views.flow,                name="flow"),
    path("add-questions/",      views.add_questions,       name="add_questions"),

    # --- delete actions ---
    path("delete/item/",        views.delete_item,         name="delete_item"),
    path("delete/subtopic/",    views.delete_subtopic,     name="delete_subtopic"),
    path("delete/topic/",       views.delete_topic,        name="delete_topic"),

    # --- draft discard / rollback ---
    path("discard/",            views.discard,             name="discard"),
    path("rollback/",           views.rollback,            name="rollback"),

    # --- APIs ---
    path("api/release/latest/", views.api_release_latest,  name="api_release_latest"),
    path("api/release/",        views.api_release_list,    name="api_release_list"),
    path("api/dataset/",        views.api_dataset,         name="api_dataset"),
    path("api/lookup/",         views.api_lookup,          name="api_lookup"),
]
