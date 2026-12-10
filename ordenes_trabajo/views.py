from urllib.parse import quote
from uuid import UUID, uuid4, uuid5
from inventario.models import InventarioTrabajador, InventarioContrato, MovimientoInventario
from inventario.services import convertir_a_base, consumir_trabajador, consumir_contrato
import logging

logger = logging.getLogger(__name__)

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from decimal import Decimal, InvalidOperation
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from contratos.models import Contrato
from clientes.models import Cliente
from dashboard.models import ActividadSistema, Notificacion
from trabajadores.models import Trabajador

from .forms import OrdenTrabajoForm
from django import forms
from .registro_piscina import (
    INSPECCION_OPCIONES, campos_piscina, leer_piscina, leer_piscina_unificada, usa_registro_unificado,
)
from .models import FotoOrdenTrabajo, OrdenTrabajo, TipoOrdenTrabajo


def _clientes_orden_json():
    """Datos públicos dentro del formulario administrativo autenticado."""
    contratos = {}
    for c in Contrato.objects.filter(activo=True).values("id", "cliente_id", "ciudad", "sector_urbanizacion", "direccion", "enlace_google_maps"):
        contratos.setdefault(str(c["cliente_id"]), []).append(c)
    return [{
        "id": c.pk, "nombre": c.nombre, "telefono": c.telefono,
        "ciudad": c.ciudad, "sector_urbanizacion": c.sector_urbanizacion,
        "direccion": c.direccion, "enlace_google_maps": c.enlace_google_maps,
        "contratos": contratos.get(str(c.pk), []),
    } for c in Cliente.objects.filter(activo=True).order_by("nombre")]


def _es_admin(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    grupos = {g.name.strip().lower() for g in user.groups.all()}
    return bool({"administradores", "administrador", "admins", "adimistradores"} & grupos)


def _es_trabajador(user):
    if not user.is_authenticated:
        return False
    grupos = {g.name.strip().lower() for g in user.groups.all()}
    return "trabajadores" in grupos or "trabajador" in grupos


def _tecnico_autorizado(user):
    if not _es_trabajador(user):
        return None
    return Trabajador.objects.filter(user=user, activo=True).first()


def _normalizar_whatsapp(telefono):
    digitos = "".join(ch for ch in str(telefono or "") if ch.isdigit())
    if digitos.startswith("00"):
        digitos = digitos[2:]
    if digitos.startswith("593"):
        return digitos
    if digitos.startswith("0") and len(digitos) >= 9:
        return "593" + digitos[1:]
    return digitos


def _registrar(user, titulo, descripcion, url=""):
    try:
        ActividadSistema.objects.create(user=user, titulo=titulo, descripcion=descripcion, url=url)
    except Exception:
        pass


def _notificar_trabajador(orden, titulo, mensaje):
    """Registra el aviso y diagnostica el resultado real del envío push."""
    try:
        destinatario = orden.trabajador.user
        url = f"/dashboard/ordenes/{orden.pk}/"
        Notificacion.objects.create(
            user=destinatario,
            titulo=titulo,
            mensaje=mensaje,
            url=url,
            tipo="general",
            referencia_id=orden.pk,
        )
        logger.info(
            "ORDEN_PUSH registrado orden_id=%s user_id=%s",
            orden.pk, destinatario.pk,
        )

        def enviar_push():
            try:
                from dashboard.views import _send_push_to_user
                resultado = _send_push_to_user(
                    destinatario, titulo, mensaje, url=url,
                    tag=f"orden-{orden.pk}-{destinatario.pk}",
                )
                if resultado.get("ok"):
                    logger.info(
                        "ORDEN_PUSH enviado orden_id=%s user_id=%s sent=%s failed=%s",
                        orden.pk, destinatario.pk,
                        resultado.get("sent", 0), resultado.get("failed", 0),
                    )
                else:
                    logger.warning(
                        "ORDEN_PUSH sin_entrega orden_id=%s user_id=%s resultado=%s",
                        orden.pk, destinatario.pk, resultado,
                    )
            except Exception:
                logger.exception(
                    "ORDEN_PUSH excepcion orden_id=%s user_id=%s",
                    orden.pk, destinatario.pk,
                )

        transaction.on_commit(enviar_push)
    except Exception:
        logger.exception(
            "ORDEN_PUSH error_registro orden_id=%s", getattr(orden, "pk", None)
        )


@login_required
def orden_list_view(request):
    if not _es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    hoy = timezone.localdate()
    estado = (request.GET.get("estado") or "").strip()
    q = (request.GET.get("q") or "").strip()
    qs = OrdenTrabajo.objects.select_related("tipo", "trabajador__user", "cliente", "contrato").all()
    if estado:
        qs = qs.filter(estado=estado)
    if q:
        qs = qs.filter(Q(nombre_contacto__icontains=q) | Q(titulo__icontains=q) | Q(telefono__icontains=q) | Q(direccion__icontains=q))
    indicadores = OrdenTrabajo.objects.aggregate(
        pendientes=Count("pk", filter=Q(estado="pendiente")),
        hoy_count=Count("pk", filter=Q(fecha=hoy) & ~Q(estado="cancelada")),
        completadas_mes=Count("pk", filter=Q(estado="completada", fecha__year=hoy.year, fecha__month=hoy.month)),
    )
    return render(request, "ordenes_trabajo/orden_list.html", {
        "ordenes": qs.order_by("fecha", "hora", "id")[:250],
        "estado": estado,
        "q": q,
        "hoy": hoy,
        **indicadores,
    })


@login_required
@require_http_methods(["GET", "POST"])
def orden_crear_view(request, contrato_id=None):
    if not _es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    contrato = None
    if contrato_id:
        contrato = get_object_or_404(Contrato.objects.select_related("cliente", "tecnico_designado__user"), pk=contrato_id)

    if request.method == "POST":
        form = OrdenTrabajoForm(request.POST, contrato_inicial=contrato)
        if form.is_valid():
            with transaction.atomic():
                orden = form.save(commit=False)
                if orden.contrato_id:
                    orden.sincronizar_desde_contrato()
                elif orden.cliente_id:
                    c = orden.cliente
                    orden.nombre_contacto = c.nombre
                    orden.telefono = c.telefono or ""
                    orden.ciudad = c.ciudad or ""
                    orden.sector_urbanizacion = c.sector_urbanizacion or ""
                    orden.direccion = c.direccion or ""
                    orden.enlace_google_maps = c.enlace_google_maps or ""
                orden.creada_por = request.user
                orden.save()
            _notificar_trabajador(
                orden,
                "Nueva orden de trabajo",
                f"Tienes una {orden.tipo.nombre.lower()} asignada para el {orden.fecha:%d/%m/%Y}.",
            )
            _registrar(request.user, "Orden de trabajo creada", f"{orden.codigo}: {orden.descripcion_corta} para {orden.nombre_contacto}.", f"/dashboard/ordenes/{orden.pk}/")
            messages.success(request, f"{orden.codigo} creada y asignada correctamente.")
            return redirect("ordenes_trabajo:detalle", pk=orden.pk)
    else:
        form = OrdenTrabajoForm(contrato_inicial=contrato)

    return render(request, "ordenes_trabajo/orden_form.html", {"form": form, "contrato_inicial": contrato, "editando": False, "clientes_json": _clientes_orden_json()})


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def orden_editar_view(request, pk):
    if not _es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    qs = OrdenTrabajo.objects.select_for_update() if request.method == "POST" else OrdenTrabajo.objects.all()
    orden = get_object_or_404(qs, pk=pk)
    if request.method == "POST":
        trabajador_anterior_id = orden.trabajador_id
        form = OrdenTrabajoForm(request.POST, instance=orden)
        if form.is_valid():
            orden = form.save(commit=False)
            if orden.contrato_id:
                orden.sincronizar_desde_contrato()
            elif orden.cliente_id:
                c = orden.cliente
                orden.nombre_contacto = orden.nombre_contacto or c.nombre
                orden.telefono = orden.telefono or c.telefono or ""
                orden.ciudad = orden.ciudad or c.ciudad or ""
                orden.sector_urbanizacion = orden.sector_urbanizacion or c.sector_urbanizacion or ""
                orden.direccion = orden.direccion or c.direccion or ""
                orden.enlace_google_maps = orden.enlace_google_maps or c.enlace_google_maps or ""
            orden.save()
            if orden.trabajador_id != trabajador_anterior_id and orden.estado != 'cancelada':
                _notificar_trabajador(
                    orden, 'Orden de trabajo asignada',
                    f'Se te asignó {orden.codigo} para el {orden.fecha:%d/%m/%Y}.',
                )
            _registrar(request.user, "Orden de trabajo actualizada", f"Se actualizó {orden.codigo}.", f"/dashboard/ordenes/{orden.pk}/")
            messages.success(request, "Orden actualizada correctamente.")
            return redirect("ordenes_trabajo:detalle", pk=orden.pk)
    else:
        form = OrdenTrabajoForm(instance=orden)
    return render(request, "ordenes_trabajo/orden_form.html", {"form": form, "orden": orden, "editando": True, "clientes_json": _clientes_orden_json()})


@login_required
def orden_detalle_view(request, pk):
    orden = get_object_or_404(OrdenTrabajo.objects.select_related("tipo", "trabajador__user", "cliente", "contrato"), pk=pk)
    admin = _es_admin(request.user)
    trabajador = None
    if not admin:
        trabajador = _tecnico_autorizado(request.user)
        if not trabajador or orden.trabajador_id != trabajador.id:
            return render(request, "dashboard/no_autorizado.html", status=403)

    unificado = not admin and usa_registro_unificado(orden)
    fotos_requeridas = []
    if unificado:
        por_tipo = {}
        for foto in orden.fotos.filter(tipo__in=["antes", "despues", "medicion"]).order_by("-pk"):
            por_tipo.setdefault(foto.tipo, foto)
        fotos_requeridas = [(tipo, etiqueta, por_tipo.get(tipo)) for tipo, etiqueta in (
            ("antes", "1. Antes de iniciar"), ("despues", "2. Después de finalizar"),
            ("medicion", "3. pH y Cloro"),
        )]
    opciones = []
    editable = orden.es_servicio_piscina and orden.estado in {"pendiente", "en_proceso"} and not orden.pendiente_revision
    if editable:
        opciones = [("trabajador", i) for i in _stocks_orden(orden, "trabajador")]
        opciones += [("contrato", i) for i in _stocks_orden(orden, "contrato")]
        if unificado:
            opciones = [
                (origen, i) for origen, i in opciones
                if (i.stock_estimado if origen == "contrato" else i.stock) > 0
            ]
    telefono = _normalizar_whatsapp(orden.telefono)
    nombre_tecnico = (request.user.get_full_name() or request.user.username).strip()
    texto = f"Hola, buenos días. Soy {nombre_tecnico}, técnico de JVAQUA. Me encuentro aquí en su domicilio para realizar el trabajo programado."
    whatsapp_url = f"https://wa.me/{telefono}?text={quote(texto)}" if telefono and not admin else ""
    return render(request, "ordenes_trabajo/orden_detalle.html", {
        "orden": orden,
        "es_admin": admin,
        "base_template": "dashboard/base_admin.html" if admin else "dashboard/base_trabajador.html",
        "whatsapp_url": whatsapp_url,
        "campos_piscina": campos_piscina(orden),
        "consumos": orden.consumos_inventario.select_related("insumo", "reversion_consumo", "revierte_consumo"),
        "opciones_consumo": opciones,
        "clave_consumo": str(uuid4()),
        "consumo_editable": editable,
        "registro_unificado": unificado,
        "editable_unificado": unificado and editable,
        "fotos_requeridas": fotos_requeridas,
        "cantidad_fotos_ot": sum(bool(foto) for _, _, foto in fotos_requeridas),
        "cantidad_inspeccion_ot": sum(bool((orden.datos_piscina or {}).get(k)) for k in INSPECCION_OPCIONES),
        "cantidad_limpieza_ot": sum(bool((orden.datos_piscina or {}).get(k)) for k in (
            "aspirado", "cepillado", "recoleccion_basura", "limpieza_filtros", "retrolavado_arena", "limpieza_filos",
        )),
        "cantidad_consumos_ot": orden.consumos_inventario.filter(
            revierte_consumo__isnull=True, reversion_consumo__isnull=True,
        ).count() if unificado else 0,
    })


@login_required
@require_POST
@transaction.atomic
def orden_iniciar_view(request, pk):
    orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
    trabajador = _tecnico_autorizado(request.user)
    if not trabajador or orden.trabajador_id != trabajador.id:
        return render(request, "dashboard/no_autorizado.html", status=403)
    if orden.estado == "pendiente" and not orden.pendiente_revision:
        orden.estado = "en_proceso"
        orden.iniciada_en = timezone.now()
        orden.save(update_fields=["estado", "iniciada_en", "actualizada_en"])
        _registrar(request.user, "Orden iniciada", f"{request.user.username} inició {orden.codigo}.", f"/dashboard/ordenes/{orden.pk}/")
        messages.success(request, "Orden marcada en proceso.")
    return redirect("ordenes_trabajo:detalle", pk=orden.pk)


def _avisar_administracion(orden, titulo, mensaje):
    """Aviso interno y push sin bloquear el guardado de la orden."""
    url = f"/dashboard/ordenes/{orden.pk}/"
    for usuario in get_user_model().objects.filter(is_active=True).filter(Q(is_staff=True) | Q(is_superuser=True)).distinct():
        try:
            Notificacion.objects.create(user=usuario, titulo=titulo, mensaje=mensaje, url=url, tipo="general", referencia_id=orden.pk)
            def enviar(destinatario=usuario):
                try:
                    from dashboard.views import _send_push_to_user
                    _send_push_to_user(destinatario, titulo, mensaje, url=url, tag=f"revision-orden-{orden.pk}-{destinatario.pk}")
                except Exception:
                    logger.exception("Error push revisión de orden %s", orden.pk)
            transaction.on_commit(enviar)
        except Exception:
            logger.exception("Error aviso revisión de orden %s", orden.pk)


@login_required
@require_POST
@transaction.atomic
def orden_guardar_trabajador_view(request, pk):
    orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
    trabajador = _tecnico_autorizado(request.user)
    if not trabajador or orden.trabajador_id != trabajador.id:
        return render(request, "dashboard/no_autorizado.html", status=403)
    if orden.estado in {"completada", "cancelada", "no_completada"} or orden.pendiente_revision:
        messages.warning(request, "Esta orden ya fue reportada y está pendiente de administración o cerrada.")
        return redirect("ordenes_trabajo:detalle", pk=pk)

    unificado = usa_registro_unificado(orden) and request.POST.get("registro_unificado") == "1"
    accion = request.POST.get("accion")
    finalizar = accion in {"finalizar", "no_realizado"} if unificado else accion == "finalizar"
    resultado = ("no_realizado" if accion == "no_realizado" else "realizado") if unificado else request.POST.get("resultado")
    lote = []
    if unificado:
        try:
            lote = _lote_consumo_orden(request.POST, orden)
        except (ValueError, InvalidOperation, OverflowError):
            messages.error(request, "Comprueba producto, unidad y cantidad de cada fila antes de guardar.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
        if lote and MovimientoInventario.objects.filter(clave_orden=lote[0][0], orden_trabajo=orden).exists():
            messages.info(request, "Este registro ya se guardó.")
            return redirect("ordenes_trabajo:detalle", pk=pk)

    if finalizar and resultado not in {"realizado", "no_realizado"}:
        messages.error(request, "Indica si el trabajo fue realizado o no completado.")
        return redirect("ordenes_trabajo:detalle", pk=pk)
    imagenes = [] if unificado else [("otro", f) for f in request.FILES.getlist("fotos")]
    tipos_admitidos = ("antes", "despues", "medicion") if unificado else ("antes", "durante", "despues", "medicion")
    tipos_guardados = set(orden.fotos.values_list("tipo", flat=True)) if orden.es_servicio_piscina else set()
    for tipo in tipos_admitidos:
        if unificado and tipo in tipos_guardados:
            continue
        archivo = request.FILES.get("foto_" + tipo)
        if archivo:
            imagenes.append((tipo, archivo))
    for tipo, archivo in imagenes:
        if archivo.size > 12 * 1024 * 1024:
            messages.error(request, "Cada fotografía debe pesar máximo 12 MB.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
        try:
            forms.ImageField().clean(archivo)
            archivo.seek(0)
        except forms.ValidationError:
            messages.error(request, "La fotografía no es una imagen válida.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
    if orden.es_servicio_piscina:
        tipos = tipos_guardados | {tipo for tipo, _ in imagenes}
        if finalizar and resultado == "realizado" and not {"antes", "despues", "medicion"}.issubset(tipos):
            messages.error(request, "Adjunta las tres evidencias: antes, después y medición de pH y cloro.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
        try:
            if unificado:
                orden.datos_piscina = leer_piscina_unificada(request.POST, orden.datos_piscina)
            else:
                datos = leer_piscina(request.POST)
                if usa_registro_unificado(orden):
                    datos = dict(orden.datos_piscina or {}, **{
                        k: v for k, v in datos.items() if k in request.POST or k in {
                            "aspirado", "cepillado", "recoleccion_basura", "limpieza_filtros", "retrolavado_arena", "limpieza_filos",
                        }
                    })
                orden.datos_piscina = datos
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("ordenes_trabajo:detalle", pk=pk)
    if lote:
        try:
            with transaction.atomic():
                # Bloqueo de existencias en el mismo orden para lotes concurrentes.
                for clave, producto, cantidad, unidad in sorted(lote, key=lambda fila: fila[1]):
                    _registrar_consumo_orden(orden, request.user, clave, producto, cantidad, unidad)
        except (ValueError, InvalidOperation, OverflowError, InventarioTrabajador.DoesNotExist, InventarioContrato.DoesNotExist) as exc:
            messages.error(request, f"No se guardó el trabajo ni se descontó inventario. {exc}")
            return redirect("ordenes_trabajo:detalle", pk=pk)
    with transaction.atomic():
        orden.reporte_trabajador = (request.POST.get("reporte_trabajador") or "").strip()
        if "nota_informativa" in request.POST:
            orden.nota_informativa = request.POST["nota_informativa"].strip()
        if finalizar:
            orden.resultado_reportado = resultado
            orden.pendiente_revision = True
            orden.completada_en = timezone.now()
            if not orden.iniciada_en:
                orden.iniciada_en = orden.completada_en
        elif orden.estado == "pendiente":
            orden.estado = "en_proceso"
            orden.iniciada_en = timezone.now()
        orden.save()
        for tipo, imagen in imagenes:
            FotoOrdenTrabajo.objects.create(orden=orden, imagen=imagen, tipo=tipo)
        if finalizar:
            _avisar_administracion(orden, "Orden pendiente de revisión", f"{orden.codigo}: el técnico reportó {'trabajo realizado' if resultado == 'realizado' else 'trabajo no completado'}.")
    _registrar(request.user, "Orden reportada" if finalizar else "Avance de orden", f"{orden.codigo}: {orden.nombre_contacto}.", f"/dashboard/ordenes/{pk}/")
    messages.success(request, "Reporte enviado. Administración debe revisar y cerrar la orden." if finalizar else "Avance guardado correctamente.")
    return redirect("ordenes_trabajo:detalle", pk=pk)


@login_required
@require_POST
@transaction.atomic
def orden_eliminar_foto_borrador_view(request, pk, foto_id):
    orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
    trabajador = _tecnico_autorizado(request.user)
    if not trabajador or orden.trabajador_id != trabajador.id:
        return render(request, "dashboard/no_autorizado.html", status=403)
    if usa_registro_unificado(orden) and orden.estado in {"pendiente", "en_proceso"} and not orden.pendiente_revision:
        foto = get_object_or_404(FotoOrdenTrabajo, pk=foto_id, orden=orden, tipo__in=["antes", "despues", "medicion"])
        foto.delete()
        messages.success(request, "Foto eliminada del borrador.")
    return redirect("ordenes_trabajo:detalle", pk=pk)


@login_required
@require_POST
def orden_revisar_view(request, pk):
    if not _es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    with transaction.atomic():
        orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
        if not orden.pendiente_revision:
            messages.warning(request, "No hay un reporte pendiente de revisión.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
        accion = request.POST.get("accion")
        if accion == "devolver":
            orden.pendiente_revision = False
            orden.resultado_reportado = ""
            orden.estado = "en_proceso"
            orden.completada_en = None
            orden.observaciones_revision = (request.POST.get("observaciones_revision") or "").strip()
            orden.save()
            _notificar_trabajador(orden, "Orden devuelta para corrección", f"Administración devolvió {orden.codigo} para revisión.")
            messages.success(request, "Orden devuelta al trabajador.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
        if accion != "aprobar":
            messages.error(request, "Acción no reconocida.")
            return redirect("ordenes_trabajo:detalle", pk=pk)
        if "nota_informativa" in request.POST:
            orden.nota_informativa = request.POST["nota_informativa"].strip()
        orden.pendiente_revision = False
        orden.revisado_por = request.user
        orden.revision_admin_en = timezone.now()
        orden.observaciones_revision = (request.POST.get("observaciones_revision") or "").strip()
        orden.estado = "completada" if orden.resultado_reportado == "realizado" else "no_completada"
        orden.save()
    _registrar(request.user, "Orden revisada", f"Administración cerró {orden.codigo}.", f"/dashboard/ordenes/{pk}/")
    messages.success(request, "Orden revisada y cerrada correctamente.")
    return redirect("ordenes_trabajo:detalle", pk=pk)


@login_required
@require_POST
@transaction.atomic
def orden_cancelar_view(request, pk):
    if not _es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
    if orden.estado in {"pendiente", "en_proceso"} and not orden.pendiente_revision:
        orden.estado = "cancelada"
        orden.save(update_fields=["estado", "actualizada_en"])
        _registrar(request.user, "Orden cancelada", f"Se canceló {orden.codigo}.", f"/dashboard/ordenes/{orden.pk}/")
        messages.success(request, "Orden cancelada.")
    return redirect("ordenes_trabajo:detalle", pk=orden.pk)


@login_required
def mis_ordenes_view(request):
    trabajador = _tecnico_autorizado(request.user)
    if not trabajador:
        return render(request, "dashboard/no_autorizado.html", status=403)
    hoy = timezone.localdate()
    qs = OrdenTrabajo.objects.filter(trabajador=trabajador).select_related("tipo", "cliente", "contrato")
    return render(request, "ordenes_trabajo/mis_ordenes.html", {
        "hoy": hoy,
        "hoy_ordenes": qs.filter(fecha=hoy).exclude(estado="cancelada").order_by("hora", "id"),
        "atrasadas": qs.filter(fecha__lt=hoy, estado__in=["pendiente", "en_proceso"]).order_by("fecha", "hora")[:30],
        "proximas": qs.filter(fecha__gt=hoy, estado__in=["pendiente", "en_proceso"]).order_by("fecha", "hora")[:30],
    })


def _stocks_orden(orden, origen):
    filtros = dict(insumo__activo=True, insumo__puede_mantenimiento=True,
                   insumo__controla_inventario=True, insumo__categoria="quimicos")
    if origen == "trabajador":
        return InventarioTrabajador.objects.filter(trabajador_id=orden.trabajador_id, **filtros).select_related("insumo")
    if (orden.contrato_id and orden.contrato.quimicos_proveedor == "jvaqua"
            and orden.contrato.quimicos_almacenamiento == "contrato"
            and orden.contrato.tecnico_designado_id == orden.trabajador_id):
        return InventarioContrato.objects.filter(contrato_id=orden.contrato_id, **filtros).select_related("insumo")
    return InventarioContrato.objects.none()


def _lote_consumo_orden(post, orden):
    productos = post.getlist("producto_ot")
    cantidades = post.getlist("cantidad_ot")
    unidades = post.getlist("unidad_ot")
    if not len(productos) == len(cantidades) == len(unidades) or len(productos) > 50:
        raise ValueError("Lote inválido.")
    filas = [
        (producto, cantidad, unidad)
        for producto, cantidad, unidad in zip(productos, cantidades, unidades)
        if producto.strip() or cantidad.strip()
    ]
    if not filas:
        return []
    lote = UUID(post.get("clave", ""))
    return [
        (uuid5(lote, f"orden:{orden.pk}:fila:{indice}"), producto, cantidad, unidad)
        for indice, (producto, cantidad, unidad) in enumerate(filas)
    ]


def _registrar_consumo_orden(orden, usuario, clave, producto, cantidad, unidad):
    origen, identificador = producto.split(":", 1)
    if origen not in {"trabajador", "contrato"}:
        raise ValueError("Origen inválido.")
    identificador = int(identificador)
    if not 1 <= identificador <= 9223372036854775807:
        raise ValueError("Producto inválido.")
    stock = _stocks_orden(orden, origen).filter(pk=identificador).first()
    if stock is None:
        raise ValueError("Producto no disponible para esta orden.")
    cantidad = Decimal(cantidad.replace(",", "."))
    if not cantidad.is_finite() or cantidad <= 0 or cantidad > Decimal("999999999"):
        raise ValueError("Cantidad inválida.")
    base = convertir_a_base(stock.insumo, cantidad, unidad)
    if base <= 0 or base > Decimal("999999999.999"):
        raise ValueError("Cantidad fuera del rango permitido.")
    with transaction.atomic():
        datos = dict(insumo=stock.insumo, trabajador=orden.trabajador, cantidad_base=base,
                     mantenimiento=None, usuario=usuario, observacion=f"Consumo en {orden.codigo}")
        if origen == "contrato":
            movimiento = consumir_contrato(contrato=orden.contrato, **datos)
        else:
            movimiento = consumir_trabajador(**datos)
        movimiento.orden_trabajo = orden
        movimiento.clave_orden = clave
        movimiento.save(update_fields=["orden_trabajo", "clave_orden"])


@login_required
@require_POST
@transaction.atomic
def orden_consumir_view(request, pk):
    orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
    tecnico = _tecnico_autorizado(request.user)
    if not (_es_admin(request.user) or (tecnico and tecnico.pk == orden.trabajador_id)):
        return render(request, "dashboard/no_autorizado.html", status=403)
    try:
        clave = UUID(request.POST.get("clave", ""))
        if MovimientoInventario.objects.filter(clave_orden=clave, orden_trabajo=orden).exists():
            return redirect("ordenes_trabajo:detalle", pk=pk)
        if not orden.es_servicio_piscina or orden.estado not in {"pendiente", "en_proceso"} or orden.pendiente_revision:
            raise ValueError("La orden no admite nuevos consumos.")
        _registrar_consumo_orden(
            orden, request.user, clave, request.POST.get("producto", ""),
            request.POST.get("cantidad", ""), request.POST.get("unidad", "base"),
        )
        messages.success(request, "Consumo registrado correctamente.")
    except (ValueError, InvalidOperation, InventarioTrabajador.DoesNotExist, InventarioContrato.DoesNotExist):
        messages.error(request, "No se pudo registrar el consumo. Comprueba producto, unidad, cantidad y existencias.")
    return redirect("ordenes_trabajo:detalle", pk=pk)


@login_required
@require_POST
@transaction.atomic
def orden_revertir_consumo_view(request, pk, movimiento_id):
    if not _es_admin(request.user):
        return render(request, "dashboard/no_autorizado.html", status=403)
    orden = get_object_or_404(OrdenTrabajo.objects.select_for_update(), pk=pk)
    original = get_object_or_404(MovimientoInventario.objects.select_for_update(), pk=movimiento_id, orden_trabajo=orden, tipo__in=["mantenimiento", "consumo_contrato"], revierte_consumo__isnull=True)
    motivo = request.POST.get("motivo", "").strip()
    if not motivo or len(motivo) > 255:
        messages.error(request, "Indica un motivo de hasta 255 caracteres.")
    elif MovimientoInventario.objects.filter(revierte_consumo=original).exists():
        messages.warning(request, "Este consumo ya fue revertido.")
    else:
        from inventario.services import revertir_consumo_orden
        try:
            revertir_consumo_orden(original=original, usuario=request.user, motivo=motivo)
            messages.success(request, "Consumo revertido correctamente.")
        except ValueError as exc:
            messages.error(request, str(exc))
    return redirect("ordenes_trabajo:detalle", pk=pk)
