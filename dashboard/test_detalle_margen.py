from datetime import date
from decimal import Decimal
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from clientes.models import Cliente, Ciudad
from contratos.models import Contrato


class DetalleMargenTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(username='admin_margen', is_staff=True))
        self.ciudad = Ciudad.objects.create(nombre='Margen A')
        self.otra = Ciudad.objects.create(nombre='Margen B')
        cliente = Cliente.objects.create(nombre='Cliente margen', ciudad_ref=self.otra)
        self.contrato = Contrato.objects.create(cliente=cliente, ciudad_ref=self.ciudad, frecuencia='1_semanal', forma_pago='adelantado', precio_mensual=100, valor_tecnico_mensual=30, fecha_inicio=date.today(), activo=True)
        self.url = reverse('dashboard')

    def test_margen_ciudad(self):
        r = self.client.get(self.url, {'detalle_margen':'1', 'ciudad':self.ciudad.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['margen'], Decimal('70'))
        self.assertEqual(r.context['ingreso'], Decimal('100'))
        self.assertEqual(len(r.context['filas']), 1)
        self.assertEqual(self.client.get(self.url, {'detalle_margen':'1', 'ciudad':self.otra.pk}).context['ingreso'], 0)

    def test_pdf(self):
        r = self.client.get(self.url, {'detalle_margen':'1', 'pdf':'1'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r.content.startswith(b'%PDF'))

    def test_privacidad(self):
        self.client.force_login(User.objects.create_user(username='sin_permiso_margen'))
        for pdf in ('0','1'):
            self.assertEqual(self.client.get(self.url, {'detalle_margen':'1', 'pdf':pdf}).status_code, 403)
