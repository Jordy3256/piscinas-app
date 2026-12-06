from finanzas.reconciliacion import reconciliar_cartera_nomina
from finanzas.sincronizacion import sincronizar_cartera_vigente
# dashboard/views.py
import json
import logging
import os
import urllib.request
import urllib.error
import re
from collections import defaultdict
from decimal import Decimal, ROUND_CEILING
from datetime import date, timedelta
from calendar import monthrange, monthcalendar
from urllib.parse import quote, urlencode, unquote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.core.paginator import Paginator
from django.db import transaction, models
from django.db.models import Sum, Count, Q
from django.db.models import F
from django.db.models.functions import TruncMonth
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.templatetags.static import static
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_GET

from pywebpush import webpush, WebPushException

from trabajadores.models import Trabajador
from inventario.models import Insumo, InventarioTrabajador, InventarioContrato, MovimientoInventario, SolicitudReposicion
from mantenimientos.models import (
    Mantenimiento,
    UsoInsumo,
    FotoMantenimiento,
    ChecklistMantenimiento,
    NovedadMantenimiento,
)
from finanzas.models import (
    Ingreso,
    Egreso,
    MovimientoRecurrente,
    Factura,
    FacturaItem,
    ObligacionTrabajador,
    PagoTrabajador,
    LotePagoTrabajador,
    AnticipoTrabajador,
    PromocionContrato,
)
from clientes.models import Cliente, Ciudad
from contratos.models import Contrato, ReactivacionContrato, CotizacionMantenimiento, EquipamientoContrato, RenovacionContrato
from ordenes_trabajo.models import OrdenTrabajo
from contratos.programacion import (
    DIAS_SEMANA,
    cancelar_programacion_futura,
    mantener_programacion_automatica,
    generar_mantenimientos_contrato,
    normalizar_dias,
    validar_programacion,
)

try:
    from .models import PushSubscription
except Exception:
    PushSubscription = None

try:
    from .models import Notificacion, MetaEmpresa
except Exception:
    Notificacion = None
    MetaEmpresa = None

try:
    from .models import ActividadSistema
except Exception:
    ActividadSistema = None

logger = logging.getLogger(__name__)

try:
    from asistente_tecnico.models import CasoAsistenteTecnico, PerfilSuscriptor
except Exception:
    CasoAsistenteTecnico = None
    PerfilSuscriptor = None


from .salud_erp import diagnosticar_salud_erp
from .inteligencia_rentabilidad import analizar_rentabilidad
from .inteligencia_crecimiento import analizar_crecimiento_retencion
from .aquo_ejecutivo import responder_aquo_ejecutivo
from .centro_decisiones import construir_centro_decisiones
from .inteligencia_cartera import analizar_cartera_inteligente
from .inteligencia_operativa import analizar_operacion
from .inteligencia_inventario import analizar_inventario_inteligente
from backend.pdf_branding import draw_jvaqua_pdf_page

# -------------------
# Helpers de roles
# -------------------
def es_admin(user):
    if not user.is_authenticated:
        return False

    if user.is_superuser or user.is_staff:
        return True

    grupos = {g.name.strip().lower() for g in user.groups.all()}
    return (
        "administradores" in grupos
        or "administrador" in grupos
        or "admins" in grupos
        or "adimistradores" in grupos
    )


def es_trabajador(user):
    if not user.is_authenticated:
        return False
    grupos = {g.name.strip().lower() for g in user.groups.all()}
    return "trabajadores" in grupos or "trabajador" in grupos


# -------------------
# Fotos requeridas
# -------------------
FOTOS_REQUERIDAS = [
    "Inicio de Mantenimiento",
    "Fin de Mantenimiento",
    "Nivel PH y Cl",
]


def _nombre_foto_valido(nombre: str) -> bool:
    return nombre in FOTOS_REQUERIDAS


def _telefono_whatsapp_ecuador(telefono):
    """Normaliza teléfonos ecuatorianos para wa.me sin alterar el dato guardado."""
    digitos = "".join(ch for ch in str(telefono or "") if ch.isdigit())
    if digitos.startswith("00"):
        digitos = digitos[2:]
    if digitos.startswith("593"):
        return digitos
    if digitos.startswith("0") and len(digitos) >= 9:
        return "593" + digitos[1:]
    return digitos


# -------------------
# Helpers de fechas recurrentes
# -------------------
def _sumar_un_mes(fecha_base):
    nuevo_mes = fecha_base.month + 1
    nuevo_anio = fecha_base.year

    if nuevo_mes > 12:
        nuevo_mes = 1
        nuevo_anio += 1

    ultimo_dia = monthrange(nuevo_anio, nuevo_mes)[1]
    nuevo_dia = min(fecha_base.day, ultimo_dia)

    return date(nuevo_anio, nuevo_mes, nuevo_dia)


def _siguiente_fecha_recurrente(fecha_actual, frecuencia, dia_mes=None):
    if frecuencia == "semanal":
        return fecha_actual + timedelta(days=7)
    siguiente = _sumar_un_mes(fecha_actual)
    dia_objetivo = int(dia_mes or fecha_actual.day)
    ultimo_dia = monthrange(siguiente.year, siguiente.month)[1]
    return date(siguiente.year, siguiente.month, min(dia_objetivo, ultimo_dia))


def _inicio_fin_mes(anio, mes):
    primer_dia = date(anio, mes, 1)
    ultimo_dia = date(anio, mes, monthrange(anio, mes)[1])
    return primer_dia, ultimo_dia


def _mes_anterior(anio, mes):
    if mes == 1:
        return anio - 1, 12
    return anio, mes - 1


def _mes_siguiente(anio, mes):
    if mes == 12:
        return anio + 1, 1
    return anio, mes + 1


# -------------------
# Helpers ingresos / egresos manuales
# -------------------
def _ingreso_es_manual(ingreso):
    try:
        return bool(getattr(ingreso, "es_manual"))
    except Exception:
        pass

    cliente_id = getattr(ingreso, "cliente_id", None)
    contrato_id = getattr(ingreso, "contrato_id", None)
    return cliente_id is None and contrato_id is None


def _egreso_es_manual(egreso):
    try:
        return bool(getattr(egreso, "es_manual"))
    except Exception:
        pass

    mantenimiento_id = getattr(egreso, "mantenimiento_id", None)
    insumo_id = getattr(egreso, "insumo_id", None)
    return mantenimiento_id is None and insumo_id is None


def _crear_egreso_manual(concepto, categoria, total, fecha):
    kwargs = {
        "cantidad": 1,
        "costo_unitario": total,
        "fecha": fecha,
    }

    try:
        kwargs["mantenimiento"] = None
    except Exception:
        pass

    try:
        kwargs["insumo"] = None
    except Exception:
        pass

    if hasattr(Egreso, "concepto"):
        kwargs["concepto"] = concepto
    if hasattr(Egreso, "categoria"):
        kwargs["categoria"] = categoria or "Manual"

    egreso = Egreso.objects.create(**kwargs)
    return egreso


# -------------------
# Helpers notificaciones recurrentes
# -------------------
def _notificacion_recurrente_ya_existe_hoy(user, titulo, mensaje, url):
    if Notificacion is None:
        return False

    hoy = timezone.localdate()

    try:
        return Notificacion.objects.filter(
            user=user,
            titulo=titulo,
            mensaje=mensaje,
            url=url,
            creada_en__date=hoy,
        ).exists()
    except Exception:
        return False


def _notificacion_mantenimiento_hoy_ya_existe(user, mantenimiento):
    if Notificacion is None:
        return False

    hoy = timezone.localdate()
    titulo = "📅 Mantenimiento para hoy"
    mensaje = f"Hoy te toca el mantenimiento de {mantenimiento.cliente}."
    url = f"/dashboard/mantenimientos/{mantenimiento.pk}/"

    try:
        return Notificacion.objects.filter(
            user=user,
            titulo=titulo,
            mensaje=mensaje,
            url=url,
            creada_en__date=hoy,
        ).exists()
    except Exception:
        return False


def notificar_movimientos_recurrentes_proximos():
    """
    Recordatorio automático 1 día antes.
    Se ejecuta al entrar a vistas admin para avisar cobros/pagos próximos.
    """
    hoy = date.today()
    manana = hoy + timedelta(days=1)

    movimientos = MovimientoRecurrente.objects.filter(
        activo=True,
        tipo="egreso",
        es_gasto_manual_recurrente=True,
        proxima_fecha=manana
    ).order_by("proxima_fecha", "id")

    if not movimientos.exists():
        return

    admins = _admins_queryset()
    url = "/dashboard/finanzas/recurrentes/"

    for mov in movimientos:
        titulo = "💸 Gasto recurrente próximo"
        mensaje = (
            f"Mañana vence el gasto manual recurrente '{mov.concepto}' por ${mov.monto} "
            f"(fecha {mov.proxima_fecha})."
        )

        for admin_user in admins:
            if _notificacion_recurrente_ya_existe_hoy(admin_user, titulo, mensaje, url):
                continue

            _crear_notificacion(
                user=admin_user,
                titulo=titulo,
                mensaje=mensaje,
                url=url,
                enviar_push=True,
            )


def notificar_trabajadores_mantenimientos_hoy():
    """Avisos individuales desactivados a favor de resúmenes programados.

    Se mantiene la función para compatibilidad con vistas existentes.
    """
    return None


class _TrabajadoresOrden:
    def __init__(self, trabajador):
        self.trabajador = trabajador
    def all(self):
        return [self.trabajador] if self.trabajador else []
    def exists(self):
        return bool(self.trabajador)


class _ActividadOrden:
    es_orden = True
    def __init__(self, orden):
        self.orden = orden
        self.id = orden.pk
        self.fecha = orden.fecha
        self.hora = orden.hora
        self.cliente = orden.cliente or type("Contacto", (), {"nombre": orden.nombre_contacto, "__str__": lambda self: self.nombre})()
        self.contrato = orden.contrato
        self.trabajadores = _TrabajadoresOrden(orden.trabajador)
        self.tipo_actividad = orden.tipo.nombre
        self.estado = {"completada": "realizado", "cancelada": "cancelado", "no_completada": "no_realizado"}.get(orden.estado, "pendiente")
        if orden.pendiente_revision:
            self.estado = "revision"
        self.estado_actividad = "Pendiente de revisión" if orden.pendiente_revision else orden.get_estado_display()
        self.dias_atraso = max((timezone.localdate() - orden.fecha).days, 0)
        self.observaciones = f"{orden.codigo} {orden.titulo} {orden.tipo.nombre} {orden.ciudad} {orden.nombre_contacto}"


def _ordenes_operativas(trabajador=None, ciudad=""):
    qs = OrdenTrabajo.objects.select_related("tipo", "cliente", "contrato", "trabajador__user")
    if trabajador is not None:
        qs = qs.filter(trabajador_id=getattr(trabajador, "pk", trabajador))
    if ciudad:
        qs = qs.filter(ciudad__iexact=ciudad)
    return qs


def _mezclar_actividades(items, ordenes):
    return sorted([*items, *(_ActividadOrden(o) for o in ordenes)], key=lambda m: (m.fecha, m.estado, m.id, getattr(m, "es_orden", False)))


def _filtrar_estado_dia(items, estado):
    if estado == "programados":
        return [m for m in items if m.estado != "cancelado"]
    if estado in ("pendiente", "realizado"):
        return [m for m in items if m.estado == estado]
    return items


def _enlaces_estado_dia(request, fecha):
    actual = request.GET.get("estado_dia", "")
    enlaces = {}
    for estado in ("programados", "pendiente", "realizado"):
        params = request.GET.copy()
        if actual == estado:
            params.pop("estado_dia", None)
        else:
            params["estado_dia"] = estado
        enlaces[estado] = "?" + params.urlencode() + "#listado-dia"
    return {"estado_dia": actual, "enlaces_estado_dia": enlaces}


def _ordenes_pendientes(qs):
    return qs.filter(estado__in=["pendiente", "en_proceso"], pendiente_revision=False)


def _build_calendario_mantenimientos(anio, mes, trabajador=None, ordenes_qs=None, mantenimientos_qs=None, q=""):
    primer_dia, ultimo_dia = _inicio_fin_mes(anio, mes)

    qs = (
        Mantenimiento.objects.filter(fecha__range=(primer_dia, ultimo_dia))
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores")
        .order_by("fecha", "estado", "id")
    )

    if trabajador is not None:
        qs = qs.filter(trabajadores=trabajador)

    if mantenimientos_qs is not None:
        qs = mantenimientos_qs.filter(fecha__range=(primer_dia, ultimo_dia))
    ordenes_qs = _ordenes_operativas(trabajador) if ordenes_qs is None else ordenes_qs
    mantenimientos = _filtrar_mantenimientos_por_busqueda(_mezclar_actividades(qs, ordenes_qs.filter(fecha__range=(primer_dia, ultimo_dia))), q)

    por_fecha = {}
    for mantenimiento in mantenimientos:
        por_fecha.setdefault(mantenimiento.fecha, []).append(mantenimiento)

    semanas = []
    for semana in monthcalendar(anio, mes):
        fila = []
        for dia in semana:
            if dia == 0:
                fila.append({
                    "dia": 0,
                    "fecha": None,
                    "es_hoy": False,
                    "items": [],
                    "total": 0,
                    "realizados": 0,
                    "pendientes": 0,
                    "atrasados": 0,
                    "cancelados": 0,
                    "sin_asignar": 0,
                })
                continue

            fecha_actual = date(anio, mes, dia)
            items = por_fecha.get(fecha_actual, [])
            realizados = len([m for m in items if getattr(m, "estado", "") == "realizado"])
            cancelados = len([m for m in items if getattr(m, "estado", "") == "cancelado"])
            atrasados = len([
                m for m in items
                if getattr(m, "estado", "") == "pendiente" and fecha_actual < timezone.localdate()
            ])
            # En fechas vencidas, un pendiente ya es un atraso. No se duplica visualmente.
            pendientes = len([
                m for m in items
                if getattr(m, "estado", "") == "pendiente" and fecha_actual >= timezone.localdate()
            ])

            sin_asignar = 0
            for m in items:
                try:
                    cache = getattr(m, "_prefetched_objects_cache", {})
                    asignados = cache.get("trabajadores")
                    if asignados is not None:
                        if len(asignados) == 0:
                            sin_asignar += 1
                    elif not m.trabajadores.exists():
                        sin_asignar += 1
                except Exception:
                    pass

            fila.append({
                "dia": dia,
                "fecha": fecha_actual,
                "es_hoy": fecha_actual == timezone.localdate(),
                "items": items[:4],
                "total": len(items),
                "realizados": realizados,
                "pendientes": pendientes,
                "atrasados": atrasados,
                "cancelados": cancelados,
                "sin_asignar": sin_asignar,
            })
        semanas.append(fila)

    total_mes = len(mantenimientos)
    total_realizados = len([m for m in mantenimientos if getattr(m, "estado", "") == "realizado"])
    total_pendientes = len([m for m in mantenimientos if getattr(m, "estado", "") == "pendiente"])
    total_cancelados = len([m for m in mantenimientos if getattr(m, "estado", "") == "cancelado"])

    return {
        "anio": anio,
        "mes": mes,
        "semanas": semanas,
        "total_mes": total_mes,
        "total_realizados": total_realizados,
        "total_pendientes": total_pendientes,
        "total_cancelados": total_cancelados,
    }


def _resolver_hora_mantenimiento(mantenimiento):
    """
    Intenta encontrar una hora programada en distintos nombres posibles de campo.
    Si no existe, devuelve None.
    """
    posibles_campos = [
        "hora",
        "hora_programada",
        "hora_visita",
        "hora_mantenimiento",
    ]

    for campo in posibles_campos:
        valor = getattr(mantenimiento, campo, None)
        if valor:
            return valor

    return None


def _bloque_horario_desde_hora(hora_obj):
    """
    Devuelve: manana / tarde / noche / sin_hora
    """
    if not hora_obj:
        return "sin_hora"

    try:
        hora = int(hora_obj.hour)
    except Exception:
        return "sin_hora"

    if 6 <= hora < 12:
        return "manana"
    if 12 <= hora < 18:
        return "tarde"
    if hora >= 18:
        return "noche"
    return "sin_hora"


def _build_agenda_semanal_mantenimientos(fecha_base, items):
    """
    Construye una agenda semanal de lunes a domingo.
    Agrupa por día y por bloques:
    - manana
    - tarde
    - noche
    - sin_hora
    """
    inicio_semana = fecha_base - timedelta(days=fecha_base.weekday())
    fin_semana = inicio_semana + timedelta(days=6)

    por_fecha = {}
    for mantenimiento in items:
        fecha_m = getattr(mantenimiento, "fecha", None)
        if not fecha_m:
            continue
        por_fecha.setdefault(fecha_m, []).append(mantenimiento)

    dias = []
    total_semana = 0
    total_pendientes = 0
    total_realizados = 0
    total_atrasados = 0
    total_cancelados = 0
    total_sin_asignar = 0

    for i in range(7):
        fecha_actual = inicio_semana + timedelta(days=i)
        items_dia = sorted(
            por_fecha.get(fecha_actual, []),
            key=lambda m: (
                _resolver_hora_mantenimiento(m) is None,
                _resolver_hora_mantenimiento(m) or "",
                getattr(m, "estado", "") or "",
                getattr(m, "id", 0),
            )
        )

        bloques = {
            "manana": [],
            "tarde": [],
            "noche": [],
            "sin_hora": [],
        }

        pendientes = 0
        realizados = 0
        atrasados = 0
        cancelados = 0
        sin_asignar = 0

        for m in items_dia:
            hora_m = _resolver_hora_mantenimiento(m)
            bloque = _bloque_horario_desde_hora(hora_m)
            bloques[bloque].append(m)

            estado_m = getattr(m, "estado", "") or ""
            if estado_m == "pendiente":
                pendientes += 1
            elif estado_m == "realizado":
                realizados += 1
            elif estado_m == "cancelado":
                cancelados += 1

            if estado_m == "pendiente" and fecha_actual < timezone.localdate():
                atrasados += 1

            try:
                if not m.trabajadores.exists():
                    sin_asignar += 1
            except Exception:
                pass

        total_semana += len(items_dia)
        total_pendientes += pendientes
        total_realizados += realizados
        total_atrasados += atrasados
        total_cancelados += cancelados
        total_sin_asignar += sin_asignar

        dias.append({
            "fecha": fecha_actual,
            "dia_numero": fecha_actual.day,
            "nombre_corto": fecha_actual.strftime("%a"),
            "es_hoy": fecha_actual == timezone.localdate(),
            "total": len(items_dia),
            "pendientes": pendientes,
            "realizados": realizados,
            "atrasados": atrasados,
            "cancelados": cancelados,
            "sin_asignar": sin_asignar,
            "bloques": [
                {"key": "manana", "label": "🌅 Mañana", "items": bloques["manana"]},
                {"key": "tarde", "label": "☀️ Tarde", "items": bloques["tarde"]},
                {"key": "noche", "label": "🌙 Noche", "items": bloques["noche"]},
                {"key": "sin_hora", "label": "🕘 Sin hora", "items": bloques["sin_hora"]},
            ],
        })

    return {
        "inicio": inicio_semana,
        "fin": fin_semana,
        "dias": dias,
        "total_semana": total_semana,
        "total_pendientes": total_pendientes,
        "total_realizados": total_realizados,
        "total_atrasados": total_atrasados,
        "total_cancelados": total_cancelados,
        "total_sin_asignar": total_sin_asignar,
    }

# -------------------
# Helpers financiero
# -------------------
def _resumen_financiero_rango(fecha_inicio, fecha_fin):
    ingresos_total = Ingreso.objects.filter(
        fecha__range=(fecha_inicio, fecha_fin)
    ).aggregate(total=Sum("total"))["total"] or 0

    egresos_total = Egreso.objects.filter(
        fecha__range=(fecha_inicio, fecha_fin)
    ).aggregate(total=Sum("total"))["total"] or 0

    balance_total = ingresos_total - egresos_total

    return {
        "ingresos": float(ingresos_total),
        "egresos": float(egresos_total),
        "balance": float(balance_total),
    }


def _variacion_porcentual(actual, anterior):
    try:
        actual = float(actual or 0)
        anterior = float(anterior or 0)
        if anterior == 0:
            if actual == 0:
                return 0.0
            return 100.0
        return round(((actual - anterior) / anterior) * 100, 2)
    except Exception:
        return 0.0



def _tasa_cumplimiento(realizados, total):
    try:
        realizados = int(realizados or 0)
        total = int(total or 0)
        if total <= 0:
            return 0.0
        return round((realizados / total) * 100, 2)
    except Exception:
        return 0.0


def _tendencia_desde_variacion(valor):
    try:
        valor = float(valor or 0)
    except Exception:
        valor = 0.0

    if valor > 0:
        return "up"
    if valor < 0:
        return "down"
    return "flat"


def _estado_variacion_financiera(valor, invertido=False):
    try:
        valor = float(valor or 0)
    except Exception:
        valor = 0.0

    if valor == 0:
        return "neutral"

    if invertido:
        return "positivo" if valor < 0 else "negativo"
    return "positivo" if valor > 0 else "negativo"


def _mes_label(anio, mes):
    return f"{mes:02d}/{anio}"


def _iterar_meses_hacia_atras(fecha_base, cantidad=6):
    meses = []
    anio = fecha_base.year
    mes = fecha_base.month

    for _ in range(max(int(cantidad or 0), 1)):
        meses.append((anio, mes))
        anio, mes = _mes_anterior(anio, mes)

    meses.reverse()
    return meses


def _build_serie_financiera_meses(fecha_base, cantidad=6):
    meses = _iterar_meses_hacia_atras(fecha_base, cantidad=cantidad)
    inicio = _inicio_fin_mes(*meses[0])[0]
    fin = _inicio_fin_mes(*meses[-1])[1]

    def totales(modelo):
        filas = (modelo.objects.filter(fecha__range=(inicio, fin))
                 .order_by().annotate(mes=TruncMonth("fecha"))
                 .values("mes").annotate(total=Sum("total")))
        return {(f["mes"].year, f["mes"].month): f["total"] or 0 for f in filas}

    ingresos = totales(Ingreso)
    egresos = totales(Egreso)
    return {
        "labels": [_mes_label(*m) for m in meses],
        "ingresos": [float(ingresos.get(m, 0)) for m in meses],
        "egresos": [float(egresos.get(m, 0)) for m in meses],
        "balance": [float(ingresos.get(m, 0) - egresos.get(m, 0)) for m in meses],
    }


def _build_serie_operativa_meses(fecha_base, cantidad=6):
    meses = _iterar_meses_hacia_atras(fecha_base, cantidad=cantidad)
    inicio = _inicio_fin_mes(*meses[0])[0]
    fin = _inicio_fin_mes(*meses[-1])[1]
    filas = (Mantenimiento.objects.filter(fecha__range=(inicio, fin))
             .order_by().annotate(mes=TruncMonth("fecha"))
             .values("mes").annotate(
                 realizados=Count("pk", filter=Q(estado="realizado")),
                 pendientes=Count("pk", filter=Q(estado="pendiente")),
                 atrasados=Count("pk", filter=Q(estado="pendiente", fecha__lt=timezone.localdate())),
             ))
    por_mes = {(f["mes"].year, f["mes"].month): f for f in filas}
    return {
        "labels": [_mes_label(*m) for m in meses],
        **{campo: [por_mes.get(m, {}).get(campo, 0) for m in meses]
           for campo in ("realizados", "pendientes", "atrasados")},
    }


def _top_clientes_facturacion(fecha_inicio, fecha_fin, limite=5):
    acumulado = {}

    ingresos = (
        Ingreso.objects.filter(fecha__range=(fecha_inicio, fecha_fin), cliente__isnull=False)
        .select_related("cliente", "contrato")
        .order_by("fecha", "id")
    )

    for ingreso in ingresos:
        cliente = getattr(ingreso, "cliente", None)
        if not cliente:
            continue

        key = getattr(cliente, "pk", None) or str(cliente)
        if key not in acumulado:
            acumulado[key] = {
                "cliente_id": getattr(cliente, "pk", None),
                "cliente": str(cliente),
                "total": Decimal("0"),
                "movimientos": 0,
            }

        acumulado[key]["total"] += Decimal(getattr(ingreso, "total", 0) or 0)
        acumulado[key]["movimientos"] += 1

    items = sorted(
        acumulado.values(),
        key=lambda x: (-float(x["total"]), -x["movimientos"], x["cliente"])
    )[:limite]

    for idx, item in enumerate(items, start=1):
        item["posicion"] = idx
        item["total_float"] = float(item["total"])
        item["ticket_promedio"] = round(float(item["total"]) / item["movimientos"], 2) if item["movimientos"] else 0.0

    return items


def _top_contratos_facturacion(fecha_inicio, fecha_fin, limite=5):
    acumulado = {}

    ingresos = (
        Ingreso.objects.filter(fecha__range=(fecha_inicio, fecha_fin), contrato__isnull=False)
        .select_related("cliente", "contrato")
        .order_by("fecha", "id")
    )

    for ingreso in ingresos:
        contrato = getattr(ingreso, "contrato", None)
        if not contrato:
            continue

        key = getattr(contrato, "pk", None) or str(contrato)
        cliente = getattr(ingreso, "cliente", None)
        if key not in acumulado:
            acumulado[key] = {
                "contrato_id": getattr(contrato, "pk", None),
                "contrato": str(contrato),
                "cliente": str(cliente) if cliente else "-",
                "total": Decimal("0"),
                "movimientos": 0,
            }

        acumulado[key]["total"] += Decimal(getattr(ingreso, "total", 0) or 0)
        acumulado[key]["movimientos"] += 1

    items = sorted(
        acumulado.values(),
        key=lambda x: (-float(x["total"]), -x["movimientos"], x["contrato"])
    )[:limite]

    for idx, item in enumerate(items, start=1):
        item["posicion"] = idx
        item["total_float"] = float(item["total"])

    return items


def _top_trabajadores_mes(fecha_inicio, fecha_fin, limite=5):
    acumulado = {}

    mantenimientos = (
        Mantenimiento.objects.filter(fecha__range=(fecha_inicio, fecha_fin))
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores", "trabajadores__user")
        .order_by("fecha", "id")
    )

    for mantenimiento in mantenimientos:
        estado = getattr(mantenimiento, "estado", "") or ""
        for trabajador in mantenimiento.trabajadores.all():
            username = str(getattr(getattr(trabajador, "user", None), "username", "") or f"Trabajador #{getattr(trabajador, 'pk', '')}")
            key = getattr(trabajador, "pk", None) or username

            if key not in acumulado:
                acumulado[key] = {
                    "trabajador_id": getattr(trabajador, "pk", None),
                    "username": username,
                    "total": 0,
                    "realizados": 0,
                    "pendientes": 0,
                }

            acumulado[key]["total"] += 1
            if estado == "realizado":
                acumulado[key]["realizados"] += 1
            else:
                acumulado[key]["pendientes"] += 1

    items = sorted(
        acumulado.values(),
        key=lambda x: (-x["realizados"], -x["total"], x["username"])
    )[:limite]

    for idx, item in enumerate(items, start=1):
        item["posicion"] = idx
        item["cumplimiento"] = _tasa_cumplimiento(item["realizados"], item["total"])

    return items


def _top_insumos_mes(fecha_inicio, fecha_fin, limite=5):
    acumulado = {}

    usos = (
        UsoInsumo.objects.filter(mantenimiento__fecha__range=(fecha_inicio, fecha_fin))
        .select_related("insumo", "mantenimiento", "mantenimiento__cliente")
        .order_by("id")
    )

    for uso in usos:
        insumo = getattr(uso, "insumo", None)
        nombre = str(insumo) if insumo else "Insumo"
        key = getattr(insumo, "pk", None) or nombre

        if key not in acumulado:
            acumulado[key] = {
                "insumo_id": getattr(insumo, "pk", None) if insumo else None,
                "insumo": nombre,
                "cantidad_total": 0,
                "mantenimientos": set(),
            }

        acumulado[key]["cantidad_total"] += int(getattr(uso, "cantidad", 0) or 0)
        mantenimiento_id = getattr(uso, "mantenimiento_id", None)
        if mantenimiento_id:
            acumulado[key]["mantenimientos"].add(mantenimiento_id)

    items = []
    for item in acumulado.values():
        items.append({
            "insumo_id": item["insumo_id"],
            "insumo": item["insumo"],
            "cantidad_total": item["cantidad_total"],
            "mantenimientos_count": len(item["mantenimientos"]),
        })

    items = sorted(
        items,
        key=lambda x: (-x["cantidad_total"], -x["mantenimientos_count"], x["insumo"])
    )[:limite]

    for idx, item in enumerate(items, start=1):
        item["posicion"] = idx

    return items


def _kpis_analitica_pro(hoy, resumen_mes_actual=None, resumen_mes_anterior=None):
    inicio_mes, fin_mes = _inicio_fin_mes(hoy.year, hoy.month)
    anio_ant, mes_ant = _mes_anterior(hoy.year, hoy.month)
    inicio_mes_ant, fin_mes_ant = _inicio_fin_mes(anio_ant, mes_ant)

    if resumen_mes_actual is None:
        resumen_mes_actual = _resumen_financiero_rango(inicio_mes, fin_mes)
    if resumen_mes_anterior is None:
        resumen_mes_anterior = _resumen_financiero_rango(inicio_mes_ant, fin_mes_ant)

    ingresos_mes_qs = Ingreso.objects.filter(fecha__range=(inicio_mes, fin_mes))
    ingresos_mes_count = ingresos_mes_qs.count()
    ticket_promedio_mes = round(float(resumen_mes_actual["ingresos"]) / ingresos_mes_count, 2) if ingresos_mes_count else 0.0

    clientes_activos_ids = set(
        Mantenimiento.objects.filter(fecha__range=(inicio_mes, fin_mes), cliente__isnull=False)
        .values_list("cliente_id", flat=True)
    )
    clientes_activos_ids.update(
        Ingreso.objects.filter(fecha__range=(inicio_mes, fin_mes), cliente__isnull=False)
        .values_list("cliente_id", flat=True)
    )
    clientes_activos_ids = {cid for cid in clientes_activos_ids if cid}

    mantenimientos_mes_qs = Mantenimiento.objects.filter(fecha__range=(inicio_mes, fin_mes))
    conteos = mantenimientos_mes_qs.aggregate(
        realizados=Count("pk", filter=Q(estado="realizado")),
        pendientes=Count("pk", filter=Q(estado="pendiente")),
        total=Count("pk"),
    )
    mantenimientos_realizados_mes = conteos["realizados"]
    mantenimientos_pendientes_mes = conteos["pendientes"]
    mantenimientos_atrasados_mes = Mantenimiento.objects.filter(fecha__lt=hoy, estado="pendiente").count()
    total_mantenimientos_mes = conteos["total"]

    cumplimiento_mes = _tasa_cumplimiento(mantenimientos_realizados_mes, total_mantenimientos_mes)

    return {
        "inicio_mes": inicio_mes,
        "fin_mes": fin_mes,
        "inicio_mes_anterior": inicio_mes_ant,
        "fin_mes_anterior": fin_mes_ant,
        "resumen_mes_actual": resumen_mes_actual,
        "resumen_mes_anterior": resumen_mes_anterior,
        "variacion_ingresos_mes": _variacion_porcentual(resumen_mes_actual["ingresos"], resumen_mes_anterior["ingresos"]),
        "variacion_egresos_mes": _variacion_porcentual(resumen_mes_actual["egresos"], resumen_mes_anterior["egresos"]),
        "variacion_balance_mes": _variacion_porcentual(resumen_mes_actual["balance"], resumen_mes_anterior["balance"]),
        "ticket_promedio_mes": ticket_promedio_mes,
        "ingresos_mes_count": ingresos_mes_count,
        "clientes_activos_mes": len(clientes_activos_ids),
        "mantenimientos_realizados_mes": mantenimientos_realizados_mes,
        "mantenimientos_pendientes_mes": mantenimientos_pendientes_mes,
        "mantenimientos_atrasados_mes": mantenimientos_atrasados_mes,
        "total_mantenimientos_mes": total_mantenimientos_mes,
        "cumplimiento_mes": cumplimiento_mes,
        "top_clientes_facturacion": _top_clientes_facturacion(inicio_mes, fin_mes),
        "top_contratos_facturacion": _top_contratos_facturacion(inicio_mes, fin_mes),
        "top_trabajadores_mes": _top_trabajadores_mes(inicio_mes, fin_mes),
        "top_insumos_mes": _top_insumos_mes(inicio_mes, fin_mes),
        "serie_financiera_6m": _build_serie_financiera_meses(hoy, cantidad=6),
        "serie_operativa_6m": _build_serie_operativa_meses(hoy, cantidad=6),
    }


# -------------------
# Automatización de movimientos recurrentes
# -------------------
def procesar_movimientos_recurrentes():
    hoy = date.today()

    movimientos = MovimientoRecurrente.objects.filter(
        activo=True,
        tipo="egreso",
        es_gasto_manual_recurrente=True,
        proxima_fecha__lte=hoy
    ).order_by("proxima_fecha", "id")

    total_ingresos = 0  # Compatibilidad con la respuesta existente; ya no se generan ingresos recurrentes.
    total_egresos = 0
    movimientos_procesados = 0

    for mov in movimientos:
        generado_este_movimiento = 0

        while mov.activo and mov.proxima_fecha <= hoy:
            fecha_mov = mov.proxima_fecha

            # Un gasto recurrente genera una OBLIGACIÓN pendiente, no un pago real.
            # El pago se registra después manualmente desde Finanzas.
            egreso, creado = Egreso.objects.get_or_create(
                recurrente=mov,
                fecha_recurrente=fecha_mov,
                defaults={
                    "concepto": mov.concepto,
                    "categoria": "administracion",
                    "cantidad": 1,
                    "costo_unitario": mov.monto,
                    "total": mov.monto,
                    "monto_pagado": Decimal("0.00"),
                    "estado": Egreso.ESTADO_PENDIENTE,
                    "fecha": fecha_mov,
                    "fecha_vencimiento": fecha_mov,
                    "observaciones": "Obligación generada automáticamente desde Gastos recurrentes. Registrar el pago real manualmente cuando se efectúe.",
                },
            )

            if creado:
                total_egresos += 1
                generado_este_movimiento += 1

                _notificar_admins(
                    titulo="💸 Gasto recurrente pendiente",
                    mensaje=f"Se generó la obligación '{mov.concepto}' por ${mov.monto} (vence {fecha_mov}). Aún no consta como pagada.",
                    url="/dashboard/finanzas/flujo/",
                    enviar_push=True,
                )

            mov.proxima_fecha = _siguiente_fecha_recurrente(fecha_mov, mov.frecuencia, mov.dia_mes)
            mov.save(update_fields=["proxima_fecha"])

        if generado_este_movimiento > 0:
            movimientos_procesados += 1

    return {
        "movimientos_procesados": movimientos_procesados,
        "ingresos_generados": total_ingresos,
        "egresos_generados": total_egresos,
        "total_generados": total_ingresos + total_egresos,
    }


# -------------------
# Login / Logout
# -------------------
def login_view(request):
    """Acceso común; clientes se identifican por email, equipo por usuario habitual."""
    from django.contrib.auth.hashers import check_password
    from portal_clientes.models import AccesoCliente

    ctx = {'error': ''}
    if request.user.is_authenticated:
        acceso_actual = AccesoCliente.objects.filter(usuario=request.user).first()
        if acceso_actual:
            if acceso_actual.habilitado and acceso_actual.cliente.activo:
                return redirect('portal_clientes:inicio')
            logout(request)
        else:
            return redirect('/dashboard/inicio/')

    if request.method == 'POST':
        identificador = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        # No permitir que un "next" altere la separación entre áreas.
        if '@' in identificador:
            coincidencias = list(Cliente.objects.filter(email__iexact=identificador, activo=True)[:2])
            if len(coincidencias) == 1:
                acceso = AccesoCliente.objects.select_related('usuario').filter(
                    cliente=coincidencias[0], habilitado=True
                ).first()
                if acceso:
                    if acceso.usuario_id and acceso.usuario.is_active:
                        usuario = authenticate(request, username=acceso.usuario.username, password=password)
                        if usuario and not (usuario.is_staff or usuario.is_superuser):
                            login(request, usuario)
                            return redirect('portal_clientes:inicio')
                    elif acceso.codigo_valido() and check_password(password, acceso.codigo_hash):
                        request.session.cycle_key()
                        request.session['portal_activacion_id'] = acceso.pk
                        request.session['portal_activacion_verificada_en'] = timezone.now().timestamp()
                        return redirect('portal_clientes:activar')
        # El personal sigue utilizando su usuario habitual, sin cambios en contraseñas.
        usuario = authenticate(request, username=identificador, password=password)
        if (usuario is not None
                and not AccesoCliente.objects.filter(usuario=usuario).exists()
                and (es_admin(usuario) or es_trabajador(usuario))):
            login(request, usuario)
            return redirect('/dashboard/inicio/')
        ctx['error'] = 'Credenciales incorrectas o cuenta no habilitada.'
        messages.error(request, ctx['error'])
    return render(request, 'dashboard/login.html', ctx)


def logout_view(request):
    logout(request)
    return redirect("/login/")


# -------------------
# /dashboard/sw.js
# -------------------
def sw_js_view(request):
    path = finders.find("dashboard/sw-dashboard.js")

    if path:
        with open(path, "rb") as f:
            content = f.read()
        resp = HttpResponse(content, content_type="application/javascript; charset=utf-8")
    else:
        resp = HttpResponse(
            "/* ERROR: dashboard/sw-dashboard.js no encontrado en staticfiles */",
            content_type="application/javascript; charset=utf-8",
        )

    resp["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp["Pragma"] = "no-cache"
    resp["Expires"] = "0"
    resp["Service-Worker-Allowed"] = "/dashboard/"
    return resp


# -------------------
# Manifest servido por Django
# -------------------
def manifest_json_view(request):
    data = {
        "name": "JVAQUA",
        "short_name": "JVAQUA",
        "description": "Sistema integral de gestión para administración, trabajadores y clientes.",
        "id": "/dashboard/",
        "start_url": "/dashboard/inicio/",
        "scope": "/dashboard/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#0d6efd",
        "orientation": "portrait",
        "icons": [
            {"src": static("dashboard/icons/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": static("dashboard/icons/icon-192-maskable.png"), "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": static("dashboard/icons/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": static("dashboard/icons/icon-512-maskable.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }

    resp = JsonResponse(data)
    resp["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp["Pragma"] = "no-cache"
    resp["Expires"] = "0"
    return resp


# ==========================================================
# PUSH / NOTIFICACIONES HELPERS
# ==========================================================
def _clean_str(value) -> str:
    return (value or "").replace("\n", "").replace("\r", "").strip()


def _normalize_subscription_payload(data: dict) -> dict:
    if not isinstance(data, dict):
        return {}

    if "subscription" in data and isinstance(data["subscription"], dict):
        data = data["subscription"]

    endpoint = _clean_str(data.get("endpoint"))
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}

    p256dh = _clean_str(keys.get("p256dh"))
    auth = _clean_str(keys.get("auth"))

    if not endpoint or not p256dh or not auth:
        return {}

    return {
        "endpoint": endpoint,
        "p256dh": p256dh,
        "auth": auth,
        "raw": data,
    }


def _push_status_code_from_exception(ex):
    try:
        return getattr(getattr(ex, "response", None), "status_code", None)
    except Exception:
        return None


def _send_push_to_user(user, title, body, url="/dashboard/notificaciones/", tag=None):
    if PushSubscription is None:
        return {"ok": False, "error": "Modelo PushSubscription no disponible"}

    vapid_private_key = (getattr(settings, "VAPID_PRIVATE_KEY", "") or "").strip()
    if not vapid_private_key:
        return {"ok": False, "error": "VAPID_PRIVATE_KEY vacío en settings/env"}

    vapid_subject = (
        getattr(settings, "VAPID_SUBJECT", "") or "mailto:admin@piscinas-app.local"
    ).strip()

    subs = PushSubscription.objects.filter(user=user).order_by("-updated_at", "-created_at")
    if not subs.exists():
        return {"ok": False, "error": "Usuario sin suscripciones push"}

    payload = json.dumps(
        {
            "title": title,
            "body": body,
            "url": url or "/dashboard/notificaciones/",
            "tag": tag or f"notif-{user.pk}",
        }
    )

    sent = 0
    failed = 0

    for s in subs:
        subscription_info = {
            "endpoint": s.endpoint,
            "keys": {"p256dh": s.p256dh, "auth": s.auth},
        }

        try:
            webpush(
                subscription_info=subscription_info,
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims={"sub": vapid_subject},
                content_encoding="aes128gcm",
                ttl=60,
            )
            sent += 1

        except WebPushException as ex:
            failed += 1
            status = _push_status_code_from_exception(ex)

            logger.warning(
                "Push falló user=%s sub_id=%s status=%s error=%s",
                getattr(user, "username", "unknown"),
                s.id,
                status,
                str(ex),
            )

            if status in (404, 410):
                try:
                    s.delete()
                except Exception:
                    logger.exception("No se pudo borrar sub expirada id=%s", s.id)

        except Exception:
            failed += 1
            logger.exception(
                "Error inesperado enviando push a user=%s",
                getattr(user, "username", "unknown"),
            )

    return {"ok": sent > 0, "sent": sent, "failed": failed}


def _crear_notificacion(user, titulo, mensaje, url="/dashboard/notificaciones/", enviar_push=False):
    if not user or not getattr(user, "is_authenticated", False):
        return None

    notif = None

    if Notificacion is not None:
        try:
            notif = Notificacion.objects.create(
                user=user,
                titulo=titulo,
                mensaje=mensaje,
                url=url,
                leida=False,
            )
        except Exception:
            logger.exception(
                "No se pudo crear Notificacion para user=%s",
                getattr(user, "username", "unknown"),
            )

    if enviar_push:
        try:
            _send_push_to_user(
                user=user,
                title=titulo,
                body=mensaje,
                url=url or "/dashboard/notificaciones/",
                tag=f"notif-{user.pk}",
            )
        except Exception:
            logger.exception(
                "No se pudo enviar push para user=%s",
                getattr(user, "username", "unknown"),
            )

    return notif


def _actualizar_alertas_inventario_contratos(user):
    """Genera como máximo una alerta diaria por inventario en sitio próximo al mínimo."""
    if Notificacion is None or not getattr(user, "is_authenticated", False):
        return 0
    try:
        qs = InventarioContrato.objects.filter(
            contrato__activo=True,
            contrato__quimicos_proveedor="jvaqua",
            contrato__quimicos_almacenamiento="contrato",
        ).select_related("contrato__cliente", "contrato__tecnico_designado__user", "contrato__responsable_reposicion__user", "insumo")
        if es_trabajador(user):
            trabajador = getattr(user, "trabajador", None)
            if not trabajador:
                return 0
            qs = qs.filter(Q(contrato__responsable_reposicion=trabajador) | Q(contrato__responsable_reposicion__isnull=True, contrato__tecnico_designado=trabajador))
        elif not es_admin(user):
            return 0

        hoy = timezone.localdate()
        creadas = 0
        for inv in qs:
            dias = inv.dias_hasta_minimo
            estimado = inv.stock_estimado
            requiere = estimado <= Decimal(inv.stock_minimo or 0) or (dias is not None and dias <= 3)
            if not requiere:
                continue
            referencia = min(hoy.toordinal() * 1000 + (inv.pk % 1000), 2147483647)
            titulo = f"⚠ Reposición · {inv.contrato.cliente}"
            if estimado <= Decimal(inv.stock_minimo or 0):
                mensaje = f"{inv.insumo.nombre} está en mínimo: {estimado:.3f} {inv.insumo.unidad_corta}."
            else:
                mensaje = f"{inv.insumo.nombre} llegará al mínimo en aproximadamente {dias} días."
            url_alerta = (
                f"/dashboard/mi-inventario/contrato/{inv.contrato_id}/"
                if es_trabajador(user) else f"/dashboard/contratos/{inv.contrato_id}/#inventario-sitio"
            )
            _, creado = Notificacion.objects.get_or_create(
                user=user, tipo="general", referencia_id=referencia,
                defaults={"titulo": titulo, "mensaje": mensaje, "url": url_alerta, "leida": False},
            )
            creadas += int(creado)
        return creadas
    except Exception:
        logger.exception("No se pudieron actualizar las alertas de inventario por contrato.")
        return 0


def _actualizar_seguimientos_asistente(user):
    """Genera recordatorios de seguimiento vencidos del Asistente Técnico."""
    try:
        from asistente_tecnico.services import generar_recordatorios_seguimiento
        return generar_recordatorios_seguimiento(user=user, crear_notificacion=_crear_notificacion)
    except Exception:
        logger.exception("No se pudieron actualizar los seguimientos del Asistente Técnico.")
        return 0


def _registrar_actividad(user, titulo, descripcion, url=""):
    if ActividadSistema is None:
        return None

    try:
        return ActividadSistema.objects.create(
            user=user if getattr(user, "is_authenticated", False) else None,
            titulo=titulo,
            descripcion=descripcion,
            url=url or "",
        )
    except Exception:
        logger.exception(
            "No se pudo registrar ActividadSistema para user=%s",
            getattr(user, "username", "unknown"),
        )
        return None


def _admins_queryset():
    ids_admins = []

    for user in User.objects.filter(is_active=True):
        try:
            if es_admin(user):
                ids_admins.append(user.id)
        except Exception:
            pass

    return User.objects.filter(id__in=ids_admins)


def _notificar_admins(titulo, mensaje, url="/dashboard/notificaciones/", enviar_push=False, excluir_user_id=None):
    admins = _admins_queryset()

    if excluir_user_id:
        admins = admins.exclude(id=excluir_user_id)

    for admin_user in admins:
        _crear_notificacion(
            user=admin_user,
            titulo=titulo,
            mensaje=mensaje,
            url=url,
            enviar_push=enviar_push,
        )

def _detalle_novedad_mantenimiento(mantenimiento, checklist):
    partes = []
    if checklist.bomba_estado == "novedad":
        partes.append(f"Bomba: {checklist.bomba_novedad.strip() or 'Presenta novedad'}")
    if checklist.filtro_estado == "novedad":
        partes.append(f"Filtro: {checklist.filtro_novedad.strip() or 'Presenta novedad'}")
    observacion = (mantenimiento.observaciones or "").strip()
    if observacion:
        partes.append(f"Observación general: {observacion}")
    return " · ".join(partes)


def _registrar_novedad_mantenimiento(mantenimiento, checklist, usuario):
    detalle = _detalle_novedad_mantenimiento(mantenimiento, checklist)
    if not detalle:
        return None
    novedad, creada = NovedadMantenimiento.objects.get_or_create(
        mantenimiento=mantenimiento,
        defaults={"detalle": detalle, "reportada_por": usuario, "estado": "pendiente"},
    )
    if not creada and novedad.estado != "resuelta":
        novedad.detalle = detalle
        if not novedad.reportada_por_id:
            novedad.reportada_por = usuario
        novedad.save(update_fields=["detalle", "reportada_por", "actualizada_en"])
    return novedad


# ==========================================================
# Helpers operativo admin
# ==========================================================
def _mantenimiento_match_busqueda(mantenimiento, q: str) -> bool:
    if not q:
        return True

    q = q.strip().lower()
    if not q:
        return True

    bloques = [
        str(getattr(mantenimiento, "cliente", "") or ""),
        str(getattr(mantenimiento, "contrato", "") or ""),
        str(getattr(mantenimiento, "estado", "") or ""),
        str(getattr(mantenimiento, "fecha", "") or ""),
        str(getattr(mantenimiento, "observaciones", "") or ""),
    ]

    try:
        for trabajador in mantenimiento.trabajadores.all():
            bloques.append(str(getattr(getattr(trabajador, "user", None), "username", "") or ""))
    except Exception:
        pass

    texto = " ".join(bloques).lower()
    return q in texto


def _filtrar_mantenimientos_por_busqueda(items, q: str):
    if not q:
        return list(items)
    return [m for m in items if _mantenimiento_match_busqueda(m, q)]


def _resumen_trabajadores_desde_listas(dia_list, atrasados, proximos):
    resumen = {}

    def asegurar_trabajador(trabajador):
        trabajador_id = getattr(trabajador, "id", None)
        username = str(getattr(getattr(trabajador, "user", None), "username", "") or "Sin usuario")

        if trabajador_id not in resumen:
            resumen[trabajador_id] = {
                "trabajadores__id": trabajador_id,
                "trabajadores__user__username": username,
                "dia": 0,
                "atrasados": 0,
                "proximos": 0,
            }
        return resumen[trabajador_id]

    for mantenimiento in dia_list:
        try:
            for trabajador in mantenimiento.trabajadores.all():
                asegurar_trabajador(trabajador)["dia"] += 1
        except Exception:
            pass

    for mantenimiento in atrasados:
        try:
            for trabajador in mantenimiento.trabajadores.all():
                asegurar_trabajador(trabajador)["atrasados"] += 1
        except Exception:
            pass

    for mantenimiento in proximos:
        try:
            for trabajador in mantenimiento.trabajadores.all():
                asegurar_trabajador(trabajador)["proximos"] += 1
        except Exception:
            pass

    return sorted(
        resumen.values(),
        key=lambda x: (-x["atrasados"], -x["dia"], -x["proximos"], x["trabajadores__user__username"]),
    )


def _sin_asignar_count(items):
    total = 0
    for m in items:
        try:
            if not m.trabajadores.exists():
                total += 1
        except Exception:
            pass
    return total


def _estadisticas_periodo_operativo(seleccion_qs, trabajadores):
    if not trabajadores:
        return []
    # La subconsulta conserva los filtros originales, incluso el trabajador seleccionado.
    ids = seleccion_qs.order_by().values("pk")
    filas = Mantenimiento.trabajadores.through.objects.filter(
        mantenimiento_id__in=ids, trabajador_id__in=[t.pk for t in trabajadores]
    ).order_by().values("trabajador_id").annotate(
        total=Count("mantenimiento_id", distinct=True),
        realizados=Count("mantenimiento_id", filter=Q(mantenimiento__estado="realizado"), distinct=True),
        pendientes=Count("mantenimiento_id", filter=Q(mantenimiento__estado="pendiente"), distinct=True),
    )
    por_trabajador = {fila["trabajador_id"]: fila for fila in filas}
    resultado = []
    for t in trabajadores:
        datos = por_trabajador.get(t.pk)
        if not datos or not datos["total"]:
            continue
        resultado.append({
            "id": t.pk, "nombre": t.user.get_full_name() or t.user.username,
            "total": datos["total"], "realizados": datos["realizados"],
            "pendientes": datos["pendientes"],
            "cumplimiento": round(datos["realizados"] / datos["total"] * 100, 1),
        })
    return resultado


def _clasificar_estado_trabajador(carga_hoy, atrasados, proximos):
    carga_total = carga_hoy + atrasados + proximos

    if atrasados > 0 or carga_hoy >= 3 or carga_total >= 6:
        return "saturado"
    if carga_hoy >= 2 or carga_total >= 3:
        return "media"
    return "libre"


# ==========================================================
# PUSH
# ==========================================================

def _metas_empresa_contexto():
    hoy = timezone.localdate()
    contratos_actuales = Contrato.objects.filter(activo=True, fecha_inicio__lte=hoy).count()
    metas = (
        list(MetaEmpresa.objects.filter(estado__in=["activa", "cumplida"]).order_by("orden", "fecha_fin"))
        if MetaEmpresa is not None else []
    )

    resultado = []
    objetivo_anterior = 0
    for meta in metas:
        actual = contratos_actuales if meta.metrica == "contratos_activos" else 0
        faltan = max(meta.objetivo - actual, 0)
        dias_restantes = max((meta.fecha_fin - hoy).days, 0)
        semanas_restantes = max(dias_restantes / 7, 0)
        meses_restantes = max(dias_restantes / 30.4375, 0)

        # Para metas futuras, el esfuerzo incremental parte del objetivo anterior,
        # no del valor actual de hoy. Así cada cierre anual parte de la meta anterior.
        if hoy < meta.fecha_inicio:
            base_calculo = objetivo_anterior
            faltan_plan = max(meta.objetivo - base_calculo, 0)
            duracion_dias = max((meta.fecha_fin - meta.fecha_inicio).days + 1, 1)
            semanas_plan = duracion_dias / 7
            meses_plan = duracion_dias / 30.4375
        else:
            faltan_plan = faltan
            semanas_plan = semanas_restantes
            meses_plan = meses_restantes

        por_semana = (faltan_plan / semanas_plan) if semanas_plan > 0 else 0
        por_mes = (faltan_plan / meses_plan) if meses_plan > 0 else 0
        progreso = min((actual / meta.objetivo * 100) if meta.objetivo else 0, 100)

        if actual >= meta.objetivo:
            semaforo = "cumplida"
        elif hoy > meta.fecha_fin:
            semaforo = "atrasada"
        else:
            semaforo = "en_curso"

        resultado.append({
            "obj": meta,
            "actual": actual,
            "faltan": faltan,
            "progreso": progreso,
            "dias_restantes": dias_restantes,
            "por_semana": por_semana,
            "por_mes": por_mes,
            "semaforo": semaforo,
            "futura": hoy < meta.fecha_inicio,
        })
        objetivo_anterior = meta.objetivo

    return {
        "metas_empresa": resultado,
        "contratos_activos_meta": contratos_actuales,
    }



def _serie_evolutiva_contratos_metas(metas, hoy=None):
    """
    Reconstruye la evolución mensual de contratos desde el primer contrato
    registrado hasta la última meta empresarial.

    Azul  = contratos activos reales.
    Rojo  = contratos iniciados que se encontraban perdidos/inactivos en ese corte.
    Verde = trayectoria necesaria desde hoy para alcanzar cada meta futura.

    La reconstrucción histórica contempla fecha de inicio, bajas y reactivaciones.
    """
    hoy = hoy or timezone.localdate()

    contratos = list(
        Contrato.objects.all()
        .only(
            "id", "fecha_inicio", "fecha_inicio_original",
            "fecha_baja", "activo",
        )
        .order_by("id")
    )
    if not contratos:
        return {
            "labels": [],
            "activos": [],
            "perdidos": [],
            "proyectados": [],
            "inicio": None,
            "fin": None,
        }

    reactivaciones_por_contrato = defaultdict(list)
    for r in (
        ReactivacionContrato.objects
        .filter(contrato_id__in=[c.pk for c in contratos])
        .only(
            "contrato_id", "fecha_reactivacion",
            "fecha_baja_anterior", "fecha_inicio_anterior", "fecha_inicio",
        )
        .order_by("contrato_id", "fecha_reactivacion", "id")
    ):
        reactivaciones_por_contrato[r.contrato_id].append(r)

    vidas = []
    primera_fecha = None

    for contrato in contratos:
        reactivaciones = reactivaciones_por_contrato.get(contrato.pk, [])

        candidatos_inicio = [
            contrato.fecha_inicio_original,
            contrato.fecha_inicio,
        ]
        for r in reactivaciones:
            candidatos_inicio.extend([
                r.fecha_inicio_anterior,
                r.fecha_inicio,
                r.fecha_reactivacion,
            ])
        candidatos_inicio = [f for f in candidatos_inicio if f]
        if not candidatos_inicio:
            continue

        inicio_original = min(candidatos_inicio)
        primera_fecha = (
            inicio_original
            if primera_fecha is None
            else min(primera_fecha, inicio_original)
        )

        intervalos = []
        inicio_tramo = inicio_original

        for r in reactivaciones:
            baja = r.fecha_baja_anterior
            if baja and baja > inicio_tramo:
                intervalos.append((inicio_tramo, baja))
            # La reactivación abre un nuevo tramo activo.
            if r.fecha_reactivacion:
                inicio_tramo = r.fecha_reactivacion
            elif r.fecha_inicio:
                inicio_tramo = r.fecha_inicio

        fin_actual = None
        if not contrato.activo:
            fin_actual = contrato.fecha_baja

        # Evitar tramos imposibles por registros históricos incompletos.
        if fin_actual and fin_actual <= inicio_tramo:
            fin_actual = None
        intervalos.append((inicio_tramo, fin_actual))

        vidas.append({
            "inicio": inicio_original,
            "intervalos": intervalos,
        })

    if not vidas or primera_fecha is None:
        return {
            "labels": [],
            "activos": [],
            "perdidos": [],
            "proyectados": [],
            "inicio": None,
            "fin": None,
        }

    metas_ordenadas = sorted(
        [m for m in metas if m.metrica == "contratos_activos"],
        key=lambda m: (m.fecha_fin, m.pk),
    )
    ultima_fecha = max(
        [m.fecha_fin for m in metas_ordenadas] or [hoy]
    )
    if ultima_fecha < hoy:
        ultima_fecha = hoy

    # Generar un punto por mes. El mes actual usa "hoy" para que el valor azul
    # coincida exactamente con el Dashboard, no con una fecha futura del mes.
    puntos = []
    cursor = date(primera_fecha.year, primera_fecha.month, 1)
    ultimo_mes = date(ultima_fecha.year, ultima_fecha.month, 1)
    while cursor <= ultimo_mes:
        fin_mes = date(cursor.year, cursor.month, monthrange(cursor.year, cursor.month)[1])
        if cursor.year == hoy.year and cursor.month == hoy.month:
            corte = hoy
        else:
            corte = min(fin_mes, ultima_fecha)
        puntos.append((cursor, corte))
        if cursor.month == 12:
            cursor = date(cursor.year + 1, 1, 1)
        else:
            cursor = date(cursor.year, cursor.month + 1, 1)

    def esta_activo_en(vida, corte):
        for ini, fin in vida["intervalos"]:
            if ini <= corte and (fin is None or corte < fin):
                return True
        return False

    activos = []
    perdidos = []
    for _, corte in puntos:
        if corte > hoy:
            activos.append(None)
            perdidos.append(None)
            continue

        if corte == hoy:
            # Corte actual = fuente de verdad del sistema.
            activos.append(
                Contrato.objects.filter(activo=True, fecha_inicio__lte=hoy).count()
            )
            perdidos.append(
                Contrato.objects.filter(activo=False, fecha_inicio__lte=hoy).count()
            )
            continue

        iniciados = [v for v in vidas if v["inicio"] <= corte]
        activos_corte = sum(1 for v in iniciados if esta_activo_en(v, corte))
        perdidos_corte = max(len(iniciados) - activos_corte, 0)
        activos.append(activos_corte)
        perdidos.append(perdidos_corte)

    # El dato de HOY debe salir del estado real del contrato en la base,
    # no de una reconstrucción histórica. Además, un contrato futuro marcado
    # activo todavía no cuenta como contrato activo operativo.
    actual_hoy = Contrato.objects.filter(
        activo=True,
        fecha_inicio__lte=hoy,
    ).count()

    perdidos_hoy = Contrato.objects.filter(
        activo=False,
        fecha_inicio__lte=hoy,
    ).count()

    # Trayectoria verde: parte del dato real de hoy y llega de forma lineal
    # a cada objetivo en su fecha exacta.
    anclas = [(hoy, actual_hoy)]
    for meta in metas_ordenadas:
        if meta.fecha_fin > hoy:
            anclas.append((meta.fecha_fin, meta.objetivo))

    proyectados = []
    for _, corte in puntos:
        if corte < hoy or not anclas:
            proyectados.append(None)
            continue
        if corte == hoy:
            proyectados.append(actual_hoy)
            continue

        valor = None
        for i in range(len(anclas) - 1):
            fecha_a, valor_a = anclas[i]
            fecha_b, valor_b = anclas[i + 1]
            if fecha_a <= corte <= fecha_b:
                total_dias = max((fecha_b - fecha_a).days, 1)
                transcurridos = max((corte - fecha_a).days, 0)
                proporcion = transcurridos / total_dias
                valor = valor_a + ((valor_b - valor_a) * proporcion)
                break
        if valor is None and corte > anclas[-1][0]:
            valor = anclas[-1][1]
        proyectados.append(round(valor, 1) if valor is not None else None)

    MESES_CORTOS = [
        "", "Ene", "Feb", "Mar", "Abr", "May", "Jun",
        "Jul", "Ago", "Sep", "Oct", "Nov", "Dic",
    ]
    labels = [
        f"{MESES_CORTOS[mes.month]} {mes.year}"
        for mes, _ in puntos
    ]

    return {
        "labels": labels,
        "activos": activos,
        "perdidos": perdidos,
        "proyectados": proyectados,
        "inicio": primera_fecha,
        "fin": ultima_fecha,
        "actual": actual_hoy,
        "perdidos_actual": perdidos_hoy,
        "objetivo_final": anclas[-1][1] if anclas else actual_hoy,
    }


def _analitica_proyeccion_metas(metas, serie, hoy=None):
    """Proyección ejecutiva basada en crecimiento contractual real y economía actual.

    No escribe datos ni modifica contratos/cartera. Las cifras futuras son estimaciones:
    contratos = tendencia neta histórica reciente; ingresos = ticket mensual vigente;
    utilidad = margen observado de movimientos pagados recientes.
    """
    hoy = hoy or timezone.localdate()
    activos_qs = Contrato.objects.filter(activo=True, fecha_inicio__lte=hoy)
    contratos_actuales = activos_qs.count()
    mrr = activos_qs.aggregate(total=Sum("precio_mensual"))["total"] or Decimal("0.00")
    ticket = (Decimal(mrr) / Decimal(contratos_actuales)) if contratos_actuales else Decimal("0.00")

    # Tendencia neta: diferencias mensuales de contratos activos de los últimos 6 cortes
    # disponibles. Promedio ponderado, dando mayor importancia a los meses recientes.
    activos_hist = [x for x in (serie.get("activos") or []) if x is not None]
    cambios = [activos_hist[i] - activos_hist[i-1] for i in range(1, len(activos_hist))]
    cambios = cambios[-6:]
    if cambios:
        pesos = list(range(1, len(cambios) + 1))
        crecimiento_mensual = sum(c*p for c, p in zip(cambios, pesos)) / sum(pesos)
        promedio_simple = sum(cambios) / len(cambios)
    else:
        crecimiento_mensual = 0.0
        promedio_simple = 0.0

    # Altas/bajas de los últimos 90 días explican la velocidad actual.
    desde_90 = hoy - timedelta(days=90)
    altas_90 = Contrato.objects.filter(fecha_inicio__range=(desde_90, hoy)).count()
    bajas_90 = Contrato.objects.filter(fecha_baja__range=(desde_90, hoy)).count()
    recuperados_90 = ReactivacionContrato.objects.filter(fecha_reactivacion__range=(desde_90, hoy)).count()
    crecimiento_neto_90 = altas_90 + recuperados_90 - bajas_90
    ritmo_90 = crecimiento_neto_90 / 3.0

    # Combina historia mensual (60%) con pulso de 90 días (40%). Evita que un único
    # mes extraordinario domine la proyección. Nunca fuerza crecimiento positivo.
    ritmo_base = (crecimiento_mensual * 0.60) + (ritmo_90 * 0.40)
    if abs(ritmo_base) < 0.05:
        ritmo_base = 0.0
    ritmo_conservador = ritmo_base * 0.65 if ritmo_base >= 0 else ritmo_base * 1.15
    ritmo_acelerado = ritmo_base * 1.35 if ritmo_base >= 0 else ritmo_base * 0.65

    # Economía observada: usamos montos efectivamente marcados como pagados, no IVA
    # contractual futuro. Ventana de 6 meses para estabilizar meses atípicos.
    inicio_6m = hoy - timedelta(days=183)
    ingresos_pagados = Ingreso.objects.filter(
        fecha__range=(inicio_6m, hoy),
    ).exclude(estado=Ingreso.ESTADO_ANULADO).aggregate(total=Sum("monto_pagado"))["total"] or Decimal("0.00")
    egresos_pagados = Egreso.objects.filter(
        fecha__range=(inicio_6m, hoy), aprobado=True,
    ).exclude(estado=Egreso.ESTADO_ANULADO).aggregate(total=Sum("monto_pagado"))["total"] or Decimal("0.00")
    margen_hist = None
    if ingresos_pagados > 0:
        margen_hist = float((Decimal(ingresos_pagados) - Decimal(egresos_pagados)) / Decimal(ingresos_pagados))
        margen_hist = max(-1.0, min(margen_hist, 0.95))

    def add_months(d, n):
        idx = d.year * 12 + (d.month - 1) + n
        y, m0 = divmod(idx, 12)
        return date(y, m0 + 1, 1)

    # Horizonte dinámico: todas las proyecciones llegan hasta el cierre de la última
    # meta empresarial vigente (actualmente diciembre de 2031). No se limita a 24 meses.
    metas_contratos = [m for m in metas if m.metrica == "contratos_activos"]
    fecha_horizonte = max([m.fecha_fin for m in metas_contratos] or [hoy])
    meses = max((fecha_horizonte.year - hoy.year) * 12 + (fecha_horizonte.month - hoy.month), 0)
    labels, actual_line, conservador, tendencia, acelerado = [], [], [], [], []
    ingresos_tendencia, utilidad_tendencia = [], []
    for n in range(0, meses + 1):
        f = add_months(date(hoy.year, hoy.month, 1), n)
        labels.append(f"{['Ene','Feb','Mar','Abr','May','Jun','Jul','Ago','Sep','Oct','Nov','Dic'][f.month-1]} {f.year}")
        actual_line.append(contratos_actuales if n == 0 else None)
        c = max(0, round(contratos_actuales + ritmo_conservador * n, 1))
        t = max(0, round(contratos_actuales + ritmo_base * n, 1))
        a = max(0, round(contratos_actuales + ritmo_acelerado * n, 1))
        conservador.append(c); tendencia.append(t); acelerado.append(a)
        ingreso = Decimal(str(t)) * Decimal(ticket)
        ingresos_tendencia.append(round(float(ingreso), 2))
        utilidad_tendencia.append(round(float(ingreso) * margen_hist, 2) if margen_hist is not None else None)

    meta_referencia = None
    metas_futuras = sorted(
        [m for m in metas if m.metrica == "contratos_activos" and m.fecha_fin >= hoy],
        key=lambda m: (m.fecha_fin, m.pk),
    )
    if metas_futuras:
        meta_referencia = metas_futuras[0]
        meses_meta = max(((meta_referencia.fecha_fin.year-hoy.year)*12 + meta_referencia.fecha_fin.month-hoy.month), 1)
        ritmo_necesario = max((meta_referencia.objetivo - contratos_actuales) / meses_meta, 0)
        proyectado_meta = max(0, contratos_actuales + ritmo_base * meses_meta)
        brecha_meta = proyectado_meta - meta_referencia.objetivo
    else:
        ritmo_necesario = 0.0; proyectado_meta = contratos_actuales; brecha_meta = 0.0

    contratos_12 = tendencia[min(12, len(tendencia)-1)]
    ingreso_12 = ingresos_tendencia[min(12, len(ingresos_tendencia)-1)]
    utilidad_12 = utilidad_tendencia[min(12, len(utilidad_tendencia)-1)]

    # Valor económico de cada meta: responde cuánto facturaría y cuánto podría
    # quedar como utilidad al ALCANZAR cada objetivo, independientemente de si la
    # tendencia actual llega a él. Usa el ticket vigente y el margen observado;
    # es solo analítica y no crea/modifica movimientos financieros.
    metas_financieras = []
    for meta in sorted(metas_contratos, key=lambda m: (m.fecha_fin, m.pk)):
        ingreso_meta = Decimal(meta.objetivo) * Decimal(ticket)
        utilidad_meta = (Decimal(str(margen_hist)) * ingreso_meta) if margen_hist is not None else None
        metas_financieras.append({
            "anio": meta.fecha_fin.year,
            "contratos": meta.objetivo,
            "ingreso_mensual": round(float(ingreso_meta), 2),
            "utilidad_mensual": round(float(utilidad_meta), 2) if utilidad_meta is not None else None,
            "ingreso_anual": round(float(ingreso_meta * Decimal("12")), 2),
            "utilidad_anual": round(float(utilidad_meta * Decimal("12")), 2) if utilidad_meta is not None else None,
        })
    meta_financiera_final = metas_financieras[-1] if metas_financieras else None

    contratos_horizonte = tendencia[-1] if tendencia else contratos_actuales
    ingreso_horizonte = ingresos_tendencia[-1] if ingresos_tendencia else float(mrr)
    utilidad_horizonte = utilidad_tendencia[-1] if utilidad_tendencia else None

    return {
        "mrr_actual": float(mrr),
        "ticket_promedio": float(ticket),
        "crecimiento_mensual": round(ritmo_base, 2),
        "crecimiento_simple": round(promedio_simple, 2),
        "altas_90": altas_90,
        "bajas_90": bajas_90,
        "recuperados_90": recuperados_90,
        "neto_90": crecimiento_neto_90,
        "margen_hist": round(margen_hist * 100, 1) if margen_hist is not None else None,
        "ingresos_pagados_6m": float(ingresos_pagados),
        "egresos_pagados_6m": float(egresos_pagados),
        "contratos_12": contratos_12,
        "ingreso_12": ingreso_12,
        "utilidad_12": utilidad_12,
        "fecha_horizonte": fecha_horizonte,
        "meses_horizonte": meses,
        "contratos_horizonte": contratos_horizonte,
        "ingreso_horizonte": ingreso_horizonte,
        "utilidad_horizonte": utilidad_horizonte,
        "meta_referencia": meta_referencia,
        "ritmo_necesario": round(ritmo_necesario, 2),
        "proyectado_meta": round(proyectado_meta, 1),
        "brecha_meta": round(brecha_meta, 1),
        "grafico_escenarios": json.dumps({
            "labels": labels,
            "conservador": conservador,
            "tendencia": tendencia,
            "acelerado": acelerado,
        }),
        "grafico_financiero": json.dumps({
            "labels": labels,
            "ingresos": ingresos_tendencia,
            "utilidad": utilidad_tendencia,
        }),
        "metas_financieras": metas_financieras,
        "meta_financiera_final": meta_financiera_final,
        "grafico_metas_financieras": json.dumps({
            "labels": [f"{x['contratos']} · {x['anio']}" for x in metas_financieras],
            "ingresos": [x["ingreso_mensual"] for x in metas_financieras],
            "utilidad": [x["utilidad_mensual"] for x in metas_financieras],
        }),
        "hay_base_financiera": margen_hist is not None,
    }

@login_required
def metas_empresa_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    hoy = timezone.localdate()
    contexto = _metas_empresa_contexto()
    metas_modelo = (
        list(MetaEmpresa.objects.filter(estado__in=["activa", "cumplida"]).order_by("orden", "fecha_fin"))
        if MetaEmpresa is not None else []
    )
    serie = _serie_evolutiva_contratos_metas(metas_modelo, hoy=hoy)
    proyeccion = _analitica_proyeccion_metas(metas_modelo, serie, hoy=hoy)

    contexto.update(proyeccion)
    contexto.update({
        "hoy": hoy,
        "grafico_evolucion_contratos": json.dumps({
            "labels": serie["labels"],
            "activos": serie["activos"],
            "perdidos": serie["perdidos"],
            "proyectados": serie["proyectados"],
        }),
        "evolucion_inicio": serie.get("inicio"),
        "evolucion_fin": serie.get("fin"),
        "evolucion_activos_actual": serie.get("actual", 0),
        "evolucion_perdidos_actual": serie.get("perdidos_actual", 0),
        "evolucion_objetivo_final": serie.get("objetivo_final", 0),
    })
    return render(request, "dashboard/metas_empresa.html", contexto)

@login_required
@require_http_methods(["GET"])
def vapid_public_key_view(request):
    key = _clean_str(getattr(settings, "VAPID_PUBLIC_KEY", ""))
    if not key:
        return JsonResponse(
            {"publicKey": "", "warning": "VAPID_PUBLIC_KEY vacío"},
            status=200,
        )
    return JsonResponse({"publicKey": key})


@login_required
@require_http_methods(["GET"])
def push_status_view(request):
    if PushSubscription is None:
        return JsonResponse(
            {"ok": False, "enabled": False, "count": 0, "error": "Modelo PushSubscription no disponible"},
            status=500,
        )

    qs = PushSubscription.objects.filter(user=request.user).order_by("-updated_at", "-created_at")
    return JsonResponse(
        {
            "ok": True,
            "enabled": qs.exists(),
            "count": qs.count(),
        }
    )


@login_required
@require_http_methods(["POST"])
def save_subscription_view(request):
    if PushSubscription is None:
        return JsonResponse(
            {"ok": False, "error": "Modelo PushSubscription no disponible"},
            status=500,
        )

    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"ok": False, "error": "JSON inválido"}, status=400)

    norm = _normalize_subscription_payload(data)
    if not norm:
        return JsonResponse({"ok": False, "error": "Payload incompleto"}, status=400)

    user_agent = (request.META.get("HTTP_USER_AGENT", "") or "").strip()

    try:
        with transaction.atomic():
            obj, created = PushSubscription.objects.update_or_create(
                endpoint=norm["endpoint"],
                defaults={
                    "user": request.user,
                    "p256dh": norm["p256dh"],
                    "auth": norm["auth"],
                    "user_agent": user_agent,
                },
            )
    except Exception as ex:
        logger.exception("Error guardando push subscription para user=%s", request.user.pk)
        return JsonResponse(
            {"ok": False, "error": f"No se pudo guardar la suscripción: {str(ex)}"},
            status=500,
        )

    logger.info(
        "Push subscription guardada user=%s endpoint=%s created=%s",
        request.user.username,
        norm["endpoint"][:80],
        created,
    )

    return JsonResponse(
        {
            "ok": True,
            "created": created,
            "updated": not created,
            "id": obj.id,
            "user": request.user.username,
        },
        status=201 if created else 200,
    )


@login_required
@require_http_methods(["POST"])
def delete_subscription_view(request):
    if PushSubscription is None:
        return JsonResponse(
            {"ok": False, "error": "Modelo PushSubscription no disponible"},
            status=500,
        )

    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"ok": False, "error": "JSON inválido"}, status=400)

    norm = _normalize_subscription_payload(data)
    endpoint = norm.get("endpoint") if norm else _clean_str(data.get("endpoint"))

    if not endpoint:
        return JsonResponse({"ok": False, "error": "Endpoint requerido"}, status=400)

    deleted, _ = PushSubscription.objects.filter(
        user=request.user,
        endpoint=endpoint,
    ).delete()

    return JsonResponse({"ok": True, "deleted": bool(deleted)})


@login_required
@require_http_methods(["GET", "POST"])
def push_test_view(request):
    if request.method == "GET":
        return JsonResponse(
            {"ok": True, "msg": "push_test_view OK. Usa POST para enviar push."}
        )

    # Prueba dirigida al dispositivo actual: nunca enviar a todas las suscripciones
    # antiguas cuando el navegador proporciona su endpoint.
    endpoint = ""
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
        if isinstance(data, dict):
            endpoint = _clean_str(data.get("endpoint"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "JSON inválido"}, status=400)

    if endpoint:
        if PushSubscription is None:
            return JsonResponse({"ok": False, "error": "Suscripciones no disponibles"}, status=500)
        sub = PushSubscription.objects.filter(user=request.user, endpoint=endpoint).first()
        if sub is None:
            return JsonResponse({"ok": False, "error": "Este dispositivo no está registrado. Activa las notificaciones primero."}, status=400)
        private_key = (getattr(settings, "VAPID_PRIVATE_KEY", "") or "").strip()
        if not private_key:
            return JsonResponse({"ok": False, "error": "Falta configurar VAPID_PRIVATE_KEY"}, status=400)
        payload = json.dumps({
            "title": "AQUO 360 · Notificación de prueba",
            "body": "Este dispositivo está recibiendo notificaciones correctamente.",
            "url": "/dashboard/notificaciones/",
            "tag": f"aquo-test-{request.user.pk}",
        })
        try:
            webpush(
                subscription_info={"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                data=payload,
                vapid_private_key=private_key,
                vapid_claims={"sub": (getattr(settings, "VAPID_SUBJECT", "") or "mailto:admin@piscinas-app.local").strip()},
                content_encoding="aes128gcm",
                ttl=60,
            )
            return JsonResponse({"ok": True, "sent": 1, "failed": 0, "device_only": True})
        except WebPushException as ex:
            status = _push_status_code_from_exception(ex)
            if status in (404, 410):
                sub.delete()
            logger.warning("Prueba push fallida usuario=%s status=%s", request.user.pk, status)
            return JsonResponse({"ok": False, "error": "El servicio push rechazó la suscripción. Vuelve a activarla.", "status": status}, status=400)
        except Exception:
            logger.exception("Error en prueba push para usuario=%s", request.user.pk)
            return JsonResponse({"ok": False, "error": "No se pudo enviar la prueba. Revisa la configuración VAPID y los logs."}, status=400)

    result = _send_push_to_user(
        user=request.user,
        title="✅ Prueba Piscinas App",
        body=f"Hola {request.user.username}, tu Push está funcionando 🎉",
        url="/dashboard/notificaciones/",
        tag=f"piscinas-{request.user.username}",
    )

    if not result.get("ok"):
        return JsonResponse(result, status=400)

    return JsonResponse(result)


# -------------------
# Centro de Acciones del administrador
# -------------------
def _centro_acciones_contexto():
    """Construye prioridades diarias sin duplicar la lógica financiera."""
    hoy = timezone.localdate()
    proximos_tres_dias = hoy + timedelta(days=3)
    limite_programacion = hoy + timedelta(days=7)

    facturas_base = list(
        Factura.objects
        .exclude(estado=Factura.ESTADO_ANULADA)
        .filter(
            Q(fecha_vencimiento__lte=hoy)
            | Q(fecha_cobro_desde__lte=proximos_tres_dias)
        )
        .select_related("cliente", "contrato")
        .prefetch_related("pagos")
        .order_by("fecha_vencimiento", "id")
    )
    facturas_pendientes = [f for f in facturas_base if f.saldo > 0]

    cobros_vencidos = [
        f for f in facturas_pendientes
        if f.fecha_vencimiento and f.fecha_vencimiento < hoy
    ]
    cobros_hoy = [
        f for f in facturas_pendientes
        if (
            (f.fecha_cobro_desde and f.fecha_cobro_desde <= hoy <= f.fecha_vencimiento)
            or f.fecha_vencimiento == hoy
        )
    ]
    ids_prioridad = {f.pk for f in cobros_vencidos + cobros_hoy}
    cobros_proximos = [
        f for f in facturas_pendientes
        if f.pk not in ids_prioridad
        and f.fecha_cobro_desde
        and hoy < f.fecha_cobro_desde <= proximos_tres_dias
    ]

    # Facturación tributaria es una tarea independiente de Cartera.
    # No depende de que exista una cuenta por cobrar materializada.
    try:
        from finanzas.facturacion_externa import avisos_que_deben_alertar
        facturas_por_emitir = avisos_que_deben_alertar(hoy=hoy)
    except Exception:
        facturas_por_emitir = []

    # Inicio debe resumir exactamente la misma nómina del período que Finanzas > Nómina.
    # Antes se tomaban todas las obligaciones históricas vencidas (<= hoy), lo que podía
    # mostrar trabajadores de meses anteriores y, al mismo tiempo, omitir obligaciones
    # del mes actual cuya fecha de pago todavía no había llegado.
    obligaciones = list(
        ObligacionTrabajador.objects
        .exclude(estado=ObligacionTrabajador.ESTADO_ANULADO)
        .select_related("trabajador", "trabajador__user", "contrato", "contrato__cliente")
        .prefetch_related("pagos")
        .filter(
            fecha_pago_programada__year=hoy.year,
            fecha_pago_programada__month=hoy.month,
        )
        .order_by("fecha_pago_programada", "trabajador_id", "id")
    )
    nomina_por_trabajador = {}
    for obligacion in obligaciones:
        saldo = max(
            obligacion.valor_acordado - sum(
                (p.monto for p in obligacion.pagos.all() if p.activo),
                Decimal("0.00"),
            ),
            Decimal("0.00"),
        )
        if saldo <= 0:
            continue
        clave = obligacion.trabajador_id
        fila = nomina_por_trabajador.setdefault(
            clave,
            {
                "trabajador": obligacion.trabajador,
                "saldo": Decimal("0.00"),
                "cantidad": 0,
                "fecha_mas_antigua": obligacion.fecha_pago_programada,
            },
        )
        fila["saldo"] += saldo
        fila["cantidad"] += 1
        if obligacion.fecha_pago_programada < fila["fecha_mas_antigua"]:
            fila["fecha_mas_antigua"] = obligacion.fecha_pago_programada
    nomina_pendiente = sorted(
        nomina_por_trabajador.values(),
        key=lambda item: (item["fecha_mas_antigua"], str(item["trabajador"])),
    )

    mantenimientos_hoy_qs = (
        Mantenimiento.objects
        .filter(fecha=hoy)
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores")
        .order_by("estado", "id")
    )
    mantenimientos_hoy = list(mantenimientos_hoy_qs)
    mantenimientos_atrasados = list(
        Mantenimiento.objects
        .filter(fecha__lt=hoy, estado="pendiente")
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores")
        .order_by("fecha", "id")[:10]
    )
    mantenimientos_sin_asignar = list(
        Mantenimiento.objects
        .filter(fecha__lte=hoy, estado="pendiente", trabajadores__isnull=True)
        .select_related("cliente", "contrato")
        .order_by("fecha", "id")
        .distinct()[:10]
    )

    contratos_programacion = list(
        Contrato.objects
        .filter(activo=True, generacion_automatica=True)
        .filter(models.Q(programado_hasta__isnull=True) | models.Q(programado_hasta__lte=limite_programacion))
        .select_related("cliente", "tecnico_designado", "tecnico_designado__user")
        .order_by("programado_hasta", "id")[:10]
    )

    actividad_reciente = []
    if ActividadSistema is not None:
        actividad_reciente = list(
            ActividadSistema.objects.select_related("user").all()[:8]
        )

    total_acciones = (
        len(cobros_vencidos)
        + len(cobros_hoy)
        + len(facturas_por_emitir)
        + len(nomina_pendiente)
        + len(mantenimientos_atrasados)
        + len(mantenimientos_sin_asignar)
        + len(contratos_programacion)
    )

    return {
        "hoy": hoy,
        "cobros_vencidos": cobros_vencidos[:6],
        "cobros_hoy": cobros_hoy[:6],
        "cobros_proximos": cobros_proximos[:5],
        "cantidad_cobros_vencidos": len(cobros_vencidos),
        "cantidad_cobros_hoy": len(cobros_hoy),
        "facturas_por_emitir": facturas_por_emitir[:6],
        "cantidad_facturas_por_emitir": len(facturas_por_emitir),
        "nomina_pendiente": nomina_pendiente[:6],
        "cantidad_trabajadores_pendientes": len(nomina_pendiente),
        "total_nomina_pendiente": sum((x["saldo"] for x in nomina_pendiente), Decimal("0.00")),
        "mantenimientos_hoy": mantenimientos_hoy[:8],
        "cantidad_mantenimientos_hoy": len(mantenimientos_hoy),
        "cantidad_mantenimientos_pendientes_hoy": sum(1 for m in mantenimientos_hoy if m.estado == "pendiente"),
        "cantidad_mantenimientos_realizados_hoy": sum(1 for m in mantenimientos_hoy if m.estado == "realizado"),
        "mantenimientos_atrasados": mantenimientos_atrasados,
        "cantidad_mantenimientos_atrasados": Mantenimiento.objects.filter(fecha__lt=hoy, estado="pendiente").count(),
        "mantenimientos_sin_asignar": mantenimientos_sin_asignar,
        "cantidad_mantenimientos_sin_asignar": Mantenimiento.objects.filter(fecha__lte=hoy, estado="pendiente", trabajadores__isnull=True).distinct().count(),
        "contratos_programacion": contratos_programacion,
        "cantidad_contratos_programacion": len(contratos_programacion),
        "actividad_reciente": actividad_reciente,
        "total_acciones": total_acciones,
    }


# -------------------
# INICIO por rol (menú)
# -------------------
@login_required
def inicio_view(request):
    ctx = {"VAPID_PUBLIC_KEY": getattr(settings, "VAPID_PUBLIC_KEY", "")}

    if es_admin(request.user):
        ctx["es_admin"] = True
        notificar_movimientos_recurrentes_proximos()
        notificar_trabajadores_mantenimientos_hoy()
        try:
            from finanzas.alertas_financieras import generar_alertas_financieras
            generar_alertas_financieras(enviar_push=True)
        except Exception:
            logger.exception("No se pudieron actualizar las alertas financieras al abrir el Centro de Acciones.")
        ctx.update(_centro_acciones_contexto())
        if MetaEmpresa is not None:
            ctx.update(_metas_empresa_contexto())
        return render(request, "dashboard/home_admin.html", ctx)

    if es_trabajador(request.user):
        ctx["es_admin"] = False
        notificar_trabajadores_mantenimientos_hoy()
        _actualizar_seguimientos_asistente(request.user)
        _actualizar_alertas_inventario_contratos(request.user)
        ctx.update(_inicio_trabajador_contexto(request.user))
        return render(request, "dashboard/home_trabajador.html", ctx)

    return render(request, "dashboard/no_autorizado.html", status=403)



def _nombre_usuario(user):
    nombre = (user.get_full_name() or "").strip()
    return nombre or user.username


def _inicio_trabajador_contexto(user):
    hoy = timezone.localdate()
    trabajador = getattr(user, "trabajador", None)
    if not trabajador:
        # Un usuario del grupo Trabajadores sin ficha vinculada no debe romper
        # el portal ni dejar indicadores en blanco. No se inventa una ficha: la
        # vinculación debe corregirse desde administración para preservar el
        # historial y las responsabilidades del trabajador correcto.
        return {
            "hoy": hoy,
            "nombre_trabajador": _nombre_usuario(user),
            "mantenimientos_pendientes_hoy": 0,
            "mantenimientos_realizados_hoy": 0,
            "mantenimientos_atrasados": 0,
            "ordenes_hoy": 0,
            "ordenes_pendientes": 0,
            "seguimientos_pendientes": 0,
            "proximo_pago": None,
            "inventario_productos": 0,
            "inventarios_sitio": [],
            "inventarios_sitio_total": 0,
            "inventarios_sitio_criticos": 0,
            "acciones_trabajador": [{
                "tipo": "warning",
                "icono": "bi-person-exclamation",
                "titulo": "Perfil laboral pendiente de vinculación",
                "texto": "Tu usuario existe, pero todavía no está vinculado a tu ficha de trabajador. Administración debe vincularlo para mostrar asignaciones, inventarios y pagos.",
            }],
            "consejo_jvaqua": None,
            "perfil_trabajador_vinculado": False,
        }

    mantenimientos = Mantenimiento.objects.filter(trabajadores=trabajador)
    ordenes = OrdenTrabajo.objects.filter(trabajador=trabajador)
    pendientes_hoy = mantenimientos.filter(fecha=hoy, estado="pendiente").count()
    realizados_hoy = mantenimientos.filter(fecha=hoy, estado="realizado").count()
    atrasados = mantenimientos.filter(fecha__lt=hoy, estado="pendiente").count()
    ordenes_hoy = ordenes.filter(fecha=hoy).exclude(estado__in=["completada", "cancelada"]).count()
    ordenes_pendientes = ordenes.exclude(estado__in=["completada", "cancelada"]).count()

    seguimientos = 0
    if CasoAsistenteTecnico is not None:
        seguimientos = CasoAsistenteTecnico.objects.filter(
            user=user,
            resultado="pendiente",
            seguimiento_programado_para__isnull=False,
            seguimiento_programado_para__lte=timezone.now(),
        ).count()

    proximo_pago = (
        ObligacionTrabajador.objects.filter(
            trabajador=trabajador,
            estado__in=[ObligacionTrabajador.ESTADO_PENDIENTE, ObligacionTrabajador.ESTADO_PARCIAL],
            fecha_pago_programada__gte=hoy,
        ).order_by("fecha_pago_programada", "id").first()
    )
    if proximo_pago is None:
        proximo_pago = (
            ObligacionTrabajador.objects.filter(
                trabajador=trabajador,
                estado__in=[ObligacionTrabajador.ESTADO_PENDIENTE, ObligacionTrabajador.ESTADO_PARCIAL],
            ).order_by("fecha_pago_programada", "id").first()
        )

    inventario_productos = InventarioTrabajador.objects.filter(trabajador=trabajador, stock__gt=0).count()

    # Responsabilidades de inventario en sitio son independientes de los
    # mantenimientos. El responsable explícito manda; el técnico designado solo
    # actúa como respaldo cuando no existe responsable específico.
    contratos_reposicion = list(
        Contrato.objects.filter(
            activo=True,
            quimicos_proveedor="jvaqua",
            quimicos_almacenamiento="contrato",
        )
        .filter(
            Q(responsable_reposicion=trabajador)
            | Q(responsable_reposicion__isnull=True, tecnico_designado=trabajador)
        )
        .select_related("cliente")
        .order_by("cliente__nombre", "id")
    )
    ids_reposicion = [c.pk for c in contratos_reposicion]
    stocks_sitio = list(
        InventarioContrato.objects.filter(contrato_id__in=ids_reposicion)
        .select_related("contrato__cliente", "insumo")
        .order_by("contrato__cliente__nombre", "insumo__nombre")
    )
    stocks_por_contrato = defaultdict(list)
    for stock in stocks_sitio:
        stocks_por_contrato[stock.contrato_id].append(stock)

    inventarios_sitio = []
    inventarios_sitio_criticos = 0
    for contrato in contratos_reposicion:
        stocks = stocks_por_contrato.get(contrato.pk, [])
        criticos = sum(1 for stock in stocks if stock.estado_stock in {"critico", "agotado"})
        inventarios_sitio_criticos += criticos
        inventarios_sitio.append({"contrato": contrato, "stocks": stocks, "criticos": criticos})

    consejo = None
    try:
        from asistente_tecnico.models import ConsejoJVAQUA
        consejo = ConsejoJVAQUA.objects.filter(activo=True).order_by("orden", "id").first()
    except Exception:
        consejo = None

    acciones = []
    if atrasados:
        acciones.append({"tipo":"danger","icono":"bi-exclamation-triangle-fill","titulo":f"{atrasados} mantenimiento(s) atrasado(s)","texto":"Revísalos antes de continuar con la agenda de hoy."})
    if pendientes_hoy:
        acciones.append({"tipo":"primary","icono":"bi-calendar-check-fill","titulo":f"{pendientes_hoy} mantenimiento(s) pendiente(s) hoy","texto":"Consulta tu ruta y completa los registros asignados."})
    if ordenes_pendientes:
        acciones.append({"tipo":"warning","icono":"bi-tools","titulo":f"{ordenes_pendientes} orden(es) de trabajo pendiente(s)","texto":"Las órdenes extraordinarias están dentro de tu agenda de mantenimientos."})
    if seguimientos:
        acciones.append({"tipo":"info","icono":"bi-cpu-fill","titulo":f"{seguimientos} seguimiento(s) del Asistente","texto":"Cuéntanos cómo terminó el tratamiento para mejorar las recomendaciones."})
    if inventarios_sitio_criticos:
        acciones.append({"tipo":"warning","icono":"bi-box-seam-fill","titulo":f"{inventarios_sitio_criticos} producto(s) de inventario en sitio requieren atención","texto":"Revisa los contratos donde eres responsable de reposición."})

    return {
        "hoy": hoy,
        "nombre_trabajador": _nombre_usuario(user),
        "mantenimientos_pendientes_hoy": pendientes_hoy,
        "mantenimientos_realizados_hoy": realizados_hoy,
        "mantenimientos_atrasados": atrasados,
        "ordenes_hoy": ordenes_hoy,
        "ordenes_pendientes": ordenes_pendientes,
        "seguimientos_pendientes": seguimientos,
        "proximo_pago": proximo_pago,
        "inventario_productos": inventario_productos,
        "inventarios_sitio": inventarios_sitio,
        "inventarios_sitio_total": len(inventarios_sitio),
        "inventarios_sitio_criticos": inventarios_sitio_criticos,
        "acciones_trabajador": acciones[:4],
        "consejo_jvaqua": consejo,
        "perfil_trabajador_vinculado": True,
    }


def _estadisticas_trabajadores(trabajadores, inicio_mes, hoy):
    ids = [t.pk for t in trabajadores]
    if not ids:
        return {}
    periodo = dict(fecha__gte=inicio_mes, fecha__lte=hoy)
    mantenimientos = {
        f["trabajadores"]: f for f in Mantenimiento.objects.filter(
            trabajadores__in=ids, **periodo).order_by().values("trabajadores").annotate(
                mantenimientos_mes=Count("pk", filter=Q(estado="realizado")),
                mantenimientos_programados=Count("pk"),
                mantenimientos_pendientes=Count("pk", filter=~Q(estado="realizado")),
                mantenimientos_atrasados=Count("pk", filter=~Q(estado="realizado") & Q(fecha__lt=hoy)),
            )
    }
    def conteos(qs, campo):
        return dict(qs.order_by().values(campo).annotate(n=Count("pk")).values_list(campo, "n"))

    ordenes = conteos(OrdenTrabajo.objects.filter(trabajador_id__in=ids, estado="completada", **periodo), "trabajador_id")
    inventario = conteos(InventarioTrabajador.objects.filter(trabajador_id__in=ids, stock__gt=0), "trabajador_id")
    contratos = conteos(Contrato.objects.filter(tecnico_designado_id__in=ids, activo=True), "tecnico_designado_id")
    pagos = dict(PagoTrabajador.objects.filter(obligacion__trabajador_id__in=ids, activo=True, **periodo)
                 .order_by().values("obligacion__trabajador_id").annotate(n=Sum("monto"))
                 .values_list("obligacion__trabajador_id", "n"))
    return {pk: {
        **{campo: mantenimientos.get(pk, {}).get(campo, 0) for campo in (
            "mantenimientos_mes", "mantenimientos_programados", "mantenimientos_pendientes", "mantenimientos_atrasados")},
        "ordenes_mes": ordenes.get(pk, 0),
        "inventario_productos_count": inventario.get(pk, 0),
        "contratos_activos_count": contratos.get(pk, 0),
        "pagos_mes": pagos.get(pk) or Decimal("0.00"),
    } for pk in ids}


@login_required
def trabajadores_list_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    hoy = timezone.localdate()
    inicio_mes = hoy.replace(day=1)
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    trabajadores_qs = Trabajador.objects.select_related("user", "ciudad_principal").prefetch_related("ciudades_habilitadas").order_by("-activo", "user__first_name", "user__username")
    if ciudad_id.isdigit():
        trabajadores_qs = trabajadores_qs.filter(Q(ciudad_principal_id=ciudad_id) | Q(ciudades_habilitadas__id=ciudad_id)).distinct()
    trabajadores = list(trabajadores_qs)
    # Estadísticas del periodo actual, con la misma fecha de corte para todo el equipo.
    total_contratos = total_realizados = total_programados = total_atrasados = 0
    total_pagos = Decimal("0.00")
    estadisticas = _estadisticas_trabajadores(trabajadores, inicio_mes, hoy)
    for t in trabajadores:
        for campo, valor in estadisticas[t.pk].items():
            setattr(t, campo, valor)
        t.cumplimiento_pct = round(100 * t.mantenimientos_mes / t.mantenimientos_programados) if t.mantenimientos_programados else None
        total_contratos += t.contratos_activos_count
        total_realizados += t.mantenimientos_mes
        total_programados += t.mantenimientos_programados
        total_atrasados += t.mantenimientos_atrasados
        total_pagos += t.pagos_mes
    resumen = {
        "personal": sum(1 for t in trabajadores if t.activo),
        "contratos": total_contratos, "realizados": total_realizados,
        "programados": total_programados, "atrasados": total_atrasados,
        "cumplimiento": round(total_realizados * 100 / total_programados) if total_programados else None,
        "pagos": total_pagos,
    }
    return render(request, "dashboard/trabajadores_list.html", {
        "trabajadores": trabajadores, "resumen": resumen, "hoy": hoy,
        "ciudades": Ciudad.objects.filter(activa=True), "ciudad_id": ciudad_id,
    })


def _rango_trabajador_request(request):
    desde = parse_date(request.GET.get("desde") or "")
    hasta = parse_date(request.GET.get("hasta") or "")
    if desde and hasta and desde > hasta:
        desde, hasta = hasta, desde
    return desde, hasta


def _trabajador_expediente_contexto(trabajador, desde=None, hasta=None):
    m_qs = Mantenimiento.objects.filter(trabajadores=trabajador).select_related("cliente", "contrato").order_by("-fecha", "-id")
    o_qs = OrdenTrabajo.objects.filter(trabajador=trabajador).select_related("contrato", "cliente", "tipo").order_by("-fecha", "-id")
    ob_qs = ObligacionTrabajador.objects.filter(trabajador=trabajador).select_related("contrato", "contrato__cliente").order_by("-fecha_pago_programada", "-id")
    pag_qs = PagoTrabajador.objects.filter(obligacion__trabajador=trabajador, activo=True).select_related("obligacion", "obligacion__contrato", "obligacion__contrato__cliente").order_by("-fecha", "-id")
    usos_qs = UsoInsumo.objects.filter(trabajador=trabajador).select_related("insumo", "mantenimiento", "mantenimiento__cliente").order_by("-mantenimiento__fecha", "-id")
    if desde:
        m_qs=m_qs.filter(fecha__gte=desde); o_qs=o_qs.filter(fecha__gte=desde); ob_qs=ob_qs.filter(fecha_pago_programada__gte=desde); pag_qs=pag_qs.filter(fecha__gte=desde); usos_qs=usos_qs.filter(mantenimiento__fecha__gte=desde)
    if hasta:
        m_qs=m_qs.filter(fecha__lte=hasta); o_qs=o_qs.filter(fecha__lte=hasta); ob_qs=ob_qs.filter(fecha_pago_programada__lte=hasta); pag_qs=pag_qs.filter(fecha__lte=hasta); usos_qs=usos_qs.filter(mantenimiento__fecha__lte=hasta)

    inventario = InventarioTrabajador.objects.filter(trabajador=trabajador).select_related("insumo").filter(stock__gt=0).order_by("insumo__nombre")
    contratos_asignados = Contrato.objects.filter(tecnico_designado=trabajador).select_related("cliente").order_by("-activo", "cliente__nombre")
    contratos_activos_total = contratos_asignados.filter(activo=True).count()
    anticipos = AnticipoTrabajador.objects.filter(trabajador=trabajador).order_by("-fecha", "-id")
    if desde:
        anticipos = anticipos.filter(fecha__gte=desde)
    if hasta:
        anticipos = anticipos.filter(fecha__lte=hasta)
    pagos_total = pag_qs.aggregate(total=Sum("monto"))["total"] or Decimal("0.00")
    anticipos_total = anticipos.aggregate(total=Sum("monto"))["total"] or Decimal("0.00")
    obligaciones_total = ob_qs.exclude(estado=ObligacionTrabajador.ESTADO_ANULADO).aggregate(total=Sum("valor_acordado"))["total"] or Decimal("0.00")
    casos=[]; total_lecciones=0; completadas=0
    try:
        from asistente_tecnico.models import ProgresoLeccion, LeccionAcademia
        casos_qs = CasoAsistenteTecnico.objects.filter(trabajador=trabajador).order_by("-creado_en") if CasoAsistenteTecnico else []
        if CasoAsistenteTecnico:
            if desde:
                casos_qs = casos_qs.filter(creado_en__date__gte=desde)
            if hasta:
                casos_qs = casos_qs.filter(creado_en__date__lte=hasta)
            casos = list(casos_qs[:30])
        total_lecciones = LeccionAcademia.objects.filter(publicada=True, categoria__activa=True).count()
        completadas = ProgresoLeccion.objects.filter(user=trabajador.user, completada=True, leccion__publicada=True, leccion__categoria__activa=True).count()
    except Exception:
        pass
    academia_pct = round((completadas / total_lecciones * 100), 0) if total_lecciones else 0
    realizados = m_qs.filter(estado="realizado").count()
    total_m = m_qs.count()
    ordenes_comp = o_qs.filter(estado="completada").count()
    return {
        "trabajador": trabajador, "desde": desde, "hasta": hasta,
        "mantenimientos": m_qs[:100], "ordenes": o_qs[:100], "obligaciones": ob_qs[:100], "pagos": pag_qs[:100],
        "inventario": inventario, "usos": usos_qs[:100], "casos_asistente": casos,
        "contratos_asignados": contratos_asignados, "anticipos": anticipos[:100],
        "mantenimientos_total": total_m, "mantenimientos_realizados": realizados,
        "cumplimiento_pct": round(realizados/total_m*100, 1) if total_m else 0,
        "ordenes_total": o_qs.count(), "ordenes_completadas": ordenes_comp,
        "pagos_total": pagos_total, "anticipos_total": anticipos_total, "obligaciones_total": obligaciones_total,
        "contratos_asignados_total": contratos_asignados.count(), "contratos_activos_total": contratos_activos_total, "inventario_productos": inventario.count(), "academia_completadas": completadas,
        "academia_total": total_lecciones, "academia_pct": academia_pct,
    }


@login_required
def trabajador_detalle_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = get_object_or_404(Trabajador.objects.select_related("user", "ciudad_principal"), pk=pk)

    if request.method == "POST":
        accion = (request.POST.get("accion") or "").strip()
        if accion == "guardar_foto_perfil":
            foto = request.FILES.get("foto_perfil")
            if not foto:
                messages.error(request, "Selecciona una imagen para el perfil del trabajador.")
            elif getattr(foto, "size", 0) > 5 * 1024 * 1024:
                messages.error(request, "La fotografía no puede superar los 5 MB.")
            elif getattr(foto, "content_type", "") and not foto.content_type.startswith("image/"):
                messages.error(request, "El archivo seleccionado debe ser una imagen.")
            else:
                if trabajador.foto_perfil:
                    try:
                        trabajador.foto_perfil.delete(save=False)
                    except Exception:
                        pass
                trabajador.foto_perfil = foto
                trabajador.save(update_fields=["foto_perfil"])
                messages.success(request, "Fotografía de perfil actualizada correctamente.")
            return redirect("trabajador_detalle", pk=trabajador.pk)

        if accion == "eliminar_foto_perfil":
            if trabajador.foto_perfil:
                try:
                    trabajador.foto_perfil.delete(save=False)
                except Exception:
                    pass
                trabajador.foto_perfil = None
                trabajador.save(update_fields=["foto_perfil"])
                messages.success(request, "Fotografía de perfil eliminada.")
            return redirect("trabajador_detalle", pk=trabajador.pk)

    desde, hasta = _rango_trabajador_request(request)
    ctx = _trabajador_expediente_contexto(trabajador, desde, hasta)
    return render(request, "dashboard/trabajador_detalle.html", ctx)


@login_required
def trabajador_expediente_pdf_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = get_object_or_404(Trabajador.objects.select_related("user"), pk=pk)
    desde, hasta = _rango_trabajador_request(request)
    seccion = (request.GET.get("seccion") or "completo").strip().lower()
    ctx = _trabajador_expediente_contexto(trabajador, desde, hasta)
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
    from io import BytesIO
    buffer=BytesIO()
    nombre=_nombre_usuario(trabajador.user)
    doc=SimpleDocTemplate(buffer,pagesize=A4,rightMargin=14*mm,leftMargin=14*mm,topMargin=24*mm,bottomMargin=14*mm)
    styles=getSampleStyleSheet(); styles.add(ParagraphStyle(name='CenterSmall', parent=styles['Normal'], alignment=TA_CENTER, textColor=colors.HexColor('#60748c')))
    story=[Paragraph('JVAQUA ERP', styles['Title']), Paragraph('Expediente del trabajador', styles['Heading2']), Paragraph(nombre, styles['Heading1'])]
    periodo = f"Período: {desde.strftime('%d/%m/%Y') if desde else 'Inicio'} - {hasta.strftime('%d/%m/%Y') if hasta else 'Actualidad'}"
    story += [Paragraph(periodo, styles['CenterSmall']), Spacer(1,8)]
    info=[["Usuario", trabajador.user.username],["Teléfono", trabajador.telefono or "—"],["Correo", trabajador.user.email or "—"],["Fecha de ingreso", trabajador.fecha_ingreso.strftime('%d/%m/%Y') if trabajador.fecha_ingreso else "—"],["Estado", "Activo" if trabajador.activo else "Inactivo"],["Último acceso", timezone.localtime(trabajador.user.last_login).strftime('%d/%m/%Y %H:%M') if trabajador.user.last_login else "—"]]
    t=Table(info,colWidths=[45*mm,120*mm]); t.setStyle(TableStyle([('BACKGROUND',(0,0),(0,-1),colors.HexColor('#eef5ff')),('FONTNAME',(0,0),(0,-1),'Helvetica-Bold'),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d8e2ef')),('PADDING',(0,0),(-1,-1),6)])); story += [t,Spacer(1,10)]
    resumen=[["Mantenimientos",ctx['mantenimientos_total']],["Realizados",ctx['mantenimientos_realizados']],["Órdenes",ctx['ordenes_total']],["Órdenes completadas",ctx['ordenes_completadas']],["Pagos registrados",f"${ctx['pagos_total']:.2f}"],["Productos asignados",ctx['inventario_productos']],["Academia",f"{ctx['academia_pct']:.0f}%"]]
    rt=Table(resumen,colWidths=[55*mm,35*mm]); rt.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#0b5ed7')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d8e2ef')),('PADDING',(0,0),(-1,-1),5)])); story += [Paragraph('Resumen',styles['Heading2']),rt,Spacer(1,10)]
    def section(title, headers, rows, widths=None):
        nonlocal story
        story += [Paragraph(title,styles['Heading2'])]
        if not rows:
            story += [Paragraph('Sin registros para el período seleccionado.',styles['Normal']),Spacer(1,8)]; return
        data=[headers]+rows
        tb=Table(data,repeatRows=1,colWidths=widths)
        tb.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#10233f')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('FONTSIZE',(0,0),(-1,-1),7.5),('GRID',(0,0),(-1,-1),.25,colors.HexColor('#d8e2ef')),('VALIGN',(0,0),(-1,-1),'TOP'),('PADDING',(0,0),(-1,-1),4)]))
        story += [tb,Spacer(1,10)]
    if seccion in ('completo','operativo'):
        section('Mantenimientos',['Fecha','Cliente','Estado'],[[m.fecha.strftime('%d/%m/%Y'),str(m.cliente),m.get_estado_display()] for m in ctx['mantenimientos']], [28*mm,105*mm,30*mm])
        section('Órdenes de trabajo',['Fecha','Trabajo','Estado'],[[o.fecha.strftime('%d/%m/%Y'),o.descripcion_corta,o.get_estado_display()] for o in ctx['ordenes']], [28*mm,105*mm,30*mm])
    if seccion in ('completo','nomina','finanzas'):
        section('Pagos',['Fecha','Origen / período','Monto'],[[p.fecha.strftime('%d/%m/%Y'),f"{p.obligacion.concepto_origen} · {p.obligacion.periodo_label}",f"${p.monto:.2f}"] for p in ctx['pagos']], [28*mm,105*mm,30*mm])
    if seccion in ('completo','inventario'):
        section('Inventario asignado',['Producto','Cantidad','Unidad'],[[x.insumo.nombre,f"{x.stock:.3f}",x.insumo.unidad_corta] for x in ctx['inventario']], [105*mm,30*mm,28*mm])
        section('Consumos registrados',['Fecha','Producto','Cantidad'],[[u.mantenimiento.fecha.strftime('%d/%m/%Y'),u.insumo.nombre,f"{u.cantidad_mostrada} {u.unidad_mostrada}"] for u in ctx['usos']], [28*mm,105*mm,30*mm])
    if seccion in ('completo','conocimiento'):
        section('Asistente Técnico',['Fecha','Diagnóstico','Resultado'],[[timezone.localtime(c.creado_en).strftime('%d/%m/%Y'),c.diagnostico,c.get_resultado_display()] for c in ctx['casos_asistente']], [28*mm,105*mm,30*mm])
    story += [Spacer(1,8),Paragraph(f"Generado por JVAQUA ERP · {timezone.localtime().strftime('%d/%m/%Y %H:%M')}",styles['CenterSmall'])]
    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    response=HttpResponse(buffer.getvalue(),content_type='application/pdf')
    response['Content-Disposition']=f'attachment; filename="expediente_trabajador_{trabajador.pk}.pdf"'
    return response

# -------------------
# /dashboard/home/ = pantalla REAL por rol
# -------------------


def _extraer_coordenadas_maps(url):
    """Extrae coordenadas de enlaces de Google Maps, incluyendo enlaces redirigidos."""
    if not url:
        return None
    candidatos = [str(url).strip()]
    # Los enlaces maps.app.goo.gl suelen ocultar las coordenadas tras una redirección.
    if "goo.gl" in candidatos[0] or "maps.app" in candidatos[0]:
        try:
            req = urllib.request.Request(candidatos[0], method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as response:
                candidatos.append(response.geturl())
        except Exception:
            try:
                req = urllib.request.Request(candidatos[0], headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=6) as response:
                    candidatos.append(response.geturl())
            except Exception:
                pass
    patrones = [
        re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"),
        re.compile(r"[?&](?:q|query|destination)=(-?\d+(?:\.\d+)?)(?:%2C|,)(-?\d+(?:\.\d+)?)", re.I),
        re.compile(r"!3d(-?\d+(?:\.\d+)?).*?!4d(-?\d+(?:\.\d+)?)", re.I),
    ]
    for candidato in candidatos:
        texto = unquote(candidato)
        for patron in patrones:
            m = patron.search(texto)
            if m:
                lat, lng = float(m.group(1)), float(m.group(2))
                if -90 <= lat <= 90 and -180 <= lng <= 180:
                    return lat, lng
    return None


def _extraer_coordenadas_texto(*valores):
    """Acepta coordenadas escritas manualmente como -2.12345,-79.98765."""
    patron = re.compile(r"(?<!\d)(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)(?!\d)")
    for valor in valores:
        texto = unquote(str(valor or "").strip())
        if not texto:
            continue
        m = patron.search(texto)
        if not m:
            continue
        try:
            lat, lng = float(m.group(1)), float(m.group(2))
        except (TypeError, ValueError):
            continue
        if -90 <= lat <= 90 and -180 <= lng <= 180:
            return lat, lng
    return None


def _es_plus_code(texto):
    texto = str(texto or "").strip().upper()
    # Soporta códigos cortos como Q4C4+H7G Guayaquil y códigos globales.
    return bool(re.search(r"\b[23456789CFGHJMPQRVWX]{4,8}\+[23456789CFGHJMPQRVWX]{2,3}\b", texto))


def _geocodificar_cliente_google(cliente, api_key, forzar=False):
    """Obtiene y persiste GPS con prioridad: manual > Maps > Plus Code/dirección."""
    if not forzar and cliente.latitud is not None and cliente.longitud is not None:
        return {"lat": float(cliente.latitud), "lng": float(cliente.longitud), "fuente": "guardada"}

    # 1) Coordenadas pegadas directamente en dirección/sector/enlace.
    coords = _extraer_coordenadas_texto(
        cliente.enlace_google_maps, cliente.direccion, cliente.sector_urbanizacion
    )
    fuente = "coordenadas"

    # 2) Coordenadas contenidas dentro de una URL de Google Maps.
    if not coords:
        coords = _extraer_coordenadas_maps(cliente.enlace_google_maps)
        fuente = "enlace"

    # 3) Google Geocoding. Los Plus Codes se consultan primero sin mezclar la
    # dirección postal para evitar que Google intente interpretar el '+' como texto.
    if not coords and api_key:
        consultas = []
        campos = [cliente.direccion, cliente.sector_urbanizacion, cliente.enlace_google_maps]
        for campo in campos:
            if _es_plus_code(campo):
                plus = str(campo).strip()
                if cliente.ciudad and cliente.ciudad.lower() not in plus.lower():
                    plus = f"{plus}, {cliente.ciudad}"
                consultas.append((plus, "plus_code"))
        partes = [cliente.direccion, cliente.sector_urbanizacion, cliente.ciudad, "Ecuador"]
        address = ", ".join(str(x).strip() for x in partes if str(x or "").strip())
        if address:
            consultas.append((address, "geocoding"))

        vistos = set()
        for consulta, tipo in consultas:
            if consulta in vistos:
                continue
            vistos.add(consulta)
            url = "https://maps.googleapis.com/maps/api/geocode/json?" + urlencode({
                "address": consulta,
                "key": api_key,
                "region": "ec",
            })
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "JVAQUA-ERP/1.0"})
                with urllib.request.urlopen(req, timeout=8) as response:
                    data = json.loads(response.read().decode("utf-8") or "{}")
                results = data.get("results") or []
                if data.get("status") == "OK" and results:
                    loc = results[0].get("geometry", {}).get("location", {})
                    lat, lng = float(loc["lat"]), float(loc["lng"])
                    coords = (lat, lng)
                    fuente = tipo
                    break
                logger.info("Geocoding cliente %s (%s): %s", cliente.pk, tipo, data.get("status"))
            except Exception as exc:
                logger.warning("No se pudo geocodificar cliente %s (%s): %s", cliente.pk, tipo, exc)

    if coords:
        cliente.latitud, cliente.longitud = coords
        cliente.save(update_fields=["latitud", "longitud"])
        return {"lat": coords[0], "lng": coords[1], "fuente": fuente}
    return None


def _geocodificar_contrato_google(contrato, api_key, forzar=False):
    """Resuelve GPS de la piscina/contrato sin alterar la ubicación personal del cliente."""
    if not forzar and contrato.latitud is not None and contrato.longitud is not None:
        return {"lat": float(contrato.latitud), "lng": float(contrato.longitud), "fuente": "guardada"}
    class Ubicacion:
        pass
    u=Ubicacion()
    for campo in ("latitud","longitud","enlace_google_maps","direccion","sector_urbanizacion","ciudad"):
        valor=getattr(contrato,campo,None)
        if valor in (None, ""):
            valor=getattr(contrato.cliente,campo,None)
        setattr(u,campo,valor)
    u.pk=f"contrato-{contrato.pk}"
    # Misma lógica, sin guardar en Cliente.
    coords=_extraer_coordenadas_texto(u.enlace_google_maps,u.direccion,u.sector_urbanizacion) or _extraer_coordenadas_maps(u.enlace_google_maps)
    fuente="coordenadas"
    if not coords and api_key:
        consultas=[]
        for campo in (u.direccion,u.sector_urbanizacion,u.enlace_google_maps):
            if _es_plus_code(campo):
                plus=str(campo).strip()
                if u.ciudad and u.ciudad.lower() not in plus.lower(): plus=f"{plus}, {u.ciudad}"
                consultas.append((plus,"plus_code"))
        address=", ".join(str(x).strip() for x in (u.direccion,u.sector_urbanizacion,u.ciudad,"Ecuador") if str(x or "").strip())
        if address: consultas.append((address,"geocoding"))
        for consulta,tipo in consultas:
            url="https://maps.googleapis.com/maps/api/geocode/json?"+urlencode({"address":consulta,"key":api_key,"region":"ec"})
            try:
                req=urllib.request.Request(url,headers={"User-Agent":"JVAQUA-ERP/1.0"})
                with urllib.request.urlopen(req,timeout=8) as response: data=json.loads(response.read().decode("utf-8") or "{}")
                results=data.get("results") or []
                if data.get("status")=="OK" and results:
                    loc=results[0].get("geometry",{}).get("location",{}); coords=(float(loc["lat"]),float(loc["lng"])); fuente=tipo; break
            except Exception as exc:
                logger.warning("No se pudo geocodificar contrato %s: %s",contrato.pk,exc)
    if coords:
        contrato.latitud,contrato.longitud=coords; contrato.save(update_fields=["latitud","longitud"])
        return {"lat":coords[0],"lng":coords[1],"fuente":fuente}
    return None


@login_required
@require_http_methods(["POST"])
def ruta_resolver_coordenadas_view(request):
    """Resuelve GPS faltantes de clientes de la jornada y los guarda permanentemente."""
    if not (es_trabajador(request.user) or es_admin(request.user)):
        return JsonResponse({"ok": False, "error": "No autorizado."}, status=403)
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
        ids = [int(x) for x in (payload.get("cliente_ids") or [])][:30]
        contrato_ids = [int(x) for x in (payload.get("contrato_ids") or [])][:30]
    except Exception:
        return JsonResponse({"ok": False, "error": "Solicitud inválida."}, status=400)

    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    contratos_ruta = Contrato.objects.filter(pk__in=contrato_ids).select_related("cliente")
    clientes_ruta = Cliente.objects.filter(pk__in=ids)
    if not es_admin(request.user):
        # Los identificadores recibidos del navegador nunca son una autorización.
        try:
            trabajador = request.user.trabajador
        except Exception:
            return JsonResponse({"ok": False, "error": "No autorizado."}, status=403)
        contratos_permitidos = Contrato.objects.filter(
            Q(responsable_reposicion=trabajador)
            | Q(pk__in=Mantenimiento.objects.filter(
                trabajadores=trabajador, estado="pendiente"
            ).values("contrato_id"))
        ).values("pk")
        contratos_ruta = contratos_ruta.filter(pk__in=contratos_permitidos)
        clientes_ruta = clientes_ruta.filter(pk__in=Contrato.objects.filter(
            pk__in=contratos_permitidos
        ).values("cliente_id"))
    resultados = {}
    for contrato in contratos_ruta:
        resolved = _geocodificar_contrato_google(contrato, api_key)
        if resolved:
            resultados[f"contrato:{contrato.pk}"] = resolved
    for cliente in clientes_ruta:
        if cliente.latitud is not None and cliente.longitud is not None:
            resultados[str(cliente.pk)] = {"lat": float(cliente.latitud), "lng": float(cliente.longitud), "fuente": "guardada"}
            continue
        resolved = _geocodificar_cliente_google(cliente, api_key)
        if resolved:
            resultados[str(cliente.pk)] = resolved

    return JsonResponse({
        "ok": True,
        "coords": resultados,
        "resueltos": len(resultados),
        "solicitados": len(ids) + len(contrato_ids),
        "geocoding_habilitado": bool(api_key),
    })


@login_required
@require_http_methods(["POST"])
def ruta_matriz_google_view(request):
    """Devuelve tiempos/distancias reales por carretera para la ruta diaria.

    Usa Google Routes API (computeRouteMatrix). La clave se mantiene solo en
    servidor mediante GOOGLE_MAPS_API_KEY. Si no está configurada, el cliente
    conserva su optimización local como fallback.
    """
    if not (es_admin(request.user) or es_trabajador(request.user)):
        return JsonResponse({"ok": False, "error": "No autorizado."}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        return JsonResponse({"ok": False, "error": "Solicitud inválida."}, status=400)

    points = payload.get("points") or []
    if not isinstance(points, list) or len(points) < 2 or len(points) > 25:
        return JsonResponse({"ok": False, "error": "Se requieren entre 2 y 25 puntos."}, status=400)

    clean = []
    try:
        for point in points:
            lat = float(point["lat"]); lng = float(point["lng"])
            if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                raise ValueError
            clean.append((lat, lng))
    except Exception:
        return JsonResponse({"ok": False, "error": "Coordenadas inválidas."}, status=400)

    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not api_key:
        return JsonResponse({"ok": False, "error": "GOOGLE_MAPS_API_KEY no configurada.", "fallback": True}, status=503)

    waypoints = [{"waypoint": {"location": {"latLng": {"latitude": lat, "longitude": lng}}}} for lat, lng in clean]
    body = json.dumps({
        "origins": waypoints,
        "destinations": waypoints,
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": "originIndex,destinationIndex,duration,distanceMeters,status,condition",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            rows = json.loads(response.read().decode("utf-8") or "[]")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:500]
        logger.warning("Google Routes API HTTP %s: %s", exc.code, detail)
        return JsonResponse({"ok": False, "error": "Google Routes no pudo calcular la matriz.", "fallback": True}, status=502)
    except Exception as exc:
        logger.warning("Google Routes API error: %s", exc)
        return JsonResponse({"ok": False, "error": "No fue posible consultar Google Routes.", "fallback": True}, status=502)

    matrix = {}
    for row in rows:
        oi = row.get("originIndex"); di = row.get("destinationIndex")
        if oi is None or di is None:
            continue
        duration = row.get("duration", "0s")
        try:
            seconds = float(str(duration).rstrip("s"))
        except Exception:
            seconds = 0
        matrix[f"{oi}:{di}"] = {
            "minutes": round(seconds / 60, 2),
            "meters": int(row.get("distanceMeters") or 0),
            "condition": row.get("condition") or "",
        }
    return JsonResponse({"ok": True, "matrix": matrix})


def home_view(request):
    return dashboard_view(request)


# -------------------
# /dashboard/ = alias de la pantalla REAL por rol
# -------------------
def _contratos_territoriales(ciudad):
    qs = Contrato.objects.select_related("cliente", "cliente__ciudad_ref", "ciudad_ref")
    if ciudad:
        qs = qs.filter(Q(ciudad_ref=ciudad) | Q(ciudad_ref__isnull=True, cliente__ciudad_ref=ciudad))
    return qs


def _contratos_eventos_mes(qs, inicio, fin):
    return (qs.filter(fecha_inicio_original__range=(inicio, fin)),
            qs.filter(fecha_baja__range=(inicio, fin)))


def _costos_tecnicos_por_contrato(contratos):
    """Distribuir cada sueldo en centavos, con residuo estable por ID."""
    costos = {}
    grupos = defaultdict(list)
    for c in contratos:
        t = c.tecnico_designado
        if t and t.tipo_remuneracion == "mensual_fija":
            grupos[t.pk].append(c)
        else:
            costos[c.pk] = Decimal(c.valor_tecnico_mensual or 0)
    for grupo in grupos.values():
        grupo.sort(key=lambda c: c.pk)
        centavos = int(Decimal(grupo[0].tecnico_designado.sueldo_mensual_fijo or 0) * 100)
        base, residuo = divmod(centavos, len(grupo))
        for i, c in enumerate(grupo):
            costos[c.pk] = Decimal(base + (i < residuo)) / 100
    return costos


def _movimientos_consumo_netos(qs):
    return qs.filter(Q(tipo__in=["mantenimiento", "consumo_contrato"]) | Q(revierte_consumo__isnull=False))


def _totales_consumo_netos(qs):
    movimientos = _movimientos_consumo_netos(qs)
    totales = movimientos.aggregate(c=Sum("cantidad"), costo=Sum("total_costo"))
    devoluciones = movimientos.filter(revierte_consumo__isnull=False).aggregate(c=Sum("cantidad"))["c"] or Decimal("0")
    return {"c": (totales["c"] or Decimal("0")) - 2 * devoluciones,
            "costo": totales["costo"] or Decimal("0")}


def _margen_base_datos(inicio, fin, ciudad=None, trabajador_id=None, busqueda=""):
    primer_dia_mes_actual, ultimo_dia_mes_actual = inicio, fin
    contratos_activos_qs = list(Contrato.objects.filter(activo=True).select_related("cliente", "cliente__ciudad_ref", "ciudad_ref", "tecnico_designado"))
    consumos_contrato = defaultdict(lambda: Decimal("0.00"))
    movimientos_consumo = (
        _movimientos_consumo_netos(MovimientoInventario.objects.filter(
            fecha__gte=primer_dia_mes_actual,
            fecha__lte=ultimo_dia_mes_actual,
        ))
        .select_related("mantenimiento")
    )
    for mov in movimientos_consumo:
        contrato_id = mov.contrato_id or (
            mov.mantenimiento.contrato_id
            if mov.mantenimiento_id and mov.mantenimiento
            else None
        )
        if contrato_id:
            consumos_contrato[contrato_id] += Decimal(mov.total_costo or 0)
    rentabilidad_contratos = []

    # Trabajadores con sueldo fijo: su costo mensual no debe sumarse una vez
    # por contrato. Para analizar rentabilidad por contrato se reparte entre
    # sus contratos activos; si no tienen contratos, queda como costo fijo
    # no asignado y aun así se descuenta del margen global.
    costos_tecnicos = _costos_tecnicos_por_contrato(contratos_activos_qs)
    ids_asignados = {c.tecnico_designado_id for c in contratos_activos_qs}
    costo_fijo_no_asignado = sum(
        (Decimal(t.sueldo_mensual_fijo or 0) for t in Trabajador.objects.filter(
            activo=True, tipo_remuneracion="mensual_fija", sueldo_mensual_fijo__gt=0
        ).exclude(pk__in=ids_asignados - {None})), Decimal("0.00"))

    for contrato in contratos_activos_qs:
        ingreso = Decimal(contrato.precio_mensual or 0)
        tecnico = costos_tecnicos[contrato.pk]

        quimicos = Decimal(consumos_contrato.get(contrato.id, Decimal("0.00")) or 0)
        margen = ingreso - tecnico - quimicos
        rentabilidad_contratos.append({
            "contrato": contrato,
            "ingreso": ingreso,
            "tecnico": tecnico,
            "quimicos": quimicos,
            "margen": margen,
            "margen_pct": round((margen / ingreso) * 100, 1) if ingreso else 0,
        })

    # Sueldos fijos de trabajadores sin contratos activos no desaparecen:
    # siguen siendo un costo operativo real de la empresa.

    rentabilidad_contratos.sort(key=lambda x: x["margen"], reverse=True)

    filas = [f for f in rentabilidad_contratos if
        (not ciudad or (f["contrato"].ciudad_ref_id or f["contrato"].cliente.ciudad_ref_id) == ciudad.pk)
        and (not trabajador_id or f["contrato"].tecnico_designado_id == trabajador_id)
        and (not busqueda or busqueda.casefold() in str(f["contrato"].cliente).casefold())]
    fijo = costo_fijo_no_asignado if not (ciudad or trabajador_id or busqueda) else Decimal("0")
    ingreso = sum((f["ingreso"] for f in filas), Decimal("0"))
    tecnico = sum((f["tecnico"] for f in filas), Decimal("0")) + fijo
    quimicos = sum((f["quimicos"] for f in filas), Decimal("0"))
    margen = ingreso - tecnico - quimicos
    return {"filas": filas, "ingreso": ingreso, "tecnico": tecnico, "quimicos": quimicos,
            "fijo": fijo, "margen": margen, "porcentaje": round(margen * 100 / ingreso, 1) if ingreso else 0}


def _detalle_margen_base(request, base_ctx):
    from xml.sax.saxutils import escape
    ciudad_id = request.GET.get("ciudad", "")
    trabajador = request.GET.get("trabajador", "")
    ciudad = Ciudad.objects.filter(pk=ciudad_id).first() if ciudad_id.isdigit() else None
    trabajador_id = int(trabajador) if trabajador.isdigit() else None
    busqueda = request.GET.get("q", "").strip()
    hoy = date.today()
    inicio, fin = _inicio_fin_mes(hoy.year, hoy.month)
    datos = _margen_base_datos(inicio, fin, ciudad, trabajador_id, busqueda)
    if request.GET.get("pdf") == "1":
        filas = [["Contrato / cliente", "Ciudad", "Técnico", "Ingreso", "Pago técnico", "Químicos", "Margen", "%"]]
        for f in datos["filas"]:
            c = f["contrato"]
            filas.append([escape(f"#{c.pk} {c.cliente}"), escape(str(c.ciudad_ref or c.cliente.ciudad_ref or c.cliente.ciudad)), escape(str(c.tecnico_designado or "Sin asignar")), *[f"${f[k]:.2f}" for k in ("ingreso", "tecnico", "quimicos", "margen")], str(f["margen_pct"])])
        resumen = f"Período: {inicio:%d/%m/%Y} - {fin:%d/%m/%Y}. Ingreso ${datos['ingreso']:.2f}; técnicos ${datos['tecnico']:.2f}; químicos ${datos['quimicos']:.2f}; fijo no asignado ${datos['fijo']:.2f}; margen ${datos['margen']:.2f} ({datos['porcentaje']}%). No incluye otros gastos generales."
        return _pdf_inventario_response("Margen operativo base", filas, "JVAQUA_margen_operativo.pdf", resumen)
    return render(request, "dashboard/detalle_margen.html", {**base_ctx, **datos, "es_admin": True,
        "ciudad": ciudad, "ciudades": Ciudad.objects.order_by("nombre"), "trabajador_id": trabajador_id,
        "trabajadores": Trabajador.objects.order_by("pk"), "q": busqueda, "inicio": inicio, "fin": fin,
        "pdf_query": urlencode({**request.GET.dict(), "pdf": "1"})})


@login_required
def dashboard_view(request):
    base_ctx = {"VAPID_PUBLIC_KEY": getattr(settings, "VAPID_PUBLIC_KEY", "")}

    # La programación automática se mantiene al modificar contratos y mediante
    # los procesos programados. No se regenera en cada GET del dashboard: hacerlo
    # aquí convertía una simple carga de página en escrituras y consultas masivas.

    if request.GET.get("detalle_margen") == "1":
        if not es_admin(request.user):
            return render(request, "dashboard/no_autorizado.html", status=403)
        return _detalle_margen_base(request, base_ctx)

    if request.GET.get("detalle_crecimiento"):
        if not es_admin(request.user):
            return render(request, "dashboard/no_autorizado.html", status=403)
        tipo = request.GET.get("detalle_crecimiento")
        if tipo not in ("altas", "bajas"):
            return HttpResponse("Indicador inválido", status=400)
        ciudad_id = (request.GET.get("ciudad") or "").strip()
        ciudad = Ciudad.objects.filter(pk=ciudad_id).first() if ciudad_id.isdigit() else None
        hoy = date.today()
        inicio, fin = _inicio_fin_mes(hoy.year, hoy.month)
        altas, bajas = _contratos_eventos_mes(_contratos_territoriales(ciudad), inicio, fin)
        qs = altas if tipo == "altas" else bajas
        campo = "fecha_inicio_original" if tipo == "altas" else "fecha_baja"
        contratos = list(qs.order_by("-" + campo, "pk"))
        return render(request, "dashboard/detalle_crecimiento.html", {
            **base_ctx, "es_admin": True, "tipo": tipo, "contratos": contratos,
            "total": len(contratos), "inicio": inicio, "fin": fin, "ciudad": ciudad,
            "total_mensual": sum((c.precio_mensual or Decimal("0") for c in contratos), Decimal("0")),
        })

    if es_admin(request.user):
        hoy = date.today()
        notificar_movimientos_recurrentes_proximos()
        notificar_trabajadores_mantenimientos_hoy()

        total_ingresos = Ingreso.objects.aggregate(total=Sum("total"))["total"] or 0
        total_egresos = Egreso.objects.aggregate(total=Sum("total"))["total"] or 0
        balance = total_ingresos - total_egresos

        ingresos_hoy = Ingreso.objects.filter(fecha=hoy).aggregate(total=Sum("total"))["total"] or 0
        egresos_hoy = Egreso.objects.filter(fecha=hoy).aggregate(total=Sum("total"))["total"] or 0
        balance_hoy = ingresos_hoy - egresos_hoy

        primer_dia_mes_actual, ultimo_dia_mes_actual = _inicio_fin_mes(hoy.year, hoy.month)
        anio_mes_anterior, mes_mes_anterior = _mes_anterior(hoy.year, hoy.month)
        primer_dia_mes_anterior, ultimo_dia_mes_anterior = _inicio_fin_mes(anio_mes_anterior, mes_mes_anterior)

        resumen_mes_actual = _resumen_financiero_rango(primer_dia_mes_actual, ultimo_dia_mes_actual)
        resumen_mes_anterior = _resumen_financiero_rango(primer_dia_mes_anterior, ultimo_dia_mes_anterior)

        variacion_ingresos_mes = _variacion_porcentual(
            resumen_mes_actual["ingresos"],
            resumen_mes_anterior["ingresos"],
        )
        variacion_egresos_mes = _variacion_porcentual(
            resumen_mes_actual["egresos"],
            resumen_mes_anterior["egresos"],
        )
        variacion_balance_mes = _variacion_porcentual(
            resumen_mes_actual["balance"],
            resumen_mes_anterior["balance"],
        )

        analitica_pro = _kpis_analitica_pro(hoy, resumen_mes_actual, resumen_mes_anterior)

        recurrentes_proximos_3_dias = list(
            MovimientoRecurrente.objects.filter(
                activo=True,
                tipo="egreso",
                es_gasto_manual_recurrente=True,
                proxima_fecha__gte=hoy,
                proxima_fecha__lte=hoy + timedelta(days=3)
            ).order_by("proxima_fecha", "id")[:10]
        )

        actualizar_facturas_vencidas()
        # El dashboard no debe contar como deuda las cuentas que solo están
        # materializadas para meses futuros.
        total_facturas_pendientes = Factura.objects.filter(
            estado__in=[Factura.ESTADO_PENDIENTE, Factura.ESTADO_PARCIAL],
        ).filter(
            models.Q(fecha_cobro_desde__lte=hoy)
            | models.Q(fecha_cobro_desde__isnull=True, fecha_vencimiento__lte=hoy)
        ).count()
        total_facturas_vencidas = Factura.objects.filter(
            estado__in=[Factura.ESTADO_PENDIENTE, Factura.ESTADO_PARCIAL, Factura.ESTADO_VENCIDA],
            fecha_vencimiento__lt=hoy,
        ).count()
        total_facturas_pagadas = Factura.objects.filter(estado=Factura.ESTADO_PAGADA).count()

        mantenimientos_hoy_qs = (
            Mantenimiento.objects.filter(fecha=hoy)
            .select_related("cliente", "contrato")
            .prefetch_related(models.Prefetch("trabajadores", queryset=Trabajador.objects.select_related("user")))
            .order_by("estado", "id")
        )

        total_mantenimientos_hoy = mantenimientos_hoy_qs.count()
        realizados_hoy = mantenimientos_hoy_qs.filter(estado="realizado").count()
        pendientes_hoy = mantenimientos_hoy_qs.filter(estado="pendiente").count()

        trabajadores_activos_hoy = (
            mantenimientos_hoy_qs
            .filter(trabajadores__isnull=False)
            .values("trabajadores")
            .distinct()
            .count()
        )

        if total_mantenimientos_hoy > 0:
            cumplimiento_hoy = round((realizados_hoy / total_mantenimientos_hoy) * 100, 2)
        else:
            cumplimiento_hoy = 0

        if cumplimiento_hoy >= 80:
            rendimiento_estado_clase = "success"
        elif cumplimiento_hoy >= 50:
            rendimiento_estado_clase = "warning"
        else:
            rendimiento_estado_clase = "danger"

        mantenimientos_atrasados_qs = (
            Mantenimiento.objects.filter(
                fecha__lt=hoy,
                estado="pendiente",
            )
            .select_related("cliente", "contrato")
            .prefetch_related(models.Prefetch("trabajadores", queryset=Trabajador.objects.select_related("user")))
            .order_by("fecha", "id")
        )

        pendientes_sin_asignar_qs = Mantenimiento.objects.filter(
            estado="pendiente",
            trabajadores__isnull=True,
        ).distinct()

        atrasados_sin_asignar_qs = Mantenimiento.objects.filter(
            fecha__lt=hoy,
            estado="pendiente",
            trabajadores__isnull=True,
        ).distinct()

        total_atrasados = mantenimientos_atrasados_qs.count()
        total_pendientes_sin_asignar = pendientes_sin_asignar_qs.count()
        total_atrasados_sin_asignar = atrasados_sin_asignar_qs.count()

        pendientes_hoy_items = list(
            mantenimientos_hoy_qs.filter(estado="pendiente")[:5]
        )

        sin_asignar_hoy_items = list(
            mantenimientos_hoy_qs.filter(estado="pendiente", trabajadores__isnull=True).distinct()[:5]
        )

        atrasados_urgentes_items = list(
            mantenimientos_atrasados_qs[:5]
        )

        requiere_atencion_items = []
        requiere_atencion_ids = set()

        for m in list(atrasados_sin_asignar_qs[:3]):
            if m.id not in requiere_atencion_ids:
                m.es_atrasado = True
                m.sin_asignar = True
                requiere_atencion_items.append(m)
                requiere_atencion_ids.add(m.id)

        for m in sin_asignar_hoy_items:
            if m.id not in requiere_atencion_ids:
                m.es_atrasado = m.fecha < hoy
                m.sin_asignar = True
                requiere_atencion_items.append(m)
                requiere_atencion_ids.add(m.id)

        for m in atrasados_urgentes_items:
            if m.id not in requiere_atencion_ids and len(requiere_atencion_items) < 5:
                m.es_atrasado = True
                try:
                    m.sin_asignar = not m.trabajadores.exists()
                except Exception:
                    m.sin_asignar = False
                requiere_atencion_items.append(m)
                requiere_atencion_ids.add(m.id)

        total_requieren_atencion = len(requiere_atencion_items)

        atrasados = list(mantenimientos_atrasados_qs)
        dia_list = list(mantenimientos_hoy_qs)
        proximos = list(
            Mantenimiento.objects.filter(fecha__gt=hoy, estado="pendiente")
            .select_related("cliente", "contrato")
            .prefetch_related(models.Prefetch("trabajadores", queryset=Trabajador.objects.select_related("user")))
            .order_by("fecha", "id")[:50]
        )

        resumen_trabajadores = _resumen_trabajadores_desde_listas(dia_list, atrasados, proximos)

        top_trabajadores = []
        trabajadores_libres = []
        trabajadores_media = []
        trabajadores_saturados = []

        for item in resumen_trabajadores:
            carga_hoy = item.get("dia", 0)
            atrasados_t = item.get("atrasados", 0)
            proximos_t = item.get("proximos", 0)
            carga_total = carga_hoy + atrasados_t + proximos_t
            estado = _clasificar_estado_trabajador(carga_hoy, atrasados_t, proximos_t)

            trabajador_data = {
                "id": item.get("trabajadores__id"),
                "username": item.get("trabajadores__user__username"),
                "carga_hoy": carga_hoy,
                "atrasados": atrasados_t,
                "proximos": proximos_t,
                "carga_total": carga_total,
                "estado": estado,
            }

            top_trabajadores.append(trabajador_data)

            if estado == "libre":
                trabajadores_libres.append(trabajador_data)
            elif estado == "media":
                trabajadores_media.append(trabajador_data)
            else:
                trabajadores_saturados.append(trabajador_data)

        top_trabajadores = top_trabajadores[:5]
        trabajadores_libres = trabajadores_libres[:5]
        trabajadores_media = trabajadores_media[:5]
        trabajadores_saturados = trabajadores_saturados[:5]

        total_trabajadores_libres = len([
            t for t in resumen_trabajadores
            if _clasificar_estado_trabajador(t.get("dia", 0), t.get("atrasados", 0), t.get("proximos", 0)) == "libre"
        ])
        total_trabajadores_media = len([
            t for t in resumen_trabajadores
            if _clasificar_estado_trabajador(t.get("dia", 0), t.get("atrasados", 0), t.get("proximos", 0)) == "media"
        ])
        total_trabajadores_saturados = len([
            t for t in resumen_trabajadores
            if _clasificar_estado_trabajador(t.get("dia", 0), t.get("atrasados", 0), t.get("proximos", 0)) == "saturado"
        ])

        trabajador_recomendado = None
        candidatos_recomendados = []

        for item in resumen_trabajadores:
            carga_hoy = item.get("dia", 0)
            atrasados_t = item.get("atrasados", 0)
            proximos_t = item.get("proximos", 0)
            estado = _clasificar_estado_trabajador(carga_hoy, atrasados_t, proximos_t)

            if estado != "saturado":
                candidatos_recomendados.append({
                    "id": item.get("trabajadores__id"),
                    "username": item.get("trabajadores__user__username"),
                    "carga_hoy": carga_hoy,
                    "atrasados": atrasados_t,
                    "proximos": proximos_t,
                    "carga_total": carga_hoy + atrasados_t + proximos_t,
                })

        if candidatos_recomendados:
            mejor = min(
                candidatos_recomendados,
                key=lambda x: (x["atrasados"], x["carga_hoy"], x["carga_total"], x["username"])
            )

            razones = []
            if mejor["carga_hoy"] == 0:
                razones.append("sin mantenimientos hoy")
            elif mejor["carga_hoy"] == 1:
                razones.append("solo tiene 1 mantenimiento hoy")
            else:
                razones.append(f"tiene {mejor['carga_hoy']} mantenimientos hoy")

            if mejor["atrasados"] == 0:
                razones.append("sin atrasados")
            else:
                razones.append(f"{mejor['atrasados']} atrasados")

            razones.append(f"carga total {mejor['carga_total']}")

            mejor["motivo"] = " · ".join(razones)
            trabajador_recomendado = mejor

        grafico_finanzas = {
            "labels": ["Ingresos", "Egresos", "Balance"],
            "data": [
                float(resumen_mes_actual.get("ingresos", 0) or 0),
                float(resumen_mes_actual.get("egresos", 0) or 0),
                float(resumen_mes_actual.get("balance", 0) or 0),
            ],
        }
        grafico_operativo = {
            "labels": ["Realizados hoy", "Pendientes hoy", "Atrasados", "Sin asignar"],
            "data": [
                int(realizados_hoy),
                int(pendientes_hoy),
                int(total_atrasados),
                int(total_pendientes_sin_asignar),
            ],
        }
        grafico_tendencia_financiera = {
            "labels": analitica_pro["serie_financiera_6m"]["labels"],
            "datasets": [
                {"label": "Ingresos", "data": analitica_pro["serie_financiera_6m"]["ingresos"]},
                {"label": "Egresos", "data": analitica_pro["serie_financiera_6m"]["egresos"]},
                {"label": "Balance", "data": analitica_pro["serie_financiera_6m"]["balance"]},
            ],
        }
        grafico_tendencia_operativa = {
            "labels": analitica_pro["serie_operativa_6m"]["labels"],
            "datasets": [
                {"label": "Realizados", "data": analitica_pro["serie_operativa_6m"]["realizados"]},
                {"label": "Pendientes", "data": analitica_pro["serie_operativa_6m"]["pendientes"]},
                {"label": "Atrasados", "data": analitica_pro["serie_operativa_6m"]["atrasados"]},
            ],
        }

        # ================= Dashboard Ejecutivo 2.0 =================
        acciones = _centro_acciones_contexto()
        salud_erp = diagnosticar_salud_erp(hoy=hoy)
        metas_ejecutivas = _metas_empresa_contexto() if MetaEmpresa is not None else {}

        productos_criticos_qs = (
            Insumo.objects
            .filter(activo=True, controla_inventario=True, stock__lte=F("stock_minimo"))
            .order_by("stock", "nombre")
        )
        productos_criticos = list(productos_criticos_qs[:6])
        total_productos_criticos = productos_criticos_qs.count()
        total_productos_agotados = productos_criticos_qs.filter(stock__lte=0).count()
        solicitudes_reposicion_pendientes = SolicitudReposicion.objects.filter(estado="pendiente").count()

        contratos_activos_qs = Contrato.objects.filter(activo=True).select_related("cliente")
        total_contratos_activos = contratos_activos_qs.count()
        contratos_por_revisar_qs = (
            contratos_activos_qs
            .filter(models.Q(programado_hasta__isnull=True) | models.Q(programado_hasta__lte=hoy + timedelta(days=7)))
            .order_by("programado_hasta", "id")
        )
        total_contratos_por_revisar = contratos_por_revisar_qs.count()

        total_trabajadores_activos = Trabajador.objects.filter(activo=True).count()

        # Rentabilidad operativa base por contrato:
        # ingreso mensual - técnico - consumo químico REAL/ESTIMADO del mes.
        #
        # Antes se tomaba únicamente UsoInsumo ligado a mantenimientos, por lo
        # que el consumo diario automático del inventario almacenado en sitio
        # quedaba fuera del costo del contrato.
        materializar_consumos_contratos(hoy=hoy, usuario=request.user)

        ciudad_margen_id = request.GET.get("ciudad", "")
        ciudad_margen = Ciudad.objects.filter(pk=ciudad_margen_id).first() if ciudad_margen_id.isdigit() else None
        datos_margen = _margen_base_datos(primer_dia_mes_actual, ultimo_dia_mes_actual, ciudad_margen)
        ingreso_contratos_proyectado = datos_margen["ingreso"]
        nomina_contratos_proyectada = datos_margen["tecnico"]
        quimicos_mes_total = datos_margen["quimicos"]
        margen_operativo_base = datos_margen["margen"]
        top_rentabilidad_contratos = datos_margen["filas"][:5]

        # Conservar únicamente los seguimientos pendientes para prioridades y salud.
        asistente_pendientes = 0
        if CasoAsistenteTecnico is not None:
            asistente_pendientes = CasoAsistenteTecnico.objects.filter(resultado="pendiente").count()

        # Inteligencia empresarial territorial v3.7
        ciudad_dashboard = (request.GET.get("ciudad") or "").strip()
        ciudades_dashboard = list(Ciudad.objects.filter(activa=True).order_by("orden", "nombre"))
        ciudad_obj = Ciudad.objects.filter(pk=ciudad_dashboard).first() if ciudad_dashboard.isdigit() else None
        contratos_bi = _contratos_territoriales(ciudad_obj)
        ingresos_bi = Ingreso.objects.all()
        egresos_bi = Egreso.objects.all()
        if ciudad_obj:
            ingresos_bi = ingresos_bi.filter(Q(cliente__ciudad_ref=ciudad_obj) | Q(contrato__cliente__ciudad_ref=ciudad_obj) | Q(ciudad__iexact=ciudad_obj.nombre)).distinct()
            egresos_bi = egresos_bi.filter(Q(mantenimiento__cliente__ciudad_ref=ciudad_obj) | Q(ciudad_proyecto__iexact=ciudad_obj.nombre)).distinct()
        meses_bi=[]
        base_mes=hoy.replace(day=1)
        for offset in range(11,-1,-1):
            idx=base_mes.year*12+(base_mes.month-1)-offset; yy=idx//12; mm=idx%12+1
            ini=date(yy,mm,1); fin=date(yy,mm,monthrange(yy,mm)[1])
            ing=ingresos_bi.filter(fecha__range=(ini,fin)).aggregate(v=Sum("total"))["v"] or Decimal("0")
            egr=egresos_bi.filter(fecha__range=(ini,fin),aprobado=True).aggregate(v=Sum("total"))["v"] or Decimal("0")
            activos=contratos_bi.filter(fecha_inicio_original__lte=fin).filter(Q(activo=True)|Q(fecha_baja__isnull=False)).filter(Q(fecha_baja__isnull=True)|Q(fecha_baja__gt=fin)).count()
            altas=contratos_bi.filter(fecha_inicio_original__range=(ini,fin)).count()
            bajas=contratos_bi.filter(fecha_baja__range=(ini,fin)).count()
            meses_bi.append({"label":ini.strftime("%b %y"),"ingresos":float(ing),"egresos":float(egr),"utilidad":float(ing-egr),"activos":activos,"altas":altas,"bajas":bajas})
        inicio_actual=base_mes; fin_actual=date(hoy.year,hoy.month,monthrange(hoy.year,hoy.month)[1])
        altas_mes_qs, bajas_mes_qs = _contratos_eventos_mes(contratos_bi, inicio_actual, fin_actual)
        contratos_perdidos_mes=bajas_mes_qs.count()
        facturacion_perdida_mes=bajas_mes_qs.aggregate(v=Sum("precio_mensual"))["v"] or Decimal("0")
        altas_mes_bi=altas_mes_qs.count()
        crecimiento_neto_bi=altas_mes_bi-contratos_perdidos_mes
        ranking_ciudades=[]
        contratos_territorio = list(Contrato.objects.filter(activo=True).select_related("tecnico_designado", "cliente"))
        costos_territorio = _costos_tecnicos_por_contrato(contratos_territorio)
        grupos_ciudad = defaultdict(list)
        total_ingreso_nacional = sum((Decimal(c.precio_mensual or 0) for c in contratos_territorio), Decimal("0"))
        for c in contratos_territorio:
            grupos_ciudad[c.ciudad_ref_id or c.cliente.ciudad_ref_id].append(c)
        for ciudad in ciudades_dashboard:
            contratos_ciudad = grupos_ciudad[ciudad.id]
            if not contratos_ciudad:
                continue
            ingreso_mensual = sum((Decimal(c.precio_mensual or 0) for c in contratos_ciudad), Decimal("0"))
            tecnico = sum((costos_territorio[c.pk] for c in contratos_ciudad), Decimal("0"))
            utilidad_base = ingreso_mensual - tecnico
            ranking_ciudades.append({"id": ciudad.id, "nombre": ciudad.nombre, "contratos": len(contratos_ciudad), "ingreso": float(ingreso_mensual), "costo": float(tecnico), "utilidad": float(utilidad_base), "margen": round(float(utilidad_base / ingreso_mensual * 100), 1) if ingreso_mensual else 0, "ticket": round(float(ingreso_mensual / len(contratos_ciudad)), 2), "participacion": round(float(ingreso_mensual / total_ingreso_nacional * 100), 1) if total_ingreso_nacional else 0})
        ranking_ciudades.sort(key=lambda x: x["utilidad"], reverse=True)
        mejor_ciudad = ranking_ciudades[0] if ranking_ciudades else None
        motivos_baja_bi=list(bajas_mes_qs.values("motivo_baja").annotate(total=Count("id")).order_by("-total"))
        grafico_bi_finanzas=json.dumps({"labels":[x["label"] for x in meses_bi],"ingresos":[x["ingresos"] for x in meses_bi],"egresos":[x["egresos"] for x in meses_bi],"utilidad":[x["utilidad"] for x in meses_bi]})
        grafico_bi_contratos=json.dumps({"labels":[x["label"] for x in meses_bi],"activos":[x["activos"] for x in meses_bi],"altas":[x["altas"] for x in meses_bi],"bajas":[x["bajas"] for x in meses_bi]})
        grafico_bi_ciudades=json.dumps({"labels":[x["nombre"] for x in ranking_ciudades],"utilidad":[x["utilidad"] for x in ranking_ciudades],"margen":[x["margen"] for x in ranking_ciudades],"ingreso":[x["ingreso"] for x in ranking_ciudades],"costo":[x["costo"] for x in ranking_ciudades]})

        # Crecimiento JVAQUA Digital · registros nuevos por mes.
        digital_serie = []
        if PerfilSuscriptor is not None:
            digital_serie = []
            for offset in range(11, -1, -1):
                idx = base_mes.year * 12 + (base_mes.month - 1) - offset
                yy = idx // 12
                mm = idx % 12 + 1
                ini = date(yy, mm, 1)
                fin = date(yy, mm, monthrange(yy, mm)[1])
                nuevos = PerfilSuscriptor.objects.filter(
                    creado_en__date__range=(ini, fin)
                ).count()
                activos_digital = PerfilSuscriptor.objects.filter(
                    estado="activo",
                    creado_en__date__lte=fin,
                ).filter(
                    Q(acceso_hasta__isnull=True) | Q(acceso_hasta__gte=fin)
                ).count()
                digital_serie.append({
                    "label": ini.strftime("%b %y"),
                    "nuevos": nuevos,
                    "activos": activos_digital,
                })
        grafico_bi_digital = json.dumps({
            "labels": [x["label"] for x in digital_serie],
            "nuevos": [x["nuevos"] for x in digital_serie],
            "activos": [x["activos"] for x in digital_serie],
        })
        digital_nuevos_mes = digital_serie[-1]["nuevos"] if digital_serie else 0
        digital_activos_actuales = (
            PerfilSuscriptor.objects.filter(estado="activo")
            .filter(Q(acceso_hasta__isnull=True) | Q(acceso_hasta__gte=hoy))
            .count()
            if PerfilSuscriptor is not None else 0
        )

        # Cuando se selecciona una ciudad, los KPI ejecutivos principales también se sectorizan.
        if ciudad_obj:
            m_hoy = Mantenimiento.objects.filter(models.Q(contrato__ciudad_ref=ciudad_obj) | models.Q(contrato__ciudad_ref__isnull=True, cliente__ciudad_ref=ciudad_obj), fecha=hoy)
            total_mantenimientos_hoy = m_hoy.count()
            realizados_hoy = m_hoy.filter(estado="realizado").count()
            pendientes_hoy = m_hoy.filter(estado="pendiente").count()
            cumplimiento_hoy = round((realizados_hoy / total_mantenimientos_hoy) * 100, 1) if total_mantenimientos_hoy else 0
            total_contratos_activos = contratos_bi.filter(activo=True).count()
            ing_actual = ingresos_bi.filter(fecha__range=(primer_dia_mes_actual, ultimo_dia_mes_actual)).aggregate(v=Sum("total"))["v"] or Decimal("0")
            egr_actual = egresos_bi.filter(fecha__range=(primer_dia_mes_actual, ultimo_dia_mes_actual), aprobado=True).aggregate(v=Sum("total"))["v"] or Decimal("0")
            ing_ant = ingresos_bi.filter(fecha__range=(primer_dia_mes_anterior, ultimo_dia_mes_anterior)).aggregate(v=Sum("total"))["v"] or Decimal("0")
            egr_ant = egresos_bi.filter(fecha__range=(primer_dia_mes_anterior, ultimo_dia_mes_anterior), aprobado=True).aggregate(v=Sum("total"))["v"] or Decimal("0")
            resumen_mes_actual = {"ingresos": ing_actual, "egresos": egr_actual, "balance": ing_actual-egr_actual}
            resumen_mes_anterior = {"ingresos": ing_ant, "egresos": egr_ant, "balance": ing_ant-egr_ant}
            variacion_ingresos_mes = _variacion_porcentual(ing_actual, ing_ant)
            variacion_egresos_mes = _variacion_porcentual(egr_actual, egr_ant)
            variacion_balance_mes = _variacion_porcentual(ing_actual-egr_actual, ing_ant-egr_ant)

        # Salud general: un resumen accionable, no un sustituto de los datos.
        senales_criticas = 0
        senales_atencion = 0
        if acciones.get("cantidad_cobros_vencidos", 0):
            senales_criticas += 1
        if total_atrasados:
            senales_criticas += 1
        if total_productos_agotados:
            senales_criticas += 1
        if acciones.get("cantidad_trabajadores_pendientes", 0):
            senales_atencion += 1
        if total_productos_criticos:
            senales_atencion += 1
        if total_contratos_por_revisar:
            senales_atencion += 1
        if asistente_pendientes:
            senales_atencion += 1

        if senales_criticas >= 2:
            salud_empresa = {"nivel": "danger", "titulo": "Acción inmediata", "texto": "Hay varios puntos críticos que requieren atención hoy."}
        elif senales_criticas or senales_atencion:
            salud_empresa = {"nivel": "warning", "titulo": "Requiere atención", "texto": "La operación está activa, pero hay pendientes importantes por gestionar."}
        else:
            salud_empresa = {"nivel": "success", "titulo": "Operación estable", "texto": "Los indicadores principales están bajo control."}

        ctx = {
            **base_ctx,
            "modo": "admin",
            "hoy": hoy,
            "total_ingresos": float(total_ingresos),
            "total_egresos": float(total_egresos),
            "balance": float(balance),
            "ingresos_hoy": float(ingresos_hoy),
            "egresos_hoy": float(egresos_hoy),
            "balance_hoy": float(balance_hoy),
            "resumen_mes_actual": resumen_mes_actual,
            "resumen_mes_anterior": resumen_mes_anterior,
            "variacion_ingresos_mes": variacion_ingresos_mes,
            "variacion_egresos_mes": variacion_egresos_mes,
            "variacion_balance_mes": variacion_balance_mes,
            "recurrentes_proximos_3_dias": recurrentes_proximos_3_dias,
            "total_facturas_pendientes": total_facturas_pendientes,
            "total_facturas_vencidas": total_facturas_vencidas,
            "total_facturas_pagadas": total_facturas_pagadas,
            "total_mantenimientos_hoy": total_mantenimientos_hoy,
            "realizados_hoy": realizados_hoy,
            "pendientes_hoy": pendientes_hoy,
            "trabajadores_activos_hoy": trabajadores_activos_hoy,
            "cumplimiento_hoy": cumplimiento_hoy,
            "rendimiento_estado_clase": rendimiento_estado_clase,
            "total_atrasados": total_atrasados,
            "total_pendientes_sin_asignar": total_pendientes_sin_asignar,
            "total_atrasados_sin_asignar": total_atrasados_sin_asignar,
            "pendientes_hoy_items": pendientes_hoy_items,
            "sin_asignar_hoy_items": sin_asignar_hoy_items,
            "atrasados_urgentes_items": atrasados_urgentes_items,
            "requiere_atencion_items": requiere_atencion_items,
            "total_requieren_atencion": total_requieren_atencion,
            "top_trabajadores": top_trabajadores,
            "trabajadores_libres": trabajadores_libres,
            "trabajadores_media": trabajadores_media,
            "trabajadores_saturados": trabajadores_saturados,
            "total_trabajadores_libres": total_trabajadores_libres,
            "total_trabajadores_media": total_trabajadores_media,
            "total_trabajadores_saturados": total_trabajadores_saturados,
            "trabajador_recomendado": trabajador_recomendado,
            "hay_alertas_operativas": (
                total_atrasados > 0
                or total_pendientes_sin_asignar > 0
                or total_atrasados_sin_asignar > 0
            ),
            "grafico_finanzas": json.dumps(grafico_finanzas),
            "grafico_operativo": json.dumps(grafico_operativo),
            "grafico_tendencia_financiera": json.dumps(grafico_tendencia_financiera),
            "grafico_tendencia_operativa": json.dumps(grafico_tendencia_operativa),

            # Analítica PRO
            "kpi_ticket_promedio_mes": analitica_pro["ticket_promedio_mes"],
            "kpi_clientes_activos_mes": analitica_pro["clientes_activos_mes"],
            "kpi_ingresos_mes_count": analitica_pro["ingresos_mes_count"],
            "kpi_mantenimientos_realizados_mes": analitica_pro["mantenimientos_realizados_mes"],
            "kpi_mantenimientos_pendientes_mes": analitica_pro["mantenimientos_pendientes_mes"],
            "kpi_mantenimientos_atrasados_mes": analitica_pro["mantenimientos_atrasados_mes"],
            "kpi_total_mantenimientos_mes": analitica_pro["total_mantenimientos_mes"],
            "kpi_cumplimiento_mes": analitica_pro["cumplimiento_mes"],

            "tendencia_ingresos_mes": _tendencia_desde_variacion(analitica_pro["variacion_ingresos_mes"]),
            "tendencia_egresos_mes": _tendencia_desde_variacion(analitica_pro["variacion_egresos_mes"]),
            "tendencia_balance_mes": _tendencia_desde_variacion(analitica_pro["variacion_balance_mes"]),
            "estado_variacion_ingresos_mes": _estado_variacion_financiera(analitica_pro["variacion_ingresos_mes"]),
            "estado_variacion_egresos_mes": _estado_variacion_financiera(analitica_pro["variacion_egresos_mes"], invertido=True),
            "estado_variacion_balance_mes": _estado_variacion_financiera(analitica_pro["variacion_balance_mes"]),

            "top_clientes_facturacion": analitica_pro["top_clientes_facturacion"],
            "top_contratos_facturacion": analitica_pro["top_contratos_facturacion"],
            "top_trabajadores_mes": analitica_pro["top_trabajadores_mes"],
            "top_insumos_mes": analitica_pro["top_insumos_mes"],
            "serie_financiera_6m": analitica_pro["serie_financiera_6m"],
            "serie_operativa_6m": analitica_pro["serie_operativa_6m"],

            # Dashboard Ejecutivo v2.1
            "acciones": acciones,
            "productos_criticos": productos_criticos,
            "total_productos_criticos": total_productos_criticos,
            "total_productos_agotados": total_productos_agotados,
            "solicitudes_reposicion_pendientes": solicitudes_reposicion_pendientes,
            "total_contratos_activos": total_contratos_activos,
            "total_contratos_por_revisar": total_contratos_por_revisar,
            "total_trabajadores_activos": total_trabajadores_activos,
            "ingreso_contratos_proyectado": ingreso_contratos_proyectado,
            "nomina_contratos_proyectada": nomina_contratos_proyectada,
            "quimicos_mes_total": quimicos_mes_total,
            "margen_operativo_base": margen_operativo_base,
            "top_rentabilidad_contratos": top_rentabilidad_contratos,
            "asistente_pendientes": asistente_pendientes,
            "salud_empresa": salud_empresa,
            "salud_erp": salud_erp,
            "metas_ejecutivas": metas_ejecutivas,
            "ciudades_dashboard": ciudades_dashboard, "ciudad_dashboard": ciudad_dashboard, "ciudad_obj": ciudad_obj,
            "grafico_bi_finanzas": grafico_bi_finanzas, "grafico_bi_contratos": grafico_bi_contratos, "grafico_bi_ciudades": grafico_bi_ciudades,
            "grafico_bi_digital": grafico_bi_digital, "digital_nuevos_mes": digital_nuevos_mes, "digital_activos_actuales": digital_activos_actuales,
            "contratos_perdidos_mes": contratos_perdidos_mes, "facturacion_perdida_mes": facturacion_perdida_mes,
            "altas_mes_bi": altas_mes_bi, "crecimiento_neto_bi": crecimiento_neto_bi, "ranking_ciudades": ranking_ciudades,
            "mejor_ciudad": mejor_ciudad, "motivos_baja_bi": motivos_baja_bi,
            "es_admin": True,
        }
        return render(request, "dashboard/dashboard.html", ctx)

    if es_trabajador(request.user):
        hoy = date.today()
        notificar_trabajadores_mantenimientos_hoy()

        try:
            trabajador = request.user.trabajador
        except Exception:
            messages.warning(request, "Tu usuario todavía no está vinculado a una ficha de trabajador. Administración debe completar esa vinculación para mostrar tus asignaciones.")
            return redirect("inicio")

        anio_cal = int(request.GET.get("anio_cal", hoy.year))
        mes_cal = int(request.GET.get("mes_cal", hoy.month))
        anio_cal_ant, mes_cal_ant = _mes_anterior(anio_cal, mes_cal)
        anio_cal_sig, mes_cal_sig = _mes_siguiente(anio_cal, mes_cal)

        fecha_seleccionada_str = (request.GET.get("fecha_seleccionada", "") or "").strip()
        fecha_seleccionada = parse_date(fecha_seleccionada_str) if fecha_seleccionada_str else None

        vista_actual = (request.GET.get("vista", "calendario") or "calendario").strip().lower()
        # “Ver más” se despliega en la misma página; se mantiene la variable
        # únicamente por compatibilidad con plantillas/enlaces históricos.
        ver_mas_proximos = False

        calendario_trabajador = _build_calendario_mantenimientos(
            anio_cal,
            mes_cal,
            trabajador=trabajador
        )

        if fecha_seleccionada:
            mantenimientos_hoy = (
                Mantenimiento.objects.filter(
                    fecha=fecha_seleccionada,
                    trabajadores=trabajador
                )
                .select_related("cliente", "contrato")
                .order_by("estado", "fecha", "id")
            )

            mantenimientos_atrasados = Mantenimiento.objects.none()
            mantenimientos_proximos = Mantenimiento.objects.none()
            total_proximos_reales = 0
            mostrar_boton_ver_mas_proximos = False

        else:
            mantenimientos_hoy = (
                Mantenimiento.objects.filter(fecha=hoy, trabajadores=trabajador)
                .select_related("cliente", "contrato")
                .order_by("estado", "fecha", "id")
            )

            qs_mantenimientos_proximos = (
                Mantenimiento.objects.filter(fecha__gt=hoy, trabajadores=trabajador)
                .select_related("cliente", "contrato")
                .order_by("fecha", "id")
            )
            total_proximos_reales = qs_mantenimientos_proximos.count()

            mantenimientos_proximos = qs_mantenimientos_proximos
            mostrar_boton_ver_mas_proximos = total_proximos_reales > 10

            mantenimientos_atrasados = (
                Mantenimiento.objects.filter(
                    fecha__lt=hoy,
                    estado="pendiente",
                    trabajadores=trabajador
                )
                .select_related("cliente", "contrato")
                .order_by("fecha", "id")[:20]
            )

        # ==========================================
        # NUEVO: agenda semanal trabajador
        # ==========================================
        fecha_base_agenda = fecha_seleccionada or hoy
        inicio_agenda = fecha_base_agenda - timedelta(days=fecha_base_agenda.weekday())
        fin_agenda = inicio_agenda + timedelta(days=6)

        agenda_items = list(
            Mantenimiento.objects.filter(
                fecha__range=(inicio_agenda, fin_agenda),
                trabajadores=trabajador
            )
            .select_related("cliente", "contrato")
            .prefetch_related(models.Prefetch("trabajadores", queryset=Trabajador.objects.select_related("user")))
            .order_by("fecha", "estado", "id")
        )

        ot_worker = _ordenes_operativas(trabajador)
        agenda_items = _mezclar_actividades(agenda_items, ot_worker.filter(fecha__range=(inicio_agenda, fin_agenda)))
        agenda_semanal = _build_agenda_semanal_mantenimientos(
            fecha_base=fecha_base_agenda,
            items=agenda_items,
        )

        semana_anterior = inicio_agenda - timedelta(days=7)
        semana_siguiente = inicio_agenda + timedelta(days=7)

        # Resumen del día visible para el trabajador. Estas variables deben
        # calcularse también en esta rama: el contexto las utiliza más abajo y
        # su ausencia provocaba un NameError/HTTP 500 al abrir Mis mantenimientos.
        fecha_resumen = fecha_seleccionada or hoy
        resumen_dia_qs = Mantenimiento.objects.filter(
            fecha=fecha_resumen,
            trabajadores=trabajador,
        ).distinct()
        total_resumen_dia = resumen_dia_qs.exclude(estado="cancelado").count()
        realizados_resumen_dia = resumen_dia_qs.filter(estado="realizado").count()
        pendientes_resumen_dia = resumen_dia_qs.filter(estado="pendiente").count()
        # En la vista de un trabajador todos los mantenimientos están, por
        # definición, asignados a ese trabajador. Se conserva la variable para
        # mantener un contexto homogéneo con las plantillas existentes.
        sin_asignar_resumen_dia = 0
        cumplimiento_resumen_dia = (
            round((realizados_resumen_dia / total_resumen_dia) * 100, 2)
            if total_resumen_dia
            else 0
        )

        ordenes_hoy = list(
            OrdenTrabajo.objects.filter(
                fecha=fecha_seleccionada or hoy,
                trabajador=trabajador,
            )
            .exclude(estado="cancelada")
            .select_related("tipo", "cliente", "contrato")
            .order_by("hora", "id")
        )
        ordenes_atrasadas = list(
            OrdenTrabajo.objects.filter(
                fecha__lt=hoy,
                trabajador=trabajador,
                estado__in=["pendiente", "en_proceso"],
            )
            .select_related("tipo", "cliente", "contrato")
            .order_by("fecha", "hora", "id")[:12]
        )
        ordenes_proximas = list(
            OrdenTrabajo.objects.filter(
                fecha__gt=hoy,
                trabajador=trabajador,
                estado__in=["pendiente", "en_proceso"],
            )
            .select_related("tipo", "cliente", "contrato")
            .order_by("fecha", "hora", "id")[:12]
        )

        # Ruta sugerida: se limita al día visible y es siempre opcional.
        ruta_fecha = fecha_seleccionada or hoy
        ruta_mantenimientos = []
        for m in mantenimientos_hoy:
            c = m.contrato
            cliente = m.cliente
            ruta_mantenimientos.append({
                "id": m.id,
                "cliente": str(cliente),
                "direccion": ((c.direccion if c else "") or cliente.direccion or ""),
                "maps": ((c.enlace_google_maps if c else "") or cliente.enlace_google_maps or ""),
                "cliente_id": m.cliente_id,
                "contrato_id": c.id if c else None,
                "lat": float(c.latitud) if c and c.latitud is not None else (float(cliente.latitud) if cliente.latitud is not None else None),
                "lng": float(c.longitud) if c and c.longitud is not None else (float(cliente.longitud) if cliente.longitud is not None else None),
                "estado": m.estado,
                "tipo_horario": (c.tipo_horario_visita if c else "") or "libre",
                "hora_fija": c.hora_visita_fija.strftime("%H:%M") if c and c.hora_visita_fija else "",
                "ventana_desde": c.ventana_visita_desde.strftime("%H:%M") if c and c.ventana_visita_desde else "",
                "ventana_hasta": c.ventana_visita_hasta.strftime("%H:%M") if c and c.ventana_visita_hasta else "",
                "duracion": (c.duracion_estimada_minutos if c else None) or 30,
                "prioridad": (c.prioridad_visita if c else "") or "normal",
                "telefono": cliente.telefono or "",
            })
        ruta_total_minutos = sum(x["duracion"] for x in ruta_mantenimientos if x["estado"] != "realizado")

        ot_dia = ot_worker.filter(fecha=fecha_resumen)
        mantenimientos_hoy = _mezclar_actividades(mantenimientos_hoy, ot_dia)
        if not fecha_seleccionada:
            mantenimientos_atrasados = _mezclar_actividades(mantenimientos_atrasados, _ordenes_pendientes(ot_worker).filter(fecha__lt=hoy))
            mantenimientos_proximos = _mezclar_actividades(mantenimientos_proximos, _ordenes_pendientes(ot_worker).filter(fecha__gt=hoy))
        total_proximos_reales = len(mantenimientos_proximos)
        mostrar_boton_ver_mas_proximos = total_proximos_reales > 10
        total_resumen_dia += ot_dia.exclude(estado="cancelada").count()
        realizados_resumen_dia += ot_dia.filter(estado="completada").count()
        pendientes_resumen_dia += _ordenes_pendientes(ot_dia).count()
        cumplimiento_resumen_dia = round(realizados_resumen_dia / total_resumen_dia * 100, 2) if total_resumen_dia else 0
        estado_dia = request.GET.get("estado_dia", "")
        mantenimientos_hoy = _filtrar_estado_dia(mantenimientos_hoy, estado_dia)
        ctx = {
            **base_ctx,
            **_enlaces_estado_dia(request, fecha_resumen),
            "modo": "trabajador",
            "hoy": hoy,
            "vista_actual": vista_actual,
            "mantenimientos_hoy": mantenimientos_hoy,
            "mantenimientos_proximos": mantenimientos_proximos,
            "total_proximos_reales": total_proximos_reales,
            "mostrar_boton_ver_mas_proximos": mostrar_boton_ver_mas_proximos,
            "ver_mas_proximos": ver_mas_proximos,
            "mantenimientos_atrasados": mantenimientos_atrasados,
            "anio_cal": anio_cal,
            "mes_cal": mes_cal,
            "anio_cal_ant": anio_cal_ant,
            "mes_cal_ant": mes_cal_ant,
            "anio_cal_sig": anio_cal_sig,
            "mes_cal_sig": mes_cal_sig,
            "calendario_trabajador": calendario_trabajador,
            "fecha_seleccionada": fecha_seleccionada,
            "fecha_seleccionada_str": fecha_seleccionada_str,
            "fecha_resumen": fecha_resumen,
            "total_resumen_dia": total_resumen_dia,
            "realizados_resumen_dia": realizados_resumen_dia,
            "pendientes_resumen_dia": pendientes_resumen_dia,
            "sin_asignar_resumen_dia": sin_asignar_resumen_dia,
            "cumplimiento_resumen_dia": cumplimiento_resumen_dia,
            "agenda_semanal": agenda_semanal,
            "agenda_semana_anterior": semana_anterior,
            "agenda_semana_siguiente": semana_siguiente,
            "ordenes_hoy": [],
            "ordenes_atrasadas": [],
            "ordenes_proximas": [],
            "ruta_fecha": ruta_fecha,
            "ruta_mantenimientos_json": json.dumps(ruta_mantenimientos, ensure_ascii=False),
            "ruta_total_minutos": ruta_total_minutos,
            "ruta_total_visitas": len(ruta_mantenimientos),
            "ruta_pendientes": len([x for x in ruta_mantenimientos if x["estado"] != "realizado"]),
            "ruta_completadas": len([x for x in ruta_mantenimientos if x["estado"] == "realizado"]),
            "es_admin": False,
        }
        return render(request, "dashboard/dashboard_trabajador.html", ctx)


# -------------------
# Pantalla de notificaciones
# -------------------
@login_required
def notificaciones_view(request):
    subs_count = 0
    push_enabled = False

    if PushSubscription is not None:
        subs_count = PushSubscription.objects.filter(user=request.user).count()
        push_enabled = subs_count > 0

    notificaciones = []
    no_modelo_notificaciones = False

    if Notificacion is not None:
        notificaciones = list(
            Notificacion.objects.filter(user=request.user)
            .order_by("-creada_en")[:20]
        )

        ids_no_leidas = [n.id for n in notificaciones if not n.leida]
        if ids_no_leidas:
            ahora = timezone.now()
            Notificacion.objects.filter(
                id__in=ids_no_leidas,
                user=request.user,
                leida=False,
            ).update(
                leida=True,
                leida_en=ahora,
            )

            for n in notificaciones:
                if n.id in ids_no_leidas:
                    n.leida = True
                    n.leida_en = ahora
    else:
        no_modelo_notificaciones = True

    novedades_abiertas = []
    if es_admin(request.user):
        novedades_abiertas = list(
            NovedadMantenimiento.objects.exclude(estado="resuelta")
            .select_related("mantenimiento__cliente", "reportada_por")
            .order_by("-creada_en")[:20]
        )

    return render(
        request,
        "dashboard/notificaciones.html",
        {
            "subs_count": subs_count,
            "push_enabled": push_enabled,
            "novedades_abiertas": novedades_abiertas,
            "notificaciones": notificaciones,
            "no_modelo_notificaciones": no_modelo_notificaciones,
            "es_admin": es_admin(request.user),
            "base_template": "dashboard/base_admin.html" if es_admin(request.user) else "dashboard/base_trabajador.html",
        },
    )


@login_required
@require_GET
def notificaciones_json_view(request):
    if es_trabajador(request.user):
        _actualizar_seguimientos_asistente(request.user)
        _actualizar_alertas_inventario_contratos(request.user)
    if es_admin(request.user):
        _actualizar_alertas_inventario_contratos(request.user)
        try:
            from finanzas.alertas_financieras import generar_alertas_financieras
            generar_alertas_financieras(enviar_push=True)
        except Exception:
            logger.exception("No se pudieron actualizar las alertas financieras.")

    if Notificacion is None:
        return JsonResponse({
            "ok": True,
            "items": [],
            "unread_count": 0,
        })

    qs = Notificacion.objects.filter(user=request.user).order_by("-creada_en")[:10]

    items = []
    for n in qs:
        items.append({
            "id": n.id,
            "titulo": n.titulo,
            "mensaje": n.mensaje,
            "url": n.url or "/dashboard/notificaciones/",
            "leida": n.leida,
            "creada_en": timezone.localtime(n.creada_en).strftime("%d/%m/%Y %H:%M"),
        })

    unread_count = Notificacion.objects.filter(
        user=request.user,
        leida=False
    ).count()

    return JsonResponse({
        "ok": True,
        "items": items,
        "unread_count": unread_count,
    })


@login_required
def notificaciones_historial_view(request):
    if Notificacion is None:
        page_obj = None
    else:
        qs = Notificacion.objects.filter(user=request.user).order_by("-creada_en")
        paginator = Paginator(qs, 15)
        page_number = request.GET.get("page")
        page_obj = paginator.get_page(page_number)

    return render(
        request,
        "dashboard/notificaciones_historial.html",
        {
            "page_obj": page_obj,
            "es_admin": es_admin(request.user),
            "base_template": "dashboard/base_admin.html" if es_admin(request.user) else "dashboard/base_trabajador.html",
        },
    )


@login_required
@require_http_methods(["POST"])
def marcar_notificacion_leida_view(request, pk):
    if Notificacion is None:
        return JsonResponse({"ok": False, "error": "Modelo no disponible"}, status=500)

    notificacion = get_object_or_404(Notificacion, pk=pk, user=request.user)

    if not notificacion.leida:
        notificacion.leida = True
        notificacion.leida_en = timezone.now()
        notificacion.save(update_fields=["leida", "leida_en"])

    return JsonResponse({"ok": True})


@login_required
@require_http_methods(["POST"])
def notificacion_eliminar_view(request, pk):
    if Notificacion is None:
        return JsonResponse({"ok": False, "error": "Modelo no disponible"}, status=500)

    notificacion = get_object_or_404(Notificacion, pk=pk, user=request.user)
    notificacion.delete()

    return JsonResponse({"ok": True})


@login_required
@require_http_methods(["POST"])
def notificaciones_eliminar_todas_view(request):
    if Notificacion is None:
        return JsonResponse({"ok": False, "error": "Modelo no disponible"}, status=500)

    Notificacion.objects.filter(user=request.user).delete()
    return JsonResponse({"ok": True})


@login_required
@require_http_methods(["POST"])
def marcar_todas_leidas_view(request):
    if Notificacion is None:
        return JsonResponse({"ok": False, "error": "Modelo no disponible"}, status=500)

    ahora = timezone.now()

    Notificacion.objects.filter(
        user=request.user,
        leida=False,
    ).update(
        leida=True,
        leida_en=ahora,
    )

    return JsonResponse({"ok": True})












@login_required
def centro_inteligencias_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    modulos = [
        {
            "icono": "💧",
            "titulo": "AQUO Ejecutivo",
            "descripcion": "Pregunta a los datos del ERP y cruza información empresarial.",
            "url": "aquo_ejecutivo",
            "grupo": "Dirección",
            "destacado": True,
        },
        {
            "icono": "🎯",
            "titulo": "Centro de Decisiones",
            "descripcion": "Ordena riesgos, impacto y acciones que requieren atención.",
            "url": "centro_decisiones",
            "grupo": "Dirección",
            "destacado": True,
        },
        {
            "icono": "💰",
            "titulo": "Rentabilidad",
            "descripcion": "Margen por contrato, ciudad y trabajador, con señales de pérdida.",
            "url": "inteligencia_rentabilidad",
            "grupo": "Finanzas",
        },
        {
            "icono": "📈",
            "titulo": "Crecimiento y Retención",
            "descripcion": "Altas, bajas, recuperaciones, retención y crecimiento neto.",
            "url": "inteligencia_crecimiento",
            "grupo": "Comercial",
        },
        {
            "icono": "💳",
            "titulo": "Cartera y Cobranza",
            "descripcion": "Antigüedad, morosidad y clientes que conviene cobrar primero.",
            "url": "inteligencia_cartera",
            "grupo": "Finanzas",
        },
        {
            "icono": "⚙️",
            "titulo": "Operación",
            "descripcion": "Cumplimiento, atrasos, carga de trabajo e incidencias de servicio.",
            "url": "inteligencia_operativa",
            "grupo": "Operación",
        },
        {
            "icono": "📦",
            "titulo": "Inventario y Consumo",
            "descripcion": "Stock, autonomía, consumo químico y desviaciones por contrato.",
            "url": "inteligencia_inventario",
            "grupo": "Operación",
        },
    ]
    return render(request, "dashboard/centro_inteligencias.html", {
        "modulos": modulos,
        "es_admin": True,
    })


@login_required
def inteligencia_inventario_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=ciudad_id, activa=True).first() if ciudad_id.isdigit() else None
    analisis = analizar_inventario_inteligente(
        hoy=timezone.localdate(),
        ciudad=ciudad_obj,
    )
    return render(request, "dashboard/inteligencia_inventario.html", {
        "analisis": analisis,
        "ciudad_obj": ciudad_obj,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
        "es_admin": True,
    })


@login_required
def inteligencia_operativa_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=ciudad_id, activa=True).first() if ciudad_id.isdigit() else None
    analisis = analizar_operacion(hoy=timezone.localdate(), ciudad=ciudad_obj)
    return render(request, "dashboard/inteligencia_operativa.html", {
        "analisis": analisis,
        "ciudad_obj": ciudad_obj,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
        "es_admin": True,
    })


@login_required
def inteligencia_cartera_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    ciudad_id=(request.GET.get("ciudad") or "").strip()
    ciudad_obj=Ciudad.objects.filter(pk=ciudad_id,activa=True).first() if ciudad_id.isdigit() else None
    return render(request,"dashboard/inteligencia_cartera.html",{"analisis":analizar_cartera_inteligente(hoy=timezone.localdate(),ciudad=ciudad_obj),"ciudad_obj":ciudad_obj,"ciudades":Ciudad.objects.filter(activa=True).order_by("orden","nombre"),"es_admin":True})

@login_required
def centro_decisiones_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    ciudad_id = (request.GET.get("ciudad") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=ciudad_id, activa=True).first() if ciudad_id.isdigit() else None
    centro = construir_centro_decisiones(
        hoy=timezone.localdate(),
        ciudad=ciudad_obj,
    )
    return render(request, "dashboard/centro_decisiones.html", {
        "centro": centro,
        "ciudad_obj": ciudad_obj,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
        "es_admin": True,
    })


@login_required
@require_http_methods(["GET", "POST"])
def aquo_ejecutivo_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    ciudad_id = (request.POST.get("ciudad") if request.method == "POST" else request.GET.get("ciudad") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=ciudad_id, activa=True).first() if ciudad_id.isdigit() else None
    pregunta = (request.POST.get("pregunta") or "").strip() if request.method == "POST" else ""
    resultado = None
    if pregunta:
        resultado = responder_aquo_ejecutivo(
            pregunta,
            hoy=timezone.localdate(),
            ciudad=ciudad_obj,
        )
    return render(request, "dashboard/aquo_ejecutivo.html", {
        "pregunta": pregunta,
        "resultado": resultado,
        "ciudad_obj": ciudad_obj,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
        "es_admin": True,
    })


@login_required
def inteligencia_crecimiento_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    hoy = timezone.localdate()
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=ciudad_id, activa=True).first() if ciudad_id.isdigit() else None
    analisis = analizar_crecimiento_retencion(hoy=hoy, ciudad=ciudad_obj)
    return render(request, "dashboard/inteligencia_crecimiento.html", {
        "analisis": analisis,
        "hoy": hoy,
        "ciudad_obj": ciudad_obj,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
        "es_admin": True,
    })


@login_required
def inteligencia_rentabilidad_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    hoy = timezone.localdate()
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=ciudad_id, activa=True).first() if ciudad_id.isdigit() else None
    analisis = analizar_rentabilidad(hoy=hoy, ciudad=ciudad_obj)
    return render(request, "dashboard/inteligencia_rentabilidad.html", {
        "analisis": analisis, "hoy": hoy, "ciudad_obj": ciudad_obj,
        "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
        "es_admin": True,
    })

@login_required
def salud_erp_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    diagnostico = diagnosticar_salud_erp(hoy=timezone.localdate())
    return render(
        request,
        "dashboard/salud_erp.html",
        {
            "diagnostico": diagnostico,
            "es_admin": True,
        },
    )

@login_required
def actividad_historial_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    if ActividadSistema is None:
        page_obj = None
    else:
        qs = ActividadSistema.objects.select_related("user").all()
        paginator = Paginator(qs, 20)
        page_number = request.GET.get("page")
        page_obj = paginator.get_page(page_number)

    return render(
        request,
        "dashboard/actividad_historial.html",
        {
            "page_obj": page_obj,
            "es_admin": True,
        },
    )


# -------------------
# Historial mantenimientos
# -------------------
@login_required
def mantenimiento_historial_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    hoy = date.today()

    q = (request.GET.get("q", "") or "").strip()
    estado = (request.GET.get("estado", "") or "").strip().lower()
    filtro = (request.GET.get("filtro", "") or "").strip().lower()
    cliente_id = (request.GET.get("cliente", "") or "").strip()
    trabajador_id = (request.GET.get("trabajador", "") or "").strip()
    fecha_desde_str = (request.GET.get("fecha_desde", "") or "").strip()
    fecha_hasta_str = (request.GET.get("fecha_hasta", "") or "").strip()

    fecha_desde = parse_date(fecha_desde_str) if fecha_desde_str else None
    fecha_hasta = parse_date(fecha_hasta_str) if fecha_hasta_str else None

    qs = (
        Mantenimiento.objects
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores")
        .order_by("-fecha", "-id")
    )

    if filtro == "hoy":
        qs = qs.filter(fecha=hoy)
    elif filtro == "pendientes":
        qs = qs.filter(estado="pendiente")
        estado = "pendiente"
    elif filtro == "realizados":
        qs = qs.filter(estado="realizado")
        estado = "realizado"
    elif filtro == "atrasados":
        qs = qs.filter(fecha__lt=hoy, estado="pendiente")
    elif filtro == "sin_asignar":
        qs = qs.filter(trabajadores__isnull=True).distinct()

    if estado in ["pendiente", "realizado", "cancelado"]:
        qs = qs.filter(estado=estado)

    if cliente_id.isdigit():
        qs = qs.filter(cliente_id=int(cliente_id))

    if trabajador_id.isdigit():
        qs = qs.filter(trabajadores__id=int(trabajador_id))

    if fecha_desde:
        qs = qs.filter(fecha__gte=fecha_desde)

    if fecha_hasta:
        qs = qs.filter(fecha__lte=fecha_hasta)

    qs = qs.distinct()
    items = list(qs)

    if q:
        items = _filtrar_mantenimientos_por_busqueda(items, q)

    total_historial = len(items)
    total_realizados_historial = len([m for m in items if getattr(m, "estado", "") == "realizado"])
    total_pendientes_historial = len([m for m in items if getattr(m, "estado", "") == "pendiente"])
    total_cancelados_historial = len([m for m in items if getattr(m, "estado", "") == "cancelado"])
    total_atrasados_historial = len([
        m for m in items
        if getattr(m, "estado", "") == "pendiente" and getattr(m, "fecha", hoy) < hoy
    ])
    total_sin_asignar_historial = len([
        m for m in items
        if not m.trabajadores.exists()
    ])

    paginator = Paginator(items, 20)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    clientes_filtro = []
    clientes_ids = set()
    for m in Mantenimiento.objects.select_related("cliente").all().order_by("cliente_id"):
        cid = getattr(m, "cliente_id", None)
        if cid and cid not in clientes_ids:
            clientes_ids.add(cid)
            clientes_filtro.append({
                "id": cid,
                "nombre": str(getattr(m, "cliente", "")),
            })

    trabajadores_filtro = list(
        Trabajador.objects.select_related("user").all().order_by("user__username")
    )

    query_params = request.GET.copy()
    if "page" in query_params:
        query_params.pop("page")
    querystring = query_params.urlencode()

    return render(
        request,
        "dashboard/mantenimientos_historial.html",
        {
            "page_obj": page_obj,
            "q": q,
            "estado": estado,
            "filtro": filtro,
            "cliente_id": cliente_id,
            "trabajador_id": trabajador_id,
            "fecha_desde": fecha_desde_str,
            "fecha_hasta": fecha_hasta_str,
            "clientes_filtro": clientes_filtro,
            "trabajadores_filtro": trabajadores_filtro,
            "total_historial": total_historial,
            "total_realizados_historial": total_realizados_historial,
            "total_pendientes_historial": total_pendientes_historial,
            "total_cancelados_historial": total_cancelados_historial,
            "total_atrasados_historial": total_atrasados_historial,
            "total_sin_asignar_historial": total_sin_asignar_historial,
            "querystring": querystring,
            "es_admin": True,
        },
    )


# -------------------
# Operativo Admin
# -------------------
@login_required
def admin_operativo_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    hoy = date.today()
    filtro = (request.GET.get("filtro", "") or "").strip().lower()
    q = (request.GET.get("q", "") or "").strip()
    ciudad = (request.GET.get("ciudad", "") or "").strip()
    trabajador_id = (request.GET.get("trabajador", "") or "").strip()
    # Las listas “Ver más” se despliegan en cliente sin recargar la página.
    # Se conservan estos nombres de contexto por compatibilidad con enlaces antiguos.
    ver_mas_atrasados = False
    ver_mas_dia = False
    ver_mas_proximos = False
    vista_actual = (request.GET.get("vista", "calendario") or "calendario").strip().lower()

    fecha_seleccionada_str = (request.GET.get("fecha_seleccionada", "") or "").strip()
    fecha_seleccionada = parse_date(fecha_seleccionada_str) if fecha_seleccionada_str else None

    # Selector operativo unificado: día, semana, mes o rango personalizado.
    periodo_tipo = (request.GET.get("periodo", "") or "").strip().lower()
    periodo_fecha_str = (request.GET.get("periodo_fecha", "") or "").strip()
    periodo_desde_str = (request.GET.get("desde", "") or "").strip()
    periodo_hasta_str = (request.GET.get("hasta", "") or "").strip()
    periodo_fecha = parse_date(periodo_fecha_str) if periodo_fecha_str else None
    periodo_desde = parse_date(periodo_desde_str) if periodo_desde_str else None
    periodo_hasta = parse_date(periodo_hasta_str) if periodo_hasta_str else None
    seleccion_inicio = seleccion_fin = None
    if periodo_tipo == "dia" and periodo_fecha:
        seleccion_inicio = seleccion_fin = periodo_fecha
    elif periodo_tipo == "semana" and periodo_fecha:
        seleccion_inicio = periodo_fecha - timedelta(days=periodo_fecha.weekday())
        seleccion_fin = seleccion_inicio + timedelta(days=6)
    elif periodo_tipo == "mes" and periodo_fecha:
        seleccion_inicio, seleccion_fin = _inicio_fin_mes(periodo_fecha.year, periodo_fecha.month)
    elif periodo_tipo == "rango" and periodo_desde and periodo_hasta:
        seleccion_inicio, seleccion_fin = sorted((periodo_desde, periodo_hasta))

    anio_cal = int(request.GET.get("anio_cal", hoy.year))
    mes_cal = int(request.GET.get("mes_cal", hoy.month))
    anio_cal_ant, mes_cal_ant = _mes_anterior(anio_cal, mes_cal)
    anio_cal_sig, mes_cal_sig = _mes_siguiente(anio_cal, mes_cal)

    base_qs = (
        Mantenimiento.objects
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores__user")
        .order_by("fecha", "estado", "id")
    )

    if ciudad:
        base_qs = base_qs.filter(cliente__ciudad__iexact=ciudad)
    if trabajador_id.isdigit():
        base_qs = base_qs.filter(trabajadores__id=int(trabajador_id)).distinct()

    if seleccion_inicio and seleccion_fin:
        dia_list = atrasados = proximos = []
        etiqueta_periodo = ""
    elif fecha_seleccionada:
        dia_list = list(
            base_qs.filter(fecha=fecha_seleccionada)
        )
        atrasados = []
        proximos = []
        etiqueta_periodo = f"Agenda del {fecha_seleccionada.strftime('%d/%m/%Y')}"

    elif filtro == "atrasados":
        dia_list = []
        atrasados = list(
            base_qs.filter(
                fecha__lt=hoy,
                estado="pendiente"
            )
        )
        proximos = []
        etiqueta_periodo = "Mantenimientos atrasados"

    elif filtro == "sin_asignar":
        dia_list = list(
            base_qs.filter(
                fecha=hoy,
                estado="pendiente",
                trabajadores__isnull=True
            ).distinct()
        )
        atrasados = list(
            base_qs.filter(
                fecha__lt=hoy,
                estado="pendiente",
                trabajadores__isnull=True
            ).distinct()
        )
        proximos = []
        etiqueta_periodo = "Mantenimientos sin asignar"

    elif filtro == "pendientes_hoy":
        dia_list = list(
            base_qs.filter(
                fecha=hoy,
                estado="pendiente"
            )
        )
        atrasados = []
        proximos = []
        etiqueta_periodo = "Pendientes de hoy"

    elif filtro == "urgentes":
        dia_list = list(
            base_qs.filter(
                fecha=hoy,
                estado="pendiente",
                trabajadores__isnull=True
            ).distinct()
        )
        atrasados = list(
            base_qs.filter(
                fecha__lt=hoy,
                estado="pendiente"
            )
        )
        proximos = []
        etiqueta_periodo = "Requieren atención inmediata"

    else:
        dia_list = list(
            base_qs.filter(fecha=hoy)
        )
        atrasados = list(
            base_qs.filter(
                fecha__lt=hoy,
                estado="pendiente"
            )
        )

        # Cargamos la colección completa una sola vez. La plantilla muestra los
        # primeros 10 y despliega el resto localmente, preservando filtros/fecha.
        qs_proximos = base_qs.filter(
            fecha__gt=hoy,
            estado="pendiente"
        )
        proximos = list(qs_proximos)
        etiqueta_periodo = "Operativo de hoy"

    # Cuando existe una selección temporal explícita, la pantalla muestra SOLO ese período.
    if seleccion_inicio and seleccion_fin:
        dia_list = list(base_qs.filter(fecha__range=(seleccion_inicio, seleccion_fin)))
        atrasados = []
        proximos = []
        if seleccion_inicio == seleccion_fin:
            etiqueta_periodo = f"Día {seleccion_inicio.strftime('%d/%m/%Y')}"
        elif periodo_tipo == "semana":
            etiqueta_periodo = f"Semana {seleccion_inicio.strftime('%d/%m/%Y')} al {seleccion_fin.strftime('%d/%m/%Y')}"
        elif periodo_tipo == "mes":
            etiqueta_periodo = seleccion_inicio.strftime("Mes %m/%Y")
        else:
            etiqueta_periodo = f"Rango {seleccion_inicio.strftime('%d/%m/%Y')} al {seleccion_fin.strftime('%d/%m/%Y')}"

    ordenes_qs = _ordenes_operativas(int(trabajador_id) if trabajador_id.isdigit() else None, ciudad)
    pendientes_ot = _ordenes_pendientes(ordenes_qs)
    if seleccion_inicio and seleccion_fin:
        dia_list = _mezclar_actividades(dia_list, ordenes_qs.filter(fecha__range=(seleccion_inicio, seleccion_fin)))
    elif fecha_seleccionada:
        dia_list = _mezclar_actividades(dia_list, ordenes_qs.filter(fecha=fecha_seleccionada))
    elif filtro == "atrasados":
        atrasados = _mezclar_actividades(atrasados, pendientes_ot.filter(fecha__lt=hoy))
    elif filtro == "pendientes_hoy":
        dia_list = _mezclar_actividades(dia_list, pendientes_ot.filter(fecha=hoy))
    elif filtro not in ("sin_asignar", "urgentes"):
        dia_list = _mezclar_actividades(dia_list, ordenes_qs.filter(fecha=hoy))
        atrasados = _mezclar_actividades(atrasados, pendientes_ot.filter(fecha__lt=hoy))
        proximos = _mezclar_actividades(proximos, pendientes_ot.filter(fecha__gt=hoy))

    if q:
        dia_list = _filtrar_mantenimientos_por_busqueda(dia_list, q)
        atrasados = _filtrar_mantenimientos_por_busqueda(atrasados, q)
        proximos = _filtrar_mantenimientos_por_busqueda(proximos, q)

    # Resumen principal: siempre describe exclusivamente el día que el
    # administrador está consultando (hoy o la fecha elegida en calendario).
    fecha_resumen = fecha_seleccionada or hoy
    qs_resumen_dia = base_qs.filter(fecha=fecha_resumen)
    total_resumen_dia = qs_resumen_dia.exclude(estado="cancelado").count()
    realizados_resumen_dia = qs_resumen_dia.filter(estado="realizado").count()
    pendientes_resumen_dia = qs_resumen_dia.filter(estado="pendiente").count()
    cancelados_resumen_dia = qs_resumen_dia.filter(estado="cancelado").count()
    sin_asignar_resumen_dia = qs_resumen_dia.filter(
        estado="pendiente", trabajadores__isnull=True
    ).distinct().count()
    ot_dia = ordenes_qs.filter(fecha=fecha_resumen)
    total_resumen_dia += ot_dia.exclude(estado="cancelada").count()
    realizados_resumen_dia += ot_dia.filter(estado="completada").count()
    pendientes_resumen_dia += _ordenes_pendientes(ot_dia).count()
    cancelados_resumen_dia += ot_dia.filter(estado="cancelada").count()
    cumplimiento_resumen_dia = round(
        (realizados_resumen_dia / total_resumen_dia) * 100, 1
    ) if total_resumen_dia else 0

    estado_dia = request.GET.get("estado_dia", "")
    if estado_dia in ("programados", "pendiente", "realizado"):
        dia_list = _mezclar_actividades(qs_resumen_dia, ot_dia)
        if q:
            dia_list = _filtrar_mantenimientos_por_busqueda(dia_list, q)
        dia_list = _filtrar_estado_dia(dia_list, estado_dia)
        atrasados = []
        proximos = []
        etiqueta_periodo = f"{ {'programados': 'Programados', 'pendiente': 'Pendientes', 'realizado': 'Realizados'}[estado_dia]} · {fecha_resumen:%d/%m/%Y}"

    total_dia_reales = len(dia_list)
    total_atrasados_reales = len(atrasados)
    for m in atrasados:
        m.dias_atraso = max((hoy - m.fecha).days, 0)

    # No recortamos estas listas en backend: “Ver más” ahora funciona en la
    # misma página y la plantilla oculta inicialmente los elementos excedentes.
    mostrar_ver_mas_dia = total_dia_reales > 20
    mostrar_ver_mas_atrasados = total_atrasados_reales > 20

    resumen_trabajadores = _resumen_trabajadores_desde_listas(dia_list, atrasados, proximos)

    sin_asignar_dia = _sin_asignar_count(dia_list)
    sin_asignar_atrasados = _sin_asignar_count(atrasados)
    sin_asignar_proximos = _sin_asignar_count(proximos)

    total_sin_asignar = (
        sin_asignar_dia +
        sin_asignar_atrasados +
        sin_asignar_proximos
    )

    calendario_operativo = _build_calendario_mantenimientos(anio_cal, mes_cal, ordenes_qs=ordenes_qs, mantenimientos_qs=base_qs, q=q)

    total_proximos_reales = len(proximos)
    mostrar_boton_ver_mas_proximos = (
        not filtro and not fecha_seleccionada and total_proximos_reales > 10
    )

    # ==========================================
    # NUEVO: agenda semanal PRO
    # ==========================================
    fecha_base_agenda = fecha_seleccionada or hoy
    inicio_agenda = fecha_base_agenda - timedelta(days=fecha_base_agenda.weekday())
    fin_agenda = inicio_agenda + timedelta(days=6)

    agenda_items = list(
        base_qs.filter(fecha__range=(inicio_agenda, fin_agenda))
    )

    agenda_items = _mezclar_actividades(agenda_items, ordenes_qs.filter(fecha__range=(inicio_agenda, fin_agenda)))
    if q:
        agenda_items = _filtrar_mantenimientos_por_busqueda(agenda_items, q)

    agenda_semanal = _build_agenda_semanal_mantenimientos(
        fecha_base=fecha_base_agenda,
        items=agenda_items,
    )

    semana_anterior = inicio_agenda - timedelta(days=7)
    semana_siguiente = inicio_agenda + timedelta(days=7)

    # KPIs operativos coherentes en tres horizontes. Respetan los filtros de
    # ciudad/trabajador y no dependen de las listas truncadas de la interfaz.
    def _kpis_periodo(qs, ot):
        qs = qs.exclude(estado="cancelado")
        datos = qs.aggregate(
            total=Count("id", distinct=True),
            realizados=Count("id", filter=Q(estado="realizado"), distinct=True),
            pendientes=Count("id", filter=Q(estado="pendiente"), distinct=True),
        )
        total = int(datos.get("total") or 0) + ot.exclude(estado="cancelada").count()
        realizados = int(datos.get("realizados") or 0) + ot.filter(estado="completada").count()
        pendientes = int(datos.get("pendientes") or 0) + _ordenes_pendientes(ot).count()
        return {
            "total": total,
            "realizados": realizados,
            "pendientes": pendientes,
            "cumplimiento": round((realizados / total) * 100, 1) if total else 0,
        }

    primer_dia_mes, ultimo_dia_mes = _inicio_fin_mes(anio_cal, mes_cal)
    kpi_dia = _kpis_periodo(base_qs.filter(fecha=fecha_resumen), ordenes_qs.filter(fecha=fecha_resumen))
    kpi_semana = _kpis_periodo(base_qs.filter(fecha__range=(inicio_agenda, fin_agenda)), ordenes_qs.filter(fecha__range=(inicio_agenda, fin_agenda)))
    kpi_mes = _kpis_periodo(base_qs.filter(fecha__range=(primer_dia_mes, ultimo_dia_mes)), ordenes_qs.filter(fecha__range=(primer_dia_mes, ultimo_dia_mes)))

    # Análisis exacto del período seleccionado, sin usar listas truncadas de interfaz.
    seleccion_qs = base_qs.exclude(estado="cancelado").filter(fecha__range=(seleccion_inicio, seleccion_fin)) if seleccion_inicio and seleccion_fin else base_qs.exclude(estado="cancelado").filter(fecha=fecha_resumen)
    ot_seleccion = ordenes_qs.filter(fecha__range=(seleccion_inicio, seleccion_fin)) if seleccion_inicio and seleccion_fin else ordenes_qs.filter(fecha=fecha_resumen)
    kpi_seleccion = _kpis_periodo(seleccion_qs, ot_seleccion)
    trabajadores_activos = list(Trabajador.objects.select_related("user").filter(activo=True).order_by("user__first_name", "user__username"))
    trabajadores_periodo = _estadisticas_periodo_operativo(seleccion_qs, trabajadores_activos)

    por_id = {x["id"]: x for x in trabajadores_periodo}
    for o in ot_seleccion.exclude(estado="cancelada"):
        if not o.trabajador.activo:
            continue
        x = por_id.setdefault(o.trabajador_id, {"id": o.trabajador_id, "nombre": o.trabajador.user.get_full_name() or o.trabajador.user.username, "total": 0, "realizados": 0, "pendientes": 0})
        x["total"] += 1
        x["realizados"] += int(o.estado == "completada")
        x["pendientes"] += int(o.estado in ("pendiente", "en_proceso") and not o.pendiente_revision)
        x["cumplimiento"] = round(x["realizados"] / x["total"] * 100, 1)
    trabajadores_periodo = list(por_id.values())
    return render(
        request,
        "dashboard/admin_operativo.html",
        {
            **_enlaces_estado_dia(request, fecha_resumen),
            "hoy": hoy,
            "q": q,
            "ciudad": ciudad,
            "ciudades": Ciudad.objects.filter(activa=True).order_by("orden", "nombre"),
            "trabajador_id": trabajador_id,
            "trabajadores_filtro": trabajadores_activos,
            "modo_actual": filtro,
            "vista_actual": vista_actual,
            "etiqueta_periodo": etiqueta_periodo,
            "dia_list": dia_list,
            "atrasados": atrasados,
            "proximos": proximos,
            "resumen_trabajadores": resumen_trabajadores,
            "sin_asignar_dia": sin_asignar_dia,
            "sin_asignar_atrasados": sin_asignar_atrasados,
            "sin_asignar_proximos": sin_asignar_proximos,
            "total_sin_asignar": total_sin_asignar,
            "anio_cal": anio_cal,
            "mes_cal": mes_cal,
            "anio_cal_ant": anio_cal_ant,
            "mes_cal_ant": mes_cal_ant,
            "anio_cal_sig": anio_cal_sig,
            "mes_cal_sig": mes_cal_sig,
            "calendario_operativo": calendario_operativo,
            "ver_mas_proximos": ver_mas_proximos,
            "mostrar_boton_ver_mas_proximos": mostrar_boton_ver_mas_proximos,
            "total_proximos_reales": total_proximos_reales,
            "total_dia_reales": total_dia_reales,
            "total_atrasados_reales": total_atrasados_reales,
            "mostrar_ver_mas_dia": mostrar_ver_mas_dia,
            "mostrar_ver_mas_atrasados": mostrar_ver_mas_atrasados,
            "ver_mas_dia": ver_mas_dia,
            "ver_mas_atrasados": ver_mas_atrasados,
            "fecha_seleccionada": fecha_seleccionada,
            "fecha_seleccionada_str": fecha_seleccionada_str,
            "agenda_semanal": agenda_semanal,
            "agenda_fecha_base": fecha_base_agenda,
            "agenda_semana_anterior": semana_anterior,
            "agenda_semana_siguiente": semana_siguiente,
            "fecha_resumen": fecha_resumen,
            "total_resumen_dia": total_resumen_dia,
            "realizados_resumen_dia": realizados_resumen_dia,
            "pendientes_resumen_dia": pendientes_resumen_dia,
            "cancelados_resumen_dia": cancelados_resumen_dia,
            "sin_asignar_resumen_dia": sin_asignar_resumen_dia,
            "cumplimiento_resumen_dia": cumplimiento_resumen_dia,
            "kpi_dia": kpi_dia,
            "kpi_semana": kpi_semana,
            "kpi_mes": kpi_mes,
            "periodo_tipo": periodo_tipo,
            "periodo_fecha_str": periodo_fecha_str,
            "periodo_desde_str": periodo_desde_str,
            "periodo_hasta_str": periodo_hasta_str,
            "seleccion_inicio": seleccion_inicio,
            "seleccion_fin": seleccion_fin,
            "kpi_seleccion": kpi_seleccion,
            "trabajadores_periodo": trabajadores_periodo,
            "es_admin": True,
        },
    )



@login_required
@require_http_methods(["POST"])
def mantenimiento_cancelar_view(request, pk):
    """Cancela una visita pendiente sin contabilizarla como incumplimiento del trabajador."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    mantenimiento = get_object_or_404(Mantenimiento, pk=pk)
    motivo = (request.POST.get("motivo_cancelacion", "") or "").strip()
    siguiente = request.POST.get("next", "") or request.META.get("HTTP_REFERER", "/dashboard/operativo/")
    if not url_has_allowed_host_and_scheme(siguiente, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        siguiente = "/dashboard/operativo/"

    if mantenimiento.estado == "realizado":
        messages.error(request, "Un mantenimiento realizado no puede cancelarse.")
        return redirect(siguiente)
    if mantenimiento.estado == "cancelado":
        messages.info(request, "Esta visita ya estaba cancelada.")
        return redirect(siguiente)
    if not motivo:
        messages.error(request, "Debes indicar el motivo de la cancelación.")
        return redirect(siguiente)

    mantenimiento.estado = "cancelado"
    mantenimiento.motivo_cancelacion = motivo
    mantenimiento.cancelado_en = timezone.now()
    mantenimiento.cancelado_por = request.user
    mantenimiento.save(update_fields=["estado", "motivo_cancelacion", "cancelado_en", "cancelado_por"])
    messages.success(request, "Visita cancelada. No contará como atraso ni incumplimiento del trabajador.")
    return redirect(siguiente)

# -------------------
# Detalle mantenimiento
# -------------------
@login_required
@login_required
def foto_mantenimiento_archivo_view(request, pk):
    """Abre una evidencia persistente o muestra un aviso si el archivo histórico se perdió."""
    foto = get_object_or_404(FotoMantenimiento, pk=pk)
    mantenimiento = foto.mantenimiento
    if es_admin(request.user):
        permitido = True
    elif es_trabajador(request.user):
        try:
            permitido = mantenimiento.trabajadores.filter(pk=request.user.trabajador.pk).exists()
        except Exception:
            permitido = False
    else:
        permitido = False
    if not permitido:
        return render(request, "dashboard/no_autorizado.html", status=403)

    archivo = foto.imagen
    disponible = False
    if archivo and archivo.name:
        try:
            disponible = archivo.storage.exists(archivo.name)
        except Exception:
            disponible = bool(settings.CLOUDINARY_URL)
    if disponible:
        try:
            return redirect(archivo.url)
        except Exception:
            pass
    svg = """<svg xmlns='http://www.w3.org/2000/svg' width='1200' height='700' viewBox='0 0 1200 700'><rect width='1200' height='700' fill='#f3f6f9'/><rect x='80' y='80' width='1040' height='540' rx='28' fill='#fff' stroke='#d8e1ea' stroke-width='4'/><text x='600' y='320' text-anchor='middle' font-family='Arial,sans-serif' font-size='42' font-weight='700' fill='#334155'>Archivo histórico no disponible</text><text x='600' y='385' text-anchor='middle' font-family='Arial,sans-serif' font-size='28' fill='#64748b'>El registro se conserva, pero el archivo físico ya no existe.</text></svg>"""
    return HttpResponse(svg, content_type='image/svg+xml')


def mantenimiento_detalle_view(request, pk):
    """Detalle unificado del mantenimiento.

    Inspección, limpieza, consumos, fotografías y cierre se procesan en un
    único POST. Las actividades son opcionales; únicamente las tres fotos
    requeridas son obligatorias para finalizar.
    """
    mantenimiento = get_object_or_404(Mantenimiento, pk=pk)

    if es_admin(request.user):
        permitido = True
    elif es_trabajador(request.user):
        try:
            trabajador = request.user.trabajador
            permitido = mantenimiento.trabajadores.filter(pk=trabajador.pk).exists()
        except Exception:
            permitido = False
    else:
        permitido = False

    if not permitido:
        return render(request, "dashboard/no_autorizado.html", status=403)

    es_usuario_admin = es_admin(request.user)
    trabajador_actual = None
    if es_trabajador(request.user):
        try:
            trabajador_actual = request.user.trabajador
        except Exception:
            trabajador_actual = None

    contrato_quimicos = mantenimiento.contrato
    modalidad_quimicos = "cliente" if contrato_quimicos.quimicos_proveedor == "cliente" else (
        "contrato" if contrato_quimicos.quimicos_almacenamiento == "contrato" else "trabajador"
    )

    # Inventarios disponibles para registrar consumos. Un contrato con inventario
    # en sitio puede mezclar, línea por línea, stock del contrato y stock personal
    # del técnico. Los demás contratos conservan su modalidad normal.
    inventario_contrato_mantenimiento = []
    inventario_trabajador_mantenimiento = []
    inventario_trabajadores_admin = []

    if modalidad_quimicos == "contrato":
        inventario_contrato_mantenimiento = list(
            InventarioContrato.objects.filter(
                contrato=contrato_quimicos,
                stock__gt=0,
                insumo__activo=True,
                insumo__puede_mantenimiento=True,
            ).select_related("insumo").order_by("insumo__nombre")
        )
        if trabajador_actual:
            inventario_trabajador_mantenimiento = list(
                InventarioTrabajador.objects.filter(
                    trabajador=trabajador_actual,
                    stock__gt=0,
                    insumo__activo=True,
                    insumo__puede_mantenimiento=True,
                ).select_related("insumo").order_by("insumo__nombre")
            )
        elif es_usuario_admin:
            inventario_trabajadores_admin = list(
                InventarioTrabajador.objects.filter(
                    trabajador__in=mantenimiento.trabajadores.filter(activo=True),
                    stock__gt=0,
                    insumo__activo=True,
                    insumo__puede_mantenimiento=True,
                ).select_related("insumo", "trabajador", "trabajador__user")
                .order_by("trabajador__user__username", "insumo__nombre")
            )
        inventario_mantenimiento = inventario_contrato_mantenimiento
        insumos = [x.insumo for x in inventario_contrato_mantenimiento]
    elif modalidad_quimicos == "cliente":
        # Los químicos pertenecen al cliente. No se ofrece catálogo ni inventario
        # JVAQUA para evitar consumos accidentales y cualquier impacto en costos.
        inventario_mantenimiento = []
        insumos = []
    elif trabajador_actual:
        inventario_trabajador_mantenimiento = list(
            InventarioTrabajador.objects.filter(
                trabajador=trabajador_actual,
                stock__gt=0,
                insumo__activo=True,
                insumo__puede_mantenimiento=True,
            ).select_related("insumo").order_by("insumo__nombre")
        )
        inventario_mantenimiento = inventario_trabajador_mantenimiento
        insumos = [x.insumo for x in inventario_trabajador_mantenimiento]
    else:
        inventario_mantenimiento = []
        if es_usuario_admin:
            inventario_trabajadores_admin = list(
                InventarioTrabajador.objects.filter(
                    trabajador__in=mantenimiento.trabajadores.filter(activo=True),
                    stock__gt=0,
                    insumo__activo=True,
                    insumo__puede_mantenimiento=True,
                ).select_related("insumo", "trabajador", "trabajador__user")
                .order_by("trabajador__user__username", "insumo__nombre")
            )
        insumos = list(Insumo.objects.filter(activo=True, puede_mantenimiento=True).order_by("nombre"))

    trabajadores_mantenimiento = list(
        mantenimiento.trabajadores.filter(activo=True)
        .select_related("user")
        .order_by("user__username")
    )
    esta_realizado = mantenimiento.estado == "realizado"
    esta_cancelado = mantenimiento.estado == "cancelado"
    checklist, _ = ChecklistMantenimiento.objects.get_or_create(mantenimiento=mantenimiento)

    cliente_operativo = mantenimiento.cliente
    direccion_operativa = (cliente_operativo.direccion or "").strip()
    maps_url = (cliente_operativo.enlace_google_maps or "").strip()
    if not maps_url and direccion_operativa:
        maps_url = "https://www.google.com/maps/search/?api=1&query=" + quote(direccion_operativa)
    # El acceso a WhatsApp es compartido por administración y técnicos autorizados.
    # La vista de destino mantiene la validación de permisos según el rol.
    whatsapp_disponible = bool(_telefono_whatsapp_ecuador(cliente_operativo.telefono))

    if request.method == "POST" and esta_cancelado:
        messages.error(request, "Esta visita fue cancelada por administración y no puede registrarse como realizada.")
        return redirect("mantenimiento_detalle", pk=mantenimiento.pk)

    if request.method == "POST":
        accion = (request.POST.get("accion") or "").strip()
        next_url = (request.POST.get("next", "") or "").strip()

        def safe_return_url():
            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=not settings.DEBUG,
            ):
                return next_url
            return f"/dashboard/mantenimientos/{mantenimiento.pk}/"

        if accion == "actualizar_novedad":
            if not es_usuario_admin:
                messages.error(request, "Solo administración puede gestionar las novedades.")
                return redirect(safe_return_url())
            novedad = get_object_or_404(NovedadMantenimiento, mantenimiento=mantenimiento)
            nuevo_estado = (request.POST.get("estado_novedad") or "").strip()
            if nuevo_estado not in {"pendiente", "revision", "resuelta"}:
                messages.error(request, "Estado de novedad no válido.")
                return redirect(safe_return_url())
            novedad.estado = nuevo_estado
            novedad.nota_gestion = (request.POST.get("nota_gestion") or "").strip()
            novedad.gestionada_por = request.user
            novedad.gestionada_en = timezone.now()
            novedad.save(update_fields=["estado", "nota_gestion", "gestionada_por", "gestionada_en", "actualizada_en"])
            messages.success(request, f"Novedad actualizada: {novedad.get_estado_display()}.")
            return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/#novedad-administrativa")

        if accion == "clasificar_fuera_fecha":
            if not es_usuario_admin:
                messages.error(request, "Solo administración puede clasificar una realización fuera de fecha.")
                return redirect(safe_return_url())
            if mantenimiento.estado != "realizado" or not mantenimiento.realizado_fuera_fecha:
                messages.error(request, "Este mantenimiento no tiene una realización fuera de fecha para clasificar.")
                return redirect(safe_return_url())
            motivo = (request.POST.get("motivo_fuera_fecha") or "").strip()
            motivos_validos = {x[0] for x in Mantenimiento.MOTIVO_FUERA_FECHA_CHOICES}
            if motivo not in motivos_validos:
                messages.error(request, "Selecciona un motivo válido.")
                return redirect(safe_return_url())
            mantenimiento.motivo_fuera_fecha = motivo
            mantenimiento.nota_fuera_fecha = (request.POST.get("nota_fuera_fecha") or "").strip()
            mantenimiento.save(update_fields=["motivo_fuera_fecha", "nota_fuera_fecha"])
            messages.success(request, "Motivo de realización fuera de fecha actualizado.")
            return redirect(safe_return_url())

        if accion == "marcar_pendiente":
            if not es_usuario_admin:
                messages.error(request, "Solo un administrador puede reabrir un mantenimiento realizado.")
                return redirect(safe_return_url())
            mantenimiento.estado = "pendiente"
            mantenimiento.borrador_guardado = True
            mantenimiento.realizado_en = None
            mantenimiento.motivo_fuera_fecha = ""
            mantenimiento.nota_fuera_fecha = ""
            mantenimiento.save(update_fields=["estado", "borrador_guardado", "realizado_en", "motivo_fuera_fecha", "nota_fuera_fecha"])
            # En contratos Por visita, revertir la ejecución retira únicamente
            # los movimientos pendientes originados por esa visita.
            from finanzas.cuentas_por_cobrar import anular_factura_visita_no_realizada
            from finanzas.sincronizacion import sincronizar_nomina_por_visita
            anular_factura_visita_no_realizada(mantenimiento)
            sincronizar_nomina_por_visita(mantenimiento)

            actor = request.user.username
            _notificar_admins(
                titulo="🟡 Mantenimiento pendiente",
                mensaje=f"El mantenimiento de {mantenimiento.cliente} fue marcado como pendiente por {actor}.",
                url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
                enviar_push=False,
                excluir_user_id=request.user.id if es_usuario_admin else None,
            )
            _registrar_actividad(
                user=request.user,
                titulo="Mantenimiento pendiente",
                descripcion=f"{actor} marcó como pendiente el mantenimiento de {mantenimiento.cliente}.",
                url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
            )
            messages.success(request, f"Mantenimiento de {mantenimiento.cliente} marcado como pendiente.")
            return redirect(safe_return_url())

        if accion not in {"guardar_borrador_unificado", "finalizar_unificado"}:
            messages.error(request, "Acción de mantenimiento no válida.")
            return redirect(safe_return_url())

        if esta_realizado:
            messages.error(
                request,
                "Este mantenimiento está realizado y bloqueado para cambios. Debes volverlo a pendiente para editarlo.",
            )
            return redirect(safe_return_url())

        finalizar = accion == "finalizar_unificado"
        consumos_creados = []
        fotos_subidas = []

        # Validación previa: al finalizar comprobamos las evidencias antes de
        # descontar inventario o escribir archivos. Así evitamos cualquier
        # efecto parcial incluso fuera de la transacción de base de datos.
        if finalizar:
            nombres_existentes = {
                f.descripcion
                for f in mantenimiento.fotos.all()
                if _nombre_foto_valido(f.descripcion)
            }
            nombres_nuevos = set()
            if request.FILES.get("foto_inicio"):
                nombres_nuevos.add("Inicio de Mantenimiento")
            if request.FILES.get("foto_fin"):
                nombres_nuevos.add("Fin de Mantenimiento")
            if request.FILES.get("foto_nivel"):
                nombres_nuevos.add("Nivel PH y Cl")
            faltantes_previos = [
                nombre for nombre in FOTOS_REQUERIDAS
                if nombre not in nombres_existentes | nombres_nuevos
            ]
            if faltantes_previos:
                messages.error(
                    request,
                    "Para finalizar debes cargar las 3 fotografías obligatorias. "
                    f"Faltan: {', '.join(faltantes_previos)}.",
                )
                return redirect(safe_return_url())

        try:
            with transaction.atomic():
                # ---------------------------------------------------------
                # 1) Inspección y limpieza (opcionales)
                # ---------------------------------------------------------
                campos_bool = [
                    "aspirado",
                    "cepillado",
                    "recoleccion_basura",
                    "limpieza_filtros",
                    "retrolavado_arena",
                    "limpieza_filos",
                ]
                for campo in campos_bool:
                    setattr(checklist, campo, request.POST.get(campo) == "on")

                checklist.bomba_estado = request.POST.get("bomba_estado", "")
                checklist.bomba_novedad = request.POST.get("bomba_novedad", "").strip()
                checklist.filtro_estado = request.POST.get("filtro_estado", "")
                checklist.filtro_novedad = request.POST.get("filtro_novedad", "").strip()
                checklist.nivel_agua = request.POST.get("nivel_agua", "")

                # Los campos químicos del checklist quedan obsoletos desde
                # Inventario Inteligente. Se limpian al volver a guardar un
                # mantenimiento pendiente para no duplicar información.
                checklist.cloro_granulado = False
                checklist.tricloro = False
                checklist.alguicida = False
                checklist.metasilicato = False
                checklist.floculante = False
                checklist.save()

                # Estado del agua se conserva en el campo compatible ya
                # existente, pero ahora forma parte de Inspección Inicial.
                mantenimiento.estado_agua_rapido = request.POST.get("estado_agua", "")
                mantenimiento.equipo_rapido = ""
                mantenimiento.recomendaciones_rapidas = []
                mantenimiento.observaciones = request.POST.get(
                    "observaciones", mantenimiento.observaciones
                ).strip()
                mantenimiento.borrador_guardado = not finalizar
                mantenimiento.save(
                    update_fields=[
                        "estado_agua_rapido",
                        "equipo_rapido",
                        "recomendaciones_rapidas",
                        "observaciones",
                        "borrador_guardado",
                    ]
                )

                # ---------------------------------------------------------
                # 2) Productos utilizados. Se pueden agregar varias filas
                #    dentro del mismo formulario.
                # ---------------------------------------------------------
                ids_insumo = request.POST.getlist("producto_insumo_id")
                cantidades = request.POST.getlist("producto_cantidad")
                unidades = request.POST.getlist("producto_unidad")
                origenes = request.POST.getlist("producto_origen")

                # Regla de negocio: cuando el cliente proporciona los químicos,
                # este mantenimiento no puede registrar nuevos consumos. Además
                # de ocultarlo en la interfaz, se fuerza aquí en servidor para
                # que un POST manipulado nunca descuente inventario ni genere
                # costos/egresos en JVAQUA.
                if mantenimiento.contrato.quimicos_proveedor == "cliente":
                    ids_insumo = []
                    cantidades = []
                    unidades = []
                    origenes = []

                if trabajador_actual:
                    trabajador_consumo = trabajador_actual
                else:
                    trabajador_consumo_id = (request.POST.get("trabajador_consumo_id") or "").strip()
                    trabajador_consumo = None
                    if any(x.strip() for x in ids_insumo):
                        if not trabajador_consumo_id:
                            raise ValueError("Selecciona el trabajador que utilizó los productos.")
                        trabajador_consumo = get_object_or_404(
                            Trabajador, pk=trabajador_consumo_id, activo=True
                        )
                        if not mantenimiento.trabajadores.filter(pk=trabajador_consumo.pk).exists():
                            raise ValueError(
                                "El trabajador seleccionado no está asignado a este mantenimiento."
                            )

                for index, insumo_id in enumerate(ids_insumo):
                    insumo_id = (insumo_id or "").strip()
                    if not insumo_id:
                        continue

                    cantidad_ingresada = cantidades[index] if index < len(cantidades) else ""
                    unidad = unidades[index] if index < len(unidades) else "kg"
                    insumo = get_object_or_404(
                        Insumo,
                        pk=insumo_id,
                        activo=True,
                        puede_mantenimiento=True,
                    )

                    cantidad_base = convertir_a_base(insumo, cantidad_ingresada, unidad)
                    contrato_consumo = mantenimiento.contrato

                    if contrato_consumo.quimicos_proveedor == "cliente":
                        origen_inventario = "cliente"
                        costo_unitario = Decimal("0.0000")
                        costo_total = Decimal("0.00")
                    else:
                        origen_solicitado = (origenes[index] if index < len(origenes) else "").strip()
                        if contrato_consumo.quimicos_almacenamiento == "contrato":
                            if origen_solicitado not in {"contrato", "trabajador"}:
                                raise ValueError("Selecciona si el producto sale del inventario en sitio o de tu inventario.")
                            origen_inventario = origen_solicitado
                        else:
                            # Los contratos sin inventario en sitio siempre consumen
                            # del inventario del trabajador, aunque el navegador envíe
                            # un valor manipulado.
                            origen_inventario = "trabajador"

                        if origen_inventario == "contrato":
                            movimiento = consumir_contrato(
                                contrato=contrato_consumo,
                                insumo=insumo,
                                trabajador=trabajador_consumo,
                                cantidad_base=cantidad_base,
                                mantenimiento=mantenimiento,
                                usuario=request.user,
                            )
                        else:
                            if not trabajador_consumo:
                                raise ValueError("Selecciona el trabajador que utilizó los productos.")
                            movimiento = consumir_trabajador(
                                insumo=insumo,
                                trabajador=trabajador_consumo,
                                cantidad_base=cantidad_base,
                                mantenimiento=mantenimiento,
                                usuario=request.user,
                            )
                        costo_unitario = movimiento.costo_unitario
                        costo_total = movimiento.total_costo

                    uso = UsoInsumo.objects.create(
                        mantenimiento=mantenimiento,
                        insumo=insumo,
                        trabajador=trabajador_consumo,
                        cantidad=cantidad_base,
                        cantidad_ingresada=Decimal(str(cantidad_ingresada).replace(",", ".")),
                        unidad_registro=unidad,
                        costo_unitario=costo_unitario,
                        costo_total=costo_total,
                        origen_inventario=origen_inventario,
                    )
                    consumos_creados.append(uso)

                    if origen_inventario == "contrato":
                        inv_contrato = InventarioContrato.objects.filter(contrato=contrato_consumo, insumo=insumo).first()
                        if inv_contrato and inv_contrato.stock_estimado <= Decimal(inv_contrato.stock_minimo or 0):
                            titulo = f"⚠ Reposición requerida · {contrato_consumo.cliente}"
                            mensaje = f"{insumo.nombre} llegó al mínimo del inventario en sitio ({inv_contrato.stock_estimado:.3f} {insumo.unidad_corta})."
                            url_alerta = f"/dashboard/contratos/{contrato_consumo.pk}/#inventario-sitio"
                            _notificar_admins(titulo=titulo, mensaje=mensaje, url=url_alerta, enviar_push=False)
                            responsable = contrato_consumo.responsable_reposicion or contrato_consumo.tecnico_designado
                            if responsable and getattr(responsable, "user_id", None):
                                _crear_notificacion(responsable.user, titulo, mensaje, url=url_alerta, enviar_push=False)

                # ---------------------------------------------------------
                # 3) Fotografías requeridas. Las nuevas se guardan junto a
                #    todo el formulario; las ya existentes se respetan.
                # ---------------------------------------------------------
                mapa_fotos = [
                    ("Inicio de Mantenimiento", request.FILES.get("foto_inicio")),
                    ("Fin de Mantenimiento", request.FILES.get("foto_fin")),
                    ("Nivel PH y Cl", request.FILES.get("foto_nivel")),
                ]
                existentes = {
                    f.descripcion: f
                    for f in mantenimiento.fotos.all()
                    if _nombre_foto_valido(f.descripcion)
                }
                for tipo_foto, imagen in mapa_fotos:
                    if not imagen or tipo_foto in existentes:
                        continue
                    FotoMantenimiento.objects.create(
                        mantenimiento=mantenimiento,
                        imagen=imagen,
                        descripcion=tipo_foto,
                    )
                    fotos_subidas.append(tipo_foto)
                    existentes[tipo_foto] = True

                # ---------------------------------------------------------
                # 4) Finalización. Solo las 3 fotografías son obligatorias.
                #    Si falta alguna, toda la transacción se revierte,
                #    incluyendo consumos de inventario añadidos en este POST.
                # ---------------------------------------------------------
                if finalizar:
                    faltantes = [nombre for nombre in FOTOS_REQUERIDAS if nombre not in existentes]
                    if faltantes:
                        raise ValueError(
                            "Para finalizar debes cargar las 3 fotografías obligatorias. "
                            f"Faltan: {', '.join(faltantes)}."
                        )
                    mantenimiento.estado = "realizado"
                    mantenimiento.borrador_guardado = False
                    mantenimiento.realizado_en = timezone.now()
                    mantenimiento.save(update_fields=["estado", "borrador_guardado", "realizado_en"])

                    # Por visita: el hecho financiero nace aquí, no cuando se
                    # programa la agenda. La transacción garantiza que no quede
                    # un cobro/nómina sin mantenimiento realizado.
                    from finanzas.cuentas_por_cobrar import generar_factura_visita_realizada
                    from finanzas.sincronizacion import sincronizar_nomina_por_visita
                    generar_factura_visita_realizada(mantenimiento, usuario=request.user)
                    sincronizar_nomina_por_visita(mantenimiento)

        except (ValueError, InventarioTrabajador.DoesNotExist, InventarioContrato.DoesNotExist) as exc:
            messages.error(request, str(exc) or "No se pudo guardar el mantenimiento.")
            return redirect(safe_return_url())
        except Exception:
            logger.exception("Error guardando mantenimiento unificado id=%s", mantenimiento.pk)
            messages.error(
                request,
                "Ocurrió un error al guardar. No se aplicaron cambios parciales; inténtalo nuevamente.",
            )
            return redirect(safe_return_url())

        actor = request.user.username
        if finalizar:
            novedad = _registrar_novedad_mantenimiento(mantenimiento, checklist, request.user)
            if novedad:
                _notificar_admins(
                    titulo="⚠️ Mantenimiento realizado CON NOVEDAD",
                    mensaje=f"{mantenimiento.cliente} · {actor}. {novedad.detalle}",
                    url=f"/dashboard/mantenimientos/{mantenimiento.pk}/#novedad-administrativa",
                    enviar_push=True,
                    excluir_user_id=request.user.id if es_usuario_admin else None,
                )
            else:
                _notificar_admins(
                    titulo="✅ Mantenimiento realizado",
                    mensaje=f"El mantenimiento de {mantenimiento.cliente} fue finalizado por {actor}.",
                    url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
                    enviar_push=True,
                    excluir_user_id=request.user.id if es_usuario_admin else None,
                )
            _registrar_actividad(
                user=request.user,
                titulo="Mantenimiento realizado",
                descripcion=(
                    f"{actor} finalizó el mantenimiento de {mantenimiento.cliente}. "
                    f"Nuevos consumos: {len(consumos_creados)}; fotos nuevas: {len(fotos_subidas)}."
                ),
                url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
            )
            messages.success(request, f"Mantenimiento de {mantenimiento.cliente} finalizado correctamente.")
        else:
            _registrar_actividad(
                user=request.user,
                titulo="Borrador de mantenimiento guardado",
                descripcion=(
                    f"{actor} guardó el borrador de {mantenimiento.cliente}. "
                    f"Nuevos consumos: {len(consumos_creados)}; fotos nuevas: {len(fotos_subidas)}."
                ),
                url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
            )
            messages.success(request, "Borrador guardado. Todo lo registrado quedó conservado.")

        return redirect(safe_return_url())

    lista_usos = mantenimiento.usos_insumos.select_related("insumo", "trabajador__user").all()
    # Privacidad financiera: el trabajador solo ve producto, cantidad y unidad.
    # Costos/valorizaciones pertenecen exclusivamente a Administración.
    if es_usuario_admin:
        lista_egresos = mantenimiento.egresos.all() if hasattr(mantenimiento, "egresos") else []
        total_egresos = sum((Decimal(u.subtotal()) for u in lista_usos), Decimal("0.00"))
    else:
        lista_egresos = []
        total_egresos = Decimal("0.00")

    fotos_qs = mantenimiento.fotos.all()
    fotos_por_nombre = {
        f.descripcion: f for f in fotos_qs if _nombre_foto_valido(f.descripcion)
    }
    fotos = [fotos_por_nombre[nombre] for nombre in FOTOS_REQUERIDAS if nombre in fotos_por_nombre]

    historial_cliente_reciente = []
    if es_usuario_admin:
        historial_cliente_reciente = (
            Mantenimiento.objects
            .filter(cliente=mantenimiento.cliente)
            .exclude(pk=mantenimiento.pk)
            .select_related("cliente", "contrato")
            .prefetch_related("trabajadores")
            .order_by("-fecha", "-id")[:5]
        )

    cantidad_fotos = len(fotos)
    cantidad_usos = lista_usos.count()
    checklist_limpieza_completados = sum(
        bool(valor)
        for valor in [
            checklist.aspirado,
            checklist.cepillado,
            checklist.recoleccion_basura,
            checklist.limpieza_filtros,
            checklist.retrolavado_arena,
            checklist.limpieza_filos,
        ]
    )
    checklist_inspeccion_completados = sum(
        bool(valor)
        for valor in [
            checklist.bomba_estado,
            checklist.filtro_estado,
            checklist.nivel_agua,
            mantenimiento.estado_agua_rapido,
        ]
    )
    checklist_completados = checklist_limpieza_completados + checklist_inspeccion_completados
    checklist_total = 10
    checklist_porcentaje = round((checklist_completados / checklist_total) * 100)

    puede_cerrar = cantidad_fotos == 3
    foto_inicio = fotos_por_nombre.get("Inicio de Mantenimiento")
    foto_fin = fotos_por_nombre.get("Fin de Mantenimiento")
    foto_nivel = fotos_por_nombre.get("Nivel PH y Cl")
    novedad_administrativa = NovedadMantenimiento.objects.filter(mantenimiento=mantenimiento).select_related("reportada_por", "gestionada_por").first()

    return render(
        request,
        "dashboard/mantenimiento_detalle.html",
        {
            "m": mantenimiento,
            "insumos": insumos,
            "lista_usos": lista_usos,
            "lista_egresos": lista_egresos,
            "inventario_mantenimiento": inventario_mantenimiento,
            "inventario_contrato_mantenimiento": inventario_contrato_mantenimiento,
            "inventario_trabajador_mantenimiento": inventario_trabajador_mantenimiento,
            "inventario_trabajadores_admin": inventario_trabajadores_admin,
            "modalidad_quimicos": modalidad_quimicos,
            "contrato_quimicos": contrato_quimicos,
            "trabajadores_mantenimiento": trabajadores_mantenimiento,
            "trabajador_actual": trabajador_actual,
            "total_egresos": total_egresos,
            "es_admin": es_usuario_admin,
            "base_template": "dashboard/base_admin.html" if es_usuario_admin else "dashboard/base_trabajador.html",
            "fotos": fotos,
            "cantidad_fotos": cantidad_fotos,
            "cantidad_usos": cantidad_usos,
            "puede_cerrar": puede_cerrar,
            "esta_realizado": esta_realizado,
            "esta_cancelado": esta_cancelado,
            "foto_inicio": foto_inicio,
            "foto_fin": foto_fin,
            "foto_nivel": foto_nivel,
            "novedad_administrativa": novedad_administrativa,
            "historial_cliente_reciente": historial_cliente_reciente,
            "checklist": checklist,
            "checklist_limpieza_completados": checklist_limpieza_completados,
            "checklist_inspeccion_completados": checklist_inspeccion_completados,
            "checklist_completados": checklist_completados,
            "checklist_total": checklist_total,
            "checklist_porcentaje": checklist_porcentaje,
            "cliente_operativo": cliente_operativo,
            "maps_url": maps_url,
            "whatsapp_disponible": whatsapp_disponible,
        },
    )


@login_required
@require_GET
def mantenimiento_whatsapp_cliente_view(request, pk):
    """Abre WhatsApp para un técnico asignado y registra el intento de contacto."""
    mantenimiento = get_object_or_404(
        Mantenimiento.objects.select_related("cliente"),
        pk=pk,
    )

    es_usuario_admin = es_admin(request.user)
    if not es_usuario_admin:
        if not es_trabajador(request.user):
            return render(request, "dashboard/no_autorizado.html", status=403)
        try:
            trabajador = request.user.trabajador
        except Exception:
            return render(request, "dashboard/no_autorizado.html", status=403)
        if not mantenimiento.trabajadores.filter(pk=trabajador.pk).exists():
            return render(request, "dashboard/no_autorizado.html", status=403)

    telefono = _telefono_whatsapp_ecuador(mantenimiento.cliente.telefono)
    if not telefono:
        messages.error(request, "El cliente no tiene un número de WhatsApp registrado.")
        return redirect("mantenimiento_detalle", pk=mantenimiento.pk)

    nombre_trabajador = (request.user.get_full_name() or "").strip() or request.user.username
    if es_usuario_admin:
        mensaje = "Hola, buenos días. Le contactamos de JVAQUA sobre el servicio de mantenimiento de su piscina."
    else:
        mensaje = (
            f"Hola, buenos días. Soy {nombre_trabajador}, técnico de JVAQUA. "
            "Me encuentro aquí en su domicilio para realizar el mantenimiento de su piscina."
        )

    _registrar_actividad(
        user=request.user,
        titulo="Acceso rápido de WhatsApp utilizado",
        descripcion=(
            f"{nombre_trabajador} abrió WhatsApp para contactar a "
            f"{mantenimiento.cliente} desde el mantenimiento #{mantenimiento.pk}."
        ),
        url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
    )

    return redirect(f"https://wa.me/{telefono}?text={quote(mensaje)}")


@login_required
def mi_cuenta_trabajador_view(request):
    if not es_trabajador(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = Trabajador.objects.select_related("user").filter(user=request.user).first()
    if trabajador is None:
        messages.warning(request, "Tu usuario todavía no está vinculado a una ficha de trabajador. Administración debe completar esa vinculación para mostrar tu cuenta, asignaciones y pagos.")
        return redirect("inicio")
    hoy = timezone.localdate()
    try:
        anio = int(request.GET.get("anio") or hoy.year)
        mes = int(request.GET.get("mes") or hoy.month)
        if mes < 1 or mes > 12:
            raise ValueError
    except (TypeError, ValueError):
        anio, mes = hoy.year, hoy.month

    obligaciones = list(
        ObligacionTrabajador.objects.filter(
            trabajador=trabajador,
            fecha_pago_programada__year=anio,
            fecha_pago_programada__month=mes,
        )
        .exclude(estado=ObligacionTrabajador.ESTADO_ANULADO)
        .select_related("contrato__cliente").prefetch_related("pagos")
        .order_by("fecha_pago_programada", "id")
    )
    generado = sum((o.valor_acordado for o in obligaciones), Decimal("0.00"))
    pagado = sum((o.monto_pagado for o in obligaciones), Decimal("0.00"))
    pendiente = sum((o.saldo for o in obligaciones), Decimal("0.00"))
    anticipos = list(AnticipoTrabajador.objects.filter(trabajador=trabajador).order_by("-fecha", "-id")[:30])
    anticipos_pendientes = sum((a.monto for a in anticipos if not a.descontado), Decimal("0.00"))
    proximas = [o.fecha_pago_programada for o in obligaciones if o.saldo > 0 and o.fecha_pago_programada]
    proximo_pago = min(proximas) if proximas else None
    contratos = list(Contrato.objects.filter(tecnico_designado=trabajador, activo=True).select_related("cliente").order_by("cliente__nombre"))
    mantenimientos_mes = Mantenimiento.objects.filter(trabajadores=trabajador, fecha__year=anio, fecha__month=mes)
    realizados_mes = mantenimientos_mes.filter(estado="realizado").count()
    pendientes_mes = mantenimientos_mes.filter(estado="pendiente").count()
    pagos_recientes = list(PagoTrabajador.objects.filter(obligacion__trabajador=trabajador, activo=True).select_related("obligacion__contrato__cliente").order_by("-fecha", "-id")[:30])
    lotes = list(LotePagoTrabajador.objects.filter(trabajador=trabajador, activo=True).order_by("-fecha", "-id")[:20])
    inventario_personal = list(
        InventarioTrabajador.objects.filter(trabajador=trabajador, stock__gt=0)
        .select_related("insumo").order_by("insumo__nombre")
    )
    movimientos_inventario_personal = list(
        MovimientoInventario.objects.filter(trabajador=trabajador)
        .select_related("insumo", "mantenimiento__cliente")
        .order_by("-creado_en", "-id")[:30]
    )
    return render(request, "dashboard/mi_cuenta_trabajador.html", {
        "trabajador": trabajador, "anio": anio, "mes": mes, "obligaciones": obligaciones,
        "generado": generado, "pagado": pagado, "pendiente": pendiente,
        "anticipos": anticipos, "anticipos_pendientes": anticipos_pendientes,
        "proximo_pago": proximo_pago, "contratos": contratos,
        "realizados_mes": realizados_mes, "pendientes_mes": pendientes_mes,
        "pagos_recientes": pagos_recientes, "lotes": lotes,
        "inventario_personal": inventario_personal,
        "movimientos_inventario_personal": movimientos_inventario_personal,
        "VAPID_PUBLIC_KEY": getattr(settings, "VAPID_PUBLIC_KEY", ""),
        "meses": [(1,"Enero"),(2,"Febrero"),(3,"Marzo"),(4,"Abril"),(5,"Mayo"),(6,"Junio"),(7,"Julio"),(8,"Agosto"),(9,"Septiembre"),(10,"Octubre"),(11,"Noviembre"),(12,"Diciembre")],
    })


@login_required
def foto_mantenimiento_eliminar_view(request, pk):
    foto = get_object_or_404(FotoMantenimiento, pk=pk)
    mantenimiento = foto.mantenimiento

    if es_admin(request.user):
        permitido = True
    elif es_trabajador(request.user):
        try:
            trabajador = request.user.trabajador
            permitido = mantenimiento.trabajadores.filter(pk=trabajador.pk).exists()
        except Exception:
            permitido = False
    else:
        permitido = False

    if not permitido:
        return render(request, "dashboard/no_autorizado.html", status=403)

    if mantenimiento.estado == "realizado":
        messages.error(request, "Este mantenimiento está realizado y bloqueado para cambios. Debes volverlo a pendiente para editarlo.")
        return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")

    if request.method == "POST":
        actor = request.user.username
        cliente_nombre = str(mantenimiento.cliente)
        foto_id = foto.pk
        foto_nombre = foto.descripcion or "foto"

        try:
            if foto.imagen:
                foto.imagen.delete(save=False)
        except Exception:
            logger.exception("No se pudo borrar el archivo físico de la foto id=%s", foto_id)

        foto.delete()

        _notificar_admins(
            titulo="🗑 Foto eliminada",
            mensaje=f"{actor} eliminó la foto '{foto_nombre}' del mantenimiento de {cliente_nombre}.",
            url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
            enviar_push=False,
            excluir_user_id=request.user.id if es_admin(request.user) else None,
        )
        _registrar_actividad(
            user=request.user,
            titulo="Foto eliminada",
            descripcion=f"{actor} eliminó la foto '{foto_nombre}' del mantenimiento de {cliente_nombre}.",
            url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
        )

        messages.success(request, "Foto eliminada correctamente.")
        return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")

    return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")


@login_required
def usoinsumo_eliminar_view(request, pk):
    uso = get_object_or_404(UsoInsumo, pk=pk)
    mantenimiento = uso.mantenimiento

    if es_admin(request.user):
        permitido = True
    elif es_trabajador(request.user):
        try:
            trabajador = request.user.trabajador
            permitido = mantenimiento.trabajadores.filter(pk=trabajador.pk).exists()
        except Exception:
            permitido = False
    else:
        permitido = False

    if not permitido:
        return render(request, "dashboard/no_autorizado.html", status=403)

    if mantenimiento.estado == "realizado":
        messages.error(request, "Este mantenimiento está realizado y bloqueado para cambios. Debes volverlo a pendiente para editarlo.")
        return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")

    if request.method == "POST":
        insumo = uso.insumo
        insumo_nombre = getattr(insumo, "nombre", "Insumo")
        cantidad = uso.cantidad

        origen_uso = getattr(uso, "origen_inventario", "trabajador") or "trabajador"
        if origen_uso in {"contrato", "cliente"} or (origen_uso == "trabajador" and uso.trabajador_id):
            revertir_consumo(uso=uso, usuario=request.user)
        elif getattr(uso, "egreso_id", None):
            # Registro histórico anterior al inventario inteligente.
            insumo.stock = Decimal(insumo.stock) + Decimal(uso.cantidad)
            insumo.save(update_fields=["stock"])

        if getattr(uso, "egreso_id", None):
            uso.egreso.delete()

        uso.delete()

        actor = request.user.username
        _notificar_admins(
            titulo="🗑 Insumo eliminado",
            mensaje=f"{actor} eliminó un uso de insumo en {mantenimiento.cliente}.",
            url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
            enviar_push=False,
            excluir_user_id=request.user.id if es_admin(request.user) else None,
        )
        _registrar_actividad(
            user=request.user,
            titulo="Insumo eliminado",
            descripcion=f"{actor} eliminó {insumo_nombre} x {cantidad} del mantenimiento de {mantenimiento.cliente}.",
            url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
        )

        messages.success(request, "Uso de insumo eliminado y stock devuelto.")
        return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")

    return render(
        request,
        "dashboard/usoinsumo_confirmar_eliminar.html",
        {
            "uso": uso,
            "es_admin": es_admin(request.user),
            "base_template": "dashboard/base_admin.html" if es_admin(request.user) else "dashboard/base_trabajador.html",
        },
    )


@login_required
def usoinsumo_editar_view(request, pk):
    uso = get_object_or_404(UsoInsumo, pk=pk)
    mantenimiento = uso.mantenimiento

    if es_admin(request.user):
        permitido = True
    elif es_trabajador(request.user):
        try:
            trabajador = request.user.trabajador
            permitido = mantenimiento.trabajadores.filter(pk=trabajador.pk).exists()
        except Exception:
            permitido = False
    else:
        permitido = False

    if not permitido:
        return render(request, "dashboard/no_autorizado.html", status=403)

    if mantenimiento.estado == "realizado":
        messages.error(request, "Este mantenimiento está realizado y bloqueado para cambios. Debes volverlo a pendiente para editarlo.")
        return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")

    if request.method == "POST":
        nueva_cantidad_str = request.POST.get("cantidad", "").strip()
        unidad = request.POST.get("unidad", uso.unidad_registro or "kg")
        try:
            nueva_base = convertir_a_base(uso.insumo, nueva_cantidad_str, unidad)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(f"/dashboard/usos/{uso.pk}/editar/")

        anterior = Decimal(uso.cantidad)
        origen = getattr(uso, "origen_inventario", "trabajador") or "trabajador"
        if origen in {"contrato", "cliente"} or (origen == "trabajador" and uso.trabajador_id):
            try:
                with transaction.atomic():
                    revertir_consumo(uso=uso, usuario=request.user)
                    if origen == "contrato":
                        movimiento = consumir_contrato(
                            contrato=mantenimiento.contrato, insumo=uso.insumo, trabajador=uso.trabajador,
                            cantidad_base=nueva_base, mantenimiento=mantenimiento, usuario=request.user,
                            observacion=f"Edición consumo #{uso.pk}",
                        )
                        costo_unitario, costo_total = movimiento.costo_unitario, movimiento.total_costo
                    elif origen == "cliente":
                        costo_unitario, costo_total = Decimal("0.0000"), Decimal("0.00")
                    else:
                        movimiento = consumir_trabajador(
                            insumo=uso.insumo, trabajador=uso.trabajador, cantidad_base=nueva_base,
                            mantenimiento=mantenimiento, usuario=request.user, observacion=f"Edición consumo #{uso.pk}",
                        )
                        costo_unitario, costo_total = movimiento.costo_unitario, movimiento.total_costo
                    uso.cantidad = nueva_base
                    uso.cantidad_ingresada = Decimal(str(nueva_cantidad_str).replace(",", "."))
                    uso.unidad_registro = unidad
                    uso.costo_unitario = costo_unitario
                    uso.costo_total = costo_total
                    uso.save(update_fields=["cantidad", "cantidad_ingresada", "unidad_registro", "costo_unitario", "costo_total"])
            except (ValueError, InventarioTrabajador.DoesNotExist, InventarioContrato.DoesNotExist) as exc:
                messages.error(request, str(exc) if str(exc) else "Stock insuficiente.")
                return redirect(f"/dashboard/usos/{uso.pk}/editar/")
        else:
            # Compatibilidad para registros históricos sin trabajador.
            diff = nueva_base - anterior
            if diff > 0 and Decimal(uso.insumo.stock) < diff:
                messages.error(request, f"Stock general insuficiente. Disponible: {uso.insumo.stock}")
                return redirect(f"/dashboard/usos/{uso.pk}/editar/")
            uso.insumo.stock = Decimal(uso.insumo.stock) - diff
            uso.insumo.save(update_fields=["stock"])
            uso.cantidad = nueva_base
            uso.cantidad_ingresada = Decimal(str(nueva_cantidad_str).replace(",", "."))
            uso.unidad_registro = unidad
            uso.costo_unitario = uso.insumo.costo or 0
            uso.costo_total = (nueva_base * Decimal(uso.insumo.costo or 0)).quantize(Decimal("0.01"))
            uso.save()

        actor = request.user.username
        _registrar_actividad(
            user=request.user,
            titulo="Insumo actualizado",
            descripcion=f"{actor} actualizó {uso.insumo.nombre} de {anterior} a {nueva_base} {uso.insumo.unidad_corta} en {mantenimiento.cliente}.",
            url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
        )
        messages.success(request, "Consumo actualizado correctamente.")
        return redirect(f"/dashboard/mantenimientos/{mantenimiento.pk}/")

    return render(
        request,
        "dashboard/usoinsumo_editar.html",
        {"uso": uso, "es_admin": es_admin(request.user)},
    )


@login_required
def asignar_trabajadores_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    mantenimiento = get_object_or_404(Mantenimiento, pk=pk)
    trabajadores = list(
        Trabajador.objects.select_related("user").all().order_by("user__username")
    )
    hoy = date.today()

    trabajadores_info = []
    for trabajador in trabajadores:
        qs_base = (
            Mantenimiento.objects.filter(trabajadores=trabajador)
            .select_related("cliente", "contrato")
            .prefetch_related("trabajadores")
        )

        qs_mismo_dia = qs_base.filter(fecha=mantenimiento.fecha).exclude(pk=mantenimiento.pk).order_by("fecha", "id")
        carga_hoy = qs_mismo_dia.count()
        atrasados = qs_base.filter(fecha__lt=hoy, estado="pendiente").exclude(pk=mantenimiento.pk).count()
        proximos = qs_base.filter(fecha__gt=hoy, estado="pendiente").exclude(pk=mantenimiento.pk).count()

        clientes_mismo_dia = [str(getattr(mh, "cliente", "") or "") for mh in qs_mismo_dia[:5]]

        carga_total = carga_hoy + atrasados + proximos

        if carga_hoy == 0 and carga_total <= 1:
            carga_label = "Más libre"
            carga_badge = "success"
            choque_label = "Sin choque"
            choque_badge = "success"
        elif carga_hoy == 1:
            carga_label = "Carga media"
            carga_badge = "warning"
            choque_label = "Ocupación media"
            choque_badge = "warning"
        elif carga_hoy >= 2:
            carga_label = "Carga alta"
            carga_badge = "danger"
            choque_label = "Posible choque"
            choque_badge = "danger"
        else:
            carga_label = "Carga media"
            carga_badge = "warning"
            choque_label = "Ocupación media"
            choque_badge = "warning"

        ya_asignado = mantenimiento.trabajadores.filter(pk=trabajador.pk).exists()

        trabajadores_info.append({
            "obj": trabajador,
            "ya_asignado": ya_asignado,
            "carga_hoy": carga_hoy,
            "atrasados": atrasados,
            "proximos": proximos,
            "carga_total": carga_total,
            "carga_label": carga_label,
            "carga_badge": carga_badge,
            "choque_label": choque_label,
            "choque_badge": choque_badge,
            "clientes_mismo_dia": clientes_mismo_dia,
            "es_recomendado": False,
        })

    trabajadores_info.sort(
        key=lambda x: (
            x["ya_asignado"] is False,
            x["carga_hoy"],
            x["atrasados"],
            x["carga_total"],
            getattr(getattr(x["obj"], "user", None), "username", ""),
        )
    )

    recomendacion = None
    candidatos = [item for item in trabajadores_info if not item["ya_asignado"]]
    if not candidatos:
        candidatos = trabajadores_info

    if candidatos:
        recomendado = min(
            candidatos,
            key=lambda x: (
                x["carga_hoy"],
                x["atrasados"],
                x["carga_total"],
                getattr(getattr(x["obj"], "user", None), "username", ""),
            ),
        )
        recomendado["es_recomendado"] = True

        razones = []
        if recomendado["carga_hoy"] == 0:
            razones.append("no tiene mantenimientos ese día")
        else:
            razones.append(f"solo tiene {recomendado['carga_hoy']} ese día")

        if recomendado["atrasados"] == 0:
            razones.append("no tiene atrasados")
        else:
            razones.append(f"tiene {recomendado['atrasados']} atrasados")

        razones.append(f"carga total visible: {recomendado['carga_total']}")

        recomendacion = {
            "trabajador": recomendado["obj"],
            "motivo": " · ".join(razones),
        }

    if request.method == "POST":
        ids = request.POST.getlist("trabajadores")
        mantenimiento.trabajadores.set(ids)

        asignados = list(mantenimiento.trabajadores.select_related("user").all())
        nombres_asignados = []

        for trabajador in asignados:
            if getattr(trabajador, "user", None):
                nombres_asignados.append(trabajador.user.username)
                _crear_notificacion(
                    user=trabajador.user,
                    titulo="🛠 Nuevo mantenimiento asignado",
                    mensaje=f"Se te asignó el mantenimiento de {mantenimiento.cliente} para {mantenimiento.fecha}.",
                    url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
                    enviar_push=True,
                )

        actor = request.user.username
        detalle = ", ".join(nombres_asignados) if nombres_asignados else "sin trabajadores"
        _registrar_actividad(
            user=request.user,
            titulo="Trabajadores asignados",
            descripcion=f"{actor} actualizó la asignación del mantenimiento de {mantenimiento.cliente}: {detalle}.",
            url=f"/dashboard/mantenimientos/{mantenimiento.pk}/",
        )

        messages.success(request, "Trabajadores asignados correctamente.")
        return redirect("/dashboard/operativo/")

    return render(
        request,
        "dashboard/asignar_trabajadores.html",
        {
            "m": mantenimiento,
            "trabajadores": trabajadores,
            "trabajadores_info": trabajadores_info,
            "recomendacion": recomendacion,
            "es_admin": True,
        },
    )



# -------------------
# Facturación automática - helpers
# -------------------
def _contrato_activo_para_facturacion(contrato):
    if contrato is None:
        return False

    if hasattr(contrato, "activo"):
        return bool(contrato.activo)

    if hasattr(contrato, "estado"):
        estado = str(getattr(contrato, "estado", "") or "").strip().lower()
        if estado in ["activo", "vigente"]:
            return True
        if estado in ["inactivo", "cancelado", "finalizado"]:
            return False

    return True


def _obtener_cliente_de_contrato(contrato):
    return getattr(contrato, "cliente", None)


def _obtener_monto_contrato(contrato):
    posibles_campos = [
        "monto_mensual",
        "precio_mensual",
        "valor_mensual",
        "mensualidad",
        "monto",
        "precio",
        "valor",
        "costo",
    ]

    for campo in posibles_campos:
        if hasattr(contrato, campo):
            valor = getattr(contrato, campo, None)
            if valor is not None:
                try:
                    return Decimal(valor)
                except Exception:
                    pass

    return Decimal("0.00")


def _descripcion_factura_contrato(contrato, anio, mes):
    base = f"Servicio de mantenimiento de piscina {mes:02d}/{anio}"

    if hasattr(contrato, "nombre") and contrato.nombre:
        return f"{base} - {contrato.nombre}"

    if hasattr(contrato, "tipo") and contrato.tipo:
        return f"{base} - {contrato.tipo}"

    return base


def _dias_vencimiento_factura():
    return 5


def _crear_factura_para_contrato(contrato, anio, mes):
    """Bloqueado: la creación directa antigua ignoraba el calendario contractual.

    Se conserva el nombre solo para detectar llamadas heredadas. Toda creación de
    Cartera debe pasar por ``finanzas.cuentas_por_cobrar``.
    """
    raise RuntimeError(
        "Generador financiero obsoleto bloqueado. Usa finanzas.cuentas_por_cobrar."
    )


def generar_facturas_automaticas(anio=None, mes=None):
    """Compatibilidad con la antigua capa financiera del dashboard.

    La única fuente autorizada para crear Cartera es ahora
    ``finanzas.cuentas_por_cobrar``. La implementación histórica creaba cuentas
    el día 1 y vencimiento +5 días, ignorando por completo el corte real del
    contrato; mantener esa lógica disponible es un riesgo financiero.
    """
    hoy = timezone.localdate()
    anio = anio or hoy.year
    mes = mes or hoy.month
    from finanzas.cuentas_por_cobrar import generar_facturas_periodo

    resultado = generar_facturas_periodo(anio, mes)
    return {
        "creadas": int(resultado.get("creadas", 0) or 0),
        "existentes": int(resultado.get("existentes", 0) or 0),
        "errores": resultado.get("errores", []),
        "anio": anio,
        "mes": mes,
    }


def actualizar_facturas_vencidas():
    hoy = timezone.localdate()
    facturas = Factura.objects.filter(
        estado=Factura.ESTADO_PENDIENTE,
        fecha_vencimiento__lt=hoy,
    )

    total = 0
    for factura in facturas:
        factura.estado = Factura.ESTADO_VENCIDA
        factura.save(update_fields=["estado", "actualizada_en"])
        total += 1

    return total


# -------------------
# Facturación automática - vistas
# -------------------
@login_required
@require_GET
def factura_list_view(request):
    """Compatibilidad: usa la lista financiera canónica."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    from finanzas.views import facturas_lista
    return facturas_lista(request)


@login_required
@require_GET
def factura_detalle_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    actualizar_facturas_vencidas()

    factura = get_object_or_404(
        Factura.objects.select_related("cliente", "contrato", "ingreso_generado").prefetch_related("items"),
        pk=pk
    )

    return render(
        request,
        "dashboard/factura_detalle.html",
        {
            "factura": factura,
            "items": factura.items.all(),
            "es_admin": True,
        },
    )


@login_required
@require_http_methods(["POST"])
@transaction.atomic
def factura_generar_mes_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    hoy = timezone.localdate()

    try:
        anio = int(request.POST.get("anio") or hoy.year)
        mes = int(request.POST.get("mes") or hoy.month)
    except Exception:
        anio = hoy.year
        mes = hoy.month

    resultado = generar_facturas_automaticas(anio=anio, mes=mes)

    _registrar_actividad(
        user=request.user,
        titulo="Facturas generadas",
        descripcion=(
            f"{request.user.username} generó facturas del período {mes:02d}/{anio}: "
            f"{resultado['creadas']} creadas, {resultado['existentes']} existentes."
        ),
        url=f"/dashboard/finanzas/facturas/?periodo={anio}-{mes:02d}",
    )

    if resultado["creadas"]:
        messages.success(
            request,
            f"Facturación generada: {resultado['creadas']} factura(s) creadas para {mes:02d}/{anio}."
        )
    else:
        messages.info(
            request,
            f"No se crearon facturas nuevas para {mes:02d}/{anio}. Ya existían."
        )

    if resultado["errores"]:
        messages.warning(
            request,
            f"Se encontraron {len(resultado['errores'])} contrato(s) con observaciones."
        )

    return redirect(f"/dashboard/finanzas/facturas/?periodo={anio}-{mes:02d}")


@login_required
@require_http_methods(["POST"])
@transaction.atomic
def factura_marcar_pagada_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    factura = get_object_or_404(Factura, pk=pk)

    if factura.estado == Factura.ESTADO_ANULADA:
        messages.warning(request, "No puedes marcar como pagada una factura anulada.")
        return redirect(f"/dashboard/finanzas/facturas/{factura.pk}/")

    fecha_pago_txt = (request.POST.get("fecha_pago", "") or "").strip()
    fecha_pago = timezone.localdate()

    if fecha_pago_txt:
        try:
            fecha_pago = date.fromisoformat(fecha_pago_txt)
        except Exception:
            pass

    factura.marcar_como_pagada(fecha_pago=fecha_pago)

    _registrar_actividad(
        user=request.user,
        titulo="Factura pagada",
        descripcion=f"{request.user.username} marcó como pagada la factura {factura.numero}.",
        url=f"/dashboard/finanzas/facturas/{factura.pk}/",
    )

    messages.success(request, f"Factura {factura.numero} marcada como pagada.")
    return redirect(f"/dashboard/finanzas/facturas/{factura.pk}/")


@login_required
@require_http_methods(["POST"])
@transaction.atomic
def factura_anular_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    factura = get_object_or_404(Factura, pk=pk)

    if factura.estado == Factura.ESTADO_PAGADA:
        messages.warning(request, "No se puede anular una factura que ya fue pagada.")
        return redirect(f"/dashboard/finanzas/facturas/{factura.pk}/")

    factura.estado = Factura.ESTADO_ANULADA
    factura.save(update_fields=["estado", "actualizada_en"])

    _registrar_actividad(
        user=request.user,
        titulo="Factura anulada",
        descripcion=f"{request.user.username} anuló la factura {factura.numero}.",
        url=f"/dashboard/finanzas/facturas/{factura.pk}/",
    )

    messages.success(request, f"Factura {factura.numero} anulada correctamente.")
    return redirect(f"/dashboard/finanzas/facturas/{factura.pk}/")

@login_required
def flujo_mensual_view(request):
    """Compatibilidad: delega al panel financiero canónico."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    from finanzas.views import panel_financiero
    return panel_financiero(request)

@login_required
def egreso_manual_crear_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    if request.method != "POST":
        return redirect("/dashboard/finanzas/flujo/")

    concepto = (request.POST.get("concepto", "") or "").strip()
    categoria = (request.POST.get("categoria", "") or "").strip()
    total_str = (request.POST.get("total", "") or "").strip()
    fecha_str = (request.POST.get("fecha", "") or "").strip()
    next_url = (request.POST.get("next", "") or "").strip()

    if not concepto:
        messages.error(request, "Debes escribir un concepto para el egreso.")
        return redirect(next_url or "/dashboard/finanzas/flujo/")

    try:
        total = float(total_str)
        if total <= 0:
            raise ValueError
    except Exception:
        messages.error(request, "Total inválido para el egreso.")
        return redirect(next_url or "/dashboard/finanzas/flujo/")

    fecha = parse_date(fecha_str)
    if not fecha:
        messages.error(request, "Fecha inválida para el egreso.")
        return redirect(next_url or "/dashboard/finanzas/flujo/")

    _crear_egreso_manual(
        concepto=concepto,
        categoria=categoria,
        total=total,
        fecha=fecha,
    )

    _registrar_actividad(
        user=request.user,
        titulo="Egreso manual creado",
        descripcion=f"{request.user.username} registró el egreso manual '{concepto}' por ${total}.",
        url=f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}",
    )

    messages.success(request, "Egreso manual registrado correctamente.")
    return redirect(next_url or f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}")


@login_required
def egreso_manual_eliminar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    egreso = get_object_or_404(Egreso, pk=pk)

    if not _egreso_es_manual(egreso):
        messages.error(request, "Solo se pueden eliminar egresos manuales desde esta pantalla.")
        return redirect("/dashboard/finanzas/flujo/")

    if request.method != "POST":
        return redirect(f"/dashboard/finanzas/flujo/?anio={egreso.fecha.year}&mes={egreso.fecha.month}")

    concepto = getattr(egreso, "concepto", "") or "Egreso manual"
    total = egreso.total
    fecha = egreso.fecha

    _registrar_actividad(
        user=request.user,
        titulo="Egreso manual eliminado",
        descripcion=f"{request.user.username} eliminó el egreso manual '{concepto}' por ${total}.",
        url=f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}",
    )

    egreso.delete()
    messages.success(request, "Egreso manual eliminado.")
    return redirect(f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}")


@login_required
def ingreso_manual_crear_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    if request.method != "POST":
        return redirect("/dashboard/finanzas/flujo/")

    concepto = (request.POST.get("concepto", "") or "").strip()
    total_str = (request.POST.get("total", "") or "").strip()
    fecha_str = (request.POST.get("fecha", "") or "").strip()
    next_url = (request.POST.get("next", "") or "").strip()

    if not concepto:
        messages.error(request, "Debes escribir un concepto para el ingreso.")
        return redirect(next_url or "/dashboard/finanzas/flujo/")

    try:
        total = float(total_str)
        if total <= 0:
            raise ValueError
    except Exception:
        messages.error(request, "Total inválido para el ingreso.")
        return redirect(next_url or "/dashboard/finanzas/flujo/")

    fecha = parse_date(fecha_str)
    if not fecha:
        messages.error(request, "Fecha inválida para el ingreso.")
        return redirect(next_url or "/dashboard/finanzas/flujo/")

    Ingreso.objects.create(
        concepto=concepto,
        total=total,
        fecha=fecha,
    )

    _registrar_actividad(
        user=request.user,
        titulo="Ingreso manual creado",
        descripcion=f"{request.user.username} registró el ingreso manual '{concepto}' por ${total}.",
        url=f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}",
    )

    messages.success(request, "Ingreso manual registrado correctamente.")
    return redirect(next_url or f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}")


@login_required
def ingreso_manual_eliminar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    ingreso = get_object_or_404(Ingreso, pk=pk)

    if not _ingreso_es_manual(ingreso):
        messages.error(request, "Solo se pueden eliminar ingresos manuales desde esta pantalla.")
        return redirect("/dashboard/finanzas/flujo/")

    if request.method != "POST":
        return redirect(f"/dashboard/finanzas/flujo/?anio={ingreso.fecha.year}&mes={ingreso.fecha.month}")

    concepto = getattr(ingreso, "concepto", "") or "Ingreso manual"
    total = ingreso.total
    fecha = ingreso.fecha

    _registrar_actividad(
        user=request.user,
        titulo="Ingreso manual eliminado",
        descripcion=f"{request.user.username} eliminó el ingreso manual '{concepto}' por ${total}.",
        url=f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}",
    )

    ingreso.delete()
    messages.success(request, "Ingreso manual eliminado.")
    return redirect(f"/dashboard/finanzas/flujo/?anio={fecha.year}&mes={fecha.month}")


@login_required
def ingreso_list_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    ingresos = Ingreso.objects.all().order_by("-fecha", "-id")[:200]
    total = sum(float(i.total) for i in ingresos) if ingresos else 0

    return render(
        request,
        "dashboard/ingresos_list.html",
        {"ingresos": ingresos, "total": total, "es_admin": True},
    )


@login_required
def ingreso_crear_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    if request.method == "POST":
        concepto = request.POST.get("concepto", "").strip()
        total_str = request.POST.get("total", "").strip()
        fecha_str = request.POST.get("fecha", "").strip()

        if not concepto:
            messages.error(request, "Debes escribir un concepto.")
            return redirect("/dashboard/finanzas/ingresos/nuevo/")

        try:
            total = float(total_str)
            if total <= 0:
                raise ValueError
        except Exception:
            messages.error(request, "Total inválido.")
            return redirect("/dashboard/finanzas/ingresos/nuevo/")

        fecha = parse_date(fecha_str)
        if not fecha:
            messages.error(request, "Fecha inválida.")
            return redirect("/dashboard/finanzas/ingresos/nuevo/")

        ingreso = Ingreso.objects.create(concepto=concepto, total=total, fecha=fecha)
        _registrar_actividad(
            user=request.user,
            titulo="Ingreso creado",
            descripcion=f"{request.user.username} creó el ingreso '{concepto}' por ${total}.",
            url=f"/dashboard/finanzas/ingresos/{ingreso.pk}/editar/",
        )

        messages.success(request, "Ingreso creado correctamente.")
        return redirect("/dashboard/finanzas/ingresos/")

    return render(request, "dashboard/ingreso_form.html", {"modo": "crear", "es_admin": True})


@login_required
def ingreso_editar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    ingreso = get_object_or_404(Ingreso, pk=pk)

    if request.method == "POST":
        concepto = request.POST.get("concepto", "").strip()
        total_str = request.POST.get("total", "").strip()
        fecha_str = request.POST.get("fecha", "").strip()

        if not concepto:
            messages.error(request, "Debes escribir un concepto.")
            return redirect(f"/dashboard/finanzas/ingresos/{pk}/editar/")

        try:
            total = float(total_str)
            if total <= 0:
                raise ValueError
        except Exception:
            messages.error(request, "Total inválido.")
            return redirect(f"/dashboard/finanzas/ingresos/{pk}/editar/")

        fecha = parse_date(fecha_str)
        if not fecha:
            messages.error(request, "Fecha inválido.")
            return redirect(f"/dashboard/finanzas/ingresos/{pk}/editar/")

        ingreso.concepto = concepto
        ingreso.total = total
        ingreso.fecha = fecha
        ingreso.save()

        _registrar_actividad(
            user=request.user,
            titulo="Ingreso actualizado",
            descripcion=f"{request.user.username} actualizó el ingreso '{concepto}' a ${total}.",
            url=f"/dashboard/finanzas/ingresos/{pk}/editar/",
        )

        messages.success(request, "Ingreso actualizado.")
        return redirect("/dashboard/finanzas/ingresos/")

    return render(
        request,
        "dashboard/ingreso_form.html",
        {"modo": "editar", "ingreso": ingreso, "es_admin": True},
    )


@login_required
def ingreso_eliminar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    ingreso = get_object_or_404(Ingreso, pk=pk)

    if request.method == "POST":
        concepto = ingreso.concepto
        total = ingreso.total
        _registrar_actividad(
            user=request.user,
            titulo="Ingreso eliminado",
            descripcion=f"{request.user.username} eliminó el ingreso '{concepto}' por ${total}.",
            url="/dashboard/finanzas/ingresos/",
        )

        ingreso.delete()
        messages.success(request, "Ingreso eliminado.")
        return redirect("/dashboard/finanzas/ingresos/")

    return render(
        request,
        "dashboard/ingreso_eliminar.html",
        {"ingreso": ingreso, "es_admin": True},
    )


# -------------------
# Finanzas - Movimientos recurrentes
# -------------------
@login_required
def movimientos_recurrentes_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    notificar_movimientos_recurrentes_proximos()
    # Solo procesa los gastos creados expresamente en esta nueva sección.
    # Los recurrentes históricos quedan aislados y jamás generan movimientos.
    procesar_movimientos_recurrentes()

    if request.method == "POST":
        tipo = "egreso"
        concepto = (request.POST.get("concepto", "") or "").strip()
        monto_str = (request.POST.get("monto", "") or "").strip()
        frecuencia = (request.POST.get("frecuencia", "") or "").strip()
        proxima_fecha_str = (request.POST.get("proxima_fecha", "") or "").strip()
        activo = request.POST.get("activo") == "on"

        if frecuencia not in ["mensual", "semanal"]:
            messages.error(request, "Frecuencia inválida.")
            return redirect("/dashboard/finanzas/recurrentes/")

        if not concepto:
            messages.error(request, "Debes escribir un concepto.")
            return redirect("/dashboard/finanzas/recurrentes/")

        try:
            monto = float(monto_str)
            if monto <= 0:
                raise ValueError
        except Exception:
            messages.error(request, "Monto inválido.")
            return redirect("/dashboard/finanzas/recurrentes/")

        proxima_fecha = parse_date(proxima_fecha_str)
        if not proxima_fecha:
            messages.error(request, "Fecha inválida.")
            return redirect("/dashboard/finanzas/recurrentes/")

        MovimientoRecurrente.objects.create(
            tipo=tipo,
            concepto=concepto,
            monto=monto,
            frecuencia=frecuencia,
            proxima_fecha=proxima_fecha,
            dia_mes=proxima_fecha.day if frecuencia == "mensual" else None,
            activo=activo,
            es_gasto_manual_recurrente=True,
        )

        _registrar_actividad(
            user=request.user,
            titulo="Gasto recurrente creado",
            descripcion=f"{request.user.username} creó el movimiento recurrente '{concepto}' por ${monto}.",
            url="/dashboard/finanzas/recurrentes/",
        )

        messages.success(request, "Gasto recurrente creado correctamente.")
        return redirect("/dashboard/finanzas/recurrentes/")

    movimientos = MovimientoRecurrente.objects.filter(tipo="egreso", es_gasto_manual_recurrente=True).order_by("activo", "proxima_fecha", "-id")
    total_activos = movimientos.filter(activo=True).count()
    total_inactivos = movimientos.filter(activo=False).count()
    total_egresos = movimientos.filter(tipo="egreso", activo=True).count()
    pendientes = movimientos.filter(activo=True, proxima_fecha__lte=date.today()).count()

    return render(
        request,
        "dashboard/movimientos_recurrentes.html",
        {
            "movimientos": movimientos,
            "total_activos": total_activos,
            "total_inactivos": total_inactivos,
            "total_egresos": total_egresos,
            "pendientes": pendientes,
            "hoy": date.today(),
            "es_admin": True,
        },
    )


@login_required
@require_http_methods(["POST"])
def movimientos_recurrentes_procesar_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    resultado = procesar_movimientos_recurrentes()

    _registrar_actividad(
        user=request.user,
        titulo="Recurrentes procesados",
        descripcion=(
            f"{request.user.username} ejecutó los movimientos recurrentes: "
            f"{resultado['egresos_generados']} obligaciones de gasto generadas."
        ),
        url="/dashboard/finanzas/recurrentes/",
    )

    if resultado["total_generados"] > 0:
        messages.success(
            request,
            f"Proceso completado: {resultado['egresos_generados']} obligaciones de gasto generadas."
        )
    else:
        messages.info(request, "No había movimientos recurrentes pendientes por procesar.")

    return redirect("/dashboard/finanzas/recurrentes/")


@login_required
def movimiento_recurrente_editar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    movimiento = get_object_or_404(MovimientoRecurrente, pk=pk, tipo="egreso", es_gasto_manual_recurrente=True)

    if request.method == "POST":
        tipo = "egreso"
        concepto = (request.POST.get("concepto", "") or "").strip()
        monto_str = (request.POST.get("monto", "") or "").strip()
        frecuencia = (request.POST.get("frecuencia", "") or "").strip()
        proxima_fecha_str = (request.POST.get("proxima_fecha", "") or "").strip()
        activo = request.POST.get("activo") == "on"

        if frecuencia not in ["mensual", "semanal"]:
            messages.error(request, "Frecuencia inválida.")
            return redirect(f"/dashboard/finanzas/recurrentes/{pk}/editar/")

        if not concepto:
            messages.error(request, "Debes escribir un concepto.")
            return redirect(f"/dashboard/finanzas/recurrentes/{pk}/editar/")

        try:
            monto = float(monto_str)
            if monto <= 0:
                raise ValueError
        except Exception:
            messages.error(request, "Monto inválido.")
            return redirect(f"/dashboard/finanzas/recurrentes/{pk}/editar/")

        proxima_fecha = parse_date(proxima_fecha_str)
        if not proxima_fecha:
            messages.error(request, "Fecha inválida.")
            return redirect(f"/dashboard/finanzas/recurrentes/{pk}/editar/")

        movimiento.tipo = tipo
        movimiento.concepto = concepto
        movimiento.monto = monto
        movimiento.frecuencia = frecuencia
        movimiento.proxima_fecha = proxima_fecha
        movimiento.dia_mes = proxima_fecha.day if frecuencia == "mensual" else None
        movimiento.activo = activo
        movimiento.save()

        _registrar_actividad(
            user=request.user,
            titulo="Movimiento recurrente actualizado",
            descripcion=f"{request.user.username} actualizó el movimiento recurrente '{concepto}'.",
            url="/dashboard/finanzas/recurrentes/",
        )

        messages.success(request, "Movimiento recurrente actualizado correctamente.")
        return redirect("/dashboard/finanzas/recurrentes/")

    return render(
        request,
        "dashboard/movimiento_recurrente_form.html",
        {
            "movimiento": movimiento,
            "modo": "editar",
            "es_admin": True,
        },
    )


@login_required
@require_http_methods(["POST"])
def movimiento_recurrente_toggle_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    movimiento = get_object_or_404(MovimientoRecurrente, pk=pk, tipo="egreso", es_gasto_manual_recurrente=True)

    movimiento.activo = not movimiento.activo
    movimiento.save(update_fields=["activo"])

    estado = "activado" if movimiento.activo else "desactivado"

    _registrar_actividad(
        user=request.user,
        titulo="Movimiento recurrente actualizado",
        descripcion=f"{request.user.username} {estado} el movimiento recurrente '{movimiento.concepto}'.",
        url="/dashboard/finanzas/recurrentes/",
    )

    messages.success(request, f"Movimiento recurrente {estado} correctamente.")
    return redirect("/dashboard/finanzas/recurrentes/")


@login_required
def movimiento_recurrente_eliminar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    movimiento = get_object_or_404(MovimientoRecurrente, pk=pk, tipo="egreso", es_gasto_manual_recurrente=True)

    if request.method == "POST":
        concepto = movimiento.concepto

        _registrar_actividad(
            user=request.user,
            titulo="Movimiento recurrente eliminado",
            descripcion=f"{request.user.username} eliminó el movimiento recurrente '{concepto}'.",
            url="/dashboard/finanzas/recurrentes/",
        )

        movimiento.delete()
        messages.success(request, "Movimiento recurrente eliminado correctamente.")
        return redirect("/dashboard/finanzas/recurrentes/")

    return render(
        request,
        "dashboard/movimiento_recurrente_form.html",
        {
            "movimiento": movimiento,
            "modo": "eliminar",
            "es_admin": True,
        },
    )


def offline_view(request):
    return render(request, "dashboard/offline.html")


@require_GET
@login_required
def unread_count_view(request):
    if es_trabajador(request.user):
        _actualizar_seguimientos_asistente(request.user)
    # El sondeo de campana no debe ejecutar la sincronización financiera.
    # Se conserva en Inicio, bandeja de notificaciones y proceso diario.
    if Notificacion is None:
        return JsonResponse({"count": 0})

    count = Notificacion.objects.filter(
        user_id=request.user.id,
        leida=False
    ).count()

    return JsonResponse({"count": count})

#======================
# INVENTARIO INTELIGENTE
#======================

from inventario.models import (
    Insumo, VentaInsumo, EntradaStock, MovimientoInventario,
    InventarioTrabajador, InventarioContrato, CompraInsumo, PresentacionInsumo, SolicitudReposicion,
)
from inventario.services import (
    convertir_a_base, entregar_a_trabajador, devolver_de_trabajador,
    consumir_trabajador, consumir_contrato, reponer_contrato, ajustar_inventario_contrato, revertir_consumo, decimal_positivo, materializar_consumos_contratos,
)


def _inventario_valorizado():
    """
    Valor total de inventario propiedad de JVAQUA:
    bodega + asignado a trabajadores + almacenado en contratos.
    """
    bodega = sum(
        (Decimal(i.stock or 0) * Decimal(i.costo or 0) for i in Insumo.objects.filter(activo=True)),
        Decimal("0.00"),
    )
    trabajadores = sum(
        (
            Decimal(inv.stock or 0) * Decimal(inv.insumo.costo or 0)
            for inv in InventarioTrabajador.objects.filter(stock__gt=0).select_related("insumo")
        ),
        Decimal("0.00"),
    )
    contratos = sum(
        (
            Decimal(inv.stock_estimado or 0) * Decimal(inv.insumo.costo or 0)
            for inv in InventarioContrato.objects.filter(
                contrato__activo=True,
                contrato__quimicos_proveedor="jvaqua",
                contrato__quimicos_almacenamiento="contrato",
            ).select_related("insumo")
        ),
        Decimal("0.00"),
    )
    return {
        "total": bodega + trabajadores + contratos,
        "bodega": bodega,
        "trabajadores": trabajadores,
        "contratos": contratos,
    }


def _cantidad_texto(insumo, cantidad):
    cantidad = Decimal(cantidad or 0)
    unidad = "kg" if insumo.unidad_base == "kg" else "L"
    return f"{cantidad:.3f} {unidad}"



def _resumen_inventario_contratos_en_sitio():
    """
    Devuelve todos los contratos activos configurados para inventario en sitio,
    incluso cuando aún no tengan filas InventarioContrato creadas.
    """
    contratos_en_sitio = list(
        Contrato.objects.filter(
            activo=True,
            quimicos_proveedor="jvaqua",
            quimicos_almacenamiento="contrato",
        )
        .select_related("cliente", "responsable_reposicion__user", "tecnico_designado__user")
        .order_by("cliente__nombre", "id")
    )
    ids_contratos = [c.pk for c in contratos_en_sitio]

    inventarios = list(
        InventarioContrato.objects.filter(contrato_id__in=ids_contratos)
        .select_related("contrato__cliente", "contrato__responsable_reposicion__user", "insumo")
        .order_by("contrato__cliente__nombre", "insumo__nombre")
    )

    por_contrato = {
        contrato.pk: {
            "contrato": contrato,
            "stocks": [],
            "criticos": 0,
            "valor": Decimal("0.00"),
            "configurado": False,
        }
        for contrato in contratos_en_sitio
    }
    for fila in inventarios:
        item = por_contrato.get(fila.contrato_id)
        if item is None:
            continue
        item["stocks"].append(fila)
        item["configurado"] = True
        if fila.estado_stock in {"critico", "agotado"}:
            item["criticos"] += 1
        item["valor"] += Decimal(fila.stock_estimado or 0) * Decimal(fila.insumo.costo or 0)

    return list(por_contrato.values())


@login_required
def inventario_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    # Mantiene sincronizado el inventario en sitio y registra su costo automático.
    materializar_consumos_contratos(hoy=timezone.localdate(), usuario=request.user)

    insumos = list(Insumo.objects.filter(activo=True).prefetch_related("presentaciones").order_by("nombre"))
    trabajadores = list(Trabajador.objects.filter(activo=True).select_related("user").order_by("user__username"))
    inventarios_trabajadores = list(
        InventarioTrabajador.objects.filter(stock__gt=0)
        .select_related("trabajador__user", "insumo")
        .order_by("trabajador__user__username", "insumo__nombre")
    )

    total_insumos = len(insumos)
    bajo_stock = sum(1 for i in insumos if i.bajo_stock)
    sin_stock = sum(1 for i in insumos if i.sin_stock)
    stock_total_kg = sum((Decimal(i.stock) for i in insumos if i.unidad_base == "kg"), Decimal("0.000"))

    hoy = timezone.localdate()
    primer_dia_mes = hoy.replace(day=1)
    ventas_mes = VentaInsumo.objects.filter(fecha__gte=primer_dia_mes)
    total_ventas_mes = ventas_mes.aggregate(total=Sum("total")).get("total") or Decimal("0")
    ganancia_mes = ventas_mes.aggregate(total=Sum("ganancia")).get("total") or Decimal("0")
    total_compras_mes = CompraInsumo.objects.filter(fecha__gte=primer_dia_mes).aggregate(total=Sum("total")).get("total") or Decimal("0")
    consumo_mes = _totales_consumo_netos(MovimientoInventario.objects.filter(fecha__gte=primer_dia_mes))
    costo_consumo_mes = consumo_mes["costo"]
    cantidad_consumo_mes = consumo_mes["c"]
    solicitudes_pendientes = SolicitudReposicion.objects.filter(estado="pendiente").select_related("trabajador__user", "insumo").order_by("-creada_en")
    # Incluye también contratos en sitio que todavía no tienen productos configurados.
    resumen_contratos_inventario = _resumen_inventario_contratos_en_sitio()

    movimientos_recientes = list(
        MovimientoInventario.objects.select_related("insumo", "trabajador__user", "mantenimiento__cliente")
        .all().order_by("-creado_en", "-id")[:12]
    )

    resumen_trabajadores = []
    por_trabajador = defaultdict(list)
    for inv in inventarios_trabajadores:
        por_trabajador[inv.trabajador].append(inv)
    valor_asignado = Decimal("0.00")
    productos_asignados = 0
    for trabajador, stocks in por_trabajador.items():
        valorizado = sum((Decimal(x.stock) * Decimal(x.insumo.costo or 0) for x in stocks), Decimal("0.00"))
        valor_asignado += valorizado
        productos_asignados += len(stocks)
        resumen_trabajadores.append({"trabajador": trabajador, "stocks": stocks, "valor": valorizado})

    valorizado_inventario = _inventario_valorizado()

    return render(request, "dashboard/inventario.html", {
        "insumos": insumos,
        "trabajadores": trabajadores,
        "inventarios_trabajadores": inventarios_trabajadores,
        "resumen_trabajadores": resumen_trabajadores,
        "total_insumos": total_insumos,
        "bajo_stock": bajo_stock,
        "sin_stock": sin_stock,
        "stock_total_kg": stock_total_kg,
        "valor_inventario": valorizado_inventario["total"],
        "valor_inventario_bodega": valorizado_inventario["bodega"],
        "valor_inventario_trabajadores": valorizado_inventario["trabajadores"],
        "valor_inventario_contratos": valorizado_inventario["contratos"],
        "valor_asignado": valor_asignado,
        "productos_asignados": productos_asignados,
        "resumen_contratos_inventario": resumen_contratos_inventario,
        "contratos_inventario_count": len(resumen_contratos_inventario),
        "contratos_inventario_critico": sum(1 for x in resumen_contratos_inventario if x["criticos"]),
        "total_ventas_mes": total_ventas_mes,
        "ganancia_mes": ganancia_mes,
        "total_compras_mes": total_compras_mes,
        "costo_consumo_mes": costo_consumo_mes,
        "cantidad_consumo_mes": cantidad_consumo_mes,
        "solicitudes_pendientes": solicitudes_pendientes[:8],
        "solicitudes_pendientes_count": solicitudes_pendientes.count(),
        "movimientos_recientes": movimientos_recientes,
        "es_admin": True,
    })


@login_required
def compra_inventario_view(request):
    """Registra una o varias líneas en una transacción única, conservando los modelos históricos."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    if request.method != "POST":
        return redirect("inventario")

    ids = request.POST.getlist("insumo_id[]") or [request.POST.get("insumo_id")]
    cantidades = request.POST.getlist("cantidad[]") or [request.POST.get("cantidad")]
    unidades = request.POST.getlist("unidad[]") or [request.POST.get("unidad", "base")]
    costos = request.POST.getlist("costo_unitario[]") or [request.POST.get("costo_unitario")]
    if not (1 <= len(ids) <= 50 and len(ids) == len(cantidades) == len(unidades) == len(costos)):
        messages.error(request, "La compra debe tener entre 1 y 50 productos completos.")
        return redirect("inventario")

    try:
        lineas = []
        for insumo_id, cantidad, unidad, costo in zip(ids, cantidades, unidades, costos):
            insumo = Insumo.objects.get(pk=insumo_id, activo=True)
            cantidad_base = convertir_a_base(insumo, cantidad, unidad or "base")
            costo_unitario = decimal_positivo(costo, "Costo unitario")
            lineas.append((insumo, cantidad_base, costo_unitario))
    except (ValueError, Insumo.DoesNotExist, TypeError) as exc:
        messages.error(request, f"Compra no registrada: {exc}")
        return redirect("inventario")

    proveedor = (request.POST.get("proveedor") or "").strip()
    lote = (request.POST.get("lote") or "").strip()
    fecha_fabricacion = parse_date((request.POST.get("fecha_fabricacion") or "").strip()) or None
    fecha_vencimiento = parse_date((request.POST.get("fecha_vencimiento") or "").strip()) or None
    observacion = (request.POST.get("observacion") or "").strip()
    total_documento = Decimal("0.00")
    with transaction.atomic():
        for insumo_original, cantidad_base, costo_unitario in lineas:
            insumo = Insumo.objects.select_for_update().get(pk=insumo_original.pk)
            stock_anterior = Decimal(insumo.stock)
            stock_nuevo = stock_anterior + cantidad_base
            nuevo_costo = ((stock_anterior * Decimal(insumo.costo or 0) + cantidad_base * costo_unitario) / stock_nuevo)
            total = (cantidad_base * costo_unitario).quantize(Decimal("0.01"))
            insumo.stock = stock_nuevo
            insumo.costo = nuevo_costo.quantize(Decimal("0.0001"))
            insumo.save(update_fields=["stock", "costo"])
            egreso = Egreso.objects.create(
                concepto=f"Compra inventario: {insumo.nombre}",
                categoria="quimicos" if insumo.categoria == "quimicos" else "materiales",
                cantidad=1, costo_unitario=total, total=total,
                fecha=timezone.localdate(), proveedor=proveedor,
            )
            compra = CompraInsumo.objects.create(
                insumo=insumo, cantidad=cantidad_base, costo_unitario=costo_unitario,
                total=total, proveedor=proveedor, lote=lote,
                fecha_fabricacion=fecha_fabricacion, fecha_vencimiento=fecha_vencimiento,
                observacion=observacion, egreso=egreso,
            )
            MovimientoInventario.objects.create(
                insumo=insumo, tipo="compra", cantidad=cantidad_base,
                stock_anterior=stock_anterior, stock_resultante=stock_nuevo,
                costo_unitario=costo_unitario, total_costo=total,
                usuario=request.user,
                observacion=observacion or f"Compra #{compra.pk} · {proveedor or 'sin proveedor'}",
            )
            total_documento += total

    _registrar_actividad(request.user, "Compra de inventario", f"Compra de {len(lineas)} producto(s) por ${total_documento}.", "/dashboard/inventario/")
    messages.success(request, f"Compra registrada: {len(lineas)} producto(s), total ${total_documento}.")
    return redirect("inventario")


@login_required
def agregar_stock_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    if request.method != "POST":
        return redirect("inventario")
    insumo = get_object_or_404(Insumo, pk=request.POST.get("insumo_id"))
    try:
        cantidad_base = convertir_a_base(insumo, request.POST.get("cantidad"), request.POST.get("unidad", "base"))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("inventario")
    observacion = (request.POST.get("observacion") or "").strip()
    with transaction.atomic():
        insumo = Insumo.objects.select_for_update().get(pk=insumo.pk)
        anterior = Decimal(insumo.stock)
        insumo.stock = anterior + cantidad_base
        insumo.save(update_fields=["stock"])
        EntradaStock.objects.create(insumo=insumo, cantidad=cantidad_base, observacion=observacion)
        MovimientoInventario.objects.create(
            insumo=insumo, tipo="entrada", cantidad=cantidad_base, stock_anterior=anterior,
            stock_resultante=insumo.stock, costo_unitario=insumo.costo or 0,
            total_costo=(cantidad_base * Decimal(insumo.costo or 0)).quantize(Decimal("0.01")),
            usuario=request.user, observacion=observacion or "Ajuste de entrada manual",
        )
    messages.success(request, "Stock agregado correctamente.")
    return redirect("inventario")


@login_required
def vender_insumo_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    if request.method != "POST":
        return redirect("inventario")

    insumo = get_object_or_404(Insumo, pk=request.POST.get("insumo_id"), puede_venderse=True)
    try:
        cantidad_base = convertir_a_base(insumo, request.POST.get("cantidad"), request.POST.get("unidad", "base"), request.POST.get("presentacion_id") or None)
    except (ValueError, PresentacionInsumo.DoesNotExist) as exc:
        messages.error(request, str(exc))
        return redirect("inventario")

    precio_unitario_raw = request.POST.get("precio_unitario")
    precio_unitario = Decimal(str(precio_unitario_raw).replace(",", ".")) if precio_unitario_raw else Decimal(insumo.precio)

    with transaction.atomic():
        insumo = Insumo.objects.select_for_update().get(pk=insumo.pk)
        if Decimal(insumo.stock) < cantidad_base:
            messages.error(request, f"Stock insuficiente. Disponible: {_cantidad_texto(insumo, insumo.stock)}")
            return redirect("inventario")
        anterior = Decimal(insumo.stock)
        costo_unitario = Decimal(insumo.costo or 0)
        total = (cantidad_base * precio_unitario).quantize(Decimal("0.01"))
        ganancia = (cantidad_base * (precio_unitario - costo_unitario)).quantize(Decimal("0.01"))
        insumo.stock = anterior - cantidad_base
        insumo.save(update_fields=["stock"])
        venta = VentaInsumo.objects.create(
            insumo=insumo, cantidad=cantidad_base, unidad_registro=request.POST.get("unidad", "base"),
            precio_unitario=precio_unitario, costo_unitario=costo_unitario, total=total, ganancia=ganancia,
        )
        MovimientoInventario.objects.create(
            insumo=insumo, tipo="venta", cantidad=cantidad_base,
            stock_anterior=anterior, stock_resultante=insumo.stock,
            costo_unitario=costo_unitario, total_costo=(cantidad_base * costo_unitario).quantize(Decimal("0.01")),
            usuario=request.user, observacion=f"Venta #{venta.pk} · ingreso ${total}",
        )
        Ingreso.objects.create(concepto=f"Venta de insumo: {insumo.nombre}", total=total, fecha=timezone.localdate())

    _registrar_actividad(request.user, "Venta de insumo registrada", f"Venta de {insumo.nombre} por ${total}. Ganancia estimada ${ganancia}.", "/dashboard/inventario/")
    messages.success(request, f"Venta registrada correctamente. Ganancia estimada: ${ganancia}")
    return redirect("inventario")


@login_required
def inventario_entrega_trabajador_view(request):
    """Entrega múltiples insumos de forma atómica al mismo trabajador."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    if request.method != "POST":
        return redirect("inventario")
    trabajador = get_object_or_404(Trabajador, pk=request.POST.get("trabajador_id"), activo=True)
    ids = request.POST.getlist("insumo_id[]") or [request.POST.get("insumo_id")]
    cantidades = request.POST.getlist("cantidad[]") or [request.POST.get("cantidad")]
    unidades = request.POST.getlist("unidad[]") or [request.POST.get("unidad", "base")]
    if not (1 <= len(ids) <= 50 and len(ids) == len(cantidades) == len(unidades)):
        messages.error(request, "La entrega debe tener entre 1 y 50 productos completos.")
        return redirect("inventario")
    try:
        lineas = []
        for insumo_id, cantidad, unidad in zip(ids, cantidades, unidades):
            insumo = Insumo.objects.get(pk=insumo_id, activo=True, puede_asignarse_trabajador=True)
            lineas.append((insumo, convertir_a_base(insumo, cantidad, unidad or "base")))
        with transaction.atomic():
            for insumo, cantidad in lineas:
                entregar_a_trabajador(insumo=insumo, trabajador=trabajador, cantidad_base=cantidad,
                                     usuario=request.user, observacion=request.POST.get("observacion", ""))
    except (ValueError, Insumo.DoesNotExist, TypeError) as exc:
        messages.error(request, f"Entrega no registrada: {exc}")
        return redirect("inventario")
    messages.success(request, f"Entrega registrada a {trabajador}: {len(lineas)} producto(s).")
    return redirect("inventario")


@login_required
def inventario_devolucion_trabajador_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    if request.method != "POST":
        return redirect("inventario")
    insumo = get_object_or_404(Insumo, pk=request.POST.get("insumo_id"))
    trabajador = get_object_or_404(Trabajador, pk=request.POST.get("trabajador_id"))
    try:
        cantidad = convertir_a_base(insumo, request.POST.get("cantidad"), request.POST.get("unidad", "base"))
        devolver_de_trabajador(insumo=insumo, trabajador=trabajador, cantidad_base=cantidad, usuario=request.user, observacion=request.POST.get("observacion", ""))
    except (ValueError, InventarioTrabajador.DoesNotExist) as exc:
        messages.error(request, str(exc) if str(exc) else "El trabajador no tiene stock de ese producto.")
        return redirect("inventario")
    messages.success(request, "Devolución registrada correctamente.")
    return redirect("inventario")


def _codigo_producto_siguiente(categoria):
    prefijos = {
        "quimicos": "QUI", "repuestos": "REP", "herramientas": "HER",
        "equipos": "EQU", "construccion": "MAT", "otros": "OTR",
    }
    prefijo = prefijos.get(categoria, "PRO")
    existentes = Insumo.objects.filter(codigo__startswith=f"JVQ-{prefijo}-").values_list("codigo", flat=True)
    mayor = 0
    for codigo in existentes:
        try:
            mayor = max(mayor, int(str(codigo).rsplit("-", 1)[-1]))
        except (TypeError, ValueError):
            continue
    return f"JVQ-{prefijo}-{mayor + 1:04d}"


def _guardar_producto_desde_post(insumo, post):
    nombre = (post.get("nombre") or "").strip()
    if not nombre:
        raise ValueError("El nombre del producto es obligatorio.")
    categoria = (post.get("categoria") or "quimicos").strip()
    if categoria not in dict(Insumo.CATEGORIA_CHOICES):
        raise ValueError("Categoría inválida.")
    unidad = (post.get("unidad_base") or "kg").strip()
    if unidad not in dict(Insumo.UNIDAD_CHOICES):
        raise ValueError("Unidad base inválida.")

    def dec(nombre_campo, defecto="0"):
        raw = (post.get(nombre_campo) or defecto).strip().replace(",", ".")
        try:
            return Decimal(raw)
        except Exception:
            raise ValueError(f"Valor inválido en {nombre_campo.replace('_', ' ')}.")

    insumo.nombre = nombre
    insumo.categoria = categoria
    insumo.unidad_base = unidad
    insumo.codigo = (post.get("codigo") or "").strip() or insumo.codigo or _codigo_producto_siguiente(categoria)
    if Insumo.objects.filter(codigo=insumo.codigo).exclude(pk=insumo.pk).exists():
        raise ValueError("Ya existe otro producto con ese código.")
    insumo.marca = (post.get("marca") or "").strip()
    insumo.modelo = (post.get("modelo") or "").strip()
    insumo.descripcion = (post.get("descripcion") or "").strip()
    insumo.stock_minimo = dec("stock_minimo", "0")
    if insumo.stock_minimo < 0:
        raise ValueError("El stock mínimo no puede ser negativo.")
    maximo_raw = (post.get("stock_maximo") or "").strip().replace(",", ".")
    insumo.stock_maximo = Decimal(maximo_raw) if maximo_raw else None
    insumo.precio = dec("precio", "0")
    insumo.costo = dec("costo", str(insumo.costo or "0"))
    if insumo.costo < 0:
        raise ValueError("El costo unitario no puede ser negativo.")
    if insumo.precio < 0:
        raise ValueError("El precio de venta no puede ser negativo.")
    insumo.activo = post.get("activo") == "on"
    insumo.puede_venderse = post.get("puede_venderse") == "on"
    insumo.puede_mantenimiento = post.get("puede_mantenimiento") == "on"
    insumo.puede_asignarse_trabajador = post.get("puede_asignarse_trabajador") == "on"
    insumo.puede_construccion = post.get("puede_construccion") == "on"
    insumo.controla_inventario = post.get("controla_inventario") == "on"
    insumo.save()
    return insumo


@login_required
def inventario_productos_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    q = (request.GET.get("q") or "").strip()
    categoria = (request.GET.get("categoria") or "").strip()
    estado = (request.GET.get("estado") or "activos").strip()
    qs = Insumo.objects.prefetch_related("presentaciones").order_by("nombre")
    if q:
        qs = qs.filter(models.Q(nombre__icontains=q) | models.Q(codigo__icontains=q) | models.Q(marca__icontains=q) | models.Q(modelo__icontains=q))
    if categoria in dict(Insumo.CATEGORIA_CHOICES):
        qs = qs.filter(categoria=categoria)
    if estado == "activos": qs = qs.filter(activo=True)
    elif estado == "inactivos": qs = qs.filter(activo=False)

    productos = list(qs)
    valor_total = Decimal("0.00")
    for producto in productos:
        producto.valor_inventario = (Decimal(producto.stock or 0) * Decimal(producto.costo or 0)).quantize(Decimal("0.01"))
        valor_total += producto.valor_inventario

    return render(request, "dashboard/inventario_productos.html", {
        "productos": productos, "q": q, "categoria": categoria, "estado": estado,
        "categorias": Insumo.CATEGORIA_CHOICES, "valor_total_inventario": valor_total, "es_admin": True,
    })


@login_required
def inventario_producto_crear_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = Insumo(activo=True, puede_venderse=True, puede_mantenimiento=True, puede_asignarse_trabajador=True, controla_inventario=True)
    if request.method == "POST":
        try:
            _guardar_producto_desde_post(insumo, request.POST)
            _registrar_actividad(request.user, "Producto creado", f"Se creó {insumo.nombre} ({insumo.codigo}).", f"/dashboard/inventario/productos/{insumo.pk}/")
            messages.success(request, "Producto creado correctamente.")
            return redirect("inventario_producto_detalle", pk=insumo.pk)
        except (ValueError, Exception) as exc:
            # Los errores de integridad/campo se muestran sin perder el formulario.
            messages.error(request, str(exc))
    return render(request, "dashboard/inventario_producto_form.html", {
        "producto": insumo, "modo": "crear", "categorias": Insumo.CATEGORIA_CHOICES,
        "unidades": Insumo.UNIDAD_CHOICES, "es_admin": True,
    })


@login_required
def inventario_producto_editar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo, pk=pk)
    if request.method == "POST":
        try:
            costo_anterior = Decimal(insumo.costo or 0)
            unidad_anterior = insumo.unidad_base
            _guardar_producto_desde_post(insumo, request.POST)
            if Decimal(insumo.costo or 0) != costo_anterior:
                MovimientoInventario.objects.create(
                    insumo=insumo, tipo="ajuste", cantidad=Decimal("0.000"),
                    stock_anterior=insumo.stock, stock_resultante=insumo.stock,
                    costo_unitario=insumo.costo or 0, total_costo=Decimal("0.00"), usuario=request.user,
                    observacion=f"Ajuste de costo: ${costo_anterior:.4f} → ${Decimal(insumo.costo or 0):.4f} por {insumo.unidad_corta}.",
                )
            if unidad_anterior != insumo.unidad_base:
                MovimientoInventario.objects.create(
                    insumo=insumo, tipo="ajuste", cantidad=Decimal("0.000"),
                    stock_anterior=insumo.stock, stock_resultante=insumo.stock,
                    costo_unitario=insumo.costo or 0, total_costo=Decimal("0.00"), usuario=request.user,
                    observacion=f"Unidad base actualizada: {unidad_anterior} → {insumo.unidad_base}.",
                )
            _registrar_actividad(request.user, "Producto actualizado", f"Se actualizó {insumo.nombre} ({insumo.codigo}).", f"/dashboard/inventario/productos/{insumo.pk}/")
            messages.success(request, "Producto actualizado correctamente.")
            return redirect("inventario_producto_detalle", pk=insumo.pk)
        except Exception as exc:
            messages.error(request, str(exc))
    ultimo_movimiento = MovimientoInventario.objects.filter(insumo=insumo).order_by("-creado_en").first()
    ultimo_ajuste = MovimientoInventario.objects.filter(insumo=insumo, tipo="ajuste").order_by("-creado_en").first()
    valor_stock = (Decimal(insumo.stock or 0) * Decimal(insumo.costo or 0)).quantize(Decimal("0.01"))
    return render(request, "dashboard/inventario_producto_form.html", {
        "producto": insumo, "modo": "editar", "categorias": Insumo.CATEGORIA_CHOICES,
        "unidades": Insumo.UNIDAD_CHOICES, "valor_stock": valor_stock,
        "ultimo_movimiento": ultimo_movimiento, "ultimo_ajuste": ultimo_ajuste, "es_admin": True,
    })


@login_required
def inventario_producto_detalle_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo.objects.prefetch_related("presentaciones"), pk=pk)
    movimientos = list(MovimientoInventario.objects.filter(insumo=insumo).select_related("trabajador__user", "mantenimiento__cliente", "usuario").order_by("-creado_en")[:100])
    stocks = list(InventarioTrabajador.objects.filter(insumo=insumo, stock__gt=0).select_related("trabajador__user").order_by("trabajador__user__username"))
    hoy = timezone.localdate(); inicio = hoy.replace(day=1)
    consumo = _totales_consumo_netos(MovimientoInventario.objects.filter(insumo=insumo, fecha__gte=inicio))
    ventas = VentaInsumo.objects.filter(insumo=insumo, fecha__gte=inicio).aggregate(c=Sum("cantidad"), total=Sum("total"))
    ultima_compra = CompraInsumo.objects.filter(insumo=insumo).order_by("-creado_en").first()
    ultima_venta = VentaInsumo.objects.filter(insumo=insumo).order_by("-creado_en").first()
    ultimo_ajuste = MovimientoInventario.objects.filter(insumo=insumo, tipo="ajuste").order_by("-creado_en").first()
    ultima_asignacion = MovimientoInventario.objects.filter(insumo=insumo, tipo="entrega").order_by("-creado_en").first()
    ultimo_consumo = MovimientoInventario.objects.filter(insumo=insumo, tipo="mantenimiento").order_by("-creado_en").first()
    asignado_total = sum((Decimal(x.stock or 0) for x in stocks), Decimal("0.000"))
    disponible_bodega = Decimal(insumo.stock or 0)
    stock_empresa = disponible_bodega + asignado_total
    valor_bodega = (disponible_bodega * Decimal(insumo.costo or 0)).quantize(Decimal("0.01"))
    valor_empresa = (stock_empresa * Decimal(insumo.costo or 0)).quantize(Decimal("0.01"))
    margen_unitario = Decimal(insumo.precio or 0) - Decimal(insumo.costo or 0)
    margen_porcentaje = ((margen_unitario / Decimal(insumo.precio)) * 100) if Decimal(insumo.precio or 0) > 0 else Decimal("0")
    return render(request, "dashboard/inventario_producto_detalle.html", {
        "producto": insumo, "movimientos": movimientos, "stocks_trabajadores": stocks,
        "consumo_mes": consumo.get("c") or Decimal("0"), "costo_consumo_mes": consumo.get("costo") or Decimal("0"),
        "ventas_mes": ventas.get("c") or Decimal("0"), "ventas_total_mes": ventas.get("total") or Decimal("0"),
        "ultima_compra": ultima_compra, "ultima_venta": ultima_venta, "ultimo_ajuste": ultimo_ajuste,
        "ultima_asignacion": ultima_asignacion, "ultimo_consumo": ultimo_consumo,
        "asignado_total": asignado_total, "disponible_bodega": disponible_bodega, "stock_empresa": stock_empresa,
        "valor_stock": valor_bodega, "valor_empresa": valor_empresa,
        "margen_unitario": margen_unitario, "margen_porcentaje": margen_porcentaje, "es_admin": True,
    })


@login_required
@require_http_methods(["POST"])
def inventario_producto_ajustar_stock_view(request, pk):
    """Ajusta el stock físico sin registrar una compra ficticia.

    El cambio siempre deja trazabilidad en MovimientoInventario y no crea
    ingresos ni egresos financieros. Solo administración puede utilizarlo.
    """
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    motivo = (request.POST.get("motivo") or "").strip()
    if not motivo:
        messages.error(request, "Indica el motivo del ajuste de inventario.")
        return redirect("inventario_producto_detalle", pk=pk)

    raw = (request.POST.get("stock_real") or "").strip().replace(",", ".")
    try:
        stock_real = Decimal(raw).quantize(Decimal("0.001"))
    except Exception:
        messages.error(request, "La existencia real ingresada no es válida.")
        return redirect("inventario_producto_detalle", pk=pk)
    if stock_real < 0:
        messages.error(request, "La existencia real no puede ser negativa.")
        return redirect("inventario_producto_detalle", pk=pk)

    with transaction.atomic():
        insumo = Insumo.objects.select_for_update().get(pk=pk)
        stock_anterior = Decimal(insumo.stock or 0).quantize(Decimal("0.001"))
        diferencia = (stock_real - stock_anterior).quantize(Decimal("0.001"))
        if diferencia == 0:
            messages.info(request, "La existencia ingresada coincide con el stock actual. No se realizó ningún ajuste.")
            return redirect("inventario_producto_detalle", pk=pk)

        insumo.stock = stock_real
        insumo.save(update_fields=["stock"])
        costo = Decimal(insumo.costo or 0)
        total_costo = (diferencia * costo).quantize(Decimal("0.01"))
        signo = "+" if diferencia > 0 else ""
        MovimientoInventario.objects.create(
            insumo=insumo,
            tipo="ajuste",
            cantidad=diferencia,
            stock_anterior=stock_anterior,
            stock_resultante=stock_real,
            costo_unitario=costo,
            total_costo=total_costo,
            usuario=request.user,
            observacion=(
                f"{motivo}. Conteo físico: {stock_anterior:.3f} → {stock_real:.3f} "
                f"{insumo.unidad_corta} ({signo}{diferencia:.3f})."
            ),
        )

    _registrar_actividad(
        request.user,
        "Ajuste de inventario",
        f"{insumo.nombre}: {stock_anterior:.3f} → {stock_real:.3f} {insumo.unidad_corta}. Motivo: {motivo}",
        f"/dashboard/inventario/productos/{insumo.pk}/",
    )
    messages.success(request, f"Existencia actualizada a {stock_real:.3f} {insumo.unidad_corta}. El ajuste quedó registrado en el Kardex.")
    return redirect("inventario_producto_detalle", pk=pk)


@login_required
@require_http_methods(["POST"])
def inventario_producto_ajustar_costo_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    raw = (request.POST.get("costo_nuevo") or "").strip().replace(",", ".")
    motivo = (request.POST.get("motivo_costo") or "").strip() or "Actualización de costo"
    try:
        costo_nuevo = Decimal(raw).quantize(Decimal("0.0001"))
    except Exception:
        messages.error(request, "El costo ingresado no es válido.")
        return redirect("inventario_producto_detalle", pk=pk)
    if costo_nuevo < 0:
        messages.error(request, "El costo no puede ser negativo.")
        return redirect("inventario_producto_detalle", pk=pk)

    with transaction.atomic():
        insumo = Insumo.objects.select_for_update().get(pk=pk)
        costo_anterior = Decimal(insumo.costo or 0).quantize(Decimal("0.0001"))
        if costo_nuevo == costo_anterior:
            messages.info(request, "El costo ingresado coincide con el costo actual.")
            return redirect("inventario_producto_detalle", pk=pk)
        insumo.costo = costo_nuevo
        insumo.save(update_fields=["costo"])
        MovimientoInventario.objects.create(
            insumo=insumo, tipo="ajuste", cantidad=Decimal("0.000"),
            stock_anterior=insumo.stock, stock_resultante=insumo.stock,
            costo_unitario=costo_nuevo, total_costo=Decimal("0.00"), usuario=request.user,
            observacion=f"{motivo}. Costo: ${costo_anterior:.4f} → ${costo_nuevo:.4f} por {insumo.unidad_corta}.",
        )
    _registrar_actividad(request.user, "Ajuste de costo", f"{insumo.nombre}: ${costo_anterior:.4f} → ${costo_nuevo:.4f}/{insumo.unidad_corta}.", f"/dashboard/inventario/productos/{insumo.pk}/")
    messages.success(request, f"Costo actualizado a ${costo_nuevo:.4f} por {insumo.unidad_corta}.")
    return redirect("inventario_producto_detalle", pk=pk)


@login_required
@require_http_methods(["POST"])
def inventario_producto_toggle_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo, pk=pk)
    insumo.activo = not insumo.activo
    insumo.save(update_fields=["activo"])
    messages.success(request, f"Producto {'activado' if insumo.activo else 'desactivado'} correctamente.")
    return redirect("inventario_producto_detalle", pk=pk)


@login_required
@require_http_methods(["POST"])
def inventario_producto_eliminar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo, pk=pk)
    tiene_historial = (
        MovimientoInventario.objects.filter(insumo=insumo).exists()
        or VentaInsumo.objects.filter(insumo=insumo).exists()
        or CompraInsumo.objects.filter(insumo=insumo).exists()
        or InventarioTrabajador.objects.filter(insumo=insumo, stock__gt=0).exists()
        or Decimal(insumo.stock or 0) != 0
    )
    if tiene_historial:
        insumo.activo = False
        insumo.save(update_fields=["activo"])
        messages.warning(request, "El producto tiene historial o existencias; se desactivó para conservar la trazabilidad.")
        return redirect("inventario_producto_detalle", pk=pk)
    nombre = insumo.nombre
    insumo.delete()
    messages.success(request, f"Producto {nombre} eliminado definitivamente.")
    return redirect("inventario_productos")


@login_required
@require_http_methods(["POST"])
def inventario_presentacion_agregar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo, pk=pk)
    nombre = (request.POST.get("nombre") or "").strip()
    try:
        cantidad = decimal_positivo(request.POST.get("cantidad_base"), "Cantidad de la presentación")
        precio_raw = (request.POST.get("precio_venta") or "").strip().replace(",", ".")
        precio = Decimal(precio_raw) if precio_raw else None
        if not nombre: raise ValueError("Escribe el nombre de la presentación.")
        PresentacionInsumo.objects.create(insumo=insumo, nombre=nombre, cantidad_base=cantidad, precio_venta=precio, activa=True)
        messages.success(request, "Presentación agregada.")
    except Exception as exc:
        messages.error(request, str(exc))
    return redirect("inventario_producto_detalle", pk=pk)


@login_required
@require_http_methods(["POST"])
def inventario_presentacion_eliminar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    presentacion = get_object_or_404(PresentacionInsumo, pk=pk)
    insumo_id = presentacion.insumo_id
    if presentacion.ventas.exists():
        presentacion.activa = False; presentacion.save(update_fields=["activa"])
        messages.warning(request, "La presentación tiene ventas históricas y fue desactivada.")
    else:
        presentacion.delete(); messages.success(request, "Presentación eliminada.")
    return redirect("inventario_producto_detalle", pk=insumo_id)


@login_required
def mi_inventario_trabajador_view(request):
    if not es_trabajador(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = Trabajador.objects.select_related("user").filter(user=request.user).first()
    if trabajador is None:
        messages.warning(request, "Tu usuario todavía no está vinculado a una ficha de trabajador. Administración debe completar esa vinculación para mostrar tu inventario.")
        return redirect("inicio")
    stocks = list(InventarioTrabajador.objects.filter(trabajador=trabajador, stock__gt=0).select_related("insumo").order_by("insumo__nombre"))
    movimientos = list(MovimientoInventario.objects.filter(trabajador=trabajador).select_related("insumo", "mantenimiento__cliente").order_by("-creado_en")[:100])
    hoy = timezone.localdate(); inicio = hoy.replace(day=1)
    consumos = {x["insumo_id"]: x["total"] or Decimal("0") for x in MovimientoInventario.objects.filter(trabajador=trabajador, tipo="mantenimiento", fecha__gte=inicio).values("insumo_id").annotate(total=Sum("cantidad"))}
    ultimas_entregas = {}
    for mov in MovimientoInventario.objects.filter(trabajador=trabajador, tipo="entrega").select_related("insumo").order_by("-creado_en"):
        ultimas_entregas.setdefault(mov.insumo_id, mov)
    items = []
    for stock in stocks:
        items.append({"stock": stock, "consumo_mes": consumos.get(stock.insumo_id, Decimal("0")), "ultima_entrega": ultimas_entregas.get(stock.insumo_id)})
    stock_bajo = sum(1 for x in stocks if x.stock <= x.insumo.stock_minimo)
    return render(request, "dashboard/mi_inventario_trabajador.html", {
        "trabajador": trabajador, "items": items, "movimientos": movimientos,
        "stock_bajo": stock_bajo,
        "es_admin": False,
    })


@login_required
@require_http_methods(["POST"])
def solicitud_reposicion_crear_view(request, insumo_id):
    if not es_trabajador(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = get_object_or_404(Trabajador, user=request.user)
    insumo = get_object_or_404(Insumo, pk=insumo_id, activo=True)
    stock = InventarioTrabajador.objects.filter(trabajador=trabajador, insumo=insumo).first()
    if SolicitudReposicion.objects.filter(trabajador=trabajador, insumo=insumo, estado="pendiente").exists():
        messages.info(request, "Ya existe una solicitud pendiente para este producto.")
        return redirect("mi_inventario_trabajador")
    cantidad = None
    raw = (request.POST.get("cantidad_sugerida") or "").strip()
    if raw:
        try: cantidad = convertir_a_base(insumo, raw, request.POST.get("unidad", "base"))
        except ValueError as exc:
            messages.error(request, str(exc)); return redirect("mi_inventario_trabajador")
    solicitud = SolicitudReposicion.objects.create(
        trabajador=trabajador, insumo=insumo, stock_al_solicitar=Decimal(stock.stock if stock else 0),
        cantidad_sugerida=cantidad, observacion=(request.POST.get("observacion") or "").strip(),
    )
    _notificar_admins("📦 Solicitud de reposición", f"{trabajador} solicitó reposición de {insumo.nombre}. Stock actual: {_cantidad_texto(insumo, solicitud.stock_al_solicitar)}.", "/dashboard/inventario/", enviar_push=True)
    messages.success(request, "Solicitud enviada a administración.")
    return redirect("mi_inventario_trabajador")


@login_required
@require_http_methods(["POST"])
def solicitud_reposicion_atender_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    solicitud = get_object_or_404(SolicitudReposicion, pk=pk)
    solicitud.estado = "atendida"
    solicitud.atendida_en = timezone.now()
    solicitud.atendida_por = request.user
    solicitud.save(update_fields=["estado", "atendida_en", "atendida_por"])
    messages.success(request, "Solicitud marcada como atendida.")
    return redirect("inventario")


@login_required
def inventario_productos_criticos_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Producto", "Categoría", "Stock", "Mínimo", "Estado"]]
    for i in Insumo.objects.filter(activo=True).order_by("nombre"):
        if i.stock <= i.stock_minimo:
            filas.append([i.nombre, i.get_categoria_display(), _cantidad_texto(i, i.stock), _cantidad_texto(i, i.stock_minimo), "SIN STOCK" if i.sin_stock else "STOCK BAJO"])
    return _pdf_inventario_response("Productos críticos JVAQUA", filas, "productos_criticos.pdf")


@login_required
def inventario_consumo_trabajadores_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Trabajador", "Producto", "Consumo", "Costo"]]
    qs = MovimientoInventario.objects.filter(tipo="mantenimiento").values("trabajador__user__first_name", "trabajador__user__last_name", "trabajador__user__username", "insumo__nombre", "insumo__unidad_base").annotate(cantidad=Sum("cantidad"), costo=Sum("total_costo")).order_by("trabajador__user__username", "insumo__nombre")
    for x in qs:
        nombre = (f"{x['trabajador__user__first_name']} {x['trabajador__user__last_name']}").strip() or x["trabajador__user__username"] or "—"
        unidad = "kg" if x["insumo__unidad_base"] == "kg" else "L"
        filas.append([nombre, x["insumo__nombre"], f"{Decimal(x['cantidad'] or 0):.3f} {unidad}", f"${Decimal(x['costo'] or 0):,.2f}"])
    return _pdf_inventario_response("Consumo por trabajador JVAQUA", filas, "consumo_por_trabajador.pdf")


@login_required
def inventario_consumo_contratos_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Cliente / contrato", "Producto", "Consumo", "Costo"]]
    qs = MovimientoInventario.objects.filter(tipo="mantenimiento", mantenimiento__isnull=False).values("mantenimiento__cliente__nombre", "insumo__nombre", "insumo__unidad_base").annotate(cantidad=Sum("cantidad"), costo=Sum("total_costo")).order_by("mantenimiento__cliente__nombre", "insumo__nombre")
    for x in qs:
        unidad = "kg" if x["insumo__unidad_base"] == "kg" else "L"
        filas.append([x["mantenimiento__cliente__nombre"] or "—", x["insumo__nombre"], f"{Decimal(x['cantidad'] or 0):.3f} {unidad}", f"${Decimal(x['costo'] or 0):,.2f}"])
    return _pdf_inventario_response("Consumo por contrato JVAQUA", filas, "consumo_por_contrato.pdf")


@login_required
def inventario_historial_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    q = (request.GET.get("q") or "").strip()
    tipo = (request.GET.get("tipo") or "").strip()
    trabajador_id = (request.GET.get("trabajador") or "").strip()
    insumo_id = (request.GET.get("insumo") or "").strip()
    fecha_desde_str = (request.GET.get("fecha_desde") or "").strip()
    fecha_hasta_str = (request.GET.get("fecha_hasta") or "").strip()
    qs = MovimientoInventario.objects.select_related("insumo", "trabajador__user", "mantenimiento__cliente", "usuario").all()
    if tipo in dict(MovimientoInventario.TIPO_CHOICES): qs = qs.filter(tipo=tipo)
    if trabajador_id.isdigit(): qs = qs.filter(trabajador_id=int(trabajador_id))
    if insumo_id.isdigit(): qs = qs.filter(insumo_id=int(insumo_id))
    if fecha_desde_str and parse_date(fecha_desde_str): qs = qs.filter(fecha__gte=parse_date(fecha_desde_str))
    if fecha_hasta_str and parse_date(fecha_hasta_str): qs = qs.filter(fecha__lte=parse_date(fecha_hasta_str))
    if q: qs = qs.filter(models.Q(insumo__nombre__icontains=q) | models.Q(observacion__icontains=q) | models.Q(trabajador__user__username__icontains=q))
    qs = qs.order_by("-creado_en", "-id")
    paginator = Paginator(qs, 40)
    page_obj = paginator.get_page(request.GET.get("page"))
    qp = request.GET.copy(); qp.pop("page", None)
    return render(request, "dashboard/inventario_historial.html", {
        "page_obj": page_obj, "q": q, "tipo": tipo, "trabajador_id": trabajador_id, "insumo_id": insumo_id,
        "fecha_desde": fecha_desde_str, "fecha_hasta": fecha_hasta_str,
        "insumos_filtro": Insumo.objects.filter(activo=True).order_by("nombre"),
        "trabajadores": Trabajador.objects.filter(activo=True).select_related("user").order_by("user__username"),
        "tipos_movimiento": MovimientoInventario.TIPO_CHOICES,
        "querystring": qp.urlencode(), "total_movimientos": qs.count(), "es_admin": True,
    })


@login_required
def inventario_trabajador_detalle_view(request, trabajador_id):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = get_object_or_404(Trabajador.objects.select_related("user"), pk=trabajador_id)
    stocks = list(InventarioTrabajador.objects.filter(trabajador=trabajador).select_related("insumo").order_by("insumo__nombre"))
    movimientos = MovimientoInventario.objects.filter(trabajador=trabajador).select_related("insumo", "mantenimiento__cliente").order_by("-creado_en")[:100]
    valor = sum((Decimal(x.stock) * Decimal(x.insumo.costo or 0) for x in stocks), Decimal("0.00"))
    return render(request, "dashboard/inventario_trabajador.html", {"trabajador": trabajador, "stocks": stocks, "movimientos": movimientos, "valor": valor, "es_admin": True})


def _pdf_inventario_response(titulo, filas, nombre_archivo, resumen=None):
    buffer = io.BytesIO()
    columnas = len(filas[0]) if filas else 0
    pagina = landscape(A4) if columnas >= 6 else A4
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagina,
        rightMargin=1.1*cm,
        leftMargin=1.1*cm,
        topMargin=2.4*cm,
        bottomMargin=1.5*cm,
        title=titulo,
        author="JVAQUA",
    )
    styles = getSampleStyleSheet()
    celda = ParagraphStyle(
        "InvCelda",
        parent=styles["BodyText"],
        fontSize=7.4 if columnas >= 6 else 8.2,
        leading=9,
    )
    titulo_style = ParagraphStyle(
        "InvTitulo",
        parent=styles["Title"],
        fontSize=16,
        leading=19,
        textColor=colors.HexColor("#123B66"),
        spaceAfter=3,
    )
    story = [
        Paragraph(titulo, titulo_style),
        Paragraph(f"Generado: {timezone.localdate().strftime('%d/%m/%Y')}", styles["Normal"]),
    ]
    if resumen:
        story += [Spacer(1, 4), Paragraph(resumen, styles["Normal"])]
    story.append(Spacer(1, 8))

    filas_pdf = []
    for indice, fila in enumerate(filas):
        estilo = styles["BodyText"] if indice == 0 else celda
        filas_pdf.append([Paragraph(str(valor), estilo) for valor in fila])

    tabla = Table(filas_pdf, repeatRows=1, hAlign="LEFT")
    tabla.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#123B66")),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("FONTSIZE", (0,0), (-1,-1), 7.5 if columnas >= 6 else 8.2),
        ("LEFTPADDING", (0,0), (-1,-1), 4),
        ("RIGHTPADDING", (0,0), (-1,-1), 4),
        ("TOPPADDING", (0,0), (-1,-1), 4),
        ("BOTTOMPADDING", (0,0), (-1,-1), 4),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F8FAFC")]),
    ]))
    story.append(tabla)
    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    return response


@login_required
def inventario_general_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Producto", "Categoría", "Stock", "Mínimo", "Costo/base", "Valor"]]
    for i in Insumo.objects.filter(activo=True).order_by("nombre"):
        filas.append([i.nombre, i.get_categoria_display(), _cantidad_texto(i, i.stock), _cantidad_texto(i, i.stock_minimo), f"${i.costo:,.4f}", f"${(Decimal(i.stock)*Decimal(i.costo or 0)):,.2f}"])
    valorizado = _inventario_valorizado()
    return _pdf_inventario_response(
        "Inventario General JVAQUA",
        filas,
        "inventario_general.pdf",
        f"Valor total: ${valorizado['total']:,.2f} · Bodega: ${valorizado['bodega']:,.2f} · Trabajadores: ${valorizado['trabajadores']:,.2f} · Contratos: ${valorizado['contratos']:,.2f}",
    )


@login_required
def inventario_trabajador_pdf_view(request, trabajador_id):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    trabajador = get_object_or_404(Trabajador, pk=trabajador_id)
    filas = [["Producto", "Stock asignado", "Costo/base", "Valor"]]
    for x in InventarioTrabajador.objects.filter(trabajador=trabajador).select_related("insumo").order_by("insumo__nombre"):
        filas.append([x.insumo.nombre, _cantidad_texto(x.insumo, x.stock), f"${x.insumo.costo:,.4f}", f"${(Decimal(x.stock)*Decimal(x.insumo.costo or 0)):,.2f}"])
    return _pdf_inventario_response(f"Inventario de {trabajador}", filas, f"inventario_trabajador_{trabajador_id}.pdf")


@login_required
def inventario_kardex_pdf_view(request, insumo_id):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo, pk=insumo_id)
    filas = [["Fecha", "Movimiento", "Cantidad", "Trabajador", "Mantenimiento", "Observación"]]
    for m in MovimientoInventario.objects.filter(insumo=insumo).select_related("trabajador__user", "mantenimiento__cliente").order_by("-creado_en"):
        filas.append([m.fecha.strftime("%d/%m/%Y"), m.get_tipo_display(), _cantidad_texto(insumo, m.cantidad), str(m.trabajador or "—"), str(m.mantenimiento or "—"), m.observacion or "—"])
    return _pdf_inventario_response(f"Kardex · {insumo.nombre}", filas, f"kardex_{insumo_id}.pdf", f"Stock general actual: {_cantidad_texto(insumo, insumo.stock)}")


@login_required
def inventario_movimientos_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Fecha", "Producto", "Tipo", "Cantidad", "Trabajador", "Costo"]]
    for m in MovimientoInventario.objects.select_related("insumo", "trabajador__user").order_by("-creado_en")[:1000]:
        filas.append([m.fecha.strftime("%d/%m/%Y"), m.insumo.nombre, m.get_tipo_display(), _cantidad_texto(m.insumo, m.cantidad), str(m.trabajador or "—"), f"${m.total_costo:,.2f}"])
    return _pdf_inventario_response("Movimientos de Inventario JVAQUA", filas, "movimientos_inventario.pdf")


@login_required
def inventario_ventas_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Fecha", "Producto", "Cantidad", "Venta", "Costo", "Ganancia"]]
    total = Decimal("0.00"); ganancia = Decimal("0.00")
    for v in VentaInsumo.objects.select_related("insumo").order_by("-creado_en")[:1000]:
        total += Decimal(v.total or 0); ganancia += Decimal(v.ganancia or 0)
        filas.append([v.fecha.strftime("%d/%m/%Y"), v.insumo.nombre, _cantidad_texto(v.insumo, v.cantidad), f"${v.total:,.2f}", f"${(Decimal(v.cantidad)*Decimal(v.costo_unitario or 0)):,.2f}", f"${v.ganancia:,.2f}"])
    return _pdf_inventario_response("Ventas de Insumos JVAQUA", filas, "ventas_inventario.pdf", f"Ventas: ${total:,.2f} · Ganancia estimada: ${ganancia:,.2f}")


@login_required
def inventario_compras_pdf_view(request):
    if not es_admin(request.user): return render(request, "dashboard/no_autorizado.html", status=403)
    filas = [["Fecha", "Producto", "Cantidad", "Costo/base", "Total", "Proveedor", "Lote / vencimiento"]]
    total = Decimal("0.00")
    for c in CompraInsumo.objects.select_related("insumo").order_by("-creado_en")[:1000]:
        total += Decimal(c.total or 0)
        lote_txt = c.lote or "—"
        if c.fecha_vencimiento:
            lote_txt += f" · {c.fecha_vencimiento.strftime('%d/%m/%Y')}"
        filas.append([c.fecha.strftime("%d/%m/%Y"), c.insumo.nombre, _cantidad_texto(c.insumo, c.cantidad), f"${c.costo_unitario:,.4f}", f"${c.total:,.2f}", c.proveedor or "—", lote_txt])
    return _pdf_inventario_response("Compras de Inventario JVAQUA", filas, "compras_inventario.pdf", f"Total compras registradas: ${total:,.2f}")


# ================================
# REPORTE DE GANANCIAS PRO
# ================================
import io

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer


def _iterar_meses(anio_inicio, mes_inicio, anio_fin, mes_fin):
    anio = anio_inicio
    mes = mes_inicio

    while (anio < anio_fin) or (anio == anio_fin and mes <= mes_fin):
        yield anio, mes
        if mes == 12:
            anio += 1
            mes = 1
        else:
            mes += 1


def _obtener_rango_grafico(fecha_inicio=None, fecha_fin=None):
    hoy = timezone.localdate()

    if fecha_inicio and fecha_fin:
        fecha_ini = parse_date(str(fecha_inicio))
        fecha_fin_real = parse_date(str(fecha_fin))

        if fecha_ini and fecha_fin_real:
            return fecha_ini, fecha_fin_real

    fecha_fin_real = hoy
    meses_atras = 5

    anio = hoy.year
    mes = hoy.month

    for _ in range(meses_atras):
        if mes == 1:
            anio -= 1
            mes = 12
        else:
            mes -= 1

    fecha_ini = date(anio, mes, 1)
    return fecha_ini, fecha_fin_real


def _obtener_serie_mensual_ganancias(fecha_inicio=None, fecha_fin=None):
    fecha_ini, fecha_fin_real = _obtener_rango_grafico(fecha_inicio, fecha_fin)

    labels = []
    ingresos_data = []
    egresos_data = []
    balance_data = []

    for anio, mes in _iterar_meses(fecha_ini.year, fecha_ini.month, fecha_fin_real.year, fecha_fin_real.month):
        primer_dia = date(anio, mes, 1)
        ultimo_dia = date(anio, mes, monthrange(anio, mes)[1])

        if anio == fecha_fin_real.year and mes == fecha_fin_real.month:
            ultimo_dia = min(ultimo_dia, fecha_fin_real)

        ingresos_mes = (
            Ingreso.objects.filter(fecha__range=(primer_dia, ultimo_dia))
            .exclude(estado=Ingreso.ESTADO_ANULADO)
            .aggregate(total=Sum("monto_pagado"))
            .get("total")
            or Decimal("0")
        )
        egresos_mes = (
            Egreso.objects.filter(fecha__range=(primer_dia, ultimo_dia), aprobado=True)
            .exclude(estado=Egreso.ESTADO_ANULADO)
            .aggregate(total=Sum("monto_pagado"))
            .get("total")
            or Decimal("0")
        )
        balance_mes = ingresos_mes - egresos_mes

        labels.append(f"{mes:02d}/{anio}")
        ingresos_data.append(float(ingresos_mes))
        egresos_data.append(float(egresos_mes))
        balance_data.append(float(balance_mes))

    return {
        "labels": labels,
        "ingresos": ingresos_data,
        "egresos": egresos_data,
        "balance": balance_data,
    }


def _obtener_datos_reporte_ganancias(fecha_inicio=None, fecha_fin=None):
    ingresos = (
        Ingreso.objects.exclude(estado=Ingreso.ESTADO_ANULADO)
        .order_by("-fecha", "-id")
    )
    egresos = (
        Egreso.objects.filter(aprobado=True)
        .exclude(estado=Egreso.ESTADO_ANULADO)
        .select_related("insumo", "mantenimiento", "mantenimiento__cliente")
        .order_by("-fecha", "-id")
    )

    if fecha_inicio:
        ingresos = ingresos.filter(fecha__gte=fecha_inicio)
        egresos = egresos.filter(fecha__gte=fecha_inicio)

    if fecha_fin:
        ingresos = ingresos.filter(fecha__lte=fecha_fin)
        egresos = egresos.filter(fecha__lte=fecha_fin)

    total_ingresos = ingresos.aggregate(total=Sum("monto_pagado"))["total"] or Decimal("0")
    total_egresos = egresos.aggregate(total=Sum("monto_pagado"))["total"] or Decimal("0")
    ganancia = total_ingresos - total_egresos

    movimientos = []

    for i in ingresos:
        movimientos.append({
            "tipo": "Ingreso",
            "concepto": getattr(i, "concepto", "") or "-",
            "monto": i.monto_pagado or Decimal("0"),
            "fecha": i.fecha,
        })

    for e in egresos:
        if getattr(e, "insumo", None):
            concepto = str(e.insumo)
        else:
            concepto = getattr(e, "concepto", "") or "Egreso"

        movimientos.append({
            "tipo": "Egreso",
            "concepto": concepto,
            "monto": e.monto_pagado or Decimal("0"),
            "fecha": e.fecha,
        })

    movimientos.sort(key=lambda x: (x["fecha"], x["tipo"]), reverse=True)

    return {
        "ingresos": ingresos,
        "egresos": egresos,
        "movimientos": movimientos,
        "total_ingresos": total_ingresos,
        "total_egresos": total_egresos,
        "ganancia": ganancia,
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
    }


@login_required
def reporte_ganancias_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    fecha_inicio = request.GET.get("fecha_inicio") or None
    fecha_fin = request.GET.get("fecha_fin") or None

    context = _obtener_datos_reporte_ganancias(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
    )

    serie = _obtener_serie_mensual_ganancias(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
    )

    mejor_mes_valor = max(serie["balance"]) if serie["balance"] else 0
    peor_mes_valor = min(serie["balance"]) if serie["balance"] else 0

    context.update({
        "grafico_ganancias": json.dumps(serie),
        "total_movimientos": len(context["movimientos"]),
        "ticket_promedio": (
            float(context["ganancia"]) / len(context["movimientos"])
            if context["movimientos"] else 0
        ),
        "mejor_mes_valor": mejor_mes_valor,
        "peor_mes_valor": peor_mes_valor,
    })

    return render(request, "dashboard/reporte_ganancias.html", context)


@login_required
def exportar_ganancias_excel(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    fecha_inicio = request.GET.get("fecha_inicio") or None
    fecha_fin = request.GET.get("fecha_fin") or None

    data = _obtener_datos_reporte_ganancias(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "Ganancias"

    fill_titulo = PatternFill("solid", fgColor="1F4E78")
    fill_encabezado = PatternFill("solid", fgColor="D9EAF7")
    fill_ingreso = PatternFill("solid", fgColor="E2F0D9")
    fill_egreso = PatternFill("solid", fgColor="FDE9E7")

    font_blanco = Font(color="FFFFFF", bold=True, size=12)
    font_negrita = Font(bold=True)

    ws.merge_cells("A1:D1")
    ws["A1"] = "REPORTE DE GANANCIAS"
    ws["A1"].fill = fill_titulo
    ws["A1"].font = font_blanco
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")

    ws["A3"] = "Fecha inicio"
    ws["B3"] = data["fecha_inicio"] or "Todas"
    ws["C3"] = "Fecha fin"
    ws["D3"] = data["fecha_fin"] or "Todas"

    ws["A5"] = "Total ingresos"
    ws["B5"] = float(data["total_ingresos"])
    ws["C5"] = "Total egresos"
    ws["D5"] = float(data["total_egresos"])

    ws["A6"] = "Ganancia neta"
    ws["B6"] = float(data["ganancia"])

    for cell in ("A5", "C5", "A6"):
        ws[cell].font = font_negrita

    encabezados = ["Tipo", "Concepto", "Monto", "Fecha"]
    fila_inicio_tabla = 8

    for col, encabezado in enumerate(encabezados, start=1):
        cell = ws.cell(row=fila_inicio_tabla, column=col, value=encabezado)
        cell.fill = fill_encabezado
        cell.font = font_negrita
        cell.alignment = Alignment(horizontal="center")

    fila = fila_inicio_tabla + 1
    for mov in data["movimientos"]:
        ws.cell(row=fila, column=1, value=mov["tipo"])
        ws.cell(row=fila, column=2, value=mov["concepto"])
        ws.cell(row=fila, column=3, value=float(mov["monto"]))
        ws.cell(row=fila, column=4, value=mov["fecha"].strftime("%d/%m/%Y") if mov["fecha"] else "")

        if mov["tipo"] == "Ingreso":
            ws.cell(row=fila, column=1).fill = fill_ingreso
        else:
            ws.cell(row=fila, column=1).fill = fill_egreso

        fila += 1

    for row in ws.iter_rows(min_row=5, max_row=fila, min_col=2, max_col=3):
        for cell in row:
            if isinstance(cell.value, (int, float)):
                cell.number_format = '$ #,##0.00'

    ws.column_dimensions["A"].width = 15
    ws.column_dimensions["B"].width = 45
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 18

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = 'attachment; filename="reporte_ganancias.xlsx"'

    wb.save(response)
    return response


@login_required
def exportar_ganancias_pdf(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    fecha_inicio = request.GET.get("fecha_inicio") or None
    fecha_fin = request.GET.get("fecha_fin") or None

    data = _obtener_datos_reporte_ganancias(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
    )

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=1.2 * cm,
        leftMargin=1.2 * cm,
        topMargin=2.4 * cm,
        bottomMargin=1.2 * cm,
    )

    styles = getSampleStyleSheet()
    story = []

    story.append(Paragraph("Reporte de Ganancias", styles["Title"]))
    story.append(Spacer(1, 10))

    rango_texto = f"Desde: {data['fecha_inicio'] or 'Todas'} &nbsp;&nbsp;&nbsp; Hasta: {data['fecha_fin'] or 'Todas'}"
    story.append(Paragraph(rango_texto, styles["Normal"]))
    story.append(Spacer(1, 10))

    resumen = [
        ["Total ingresos", f"${data['total_ingresos']:,.2f}"],
        ["Total egresos", f"${data['total_egresos']:,.2f}"],
        ["Ganancia neta", f"${data['ganancia']:,.2f}"],
    ]

    tabla_resumen = Table(resumen, colWidths=[7 * cm, 5 * cm])
    tabla_resumen.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.whitesmoke),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.grey),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(tabla_resumen)
    story.append(Spacer(1, 14))

    detalle = [["Tipo", "Concepto", "Monto", "Fecha"]]
    for mov in data["movimientos"]:
        detalle.append([
            mov["tipo"],
            mov["concepto"],
            f"${mov['monto']:,.2f}",
            mov["fecha"].strftime("%d/%m/%Y") if mov["fecha"] else "",
        ])

    tabla_detalle = Table(detalle, colWidths=[3 * cm, 8 * cm, 3.2 * cm, 3.2 * cm])
    tabla_detalle.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#D9EAF7")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.grey),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("ALIGN", (2, 1), (2, -1), "RIGHT"),
        ("ALIGN", (3, 1), (3, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))

    for idx, mov in enumerate(data["movimientos"], start=1):
        if mov["tipo"] == "Ingreso":
            tabla_detalle.setStyle(TableStyle([
                ("BACKGROUND", (0, idx), (0, idx), colors.HexColor("#E2F0D9"))
            ]))
        else:
            tabla_detalle.setStyle(TableStyle([
                ("BACKGROUND", (0, idx), (0, idx), colors.HexColor("#FDE9E7"))
            ]))

    story.append(tabla_detalle)

    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    pdf = buffer.getvalue()
    buffer.close()

    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="reporte_ganancias.pdf"'
    response.write(pdf)
    return response


@login_required
def calculadora_quimicos_view(request):
    # Compatibilidad con accesos antiguos: la calculadora evolucionó al Asistente Técnico.
    if not es_trabajador(request.user) and not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    return redirect("asistente_tecnico:inicio")


# ================================
# CONTRATOS
# ================================

FRECUENCIAS_CONTRATO_VALIDAS = {"1_semanal", "2_semanales", "3_semanales", "quincenal", "personalizado"}
FORMAS_PAGO_CONTRATO_VALIDAS = {valor for valor, _ in Contrato.FORMA_PAGO_CHOICES}
PROGRAMACIONES_COBRO_VALIDAS = {valor for valor, _ in Contrato.PROGRAMACION_COBRO_CHOICES}
MOMENTOS_FACTURACION_VALIDOS = {valor for valor, _ in Contrato.MOMENTO_FACTURACION_CHOICES}
QUIMICOS_PROVEEDORES_VALIDOS = {valor for valor, _ in Contrato.QUIMICOS_PROVEEDOR_CHOICES}
QUIMICOS_ALMACENAMIENTOS_VALIDOS = {valor for valor, _ in Contrato.QUIMICOS_ALMACENAMIENTO_CHOICES}


def _errores_coherencia_cobro(forma_pago, programacion_cobro):
    """Evita combinaciones comerciales que producen fechas de cartera contradictorias."""
    compatibles = {
        "adelantado": {"inicio_periodo"},
        "servicio_cumplido": {"cierre_periodo", "despues_cierre"},
        "50_50": {"dos_pagos"},
        "quincenal": {"dos_pagos"},
        "por_visita": {"por_visita"},
        "fin_mensualidad": {"cierre_periodo", "despues_cierre"},
        "semestral_adelantado": {"semestral_adelantado"},
    }
    permitidas = compatibles.get(forma_pago)
    if permitidas and programacion_cobro not in permitidas:
        etiqueta_forma = dict(Contrato.FORMA_PAGO_CHOICES).get(forma_pago, forma_pago)
        etiquetas_prog = dict(Contrato.PROGRAMACION_COBRO_CHOICES)
        opciones = ", ".join(etiquetas_prog.get(x, x) for x in sorted(permitidas))
        return [f"La forma de pago ‘{etiqueta_forma}’ no coincide con la programación de cobro. Usa: {opciones}."]
    return []


def _entero_post(request, nombre, minimo=0, maximo=None, obligatorio=False):
    valor = (request.POST.get(nombre) or "").strip()
    if not valor:
        if obligatorio:
            raise ValueError
        return None
    numero = int(valor)
    if numero < minimo or (maximo is not None and numero > maximo):
        raise ValueError
    return numero


def _validar_datos_contrato(request):
    cliente_id = (request.POST.get("cliente") or "").strip()
    frecuencia = (request.POST.get("frecuencia") or "").strip()
    frecuencia_personalizada = (request.POST.get("frecuencia_personalizada") or "").strip()
    forma_pago = (request.POST.get("forma_pago") or "").strip()
    forma_pago_personalizada = (request.POST.get("forma_pago_personalizada") or "").strip()
    programacion_cobro = (request.POST.get("programacion_cobro") or "").strip()
    programacion_personalizada = (request.POST.get("programacion_cobro_personalizada") or "").strip()
    precio_mensual_str = (request.POST.get("precio_mensual") or "").strip()
    valor_tecnico_str = (request.POST.get("valor_tecnico_mensual") or "0").strip()
    fecha_inicio_str = (request.POST.get("fecha_inicio") or "").strip()
    vigencia_raw = (request.POST.get("vigencia_meses") or "").strip()
    activo = request.POST.get("activo") == "on"
    generacion_automatica = request.POST.get("generacion_automatica") == "on"
    tecnico_id = (request.POST.get("tecnico_designado") or "").strip()
    dias_visita = normalizar_dias(request.POST.getlist("dias_visita"))
    requiere_factura = request.POST.get("requiere_factura") == "on"
    # Si requiere factura, el aviso interno siempre queda activo.
    notificar_facturacion = requiere_factura
    aplica_iva = request.POST.get("aplica_iva") == "on"
    momento_facturacion = (request.POST.get("momento_facturacion") or "").strip()
    facturacion_tipo_identificacion = (request.POST.get("facturacion_tipo_identificacion") or "").strip()
    facturacion_identificacion = (request.POST.get("facturacion_identificacion") or "").strip()
    facturacion_razon_social = (request.POST.get("facturacion_razon_social") or "").strip()
    facturacion_direccion = (request.POST.get("facturacion_direccion") or "").strip()
    facturacion_telefono = (request.POST.get("facturacion_telefono") or "").strip()
    facturacion_correo = (request.POST.get("facturacion_correo") or "").strip()

    # La identidad fiscal pertenece al cliente, no al contrato. Los campos
    # heredados se mantienen como instantáneas compatibles para PDFs/reportes.
    cliente_fiscal_id = request.POST.get("cliente")
    cliente_fiscal = Cliente.objects.filter(pk=cliente_fiscal_id).first() if str(cliente_fiscal_id or "").isdigit() else None
    if cliente_fiscal and not cliente_fiscal.facturacion_revision_pendiente:
        facturacion_tipo_identificacion = cliente_fiscal.facturacion_tipo_identificacion
        facturacion_identificacion = cliente_fiscal.facturacion_identificacion
        facturacion_razon_social = cliente_fiscal.facturacion_razon_social
        facturacion_direccion = cliente_fiscal.facturacion_direccion
        facturacion_telefono = cliente_fiscal.facturacion_telefono
        facturacion_correo = cliente_fiscal.facturacion_correo

    # Coherencia obligatoria: "Por visita" gobierna Cartera y, si aplica,
    # Facturación Externa. No aceptamos una fecha mensual contradictoria.
    if forma_pago == "por_visita":
        programacion_cobro = "por_visita"
        programacion_personalizada = ""
        if requiere_factura:
            momento_facturacion = "por_visita"

    quimicos_proveedor = (request.POST.get("quimicos_proveedor") or "jvaqua").strip()
    quimicos_almacenamiento = (request.POST.get("quimicos_almacenamiento") or "trabajador").strip()
    responsable_reposicion_id = (request.POST.get("responsable_reposicion") or "").strip()
    tipo_horario_visita = (request.POST.get("tipo_horario_visita") or "libre").strip()
    hora_visita_fija = (request.POST.get("hora_visita_fija") or "").strip()
    ventana_visita_desde = (request.POST.get("ventana_visita_desde") or "").strip()
    ventana_visita_hasta = (request.POST.get("ventana_visita_hasta") or "").strip()
    prioridad_visita = (request.POST.get("prioridad_visita") or "normal").strip()
    try:
        duracion_estimada_minutos = int(request.POST.get("duracion_estimada_minutos") or 30)
    except (TypeError, ValueError):
        duracion_estimada_minutos = 30
    errores = []

    cliente = Cliente.objects.filter(pk=int(cliente_id)).first() if cliente_id.isdigit() else None
    if cliente is None: errores.append("Debes seleccionar un cliente válido.")
    if frecuencia not in FRECUENCIAS_CONTRATO_VALIDAS: errores.append("Debes seleccionar una frecuencia válida.")
    if frecuencia == "personalizado" and not frecuencia_personalizada: errores.append("Debes escribir la frecuencia personalizada.")
    if forma_pago not in FORMAS_PAGO_CONTRATO_VALIDAS: errores.append("Debes seleccionar una forma de pago válida.")
    if forma_pago == "personalizado" and not forma_pago_personalizada: errores.append("Debes escribir la forma de pago personalizada.")
    if programacion_cobro not in PROGRAMACIONES_COBRO_VALIDAS: errores.append("Debes seleccionar una programación de cobro válida.")
    if programacion_cobro == "personalizado" and not programacion_personalizada: errores.append("Describe la programación de cobro personalizada.")
    errores.extend(_errores_coherencia_cobro(forma_pago, programacion_cobro))

    campos_enteros = {}
    configuracion = [
        ("periodo_dia_inicio", 1, 31, False), ("cobro_mes_desfase", 0, 2, False),
        ("cobro_dia_1", 1, 31, programacion_cobro in {"dia_fijo", "dos_pagos", "personalizado"}),
        ("cobro_dia_2", 1, 31, programacion_cobro == "dos_pagos"),
        ("cobro_rango_desde", 1, 31, programacion_cobro == "rango_dias"),
        ("cobro_rango_hasta", 1, 31, programacion_cobro == "rango_dias"),
        ("cobro_dias_despues_cierre", 0, 365, programacion_cobro == "despues_cierre"),
        ("facturacion_dia", 1, 31, requiere_factura and momento_facturacion in {"dia_fijo", "personalizado"}),
        ("facturacion_dias_antes", 0, 365, False),
        ("notificacion_factura_dias_antes", 0, 365, False),
        ("aviso_vencimiento_dias", 0, 365, False),
    ]
    for nombre, minimo, maximo, obligatorio in configuracion:
        try: campos_enteros[nombre] = _entero_post(request, nombre, minimo, maximo, obligatorio)
        except (TypeError, ValueError): errores.append(f"Revisa el valor de {nombre.replace('_', ' ')}.")
    if programacion_cobro == "rango_dias" and campos_enteros.get("cobro_rango_desde") and campos_enteros.get("cobro_rango_hasta") and campos_enteros["cobro_rango_hasta"] < campos_enteros["cobro_rango_desde"]:
        errores.append("El último día del rango no puede ser anterior al primero.")

    try:
        porcentaje_primer_pago = Decimal((request.POST.get("porcentaje_primer_pago") or "50").strip())
        if not Decimal("0.01") <= porcentaje_primer_pago <= Decimal("99.99"): raise ValueError
    except Exception:
        porcentaje_primer_pago = Decimal("50.00"); errores.append("El porcentaje del primer pago debe estar entre 0.01 y 99.99.")

    if requiere_factura and momento_facturacion not in MOMENTOS_FACTURACION_VALIDOS:
        errores.append("Selecciona cuándo debe emitirse la factura.")
    if requiere_factura and not (cliente_fiscal and cliente_fiscal.facturacion_revision_pendiente):
        # En los datos administrativos de facturación únicamente la identificación
        # es obligatoria. El resto de campos puede completarse cuando el cliente
        # facilite la información, sin impedir guardar el contrato.
        if not facturacion_identificacion:
            errores.append("Ingresa la identificación para facturación.")
        elif not facturacion_identificacion.isdigit():
            errores.append("La identificación de facturación debe contener solo números.")
        elif facturacion_tipo_identificacion == "ruc" and len(facturacion_identificacion) != 13:
            errores.append("El RUC debe tener 13 dígitos.")
        elif facturacion_tipo_identificacion == "cedula" and len(facturacion_identificacion) != 10:
            errores.append("La cédula debe tener 10 dígitos.")
    # No borrar datos fiscales históricos cuando el contrato no requiere factura.

    if quimicos_proveedor not in QUIMICOS_PROVEEDORES_VALIDOS:
        errores.append("Selecciona quién proporciona los químicos.")
    if quimicos_proveedor == "jvaqua" and quimicos_almacenamiento not in QUIMICOS_ALMACENAMIENTOS_VALIDOS:
        errores.append("Selecciona dónde se almacenan los químicos de JVAQUA.")
    if quimicos_proveedor == "cliente":
        quimicos_almacenamiento = ""

    responsable_reposicion = None
    if responsable_reposicion_id and quimicos_proveedor == "jvaqua" and quimicos_almacenamiento == "contrato":
        responsable_reposicion = Trabajador.objects.filter(pk=int(responsable_reposicion_id), activo=True).select_related("user").first() if responsable_reposicion_id.isdigit() else None
        if responsable_reposicion is None:
            errores.append("El responsable de reposición seleccionado no existe o está inactivo.")

    tecnico_designado = None
    if tecnico_id:
        tecnico_designado = Trabajador.objects.filter(pk=int(tecnico_id), activo=True).select_related("user").first() if tecnico_id.isdigit() else None
        if tecnico_designado is None: errores.append("El técnico seleccionado no existe o está inactivo.")
    errores.extend(validar_programacion(frecuencia, dias_visita, tecnico_designado, automatica=generacion_automatica and activo))
    try:
        precio_mensual = Decimal(precio_mensual_str)
        if precio_mensual <= 0: raise ValueError
    except Exception:
        precio_mensual = None; errores.append("El precio mensual debe ser un valor mayor que cero.")
    try:
        valor_tecnico_mensual = Decimal(valor_tecnico_str or "0")
        if valor_tecnico_mensual < 0: raise ValueError
    except Exception:
        valor_tecnico_mensual = Decimal("0.00"); errores.append("El valor mensual del técnico debe ser cero o mayor.")
    if valor_tecnico_mensual and not tecnico_designado: errores.append("Debes seleccionar un técnico para asignarle un valor mensual.")
    fecha_inicio = parse_date(fecha_inicio_str)
    if not fecha_inicio:
        errores.append("Debes seleccionar una fecha de inicio válida.")
    else:
        # Una sola fuente para el ciclo comercial: la fecha de inicio.
        campos_enteros["periodo_dia_inicio"] = fecha_inicio.day

    vigencia_meses = None
    if vigencia_raw:
        try:
            vigencia_meses = int(vigencia_raw)
            if not 1 <= vigencia_meses <= 120:
                raise ValueError
        except (TypeError, ValueError):
            vigencia_meses = None
            errores.append("La vigencia debe estar entre 1 y 120 meses.")
    if programacion_cobro == "semestral_adelantado" and not vigencia_meses:
        vigencia_meses = 12

    if programacion_cobro in {"inicio_periodo", "cierre_periodo", "despues_cierre", "por_visita"}:
        campos_enteros["cobro_mes_desfase"] = 0

    hora_visita_fija_obj = parse_time(hora_visita_fija) if hora_visita_fija else None
    ventana_visita_desde_obj = parse_time(ventana_visita_desde) if ventana_visita_desde else None
    ventana_visita_hasta_obj = parse_time(ventana_visita_hasta) if ventana_visita_hasta else None
    if tipo_horario_visita not in {"libre", "fijo", "ventana"}:
        errores.append("Selecciona un tipo de horario de visita válido.")
    if prioridad_visita not in {"normal", "alta"}:
        errores.append("Selecciona una prioridad de visita válida.")
    if not 10 <= duracion_estimada_minutos <= 480:
        errores.append("La duración estimada debe estar entre 10 y 480 minutos.")
    if tipo_horario_visita == "fijo" and not hora_visita_fija_obj:
        errores.append("Indica una hora fija de visita válida.")
    if tipo_horario_visita == "ventana":
        if not ventana_visita_desde_obj or not ventana_visita_hasta_obj:
            errores.append("Indica el inicio y fin válidos de la ventana horaria.")
        elif ventana_visita_desde_obj >= ventana_visita_hasta_obj:
            errores.append("La hora final de la ventana debe ser posterior a la inicial.")

    return {
        "errores": errores, "cliente": cliente, "frecuencia": frecuencia,
        "frecuencia_personalizada": frecuencia_personalizada, "forma_pago": forma_pago,
        "forma_pago_personalizada": forma_pago_personalizada, "precio_mensual": precio_mensual,
        "valor_tecnico_mensual": valor_tecnico_mensual, "fecha_inicio": fecha_inicio,
        "vigencia_meses": vigencia_meses,
        "aviso_vencimiento_dias": campos_enteros.get("aviso_vencimiento_dias") or 30,
        "activo": activo,
        "generacion_automatica": generacion_automatica, "tecnico_designado": tecnico_designado,
        "tecnico_id": tecnico_id, "dias_visita": dias_visita, "programacion_cobro": programacion_cobro,
        "programacion_cobro_personalizada": programacion_personalizada, "porcentaje_primer_pago": porcentaje_primer_pago,
        "requiere_factura": requiere_factura, "momento_facturacion": momento_facturacion if requiere_factura else "",
        "notificar_facturacion": notificar_facturacion,
        "aplica_iva": aplica_iva,
        "observaciones_facturacion": (request.POST.get("observaciones_facturacion") or "").strip(),
        "facturacion_tipo_identificacion": facturacion_tipo_identificacion,
        "facturacion_identificacion": facturacion_identificacion,
        "facturacion_razon_social": facturacion_razon_social,
        "facturacion_direccion": facturacion_direccion,
        "facturacion_telefono": facturacion_telefono,
        "facturacion_correo": facturacion_correo,
        "quimicos_proveedor": quimicos_proveedor,
        "quimicos_almacenamiento": quimicos_almacenamiento,
        "responsable_reposicion": responsable_reposicion,
        "responsable_reposicion_id": responsable_reposicion_id,
        "tipo_horario_visita": tipo_horario_visita,
        "hora_visita_fija": hora_visita_fija_obj if tipo_horario_visita == "fijo" else None,
        "ventana_visita_desde": ventana_visita_desde_obj if tipo_horario_visita == "ventana" else None,
        "ventana_visita_hasta": ventana_visita_hasta_obj if tipo_horario_visita == "ventana" else None,
        "duracion_estimada_minutos": duracion_estimada_minutos,
        "prioridad_visita": prioridad_visita,
        **campos_enteros,
    }



def _normalizar_telefono_cliente(valor):
    return "".join(caracter for caracter in (valor or "") if caracter.isdigit())


CAMPOS_FISCALES_CLIENTE = ('facturacion_tipo_identificacion', 'facturacion_identificacion', 'facturacion_razon_social', 'facturacion_direccion', 'facturacion_telefono', 'facturacion_correo')


def _datos_cliente_desde_request(request, cliente_actual=None):
    # La ubicación pertenece al contrato. Preservar los valores heredados del
    # cliente para compatibilidad con consultas históricas y rutas antiguas.
    # Nunca tomar ubicación del POST de la ficha del cliente.
    ubicacion = {
        campo: getattr(cliente_actual, campo, defecto) if cliente_actual else defecto
        for campo, defecto in (
            ("ciudad", ""), ("sector_urbanizacion", ""), ("direccion", ""),
            ("enlace_google_maps", ""), ("latitud", None), ("longitud", None),
        )
    }
    return {
        **{campo: (request.POST.get(campo) or "").strip() for campo in CAMPOS_FISCALES_CLIENTE},
        "nombre": (request.POST.get("nombre") or "").strip(),
        "telefono": (request.POST.get("telefono") or "").strip(),
        "email": (request.POST.get("email") or "").strip(),
        **ubicacion,
    }


def _validar_cliente(datos, cliente_actual=None):
    errores = []
    for campo, etiqueta in (
        ("nombre", "El nombre"),
        ("telefono", "El teléfono principal"),
    ):
        if not datos.get(campo):
            errores.append(f"{etiqueta} es obligatorio.")

    for campo, etiqueta, minimo, maximo in (
        ("latitud", "latitud", -90, 90),
        ("longitud", "longitud", -180, 180),
    ):
        valor = datos.get(campo)
        if valor not in (None, ""):
            try:
                numero = float(str(valor).replace(",", "."))
                if not minimo <= numero <= maximo:
                    errores.append(f"La {etiqueta} está fuera del rango válido.")
            except ValueError:
                errores.append(f"La {etiqueta} debe ser un número válido.")

    telefono_normalizado = _normalizar_telefono_cliente(datos.get("telefono"))
    if datos.get("telefono") and len(telefono_normalizado) < 7:
        errores.append("Ingresa un teléfono principal válido.")

    if telefono_normalizado:
        candidatos = Cliente.objects.all()
        if cliente_actual:
            candidatos = candidatos.exclude(pk=cliente_actual.pk)
        duplicado = next(
            (
                cliente for cliente in candidatos.only("id", "nombre", "telefono")
                if _normalizar_telefono_cliente(cliente.telefono) == telefono_normalizado
            ),
            None,
        )
        if duplicado:
            errores.append(
                f"Ya existe el cliente {duplicado.nombre} con este teléfono."
            )

    return errores


@login_required
def cliente_list_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    q = (request.GET.get("q") or "").strip()
    estado = (request.GET.get("estado") or "").strip().lower()
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    clientes = Cliente.objects.select_related("ciudad_ref").annotate(
        total_contratos=Count("contratos", distinct=True),
        contratos_activos=Count(
            "contratos",
            filter=models.Q(contratos__activo=True),
            distinct=True,
        ),
    ).order_by("-contratos_activos", "nombre", "id")

    if q:
        clientes = clientes.filter(
            models.Q(nombre__icontains=q)
            | models.Q(telefono__icontains=q)
            | models.Q(email__icontains=q)
            | models.Q(ciudad__icontains=q)
            | models.Q(sector_urbanizacion__icontains=q)
            | models.Q(direccion__icontains=q)
        )
    if ciudad_id.isdigit():
        clientes = clientes.filter(models.Q(contratos__ciudad_ref_id=ciudad_id) | models.Q(contratos__ciudad_ref__isnull=True, ciudad_ref_id=ciudad_id)).distinct()
    if estado == "activo":
        clientes = clientes.filter(contratos_activos__gt=0)
    elif estado == "inactivo":
        clientes = clientes.filter(contratos_activos=0)

    total_clientes = clientes.count()
    con_contrato = clientes.filter(contratos_activos__gt=0).count()
    sin_contrato = clientes.filter(contratos_activos=0).count()
    total_activos = con_contrato  # compatibilidad de plantilla antigua

    paginator = Paginator(clientes, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)

    return render(request, "dashboard/cliente_list.html", {
        "page_obj": page_obj,
        "q": q,
        "estado": estado,
        "ciudad_id": ciudad_id,
        "ciudades": Ciudad.objects.filter(activa=True),
        "total_clientes": total_clientes,
        "total_activos": total_activos,
        "con_contrato": con_contrato,
        "sin_contrato": sin_contrato,
        "querystring": query_params.urlencode(),
        "es_admin": True,
    })



def _pdf_texto(valor, vacio="No registrado"):
    from xml.sax.saxutils import escape
    if valor is None or valor == "":
        return escape(str(vacio))
    return escape(str(valor))


def _generar_pdf_clientes_contratos(clientes, titulo, nombre_archivo, subtitulo=""):
    """Genera el expediente maestro de clientes y contratos, sin movimientos operativos/financieros."""
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether

    clientes = list(clientes)
    total_contratos = sum(len(getattr(c, "contratos_pdf", [])) for c in clientes)
    activos = sum(1 for c in clientes for ct in getattr(c, "contratos_pdf", []) if ct.activo)
    inactivos = total_contratos - activos
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=14*mm, leftMargin=14*mm,
        topMargin=24*mm, bottomMargin=16*mm,
        title=titulo, author="JVAQUA",
    )
    styles = getSampleStyleSheet()
    navy = colors.HexColor("#0F172A")
    aqua = colors.HexColor("#0F766E")
    muted = colors.HexColor("#64748B")
    line = colors.HexColor("#E2E8F0")
    soft = colors.HexColor("#F8FAFC")
    title_style = ParagraphStyle("jv_title", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=navy, alignment=TA_CENTER, spaceAfter=5)
    subtitle_style = ParagraphStyle("jv_sub", parent=styles["Normal"], fontSize=9, leading=12, textColor=muted, alignment=TA_CENTER)
    section_style = ParagraphStyle("jv_section", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=navy, spaceBefore=4, spaceAfter=7)
    contract_style = ParagraphStyle("jv_contract", parent=styles["Heading3"], fontName="Helvetica-Bold", fontSize=10.5, leading=13, textColor=aqua, spaceBefore=6, spaceAfter=5)
    body = ParagraphStyle("jv_body", parent=styles["BodyText"], fontSize=8.3, leading=10.5, textColor=navy)
    label = ParagraphStyle("jv_label", parent=body, fontName="Helvetica-Bold", textColor=muted)
    small = ParagraphStyle("jv_small", parent=body, fontSize=7.5, leading=9.5, textColor=muted)

    def P(v, style=body):
        return Paragraph(_pdf_texto(v), style)

    def row_table(rows, widths=(42*mm, 132*mm)):
        data=[]
        for k,v in rows:
            data.append([Paragraph(_pdf_texto(k), label), Paragraph(_pdf_texto(v), body)])
        t=Table(data, colWidths=list(widths), hAlign="LEFT")
        t.setStyle(TableStyle([
            ("VALIGN",(0,0),(-1,-1),"TOP"),
            ("BACKGROUND",(0,0),(0,-1),soft),
            ("GRID",(0,0),(-1,-1),0.35,line),
            ("LEFTPADDING",(0,0),(-1,-1),6),("RIGHTPADDING",(0,0),(-1,-1),6),
            ("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4),
        ]))
        return t

    def footer(canvas, doc_obj):
        canvas.saveState()
        canvas.setStrokeColor(line); canvas.setLineWidth(0.5)
        canvas.line(14*mm, 11*mm, 196*mm, 11*mm)
        canvas.setFont("Helvetica", 7.5); canvas.setFillColor(muted)
        canvas.drawString(14*mm, 7*mm, "JVAQUA - Registro administrativo confidencial")
        canvas.drawRightString(196*mm, 7*mm, f"Pagina {doc_obj.page}")
        canvas.restoreState()

    story=[]
    story.append(Paragraph("JVAQUA", ParagraphStyle("brand", parent=title_style, fontSize=11, leading=14, textColor=aqua)))
    story.append(Paragraph(_pdf_texto(titulo), title_style))
    if subtitulo:
        story.append(Paragraph(_pdf_texto(subtitulo), subtitle_style))
    story.append(Spacer(1, 5*mm))
    resumen = Table([
        [P("Clientes", label), P("Contratos", label), P("Activos", label), P("Inactivos", label)],
        [P(len(clientes)), P(total_contratos), P(activos), P(inactivos)],
    ], colWidths=[45*mm]*4)
    resumen.setStyle(TableStyle([
        ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#E6FFFB")),
        ("GRID",(0,0),(-1,-1),0.5,line),("ALIGN",(0,0),(-1,-1),"CENTER"),
        ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),7),("BOTTOMPADDING",(0,0),(-1,-1),7),
    ]))
    story.append(resumen)
    story.append(Spacer(1, 4*mm))
    story.append(Paragraph(f"Generado: {timezone.localtime().strftime('%d/%m/%Y %H:%M')}", subtitle_style))
    story.append(PageBreak())

    for idx, cliente in enumerate(clientes, start=1):
        contratos = getattr(cliente, "contratos_pdf", [])
        encabezado = [
            Paragraph(f"{idx:03d}. {_pdf_texto(cliente.nombre)}", section_style),
            row_table([
                ("Telefono", cliente.telefono), ("Correo", cliente.email or "No registrado"),
                ("Ubicaciones", "Ver ubicación específica en cada contrato/piscina"),
                ("Estado cliente", "Activo" if cliente.activo else "Inactivo"),
            ]),
            Spacer(1, 3*mm),
        ]
        story.extend(encabezado)
        if not contratos:
            story.append(Paragraph("Sin contratos registrados.", small))
        for n, contrato in enumerate(contratos, start=1):
            story.append(Paragraph(f"Contrato {n} - {'ACTIVO' if contrato.activo else 'INACTIVO'}", contract_style))
            tecnico = "No asignado"
            if contrato.tecnico_designado:
                tecnico = str(contrato.tecnico_designado)
            story.append(row_table([
                ("Fecha de inicio", contrato.fecha_inicio.strftime("%d/%m/%Y") if contrato.fecha_inicio else "No registrada"),
                ("Frecuencia", contrato.frecuencia_completa()),
                ("Dias de visita", contrato.dias_visita_completos()),
                ("Forma de pago", contrato.forma_pago_completa()),
                ("Valor mensual", f"${contrato.precio_mensual:,.2f}"),
                ("Tecnico designado", tecnico),
                ("Valor tecnico mensual", f"${contrato.valor_tecnico_mensual:,.2f}"),
                ("Ciudad / piscina", contrato.ciudad or contrato.cliente.ciudad or "No registrada"),
                ("Sector", contrato.sector_urbanizacion or contrato.cliente.sector_urbanizacion or "No registrado"),
                ("Direccion", contrato.direccion or contrato.cliente.direccion or "No registrada"),
                ("Google Maps", contrato.enlace_google_maps or contrato.cliente.enlace_google_maps or "No registrado"),
                ("Coordenadas GPS", f"{contrato.latitud}, {contrato.longitud}" if contrato.latitud is not None and contrato.longitud is not None else "No registradas"),
                ("Quimicos", contrato.get_quimicos_proveedor_display()),
                ("Almacenamiento quimicos", contrato.get_quimicos_almacenamiento_display() if contrato.quimicos_proveedor == "jvaqua" and contrato.quimicos_almacenamiento else "No aplica"),
                ("Horario de visita", contrato.get_tipo_horario_visita_display()),
                ("Duracion estimada", f"{contrato.duracion_estimada_minutos} min"),
                ("Prioridad", contrato.get_prioridad_visita_display()),
                ("Fecha de baja", contrato.fecha_baja.strftime("%d/%m/%Y") if contrato.fecha_baja else "No aplica"),
                ("Motivo de baja", contrato.get_motivo_baja_display() if contrato.motivo_baja else "No aplica"),
            ]))
            ficha = [
                ("Largo", f"{contrato.piscina_largo_m} m" if contrato.piscina_largo_m is not None else "No registrado"),
                ("Ancho", f"{contrato.piscina_ancho_m} m" if contrato.piscina_ancho_m is not None else "No registrado"),
                ("Profundidad min.", f"{contrato.piscina_profundidad_min_m} m" if contrato.piscina_profundidad_min_m is not None else "No registrada"),
                ("Profundidad max.", f"{contrato.piscina_profundidad_max_m} m" if contrato.piscina_profundidad_max_m is not None else "No registrada"),
                ("Volumen", f"{contrato.piscina_volumen_m3} m3" if contrato.piscina_volumen_m3 is not None else "No registrado"),
                ("Tipo de piscina", contrato.piscina_tipo or "No registrado"),
                ("Uso", contrato.piscina_uso or "No registrado"),
                ("Filtracion", contrato.piscina_filtracion or "No registrada"),
                ("Desinfeccion", contrato.piscina_desinfeccion or "No registrada"),
                ("Observaciones tecnicas", contrato.piscina_observaciones or "Sin observaciones"),
            ]
            story.append(Spacer(1, 2*mm)); story.append(Paragraph("Ficha tecnica de la piscina", contract_style)); story.append(row_table(ficha))
            equipos = list(contrato.equipamientos.all())
            if equipos:
                story.append(Spacer(1, 2*mm)); story.append(Paragraph("Equipamiento proporcionado por JVAQUA", contract_style))
                eq_data=[[P("Equipo",label),P("Adicional mensual",label),P("Entrega",label),P("Estado",label),P("Devolucion",label)]]
                for e in equipos:
                    eq_data.append([P(e.nombre),P(f"${e.valor_mensual_adicional:,.2f}"),P(e.fecha_entrega.strftime("%d/%m/%Y") if e.fecha_entrega else "-"),P(e.estado or ("Activo" if e.activo else "Inactivo")),P("Si" if e.debe_devolverse else "No")])
                et=Table(eq_data,colWidths=[55*mm,30*mm,28*mm,35*mm,27*mm],repeatRows=1)
                et.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#E6FFFB")),("GRID",(0,0),(-1,-1),0.35,line),("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),4),("RIGHTPADDING",(0,0),(-1,-1),4),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
                story.append(et)
            story.append(Spacer(1, 4*mm))
        if idx < len(clientes):
            story.append(PageBreak())

    if not clientes:
        story.append(Paragraph("No existen clientes para los filtros seleccionados.", body))
    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    return response



@login_required
def contratos_datos_facturacion_pdf_view(request):
    """PDF operativo para emitir facturas externamente; no altera cartera."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    hoy = timezone.localdate()
    contratos = list(
        Contrato.objects.filter(requiere_factura=True, activo=True)
        .select_related("cliente", "ciudad_ref")
        .order_by("facturacion_razon_social", "cliente__nombre", "id")
    )

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4), rightMargin=10*mm, leftMargin=10*mm,
        topMargin=23*mm, bottomMargin=15*mm,
        title="Datos de facturación de contratos", author="JVAQUA",
    )
    styles = getSampleStyleSheet()
    navy = colors.HexColor("#0F172A")
    aqua = colors.HexColor("#0F766E")
    muted = colors.HexColor("#64748B")
    line = colors.HexColor("#CBD5E1")
    head = colors.HexColor("#E6FFFB")
    title_style = ParagraphStyle("df_title", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=18, leading=22, textColor=navy, alignment=TA_CENTER)
    sub_style = ParagraphStyle("df_sub", parent=styles["Normal"], fontSize=8, leading=10, textColor=muted, alignment=TA_CENTER)
    cell = ParagraphStyle("df_cell", parent=styles["Normal"], fontSize=6.8, leading=8.2, textColor=navy)
    cell_bold = ParagraphStyle("df_bold", parent=cell, fontName="Helvetica-Bold")

    def P(valor, style=cell):
        return Paragraph(_pdf_texto(valor or "—"), style)

    data = [[P(x, cell_bold) for x in [
        "Cliente / ubicación", "Fecha facturación", "Tipo", "Identificación",
        "Razón social / nombre", "Dirección", "Teléfono", "Correo electrónico"
    ]]]
    for contrato in contratos:
        fecha_facturacion = contrato.fecha_programada_facturacion(hoy.year, hoy.month)
        ubicacion = " · ".join(filter(None, [
            contrato.ciudad or getattr(contrato.cliente, "ciudad", ""),
            contrato.sector_urbanizacion or getattr(contrato.cliente, "sector_urbanizacion", ""),
        ])) or "No registrada"
        fiscal = contrato if contrato.cliente.facturacion_revision_pendiente else contrato.cliente
        if not fiscal.facturacion_identificacion:
            fiscal = contrato  # compatibilidad con expedientes incompletos
        if not fiscal.facturacion_identificacion:
            continue
        data.append([
            P(f"{contrato.cliente.nombre} · {ubicacion}"),
            P(fecha_facturacion.strftime("%d/%m/%Y") if fecha_facturacion else "No programada"),
            P(fiscal.get_facturacion_tipo_identificacion_display()),
            P(fiscal.facturacion_identificacion),
            P(fiscal.facturacion_razon_social),
            P(fiscal.facturacion_direccion),
            P(fiscal.facturacion_telefono),
            P(fiscal.facturacion_correo),
        ])

    story = [
        Paragraph("JVAQUA · Datos de facturación", title_style),
        Paragraph(
            f"Contratos activos que requieren factura · {hoy.strftime('%m/%Y')} · {len(contratos)} registro(s) · Documento informativo para facturación externa",
            sub_style,
        ),
        Spacer(1, 5*mm),
    ]
    if contratos:
        tabla = Table(data, colWidths=[42*mm, 25*mm, 16*mm, 27*mm, 45*mm, 48*mm, 27*mm, 48*mm], repeatRows=1, hAlign="CENTER")
        tabla.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), head),
            ("TEXTCOLOR", (0,0), (-1,0), navy),
            ("GRID", (0,0), (-1,-1), 0.35, line),
            ("VALIGN", (0,0), (-1,-1), "TOP"),
            ("LEFTPADDING", (0,0), (-1,-1), 4), ("RIGHTPADDING", (0,0), (-1,-1), 4),
            ("TOPPADDING", (0,0), (-1,-1), 4), ("BOTTOMPADDING", (0,0), (-1,-1), 4),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F8FAFC")]),
        ]))
        story.append(tabla)
    else:
        story.append(Paragraph("No existen contratos activos configurados para facturación externa.", styles["BodyText"]))

    doc.build(story, onFirstPage=draw_jvaqua_pdf_page, onLaterPages=draw_jvaqua_pdf_page)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="datos_facturacion_contratos_{hoy.strftime("%Y_%m")}.pdf"'
    return response


@login_required
def clientes_contratos_pdf_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    estado_pdf = (request.GET.get("estado") or "activos").strip().lower()
    contratos_pdf_qs = Contrato.objects.select_related("tecnico_designado__user", "ciudad_ref").prefetch_related("equipamientos").order_by("-activo", "fecha_inicio", "id")
    if estado_pdf == "activos":
        contratos_pdf_qs = contratos_pdf_qs.filter(activo=True)
    elif estado_pdf == "inactivos":
        contratos_pdf_qs = contratos_pdf_qs.filter(activo=False)
    qs = Cliente.objects.select_related("ciudad_ref").prefetch_related(
        models.Prefetch("contratos", queryset=contratos_pdf_qs, to_attr="contratos_pdf")
    ).order_by("ciudad", "nombre", "id")
    if estado_pdf == "activos":
        qs = qs.filter(contratos__activo=True).distinct()
    elif estado_pdf == "inactivos":
        qs = qs.exclude(contratos__activo=True)
    titulo = "Registro General de Clientes y Contratos"
    subtitulo = {"activos":"Solo clientes con contratos activos","inactivos":"Solo clientes sin contratos activos / contratos inactivos","todos":"Todos los clientes y contratos registrados"}.get(estado_pdf,"Todos los clientes y contratos registrados")
    nombre = "registro_general_clientes_contratos.pdf"
    if ciudad_id.isdigit():
        ciudad = get_object_or_404(Ciudad, pk=int(ciudad_id))
        qs = qs.filter(models.Q(contratos__ciudad_ref=ciudad) | models.Q(contratos__ciudad_ref__isnull=True, ciudad_ref=ciudad)).distinct()
        titulo = f"Registro de Clientes y Contratos - {ciudad.nombre}"
        subtitulo = f"Expediente administrativo consolidado de {ciudad.nombre}"
        nombre = f"clientes_contratos_{re.sub(r'[^a-zA-Z0-9_-]+', '_', ciudad.nombre.lower())}.pdf"
    return _generar_pdf_clientes_contratos(qs, titulo, nombre, subtitulo)


@login_required
def cliente_contratos_pdf_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    qs = Cliente.objects.filter(pk=pk).select_related("ciudad_ref").prefetch_related(
        models.Prefetch(
            "contratos",
            queryset=Contrato.objects.select_related("tecnico_designado__user").prefetch_related("equipamientos").order_by("-activo", "fecha_inicio", "id"),
            to_attr="contratos_pdf",
        )
    )
    cliente = get_object_or_404(Cliente, pk=pk)
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", cliente.nombre.lower()).strip("_") or f"cliente_{pk}"
    return _generar_pdf_clientes_contratos(qs, f"Ficha de Cliente y Contratos - {cliente.nombre}", f"{safe}_contratos.pdf", "Expediente administrativo individual")


@login_required
def cliente_crear_view(request):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    datos = {
        "nombre": "", "telefono": "", "email": "", "ciudad": "",
        "sector_urbanizacion": "", "direccion": "", "enlace_google_maps": "",
        "latitud": "", "longitud": "",
        **{campo: "" for campo in CAMPOS_FISCALES_CLIENTE},
    }
    if request.method == "POST":
        datos = _datos_cliente_desde_request(request)
        errores = _validar_cliente(datos)
        if errores:
            for error in errores:
                messages.error(request, error)
        else:
            cliente = Cliente.objects.create(**datos)
            _registrar_actividad(
                user=request.user,
                titulo="Cliente creado",
                descripcion=f"{request.user.username} registró a {cliente.nombre}.",
                url=f"/dashboard/clientes/{cliente.pk}/",
            )
            messages.success(request, "Cliente creado correctamente.")
            if request.POST.get("accion") == "guardar_y_contrato":
                return redirect(f"/dashboard/contratos/nuevo/?cliente={cliente.pk}")
            return redirect(f"/dashboard/clientes/{cliente.pk}/")

    return render(request, "dashboard/cliente_form.html", {
        "modo": "crear", "cliente": None, "datos": datos, "es_admin": True,
    })


@login_required
def cliente_editar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    cliente = get_object_or_404(Cliente, pk=pk)
    datos = {
        "nombre": cliente.nombre,
        "telefono": cliente.telefono,
        "email": cliente.email or "",
        "ciudad": cliente.ciudad,
        "sector_urbanizacion": cliente.sector_urbanizacion,
        "direccion": cliente.direccion,
        "enlace_google_maps": cliente.enlace_google_maps,
        "latitud": cliente.latitud if cliente.latitud is not None else "",
        "longitud": cliente.longitud if cliente.longitud is not None else "",
        **{campo: getattr(cliente, campo, "") for campo in CAMPOS_FISCALES_CLIENTE},
    }
    if request.method == "POST":
        datos = _datos_cliente_desde_request(request, cliente_actual=cliente)
        errores = _validar_cliente(datos, cliente_actual=cliente)
        if errores:
            for error in errores:
                messages.error(request, error)
        else:
            for campo, valor in datos.items():
                setattr(cliente, campo, valor)
            cliente.save()
            _registrar_actividad(
                user=request.user,
                titulo="Cliente actualizado",
                descripcion=f"{request.user.username} actualizó a {cliente.nombre}.",
                url=f"/dashboard/clientes/{cliente.pk}/",
            )
            messages.success(request, "Cliente actualizado correctamente.")
            return redirect(f"/dashboard/clientes/{cliente.pk}/")

    return render(request, "dashboard/cliente_form.html", {
        "modo": "editar", "cliente": cliente, "datos": datos, "es_admin": True,
    })


@login_required
@require_http_methods(["POST"])
def cliente_resolver_gps_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    cliente = get_object_or_404(Cliente, pk=pk)
    # Si existen coordenadas manuales válidas, se respetan. Para recalcular,
    # el administrador puede borrarlas en Editar cliente y luego usar este botón.
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if cliente.latitud is not None and cliente.longitud is not None:
        messages.success(request, f"GPS ya verificado: {cliente.latitud}, {cliente.longitud}.")
        return redirect(f"/dashboard/clientes/{cliente.pk}/")
    resultado = _geocodificar_cliente_google(cliente, api_key, forzar=True)
    if resultado:
        messages.success(request, f"GPS verificado: {resultado['lat']:.6f}, {resultado['lng']:.6f} ({resultado['fuente']}).")
    else:
        messages.error(request, "No fue posible resolver el GPS. Puedes pegar latitud y longitud manualmente en Editar cliente.")
    return redirect(f"/dashboard/clientes/{cliente.pk}/")


@login_required
def cliente_detalle_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    cliente = get_object_or_404(Cliente, pk=pk)
    contratos = cliente.contratos.select_related("tecnico_designado__user").order_by("-activo", "-id")
    mantenimientos = Mantenimiento.objects.filter(cliente=cliente).order_by("-fecha", "-id")
    proximo_mantenimiento = mantenimientos.filter(
        estado="pendiente", fecha__gte=timezone.localdate()
    ).order_by("fecha").first()
    return render(request, "dashboard/cliente_detalle.html", {
        "cliente": cliente,
        "contratos": contratos,
        "total_contratos": contratos.count(),
        "contratos_activos": contratos.filter(activo=True).count(),
        "total_mantenimientos": mantenimientos.count(),
        "proximo_mantenimiento": proximo_mantenimiento,
        "mantenimientos_recientes": mantenimientos[:8],
        "es_admin": True,
    })


@login_required
@require_http_methods(["POST"])
def cliente_crear_rapido_view(request):
    if not es_admin(request.user):
        return JsonResponse({"ok": False, "errores": ["No autorizado."]}, status=403)
    datos = _datos_cliente_desde_request(request)
    errores = _validar_cliente(datos)
    if errores:
        return JsonResponse({"ok": False, "errores": errores}, status=400)
    cliente = Cliente.objects.create(**datos)
    _registrar_actividad(
        user=request.user,
        titulo="Cliente creado",
        descripcion=f"{request.user.username} registró rápidamente a {cliente.nombre}.",
        url=f"/dashboard/clientes/{cliente.pk}/",
    )
    return JsonResponse({
        "ok": True,
        "cliente": {"id": cliente.pk, "nombre": cliente.nombre, "telefono": cliente.telefono},
    })


@login_required
def contrato_list_view(request):
    if not es_admin(request.user):
        return render(
            request,
            "dashboard/no_autorizado.html",
            status=403,
        )

    q = (request.GET.get("q") or "").strip()
    estado = (request.GET.get("estado") or "").strip().lower()
    frecuencia = (
        request.GET.get("frecuencia") or ""
    ).strip()
    ciudad_id = (request.GET.get("ciudad") or "").strip()
    orden_valor = (request.GET.get("orden_valor") or "").strip().lower()

    # Primero filtramos sobre un queryset simple. La versión anterior aplicaba
    # Count() antes de los filtros; al combinar búsquedas/relaciones en PostgreSQL
    # podía producir una consulta agregada innecesariamente compleja y terminar en
    # error 500. La anotación de mantenimientos se agrega solo al final.
    contratos = Contrato.objects.select_related("cliente", "ciudad_ref", "cliente__ciudad_ref")

    if q:
        filtro_busqueda = (
            Q(cliente__nombre__icontains=q)
            | Q(cliente__telefono__icontains=q)
            | Q(cliente__email__icontains=q)
            | Q(frecuencia_personalizada__icontains=q)
            | Q(forma_pago_personalizada__icontains=q)
        )
        contratos = contratos.filter(filtro_busqueda)

    if ciudad_id.isdigit():
        contratos = contratos.filter(
            Q(ciudad_ref_id=int(ciudad_id))
            | Q(ciudad_ref__isnull=True, cliente__ciudad_ref_id=int(ciudad_id))
        )

    if estado == "activo":
        contratos = contratos.filter(activo=True)
    elif estado == "inactivo":
        contratos = contratos.filter(activo=False)

    if frecuencia in FRECUENCIAS_CONTRATO_VALIDAS:
        contratos = contratos.filter(frecuencia=frecuencia)

    if orden_valor == "mayor":
        contratos = contratos.order_by("-precio_mensual", "cliente__nombre", "id")
    elif orden_valor == "menor":
        contratos = contratos.order_by("precio_mensual", "cliente__nombre", "id")
    else:
        contratos = contratos.order_by("-activo", "cliente__nombre", "id")

    total_contratos = contratos.count()
    total_activos = contratos.filter(activo=True).count()
    total_inactivos = contratos.filter(activo=False).count()

    contratos_activos_resumen = contratos.filter(activo=True)
    ingreso_mensual_sin_iva = (
        contratos_activos_resumen
        .aggregate(total=Sum("precio_mensual"))
        .get("total")
        or Decimal("0.00")
    )
    # El total con IVA se calcula contrato por contrato: solo suma el 15 %
    # a los contratos que tienen aplica_iva=True. No modifica ningún contrato.
    # Evitamos .only() sobre este queryset porque ya usa select_related("cliente");
    # combinar ambos puede provocar FieldError al diferir la FK que select_related recorre.
    # values_list() obtiene solo los dos datos necesarios sin alterar el queryset principal.
    ingreso_mensual_con_iva = sum(
        (
            (
                (Decimal(precio or 0) * Decimal("1.15")).quantize(Decimal("0.01"))
                if aplica_iva
                else Decimal(precio or 0).quantize(Decimal("0.01"))
            )
            for precio, aplica_iva in contratos_activos_resumen.values_list("precio_mensual", "aplica_iva")
        ),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))

    # La cuenta de mantenimientos se necesita únicamente para mostrar cada fila.
    # Se anota después de calcular los KPI para mantener búsqueda/filtros estables.
    contratos = contratos.annotate(
        total_mantenimientos=Count("mantenimiento", distinct=True)
    )

    paginator = Paginator(contratos, 20)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    query_params = request.GET.copy()
    if "page" in query_params:
        query_params.pop("page")
    querystring = query_params.urlencode()

    return render(
        request,
        "dashboard/contrato_list.html",
        {
            "page_obj": page_obj,
            "q": q,
            "estado": estado,
            "frecuencia": frecuencia,
            "ciudad_id": ciudad_id,
            "orden_valor": orden_valor,
            "ciudades": Ciudad.objects.filter(activa=True),
            "frecuencias": Contrato.FRECUENCIA_CHOICES,
            "total_contratos": total_contratos,
            "total_activos": total_activos,
            "total_inactivos": total_inactivos,
            "ingreso_mensual_sin_iva": ingreso_mensual_sin_iva,
            "ingreso_mensual_con_iva": ingreso_mensual_con_iva,
            "querystring": querystring,
            "es_admin": True,
        },
    )


def _aplicar_ubicacion_contrato(contrato, request, cliente=None):
    """Guarda ubicación por piscina. En contratos nuevos precarga el legado del cliente."""
    ciudad_id = (request.POST.get("ciudad_ref") or "").strip()
    ciudad_obj = Ciudad.objects.filter(pk=int(ciudad_id)).first() if ciudad_id.isdigit() else None
    contrato.ciudad_ref = ciudad_obj
    contrato.ciudad = ciudad_obj.nombre if ciudad_obj else (request.POST.get("ciudad") or "").strip()
    contrato.sector_urbanizacion = (request.POST.get("sector_urbanizacion") or "").strip()
    contrato.direccion = (request.POST.get("direccion") or "").strip()
    contrato.enlace_google_maps = (request.POST.get("enlace_google_maps") or "").strip()
    for campo, minimo, maximo in (("latitud",-90,90),("longitud",-180,180)):
        raw=(request.POST.get(campo) or "").strip().replace(",", ".")
        try:
            val=Decimal(raw) if raw else None
            if val is not None and not Decimal(str(minimo)) <= val <= Decimal(str(maximo)):
                val=None
        except Exception:
            val=None
        setattr(contrato,campo,val)


def _datos_ubicacion_contrato(contrato=None, cliente=None):
    fuente=contrato or cliente
    return {
        "ciudad_ref_id": str(getattr(fuente,"ciudad_ref_id","") or ""),
        "ciudad": getattr(fuente,"ciudad","") or "",
        "sector_urbanizacion": getattr(fuente,"sector_urbanizacion","") or "",
        "direccion": getattr(fuente,"direccion","") or "",
        "enlace_google_maps": getattr(fuente,"enlace_google_maps","") or "",
        "latitud": getattr(fuente,"latitud","") if getattr(fuente,"latitud",None) is not None else "",
        "longitud": getattr(fuente,"longitud","") if getattr(fuente,"longitud",None) is not None else "",
    }


def _aplicar_ficha_tecnica_contrato(contrato, request):
    decimales = ("piscina_largo_m", "piscina_ancho_m", "piscina_profundidad_min_m", "piscina_profundidad_max_m", "piscina_volumen_m3")
    for campo in decimales:
        valor = (request.POST.get(campo) or "").strip().replace(",", ".")
        try:
            setattr(contrato, campo, Decimal(valor) if valor else None)
        except Exception:
            setattr(contrato, campo, None)
    for campo in ("piscina_tipo", "piscina_uso", "piscina_filtracion", "piscina_desinfeccion", "piscina_observaciones"):
        setattr(contrato, campo, (request.POST.get(campo) or "").strip())
    if not contrato.piscina_volumen_m3 and contrato.piscina_largo_m and contrato.piscina_ancho_m:
        profundidades = [x for x in (contrato.piscina_profundidad_min_m, contrato.piscina_profundidad_max_m) if x]
        if profundidades:
            prom = sum(profundidades, Decimal("0")) / len(profundidades)
            contrato.piscina_volumen_m3 = (contrato.piscina_largo_m * contrato.piscina_ancho_m * prom).quantize(Decimal("0.01"))


@login_required
def contrato_crear_view(request):
    if not es_admin(request.user):
        return render(
            request,
            "dashboard/no_autorizado.html",
            status=403,
        )

    clientes = (
        Cliente.objects
        .filter(activo=True)
        .order_by("nombre")
    )
    trabajadores = (
        Trabajador.objects
        .filter(activo=True)
        .select_related("user")
        .order_by("user__username")
    )

    datos_formulario = {
        "cliente_id": (request.GET.get("cliente") or "").strip(),
        "frecuencia": "",
        "frecuencia_personalizada": "",
        "forma_pago": "",
        "forma_pago_personalizada": "",
        "periodo_dia_inicio": timezone.localdate().day,
        "programacion_cobro": "inicio_periodo",
        "cobro_mes_desfase": 0,
        "cobro_dia_1": "", "cobro_dia_2": "",
        "cobro_rango_desde": "", "cobro_rango_hasta": "",
        "cobro_dias_despues_cierre": 0, "porcentaje_primer_pago": "50.00",
        "programacion_cobro_personalizada": "",
        "requiere_factura": False, "momento_facturacion": "", "facturacion_dia": "",
        "facturacion_dias_antes": 0, "notificar_facturacion": False,
        "aplica_iva": False,
        "notificacion_factura_dias_antes": 1, "observaciones_facturacion": "",
        "facturacion_tipo_identificacion": "", "facturacion_identificacion": "", "facturacion_razon_social": "", "facturacion_direccion": "", "facturacion_telefono": "", "facturacion_correo": "",
        "precio_mensual": "",
        "valor_tecnico_mensual": "",
        "fecha_inicio": timezone.localdate().isoformat(),
        "vigencia_meses": "",
        "aviso_vencimiento_dias": 30,
        "activo": True,
        "generacion_automatica": True,
        "tecnico_id": "",
        "dias_visita": [],
        "quimicos_proveedor": "jvaqua",
        "quimicos_almacenamiento": "trabajador",
        "responsable_reposicion_id": "",
        "tipo_horario_visita": "libre",
        "hora_visita_fija": "",
        "ventana_visita_desde": "",
        "ventana_visita_hasta": "",
        "duracion_estimada_minutos": 30,
        "prioridad_visita": "normal",
    }
    cliente_precarga = Cliente.objects.filter(pk=datos_formulario["cliente_id"]).first() if str(datos_formulario["cliente_id"]).isdigit() else None
    datos_formulario.update(_datos_ubicacion_contrato(cliente=cliente_precarga))

    if request.method == "POST":
        validacion = _validar_datos_contrato(request)

        datos_formulario = {
            "cliente_id": request.POST.get("cliente", ""),
            "frecuencia": validacion["frecuencia"],
            "frecuencia_personalizada": (
                validacion["frecuencia_personalizada"]
            ),
            "forma_pago": validacion["forma_pago"],
            "forma_pago_personalizada": (
                validacion["forma_pago_personalizada"]
            ),
            **{campo: validacion.get(campo) or "" for campo in (
                "periodo_dia_inicio", "programacion_cobro", "cobro_mes_desfase", "cobro_dia_1", "cobro_dia_2",
                "cobro_rango_desde", "cobro_rango_hasta", "cobro_dias_despues_cierre", "porcentaje_primer_pago",
                "programacion_cobro_personalizada", "momento_facturacion", "facturacion_dia", "facturacion_dias_antes",
                "notificacion_factura_dias_antes", "observaciones_facturacion")},
            **{campo: validacion.get(campo) or "" for campo in (
                "facturacion_tipo_identificacion", "facturacion_identificacion", "facturacion_razon_social",
                "facturacion_direccion", "facturacion_telefono", "facturacion_correo")},
            "requiere_factura": validacion["requiere_factura"],
            "notificar_facturacion": validacion["notificar_facturacion"],
            "aplica_iva": validacion["aplica_iva"],
            "precio_mensual": request.POST.get("precio_mensual", ""),
            "valor_tecnico_mensual": request.POST.get("valor_tecnico_mensual", ""),
            "fecha_inicio": request.POST.get(
                "fecha_inicio",
                "",
            ),
            "vigencia_meses": request.POST.get("vigencia_meses", ""),
            "aviso_vencimiento_dias": request.POST.get("aviso_vencimiento_dias", "30"),
            "activo": validacion["activo"],
            "generacion_automatica": validacion["generacion_automatica"],
            "tecnico_id": validacion["tecnico_id"],
            "dias_visita": validacion["dias_visita"],
            "quimicos_proveedor": validacion["quimicos_proveedor"],
            "quimicos_almacenamiento": validacion["quimicos_almacenamiento"],
            "responsable_reposicion_id": validacion["responsable_reposicion_id"],
            "tipo_horario_visita": validacion["tipo_horario_visita"],
            "hora_visita_fija": validacion["hora_visita_fija"] or "",
            "ventana_visita_desde": validacion["ventana_visita_desde"] or "",
            "ventana_visita_hasta": validacion["ventana_visita_hasta"] or "",
            "duracion_estimada_minutos": validacion["duracion_estimada_minutos"],
            "prioridad_visita": validacion["prioridad_visita"],
            **{campo: request.POST.get(campo, "") for campo in ("ciudad_ref","ciudad","sector_urbanizacion","direccion","enlace_google_maps","latitud","longitud")},
            **{campo: request.POST.get(campo, "") for campo in ("piscina_largo_m","piscina_ancho_m","piscina_profundidad_min_m","piscina_profundidad_max_m","piscina_volumen_m3","piscina_tipo","piscina_uso","piscina_filtracion","piscina_desinfeccion","piscina_observaciones")},
        }

        if validacion["errores"]:
            for error in validacion["errores"]:
                messages.error(request, error)
        else:
            contrato = Contrato.objects.create(
                cliente=validacion["cliente"],
                tipo="variable",
                frecuencia=validacion["frecuencia"],
                frecuencia_personalizada=(
                    validacion["frecuencia_personalizada"]
                ),
                forma_pago=validacion["forma_pago"],
                forma_pago_personalizada=(
                    validacion["forma_pago_personalizada"]
                ),
                periodo_dia_inicio=validacion["periodo_dia_inicio"],
                programacion_cobro=validacion["programacion_cobro"],
                cobro_mes_desfase=validacion["cobro_mes_desfase"] or 0,
                cobro_dia_1=validacion["cobro_dia_1"], cobro_dia_2=validacion["cobro_dia_2"],
                cobro_rango_desde=validacion["cobro_rango_desde"], cobro_rango_hasta=validacion["cobro_rango_hasta"],
                cobro_dias_despues_cierre=validacion["cobro_dias_despues_cierre"] or 0,
                porcentaje_primer_pago=validacion["porcentaje_primer_pago"],
                programacion_cobro_personalizada=validacion["programacion_cobro_personalizada"],
                requiere_factura=validacion["requiere_factura"], momento_facturacion=validacion["momento_facturacion"],
                facturacion_dia=validacion["facturacion_dia"], facturacion_dias_antes=validacion["facturacion_dias_antes"] or 0,
                notificar_facturacion=validacion["notificar_facturacion"],
                notificacion_factura_dias_antes=(
                    validacion["notificacion_factura_dias_antes"]
                    if validacion["notificacion_factura_dias_antes"] is not None else 1
                ),
                observaciones_facturacion=validacion["observaciones_facturacion"],
                facturacion_tipo_identificacion=validacion["facturacion_tipo_identificacion"],
                facturacion_identificacion=validacion["facturacion_identificacion"],
                facturacion_razon_social=validacion["facturacion_razon_social"],
                facturacion_direccion=validacion["facturacion_direccion"],
                facturacion_telefono=validacion["facturacion_telefono"],
                facturacion_correo=validacion["facturacion_correo"],
                precio_mensual=validacion["precio_mensual"],
                aplica_iva=validacion["aplica_iva"],
                valor_tecnico_mensual=validacion["valor_tecnico_mensual"],
                fecha_inicio=validacion["fecha_inicio"],
                vigencia_meses=validacion["vigencia_meses"],
                aviso_vencimiento_dias=validacion["aviso_vencimiento_dias"],
                activo=validacion["activo"],
                tecnico_designado=validacion["tecnico_designado"],
                dias_visita=validacion["dias_visita"],
                generacion_automatica=validacion["generacion_automatica"],
                quimicos_proveedor=validacion["quimicos_proveedor"],
                quimicos_almacenamiento=validacion["quimicos_almacenamiento"],
                responsable_reposicion=validacion["responsable_reposicion"],
                tipo_horario_visita=validacion["tipo_horario_visita"],
                hora_visita_fija=validacion["hora_visita_fija"],
                ventana_visita_desde=validacion["ventana_visita_desde"],
                ventana_visita_hasta=validacion["ventana_visita_hasta"],
                duracion_estimada_minutos=validacion["duracion_estimada_minutos"],
                prioridad_visita=validacion["prioridad_visita"],
            )
            _aplicar_ubicacion_contrato(contrato, request, validacion["cliente"])
            _aplicar_ficha_tecnica_contrato(contrato, request)
            contrato.save()

            resultado_programacion = generar_mantenimientos_contrato(contrato)

            _registrar_actividad(
                user=request.user,
                titulo="Contrato creado",
                descripcion=(
                    f"{request.user.username} creó el contrato "
                    f"de {contrato.cliente} por "
                    f"${contrato.precio_mensual} mensuales."
                ),
                url=f"/dashboard/contratos/{contrato.pk}/",
            )

            creados = resultado_programacion.get("creados", 0)
            messages.success(
                request,
                f"Contrato creado correctamente. Se programaron {creados} mantenimientos.",
            )
            return redirect(
                f"/dashboard/contratos/{contrato.pk}/"
            )

    return render(
        request,
        "dashboard/contrato_form.html",
        {
            "modo": "crear",
            "contrato": None,
            "clientes": clientes,
            "frecuencias": Contrato.FRECUENCIA_CHOICES,
            "formas_pago": Contrato.FORMA_PAGO_CHOICES,
            "programaciones_cobro": Contrato.PROGRAMACION_COBRO_CHOICES,
            "momentos_facturacion": Contrato.MOMENTO_FACTURACION_CHOICES,
            "quimicos_proveedores": Contrato.QUIMICOS_PROVEEDOR_CHOICES,
            "quimicos_almacenamientos": Contrato.QUIMICOS_ALMACENAMIENTO_CHOICES,
            "horarios_visita": Contrato.HORARIO_VISITA_CHOICES,
            "prioridades_visita": Contrato.PRIORIDAD_VISITA_CHOICES,
            "ciudades": Ciudad.objects.filter(activa=True),
            "trabajadores": trabajadores,
            "dias_semana": DIAS_SEMANA.items(),
            "dias_mes": range(1, 32),
            "datos_formulario": datos_formulario,
            "es_admin": True,
        },
    )


@login_required
def contrato_editar_view(request, pk):
    if not es_admin(request.user):
        return render(
            request,
            "dashboard/no_autorizado.html",
            status=403,
        )

    contrato = get_object_or_404(
        Contrato.objects.select_related("cliente"),
        pk=pk,
    )

    clientes = Cliente.objects.order_by(
        "-activo",
        "nombre",
    )
    trabajadores = (
        Trabajador.objects
        .filter(activo=True)
        .select_related("user")
        .order_by("user__username")
    )

    datos_formulario = {
        "cliente_id": str(contrato.cliente_id),
        "frecuencia": contrato.frecuencia,
        "frecuencia_personalizada": (
            contrato.frecuencia_personalizada
        ),
        "forma_pago": contrato.forma_pago,
        "forma_pago_personalizada": (
            contrato.forma_pago_personalizada
        ),
        "periodo_dia_inicio": contrato.periodo_dia_inicio,
        "programacion_cobro": contrato.programacion_cobro,
        "cobro_mes_desfase": contrato.cobro_mes_desfase,
        "cobro_dia_1": contrato.cobro_dia_1 or "", "cobro_dia_2": contrato.cobro_dia_2 or "",
        "cobro_rango_desde": contrato.cobro_rango_desde or "", "cobro_rango_hasta": contrato.cobro_rango_hasta or "",
        "cobro_dias_despues_cierre": contrato.cobro_dias_despues_cierre,
        "porcentaje_primer_pago": contrato.porcentaje_primer_pago,
        "programacion_cobro_personalizada": contrato.programacion_cobro_personalizada,
        "requiere_factura": contrato.requiere_factura, "momento_facturacion": contrato.momento_facturacion,
        "facturacion_dia": contrato.facturacion_dia or "", "facturacion_dias_antes": contrato.facturacion_dias_antes,
        "notificar_facturacion": contrato.notificar_facturacion,
        "notificacion_factura_dias_antes": contrato.notificacion_factura_dias_antes,
        "observaciones_facturacion": contrato.observaciones_facturacion,
        "facturacion_tipo_identificacion": contrato.facturacion_tipo_identificacion,
        "facturacion_identificacion": contrato.facturacion_identificacion,
        "facturacion_razon_social": contrato.facturacion_razon_social,
        "facturacion_direccion": contrato.facturacion_direccion,
        "facturacion_telefono": contrato.facturacion_telefono,
        "facturacion_correo": contrato.facturacion_correo,
        "aplica_iva": contrato.aplica_iva,
        "precio_mensual": contrato.precio_mensual,
        "valor_tecnico_mensual": contrato.valor_tecnico_mensual,
        "fecha_inicio": contrato.fecha_inicio.isoformat(),
        "vigencia_meses": contrato.vigencia_meses or "",
        "aviso_vencimiento_dias": contrato.aviso_vencimiento_dias,
        "activo": contrato.activo,
        "generacion_automatica": contrato.generacion_automatica,
        "tecnico_id": str(contrato.tecnico_designado_id or ""),
        "dias_visita": normalizar_dias(contrato.dias_visita),
        "quimicos_proveedor": contrato.quimicos_proveedor,
        "quimicos_almacenamiento": contrato.quimicos_almacenamiento,
        "responsable_reposicion_id": str(contrato.responsable_reposicion_id or ""),
        "tipo_horario_visita": contrato.tipo_horario_visita,
        "hora_visita_fija": contrato.hora_visita_fija.strftime("%H:%M") if contrato.hora_visita_fija else "",
        "ventana_visita_desde": contrato.ventana_visita_desde.strftime("%H:%M") if contrato.ventana_visita_desde else "",
        "ventana_visita_hasta": contrato.ventana_visita_hasta.strftime("%H:%M") if contrato.ventana_visita_hasta else "",
        "duracion_estimada_minutos": contrato.duracion_estimada_minutos,
        "prioridad_visita": contrato.prioridad_visita,
        **_datos_ubicacion_contrato(contrato=contrato),
        "piscina_largo_m": contrato.piscina_largo_m or "",
        "piscina_ancho_m": contrato.piscina_ancho_m or "",
        "piscina_profundidad_min_m": contrato.piscina_profundidad_min_m or "",
        "piscina_profundidad_max_m": contrato.piscina_profundidad_max_m or "",
        "piscina_volumen_m3": contrato.piscina_volumen_m3 or "",
        "piscina_tipo": contrato.piscina_tipo, "piscina_uso": contrato.piscina_uso,
        "piscina_filtracion": contrato.piscina_filtracion, "piscina_desinfeccion": contrato.piscina_desinfeccion,
        "piscina_observaciones": contrato.piscina_observaciones,
    }

    if request.method == "POST":
        validacion = _validar_datos_contrato(request)

        # Edición conservadora: una edición parcial nunca debe borrar la
        # configuración económica/comercial que ya estaba guardada. Los
        # valores solo cambian cuando el formulario envía un valor explícito.
        campos_financieros_conservables = (
            "forma_pago", "forma_pago_personalizada", "periodo_dia_inicio",
            "programacion_cobro", "cobro_mes_desfase", "cobro_dia_1",
            "cobro_dia_2", "cobro_rango_desde", "cobro_rango_hasta",
            "cobro_dias_despues_cierre", "porcentaje_primer_pago",
            "programacion_cobro_personalizada", "precio_mensual",
            "valor_tecnico_mensual",
        )
        for campo in campos_financieros_conservables:
            enviado = request.POST.get(campo)
            if enviado is None or (isinstance(enviado, str) and not enviado.strip()):
                valor_actual = getattr(contrato, campo, None)
                if valor_actual not in (None, ""):
                    validacion[campo] = valor_actual

        # No destruir instantáneas fiscales históricas en contratos con datos
        # aún pendientes de consolidación o sin ficha fiscal completada.
        if contrato.cliente.facturacion_revision_pendiente or not contrato.cliente.facturacion_identificacion:
            for campo in CAMPOS_FISCALES_CLIENTE:
                validacion[campo] = getattr(contrato, campo)

        # El técnico asignado también se conserva si una edición parcial no
        # incluye ese control. Esto evita perder la base de nómina existente.
        if "tecnico_designado" not in request.POST:
            validacion["tecnico_designado"] = contrato.tecnico_designado
            validacion["tecnico_id"] = str(contrato.tecnico_designado_id or "")

        datos_formulario = {
            "cliente_id": request.POST.get("cliente", ""),
            "frecuencia": validacion["frecuencia"],
            "frecuencia_personalizada": (
                validacion["frecuencia_personalizada"]
            ),
            "forma_pago": validacion["forma_pago"],
            "forma_pago_personalizada": (
                validacion["forma_pago_personalizada"]
            ),
            **{campo: validacion.get(campo) or "" for campo in (
                "periodo_dia_inicio", "programacion_cobro", "cobro_mes_desfase", "cobro_dia_1", "cobro_dia_2",
                "cobro_rango_desde", "cobro_rango_hasta", "cobro_dias_despues_cierre", "porcentaje_primer_pago",
                "programacion_cobro_personalizada", "momento_facturacion", "facturacion_dia", "facturacion_dias_antes",
                "notificacion_factura_dias_antes", "observaciones_facturacion")},
            "requiere_factura": validacion["requiere_factura"],
            "notificar_facturacion": validacion["notificar_facturacion"],
            "aplica_iva": validacion["aplica_iva"],
            "precio_mensual": request.POST.get("precio_mensual", ""),
            "valor_tecnico_mensual": request.POST.get("valor_tecnico_mensual", ""),
            "fecha_inicio": request.POST.get(
                "fecha_inicio",
                "",
            ),
            "vigencia_meses": request.POST.get("vigencia_meses", ""),
            "aviso_vencimiento_dias": request.POST.get("aviso_vencimiento_dias", "30"),
            "activo": validacion["activo"],
            "generacion_automatica": validacion["generacion_automatica"],
            "tecnico_id": validacion["tecnico_id"],
            "dias_visita": validacion["dias_visita"],
            "quimicos_proveedor": validacion["quimicos_proveedor"],
            "quimicos_almacenamiento": validacion["quimicos_almacenamiento"],
            "responsable_reposicion_id": validacion["responsable_reposicion_id"],
            "tipo_horario_visita": validacion["tipo_horario_visita"],
            "hora_visita_fija": validacion["hora_visita_fija"] or "",
            "ventana_visita_desde": validacion["ventana_visita_desde"] or "",
            "ventana_visita_hasta": validacion["ventana_visita_hasta"] or "",
            "duracion_estimada_minutos": validacion["duracion_estimada_minutos"],
            "prioridad_visita": validacion["prioridad_visita"],
            **{campo: request.POST.get(campo, "") for campo in ("ciudad_ref","ciudad","sector_urbanizacion","direccion","enlace_google_maps","latitud","longitud")},
            **{campo: request.POST.get(campo, "") for campo in ("piscina_largo_m","piscina_ancho_m","piscina_profundidad_min_m","piscina_profundidad_max_m","piscina_volumen_m3","piscina_tipo","piscina_uso","piscina_filtracion","piscina_desinfeccion","piscina_observaciones")},
        }

        if validacion["errores"]:
            for error in validacion["errores"]:
                messages.error(request, error)
        else:
            contrato.cliente = validacion["cliente"]
            contrato.frecuencia = validacion["frecuencia"]
            contrato.frecuencia_personalizada = (
                validacion["frecuencia_personalizada"]
            )
            contrato.forma_pago = validacion["forma_pago"]
            contrato.forma_pago_personalizada = (
                validacion["forma_pago_personalizada"]
            )
            for campo in (
                "periodo_dia_inicio", "programacion_cobro", "cobro_mes_desfase", "cobro_dia_1", "cobro_dia_2",
                "cobro_rango_desde", "cobro_rango_hasta", "cobro_dias_despues_cierre", "porcentaje_primer_pago",
                "programacion_cobro_personalizada", "requiere_factura", "momento_facturacion", "facturacion_dia",
                "facturacion_dias_antes", "notificar_facturacion", "notificacion_factura_dias_antes",
                "observaciones_facturacion", "facturacion_tipo_identificacion", "facturacion_identificacion",
                "facturacion_razon_social", "facturacion_direccion", "facturacion_telefono", "facturacion_correo"):
                setattr(contrato, campo, validacion[campo])
            contrato.precio_mensual = validacion["precio_mensual"]
            contrato.aplica_iva = validacion["aplica_iva"]
            contrato.valor_tecnico_mensual = validacion["valor_tecnico_mensual"]
            contrato.fecha_inicio = validacion["fecha_inicio"]
            contrato.vigencia_meses = validacion["vigencia_meses"]
            contrato.aviso_vencimiento_dias = validacion["aviso_vencimiento_dias"]
            contrato.activo = validacion["activo"]
            contrato.tecnico_designado = validacion["tecnico_designado"]
            contrato.dias_visita = validacion["dias_visita"]
            contrato.generacion_automatica = validacion["generacion_automatica"]
            contrato.quimicos_proveedor = validacion["quimicos_proveedor"]
            contrato.quimicos_almacenamiento = validacion["quimicos_almacenamiento"]
            contrato.responsable_reposicion = validacion["responsable_reposicion"]
            contrato.tipo_horario_visita = validacion["tipo_horario_visita"]
            contrato.hora_visita_fija = validacion["hora_visita_fija"]
            contrato.ventana_visita_desde = validacion["ventana_visita_desde"]
            contrato.ventana_visita_hasta = validacion["ventana_visita_hasta"]
            contrato.duracion_estimada_minutos = validacion["duracion_estimada_minutos"]
            contrato.prioridad_visita = validacion["prioridad_visita"]
            _aplicar_ubicacion_contrato(contrato, request, validacion["cliente"])
            _aplicar_ficha_tecnica_contrato(contrato, request)
            # Una edición administrativa se registra como una actualización del
            # contrato. Los procesos automáticos que guarden el contrato no
            # modifican estos campos de trazabilidad.
            contrato.ultima_actualizacion = timezone.now()
            contrato.actualizado_por = request.user
            contrato.save()

            if contrato.activo and contrato.generacion_automatica:
                resultado_programacion = generar_mantenimientos_contrato(
                    contrato,
                    reconciliar=True,
                )
            else:
                eliminados = cancelar_programacion_futura(contrato)
                resultado_programacion = {"creados": 0, "eliminados": eliminados}

            _registrar_actividad(
                user=request.user,
                titulo="Contrato actualizado",
                descripcion=(
                    f"{request.user.username} actualizó el contrato "
                    f"de {contrato.cliente}."
                ),
                url=f"/dashboard/contratos/{contrato.pk}/",
            )

            messages.success(
                request,
                "Contrato actualizado correctamente. La programación futura fue sincronizada.",
            )
            return redirect(
                f"/dashboard/contratos/{contrato.pk}/"
            )

    return render(
        request,
        "dashboard/contrato_form.html",
        {
            "modo": "editar",
            "contrato": contrato,
            "clientes": clientes,
            "frecuencias": Contrato.FRECUENCIA_CHOICES,
            "formas_pago": Contrato.FORMA_PAGO_CHOICES,
            "programaciones_cobro": Contrato.PROGRAMACION_COBRO_CHOICES,
            "momentos_facturacion": Contrato.MOMENTO_FACTURACION_CHOICES,
            "quimicos_proveedores": Contrato.QUIMICOS_PROVEEDOR_CHOICES,
            "quimicos_almacenamientos": Contrato.QUIMICOS_ALMACENAMIENTO_CHOICES,
            "horarios_visita": Contrato.HORARIO_VISITA_CHOICES,
            "prioridades_visita": Contrato.PRIORIDAD_VISITA_CHOICES,
            "ciudades": Ciudad.objects.filter(activa=True),
            "trabajadores": trabajadores,
            "dias_semana": DIAS_SEMANA.items(),
            "dias_mes": range(1, 32),
            "datos_formulario": datos_formulario,
            "es_admin": True,
        },
    )


@login_required
def contrato_detalle_view(request, pk):
    if not es_admin(request.user):
        return render(
            request,
            "dashboard/no_autorizado.html",
            status=403,
        )

    contrato = get_object_or_404(
        Contrato.objects.select_related("cliente", "tecnico_designado__user"),
        pk=pk,
    )

    mantenimientos = (
        Mantenimiento.objects
        .filter(contrato=contrato)
        .select_related("cliente", "contrato")
        .prefetch_related("trabajadores")
        .order_by("-fecha", "-id")
    )

    total_mantenimientos = mantenimientos.count()
    total_realizados = mantenimientos.filter(
        estado="realizado"
    ).count()
    total_pendientes = mantenimientos.filter(
        estado="pendiente"
    ).count()
    total_atrasados = mantenimientos.filter(
        estado="pendiente",
        fecha__lt=timezone.localdate(),
    ).count()

    mantenimientos_recientes = mantenimientos[:10]

    facturas = (
        Factura.objects
        .filter(contrato=contrato)
        .order_by("-periodo_anio", "-periodo_mes", "-id")[:10]
    )

    hoy_finanzas = timezone.localdate()
    facturas_contrato = list(
        Factura.objects.filter(contrato=contrato)
        .exclude(estado=Factura.ESTADO_ANULADA)
        .prefetch_related("pagos")
    )
    facturas_exigibles = [
        f for f in facturas_contrato
        if f.fecha_real_cobro and f.fecha_real_cobro <= hoy_finanzas
    ]
    total_facturado = sum((f.total_cobro for f in facturas_exigibles), Decimal("0.00"))
    total_pagado = sum((f.monto_pagado for f in facturas_contrato), Decimal("0.00"))
    total_pendiente = sum(
        (f.saldo for f in facturas_exigibles if f.saldo > 0),
        Decimal("0.00"),
    )

    mantenimientos_futuros = mantenimientos.filter(
        estado="pendiente",
        fecha__gte=timezone.localdate(),
    ).count()
    proximo_mantenimiento = mantenimientos.filter(
        estado="pendiente",
        fecha__gte=timezone.localdate(),
    ).order_by("fecha").first()

    hoy = timezone.localdate()
    calendario_cobros = contrato.calendario_cobros(hoy.year, hoy.month)
    periodo_inicio, periodo_fin = contrato.periodo_servicio(hoy.year, hoy.month)
    fecha_facturacion_programada = contrato.fecha_programada_facturacion(hoy.year, hoy.month)

    inventario_contrato = list(
        InventarioContrato.objects.filter(contrato=contrato)
        .select_related("insumo")
        .order_by("insumo__nombre")
    )
    for fila in inventario_contrato:
        fila.valor_estimado = (Decimal(fila.stock_estimado or 0) * Decimal(fila.insumo.costo or 0)).quantize(Decimal("0.01"))
    movimientos_inventario_contrato = list(
        MovimientoInventario.objects.filter(contrato=contrato)
        .select_related("insumo", "trabajador__user")
        .order_by("-creado_en", "-id")[:30]
    )
    valor_inventario_contrato = sum((x.valor_estimado for x in inventario_contrato), Decimal("0.00"))
    inventario_critico_contrato = sum(1 for x in inventario_contrato if x.estado_stock in {"critico", "agotado"})
    proxima_reposicion_dias = min((x.dias_hasta_minimo for x in inventario_contrato if x.dias_hasta_minimo is not None), default=None)
    insumos_inventario = Insumo.objects.filter(activo=True, puede_mantenimiento=True).order_by("nombre")
    trabajadores_reposicion = (
        Trabajador.objects.filter(activo=True)
        .select_related("user")
        .order_by("user__first_name", "user__last_name", "user__username")
    )

    return render(
        request,
        "dashboard/contrato_detalle.html",
        {
            "contrato": contrato,
            "mantenimientos_recientes": mantenimientos_recientes,
            "facturas": facturas,
            "total_mantenimientos": total_mantenimientos,
            "total_realizados": total_realizados,
            "total_pendientes": total_pendientes,
            "total_atrasados": total_atrasados,
            "total_facturado": total_facturado,
            "total_pagado": total_pagado,
            "total_pendiente": total_pendiente,
            "margen_bruto_contrato": (Decimal(contrato.precio_mensual or 0) - Decimal(contrato.valor_tecnico_mensual or 0)),
            "mantenimientos_futuros": mantenimientos_futuros,
            "proximo_mantenimiento": proximo_mantenimiento,
            "periodo_inicio_actual": periodo_inicio,
            "periodo_fin_actual": periodo_fin,
            "calendario_cobros": calendario_cobros,
            "fecha_facturacion_programada": fecha_facturacion_programada,
            "inventario_contrato": inventario_contrato,
            "movimientos_inventario_contrato": movimientos_inventario_contrato,
            "valor_inventario_contrato": valor_inventario_contrato,
            "inventario_critico_contrato": inventario_critico_contrato,
            "proxima_reposicion_dias": proxima_reposicion_dias,
            "insumos_inventario": insumos_inventario,
            "trabajadores_reposicion": trabajadores_reposicion,
            "promociones_contrato": contrato.promociones.all()[:12],
            "renovaciones_contrato": contrato.renovaciones.select_related("registrada_por").all()[:12],
            "es_admin": True,
        },
    )



@login_required
def contrato_responsable_reposicion_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    if request.method != "POST":
        return redirect("contrato_detalle", pk=pk)

    contrato = get_object_or_404(Contrato, pk=pk)
    trabajador_id = (request.POST.get("responsable_reposicion") or "").strip()
    responsable = None
    if trabajador_id:
        responsable = Trabajador.objects.filter(pk=trabajador_id, activo=True).select_related("user").first()
        if responsable is None:
            messages.error(request, "El trabajador seleccionado no existe o está inactivo.")
            return redirect("inventario_contrato_trabajador", pk=pk)

    contrato.responsable_reposicion = responsable
    contrato.save(update_fields=["responsable_reposicion"])
    if responsable:
        messages.success(request, f"Responsable de reposición actualizado a {responsable}.")
    else:
        messages.success(request, "Responsable específico retirado. Se utilizará el técnico designado como respaldo.")
    return redirect("inventario_contrato_trabajador", pk=pk)


@login_required
def contrato_promocion_nueva_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    contrato = get_object_or_404(Contrato.objects.select_related("cliente"), pk=pk)
    hoy = timezone.localdate()
    datos = {
        "nombre": "", "motivo": "", "tipo": "porcentaje", "valor": "",
        "anio_inicio": hoy.year, "mes_inicio": hoy.month, "anio_fin": hoy.year, "mes_fin": hoy.month,
    }
    if request.method == "POST":
        datos = {k: (request.POST.get(k) or "").strip() for k in datos}
        errores = []
        try:
            ai, mi, af, mf = int(datos["anio_inicio"]), int(datos["mes_inicio"]), int(datos["anio_fin"]), int(datos["mes_fin"])
            if not (1 <= mi <= 12 and 1 <= mf <= 12 and ai * 100 + mi <= af * 100 + mf): raise ValueError
        except (TypeError, ValueError):
            errores.append("El periodo de vigencia no es válido."); ai=af=hoy.year; mi=mf=hoy.month
        tipo = datos["tipo"]
        if tipo not in dict(PromocionContrato.TIPO_CHOICES): errores.append("Selecciona un tipo de promoción válido.")
        try: valor = Decimal((datos["valor"] or "0").replace(",", "."))
        except Exception: valor = Decimal("0"); errores.append("El valor de la promoción no es válido.")
        if tipo == "porcentaje" and not (Decimal("0") < valor <= Decimal("100")): errores.append("El porcentaje debe ser mayor que 0 y máximo 100%.")
        if tipo in {"valor_fijo", "valor_especial"} and valor < 0: errores.append("El valor no puede ser negativo.")
        if not datos["nombre"]: errores.append("Escribe un nombre para identificar la promoción.")
        if not datos["motivo"]: errores.append("El motivo es obligatorio para conservar el historial.")
        periodos = []
        if not errores:
            from finanzas.cuentas_por_cobrar import promocion_para_periodo
            from types import SimpleNamespace
            propuesta = SimpleNamespace(tipo=tipo, valor=valor)
            propuesta.calcular = lambda base: PromocionContrato(tipo=tipo, valor=valor).calcular(base)
            actual = ai * 12 + mi - 1
            ultimo = af * 12 + mf - 1
            if ultimo - actual > 23:
                errores.append("Por seguridad, selecciona un máximo de 24 períodos.")
            else:
                for n in range(actual, ultimo + 1):
                    anio, mes = divmod(n, 12); mes += 1
                    anterior = promocion_para_periodo(contrato, anio, mes)
                    if anterior:
                        errores.append(f"El período {mes:02d}/{anio} ya tiene la promoción '{anterior.nombre}'.")
                    cuotas = contrato.calendario_cobros(anio, mes)
                    calculo = propuesta.calcular(contrato.precio_mensual)
                    for cuota in cuotas:
                        factura = Factura.objects.filter(contrato=contrato, periodo_anio=anio, periodo_mes=mes, cuota_numero=cuota['cuota_numero']).exclude(estado=Factura.ESTADO_ANULADA).first()
                        proporcion = cuota['valor'] / Decimal(contrato.precio_mensual or 1)
                        neto = (calculo['total'] * proporcion).quantize(Decimal('0.01'))
                        total = contrato.desglose_valor(neto)['total']
                        if factura and factura.monto_pagado > total:
                            errores.append(f"La factura del período {mes:02d}/{anio}, cuota {cuota['cuota_numero']}, tiene pagos incompatibles con el descuento.")
                        periodos.append({'anio': anio, 'mes': mes, 'cuota': cuota['cuota_numero'], 'original': cuota['valor'], 'nuevo': total, 'factura': factura.pk if factura else None, 'pagado': factura.monto_pagado if factura else Decimal('0')})
        if not errores and request.POST.get('accion') != 'confirmar':
            return render(request, "dashboard/contrato_promocion_form.html", {"contrato": contrato, "datos": datos, "tipos": PromocionContrato.TIPO_CHOICES, "es_admin": True, "periodos": periodos, "previsualizacion": True})
        if not errores and request.POST.get('accion') == 'confirmar':
            with transaction.atomic():
                promo = PromocionContrato.objects.create(contrato=contrato, nombre=datos["nombre"], motivo=datos["motivo"], tipo=tipo, valor=valor, anio_inicio=ai, mes_inicio=mi, anio_fin=af, mes_fin=mf, creado_por=request.user)
                # Ajustar cuentas ya generadas dentro de la vigencia solo si todavía no tienen pagos.
                facturas = Factura.objects.filter(contrato=contrato).prefetch_related("items", "pagos")
                actualizadas = 0
                for factura in facturas:
                    clave = factura.periodo_anio * 100 + factura.periodo_mes
                    if not (promo.periodo_inicio_clave <= clave <= promo.periodo_fin_clave) or factura.estado == Factura.ESTADO_ANULADA:
                        continue
                    calc = promo.calcular(contrato.precio_mensual)
                    # Distribuir por cuota respetando 50/50 u otras configuraciones.
                    cuotas = contrato.calendario_cobros(factura.periodo_anio, factura.periodo_mes)
                    cuota = next((x for x in cuotas if x["cuota_numero"] == factura.cuota_numero), None)
                    if not cuota: continue
                    proporcion = cuota["valor"] / Decimal(contrato.precio_mensual or 1)
                    nuevo_neto = (calc["total"] * proporcion).quantize(Decimal("0.01"))
                    desglose = contrato.desglose_valor(nuevo_neto)
                    pagado_actual = factura.monto_pagado
                    # La comparación debe hacerse contra el total real, IVA incluido.
                    if pagado_actual > desglose["total"]:
                        continue
                    factura.valor_contractual = cuota["valor"]
                    factura.descuento_promocion = max(cuota["valor"] - nuevo_neto, Decimal("0.00"))
                    factura.promocion = promo
                    factura.promocion_nombre = promo.nombre
                    factura.subtotal = desglose["base"]
                    factura.impuesto = desglose["impuesto"]
                    factura.total = desglose["total"]
                    factura.estado = Factura.ESTADO_PROMOCION if desglose["total"] == 0 else Factura.ESTADO_PENDIENTE
                    factura.save()
                    item = factura.items.first()
                    if item:
                        item.precio_unitario = desglose["base"]
                        item.subtotal = desglose["base"]
                        item.save(update_fields=["precio_unitario", "subtotal"])
                    factura.sincronizar_estado()
                    actualizadas += 1
            messages.success(request, f"Promoción aplicada correctamente. {actualizadas} cuenta(s) ya generada(s) fueron actualizadas.")
            return redirect("contrato_detalle", pk=contrato.pk)
        for error in errores: messages.error(request, error)
    return render(request, "dashboard/contrato_promocion_form.html", {"contrato": contrato, "datos": datos, "tipos": PromocionContrato.TIPO_CHOICES, "es_admin": True})


@login_required
@require_http_methods(["POST"])
def contrato_promocion_desactivar_view(request, pk, promocion_id):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    with transaction.atomic():
        contrato = get_object_or_404(Contrato, pk=pk)
        promo = get_object_or_404(PromocionContrato.objects.select_for_update(), pk=promocion_id, contrato=contrato)
        hoy = timezone.localdate()
        if not promo.activa:
            messages.info(request, "Esta promoción ya está inactiva.")
        elif promo.periodo_inicio_clave <= hoy.year * 100 + hoy.month:
            messages.error(request, "No se puede retirar una promoción que ya comenzó o corresponde al mes actual.")
        elif Factura.objects.filter(promocion=promo).exists():
            messages.error(request, "No se puede retirar esta promoción porque ya está vinculada a facturas. No se alteró ningún cobro.")
        else:
            promo.activa = False
            promo.save(update_fields=["activa"])
            messages.success(request, "Promoción futura desactivada. Se conservó el historial.")
    return redirect("contrato_detalle", pk=pk)


@login_required
def inventario_contrato_trabajador_view(request, pk):
    contrato = get_object_or_404(
        Contrato.objects.select_related("cliente", "tecnico_designado__user", "responsable_reposicion__user"),
        pk=pk,
    )
    usuario_admin = es_admin(request.user)
    trabajador = getattr(request.user, "trabajador", None) if es_trabajador(request.user) else None
    if not usuario_admin:
        permitido = bool(
            trabajador and (
                contrato.responsable_reposicion_id == trabajador.id
                or (contrato.responsable_reposicion_id is None and contrato.tecnico_designado_id == trabajador.id)
                or Mantenimiento.objects.filter(contrato=contrato, trabajadores=trabajador, estado="pendiente").exists()
            )
        )
        if not permitido:
            return render(request, "dashboard/no_autorizado.html", status=403)
    if contrato.quimicos_proveedor != "jvaqua" or contrato.quimicos_almacenamiento != "contrato":
        messages.info(request, "Este contrato no utiliza inventario en sitio.")
        return redirect("inicio" if usuario_admin else "home")

    stocks = list(InventarioContrato.objects.filter(contrato=contrato).select_related("insumo").order_by("insumo__nombre"))
    movimientos = MovimientoInventario.objects.filter(contrato=contrato).select_related("insumo", "trabajador__user", "usuario").order_by("-creado_en")[:40]
    contexto = {
        "contrato": contrato,
        "stocks": stocks,
        "movimientos": movimientos,
        "es_admin": usuario_admin,
        "base_template": "dashboard/base_admin.html" if usuario_admin else "dashboard/base_trabajador.html",
    }
    if usuario_admin:
        contexto["insumos_disponibles"] = Insumo.objects.filter(activo=True).order_by("nombre")
        contexto["trabajadores_reposicion"] = Trabajador.objects.filter(activo=True).select_related("user").order_by("user__first_name", "user__last_name", "user__username")
    return render(request, "dashboard/inventario_contrato_trabajador.html", contexto)


@login_required
@require_http_methods(["POST"])
def contrato_inventario_configurar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    contrato = get_object_or_404(Contrato, pk=pk)
    if contrato.quimicos_proveedor != "jvaqua" or contrato.quimicos_almacenamiento != "contrato":
        messages.error(request, "Este contrato no utiliza inventario en sitio.")
        return redirect(f"/dashboard/contratos/{contrato.pk}/")
    insumo = get_object_or_404(Insumo, pk=request.POST.get("insumo_id"), activo=True)
    try:
        minimo = Decimal((request.POST.get("stock_minimo") or "0").replace(",", "."))
        consumo = Decimal((request.POST.get("consumo_diario_estimado") or "0").replace(",", "."))
        if minimo < 0 or consumo < 0:
            raise ValueError
    except Exception:
        messages.error(request, "Revisa el stock mínimo y el consumo diario estimado.")
        return redirect("inventario_contrato_trabajador", pk=contrato.pk)
    inv, creado = InventarioContrato.objects.get_or_create(contrato=contrato, insumo=insumo)
    if not creado:
        # Cierra el período anterior con la tasa antigua para no recalcular
        # retroactivamente días pasados usando el nuevo consumo diario.
        from inventario.services import _materializar_estimado_contrato
        _materializar_estimado_contrato(inv, hoy=timezone.localdate(), usuario=request.user)
        inv.refresh_from_db()
    inv.stock_minimo = minimo
    inv.consumo_diario_estimado = consumo
    inv.save(update_fields=["stock_minimo", "consumo_diario_estimado", "actualizado_en"])
    _registrar_actividad(
        user=request.user,
        titulo="Inventario de contrato configurado",
        descripcion=f"{request.user.username} configuró {insumo.nombre} para {contrato.cliente}.",
        url=f"/dashboard/contratos/{contrato.pk}/#inventario-sitio",
    )
    messages.success(request, "Producto configurado en el inventario del contrato.")
    return redirect("inventario_contrato_trabajador", pk=contrato.pk)


@login_required
@require_http_methods(["POST"])
def contrato_inventario_eliminar_view(request, pk, inventario_id):
    """Retira un producto de la configuración activa del inventario en sitio sin borrar su historial."""
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    contrato = get_object_or_404(Contrato.objects.select_related("cliente"), pk=pk)
    inv = get_object_or_404(InventarioContrato.objects.select_related("insumo"), pk=inventario_id, contrato=contrato)

    # Cierra la estimación pendiente con la tasa vigente antes de retirar la configuración.
    from inventario.services import _materializar_estimado_contrato
    _materializar_estimado_contrato(inv, hoy=timezone.localdate(), usuario=request.user)
    inv.refresh_from_db()
    nombre_insumo = inv.insumo.nombre
    existencia_final = inv.stock_estimado
    unidad = inv.insumo.unidad_corta
    inv.delete()

    _registrar_actividad(
        user=request.user,
        titulo="Producto retirado del inventario en sitio",
        descripcion=(
            f"{request.user.username} retiró {nombre_insumo} del inventario activo de {contrato.cliente}. "
            f"Existencia estimada al retirar: {existencia_final:.3f} {unidad}. El historial logístico se conserva."
        ),
        url=f"/dashboard/mi-inventario/contrato/{contrato.pk}/",
    )
    messages.success(
        request,
        f"{nombre_insumo} fue retirado del inventario en sitio. Ya no generará alertas de stock ni reposición; el historial anterior se conserva.",
    )
    return redirect("inventario_contrato_trabajador", pk=contrato.pk)


@login_required
@require_http_methods(["POST"])
def contrato_inventario_reponer_view(request, pk):
    if not es_admin(request.user) and not es_trabajador(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    contrato = get_object_or_404(Contrato.objects.select_related("tecnico_designado__user", "responsable_reposicion__user"), pk=pk)
    trabajador = None
    if es_trabajador(request.user):
        trabajador = getattr(request.user, "trabajador", None)
        responsable = contrato.responsable_reposicion or contrato.tecnico_designado
        if responsable and trabajador and responsable.pk != trabajador.pk and not Mantenimiento.objects.filter(contrato=contrato, trabajadores=trabajador).exists():
            return render(request, "dashboard/no_autorizado.html", status=403)
    insumo = get_object_or_404(Insumo, pk=request.POST.get("insumo_id"), activo=True)
    unidad = request.POST.get("unidad") or "base"
    try:
        cantidad = convertir_a_base(insumo, request.POST.get("cantidad"), unidad)
        movimiento = reponer_contrato(
            contrato=contrato, insumo=insumo, cantidad_base=cantidad,
            usuario=request.user, trabajador=trabajador,
            observacion=(request.POST.get("observacion") or "").strip(),
        )
    except (ValueError, InventarioContrato.DoesNotExist) as exc:
        messages.error(request, str(exc))
        return redirect("inventario_contrato_trabajador", pk=contrato.pk)
    _registrar_actividad(
        user=request.user, titulo="Reposición en sitio",
        descripcion=f"{request.user.username} llevó {cantidad} {insumo.unidad_corta} de {insumo.nombre} a {contrato.cliente}.",
        url=f"/dashboard/contratos/{contrato.pk}/#inventario-sitio",
    )
    messages.success(request, "Reposición registrada. Se descontó automáticamente de la bodega general.")
    return redirect("inventario_contrato_trabajador", pk=contrato.pk)


@login_required
@require_http_methods(["POST"])
def contrato_inventario_ajustar_view(request, pk, inventario_id):
    contrato = get_object_or_404(Contrato, pk=pk)
    inv = get_object_or_404(InventarioContrato.objects.select_related("insumo"), pk=inventario_id, contrato=contrato)
    trabajador = getattr(request.user, "trabajador", None) if es_trabajador(request.user) else None
    if not es_admin(request.user):
        responsable = contrato.responsable_reposicion or contrato.tecnico_designado
        permitido = bool(trabajador and (not responsable or responsable.pk == trabajador.pk or Mantenimiento.objects.filter(contrato=contrato, trabajadores=trabajador, estado="pendiente").exists()))
        if not permitido:
            return render(request, "dashboard/no_autorizado.html", status=403)
    try:
        ajustar_inventario_contrato(
            contrato=contrato, insumo=inv.insumo,
            nueva_existencia=request.POST.get("nueva_existencia"),
            usuario=request.user, trabajador=trabajador,
            observacion=(request.POST.get("observacion") or "Verificación física").strip(),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("inventario_contrato_trabajador", pk=contrato.pk)
    messages.success(request, "Existencia física del contrato actualizada y registrada en Kardex.")
    return redirect("inventario_contrato_trabajador", pk=contrato.pk)

@login_required
@require_http_methods(["POST"])
def contrato_regenerar_programacion_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    contrato = get_object_or_404(
        Contrato.objects.select_related("cliente", "tecnico_designado"),
        pk=pk,
    )
    resultado = generar_mantenimientos_contrato(contrato, reconciliar=True)
    errores = resultado.get("errores") or []
    if errores:
        for error in errores:
            messages.error(request, error)
    else:
        messages.success(
            request,
            f"Programación actualizada: {resultado['creados']} mantenimientos creados.",
        )
    return redirect(f"/dashboard/contratos/{contrato.pk}/")


@login_required
@require_http_methods(["GET", "POST"])
def contrato_reactivar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    contrato = get_object_or_404(
        Contrato.objects.select_related("cliente", "tecnico_designado__user"),
        pk=pk,
    )
    if contrato.activo:
        messages.info(request, "Este contrato ya se encuentra activo.")
        return redirect(f"/dashboard/contratos/{contrato.pk}/")

    trabajadores = (
        Trabajador.objects.filter(activo=True)
        .select_related("user")
        .order_by("user__username")
    )

    def decimal_web(valor):
        if valor in (None, ""):
            return ""
        return format(Decimal(valor), "f")

    datos = {
        "fecha_inicio": timezone.localdate().isoformat(),
        "frecuencia": contrato.frecuencia,
        "frecuencia_personalizada": contrato.frecuencia_personalizada,
        "dias_visita": list(contrato.dias_visita or []),
        "tecnico_id": str(contrato.tecnico_designado_id or ""),
        "forma_pago": contrato.forma_pago,
        "forma_pago_personalizada": contrato.forma_pago_personalizada,
        "periodo_dia_inicio": contrato.periodo_dia_inicio or timezone.localdate().day,
        "programacion_cobro": contrato.programacion_cobro,
        "cobro_mes_desfase": contrato.cobro_mes_desfase or 0,
        "cobro_dia_1": contrato.cobro_dia_1 or "",
        "cobro_dia_2": contrato.cobro_dia_2 or "",
        "cobro_rango_desde": contrato.cobro_rango_desde or "",
        "cobro_rango_hasta": contrato.cobro_rango_hasta or "",
        "cobro_dias_despues_cierre": contrato.cobro_dias_despues_cierre or 0,
        "porcentaje_primer_pago": decimal_web(contrato.porcentaje_primer_pago),
        "programacion_cobro_personalizada": contrato.programacion_cobro_personalizada,
        "precio_mensual": decimal_web(contrato.precio_mensual),
        "valor_tecnico_mensual": decimal_web(contrato.valor_tecnico_mensual),
    }
    siguiente = (request.POST.get("next") if request.method == "POST" else request.GET.get("next")) or f"/dashboard/contratos/{contrato.pk}/"

    if request.method == "POST":
        errores = []
        fecha_inicio = parse_date((request.POST.get("fecha_inicio") or "").strip())
        frecuencia = (request.POST.get("frecuencia") or "").strip()
        frecuencia_personalizada = (request.POST.get("frecuencia_personalizada") or "").strip()
        dias_visita = normalizar_dias(request.POST.getlist("dias_visita"))
        tecnico_id = (request.POST.get("tecnico_designado") or "").strip()
        forma_pago = (request.POST.get("forma_pago") or "").strip()
        forma_pago_personalizada = (request.POST.get("forma_pago_personalizada") or "").strip()
        programacion_cobro = (request.POST.get("programacion_cobro") or "").strip()
        programacion_cobro_personalizada = (request.POST.get("programacion_cobro_personalizada") or "").strip()

        tecnico = Trabajador.objects.filter(pk=int(tecnico_id), activo=True).select_related("user").first() if tecnico_id.isdigit() else None
        if not fecha_inicio:
            errores.append("Selecciona una fecha válida para el nuevo inicio del contrato.")
        if frecuencia not in FRECUENCIAS_CONTRATO_VALIDAS:
            errores.append("Selecciona una frecuencia válida.")
        if frecuencia == "personalizado" and not frecuencia_personalizada:
            errores.append("Describe la frecuencia personalizada.")
        if forma_pago not in FORMAS_PAGO_CONTRATO_VALIDAS:
            errores.append("Selecciona una forma de pago válida.")
        if forma_pago == "personalizado" and not forma_pago_personalizada:
            errores.append("Describe la forma de pago personalizada.")
        if programacion_cobro not in PROGRAMACIONES_COBRO_VALIDAS:
            errores.append("Selecciona una programación de cobro válida.")
        if programacion_cobro == "personalizado" and not programacion_cobro_personalizada:
            errores.append("Describe la programación de cobro personalizada.")
        errores.extend(_errores_coherencia_cobro(forma_pago, programacion_cobro))
        errores.extend(validar_programacion(frecuencia, dias_visita, tecnico, automatica=contrato.generacion_automatica))

        enteros = {}
        config = [
            ("periodo_dia_inicio", 1, 31, True), ("cobro_mes_desfase", 0, 2, True),
            ("cobro_dia_1", 1, 31, programacion_cobro in {"dia_fijo", "dos_pagos"}),
            ("cobro_dia_2", 1, 31, programacion_cobro == "dos_pagos"),
            ("cobro_rango_desde", 1, 31, programacion_cobro == "rango_dias"),
            ("cobro_rango_hasta", 1, 31, programacion_cobro == "rango_dias"),
            ("cobro_dias_despues_cierre", 0, 365, programacion_cobro == "despues_cierre"),
        ]
        for nombre, minimo, maximo, obligatorio in config:
            try:
                enteros[nombre] = _entero_post(request, nombre, minimo, maximo, obligatorio)
            except (TypeError, ValueError):
                errores.append(f"Revisa el valor de {nombre.replace('_', ' ')}.")
        if enteros.get("cobro_rango_desde") and enteros.get("cobro_rango_hasta") and enteros["cobro_rango_hasta"] < enteros["cobro_rango_desde"]:
            errores.append("El último día del rango de cobro no puede ser anterior al primero.")

        try:
            porcentaje_primer_pago = Decimal((request.POST.get("porcentaje_primer_pago") or "50").replace(",", "."))
            if not Decimal("0.01") <= porcentaje_primer_pago <= Decimal("99.99"):
                raise ValueError
        except Exception:
            porcentaje_primer_pago = Decimal("50.00")
            errores.append("El porcentaje del primer pago debe estar entre 0.01 y 99.99.")
        try:
            precio_mensual = Decimal((request.POST.get("precio_mensual") or "").replace(",", "."))
            if precio_mensual <= 0:
                raise ValueError
        except Exception:
            precio_mensual = None
            errores.append("El cobro mensual debe ser mayor que cero.")
        try:
            valor_tecnico_mensual = Decimal((request.POST.get("valor_tecnico_mensual") or "0").replace(",", "."))
            if valor_tecnico_mensual < 0:
                raise ValueError
        except Exception:
            valor_tecnico_mensual = Decimal("0.00")
            errores.append("El pago mensual al técnico debe ser cero o mayor.")
        if valor_tecnico_mensual and not tecnico:
            errores.append("Selecciona un técnico para asignarle un pago mensual.")

        datos = {
            "fecha_inicio": request.POST.get("fecha_inicio", ""),
            "frecuencia": frecuencia, "frecuencia_personalizada": frecuencia_personalizada,
            "dias_visita": dias_visita, "tecnico_id": tecnico_id,
            "forma_pago": forma_pago, "forma_pago_personalizada": forma_pago_personalizada,
            "periodo_dia_inicio": request.POST.get("periodo_dia_inicio", ""),
            "programacion_cobro": programacion_cobro, "cobro_mes_desfase": request.POST.get("cobro_mes_desfase", "0"),
            "cobro_dia_1": request.POST.get("cobro_dia_1", ""), "cobro_dia_2": request.POST.get("cobro_dia_2", ""),
            "cobro_rango_desde": request.POST.get("cobro_rango_desde", ""), "cobro_rango_hasta": request.POST.get("cobro_rango_hasta", ""),
            "cobro_dias_despues_cierre": request.POST.get("cobro_dias_despues_cierre", "0"),
            "porcentaje_primer_pago": request.POST.get("porcentaje_primer_pago", "50.00"),
            "programacion_cobro_personalizada": programacion_cobro_personalizada,
            "precio_mensual": request.POST.get("precio_mensual", ""),
            "valor_tecnico_mensual": request.POST.get("valor_tecnico_mensual", ""),
        }

        if errores:
            for error in errores:
                messages.error(request, error)
        else:
            fecha_baja_anterior = contrato.fecha_baja
            motivo_baja_anterior = contrato.motivo_baja
            fecha_inicio_anterior = contrato.fecha_inicio
            with transaction.atomic():
                contrato.fecha_inicio = fecha_inicio
                contrato.frecuencia = frecuencia
                contrato.frecuencia_personalizada = frecuencia_personalizada
                contrato.dias_visita = dias_visita
                contrato.tecnico_designado = tecnico
                contrato.forma_pago = forma_pago
                contrato.forma_pago_personalizada = forma_pago_personalizada
                contrato.periodo_dia_inicio = enteros["periodo_dia_inicio"]
                contrato.programacion_cobro = programacion_cobro
                contrato.cobro_mes_desfase = enteros["cobro_mes_desfase"] or 0
                contrato.cobro_dia_1 = enteros["cobro_dia_1"]
                contrato.cobro_dia_2 = enteros["cobro_dia_2"]
                contrato.cobro_rango_desde = enteros["cobro_rango_desde"]
                contrato.cobro_rango_hasta = enteros["cobro_rango_hasta"]
                contrato.cobro_dias_despues_cierre = enteros["cobro_dias_despues_cierre"] or 0
                contrato.porcentaje_primer_pago = porcentaje_primer_pago
                contrato.programacion_cobro_personalizada = programacion_cobro_personalizada
                contrato.precio_mensual = precio_mensual
                contrato.valor_tecnico_mensual = valor_tecnico_mensual
                contrato.activo = True
                contrato.fecha_baja = None
                contrato.motivo_baja = ""
                contrato.motivo_baja_detalle = ""
                contrato.programado_hasta = None
                contrato.save()

                ReactivacionContrato.objects.create(
                    contrato=contrato, fecha_reactivacion=timezone.localdate(), registrada_por=request.user,
                    fecha_baja_anterior=fecha_baja_anterior, motivo_baja_anterior=motivo_baja_anterior,
                    fecha_inicio_anterior=fecha_inicio_anterior, fecha_inicio=fecha_inicio, frecuencia=frecuencia, frecuencia_personalizada=frecuencia_personalizada,
                    dias_visita=dias_visita, tecnico_designado=tecnico, forma_pago=forma_pago,
                    forma_pago_personalizada=forma_pago_personalizada, periodo_dia_inicio=enteros["periodo_dia_inicio"],
                    programacion_cobro=programacion_cobro, cobro_mes_desfase=enteros["cobro_mes_desfase"] or 0,
                    cobro_dia_1=enteros["cobro_dia_1"], cobro_dia_2=enteros["cobro_dia_2"],
                    cobro_rango_desde=enteros["cobro_rango_desde"], cobro_rango_hasta=enteros["cobro_rango_hasta"],
                    cobro_dias_despues_cierre=enteros["cobro_dias_despues_cierre"] or 0,
                    porcentaje_primer_pago=porcentaje_primer_pago,
                    programacion_cobro_personalizada=programacion_cobro_personalizada,
                    precio_mensual=precio_mensual, valor_tecnico_mensual=valor_tecnico_mensual,
                )

                resultado = generar_mantenimientos_contrato(contrato, desde=fecha_inicio, reconciliar=True) if contrato.generacion_automatica else {"creados": 0, "errores": []}

            errores_programacion = resultado.get("errores") or []
            if errores_programacion:
                for error in errores_programacion:
                    messages.warning(request, error)
            _registrar_actividad(
                user=request.user, titulo="Contrato recuperado",
                descripcion=f"{request.user.username} reactivó el contrato de {contrato.cliente} desde {fecha_inicio:%d/%m/%Y}.",
                url=f"/dashboard/contratos/{contrato.pk}/",
            )
            messages.success(request, f"Contrato reactivado correctamente. Se generaron {resultado.get('creados', 0)} mantenimientos futuros.")
            if not url_has_allowed_host_and_scheme(siguiente, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
                siguiente = f"/dashboard/contratos/{contrato.pk}/"
            return redirect(siguiente)

    return render(request, "dashboard/contrato_reactivar.html", {
        "contrato": contrato, "trabajadores": trabajadores, "frecuencias": Contrato.FRECUENCIA_CHOICES,
        "formas_pago": Contrato.FORMA_PAGO_CHOICES, "programaciones_cobro": Contrato.PROGRAMACION_COBRO_CHOICES,
        "dias_semana": DIAS_SEMANA.items(), "datos": datos, "next": siguiente, "es_admin": True,
    })


@login_required
@require_http_methods(["POST"])
def contrato_renovar_view(request, pk):
    if not es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)

    contrato = get_object_or_404(
        Contrato.objects.select_related("cliente", "tecnico_designado"),
        pk=pk,
    )
    try:
        meses = int(request.POST.get("vigencia_meses") or contrato.vigencia_meses or 12)
        if not 1 <= meses <= 120:
            raise ValueError
    except (TypeError, ValueError):
        messages.error(request, "Selecciona una vigencia válida para la renovación.")
        return redirect("contrato_detalle", pk=contrato.pk)

    hoy = timezone.localdate()
    inicio_anterior = contrato.fecha_inicio
    fin_anterior = contrato.fecha_fin_contrato

    # Si existe un ciclo vigente/vencido, el siguiente inicia al día siguiente.
    # Si el contrato era indefinido, inicia hoy manteniendo el historial original.
    nuevo_inicio = (
        fin_anterior + timedelta(days=1)
        if fin_anterior
        else max(hoy, contrato.fecha_inicio)
    )

    with transaction.atomic():
        contrato.fecha_inicio = nuevo_inicio
        contrato.vigencia_meses = meses
        contrato.activo = True
        contrato.fecha_baja = None
        contrato.motivo_baja = ""
        contrato.motivo_baja_detalle = ""
        contrato.programado_hasta = None
        contrato.save()

        RenovacionContrato.objects.create(
            contrato=contrato,
            registrada_por=request.user,
            fecha_renovacion=hoy,
            inicio_anterior=inicio_anterior,
            fin_anterior=fin_anterior,
            nuevo_inicio=contrato.fecha_inicio,
            nuevo_fin=contrato.fecha_fin_contrato,
            vigencia_meses=meses,
            observaciones=(request.POST.get("observaciones") or "").strip()[:250],
        )

        if contrato.generacion_automatica:
            resultado = generar_mantenimientos_contrato(
                contrato,
                desde=contrato.fecha_inicio,
                reconciliar=True,
            )
        else:
            resultado = {"creados": 0, "errores": []}

    _registrar_actividad(
        user=request.user,
        titulo="Contrato renovado",
        descripcion=(
            f"{request.user.username} renovó el contrato de {contrato.cliente} "
            f"por {meses} mes(es), desde {contrato.fecha_inicio:%d/%m/%Y}."
        ),
        url=f"/dashboard/contratos/{contrato.pk}/",
    )
    messages.success(
        request,
        f"Contrato renovado hasta {contrato.fecha_fin_contrato:%d/%m/%Y}. "
        f"Se programaron {resultado.get('creados', 0)} mantenimientos.",
    )
    return redirect("contrato_detalle", pk=contrato.pk)


@login_required
@require_http_methods(["POST"])
def contrato_toggle_view(request, pk):
    if not es_admin(request.user):
        return render(
            request,
            "dashboard/no_autorizado.html",
            status=403,
        )

    contrato = get_object_or_404(Contrato, pk=pk)

    if not contrato.activo:
        siguiente = request.POST.get("next", f"/dashboard/contratos/{contrato.pk}/")
        return redirect(f"/dashboard/contratos/{contrato.pk}/reactivar/?{urlencode({'next': siguiente})}")

    if contrato.activo and request.POST.get("confirmar_baja") != "1":
        return render(request, "dashboard/contrato_confirmar_baja.html", {"contrato": contrato, "motivos": Contrato.MOTIVO_BAJA_CHOICES, "next": request.POST.get("next", "")})

    contrato.activo = not contrato.activo
    if not contrato.activo:
        contrato.fecha_baja = timezone.localdate()
        contrato.motivo_baja = (request.POST.get("motivo_baja") or "no_especificado").strip()
        contrato.motivo_baja_detalle = (request.POST.get("motivo_baja_detalle") or "").strip()[:250]
        contrato.save(update_fields=["activo", "fecha_baja", "motivo_baja", "motivo_baja_detalle"])
    else:
        contrato.fecha_baja = None
        contrato.motivo_baja = ""
        contrato.motivo_baja_detalle = ""
        contrato.save(update_fields=["activo", "fecha_baja", "motivo_baja", "motivo_baja_detalle"])

    if contrato.activo and contrato.generacion_automatica:
        generar_mantenimientos_contrato(contrato, reconciliar=True)
    elif not contrato.activo:
        cancelar_programacion_futura(contrato)

    estado_texto = (
        "activado"
        if contrato.activo
        else "desactivado"
    )

    _registrar_actividad(
        user=request.user,
        titulo="Estado de contrato actualizado",
        descripcion=(
            f"{request.user.username} {estado_texto} "
            f"el contrato de {contrato.cliente}."
        ),
        url=f"/dashboard/contratos/{contrato.pk}/",
    )

    messages.success(
        request,
        f"Contrato {estado_texto} correctamente.",
    )

    return redirect(
        request.POST.get(
            "next",
            f"/dashboard/contratos/{contrato.pk}/",
        )
    )

def _dec_cotizador(valor, defecto="0"):
    try:
        return Decimal(str(valor or defecto).replace(",", "."))
    except Exception:
        return Decimal(defecto)


def _redondear_comercial_5(valor):
    """Redondea siempre hacia arriba al siguiente múltiplo de USD 5."""
    valor = Decimal(valor or 0)
    if valor <= 0:
        return Decimal("0.00")
    return ((valor / Decimal("5")).to_integral_value(rounding=ROUND_CEILING) * Decimal("5")).quantize(Decimal("0.00"))


def _filtro_tipo_piscina(tipo):
    """Usa la clasificación ya guardada en la ficha técnica de contratos."""
    terminos = {
        "residencial": ("residencial", "casa", "vivienda"),
        "urbanizacion": ("urbanizacion", "urbanización", "condominio", "comunal"),
        "hotel": ("hotel", "hospedaje", "hosteria", "hostería", "resort"),
        "comercial": ("comercial", "institucional", "club", "colegio", "empresa"),
        "otro": ("otro",),
    }.get(tipo, ())
    q = Q()
    for termino in terminos:
        q |= Q(piscina_uso__icontains=termino) | Q(piscina_tipo__icontains=termino)
    return q


def _texto_frecuencia_cotizacion(frecuencia):
    return {
        "1_semanal": "1 visita semanal",
        "2_semanales": "2 visitas semanales",
        "3_semanales": "3 visitas semanales",
        "quincenal": "1 visita cada 15 días",
        "personalizado": "la frecuencia personalizada acordada",
    }.get(frecuencia, "la frecuencia acordada")


def _calcular_cotizacion_mantenimiento(datos):
    ciudad = datos.get("ciudad")
    frecuencia = datos.get("frecuencia") or "1_semanal"
    tipo_piscina = datos.get("tipo_piscina") or "residencial"
    volumen = datos.get("volumen") or Decimal("0")

    # Base histórica: contratos reales con la misma frecuencia y, cuando se indicó,
    # la misma ciudad. El tipo de piscina se usa como una capa adicional de similitud.
    base_similares = Contrato.objects.filter(activo=True, frecuencia=frecuencia)
    if ciudad:
        base_similares = base_similares.filter(cliente__ciudad_ref=ciudad)

    filtro_tipo = _filtro_tipo_piscina(tipo_piscina)
    similares_tipo = base_similares.filter(filtro_tipo) if filtro_tipo else base_similares.none()
    # Si todavía no hay suficientes contratos clasificados de ese tipo, no inventamos
    # datos: conservamos la base histórica general y mostramos cuántos sí coincidieron.
    similares = similares_tipo if similares_tipo.exists() else base_similares
    vals = list(similares.values_list("precio_mensual", "valor_tecnico_mensual"))
    n = len(vals)
    n_tipo = similares_tipo.count() if filtro_tipo else 0

    if vals:
        prom_precio = sum((x[0] or Decimal("0") for x in vals), Decimal("0")) / n
        prom_tecnico = sum((x[1] or Decimal("0") for x in vals), Decimal("0")) / n
    else:
        bases={"quincenal":Decimal("45"),"1_semanal":Decimal("55"),"2_semanales":Decimal("80"),"3_semanales":Decimal("120"),"personalizado":Decimal("80")}
        prom_precio=bases.get(frecuencia,Decimal("55")); prom_tecnico=prom_precio*Decimal("0.35")

    # Cuando existen contratos clasificados, el propio histórico determina el efecto
    # del tipo de piscina respecto del promedio general de esa frecuencia/ciudad.
    factor_tipo = Decimal("1")
    vals_base = list(base_similares.values_list("precio_mensual", flat=True))
    if n_tipo and vals_base:
        prom_general = sum((x or Decimal("0") for x in vals_base), Decimal("0")) / len(vals_base)
        if prom_general > 0:
            prom_tipo = sum((x or Decimal("0") for x in similares_tipo.values_list("precio_mensual", flat=True)), Decimal("0")) / n_tipo
            factor_tipo = max(Decimal("0.80"), min(Decimal("1.50"), prom_tipo / prom_general))

    # Ajuste moderado por volumen respecto de una piscina residencial de referencia.
    factor_volumen=Decimal("1")
    if volumen>0:
        factor_volumen=max(Decimal("0.85"),min(Decimal("1.65"),Decimal("0.75")+(volumen/Decimal("100"))))
    factor = factor_volumen * factor_tipo
    base=(prom_precio*factor).quantize(Decimal("0.01"))
    tecnico_rec=(prom_tecnico*factor).quantize(Decimal("0.01"))
    tecnico_min=(tecnico_rec*Decimal("0.90")).quantize(Decimal("0.01"))
    tecnico_max=(tecnico_rec*Decimal("1.15")).quantize(Decimal("0.01"))

    desde=timezone.localdate()-timedelta(days=90)
    usos=UsoInsumo.objects.filter(mantenimiento__contrato__in=similares,mantenimiento__fecha__gte=desde)
    total_q=usos.aggregate(t=Sum("costo_total"))["t"] or Decimal("0")
    costo_q=(total_q/Decimal(max(n,1))/Decimal("3")).quantize(Decimal("0.01")) if datos.get("quimicos_incluidos") else Decimal("0")
    if datos.get("quimicos_incluidos") and costo_q<=0:
        costo_q=(base*Decimal("0.16")).quantize(Decimal("0.01"))
    equipo=datos.get("equipamiento") or Decimal("0"); ajuste=datos.get("ajuste") or Decimal("0")
    costo_directo=tecnico_rec+costo_q+equipo
    minimo_exact=max(base+equipo+ajuste,(costo_directo/Decimal("0.75"))+ajuste).quantize(Decimal("0.01"))
    recomendado_exact=max(base+equipo+ajuste,(costo_directo/Decimal("0.65"))+ajuste).quantize(Decimal("0.01"))
    objetivo_exact=max(recomendado_exact,(costo_directo/Decimal("0.60"))+ajuste).quantize(Decimal("0.01"))

    # Precio mostrado/comercial: siempre hacia arriba en múltiplos de USD 5.
    minimo=_redondear_comercial_5(minimo_exact)
    recomendado=_redondear_comercial_5(recomendado_exact)
    objetivo=_redondear_comercial_5(objetivo_exact)
    utilidad=(recomendado-costo_directo).quantize(Decimal("0.01"))
    margen=((utilidad/recomendado)*100).quantize(Decimal("0.01")) if recomendado else Decimal("0")
    frecuencia_texto=_texto_frecuencia_cotizacion(frecuencia)
    if datos.get("quimicos_incluidos"):
        quimicos_texto="Aplicación del tratamiento químico necesario para mantener el agua limpia y en óptimas condiciones."
    else:
        quimicos_texto="Aplicación y control de los productos químicos proporcionados por el cliente."
    mensaje=(
        f"Nuestro servicio de mantenimiento de piscina tiene un valor de ${recomendado:.0f} mensuales e incluye {frecuencia_texto}.\n\n"
        "El servicio comprende:\n"
        "✅ Limpieza general de la piscina.\n"
        "✅ Aspirado del fondo.\n"
        "✅ Cepillado de paredes y piso.\n"
        "✅ Limpieza de canastillas y sistema de filtración.\n"
        f"✅ {quimicos_texto}\n"
        "✅ Control y ajuste de los parámetros del agua.\n\n"
        "Importante: el cambio de arena del filtro no está incluido dentro de la mensualidad, ya que corresponde a un mantenimiento preventivo que normalmente se realiza una vez al año y se cotiza por separado.\n\n"
        "JVAQUA Pool Services\nPiscinas en las mejores manos."
    )
    return {"contratos_similares":n,"contratos_tipo":n_tipo,"promedio":prom_precio.quantize(Decimal("0.01")),"costo_quimico":costo_q,"tecnico_min":tecnico_min,"tecnico_rec":tecnico_rec,"tecnico_max":tecnico_max,"precio_min":minimo,"precio_rec":recomendado,"precio_obj":objetivo,"precio_rec_exacto":recomendado_exact,"utilidad":utilidad,"margen":margen,"factor_tipo":factor_tipo.quantize(Decimal("0.01")),"mensaje_cliente":mensaje,"frecuencia_texto":frecuencia_texto}

@login_required
def cotizador_inteligente_admin_view(request):
    if not es_admin(request.user):
        return render(request,"dashboard/no_autorizado.html",status=403)
    ciudades=Ciudad.objects.filter(activa=True).order_by("orden","nombre")
    tipos_piscina=[("residencial","Residencial"),("urbanizacion","Urbanización / Condominio"),("hotel","Hotel / Hospedaje"),("comercial","Comercial / Institucional"),("otro","Otro")]
    resultado=None; guardada=None
    datos={"frecuencia":"1_semanal","quimicos_incluidos":True,"tipo_piscina":"residencial"}
    if request.method=="POST":
        ciudad=Ciudad.objects.filter(pk=request.POST.get("ciudad")).first()
        largo=_dec_cotizador(request.POST.get("largo")); ancho=_dec_cotizador(request.POST.get("ancho")); prof=_dec_cotizador(request.POST.get("profundidad"))
        volumen=_dec_cotizador(request.POST.get("volumen"))
        if volumen<=0 and largo>0 and ancho>0 and prof>0: volumen=(largo*ancho*prof).quantize(Decimal("0.01"))
        datos={"ciudad":ciudad,"nombre":(request.POST.get("nombre_referencia") or "").strip(),"tipo_piscina":request.POST.get("tipo_piscina") or "residencial","largo":largo or None,"ancho":ancho or None,"profundidad":prof or None,"volumen":volumen or None,"frecuencia":request.POST.get("frecuencia") or "1_semanal","quimicos_incluidos":request.POST.get("quimicos_incluidos")=="on","equipamiento":_dec_cotizador(request.POST.get("equipamiento_mensual")),"ajuste":_dec_cotizador(request.POST.get("ajuste_especial_mensual")),"observaciones":(request.POST.get("observaciones") or "").strip()}
        resultado=_calcular_cotizacion_mantenimiento(datos)
        if request.POST.get("accion")=="guardar":
            guardada=CotizacionMantenimiento.objects.create(creada_por=request.user,ciudad=ciudad,nombre_referencia=datos["nombre"],tipo_piscina=datos["tipo_piscina"],largo_m=datos["largo"],ancho_m=datos["ancho"],profundidad_m=datos["profundidad"],volumen_m3=datos["volumen"],frecuencia=datos["frecuencia"],quimicos_incluidos=datos["quimicos_incluidos"],equipamiento_mensual=datos["equipamiento"],ajuste_especial_mensual=datos["ajuste"],observaciones=datos["observaciones"],contratos_similares=resultado["contratos_similares"],promedio_mercado_interno=resultado["promedio"],costo_quimico_estimado=resultado["costo_quimico"],pago_tecnico_minimo=resultado["tecnico_min"],pago_tecnico_recomendado=resultado["tecnico_rec"],pago_tecnico_maximo=resultado["tecnico_max"],precio_minimo=resultado["precio_min"],precio_recomendado=resultado["precio_rec"],precio_objetivo=resultado["precio_obj"],utilidad_estimada=resultado["utilidad"],margen_estimado=resultado["margen"])
            messages.success(request,f"Cotización #{guardada.pk} guardada correctamente.")
    recientes=CotizacionMantenimiento.objects.select_related("ciudad").order_by("-creada_en")[:8]
    return render(request,"dashboard/cotizador_inteligente_admin.html",{"ciudades":ciudades,"frecuencias":Contrato.FRECUENCIA_CHOICES,"tipos_piscina":tipos_piscina,"datos":datos,"resultado":resultado,"guardada":guardada,"recientes":recientes})
