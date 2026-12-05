from django.urls import path
from . import views

urlpatterns = [
    # --- 3 pages ---
    path("",                      views.upload,        name="upload"),
    path("modules/",              views.modules,       name="modules"),
    path("download/",             views.download,      name="download"),

    # --- review action (Page 2 JS calls this) ---
    path("review/<int:item_id>/", views.review_item,   name="review_item"),
    path("upload/undo/",          views.undo_upload,   name="undo_upload"),
    path("save-module/<int:sub_id>/", views.save_module, name="save_module"),

    # --- Page 1 documents ---
    path("documents/upload/",                views.upload_document,   name="upload_document"),
    path("documents/<int:doc_id>/download/", views.document_download, name="document_download"),
    path("documents/<int:doc_id>/delete/",   views.document_delete,   name="document_delete"),

    # --- APIs (page illa, venumna keep) ---
    path("api/release/latest/", views.api_release_latest,  name="api_release_latest"),
    path("api/release/",        views.api_release_list,    name="api_release_list"),
    path("api/dataset/",        views.api_dataset,         name="api_dataset"),
    path("api/lookup/",         views.api_lookup,          name="api_lookup"),
]