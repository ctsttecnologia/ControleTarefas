
from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from .models import (PedidoCompra, )

from django.core.exceptions import ValidationError
import uuid
from datetime import date
from importlib import import_module
from estoque.services import recebimento as servico_recebimento
from django.http import HttpResponseBadRequest
from django.views.decorators.http import require_http_methods
from suprimentos.models import PedidoCompra



def _data(valor, campo):
    if not valor:
        return None
    try:
        return date.fromisoformat(valor)  # <input type="date"> envia AAAA-MM-DD
    except ValueError:
        raise ValidationError(f"Data inválida em {campo}: {valor}.")


def _decimal(valor, campo):
    try:
        return Decimal((valor or "0").strip().replace(".", "").replace(",", ".")
                       if "," in (valor or "") else (valor or "0").strip())
    except InvalidOperation:
        raise ValidationError(f"Quantidade inválida em {campo}: {valor}.")

    
@login_required
@permission_required("suprimentos.pode_receber_pedido_compra", raise_exception=True)
@require_http_methods(["GET", "POST"])
def receber_pc_view(request, pk):
    status_recebiveis = servico_recebimento.STATUS_RECEBIVEIS
    status_recebiveis = (
        servico_recebimento.STATUS_RECEBIVEIS if servico_recebimento else ()
    )
    pc = get_object_or_404(
        PedidoCompra.objects.for_user(request.user)  # ajuste ao seu FilialManager
        .select_related("fornecedor", "filial", "solicitacao__contrato"),
        pk=pk,
    )
    itens = [i for i in pc.itens.select_related("material").order_by("pk") if i.saldo > 0]
    recebivel = pc.status in status_recebiveis
    ref = request.POST.get("ref") or str(uuid.uuid4())

    if request.method == "POST":
        if not request.POST.get("ref"):
            return HttpResponseBadRequest("Formulário inválido (ref ausente).")
        if not recebivel:
            if servico_recebimento is None:
                messages.error(request, "Serviço de recebimento indisponível.")
                return redirect(pc.get_absolute_url())
            messages.error(request, f"PC {pc.numero} não pode ser recebido ({pc.get_status_display()}).")
            return redirect(pc.get_absolute_url())
        try:
            linhas = [
                {"item_id": item.pk,
                 "quantidade": _decimal(request.POST.get(f"qtd_{item.pk}"), item.material),
                 "lote": request.POST.get(f"lote_{item.pk}", "").strip()[:100],
                 "validade": _data(request.POST.get(f"validade_{item.pk}"), item.material)}
                for item in itens
            ]
            if not any(l["quantidade"] > 0 for l in linhas):
                raise ValidationError("Informe a quantidade recebida de pelo menos um item.")

            servico_recebimento.receber_pc(
                pc_id=pc.pk, linhas=linhas, usuario=request.user, ref=ref,
                nota_fiscal=request.POST.get("nota_fiscal", "").strip(),
                data_nf=_data(request.POST.get("data_nf"), "data da NF"),
            )
            messages.success(request, f"Recebimento do PC {pc.numero} registrado e estoque atualizado.")
            return redirect(pc.get_absolute_url())
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))

    return render(request, "suprimentos/pc_receber.html", {
        "pc": pc,
        "itens": itens,
        "recebivel": recebivel,
        "ref": ref,
        "post": request.POST if request.method == "POST" else {},
    })