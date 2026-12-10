from datetime import date, timedelta
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from clientes.models import Cliente
from contratos.models import Contrato
from dashboard.views import _enlaces_estado_dia, _filtrar_estado_dia
from mantenimientos.models import Mantenimiento
from ordenes_trabajo.models import OrdenTrabajo, TipoOrdenTrabajo
from trabajadores.models import Trabajador


class FiltrosOperativoTests(SimpleTestCase):
    def test_estados_mixtos(self):
        items = [SimpleNamespace(estado=e, es_orden=o) for e in ("pendiente", "realizado", "cancelado", "revision", "no_realizado") for o in (False, True)]
        self.assertEqual(len(_filtrar_estado_dia(items, "programados")), 8)
        self.assertEqual(len(_filtrar_estado_dia(items, "pendiente")), 2)
        self.assertEqual(len(_filtrar_estado_dia(items, "realizado")), 2)
        self.assertEqual(_filtrar_estado_dia(items, ""), items)

    def test_enlaces_conservan_filtros_y_restauran(self):
        req = RequestFactory().get("/dashboard/operativo/", {"ciudad": "Quito", "trabajador": "2", "fecha_seleccionada": "2026-12-06", "estado_dia": "pendiente"})
        enlaces = _enlaces_estado_dia(req, None)["enlaces_estado_dia"]
        self.assertNotIn("estado_dia=", enlaces["pendiente"])
        self.assertIn("estado_dia=realizado", enlaces["realizado"])
        for url in enlaces.values():
            self.assertIn("ciudad=Quito", url)
            self.assertIn("trabajador=2", url)
            self.assertIn("fecha_seleccionada=2026-12-06", url)
    def test_enlace_antiguo_admin_se_puede_desactivar_sin_perder_ciudad(self):
        req = RequestFactory().get("/dashboard/operativo/", {"ciudad": "Quito", "filtro": "atrasados"})
        ctx = _enlaces_estado_dia(req, None, operativo_admin=True)
        self.assertEqual(ctx["estado_dia"], "atrasados")
        self.assertEqual(parse_qs(urlsplit(ctx["enlaces_estado_dia"]["atrasados"]).query),
                         {"ciudad": ["Quito"]})
        trabajador_ctx = _enlaces_estado_dia(req, None)
        self.assertNotIn("atrasados", trabajador_ctx["enlaces_estado_dia"])
        items = [SimpleNamespace(estado="pendiente")]
        self.assertEqual(_filtrar_estado_dia(items, "atrasados"), items)



class _Enlaces(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs))


class PantallaOperativoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.hoy = date.today()
        cls.fecha = cls.hoy - timedelta(days=1)
        cls.admin = get_user_model().objects.create_superuser(
            "admin_operativo", "admin@example.invalid", "test-only"
        )
        cls.tecnico = Trabajador.objects.create(
            user=get_user_model().objects.create_user("tecnico_operativo")
        )
        cls.cliente = Cliente.objects.create(nombre="Piscina Prueba", ciudad="Manta")
        cls.tipo = TipoOrdenTrabajo.objects.create(nombre="Orden de prueba Operativo")
        contrato = Contrato.objects.create(
            cliente=cls.cliente, frecuencia="1_semanal", forma_pago="adelantado",
            precio_mensual=55, fecha_inicio=cls.fecha, activo=False,
        )
        cls.visita = Mantenimiento.objects.create(
            cliente=cls.cliente, contrato=contrato, fecha=cls.fecha, estado="pendiente"
        )
        cls.visita.trabajadores.add(cls.tecnico)
        cls.orden = OrdenTrabajo.objects.create(
            tipo=cls.tipo, cliente=cls.cliente, trabajador=cls.tecnico,
            fecha=cls.fecha, ciudad="Manta", estado="pendiente",
        )
        cls.sin_asignar = Mantenimiento.objects.create(
            cliente=cls.cliente, contrato=contrato, fecha=cls.fecha, estado="pendiente"
        )
        cls.realizada = Mantenimiento.objects.create(
            cliente=cls.cliente, contrato=contrato, fecha=cls.fecha, estado="realizado"
        )
        otro_cliente = Cliente.objects.create(nombre="Piscina Quito", ciudad="Quito")
        otro_contrato = Contrato.objects.create(
            cliente=otro_cliente, frecuencia="1_semanal", forma_pago="adelantado",
            precio_mensual=55, fecha_inicio=cls.fecha, activo=False,
        )
        Mantenimiento.objects.create(
            cliente=otro_cliente, contrato=otro_contrato, fecha=cls.fecha, estado="pendiente",
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.path = reverse("admin_operativo")
        self.params = {
            "ciudad": "Manta", "trabajador": str(self.tecnico.pk), "q": "Prueba",
            "fecha_seleccionada": self.fecha.isoformat(),
            "anio_cal": str(self.fecha.year), "mes_cal": str(self.fecha.month),
        }

    def test_una_sola_accion_y_un_indicador_por_estado(self):
        response = self.client.get(self.path, self.params)
        self.assertEqual(response.status_code, 200)
        enlaces = _Enlaces(response.content.decode()).links
        hrefs = [link.get("href") for link in enlaces]
        for route in ("ordenes_trabajo:crear", "ordenes_trabajo:lista", "mantenimiento_historial"):
            self.assertEqual(hrefs.count(reverse(route)), 1, route)
        indicadores = [link for link in enlaces if "aria-pressed" in link]
        self.assertEqual(len(indicadores), 5)
        self.assertEqual(set(response.context["enlaces_estado_dia"]), {
            "programados", "realizado", "pendiente", "sin_asignar", "atrasados",
        })
        self.assertEqual(response.context["total_resumen_dia"], 2)
        calendario = response.context["calendario_operativo"]["semanas"]
        fecha = next(d for semana in calendario for d in semana if d["fecha"] == self.fecha)
        self.assertEqual(fecha["total"], 2)

        sin_fecha = self.client.get(self.path)
        enlaces = _Enlaces(sin_fecha.content.decode()).links
        historial = reverse("mantenimiento_historial")
        self.assertEqual(sum(link.get("href", "").startswith(historial) for link in enlaces), 1)

    def test_atrasados_cuenta_ambos_tipos_y_alternar_conserva_contexto(self):
        inicial = self.client.get(self.path, self.params)
        self.assertEqual(inicial.context["atrasados_resumen_dia"], 2)
        filtro = inicial.context["enlaces_estado_dia"]["atrasados"]
        filtrado = self.client.get(self.path + filtro)
        self.assertEqual(filtrado.status_code, 200)
        self.assertEqual(filtrado.context["estado_dia"], "atrasados")
        self.assertEqual(
            {(bool(getattr(m, "es_orden", False)), m.pk if hasattr(m, "pk") else m.id)
             for m in filtrado.context["dia_list"]},
            {(False, self.visita.pk), (True, self.orden.pk)},
        )
        limpiar = filtrado.context["enlaces_estado_dia"]["atrasados"]
        self.assertEqual(parse_qs(urlsplit(limpiar).query), {k: [v] for k, v in self.params.items()})
        self.assertEqual(self.client.get(self.path + limpiar).context["estado_dia"], "")

    def test_sin_asignar_no_incluye_realizadas_y_filtra_ciudad(self):
        params = {k: v for k, v in self.params.items() if k != "trabajador"}
        response = self.client.get(self.path, {**params, "estado_dia": "sin_asignar"})
        self.assertEqual([m.pk for m in response.context["dia_list"]], [self.sin_asignar.pk])
        self.assertEqual(response.context["sin_asignar_resumen_dia"], 1)
        self.assertEqual(response.context["pendientes_resumen_dia"], 3)

    def test_agenda_y_hoy_preservan_filtros_que_no_son_temporales(self):
        response = self.client.get(self.path, {**self.params, "vista": "agenda"})
        self.assertContains(response, "Agenda semanal operativa")
        self.assertEqual(response.content.decode().count("\n            Hoy\n"), 1)
        enlaces = _Enlaces(response.content.decode()).links
        hoy = next(
            parse_qs(urlsplit(link["href"]).query)
            for link in enlaces if link.get("href", "").startswith("?")
            and "vista=agenda" in link["href"] and "fecha_seleccionada" not in link["href"]
        )
        self.assertEqual({k: hoy[k] for k in ("q", "ciudad", "trabajador")},
                         {k: [self.params[k]] for k in ("q", "ciudad", "trabajador")})
