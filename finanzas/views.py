from .models import ComprobanteServicio, DetalleComprobanteServicio
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponse, FileResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from .forms import EgresoForm, IngresoForm, PagoFacturaForm, PagoTrabajadorForm, PagoConsolidadoTrabajadorForm
from .models import Egreso, Factura, Ingreso, PagoFactura, ObligacionTrabajador, PagoTrabajador, LotePagoTrabajador, AnticipoTrabajador, AvisoFacturacion
from clientes.models import Cliente, Ciudad
from contratos.models import Contrato

from .cuentas_por_cobrar import MESES, generar_facturas_periodo, previsualizar_facturas_periodo, valores_promocion
from .integridad_financiera import esquema_historico_canonico

from .servicios_financieros import obtener_resumen_financiero
from .reconciliacion import reconciliar_cartera_nomina
from .sincronizacion import (
    materializar_nomina_fija_trabajador,
    sincronizar_modalidad_remuneracion_trabajador,
    sincronizar_cartera_vigente,
    sincronizar_contrato_activo,
)
from .alertas_financieras import generar_alertas_financieras
from .facturacion_externa import sincronizar_avisos_facturacion, filtrar_avisos_alertables

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, Image
from reportlab.platypus import HRFlowable
from backend.pdf_branding import draw_jvaqua_pdf_page


def _es_admin(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    grupos = {g.name.strip().lower() for g in user.groups.all()}
    return bool({"administradores", "administrador", "admins", "adimistradores"} & grupos)


def _denegado(request):
    return render(request, "dashboard/no_autorizado.html", status=403)


def _rango_mes(anio, mes):
    return date(anio, mes, 1), date(anio, mes, monthrange(anio, mes)[1])


def _desplazar_mes(anio, mes, desplazamiento):
    indice = (anio * 12 + (mes - 1)) + desplazamiento
    return indice // 12, indice % 12 + 1


def _meses_servicio_candidatos_para_pago(anio_pago, mes_pago, meses_atras=12):
    """Meses de inicio de servicio que podrían producir un pago en el mes elegido.

    La nómina se consulta y genera por fecha programada de pago. Como el pago puede
    ocurrir después del cierre del servicio o después del cobro del cliente, revisamos
    el mes seleccionado y meses anteriores.
    """
    for desplazamiento in range(-meses_atras, 1):
        yield _desplazar_mes(anio_pago, mes_pago, desplazamiento)


def _sum(qs, field):
    return qs.aggregate(valor=Sum(field))["valor"] or Decimal("0.00")


def _filtro_fecha_real_cobro(anio=None, mes=None):
    """Filtra por el mes/año en que la cuenta realmente entra a cobro.

    ``periodo_anio`` y ``periodo_mes`` describen el ciclo de servicio y no deben
    usarse como sustituto de la fecha comercial de cobro.
    """
    if anio and mes:
        return (
            Q(fecha_cobro_desde__year=anio, fecha_cobro_desde__month=mes)
            | Q(
                fecha_cobro_desde__isnull=True,
                fecha_vencimiento__year=anio,
                fecha_vencimiento__month=mes,
            )
        )
    if anio:
        return (
            Q(fecha_cobro_desde__year=anio)
            | Q(fecha_cobro_desde__isnull=True, fecha_vencimiento__year=anio)
        )
    if mes:
        return (
            Q(fecha_cobro_desde__month=mes)
            | Q(fecha_cobro_desde__isnull=True, fecha_vencimiento__month=mes)
        )
    return Q()


def _cobro_habilitado_hasta(fecha):
    return Q(fecha_cobro_desde__lte=fecha) | Q(
        fecha_cobro_desde__isnull=True, fecha_vencimiento__lte=fecha
    )


def _cobro_despues_de(fecha):
    return Q(fecha_cobro_desde__gt=fecha) | Q(
        fecha_cobro_desde__isnull=True, fecha_vencimiento__gt=fecha
    )


def _mes_anterior(anio, mes):
    return (anio - 1, 12) if mes == 1 else (anio, mes - 1)


def _variacion(actual, anterior):
    if anterior == 0:
        return Decimal("100.00") if actual > 0 else Decimal("0.00")
    return ((actual - anterior) / abs(anterior)) * Decimal("100.00")


@login_required
def panel_financiero(request):
    if not _es_admin(request.user):
        return _denegado(request)

    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio", hoy.year))
        mes = int(request.GET.get("mes", hoy.month))
        if mes < 1 or mes > 12:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month

    ciudad = (request.GET.get("ciudad") or "").strip()

    # La carga del panel es de solo lectura. La sincronización financiera y las
    # alertas se ejecutan al cambiar contratos/pagos o por tareas programadas;
    # hacerlas aquí provocaba cientos de consultas/escrituras por cada visita.
    resumen = obtener_resumen_financiero(anio, mes, ciudad=ciudad)
    inicio, fin = resumen["inicio"], resumen["fin"]

    ingresos = Ingreso.objects.select_related("cliente", "contrato").filter(fecha__range=(inicio, fin))
    egresos = Egreso.objects.filter(fecha__range=(inicio, fin))
    ingresos_validos = ingresos.exclude(estado=Ingreso.ESTADO_ANULADO)
    egresos_validos = egresos.exclude(estado=Egreso.ESTADO_ANULADO)
    if ciudad:
        ingresos = ingresos.filter(Q(cliente__ciudad__iexact=ciudad) | Q(ciudad__iexact=ciudad)).distinct()
        egresos = egresos.filter(ciudad_proyecto__iexact=ciudad)
        ingresos_validos = ingresos.exclude(estado=Ingreso.ESTADO_ANULADO)
        egresos_validos = egresos.exclude(estado=Egreso.ESTADO_ANULADO)

    ant_anio, ant_mes = _mes_anterior(anio, mes)
    resumen_anterior = obtener_resumen_financiero(ant_anio, ant_mes, ciudad=ciudad)

    categorias = list(
        egresos_validos.filter(aprobado=True)
        .values("categoria")
        .annotate(total_categoria=Sum("monto_pagado"))
        .order_by("-total_categoria")[:6]
    )
    labels_categoria = dict(Egreso.CATEGORIA_CHOICES)
    for item in categorias:
        item["label"] = labels_categoria.get(item["categoria"], item["categoria"] or "Sin categoría")
        item["porcentaje"] = int((item["total_categoria"] / resumen["egresos_pagados"]) * 100) if resumen["egresos_pagados"] else 0

    ultimos = []
    for item in ingresos.order_by("-fecha", "-id")[:8]:
        ultimos.append({"tipo": "ingreso", "obj": item, "fecha": item.fecha})
    for item in egresos.order_by("-fecha", "-id")[:8]:
        ultimos.append({"tipo": "egreso", "obj": item, "fecha": item.fecha})
    ultimos = sorted(ultimos, key=lambda x: (x["fecha"], x["obj"].pk), reverse=True)[:10]

    prioridades = []
    for factura in resumen["cobros_vencidos"][:6]:
        prioridades.append({
            "nivel": "critica", "icono": "🔴", "titulo": "Cobro vencido",
            "detalle": f"${factura.saldo:.2f}", "cliente": factura.cliente, "contrato": factura.contrato,
            "url": reverse("finanzas_factura_detalle", args=[factura.pk]),
        })
    for factura in resumen["cobros_hoy"][:6]:
        prioridades.append({
            "nivel": "importante", "icono": "🟠", "titulo": "Cobrar hoy",
            "detalle": f"${factura.saldo:.2f}", "cliente": factura.cliente, "contrato": factura.contrato,
            "url": reverse("finanzas_factura_detalle", args=[factura.pk]),
        })
    for factura in resumen["facturas_por_emitir"][:4]:
        prioridades.append({
            "nivel": "aviso", "icono": "📄", "titulo": "Emitir o enviar factura",
            "detalle": factura.periodo_label, "cliente": factura.cliente, "contrato": factura.contrato,
            "url": reverse("finanzas_factura_detalle", args=[factura.pk]),
        })
    for obligacion in resumen["nomina_hoy"][:4]:
        prioridades.append({
            "nivel": "info", "icono": "🔵", "titulo": "Pagar nómina",
            "detalle": f"{obligacion.trabajador} · ${obligacion.saldo:.2f}",
            "url": f"{reverse('finanzas_nomina')}?anio={obligacion.periodo_anio}&mes={obligacion.periodo_mes}",
        })

    contexto = {
        "anio": anio,
        "mes": mes,
        "meses": MESES,
        "inicio": inicio,
        "fin": fin,
        "hoy": hoy,
        "ciudad": ciudad,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre").values_list("nombre", flat=True),
        **resumen,
        "variacion_ingresos": _variacion(resumen["ingresos_cobrados"], resumen_anterior["ingresos_cobrados"]),
        "variacion_egresos": _variacion(resumen["egresos_pagados"], resumen_anterior["egresos_pagados"]),
        "variacion_utilidad": _variacion(resumen["utilidad_real"], resumen_anterior["utilidad_real"]),
        "categorias": categorias,
        "ultimos": ultimos,
        "prioridades": prioridades[:12],
        "es_admin": True,
    }
    return render(request, "finanzas/panel.html", contexto)


@login_required
def archivo_financiero_view(request, tipo, pk):
    """Abre el comprobante original, restringido a administración."""
    if not _es_admin(request.user):
        return _denegado(request)
    modelos = {
        "ingreso": Ingreso, "egreso": Egreso, "pago-factura": PagoFactura,
        "pago-trabajador": PagoTrabajador, "lote-trabajador": LotePagoTrabajador,
    }
    modelo = modelos.get(tipo)
    if modelo is None:
        return HttpResponse("Tipo de archivo no válido.", status=404)
    obj = get_object_or_404(modelo, pk=pk)
    archivo = getattr(obj, "comprobante", None)
    if not archivo or not archivo.name:
        return HttpResponse("Este movimiento no tiene comprobante adjunto.", status=404)
    try:
        # Nunca redirigir a /media/ ni a una URL pública del almacenamiento:
        # la autorización debe permanecer asociada a cada descarga.
        contenido = archivo.open("rb")
    except (OSError, IOError, ValueError, FileNotFoundError):
        return HttpResponse("El comprobante no está disponible.", status=404)
    respuesta = FileResponse(contenido, as_attachment=False)
    respuesta["Cache-Control"] = "private, no-store, max-age=0"
    respuesta["X-Content-Type-Options"] = "nosniff"
    respuesta["Referrer-Policy"] = "no-referrer"
    return respuesta


@login_required
def movimientos(request):
    if not _es_admin(request.user):
        return _denegado(request)

    tipo = (request.GET.get("tipo") or "todos").strip().lower()
    estado = (request.GET.get("estado") or "").strip().lower()
    q = (request.GET.get("q") or "").strip()
    desde = parse_date(request.GET.get("desde") or "")
    hasta = parse_date(request.GET.get("hasta") or "")

    ingresos = Ingreso.objects.select_related("cliente", "contrato").all()
    egresos = Egreso.objects.all()

    if estado:
        ingresos = ingresos.filter(estado=estado)
        egresos = egresos.filter(estado=estado)
    if desde:
        ingresos = ingresos.filter(fecha__gte=desde)
        egresos = egresos.filter(fecha__gte=desde)
    if hasta:
        ingresos = ingresos.filter(fecha__lte=hasta)
        egresos = egresos.filter(fecha__lte=hasta)
    if q:
        ingresos = ingresos.filter(Q(concepto__icontains=q) | Q(cliente__nombre__icontains=q) | Q(ciudad__icontains=q))
        egresos = egresos.filter(Q(concepto__icontains=q) | Q(proveedor__icontains=q) | Q(ciudad_proyecto__icontains=q))

    items = []
    if tipo in {"todos", "ingresos"}:
        items.extend({"tipo": "ingreso", "obj": x, "fecha": x.fecha} for x in ingresos)
    if tipo in {"todos", "egresos"}:
        items.extend({"tipo": "egreso", "obj": x, "fecha": x.fecha} for x in egresos)
    items.sort(key=lambda x: (x["fecha"], x["obj"].pk), reverse=True)

    paginator = Paginator(items, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)

    return render(request, "finanzas/movimientos.html", {
        "page_obj": page_obj,
        "tipo": tipo,
        "estado": estado,
        "q": q,
        "desde": request.GET.get("desde", ""),
        "hasta": request.GET.get("hasta", ""),
        "estados": Ingreso.ESTADO_CHOICES,
        "querystring": params.urlencode(),
        "es_admin": True,
    })


@login_required
def ingreso_form(request, pk=None):
    if not _es_admin(request.user):
        return _denegado(request)
    obj = get_object_or_404(Ingreso, pk=pk) if pk else None
    form = IngresoForm(request.POST or None, request.FILES or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        movimiento = form.save(commit=False)
        if not movimiento.creado_por_id:
            movimiento.creado_por = request.user
        if movimiento.monto_pagado >= movimiento.total:
            movimiento.estado = movimiento.ESTADO_PAGADO
        elif movimiento.monto_pagado > 0:
            movimiento.estado = movimiento.ESTADO_PARCIAL
        else:
            movimiento.estado = movimiento.ESTADO_PENDIENTE
        movimiento.save()
        messages.success(request, "Ingreso actualizado correctamente." if obj else "Ingreso registrado correctamente.")
        return redirect("finanzas_movimientos")
    return render(request, "finanzas/formulario.html", {"form": form, "tipo": "Ingreso", "obj": obj, "es_admin": True})


@login_required
def egreso_form(request, pk=None):
    if not _es_admin(request.user):
        return _denegado(request)
    obj = get_object_or_404(Egreso, pk=pk) if pk else None
    form = EgresoForm(request.POST or None, request.FILES or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        movimiento = form.save(commit=False)
        if not movimiento.creado_por_id:
            movimiento.creado_por = request.user
        if movimiento.monto_pagado >= movimiento.total:
            movimiento.estado = movimiento.ESTADO_PAGADO
        elif movimiento.monto_pagado > 0:
            movimiento.estado = movimiento.ESTADO_PARCIAL
        else:
            movimiento.estado = movimiento.ESTADO_PENDIENTE
        movimiento.save()
        messages.success(request, "Egreso actualizado correctamente." if obj else "Egreso registrado correctamente.")
        return redirect("finanzas_movimientos")
    return render(request, "finanzas/formulario.html", {"form": form, "tipo": "Egreso", "obj": obj, "es_admin": True})


@login_required
def movimiento_eliminar(request, tipo, pk):
    if not _es_admin(request.user):
        return _denegado(request)
    modelo = Ingreso if tipo == "ingreso" else Egreso if tipo == "egreso" else None
    if modelo is None:
        return redirect("finanzas_movimientos")
    obj = get_object_or_404(modelo, pk=pk)
    if request.method == "POST":
        obj.delete()
        messages.success(request, "Movimiento eliminado correctamente.")
        return redirect("finanzas_movimientos")
    return render(request, "finanzas/eliminar.html", {"obj": obj, "tipo": tipo, "es_admin": True})


@login_required
def facturacion_pendiente_lista(request):
    """Panel de recordatorios para facturas emitidas en un sistema externo."""
    if not _es_admin(request.user):
        return _denegado(request)

    hoy = timezone.localdate()
    resultado_sync = sincronizar_avisos_facturacion(hoy=hoy)
    errores_sync = resultado_sync.get("errores", [])
    if errores_sync:
        ejemplos = ", ".join(
            f"{item['cliente']} (contrato #{item['contrato_id']})"
            for item in errores_sync[:3]
        )
        messages.warning(
            request,
            "Facturación abrió correctamente, pero hay "
            f"{len(errores_sync)} contrato(s) con configuración histórica que "
            f"deben revisarse: {ejemplos}.",
        )
    estado = (request.GET.get("estado") or "pendiente").strip()

    avisos = (
        AvisoFacturacion.objects
        .select_related("contrato", "contrato__cliente", "realizada_por")
        .order_by("fecha_programada", "id")
    )
    if estado in {AvisoFacturacion.ESTADO_PENDIENTE, AvisoFacturacion.ESTADO_REALIZADA, AvisoFacturacion.ESTADO_ANULADA}:
        avisos = avisos.filter(estado=estado)

    pendientes = list(
        AvisoFacturacion.objects
        .filter(estado=AvisoFacturacion.ESTADO_PENDIENTE)
        .select_related("contrato", "contrato__cliente")
        .order_by("fecha_programada", "id")
    )
    alertables = filtrar_avisos_alertables(pendientes, hoy=hoy)
    atrasadas = [a for a in pendientes if a.fecha_programada < hoy]

    return render(request, "finanzas/facturacion_pendiente.html", {
        "avisos": avisos,
        "estado": estado,
        "hoy": hoy,
        "cantidad_pendientes": len(pendientes),
        "cantidad_alertables": len(alertables),
        "cantidad_atrasadas": len(atrasadas),
    })


@login_required
@require_POST
def facturacion_marcar_realizada(request, pk):
    if not _es_admin(request.user):
        return _denegado(request)

    aviso = get_object_or_404(
        AvisoFacturacion.objects.select_related("contrato", "contrato__cliente"),
        pk=pk,
    )
    if aviso.estado == AvisoFacturacion.ESTADO_PENDIENTE:
        aviso.marcar_realizada(usuario=request.user)
        # Elimina el aviso de campana inmediatamente; no hay que esperar otra carga.
        try:
            from dashboard.models import Notificacion
            Notificacion.objects.filter(
                tipo="factura_realizar",
                referencia_id=aviso.pk,
            ).delete()
        except Exception:
            pass
        messages.success(
            request,
            f"Factura de {aviso.cliente} marcada como realizada. El recordatorio fue cerrado.",
        )

    destino = (request.POST.get("next") or "").strip()
    if destino.startswith("/"):
        return redirect(destino)
    return redirect("finanzas_facturacion_pendiente")


@login_required
def facturas_lista(request):
    if not _es_admin(request.user):
        return _denegado(request)

    hoy = timezone.localdate()
    q = (request.GET.get("q") or "").strip()
    estado = (request.GET.get("estado") or "").strip()
    # Al entrar a Cartera por primera vez mostramos únicamente el mes actual.
    # Si el usuario ya envió filtros, respetamos exactamente su selección.
    filtros_periodo_enviados = "anio" in request.GET or "mes" in request.GET
    if filtros_periodo_enviados:
        anio_raw = (request.GET.get("anio") or "").strip()
        mes_raw = (request.GET.get("mes") or "").strip()
    else:
        anio_raw = str(hoy.year)
        mes_raw = str(hoy.month)

    anio_filtro = None
    mes_filtro = None
    try:
        if anio_raw:
            anio_filtro = int(anio_raw)
            if not 2020 <= anio_filtro <= 2100:
                raise ValueError
        if mes_raw:
            mes_filtro = int(mes_raw)
            if not 1 <= mes_filtro <= 12:
                raise ValueError
    except (TypeError, ValueError):
        messages.warning(request, "El periodo indicado no es válido; se mostró el mes actual.")
        anio_filtro = hoy.year
        mes_filtro = hoy.month

    facturas_qs = (
        Factura.objects.select_related("cliente", "contrato")
        .prefetch_related("pagos")
        .order_by("fecha_cobro_desde", "fecha_vencimiento", "cliente__nombre", "id")
    )
    if anio_filtro or mes_filtro:
        facturas_qs = facturas_qs.filter(
            _filtro_fecha_real_cobro(anio_filtro, mes_filtro)
        )
    if estado:
        if estado == Factura.ESTADO_VENCIDA:
            facturas_qs = facturas_qs.filter(
                estado__in=[Factura.ESTADO_PENDIENTE, Factura.ESTADO_PARCIAL, Factura.ESTADO_VENCIDA],
                fecha_vencimiento__lt=hoy,
            )
        else:
            facturas_qs = facturas_qs.filter(estado=estado)
    if q:
        facturas_qs = facturas_qs.filter(
            Q(numero__icontains=q)
            | Q(cliente__nombre__icontains=q)
            | Q(cliente__telefono__icontains=q)
            | Q(cliente__ciudad__icontains=q)
        )

    facturas = list(facturas_qs)
    activas = [f for f in facturas if f.estado != Factura.ESTADO_ANULADA]
    total_facturado = sum((f.total_cobro for f in activas), Decimal("0.00"))
    total_cobrado = sum((f.monto_pagado for f in activas), Decimal("0.00"))
    total_pendiente = sum((f.saldo for f in activas), Decimal("0.00"))
    total_vencido = sum((f.saldo for f in activas if f.estado_visual == Factura.ESTADO_VENCIDA), Decimal("0.00"))

    paginator = Paginator(facturas, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)

    return render(request, "finanzas/facturas_lista.html", {
        "page_obj": page_obj,
        "q": q,
        "estado": estado,
        "anio_filtro": anio_filtro or "",
        "mes_filtro": mes_filtro or "",
        "anio_generacion": hoy.year,
        "mes_generacion": hoy.month,
        "estados": Factura.ESTADO_CHOICES,
        "querystring": params.urlencode(),
        "total_facturado": total_facturado,
        "total_cobrado": total_cobrado,
        "total_pendiente": total_pendiente,
        "total_vencido": total_vencido,
        "meses": MESES,
        "total_registros": paginator.count,
        "es_admin": True,
    })


@login_required
def factura_detalle(request, pk):
    if not _es_admin(request.user):
        return _denegado(request)
    factura = get_object_or_404(
        Factura.objects.select_related("cliente", "contrato").prefetch_related("items", "pagos__ingreso"), pk=pk
    )
    # Autocorregir cuentas promocionales antiguas que hayan conservado el total contractual.
    total_cobro = factura.total_cobro
    if factura.promocion_id and factura.total != total_cobro:
        factura.total = total_cobro
        factura.save(update_fields=["total", "actualizada_en"])
    factura.sincronizar_estado()
    return render(request, "finanzas/factura_detalle.html", {"factura": factura, "es_admin": True})


@login_required
@require_POST
def factura_anular_manual(request, pk):
    if not _es_admin(request.user):
        return _denegado(request)
    factura = get_object_or_404(Factura.objects.prefetch_related("pagos"), pk=pk)
    if factura.pagos.filter(activo=True).exists() or factura.ingreso_generado_id:
        messages.error(request, "No se puede anular una cuenta que tiene cobros registrados. Anula primero el pago si corresponde.")
        return redirect("finanzas_factura_detalle", pk=factura.pk)
    if factura.estado == Factura.ESTADO_ANULADA and factura.anulada_manual:
        messages.info(request, "La cuenta ya estaba anulada manualmente.")
        return redirect("finanzas_factura_detalle", pk=factura.pk)

    motivo = (request.POST.get("motivo") or "Anulación manual desde Finanzas.").strip()
    factura.estado = Factura.ESTADO_ANULADA
    factura.anulada_manual = True
    factura.anulada_manual_en = timezone.now()
    factura.anulada_manual_por = request.user
    factura.observaciones = ((factura.observaciones or "").strip() + f"\nAnulación manual: {motivo}").strip()
    factura.save(update_fields=[
        "estado", "anulada_manual", "anulada_manual_en", "anulada_manual_por",
        "observaciones", "actualizada_en"
    ])
    messages.success(request, f"Cuenta {factura.numero} anulada. La generación automática no la reactivará.")
    return redirect("finanzas_factura_detalle", pk=factura.pk)


@login_required
@require_POST
def factura_reactivar_manual(request, pk):
    if not _es_admin(request.user):
        return _denegado(request)
    factura = get_object_or_404(Factura.objects.select_related("contrato"), pk=pk)
    if factura.estado != Factura.ESTADO_ANULADA:
        messages.info(request, "La cuenta no está anulada.")
        return redirect("finanzas_factura_detalle", pk=factura.pk)

    calendario = factura.contrato.calendario_cobros(factura.periodo_anio, factura.periodo_mes)
    cuota = next((x for x in calendario if x.get("cuota_numero") == factura.cuota_numero), None)
    if not cuota:
        messages.error(request, "No se puede reactivar: la configuración vigente del contrato ya no contempla esta cuota.")
        return redirect("finanzas_factura_detalle", pk=factura.pk)

    factura.anulada_manual = False
    factura.anulada_manual_en = None
    factura.anulada_manual_por = None
    factura.estado = Factura.ESTADO_PENDIENTE
    factura.observaciones = ((factura.observaciones or "").strip() + "\nReactivada manualmente desde Finanzas.").strip()
    factura.save(update_fields=[
        "estado", "anulada_manual", "anulada_manual_en", "anulada_manual_por",
        "observaciones", "actualizada_en"
    ])
    sincronizar_contrato_activo(factura.contrato, desde_fecha=timezone.localdate(), horizonte_meses=12)
    factura.refresh_from_db()
    factura.sincronizar_estado()
    messages.success(request, f"Cuenta {factura.numero} reactivada y sincronizada con el contrato vigente.")
    return redirect("finanzas_factura_detalle", pk=factura.pk)


@login_required
def factura_pago_nuevo(request, pk):
    if not _es_admin(request.user):
        return _denegado(request)
    factura = get_object_or_404(Factura, pk=pk)
    if factura.estado == Factura.ESTADO_ANULADA or factura.saldo <= 0:
        messages.warning(request, "Esta cuenta por cobrar no admite nuevos pagos.")
        return redirect("finanzas_factura_detalle", pk=factura.pk)
    form = PagoFacturaForm(request.POST or None, request.FILES or None, factura=factura)
    if request.method == "POST" and form.is_valid():
        pago = form.save(commit=False)
        pago.factura = factura
        pago.creado_por = request.user
        pago.save()
        messages.success(request, "Pago registrado. El ingreso real se creó automáticamente.")
        return redirect("finanzas_factura_detalle", pk=factura.pk)
    return render(request, "finanzas/pago_factura_form.html", {"form": form, "factura": factura, "es_admin": True})


@login_required
def factura_pago_anular(request, pk, pago_pk):
    if not _es_admin(request.user):
        return _denegado(request)
    factura = get_object_or_404(Factura, pk=pk)
    pago = get_object_or_404(PagoFactura, pk=pago_pk, factura=factura)
    if request.method == "POST":
        pago.anular()
        messages.success(request, "Pago anulado. El ingreso vinculado también fue anulado.")
    return redirect("finanzas_factura_detalle", pk=factura.pk)


@login_required
def generar_facturas_desde_contratos(request):
    if not _es_admin(request.user):
        return _denegado(request)
    if request.method != "POST":
        return redirect("finanzas_facturas")

    hoy = timezone.localdate()
    try:
        anio = int(request.POST.get("anio") or hoy.year)
        mes = int(request.POST.get("mes") or hoy.month)
        if not 1 <= mes <= 12 or not 2020 <= anio <= 2100:
            raise ValueError
    except (TypeError, ValueError):
        messages.error(request, "Selecciona un mes y un año válidos.")
        return redirect("finanzas_facturas")

    accion = (request.POST.get("accion") or "previsualizar").strip().lower()
    if accion != "generar":
        vista_previa = previsualizar_facturas_periodo(anio, mes)
        facturas_qs = (
            Factura.objects.select_related("cliente", "contrato")
            .prefetch_related("pagos")
            .filter(_filtro_fecha_real_cobro(anio, mes))
            .order_by("fecha_cobro_desde", "fecha_vencimiento", "cliente__nombre", "id")
        )
        facturas = list(facturas_qs)
        activas = [f for f in facturas if f.estado != Factura.ESTADO_ANULADA]
        paginator = Paginator(facturas, 25)
        page_obj = paginator.get_page(1)
        return render(request, "finanzas/facturas_lista.html", {
            "page_obj": page_obj,
            "q": "",
            "estado": "",
            "anio_filtro": anio,
            "mes_filtro": mes,
            "anio_generacion": anio,
            "mes_generacion": mes,
            "estados": Factura.ESTADO_CHOICES,
            "querystring": f"anio={anio}&mes={mes}",
            "total_facturado": sum((f.total_cobro for f in activas), Decimal("0.00")),
            "total_cobrado": sum((f.monto_pagado for f in activas), Decimal("0.00")),
            "total_pendiente": sum((f.saldo for f in activas), Decimal("0.00")),
            "total_vencido": sum((f.saldo for f in activas if f.estado_visual == Factura.ESTADO_VENCIDA), Decimal("0.00")),
            "meses": MESES,
            "vista_previa": vista_previa,
            "total_registros": paginator.count,
            "es_admin": True,
        })

    resultado = generar_facturas_periodo(anio, mes, usuario=request.user)
    messages.success(
        request,
        f"Proceso completado: {resultado['creadas']} mensualidades creadas, "
        f"{resultado['existentes']} omitidas y ${resultado['valor_generado']:.2f} generados."
    )
    if resultado["errores"]:
        messages.warning(request, f"No se pudieron procesar {len(resultado['errores'])} contratos.")
    return redirect(f"{reverse('finanzas_facturas')}?anio={anio}&mes={mes}")


@login_required
def cartera_centro(request):
    if not _es_admin(request.user):
        return _denegado(request)

    hoy = timezone.localdate()

    # Cartera es una vista de lectura. Las cuentas se materializan/sincronizan
    # desde el contrato y los pagos; una apertura de página nunca debe recorrer
    # y reescribir toda la contabilidad.
    sync_cartera = None

    q = (request.GET.get("q") or "").strip()
    estado = (request.GET.get("estado") or "gestion").strip()
    ciudad = (request.GET.get("ciudad") or "").strip()
    anio_raw = (request.GET.get("anio") or "").strip()
    mes_raw = (request.GET.get("mes") or "").strip()
    por_pagina_raw = (request.GET.get("por_pagina") or "25").strip()

    try:
        anio = int(anio_raw) if anio_raw else None
        mes = int(mes_raw) if mes_raw else None
        if anio and not 2020 <= anio <= 2100:
            raise ValueError
        if mes and not 1 <= mes <= 12:
            raise ValueError
    except (TypeError, ValueError):
        anio = mes = None
        messages.warning(request, "El periodo indicado no es válido.")

    try:
        por_pagina = int(por_pagina_raw)
        if por_pagina not in {25, 50, 100}:
            raise ValueError
    except (TypeError, ValueError):
        por_pagina = 25

    base = Factura.objects.select_related("cliente", "contrato").prefetch_related("pagos").all()
    if q:
        base = base.filter(
            Q(cliente__nombre__icontains=q)
            | Q(cliente__telefono__icontains=q)
            | Q(numero__icontains=q)
            | Q(cliente__ciudad__icontains=q)
        )
    if ciudad:
        base = base.filter(cliente__ciudad__iexact=ciudad)
    if anio or mes:
        base = base.filter(_filtro_fecha_real_cobro(anio, mes))

    abiertas = base.exclude(
        estado__in=[Factura.ESTADO_ANULADA, Factura.ESTADO_PROMOCION, Factura.ESTADO_PAGADA]
    )
    limite_proximo = hoy + timedelta(days=7)

    # KPIs se calculan independientemente de la pestaña visual. Las cuentas
    # programadas a futuro NO son deuda exigible ni envejecen la cartera.
    exigibles_qs = abiertas.filter(_cobro_habilitado_hasta(hoy))
    futuras_qs = abiertas.filter(_cobro_despues_de(hoy))
    proximas_qs = futuras_qs.filter(
        Q(fecha_cobro_desde__lte=limite_proximo)
        | Q(fecha_cobro_desde__isnull=True, fecha_vencimiento__lte=limite_proximo)
    )
    programadas_qs = futuras_qs.exclude(pk__in=proximas_qs.values("pk"))

    facturas_exigibles = list(exigibles_qs)
    facturas_proximas = list(proximas_qs)
    facturas_programadas = list(programadas_qs)

    total_por_cobrar = sum((f.saldo for f in facturas_exigibles), Decimal("0.00"))
    vencido = sum(
        (f.saldo for f in facturas_exigibles if f.estado_visual == Factura.ESTADO_VENCIDA),
        Decimal("0.00"),
    )
    proximas_valor = sum((f.saldo for f in facturas_proximas), Decimal("0.00"))
    programadas_futuras_valor = sum((f.saldo for f in facturas_programadas), Decimal("0.00"))
    cobrado_mes = (
        PagoFactura.objects.filter(
            activo=True,
            fecha__year=hoy.year,
            fecha__month=hoy.month,
        ).aggregate(t=Sum("monto"))["t"]
        or Decimal("0.00")
    )

    antiguedad = {
        "por_vencer": Decimal("0.00"),
        "dias_1_7": Decimal("0.00"),
        "dias_8_15": Decimal("0.00"),
        "dias_16_30": Decimal("0.00"),
        "mas_30": Decimal("0.00"),
    }
    for factura in facturas_exigibles:
        if factura.saldo <= 0:
            continue
        dias = (hoy - factura.fecha_vencimiento).days
        if dias <= 0:
            antiguedad["por_vencer"] += factura.saldo
        elif dias <= 7:
            antiguedad["dias_1_7"] += factura.saldo
        elif dias <= 15:
            antiguedad["dias_8_15"] += factura.saldo
        elif dias <= 30:
            antiguedad["dias_16_30"] += factura.saldo
        else:
            antiguedad["mas_30"] += factura.saldo

    qs = base
    if estado == "gestion":
        qs = qs.exclude(
            estado__in=[Factura.ESTADO_ANULADA, Factura.ESTADO_PROMOCION, Factura.ESTADO_PAGADA]
        ).filter(_cobro_habilitado_hasta(hoy))
    elif estado == "proximas":
        qs = proximas_qs
    elif estado == "programadas":
        qs = programadas_qs
    elif estado == "pendiente":
        qs = qs.filter(
            estado=Factura.ESTADO_PENDIENTE,
            fecha_vencimiento__gte=hoy,
        ).filter(_cobro_habilitado_hasta(hoy))
    elif estado == "parcial":
        qs = qs.filter(
            estado=Factura.ESTADO_PARCIAL,
            fecha_vencimiento__gte=hoy,
        ).filter(_cobro_habilitado_hasta(hoy))
    elif estado == "vencida":
        qs = qs.filter(
            estado__in=[Factura.ESTADO_PENDIENTE, Factura.ESTADO_PARCIAL, Factura.ESTADO_VENCIDA],
            fecha_vencimiento__lt=hoy,
        )
    elif estado == "pagada":
        qs = qs.filter(estado=Factura.ESTADO_PAGADA)
    elif estado == "anulada":
        qs = qs.filter(estado=Factura.ESTADO_ANULADA)
    elif estado == "todas":
        pass
    else:
        estado = "gestion"
        qs = qs.exclude(
            estado__in=[Factura.ESTADO_ANULADA, Factura.ESTADO_PROMOCION, Factura.ESTADO_PAGADA]
        ).filter(_cobro_habilitado_hasta(hoy))

    # Lo más próximo/urgente aparece primero; las cuentas lejanas nunca dominan
    # la pantalla de gestión diaria.
    qs = qs.order_by("fecha_cobro_desde", "fecha_vencimiento", "cliente__nombre", "id")
    facturas_totales = list(qs)

    paginator = Paginator(facturas_totales, por_pagina)
    page_obj = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    ciudades = (
        Cliente.objects.exclude(ciudad="")
        .values_list("ciudad", flat=True)
        .distinct()
        .order_by("ciudad")
    )

    return render(request, "finanzas/cartera.html", {
        "page_obj": page_obj,
        "total_registros": paginator.count,
        "total_por_cobrar": total_por_cobrar,
        "vencido": vencido,
        "cobrado_mes": cobrado_mes,
        "proximas": len(facturas_proximas),
        "proximas_valor": proximas_valor,
        "programadas_futuras": len(facturas_programadas),
        "programadas_futuras_valor": programadas_futuras_valor,
        "antiguedad": antiguedad,
        "q": q,
        "estado": estado,
        "ciudad": ciudad,
        "anio_filtro": anio or "",
        "mes_filtro": mes or "",
        "por_pagina": por_pagina,
        "ciudades": ciudades,
        "meses": MESES,
        "querystring": params.urlencode(),
        "sync_cartera": sync_cartera,
        "es_admin": True,
    })


@login_required
def nomina_lista(request):
    if not _es_admin(request.user): return _denegado(request)
    hoy=timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year)
        mes = int(request.GET.get("mes") or hoy.month)
        if mes < 1 or mes > 12 or anio < 2020 or anio > 2100:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month
    qs=ObligacionTrabajador.objects.select_related("trabajador__user","contrato__cliente").prefetch_related("pagos").filter(fecha_pago_programada__year=anio, fecha_pago_programada__month=mes)
    trabajador=request.GET.get("trabajador"); estado=request.GET.get("estado")
    if trabajador: qs=qs.filter(trabajador_id=trabajador)
    if estado: qs=qs.filter(estado=estado)
    obligaciones=list(qs); total=sum((o.valor_acordado for o in obligaciones if o.estado!=o.ESTADO_ANULADO),Decimal("0.00")); pagado=sum((o.monto_pagado for o in obligaciones),Decimal("0.00")); pendiente=sum((o.saldo for o in obligaciones),Decimal("0.00"))
    resumen={}
    for o in obligaciones:
        r=resumen.setdefault(o.trabajador_id,{"trabajador_id":o.trabajador_id,"trabajador":o.trabajador,"contratos":0,"generado":Decimal("0"),"pagado":Decimal("0"),"pendiente":Decimal("0")})
        r["contratos"]+=1; r["generado"]+=o.valor_acordado; r["pagado"]+=o.monto_pagado; r["pendiente"]+=o.saldo
    from trabajadores.models import Trabajador
    lotes = LotePagoTrabajador.objects.filter(periodo_anio=anio, periodo_mes=mes, activo=True).select_related("trabajador__user").order_by("-fecha", "-id")[:25]
    return render(request,"finanzas/nomina_lista.html",{"obligaciones":obligaciones,"resumen":list(resumen.values()),"total":total,"pagado":pagado,"pendiente":pendiente,"anio":anio,"mes":mes,"meses":MESES,"trabajadores":Trabajador.objects.filter(activo=True).select_related("user"),"trabajador_id":trabajador,"estado":estado,"estados":ObligacionTrabajador.ESTADO_CHOICES,"lotes":lotes,"es_admin":True})

def _fecha_pago_programada_contrato(contrato, anio, mes):
    """Calcula la fecha de nómina según la regla configurada para el trabajador."""
    trabajador = contrato.tecnico_designado
    periodo_inicio, periodo_fin = contrato.periodo_servicio(anio, mes)

    # El pago semestral del cliente NO cambia la nómina: el técnico continúa
    # generando una obligación cada mes. Si el trabajador estaba configurado
    # para copiar las fechas de cobro del contrato, en esta modalidad usamos
    # el cierre de cada periodo mensual para conservar la periodicidad mensual.
    if (
        contrato.programacion_cobro == "semestral_adelantado"
        and trabajador
        and trabajador.programacion_pago_nomina == "fecha_contratos"
    ):
        return periodo_fin

    if trabajador and trabajador.programacion_pago_nomina == "fin_periodo":
        return periodo_fin + timedelta(days=trabajador.dias_despues_fin_periodo or 0)
    if trabajador and trabajador.programacion_pago_nomina == "dia_fijo" and trabajador.dia_pago_nomina:
        return date(anio, mes, min(trabajador.dia_pago_nomina, monthrange(anio, mes)[1]))
    if trabajador and trabajador.programacion_pago_nomina == "rango" and trabajador.dia_pago_hasta:
        return date(anio, mes, min(trabajador.dia_pago_hasta, monthrange(anio, mes)[1]))
    factura = (
        Factura.objects
        .filter(contrato=contrato, periodo_anio=anio, periodo_mes=mes)
        .exclude(estado=Factura.ESTADO_ANULADA)
        .only("fecha_vencimiento")
        .order_by("-fecha_vencimiento", "-id")
        .first()
    )
    if factura and factura.fecha_vencimiento:
        return factura.fecha_vencimiento

    # Si todavía no se generaron las cuentas por cobrar, usamos directamente
    # la programación comercial del contrato. En contratos con dos cuotas se
    # toma el último vencimiento, porque la nómina es consolidada.
    calendario = contrato.calendario_cobros(anio, mes)
    fechas = [item.get("fecha_vencimiento") for item in calendario if item.get("fecha_vencimiento")]
    if fechas:
        return max(fechas)

    return date(anio, mes, 1) + timedelta(days=5)


@login_required
def nomina_generar(request):
    if not _es_admin(request.user):
        return _denegado(request)
    if request.method != "POST":
        return redirect("finanzas_nomina")

    hoy = timezone.localdate()
    try:
        anio = int(request.POST.get("anio") or hoy.year)
        mes = int(request.POST.get("mes") or hoy.month)
        if mes < 1 or mes > 12 or anio < 2020 or anio > 2100:
            raise ValueError
    except (TypeError, ValueError):
        messages.error(request, "Mes de pago inválido. Selecciona correctamente el mes y el año.")
        return redirect("finanzas_nomina")

    creadas = 0
    omitidas = 0
    sin_configurar = 0
    contratos = list(Contrato.objects.filter(activo=True).select_related("tecnico_designado"))

    for contrato in contratos:
        if (
            contrato.tecnico_designado_id
            and contrato.tecnico_designado.tipo_remuneracion == "mensual_fija"
        ):
            continue
        if (
            not contrato.tecnico_designado_id
            or not contrato.valor_tecnico_mensual
            or contrato.valor_tecnico_mensual <= 0
        ):
            sin_configurar += 1
            continue

        coincidencias = []
        for periodo_anio, periodo_mes in _meses_servicio_candidatos_para_pago(anio, mes):
            fecha_programada = _fecha_pago_programada_contrato(contrato, periodo_anio, periodo_mes)
            if fecha_programada.year == anio and fecha_programada.month == mes:
                periodo_inicio, periodo_fin = contrato.periodo_servicio(periodo_anio, periodo_mes)
                if contrato.fecha_inicio and periodo_fin <= contrato.fecha_inicio:
                    continue
                coincidencias.append((
                    periodo_anio,
                    periodo_mes,
                    periodo_inicio,
                    periodo_fin,
                    fecha_programada,
                ))

        if not coincidencias:
            # El contrato está configurado, pero no tiene ningún pago programado
            # dentro del mes seleccionado. No se considera un error.
            continue

        for periodo_anio, periodo_mes, periodo_inicio, periodo_fin, fecha_programada in coincidencias:
            obligacion, created = ObligacionTrabajador.objects.get_or_create(
                contrato=contrato,
                periodo_anio=periodo_anio,
                periodo_mes=periodo_mes,
                defaults={
                    "trabajador": contrato.tecnico_designado,
                    "valor_acordado": contrato.valor_tecnico_mensual,
                    "periodo_servicio_inicio": periodo_inicio,
                    "periodo_servicio_fin": periodo_fin,
                    "fecha_pago_programada": fecha_programada,
                },
            )

            campos_actualizados = []
            if not created and not obligacion.pagos.filter(activo=True).exists():
                if obligacion.trabajador_id != contrato.tecnico_designado_id:
                    obligacion.trabajador = contrato.tecnico_designado
                    campos_actualizados.append("trabajador")
                if obligacion.valor_acordado != contrato.valor_tecnico_mensual:
                    obligacion.valor_acordado = contrato.valor_tecnico_mensual
                    campos_actualizados.append("valor_acordado")
                if obligacion.fecha_pago_programada != fecha_programada:
                    obligacion.fecha_pago_programada = fecha_programada
                    campos_actualizados.append("fecha_pago_programada")

            # Las fechas históricas se completan si faltan, pero nunca se reemplazan.
            if not obligacion.periodo_servicio_inicio:
                obligacion.periodo_servicio_inicio = periodo_inicio
                campos_actualizados.append("periodo_servicio_inicio")
            if not obligacion.periodo_servicio_fin:
                obligacion.periodo_servicio_fin = periodo_fin
                campos_actualizados.append("periodo_servicio_fin")

            if campos_actualizados:
                obligacion.save(update_fields=list(dict.fromkeys(campos_actualizados)) + ["actualizada_en"])

            creadas += int(created)
            omitidas += int(not created)

    # Trabajadores con mensualidad fija: una sola obligación por mes,
    # independientemente de contratos, mantenimientos u órdenes.
    from trabajadores.models import Trabajador
    fijos_creados = 0
    for trabajador_fijo in Trabajador.objects.filter(
        activo=True,
        tipo_remuneracion="mensual_fija",
        sueldo_mensual_fijo__gt=0,
    ):
        datos_fijos = materializar_nomina_fija_trabajador(
            trabajador_fijo,
            desde_fecha=date(anio, mes, 1),
            horizonte_meses=0,
        )
        fijos_creados += datos_fijos.get("creadas", 0)

    # Los anticipos pendientes del periodo se descuentan automáticamente de la nómina
    # sin crear un segundo egreso: se reutiliza el egreso generado al registrar el anticipo.
    anticipos_aplicados = 0
    for anticipo in AnticipoTrabajador.objects.filter(
        periodo_anio=anio, periodo_mes=mes, descontado=False
    ).select_related("trabajador", "egreso"):
        obligaciones_trabajador = list(
            ObligacionTrabajador.objects.filter(
                trabajador=anticipo.trabajador,
                fecha_pago_programada__year=anio,
                fecha_pago_programada__month=mes,
            )
            .exclude(estado=ObligacionTrabajador.ESTADO_ANULADO)
            .prefetch_related("pagos")
            .order_by("fecha_pago_programada", "id")
        )
        restante = anticipo.saldo_pendiente
        if not obligaciones_trabajador or restante <= 0:
            continue
        monto_aplicar = min(restante, sum((o.saldo for o in obligaciones_trabajador), Decimal("0.00")))
        if monto_aplicar <= 0:
            continue
        with transaction.atomic():
            lote = LotePagoTrabajador.objects.create(
                trabajador=anticipo.trabajador,
                periodo_anio=anio,
                periodo_mes=mes,
                monto=monto_aplicar,
                fecha=anticipo.fecha,
                metodo_pago="transferencia",
                referencia=f"ANT-{anticipo.pk}",
                observaciones=f"Descuento automático del anticipo #{anticipo.pk}",
                egreso=anticipo.egreso,
                creado_por=anticipo.creado_por,
            )
            for obligacion in obligaciones_trabajador:
                if restante <= 0:
                    break
                aplicado = min(restante, obligacion.saldo)
                if aplicado <= 0:
                    continue
                PagoTrabajador.objects.create(
                    lote=lote,
                    obligacion=obligacion,
                    monto=aplicado,
                    fecha=anticipo.fecha,
                    metodo_pago="transferencia",
                    referencia=f"ANT-{anticipo.pk}",
                    observaciones=f"Anticipo #{anticipo.pk} descontado de la nómina",
                    creado_por=anticipo.creado_por,
                )
                restante -= aplicado
            aplicado_total = monto_aplicar - restante
            if aplicado_total > 0:
                anticipo.monto_descontado += aplicado_total
                anticipo.descontado = anticipo.monto_descontado >= anticipo.monto
                anticipo.fecha_descuento = timezone.localdate() if anticipo.descontado else None
                anticipo.save(update_fields=["monto_descontado", "descontado", "fecha_descuento"])
                anticipos_aplicados += 1
    messages.success(request,f"Nómina actualizada: {creadas} obligaciones por contrato nuevas, {fijos_creados} mensualidades fijas nuevas, {omitidas} ya existentes, {sin_configurar} contratos sin técnico/valor y {anticipos_aplicados} anticipos descontados.")
    return redirect(f"/dashboard/finanzas/nomina/?anio={anio}&mes={mes}")

def _nombre_trabajador(trabajador):
    nombre = trabajador.user.get_full_name().strip()
    return nombre or trabajador.user.username


def _pie_pagina(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#64748B"))
    canvas.drawString(18 * mm, 12 * mm, "JVAQUA - Resumen de nómina operativa")
    canvas.drawRightString(192 * mm, 12 * mm, f"Página {doc.page}")
    canvas.restoreState()



@login_required
def trabajador_configuracion_pago(request, trabajador_pk):
    if not _es_admin(request.user):
        return _denegado(request)
    from trabajadores.models import Trabajador
    trabajador = get_object_or_404(Trabajador.objects.select_related("user"), pk=trabajador_pk)
    hoy = timezone.localdate()
    if request.method == "POST":
        accion = request.POST.get("accion", "guardar")
        if accion == "anticipo":
            try:
                monto = Decimal(request.POST.get("monto_anticipo", "0"))
                if monto <= 0:
                    raise ValueError
                anticipo = AnticipoTrabajador.objects.create(
                    trabajador=trabajador,
                    monto=monto,
                    fecha=request.POST.get("fecha_anticipo") or hoy,
                    periodo_anio=int(request.POST.get("periodo_anio") or hoy.year),
                    periodo_mes=int(request.POST.get("periodo_mes") or hoy.month),
                    observaciones=request.POST.get("observaciones_anticipo", "").strip(),
                    creado_por=request.user,
                )
                anticipo.crear_egreso()
                messages.success(request, f"Anticipo de ${monto:.2f} registrado para {trabajador}.")
            except (ValueError, TypeError):
                messages.error(request, "El valor del anticipo no es válido.")
        else:
            tipo_remuneracion = request.POST.get("tipo_remuneracion", "por_contrato")
            if tipo_remuneracion not in {"por_contrato", "mensual_fija"}:
                tipo_remuneracion = "por_contrato"
            try:
                sueldo_fijo = Decimal((request.POST.get("sueldo_mensual_fijo") or "0").replace(",", "."))
            except Exception:
                sueldo_fijo = Decimal("0.00")

            if tipo_remuneracion == "mensual_fija" and sueldo_fijo <= 0:
                messages.error(request, "Para usar mensualidad fija debes indicar un valor mensual mayor a $0.")
                return redirect("finanzas_trabajador_configuracion_pago", trabajador_pk=trabajador.pk)

            trabajador.tipo_remuneracion = tipo_remuneracion
            trabajador.sueldo_mensual_fijo = sueldo_fijo if tipo_remuneracion == "mensual_fija" else Decimal("0.00")
            trabajador.forma_pago_nomina = request.POST.get("forma_pago_nomina", "fin_mes")
            trabajador.programacion_pago_nomina = request.POST.get("programacion_pago_nomina", "fecha_contratos")
            trabajador.modalidad_pago_nomina = request.POST.get("modalidad_pago_nomina", "unico")
            def entero_dia(nombre):
                valor = request.POST.get(nombre, "").strip()
                if not valor:
                    return None
                try:
                    return max(1, min(31, int(valor)))
                except ValueError:
                    return None
            trabajador.dia_pago_nomina = entero_dia("dia_pago_nomina")
            trabajador.dia_pago_desde = entero_dia("dia_pago_desde")
            trabajador.dia_pago_hasta = entero_dia("dia_pago_hasta")
            trabajador.segundo_dia_pago = entero_dia("segundo_dia_pago")
            try:
                trabajador.dias_despues_fin_periodo = max(
                    0,
                    min(90, int(request.POST.get("dias_despues_fin_periodo") or 0)),
                )
            except (TypeError, ValueError):
                trabajador.dias_despues_fin_periodo = 0
            trabajador.observaciones_pago = request.POST.get("observaciones_pago", "").strip()
            trabajador.save()

            # Reprograma solamente obligaciones pendientes y sin pagos, conservando el historial pagado.
            obligaciones_pendientes = trabajador.obligaciones_pago.filter(
                estado=ObligacionTrabajador.ESTADO_PENDIENTE,
                pagos__isnull=True,
            ).select_related("contrato").distinct()
            for obligacion in obligaciones_pendientes:
                if trabajador.programacion_pago_nomina == "fin_periodo" and obligacion.periodo_servicio_fin:
                    nueva_fecha = obligacion.periodo_servicio_fin + timedelta(
                        days=trabajador.dias_despues_fin_periodo or 0
                    )
                elif obligacion.contrato_id:
                    nueva_fecha = _fecha_pago_programada_contrato(
                        obligacion.contrato,
                        obligacion.periodo_anio,
                        obligacion.periodo_mes,
                    )
                else:
                    ultimo = monthrange(obligacion.periodo_anio, obligacion.periodo_mes)[1]
                    if trabajador.programacion_pago_nomina == "dia_fijo" and trabajador.dia_pago_nomina:
                        nueva_fecha = date(
                            obligacion.periodo_anio,
                            obligacion.periodo_mes,
                            min(trabajador.dia_pago_nomina, ultimo),
                        )
                    elif trabajador.programacion_pago_nomina == "rango":
                        dia = trabajador.dia_pago_hasta or trabajador.dia_pago_desde or ultimo
                        nueva_fecha = date(
                            obligacion.periodo_anio,
                            obligacion.periodo_mes,
                            min(dia, ultimo),
                        )
                    else:
                        nueva_fecha = date(obligacion.periodo_anio, obligacion.periodo_mes, ultimo)
                if obligacion.fecha_pago_programada != nueva_fecha:
                    obligacion.fecha_pago_programada = nueva_fecha
                    obligacion.save(update_fields=["fecha_pago_programada", "actualizada_en"])

            sincronizar_modalidad_remuneracion_trabajador(trabajador)
            if trabajador.tipo_remuneracion == "mensual_fija":
                messages.success(request, f"Configuración actualizada. Nómina fija mensual: ${trabajador.sueldo_mensual_fijo:.2f}.")
            else:
                messages.success(request, "Configuración actualizada. La nómina vuelve a calcularse por contratos asignados.")
        return redirect("finanzas_trabajador_configuracion_pago", trabajador_pk=trabajador.pk)
    anticipos = trabajador.anticipos.select_related("egreso").all()[:30]
    return render(request, "finanzas/trabajador_configuracion_pago.html", {
        "trabajador": trabajador,
        "anticipos": anticipos,
        "hoy": hoy,
        "es_admin": True,
    })


@login_required
def nomina_pago_consolidado(request, trabajador_pk):
    if not _es_admin(request.user):
        return _denegado(request)
    from trabajadores.models import Trabajador
    trabajador = get_object_or_404(Trabajador.objects.select_related("user"), pk=trabajador_pk)
    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or request.POST.get("anio") or hoy.year)
        mes = int(request.GET.get("mes") or request.POST.get("mes") or hoy.month)
        if mes < 1 or mes > 12:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month
    obligaciones = list(ObligacionTrabajador.objects.filter(
        trabajador=trabajador,
        fecha_pago_programada__year=anio,
        fecha_pago_programada__month=mes,
    ).exclude(estado=ObligacionTrabajador.ESTADO_ANULADO).select_related("contrato__cliente").prefetch_related("pagos").order_by("fecha_pago_programada", "id"))
    saldo_total = sum((o.saldo for o in obligaciones), Decimal("0.00"))
    if saldo_total <= 0:
        messages.info(request, "Este trabajador no tiene saldo pendiente en el mes de pago seleccionado.")
        return redirect(f"/dashboard/finanzas/nomina/?anio={anio}&mes={mes}")
    form = PagoConsolidadoTrabajadorForm(request.POST or None, request.FILES or None, saldo_total=saldo_total)
    if request.method == "POST" and form.is_valid():
        restante = form.cleaned_data["monto"]
        with transaction.atomic():
            lote = LotePagoTrabajador.objects.create(
                trabajador=trabajador, periodo_anio=anio, periodo_mes=mes, monto=restante,
                fecha=form.cleaned_data["fecha"], metodo_pago=form.cleaned_data["metodo_pago"],
                referencia=form.cleaned_data.get("referencia", ""), comprobante=form.cleaned_data.get("comprobante"),
                observaciones=form.cleaned_data.get("observaciones", ""), creado_por=request.user,
            )
            lote.crear_egreso()
            for obligacion in obligaciones:
                if restante <= 0:
                    break
                aplicado = min(restante, obligacion.saldo)
                if aplicado <= 0:
                    continue
                PagoTrabajador.objects.create(
                    lote=lote, obligacion=obligacion, monto=aplicado, fecha=lote.fecha,
                    metodo_pago=lote.metodo_pago, referencia=lote.referencia,
                    observaciones=f"Distribución del pago consolidado #{lote.pk}", creado_por=request.user,
                )
                restante -= aplicado
        messages.success(request, f"Pago consolidado de ${lote.monto:.2f} registrado para {trabajador}.")
        return redirect(f"/dashboard/finanzas/nomina/?anio={anio}&mes={mes}")
    return render(request, "finanzas/pago_trabajador_consolidado_form.html", {
        "form": form, "trabajador": trabajador, "obligaciones": obligaciones,
        "saldo_total": saldo_total, "anio": anio, "mes": mes, "es_admin": True,
    })


@login_required
def nomina_pago_consolidado_pdf(request, lote_pk):
    lote = get_object_or_404(LotePagoTrabajador.objects.select_related("trabajador__user"), pk=lote_pk, activo=True)
    es_propietario = hasattr(request.user, "trabajador") and request.user.trabajador.pk == lote.trabajador_id
    if not _es_admin(request.user) and not es_propietario:
        return _denegado(request)
    pagos = lote.distribuciones.filter(activo=True).select_related("obligacion__contrato__cliente")
    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="pago-consolidado-{lote.pk}.pdf"'
    doc = SimpleDocTemplate(response, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm, topMargin=24*mm, bottomMargin=18*mm)
    styles = getSampleStyleSheet()
    story = [Paragraph("JVAQUA - COMPROBANTE DE PAGO CONSOLIDADO", styles["Title"]), Spacer(1, 8),
             Paragraph(f"Trabajador: <b>{lote.trabajador}</b>", styles["Normal"]),
             Paragraph(f"Periodo: <b>{lote.periodo_label}</b>", styles["Normal"]),
             Paragraph(f"Fecha: <b>{lote.fecha.strftime('%d/%m/%Y')}</b>", styles["Normal"]),
             Paragraph(f"Valor total: <b>${lote.monto:.2f}</b>", styles["Normal"]), Spacer(1, 10)]
    data=[["Cliente / contrato", "Periodo de servicio", "Valor aplicado"]]
    for pago in pagos:
        data.append([
            pago.obligacion.concepto_origen,
            pago.obligacion.periodo_servicio_label,
            f"${pago.monto:.2f}",
        ])
    table=Table(data, colWidths=[72*mm,58*mm,30*mm])
    table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#0B5ED7")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),.4,colors.HexColor("#CBD5E1")),("PADDING",(0,0),(-1,-1),7),("ALIGN",(2,1),(2,-1),"RIGHT")]))
    story += [table, Spacer(1, 18), Paragraph(f"Forma de pago: {lote.get_metodo_pago_display()}", styles["Normal"]), Paragraph(f"Referencia: {lote.referencia or '—'}", styles["Normal"])]
    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    return response


@login_required
def nomina_trabajador_pdf(request, trabajador_pk):
    es_propietario = hasattr(request.user, "trabajador") and request.user.trabajador.pk == trabajador_pk
    if not _es_admin(request.user) and not es_propietario:
        return _denegado(request)

    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year)
        mes = int(request.GET.get("mes") or hoy.month)
        if mes < 1 or mes > 12 or anio < 2020 or anio > 2100:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month

    from trabajadores.models import Trabajador
    trabajador = get_object_or_404(Trabajador.objects.select_related("user"), pk=trabajador_pk)
    obligaciones = list(
        ObligacionTrabajador.objects
        .select_related("contrato__cliente", "trabajador__user")
        .prefetch_related("pagos")
        .filter(
            trabajador=trabajador,
            fecha_pago_programada__year=anio,
            fecha_pago_programada__month=mes,
        )
        .order_by("fecha_pago_programada", "contrato__cliente__nombre", "id")
    )

    generado = sum((o.valor_acordado for o in obligaciones if o.estado != o.ESTADO_ANULADO), Decimal("0.00"))
    pagado = sum((o.monto_pagado for o in obligaciones), Decimal("0.00"))
    pendiente = sum((o.saldo for o in obligaciones), Decimal("0.00"))

    nombre = _nombre_trabajador(trabajador)
    filename = f"nomina-{slugify(nombre) or trabajador.pk}-{anio}-{mes:02d}.pdf"
    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    doc = SimpleDocTemplate(
        response,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=24 * mm,
        bottomMargin=20 * mm,
        title=f"Nómina {nombre} {mes:02d}/{anio}",
        author="JVAQUA",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="TituloJVA", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=colors.HexColor("#0F4C81"), alignment=TA_CENTER, spaceAfter=4 * mm))
    styles.add(ParagraphStyle(name="SubtituloJVA", parent=styles["Normal"], fontName="Helvetica", fontSize=10, leading=14, textColor=colors.HexColor("#475569"), alignment=TA_CENTER, spaceAfter=7 * mm))
    styles.add(ParagraphStyle(name="Celda", parent=styles["Normal"], fontSize=8.5, leading=11))
    styles.add(ParagraphStyle(name="CeldaDerecha", parent=styles["Normal"], fontSize=8.5, leading=11, alignment=TA_RIGHT))

    nombre_mes = dict(MESES).get(mes, str(mes))
    story = [
        Paragraph("JVAQUA", styles["TituloJVA"]),
        Paragraph("RESUMEN INDIVIDUAL DE NÓMINA OPERATIVA", styles["Heading2"]),
        Paragraph(f"Trabajador: <b>{nombre}</b><br/>Mes de pago: <b>{nombre_mes} {anio}</b><br/>Fecha de emisión: {hoy.strftime('%d/%m/%Y')}", styles["SubtituloJVA"]),
    ]

    resumen_data = [
        ["Contratos", "Total generado", "Total pagado", "Saldo pendiente"],
        [str(len(obligaciones)), f"${generado:.2f}", f"${pagado:.2f}", f"${pendiente:.2f}"],
    ]
    resumen_tabla = Table(resumen_data, colWidths=[38 * mm, 46 * mm, 46 * mm, 46 * mm])
    resumen_tabla.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F4C81")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#EAF3FA")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.extend([resumen_tabla, Spacer(1, 7 * mm), Paragraph("Detalle por contrato", styles["Heading2"]), Spacer(1, 2 * mm)])

    detalle = [["#", "Cliente / Contrato", "Periodo de servicio", "Fecha de pago", "Valor", "Pagado", "Saldo", "Estado"]]
    for i, o in enumerate(obligaciones, 1):
        cliente = str(o.contrato.cliente)
        detalle.append([
            str(i),
            Paragraph(cliente, styles["Celda"]),
            Paragraph(o.periodo_servicio_label, styles["Celda"]),
            o.fecha_pago_programada.strftime("%d/%m/%Y"),
            Paragraph(f"${o.valor_acordado:.2f}", styles["CeldaDerecha"]),
            Paragraph(f"${o.monto_pagado:.2f}", styles["CeldaDerecha"]),
            Paragraph(f"${o.saldo:.2f}", styles["CeldaDerecha"]),
            o.get_estado_display(),
        ])
    if not obligaciones:
        detalle.append(["", Paragraph("No existen obligaciones generadas para este trabajador en el mes de pago seleccionado.", styles["Celda"]), "", "", "", "", "", ""])

    tabla = Table(detalle, repeatRows=1, colWidths=[6 * mm, 42 * mm, 39 * mm, 23 * mm, 18 * mm, 18 * mm, 18 * mm, 22 * mm])
    tabla.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#163A5F")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (3, 1), (3, -1), "CENTER"),
        ("ALIGN", (4, 1), (6, -1), "RIGHT"),
        ("ALIGN", (7, 1), (7, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(tabla)

    pagos_activos = []
    for o in obligaciones:
        for pago in o.pagos.all():
            if pago.activo:
                pagos_activos.append((pago, o))
    if pagos_activos:
        story.extend([Spacer(1, 7 * mm), Paragraph("Pagos registrados", styles["Heading2"]), Spacer(1, 2 * mm)])
        pagos_data = [["Fecha", "Cliente", "Método", "Referencia", "Monto"]]
        for pago, obligacion in sorted(pagos_activos, key=lambda x: (x[0].fecha, x[0].pk)):
            pagos_data.append([
                pago.fecha.strftime("%d/%m/%Y"),
                Paragraph(obligacion.concepto_origen, styles["Celda"]),
                pago.get_metodo_pago_display(),
                Paragraph(pago.referencia or "-", styles["Celda"]),
                Paragraph(f"${pago.monto:.2f}", styles["CeldaDerecha"]),
            ])
        pagos_table = Table(pagos_data, repeatRows=1, colWidths=[25 * mm, 61 * mm, 30 * mm, 40 * mm, 25 * mm])
        pagos_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F766E")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8.2),
            ("ALIGN", (4, 1), (4, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F0FDFA")]),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(pagos_table)

    story.extend([
        Spacer(1, 10 * mm),
        Paragraph("Este documento resume las obligaciones generadas y los pagos registrados en el sistema para el periodo indicado.", styles["Normal"]),
        Spacer(1, 13 * mm),
        Table([["______________________________", "______________________________"], ["Responsable JVAQUA", "Trabajador"]], colWidths=[85 * mm, 85 * mm], style=TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONTSIZE", (0, 0), (-1, -1), 9), ("TOPPADDING", (0, 1), (-1, 1), 5)])),
    ])

    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    return response


@login_required
def nomina_detalle(request,pk):
    if not _es_admin(request.user): return _denegado(request)
    o=get_object_or_404(ObligacionTrabajador.objects.select_related("trabajador__user","contrato__cliente").prefetch_related("pagos__egreso"),pk=pk)
    return render(request,"finanzas/nomina_detalle.html",{"obligacion":o,"es_admin":True})

@login_required
def nomina_pago_nuevo(request,pk):
    if not _es_admin(request.user): return _denegado(request)
    o=get_object_or_404(ObligacionTrabajador,pk=pk)
    if o.estado==o.ESTADO_ANULADO or o.saldo<=0: messages.warning(request,"Esta obligación no admite nuevos pagos."); return redirect("finanzas_nomina_detalle",pk=pk)
    form=PagoTrabajadorForm(request.POST or None,request.FILES or None,obligacion=o)
    if request.method=="POST" and form.is_valid():
        pago=form.save(commit=False); pago.obligacion=o; pago.creado_por=request.user; pago.save(); messages.success(request,"Pago registrado y egreso creado automáticamente."); return redirect("finanzas_nomina_detalle",pk=pk)
    return render(request,"finanzas/pago_trabajador_form.html",{"form":form,"obligacion":o,"es_admin":True})

@login_required
def nomina_pago_anular(request,pk,pago_pk):
    if not _es_admin(request.user): return _denegado(request)
    o=get_object_or_404(ObligacionTrabajador,pk=pk); pago=get_object_or_404(PagoTrabajador,pk=pago_pk,obligacion=o)
    if request.method=="POST": pago.anular(); messages.success(request,"Pago y egreso vinculados anulados.")
    return redirect("finanzas_nomina_detalle",pk=pk)


def _pdf_response(nombre_archivo, titulo, subtitulo, filas, encabezados, resumen=None, landscape_mode=False):
    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    page_size = landscape(A4) if landscape_mode else A4
    doc = SimpleDocTemplate(response, pagesize=page_size, rightMargin=14*mm, leftMargin=14*mm, topMargin=24*mm, bottomMargin=14*mm)
    estilos = getSampleStyleSheet()
    elementos = [Paragraph(titulo, ParagraphStyle("TituloJVA", parent=estilos["Title"], alignment=TA_CENTER, fontSize=17)), Paragraph(subtitulo, ParagraphStyle("SubJVA", parent=estilos["Normal"], alignment=TA_CENTER, textColor=colors.HexColor("#5b6472"))), Spacer(1, 7*mm)]
    if resumen:
        datos = [[Paragraph(str(k), estilos["BodyText"]), Paragraph(str(v), estilos["BodyText"])] for k,v in resumen]
        tabla = Table(datos, colWidths=[70*mm, 80*mm]); tabla.setStyle(TableStyle([("BACKGROUND",(0,0),(0,-1),colors.HexColor("#eef4fb")),("GRID",(0,0),(-1,-1),0.25,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),6)])); elementos += [tabla, Spacer(1, 6*mm)]
    data = [[Paragraph(str(x), estilos["BodyText"]) for x in encabezados]] + [[Paragraph(str(x), estilos["BodyText"]) for x in fila] for fila in filas]
    tabla = Table(data, repeatRows=1)
    tabla.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#123b66")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.25,colors.HexColor("#cbd5e1")),("VALIGN",(0,0),(-1,-1),"TOP"),("PADDING",(0,0),(-1,-1),5)]))
    elementos.append(tabla); doc.build(elementos, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page); return response




def _fila_cobro_factura(factura):
    """Desglose robusto de una cuenta existente: neto + IVA = total."""
    total = Decimal(factura.total_cobro or 0).quantize(Decimal("0.01"))
    iva = Decimal(factura.impuesto or 0).quantize(Decimal("0.01"))
    neto = max(total - iva, Decimal("0.00")).quantize(Decimal("0.01"))
    contractual = Decimal(
        factura.valor_contractual or factura.subtotal or factura.total or 0
    ).quantize(Decimal("0.01"))
    descuento = Decimal(factura.descuento_promocion or 0).quantize(Decimal("0.01"))
    return {
        "fecha": factura.fecha_real_cobro,
        "cliente": factura.cliente.nombre,
        "detalle": (
            f"Cuota {factura.cuota_numero}/{factura.total_cuotas}"
            if factura.total_cuotas > 1 else "Mensualidad"
        ),
        "contractual": contractual,
        "descuento": descuento,
        "neto": neto,
        "iva": iva,
        "valor": total,
        "promocion": factura.promocion_nombre or (
            factura.promocion.nombre if factura.promocion_id else ""
        ),
    }


def _fila_cobro_proyectado(contrato, cuota, promo):
    """Proyección de cobro respetando promociones e IVA del contrato."""
    precio_mensual = Decimal(contrato.precio_mensual or 0)
    proporcion = (
        Decimal(cuota["valor"]) / precio_mensual
        if precio_mensual > 0 else Decimal("0.00")
    )
    neto = (Decimal(promo["total"]) * proporcion).quantize(Decimal("0.01"))
    desglose = contrato.desglose_valor(neto)
    contractual = Decimal(cuota["valor"]).quantize(Decimal("0.01"))
    descuento = max(contractual - neto, Decimal("0.00")).quantize(Decimal("0.01"))
    return {
        "fecha": cuota.get("fecha_cobro_desde") or cuota["fecha_vencimiento"],
        "cliente": contrato.cliente.nombre,
        "detalle": (
            f"Cuota {cuota['cuota_numero']}/{cuota['total_cuotas']}"
            if cuota["total_cuotas"] > 1 else "Mensualidad"
        ),
        "contractual": contractual,
        "descuento": descuento,
        "neto": desglose["base"],
        "iva": desglose["impuesto"],
        "valor": desglose["total"],
        "promocion": promo["promocion"].nombre if promo["promocion"] else "",
    }


@login_required
def resumen_mensual_cobros_pagos_pdf(request):
    """PDF de control físico: qué corresponde cobrar y pagar en el mes.

    Es deliberadamente independiente del estado pagado/pendiente. Combina los
    registros ya generados con la programación vigente que todavía no haya sido
    materializada en Factura/ObligacionTrabajador.
    """
    if not _es_admin(request.user):
        return _denegado(request)

    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year)
        mes = int(request.GET.get("mes") or hoy.month)
        if mes < 1 or mes > 12 or anio < 2020 or anio > 2100:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month

    ciudad = (request.GET.get("ciudad") or "").strip()
    nombre_mes = dict(MESES).get(mes, str(mes))
    inicio_mes, fin_mes = _rango_mes(anio, mes)

    # --- COBROS: primero respetamos cuentas históricas ya generadas.
    facturas_qs = (
        Factura.objects
        .select_related("cliente", "contrato", "promocion")
        .filter(_filtro_fecha_real_cobro(anio, mes))
        .exclude(estado=Factura.ESTADO_ANULADA)
    )
    if ciudad:
        facturas_qs = facturas_qs.filter(cliente__ciudad__iexact=ciudad)
    facturas_mes = list(facturas_qs.order_by("fecha_cobro_desde", "fecha_vencimiento", "cliente__nombre", "id"))

    # Un reporte nunca mezcla esquemas incompatibles del mismo periodo. Si un
    # periodo nació como 1/1 y después apareció artificialmente una 2/2, se
    # conserva para planificación el esquema histórico que nació primero.
    periodos_mes = {(f.contrato_id, f.periodo_anio, f.periodo_mes) for f in facturas_mes}
    facturas_periodos = list(
        Factura.objects.select_related("cliente", "contrato", "promocion")
        .filter(
            Q(contrato_id__in={x[0] for x in periodos_mes}),
            Q(periodo_anio__in={x[1] for x in periodos_mes}),
            Q(periodo_mes__in={x[2] for x in periodos_mes}),
        )
        .exclude(estado=Factura.ESTADO_ANULADA)
    ) if periodos_mes else []
    por_periodo = {}
    for f in facturas_periodos:
        por_periodo.setdefault((f.contrato_id, f.periodo_anio, f.periodo_mes), []).append(f)
    ids_canonicos = {
        f.id
        for grupo in por_periodo.values()
        for f in esquema_historico_canonico(grupo)
    }
    facturas = [f for f in facturas_mes if f.id in ids_canonicos]
    claves_factura = {
        (f.contrato_id, f.periodo_anio, f.periodo_mes, f.cuota_numero)
        for f in facturas
    }
    cobros = [_fila_cobro_factura(f) for f in facturas]

    # Si todavía no se generó una cuenta, la proyectamos desde el contrato sin
    # escribir nada en la base. Se revisan meses de servicio cercanos porque un
    # contrato puede cobrar al mes siguiente.
    contratos_qs = Contrato.objects.filter(activo=True, precio_mensual__gt=0).select_related("cliente", "tecnico_designado")
    if ciudad:
        contratos_qs = contratos_qs.filter(cliente__ciudad__iexact=ciudad)
    contratos = list(contratos_qs)
    for contrato in contratos:
        for pa, pm in _meses_servicio_candidatos_para_pago(anio, mes, meses_atras=12):
            promo = valores_promocion(contrato, pa, pm)
            calendario = contrato.calendario_cobros(pa, pm)
            existentes_periodo = list(
                Factura.objects.filter(
                    contrato=contrato, periodo_anio=pa, periodo_mes=pm
                ).exclude(estado=Factura.ESTADO_ANULADA).order_by("creada_en", "id")
            )
            if existentes_periodo and calendario:
                esquema_historico = int(existentes_periodo[0].total_cuotas or 1)
                esquema_actual = int(calendario[0].get("total_cuotas") or 1)
                if esquema_historico != esquema_actual:
                    continue
            for cuota in calendario:
                fecha = cuota.get("fecha_cobro_desde") or cuota.get("fecha_vencimiento")
                if not fecha or fecha.year != anio or fecha.month != mes:
                    continue
                clave = (contrato.pk, pa, pm, cuota["cuota_numero"])
                if clave in claves_factura:
                    continue
                cobros.append(_fila_cobro_proyectado(contrato, cuota, promo))

    cobros.sort(key=lambda x: (x["fecha"], x["cliente"]))
    total_contractual = sum((x["contractual"] for x in cobros), Decimal("0.00"))
    total_descuentos = sum((x["descuento"] for x in cobros), Decimal("0.00"))
    total_neto = sum((x["neto"] for x in cobros), Decimal("0.00"))
    total_iva = sum((x["iva"] for x in cobros), Decimal("0.00"))
    total_cobrar = sum((x["valor"] for x in cobros), Decimal("0.00"))

    # --- PAGOS A TRABAJADORES: obligaciones existentes + programación faltante.
    obligaciones_qs = (
        ObligacionTrabajador.objects
        .select_related("trabajador__user", "contrato__cliente")
        .filter(fecha_pago_programada__range=(inicio_mes, fin_mes))
        .exclude(estado=ObligacionTrabajador.ESTADO_ANULADO)
    )
    if ciudad:
        obligaciones_qs = obligaciones_qs.filter(contrato__cliente__ciudad__iexact=ciudad)
    obligaciones = list(obligaciones_qs.order_by("fecha_pago_programada", "trabajador__user__first_name", "id"))
    claves_nomina = {(o.contrato_id, o.periodo_anio, o.periodo_mes) for o in obligaciones}
    pagos = [{
        "fecha": o.fecha_pago_programada,
        "trabajador": str(o.trabajador),
        "cliente": o.concepto_origen,
        "valor": o.valor_acordado,
    } for o in obligaciones]

    for contrato in contratos:
        if not contrato.tecnico_designado_id or not contrato.valor_tecnico_mensual or contrato.valor_tecnico_mensual <= 0:
            continue
        # Un trabajador con mensualidad fija no debe volver a proyectarse por
        # cada contrato; su obligación mensual única ya se gestiona aparte.
        if contrato.tecnico_designado.tipo_remuneracion == "mensual_fija":
            continue
        for pa, pm in _meses_servicio_candidatos_para_pago(anio, mes, meses_atras=12):
            fecha = _fecha_pago_programada_contrato(contrato, pa, pm)
            if fecha.year != anio or fecha.month != mes:
                continue
            periodo_inicio, periodo_fin = contrato.periodo_servicio(pa, pm)
            if contrato.fecha_inicio and periodo_fin <= contrato.fecha_inicio:
                continue
            clave = (contrato.pk, pa, pm)
            if clave in claves_nomina:
                continue
            pagos.append({
                "fecha": fecha,
                "trabajador": str(contrato.tecnico_designado),
                "cliente": contrato.cliente.nombre,
                "valor": contrato.valor_tecnico_mensual,
            })

    pagos.sort(key=lambda x: (x["fecha"], x["trabajador"], x["cliente"]))
    total_pagar = sum((x["valor"] for x in pagos), Decimal("0.00"))
    diferencia = total_cobrar - total_pagar

    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="planificacion_cobros_pagos_{anio}_{mes:02d}.pdf"'
    doc = SimpleDocTemplate(
        response, pagesize=landscape(A4), rightMargin=10*mm, leftMargin=10*mm,
        topMargin=24*mm, bottomMargin=16*mm,
        title=f"Planificación mensual de cobros y pagos · {nombre_mes} {anio}",
        author="JVAQUA",
    )
    estilos = getSampleStyleSheet()
    titulo = ParagraphStyle("RMTitle", parent=estilos["Title"], fontSize=16, leading=19, alignment=TA_CENTER)
    subtitulo = ParagraphStyle("RMSub", parent=estilos["Normal"], fontSize=9, leading=12, alignment=TA_CENTER, textColor=colors.HexColor("#64748b"))
    seccion = ParagraphStyle("RMSec", parent=estilos["Heading2"], fontSize=11, leading=14, textColor=colors.HexColor("#123b66"), spaceAfter=5)
    pequeno = ParagraphStyle("RMSmall", parent=estilos["BodyText"], fontSize=7.2, leading=9)
    elementos = [
        Paragraph("JVAQUA · Planificación mensual de cobros y pagos", titulo),
        Paragraph(f"{nombre_mes} {anio} · {ciudad if ciudad else 'Todas las ciudades'} · Control físico de planificación", subtitulo),
        Spacer(1, 4*mm),
    ]

    resumen = [
        [
            "BASE NETA", f"${total_neto:.2f}",
            "IVA", f"${total_iva:.2f}",
            "TOTAL A COBRAR", f"${total_cobrar:.2f}",
            "TOTAL A PAGAR", f"${total_pagar:.2f}",
            "DIFERENCIA", f"${diferencia:.2f}",
        ],
    ]
    t = Table(resumen, colWidths=[24*mm, 22*mm, 13*mm, 20*mm, 27*mm, 23*mm, 27*mm, 23*mm, 22*mm, 23*mm])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#eef4fb")),
        ("TEXTCOLOR", (0,0), (-1,-1), colors.HexColor("#123b66")),
        ("FONTNAME", (0,0), (-1,-1), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 7.5),
        ("ALIGN", (1,0), (1,0), "RIGHT"), ("ALIGN", (3,0), (3,0), "RIGHT"),
        ("ALIGN", (5,0), (5,0), "RIGHT"), ("ALIGN", (7,0), (7,0), "RIGHT"), ("ALIGN", (9,0), (9,0), "RIGHT"),
        ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#cbd5e1")),
        ("PADDING", (0,0), (-1,-1), 6),
    ]))
    elementos += [t, Spacer(1, 5*mm)]

    elementos.append(Paragraph(f"COBROS DE CONTRATOS · {len(cobros)} registros", seccion))
    datos_c = [["✓", "Fecha", "Cliente", "Detalle / promoción", "Contractual", "Desc.", "Neto", "IVA", "Total"]]
    for x in cobros:
        detalle = x["detalle"] + (f" · {x['promocion']}" if x["promocion"] else "")
        datos_c.append([
            "☐", x["fecha"].strftime("%d/%m/%Y"), Paragraph(x["cliente"], pequeno),
            Paragraph(detalle, pequeno), f"${x['contractual']:.2f}", f"${x['descuento']:.2f}",
            f"${x['neto']:.2f}", f"${x['iva']:.2f}", f"${x['valor']:.2f}"
        ])
    if len(datos_c) == 1:
        datos_c.append(["", "", "Sin cobros programados", "", "", "", "", "", ""])
    tc = Table(datos_c, repeatRows=1, colWidths=[7*mm, 20*mm, 43*mm, 57*mm, 24*mm, 21*mm, 22*mm, 20*mm, 23*mm])
    tc.setStyle(TableStyle([
        ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#123b66")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
        ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),7),
        ("GRID",(0,0),(-1,-1),.25,colors.HexColor("#cbd5e1")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
        ("ALIGN",(4,1),(-1,-1),"RIGHT"),("PADDING",(0,0),(-1,-1),4),
    ]))
    elementos += [tc, Spacer(1, 2*mm)]
    elementos.append(Paragraph(
        f"Valor contractual base: ${total_contractual:.2f} · Descuentos/promociones: ${total_descuentos:.2f} · Base neta: ${total_neto:.2f} · IVA: ${total_iva:.2f} · Total a cobrar: ${total_cobrar:.2f}",
        pequeno
    ))
    elementos += [Spacer(1, 5*mm), Paragraph(f"PAGOS A TRABAJADORES · {len(pagos)} registros", seccion)]

    datos_p = [["✓", "Fecha", "Trabajador", "Contrato / cliente", "Pagar"]]
    for x in pagos:
        datos_p.append([
            "☐", x["fecha"].strftime("%d/%m/%Y"), Paragraph(x["trabajador"], pequeno),
            Paragraph(x["cliente"], pequeno), f"${x['valor']:.2f}"
        ])
    if len(datos_p) == 1:
        datos_p.append(["", "", "Sin pagos programados", "", ""])
    tp = Table(datos_p, repeatRows=1, colWidths=[10*mm, 28*mm, 62*mm, 120*mm, 28*mm])
    tp.setStyle(TableStyle([
        ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#123b66")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
        ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),7.2),
        ("GRID",(0,0),(-1,-1),.25,colors.HexColor("#cbd5e1")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
        ("ALIGN",(4,1),(4,-1),"RIGHT"),("PADDING",(0,0),(-1,-1),4),
    ]))
    elementos += [tp, Spacer(1, 3*mm), Paragraph(
        "Este documento muestra lo programado para el mes, independientemente de si ya fue cobrado o pagado en el sistema. "
        "La casilla de verificación está destinada al control físico/manual.",
        pequeno
    )]
    doc.build(elementos, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    return response

@login_required
def movimientos_financieros_pdf(request):
    """Libro mensual de caja: únicamente movimientos reales registrados."""
    if not _es_admin(request.user):
        return _denegado(request)
    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year); mes = int(request.GET.get("mes") or hoy.month)
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month
    inicio, fin = _rango_mes(anio, mes)
    ingresos = list(Ingreso.objects.filter(fecha__range=(inicio, fin)).exclude(estado=Ingreso.ESTADO_ANULADO).select_related("cliente", "contrato").order_by("fecha", "id"))
    egresos = list(Egreso.objects.filter(fecha__range=(inicio, fin)).exclude(estado=Egreso.ESTADO_ANULADO).order_by("fecha", "id"))
    filas = []
    for i in ingresos:
        filas.append((i.fecha, "INGRESO", i.concepto, str(i.cliente) if i.cliente_id else "—", i.get_estado_display(), Decimal(i.monto_pagado or 0)))
    for e in egresos:
        filas.append((e.fecha, "EGRESO", e.concepto or e.get_categoria_display(), e.proveedor or "—", e.get_estado_display(), Decimal(e.monto_pagado or 0)))
    filas.sort(key=lambda x: (x[0], x[1], x[2]))
    total_i = sum((x.monto_pagado for x in ingresos), Decimal("0.00"))
    total_e = sum((x.monto_pagado for x in egresos), Decimal("0.00"))
    return _pdf_response(
        f"movimientos_financieros_{anio}_{mes:02d}.pdf", "JVAQUA · Movimientos financieros",
        f"{dict(MESES).get(mes, mes)} {anio} · Caja real registrada",
        [(f.strftime("%d/%m/%Y"), t, c, tercero, estado, f"${m:.2f}") for f,t,c,tercero,estado,m in filas],
        ["Fecha", "Tipo", "Concepto", "Cliente / proveedor", "Estado", "Valor real"],
        [("Ingresos cobrados", f"${total_i:.2f}"), ("Egresos pagados", f"${total_e:.2f}"), ("Resultado de caja", f"${(total_i-total_e):.2f}")],
        landscape_mode=True,
    )


@login_required
def cartera_mensual_pdf(request):
    if not _es_admin(request.user):
        return _denegado(request)
    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year); mes = int(request.GET.get("mes") or hoy.month)
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month
    facturas = list(Factura.objects.filter(_filtro_fecha_real_cobro(anio, mes)).select_related("cliente", "contrato").prefetch_related("pagos").order_by("fecha_cobro_desde", "fecha_vencimiento", "cliente__nombre", "id"))
    filas = []
    for f in facturas:
        filas.append((f.numero, f.cliente.nombre, f.periodo_servicio_label, f.fecha_real_cobro.strftime("%d/%m/%Y") if f.fecha_real_cobro else "—", f.fecha_vencimiento.strftime("%d/%m/%Y"), f"${f.total_cobro:.2f}", f"${f.monto_pagado:.2f}", f"${f.saldo:.2f}", f.estado_gestion_label))
    activas = [f for f in facturas if f.estado != Factura.ESTADO_ANULADA]
    return _pdf_response(
        f"cartera_{anio}_{mes:02d}.pdf", "JVAQUA · Cartera mensual", f"{dict(MESES).get(mes, mes)} {anio} · Registro de cuentas por cobrar",
        filas, ["Factura", "Cliente", "Periodo", "Cobro", "Vence", "Total", "Cobrado", "Saldo", "Estado"],
        [("Total documentado", f"${sum((f.total_cobro for f in activas), Decimal('0.00')):.2f}"), ("Total cobrado", f"${sum((f.monto_pagado for f in activas), Decimal('0.00')):.2f}"), ("Saldo", f"${sum((f.saldo for f in activas), Decimal('0.00')):.2f}")], landscape_mode=True,
    )


@login_required
def nomina_mensual_pdf(request):
    if not _es_admin(request.user):
        return _denegado(request)
    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year); mes = int(request.GET.get("mes") or hoy.month)
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month
    obligaciones = list(ObligacionTrabajador.objects.filter(periodo_anio=anio, periodo_mes=mes).select_related("trabajador__user", "contrato__cliente").prefetch_related("pagos").order_by("trabajador__user__first_name", "id"))
    filas = [(str(o.trabajador), o.concepto_origen, o.periodo_servicio_label, o.fecha_pago_programada.strftime("%d/%m/%Y"), f"${o.valor_acordado:.2f}", f"${o.monto_pagado:.2f}", f"${o.saldo:.2f}", o.get_estado_display()) for o in obligaciones]
    activas = [o for o in obligaciones if o.estado != ObligacionTrabajador.ESTADO_ANULADO]
    return _pdf_response(
        f"nomina_{anio}_{mes:02d}.pdf", "JVAQUA · Nómina mensual", f"{dict(MESES).get(mes, mes)} {anio} · Registro consolidado",
        filas, ["Trabajador", "Origen", "Periodo", "Fecha pago", "Generado", "Pagado", "Saldo", "Estado"],
        [("Nómina generada", f"${sum((o.valor_acordado for o in activas), Decimal('0.00')):.2f}"), ("Pagado", f"${sum((o.monto_pagado for o in activas), Decimal('0.00')):.2f}"), ("Pendiente", f"${sum((o.saldo for o in activas), Decimal('0.00')):.2f}")], landscape_mode=True,
    )


@login_required
def contratos_financieros_pdf(request):
    if not _es_admin(request.user):
        return _denegado(request)
    contratos = list(Contrato.objects.filter(activo=True).select_related("cliente", "tecnico_designado__user").order_by("cliente__nombre", "id"))
    filas = []
    base = Decimal("0.00"); iva = Decimal("0.00")
    for c in contratos:
        base += Decimal(c.precio_mensual or 0); iva += Decimal(c.iva_mensual or 0)
        filas.append((c.id, c.cliente.nombre, c.cliente.ciudad or "—", c.forma_pago_completa(), c.get_programacion_cobro_display() if c.programacion_cobro else "—", f"${c.precio_mensual:.2f}", f"${c.iva_mensual:.2f}", f"${c.precio_mensual_total:.2f}", c.fecha_inicio.strftime("%d/%m/%Y"), c.fecha_fin_contrato.strftime("%d/%m/%Y") if c.fecha_fin_contrato else "Indefinido"))
    return _pdf_response(
        "contratos_financieros_activos.pdf", "JVAQUA · Contratos activos", "Registro financiero contractual vigente",
        filas, ["ID", "Cliente", "Ciudad", "Condición", "Cobro", "Base mensual", "IVA", "Total", "Inicio", "Fin"],
        [("Contratos activos", len(contratos)), ("Ingreso mensual sin IVA", f"${base:.2f}"), ("IVA mensual", f"${iva:.2f}"), ("Ingreso mensual con IVA", f"${(base+iva):.2f}")], landscape_mode=True,
    )

@login_required
def cliente_estado_cuenta_pdf(request, cliente_pk):
    if not _es_admin(request.user):
        return _denegado(request)
    cliente = get_object_or_404(Cliente, pk=cliente_pk)
    hoy = timezone.localdate()
    facturas = list(
        Factura.objects.filter(cliente=cliente)
        .prefetch_related("pagos")
        .order_by("-fecha_cobro_desde", "-fecha_vencimiento", "-id")
    )
    filas = [
        (
            f.numero,
            f.periodo_servicio_label,
            f.fecha_real_cobro.strftime("%d/%m/%Y") if f.fecha_real_cobro else "—",
            f.fecha_vencimiento.strftime("%d/%m/%Y"),
            f"${f.total_cobro:.2f}",
            f"${f.monto_pagado:.2f}",
            f"${f.saldo:.2f}",
            f.estado_gestion_label,
        )
        for f in facturas
    ]
    activas = [f for f in facturas if f.estado != Factura.ESTADO_ANULADA]
    exigibles = [
        f for f in activas
        if f.saldo > 0 and f.fecha_real_cobro and f.fecha_real_cobro <= hoy
    ]
    futuras = [
        f for f in activas
        if f.saldo > 0 and f.fecha_real_cobro and f.fecha_real_cobro > hoy
    ]
    resumen = [
        ("Cliente", cliente.nombre),
        ("Teléfono", cliente.telefono or "—"),
        ("Total histórico/documentado", f"${sum((f.total_cobro for f in activas), Decimal('0')):.2f}"),
        ("Total cobrado", f"${sum((f.monto_pagado for f in activas), Decimal('0')):.2f}"),
        ("Saldo exigible hoy", f"${sum((f.saldo for f in exigibles), Decimal('0')):.2f}"),
        ("Programado a futuro", f"${sum((f.saldo for f in futuras), Decimal('0')):.2f}"),
    ]
    return _pdf_response(
        f"estado-cuenta-{slugify(cliente.nombre)}.pdf",
        "JVAQUA · Estado de cuenta",
        "Historial financiero del cliente",
        filas,
        ["Factura", "Periodo servicio", "Cobro desde", "Vence", "Total", "Cobrado", "Saldo", "Estado"],
        resumen,
        landscape_mode=True,
    )


@login_required
def pago_factura_comprobante_pdf(request, pago_pk):
    if not _es_admin(request.user): return _denegado(request)
    pago=get_object_or_404(PagoFactura.objects.select_related("factura__cliente", "factura__contrato"), pk=pago_pk)
    f=pago.factura
    resumen=[("Comprobante", f"REC-{pago.pk:06d}"),("Cliente", f.cliente.nombre),("Factura", f.numero),("Periodo", f.periodo_label),("Fecha", pago.fecha.strftime("%d/%m/%Y")),("Forma de pago", pago.get_metodo_pago_display()),("Referencia", pago.referencia or "—"),("Valor recibido", f"${pago.monto:.2f}"),("Saldo actual", f"${f.saldo:.2f}")]
    return _pdf_response(f"recibo-{pago.pk:06d}.pdf", "JVAQUA · Comprobante de pago", "Cobro de servicio de mantenimiento", [], ["Detalle"], resumen)


@login_required
def pago_trabajador_comprobante_pdf(request, pago_pk):
    if not _es_admin(request.user): return _denegado(request)
    pago=get_object_or_404(PagoTrabajador.objects.select_related("obligacion__trabajador", "obligacion__contrato__cliente"), pk=pago_pk)
    o=pago.obligacion
    resumen=[("Comprobante", f"PAG-{pago.pk:06d}"),("Trabajador", str(o.trabajador)),("Origen", o.concepto_origen),("Periodo", o.periodo_label),("Fecha", pago.fecha.strftime("%d/%m/%Y")),("Forma de pago", pago.get_metodo_pago_display()),("Referencia", pago.referencia or "—"),("Valor pagado", f"${pago.monto:.2f}"),("Saldo actual", f"${o.saldo:.2f}")]
    return _pdf_response(f"pago-trabajador-{pago.pk:06d}.pdf", "JVAQUA · Comprobante de pago", "Pago operativo a trabajador", [], ["Detalle"], resumen)


@login_required
def calendario_financiero(request):
    if not _es_admin(request.user): return _denegado(request)
    hoy=timezone.localdate()
    try:
        anio=int(request.GET.get("anio", hoy.year)); mes=int(request.GET.get("mes", hoy.month)); assert 1 <= mes <= 12
    except Exception: anio,mes=hoy.year,hoy.month
    inicio,fin=_rango_mes(anio,mes)
    eventos=[]
    for f in Factura.objects.filter(_filtro_fecha_real_cobro(anio, mes)).exclude(estado=Factura.ESTADO_ANULADA).select_related("cliente"):
        detalle = f.cliente.nombre
        if f.fecha_real_cobro and f.fecha_vencimiento != f.fecha_real_cobro:
            detalle += f" · vence {f.fecha_vencimiento:%d/%m/%Y}"
        eventos.append({"fecha":f.fecha_real_cobro,"tipo":"Cobro programado","detalle":detalle,"valor":f.saldo,"estado":f.estado_gestion})
    for o in ObligacionTrabajador.objects.filter(fecha_pago_programada__range=(inicio,fin)).exclude(estado=ObligacionTrabajador.ESTADO_ANULADO).select_related("trabajador","contrato__cliente"):
        eventos.append({"fecha":o.fecha_pago_programada,"tipo":"Pago a trabajador","detalle":f"{o.trabajador} · {o.concepto_origen}","valor":o.saldo,"estado":o.estado})
    for i in Ingreso.objects.filter(fecha__range=(inicio,fin)).exclude(estado=Ingreso.ESTADO_ANULADO): eventos.append({"fecha":i.fecha,"tipo":"Ingreso realizado","detalle":i.concepto,"valor":i.monto_pagado,"estado":"pagado"})
    for e in Egreso.objects.filter(fecha__range=(inicio,fin)).exclude(estado=Egreso.ESTADO_ANULADO): eventos.append({"fecha":e.fecha,"tipo":"Egreso realizado","detalle":e.concepto,"valor":e.monto_pagado,"estado":"pagado"})
    eventos.sort(key=lambda x:(x["fecha"],x["tipo"],x["detalle"]))
    return render(request,"finanzas/calendario.html",{"eventos":eventos,"anio":anio,"mes":mes,"meses":MESES,"es_admin":True})

@login_required
def comprobantes_servicio_lista(request):
    if not _es_admin(request.user): return _denegado(request)
    return render(request, "finanzas/comprobantes_servicio_lista.html", {"comprobantes": ComprobanteServicio.objects.prefetch_related("detalles").all()})

@login_required
def comprobante_servicio_nuevo(request):
    if not _es_admin(request.user): return _denegado(request)
    if request.method == "POST":
        nombre=(request.POST.get("cliente_nombre") or "").strip()
        descs=request.POST.getlist("descripcion[]"); cants=request.POST.getlist("cantidad[]"); precios=request.POST.getlist("precio_unitario[]")
        if not nombre or not any(x.strip() for x in descs):
            messages.error(request,"Ingresa el cliente y al menos un detalle.")
        else:
            try: fecha=datetime.strptime(request.POST.get("fecha"),"%Y-%m-%d").date()
            except Exception: fecha=timezone.localdate()
            with transaction.atomic():
                c=ComprobanteServicio.objects.create(fecha=fecha,cliente_nombre=nombre,cliente_identificacion=(request.POST.get("cliente_identificacion") or "").strip(),cliente_direccion=(request.POST.get("cliente_direccion") or "").strip(),cliente_telefono=(request.POST.get("cliente_telefono") or "").strip(),cliente_email=(request.POST.get("cliente_email") or "").strip(),forma_pago=(request.POST.get("forma_pago") or "").strip(),observaciones=(request.POST.get("observaciones") or "").strip(),descuento=Decimal((request.POST.get("descuento") or "0").replace(",",".")),creado_por=request.user)
                for d,q,p in zip(descs,cants,precios):
                    if d.strip(): DetalleComprobanteServicio.objects.create(comprobante=c,descripcion=d.strip(),cantidad=Decimal((q or "1").replace(",",".")),precio_unitario=Decimal((p or "0").replace(",",".")))
            return redirect("finanzas_comprobante_servicio_detalle",pk=c.pk)
    return render(request,"finanzas/comprobante_servicio_form.html",{"hoy":timezone.localdate()})

@login_required
def comprobante_servicio_detalle(request,pk):
    if not _es_admin(request.user): return _denegado(request)
    return render(request,"finanzas/comprobante_servicio_detalle.html",{"comprobante":get_object_or_404(ComprobanteServicio.objects.prefetch_related("detalles"),pk=pk)})

@login_required
@require_POST
def comprobante_servicio_anular(request,pk):
    if not _es_admin(request.user): return _denegado(request)
    c=get_object_or_404(ComprobanteServicio,pk=pk); c.estado=ComprobanteServicio.ESTADO_ANULADO; c.anulado_en=timezone.now(); c.save(update_fields=["estado","anulado_en"])
    return redirect("finanzas_comprobante_servicio_detalle",pk=pk)

@login_required
def comprobante_servicio_pdf(request,pk):
    if not _es_admin(request.user):
        return _denegado(request)

    c = get_object_or_404(
        ComprobanteServicio.objects.prefetch_related("detalles"),
        pk=pk,
    )

    def dinero(valor):
        valor = Decimal(valor or 0)
        return f"${valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

    def cantidad(valor):
        valor = Decimal(valor or 0)
        if valor == valor.to_integral():
            return str(int(valor))
        return f"{valor:.2f}".replace(".", ",")

    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{c.numero_formateado}.pdf"'

    doc = SimpleDocTemplate(
        response,
        pagesize=A4,
        rightMargin=13*mm,
        leftMargin=13*mm,
        topMargin=24*mm,
        bottomMargin=13*mm,
        title=f"Comprobante de Servicio {c.numero_formateado}",
        author="JVAQUA",
    )

    doc.jvaqua_skip_header = True

    styles = getSampleStyleSheet()
    azul = colors.HexColor("#123B66")
    azul_claro = colors.HexColor("#EAF2F8")
    celeste = colors.HexColor("#0B8FD3")
    gris = colors.HexColor("#64748B")
    gris_claro = colors.HexColor("#E2E8F0")
    fondo = colors.HexColor("#F8FAFC")
    rojo = colors.HexColor("#B42318")

    marca = ParagraphStyle(
        "CSMarca", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=22, leading=24, textColor=azul, spaceAfter=0
    )
    slogan = ParagraphStyle(
        "CSSlogan", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=7.5, leading=10, textColor=gris
    )
    titulo = ParagraphStyle(
        "CSTitulo", parent=styles["Heading1"], fontName="Helvetica-Bold",
        fontSize=15.5, leading=18, textColor=azul, alignment=TA_RIGHT, spaceAfter=2
    )
    numero = ParagraphStyle(
        "CSNumero", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=10, leading=13, textColor=celeste, alignment=TA_RIGHT
    )
    label = ParagraphStyle(
        "CSLabel", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=7.2, leading=9, textColor=gris
    )
    value = ParagraphStyle(
        "CSValue", parent=styles["Normal"], fontName="Helvetica",
        fontSize=8.2, leading=11, textColor=colors.HexColor("#172033")
    )
    value_bold = ParagraphStyle(
        "CSValueBold", parent=value, fontName="Helvetica-Bold"
    )
    small = ParagraphStyle(
        "CSSmall", parent=styles["Normal"], fontSize=7.2, leading=9.5,
        textColor=gris
    )
    warning = ParagraphStyle(
        "CSWarning", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=7.2, leading=9.5, alignment=TA_CENTER, textColor=rojo
    )
    section = ParagraphStyle(
        "CSSection", parent=styles["Heading2"], fontName="Helvetica-Bold",
        fontSize=8.5, leading=11, textColor=azul, spaceAfter=4
    )

    story = []

    # Cabecera corporativa con el logotipo oficial de JVAQUA.
    logo_path = settings.BASE_DIR / "finanzas" / "static" / "finanzas" / "img" / "jvaqua_logo.png"
    if logo_path.exists():
        logo = Image(str(logo_path), width=38*mm, height=38*mm)
        logo.hAlign = "LEFT"
        izquierda = [
            logo,
            Spacer(1, 1.2*mm),
            Paragraph("POOL MAINTENANCE", slogan),
            Paragraph("Mantenimiento y soluciones técnicas para piscinas", small),
        ]
    else:
        izquierda = [
            Paragraph("JVAQUA", marca),
            Paragraph("POOL MAINTENANCE", slogan),
            Spacer(1, 1.5*mm),
            Paragraph("Mantenimiento y soluciones técnicas para piscinas", small),
        ]
    derecha = [
        Paragraph("COMPROBANTE DE SERVICIO", titulo),
        Paragraph(c.numero_formateado, numero),
        Spacer(1, 1.5*mm),
        Paragraph(f"Fecha de emisión: <b>{c.fecha.strftime('%d/%m/%Y')}</b>", small),
    ]
    header = Table([[izquierda, derecha]], colWidths=[92*mm, 89*mm], rowHeights=[42*mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 0),
        ("RIGHTPADDING", (0,0), (-1,-1), 0),
        ("TOPPADDING", (0,0), (-1,-1), 0),
        ("BOTTOMPADDING", (0,0), (-1,-1), 0),
    ]))
    story += [header, Spacer(1, 3*mm)]

    aviso = Table(
        [[Paragraph("DOCUMENTO SIN VALIDEZ TRIBUTARIA - NO AUTORIZADO POR EL SRI", warning)]],
        colWidths=[181*mm],
    )
    aviso.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#FFF4F2")),
        ("BOX", (0,0), (-1,-1), 0.45, colors.HexColor("#FDA29B")),
        ("TOPPADDING", (0,0), (-1,-1), 4),
        ("BOTTOMPADDING", (0,0), (-1,-1), 4),
    ]))
    story += [aviso, Spacer(1, 5*mm)]

    # Datos del cliente: dirección en fila completa para evitar solapamientos.
    story.append(Paragraph("DATOS DEL CLIENTE", section))
    cliente = [
        [
            Paragraph("CLIENTE / RAZÓN SOCIAL", label),
            Paragraph(c.cliente_nombre or "—", value_bold),
            Paragraph("IDENTIFICACIÓN", label),
            Paragraph(c.cliente_identificacion or "—", value),
        ],
        [
            Paragraph("DIRECCIÓN", label),
            Paragraph(c.cliente_direccion or "—", value),
            "",
            "",
        ],
        [
            Paragraph("TELÉFONO", label),
            Paragraph(c.cliente_telefono or "—", value),
            Paragraph("CORREO", label),
            Paragraph(c.cliente_email or "—", value),
        ],
        [
            Paragraph("FORMA DE PAGO", label),
            Paragraph(c.forma_pago or "—", value),
            Paragraph("ESTADO", label),
            Paragraph(c.get_estado_display(), value_bold),
        ],
    ]
    ct = Table(cliente, colWidths=[32*mm, 59*mm, 25*mm, 65*mm])
    ct.setStyle(TableStyle([
        ("SPAN", (1,1), (3,1)),
        ("BACKGROUND", (0,0), (-1,-1), fondo),
        ("GRID", (0,0), (-1,-1), 0.35, gris_claro),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 6),
        ("RIGHTPADDING", (0,0), (-1,-1), 6),
        ("TOPPADDING", (0,0), (-1,-1), 5),
        ("BOTTOMPADDING", (0,0), (-1,-1), 5),
    ]))
    story += [ct, Spacer(1, 6*mm)]

    story.append(Paragraph("DETALLE DEL SERVICIO", section))
    data = [[
        Paragraph("CANT.", label),
        Paragraph("DESCRIPCIÓN", label),
        Paragraph("P. UNITARIO", label),
        Paragraph("TOTAL", label),
    ]]
    for d in c.detalles.all():
        data.append([
            cantidad(d.cantidad),
            Paragraph(d.descripcion, value),
            dinero(d.precio_unitario),
            dinero(d.total),
        ])

    detalle = Table(
        data,
        repeatRows=1,
        colWidths=[18*mm, 107*mm, 28*mm, 28*mm],
    )
    detalle.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), azul),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("GRID", (0,0), (-1,-1), 0.35, gris_claro),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("ALIGN", (0,1), (0,-1), "CENTER"),
        ("ALIGN", (2,1), (-1,-1), "RIGHT"),
        ("LEFTPADDING", (0,0), (-1,-1), 6),
        ("RIGHTPADDING", (0,0), (-1,-1), 6),
        ("TOPPADDING", (0,0), (-1,-1), 6),
        ("BOTTOMPADDING", (0,0), (-1,-1), 6),
    ]))
    story += [detalle, Spacer(1, 4*mm)]

    # Totales compactos. El descuento se muestra solo cuando existe.
    totales = [["SUBTOTAL", dinero(c.subtotal)]]
    if (c.descuento or Decimal("0.00")) > 0:
        totales.append(["DESCUENTO", f"- {dinero(c.descuento)}"])
    totales.append(["TOTAL", dinero(c.total)])

    tt = Table(totales, colWidths=[43*mm, 32*mm], hAlign="RIGHT")
    estilo_totales = [
        ("GRID", (0,0), (-1,-1), 0.35, gris_claro),
        ("FONTNAME", (0,0), (0,-1), "Helvetica-Bold"),
        ("ALIGN", (1,0), (1,-1), "RIGHT"),
        ("LEFTPADDING", (0,0), (-1,-1), 7),
        ("RIGHTPADDING", (0,0), (-1,-1), 7),
        ("TOPPADDING", (0,0), (-1,-1), 6),
        ("BOTTOMPADDING", (0,0), (-1,-1), 6),
    ]
    ultima = len(totales) - 1
    estilo_totales += [
        ("BACKGROUND", (0,ultima), (-1,ultima), azul_claro),
        ("TEXTCOLOR", (0,ultima), (-1,ultima), azul),
        ("FONTNAME", (0,ultima), (-1,ultima), "Helvetica-Bold"),
        ("FONTSIZE", (0,ultima), (-1,ultima), 10),
    ]
    tt.setStyle(TableStyle(estilo_totales))
    story += [tt]

    if c.observaciones:
        story += [
            Spacer(1, 6*mm),
            Paragraph("OBSERVACIONES", section),
            Table(
                [[Paragraph(c.observaciones, value)]],
                colWidths=[181*mm],
                style=TableStyle([
                    ("BACKGROUND", (0,0), (-1,-1), fondo),
                    ("BOX", (0,0), (-1,-1), 0.35, gris_claro),
                    ("LEFTPADDING", (0,0), (-1,-1), 7),
                    ("RIGHTPADDING", (0,0), (-1,-1), 7),
                    ("TOPPADDING", (0,0), (-1,-1), 7),
                    ("BOTTOMPADDING", (0,0), (-1,-1), 7),
                ]),
            ),
        ]

    if c.estado == ComprobanteServicio.ESTADO_ANULADO:
        story += [
            Spacer(1, 7*mm),
            Table(
                [[Paragraph("DOCUMENTO ANULADO", ParagraphStyle(
                    "CSAnulado", parent=warning, fontSize=13, leading=16
                ))]],
                colWidths=[181*mm],
                style=TableStyle([
                    ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#FFF4F2")),
                    ("BOX", (0,0), (-1,-1), 0.7, rojo),
                    ("TOPPADDING", (0,0), (-1,-1), 7),
                    ("BOTTOMPADDING", (0,0), (-1,-1), 7),
                ]),
            ),
        ]

    story += [
        Spacer(1, 12*mm),
        HRFlowable(width="100%", thickness=0.5, color=gris_claro),
        Spacer(1, 2.5*mm),
        Paragraph(
            "Documento informativo emitido por JVAQUA como respaldo del servicio. "
            "No constituye factura, nota de venta ni comprobante tributario.",
            ParagraphStyle("CSFooter", parent=small, alignment=TA_CENTER, fontSize=6.8),
        ),
    ]

    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    return response



def _clasificar_ingreso_rentabilidad(ingreso):
    texto = (ingreso.concepto or "").lower()
    if "venta de insumo" in texto or "venta insumo" in texto:
        return "Ventas de insumos"
    if ingreso.contrato_id:
        try:
            factura = ingreso.pago_factura.factura
            if getattr(factura, "mantenimiento_id", None):
                return "Cobros por visita"
        except Exception:
            pass
        if "visita" in texto:
            return "Visitas / servicios por visita"
        return "Contratos de mantenimiento"
    if "visita" in texto:
        return "Visitas extras"
    return "Otros ingresos"


def _money(valor):
    return f"${Decimal(valor or 0):,.2f}"


@login_required
def rentabilidad_pdf(request):
    """Informe integral de rentabilidad real y costos atribuibles del periodo."""
    if not _es_admin(request.user):
        return _denegado(request)

    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio", hoy.year))
        mes = int(request.GET.get("mes", hoy.month))
        if mes < 1 or mes > 12:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month
    inicio, fin = _rango_mes(anio, mes)

    from mantenimientos.models import UsoInsumo

    ingresos = list(
        Ingreso.objects.filter(fecha__range=(inicio, fin))
        .exclude(estado=Ingreso.ESTADO_ANULADO)
        .select_related("cliente", "contrato")
        .order_by("fecha", "id")
    )
    egresos = list(
        Egreso.objects.filter(fecha__range=(inicio, fin), aprobado=True)
        .exclude(estado=Egreso.ESTADO_ANULADO)
        .order_by("fecha", "id")
    )

    # Caja real: solo lo efectivamente cobrado/pagado registrado en el periodo.
    ingresos_reales = sum((Decimal(x.monto_pagado or 0) for x in ingresos), Decimal("0.00"))
    egresos_reales = sum((Decimal(x.monto_pagado or 0) for x in egresos), Decimal("0.00"))
    utilidad_real = ingresos_reales - egresos_reales

    ingresos_devengados = sum((Decimal(x.total or 0) for x in ingresos), Decimal("0.00"))
    egresos_devengados = sum((Decimal(x.total or 0) for x in egresos), Decimal("0.00"))
    pendientes_cobro = sum((Decimal(x.saldo or 0) for x in ingresos), Decimal("0.00"))
    pendientes_pago = sum((Decimal(x.saldo or 0) for x in egresos), Decimal("0.00"))

    por_ingreso = {}
    for x in ingresos:
        cat = _clasificar_ingreso_rentabilidad(x)
        por_ingreso[cat] = por_ingreso.get(cat, Decimal("0.00")) + Decimal(x.monto_pagado or 0)
    labels_egreso = dict(Egreso.CATEGORIA_CHOICES)
    por_egreso = {}
    for x in egresos:
        cat = labels_egreso.get(x.categoria, x.categoria or "Otros gastos")
        por_egreso[cat] = por_egreso.get(cat, Decimal("0.00")) + Decimal(x.monto_pagado or 0)

    # Costos operativos imputados a contratos. No se vuelven a restar de caja:
    # la compra de inventario ya constituye el egreso empresarial.
    usos = list(
        UsoInsumo.objects.filter(mantenimiento__fecha__range=(inicio, fin), mantenimiento__estado="realizado")
        .select_related("mantenimiento__contrato__cliente", "insumo")
    )
    consumo_por_contrato = {}
    consumo_sitio = Decimal("0.00")
    consumo_trabajador = Decimal("0.00")
    consumo_cliente = Decimal("0.00")
    for uso in usos:
        costo = Decimal(uso.costo_total or 0)
        cid = uso.mantenimiento.contrato_id
        consumo_por_contrato[cid] = consumo_por_contrato.get(cid, Decimal("0.00")) + costo
        if uso.origen_inventario == "contrato":
            consumo_sitio += costo
        elif uso.origen_inventario == "trabajador":
            consumo_trabajador += costo
        else:
            consumo_cliente += costo

    ingresos_contrato = {}
    for x in ingresos:
        if x.contrato_id:
            ingresos_contrato[x.contrato_id] = ingresos_contrato.get(x.contrato_id, Decimal("0.00")) + Decimal(x.monto_pagado or 0)

    pagos_trabajador_contrato = {}
    pagos_trabajador = (
        PagoTrabajador.objects.filter(fecha__range=(inicio, fin), activo=True, obligacion__contrato__isnull=False)
        .select_related("obligacion__contrato__cliente")
    )
    for pago in pagos_trabajador:
        cid = pago.obligacion.contrato_id
        pagos_trabajador_contrato[cid] = pagos_trabajador_contrato.get(cid, Decimal("0.00")) + Decimal(pago.monto or 0)

    contratos_ids = set(ingresos_contrato) | set(pagos_trabajador_contrato) | set(consumo_por_contrato)
    contratos = {c.id: c for c in Contrato.objects.filter(id__in=contratos_ids).select_related("cliente")}
    filas_contratos = []
    for cid in contratos_ids:
        contrato = contratos.get(cid)
        if not contrato:
            continue
        ingreso = ingresos_contrato.get(cid, Decimal("0.00"))
        mano = pagos_trabajador_contrato.get(cid, Decimal("0.00"))
        insumos = consumo_por_contrato.get(cid, Decimal("0.00"))
        margen = ingreso - mano - insumos
        filas_contratos.append((str(contrato.cliente), ingreso, mano, insumos, margen))
    filas_contratos.sort(key=lambda r: r[4], reverse=True)

    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="rentabilidad_{anio}_{mes:02d}.pdf"'
    doc = SimpleDocTemplate(response, pagesize=landscape(A4), rightMargin=12*mm, leftMargin=12*mm, topMargin=24*mm, bottomMargin=12*mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("RentTitle", parent=styles["Title"], fontSize=18, alignment=TA_CENTER)
    sub = ParagraphStyle("RentSub", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#5b6472"), alignment=TA_CENTER)
    h2 = ParagraphStyle("RentH2", parent=styles["Heading2"], fontSize=12, spaceBefore=7, spaceAfter=4, textColor=colors.HexColor("#123b66"))
    body = ParagraphStyle("RentBody", parent=styles["BodyText"], fontSize=7.5, leading=9.5)

    story = [
        Paragraph("JVAQUA · Informe integral de rentabilidad", title),
        Paragraph(f"{dict(MESES).get(mes, mes)} {anio} · Caja real, obligaciones y rentabilidad por contrato", sub),
        Spacer(1, 5*mm),
    ]

    resumen = [
        ["Ingresos cobrados", _money(ingresos_reales), "Egresos pagados", _money(egresos_reales), "UTILIDAD REAL", _money(utilidad_real)],
        ["Ingresos registrados", _money(ingresos_devengados), "Egresos registrados", _money(egresos_devengados), "Margen de caja", f"{((utilidad_real / ingresos_reales) * 100 if ingresos_reales else 0):.1f}%"],
        ["Pendiente de cobrar", _money(pendientes_cobro), "Pendiente de pagar", _money(pendientes_pago), "Resultado devengado", _money(ingresos_devengados-egresos_devengados)],
    ]
    t = Table(resumen, colWidths=[34*mm, 28*mm, 34*mm, 28*mm, 34*mm, 30*mm])
    t.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#eef4fb")), ("GRID", (0,0), (-1,-1), .25, colors.HexColor("#cbd5e1")), ("FONTNAME", (0,0), (-1,-1), "Helvetica"), ("FONTSIZE", (0,0), (-1,-1), 8), ("FONTNAME", (4,0), (5,0), "Helvetica-Bold"), ("ALIGN", (1,0), (1,-1), "RIGHT"), ("ALIGN", (3,0), (3,-1), "RIGHT"), ("ALIGN", (5,0), (5,-1), "RIGHT"), ("PADDING", (0,0), (-1,-1), 5)]))
    story += [t, Spacer(1, 4*mm)]

    def add_table(titulo, headers, rows, widths=None):
        story.append(Paragraph(titulo, h2))
        data = [[Paragraph(str(v), body) for v in headers]]
        data += [[Paragraph(str(v), body) for v in row] for row in rows]
        table = Table(data, repeatRows=1, colWidths=widths)
        table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#123b66")), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("GRID", (0,0), (-1,-1), .2, colors.HexColor("#cbd5e1")), ("VALIGN", (0,0), (-1,-1), "TOP"), ("PADDING", (0,0), (-1,-1), 4)]))
        story.extend([table, Spacer(1, 3*mm)])

    add_table("¿De dónde ingresó el dinero?", ["Origen", "Cobrado"], [(k, _money(v)) for k,v in sorted(por_ingreso.items(), key=lambda x:x[1], reverse=True)] or [("Sin ingresos cobrados", _money(0))], [110*mm, 40*mm])
    add_table("¿En qué se gastó el dinero?", ["Categoría", "Pagado"], [(k, _money(v)) for k,v in sorted(por_egreso.items(), key=lambda x:x[1], reverse=True)] or [("Sin egresos pagados", _money(0))], [110*mm, 40*mm])

    story.append(Paragraph("Costos de insumos imputados a los servicios", h2))
    story.append(Paragraph("Estos valores muestran qué consumieron los contratos. Son costos operativos para analizar el margen de cada contrato; no se restan por segunda vez del flujo de caja cuando la compra del inventario ya fue registrada como egreso.", body))
    add_table("", ["Origen del producto", "Costo consumido"], [
        ("Inventario del trabajador", _money(consumo_trabajador)),
        ("Inventario en sitio / contrato", _money(consumo_sitio)),
        ("Producto proporcionado por cliente", _money(consumo_cliente)),
    ], [110*mm, 40*mm])

    add_table("Rentabilidad atribuible por contrato", ["Contrato / cliente", "Cobrado", "Trabajador", "Insumos usados", "Margen atribuible"], [
        (n, _money(i), _money(m), _money(ins), _money(mar)) for n,i,m,ins,mar in filas_contratos
    ] or [("Sin actividad atribuible en el periodo", _money(0), _money(0), _money(0), _money(0))], [70*mm, 34*mm, 34*mm, 34*mm, 38*mm])

    story.append(PageBreak())
    add_table("Detalle completo de ingresos", ["Fecha", "Concepto", "Cliente / contrato", "Total", "Cobrado", "Pendiente"], [
        (x.fecha.strftime("%d/%m/%Y"), x.concepto, str(x.cliente or "—"), _money(x.total), _money(x.monto_pagado), _money(x.saldo)) for x in ingresos
    ] or [("—", "Sin ingresos", "—", _money(0), _money(0), _money(0))], [24*mm, 75*mm, 55*mm, 28*mm, 28*mm, 28*mm])

    add_table("Detalle completo de egresos", ["Fecha", "Concepto", "Categoría / proveedor", "Total", "Pagado", "Pendiente"], [
        (x.fecha.strftime("%d/%m/%Y"), x.concepto or "Egreso", f"{labels_egreso.get(x.categoria, x.categoria or 'Otros')} · {x.proveedor or '—'}", _money(x.total), _money(x.monto_pagado), _money(x.saldo)) for x in egresos
    ] or [("—", "Sin egresos", "—", _money(0), _money(0), _money(0))], [24*mm, 75*mm, 55*mm, 28*mm, 28*mm, 28*mm])

    story.append(Paragraph("Lectura del informe", h2))
    story.append(Paragraph("Utilidad real = dinero cobrado menos dinero efectivamente pagado en el periodo. El margen atribuible por contrato descuenta del ingreso cobrado los pagos a trabajadores asociados y el costo de insumos consumidos en sus mantenimientos realizados. Los costos de insumos consumidos no se vuelven a descontar de la utilidad de caja, evitando duplicar el egreso de la compra de inventario.", body))

    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    return response
