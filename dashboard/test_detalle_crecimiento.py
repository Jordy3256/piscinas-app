from datetime import date, timedelta
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from clientes.models import Cliente, Ciudad
from contratos.models import Contrato
from dashboard.views import _inicio_fin_mes, _contratos_eventos_mes, _contratos_territoriales


class DetalleCrecimientoTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="admin_crecimiento", is_staff=True)
        self.client.force_login(self.admin)
        self.ciudad = Ciudad.objects.create(nombre="Ciudad prueba A")
        self.otra = Ciudad.objects.create(nombre="Ciudad prueba B")
        self.inicio, self.fin = _inicio_fin_mes(date.today().year, date.today().month)
        cliente = Cliente.objects.create(nombre="Cliente prueba", ciudad_ref=self.otra)
        self.alta = Contrato.objects.create(cliente=cliente, ciudad_ref=self.ciudad, frecuencia="1_semanal", forma_pago="adelantado", precio_mensual=100, fecha_inicio=self.inicio, activo=True)
        self.baja = Contrato.objects.create(cliente=cliente, ciudad_ref=self.ciudad, frecuencia="1_semanal", forma_pago="adelantado", precio_mensual=80, fecha_inicio=self.inicio-timedelta(days=1), fecha_baja=self.fin, activo=False)
        self.otro = Contrato.objects.create(cliente=cliente, ciudad_ref=self.otra, frecuencia="1_semanal", forma_pago="adelantado", precio_mensual=90, fecha_inicio=self.inicio, activo=True)

    def test_altas_ciudad(self):
        r = self.client.get(reverse("dashboard"), {"detalle_crecimiento":"altas", "ciudad":self.ciudad.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c.pk for c in r.context["contratos"]], [self.alta.pk])
        self.assertEqual(r.context["total"], 1)
        self.assertContains(r, reverse("contrato_detalle", args=[self.alta.pk]))

    def test_bajas_ciudad(self):
        r = self.client.get(reverse("dashboard"), {"detalle_crecimiento":"bajas", "ciudad":self.ciudad.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c.pk for c in r.context["contratos"]], [self.baja.pk])
        self.assertEqual(r.context["total_mensual"], 80)

    def test_total_nacional(self):
        r = self.client.get(reverse("dashboard"), {"detalle_crecimiento":"altas"})
        altas, _ = _contratos_eventos_mes(_contratos_territoriales(None), self.inicio, self.fin)
        self.assertEqual(r.context["total"], altas.count())
        self.assertEqual(set(c.pk for c in r.context["contratos"]), {self.alta.pk, self.otro.pk})

    def test_acceso_no_administrativo(self):
        self.client.force_login(User.objects.create_user(username="no_admin_crecimiento"))
        self.assertEqual(self.client.get(reverse("dashboard"), {"detalle_crecimiento":"altas"}).status_code, 403)
