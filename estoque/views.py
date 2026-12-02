
# suprimentos/views/recebimento.py
import uuid
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render

from suprimentos.models import PedidoCompra
from suprimentos.services import receber_pc


@permission_required("suprimentos.pode_receber_pedido_compra", raise_exception=True)
def receber_pc_view(request, pk):
    pc = get_object_or_404(PedidoCompra.objects.for_user(request.user), pk=pk)  # ajuste ao seu FilialManager
    if request.method == "POST":
        linhas = [
            {"item_id": item.pk,
             "quantidade": request.POST.get(f"qtd_{item.pk}") or "0",
             "lote": request.POST.get(f"lote_{item.pk}", "").strip(),
             "validade": request.POST.get(f"validade_{item.pk}") or None}
            for item in pc.itens.all()
        ]
        try:
            receber_pc(pc_id=pc.pk, linhas=linhas, usuario=request.user,
                       ref=request.POST["ref"], nota_fiscal=request.POST.get("nota_fiscal", ""),
                       data_nf=request.POST.get("data_nf") or None)
            messages.success(request, "Recebimento registrado e estoque atualizado.")
            return redirect(pc.get_absolute_url())
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
    return render(request,
                    "suprimentos/recebimento_pc.html",
                    {"pc": pc, "ref": uuid.uuid4()})