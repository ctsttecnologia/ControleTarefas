from django.urls import path
from . import views as v

app_name = "estoque"

urlpatterns = [
    path("relatorios/<slug:slug>/", v.relatorio, name="relatorio"),
    path("relatorios/<slug:slug>/<str:formato>/", v.exportar, name="exportar"),
]
