
import re
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

PRIMARIA = "00B8D4"
NUM_FMT = {"moeda": 'R$ #,##0.00', "qtd": '#,##0.00',
           "data": "dd/mm/yyyy", "datahora": "dd/mm/yyyy hh:mm"}
LINHA_CAB = 5


def _val(v):
    if callable(v):
        v = v()
    if isinstance(v, datetime):
        if timezone.is_aware(v):
            v = timezone.localtime(v)
        return v.replace(tzinfo=None)          # openpyxl não aceita tz-aware
    if v is None or isinstance(v, (str, int, float, Decimal, date)):
        return v
    return str(v)


def gerar_xlsx(rel, linhas, filtros, usuario, nome_arquivo, filial=""):
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\[\]:*?/\\]", "", rel.titulo)[:31]
    wb.properties.creator = usuario.get_full_name() or usuario.get_username()

    cab = [c for c, _ in rel.colunas]
    fmts = rel.fmts
    ncol = len(cab)
    ult = get_column_letter(ncol)
    fino = Side(style="thin", color="E2E8F0")

    # Título e metadados
    ws.merge_cells(f"A1:{ult}1")
    ws["A1"] = rel.titulo
    ws["A1"].font = Font(size=14, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor=PRIMARIA)
    ws["A1"].alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    emitido = timezone.localtime().strftime("%d/%m/%Y %H:%M")
    meta = [f"{filial} | Emitido por {usuario.get_full_name() or usuario.get_username()} em {emitido}",
            "Filtros: " + (" | ".join(f"{k}: {v}" for k, v in filtros.items()) or "nenhum")]
    for i, txt in enumerate(meta, start=2):
        ws.merge_cells(f"A{i}:{ult}{i}")
        ws[f"A{i}"] = txt
        ws[f"A{i}"].font = Font(size=9, italic=True, color="64748B")

    # Cabeçalho
    for c, titulo in enumerate(cab, 1):
        cel = ws.cell(LINHA_CAB, c, titulo)
        cel.font = Font(bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor=PRIMARIA)
        cel.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[LINHA_CAB].height = 22

    # Dados
    larguras = [len(t) for t in cab]
    for r, linha in enumerate(linhas, LINHA_CAB + 1):
        for c, v in enumerate(linha, 1):
            cel = ws.cell(r, c, _val(v))
            f = fmts[c - 1]
            if f in NUM_FMT:
                cel.number_format = NUM_FMT[f]
            cel.border = Border(bottom=fino)
            larguras[c - 1] = max(larguras[c - 1], len(str(cel.value or "")))

    ult_dado = LINHA_CAB + len(linhas)

    # Tabela nativa (filtro + listras) — só se houver linhas
    if linhas:
        tab = Table(displayName=f"Tab_{re.sub(r'\\W', '', nome_arquivo)}"[:250],
                    ref=f"A{LINHA_CAB}:{ult}{ult_dado}")
        tab.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
        ws.add_table(tab)

    # Totais (SUBTOTAL 109 respeita filtros)
    if rel.totais and linhas:
        rt = ult_dado + 1
        ws.cell(rt, 1, "TOTAL").font = Font(bold=True)
        for i in rel.totais:
            col = get_column_letter(i + 1)
            cel = ws.cell(rt, i + 1, f"=SUBTOTAL(109,{col}{LINHA_CAB + 1}:{col}{ult_dado})")
            cel.number_format = NUM_FMT.get(fmts[i], "#,##0.00")
        for c in range(1, ncol + 1):
            cel = ws.cell(rt, c)
            cel.font = Font(bold=True)
            cel.fill = PatternFill("solid", fgColor="F1F5F9")
            cel.border = Border(top=Side(style="medium", color=PRIMARIA))

    # Larguras, congelamento e impressão
    for c, w in enumerate(larguras, 1):
        ws.column_dimensions[get_column_letter(c)].width = min(max(w + 2, 10), 50)
    ws.freeze_panes = f"A{LINHA_CAB + 1}"
    ws.print_title_rows = f"{LINHA_CAB}:{LINHA_CAB}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.oddFooter.right.text = "Página &P de &N"

    buf = BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{nome_arquivo}.xlsx"'
    return resp
