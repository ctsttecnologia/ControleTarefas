from django.urls import path, reverse_lazy
from django.views.generic import RedirectView
from . import views

app_name = "estoque"

urlpatterns = [
    path(
        "relatorios/",
        RedirectView.as_view(url=reverse_lazy("estoque:relatorio", kwargs={"slug": "saldo"})),
        name="relatorios",
    ),
    path("relatorios/<slug:slug>/", views.relatorio, name="relatorio"),
    # mantenha a rota de exportar como já estava, ex.:
    path("relatorios/<slug:slug>/exportar/<str:formato>/", views.exportar, name="exportar"),
]