from django.urls import path

from geodata import views

urlpatterns = [
    path("blocks/", views.blocks, name="geodata-blocks"),
    path(
        "blocks/<str:block_id>/v<int:version>/<str:source>/",
        views.block_file,
        name="geodata-block-file",
    ),
]
