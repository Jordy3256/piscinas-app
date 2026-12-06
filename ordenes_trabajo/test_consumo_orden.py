from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from inventario.models import Insumo, InventarioTrabajador, MovimientoInventario
from ordenes_trabajo.models import OrdenTrabajo, TipoOrdenTrabajo
from trabajadores.models import Trabajador


class ConsumoOrdenTests(TestCase):
    def setUp(self):
        grupo, _ = Group.objects.get_or_create(name='Trabajadores')
        self.usuario = User.objects.create_user('orden_tecnico')
        self.ajeno = User.objects.create_user('orden_ajeno')
        self.usuario.groups.add(grupo)
        self.ajeno.groups.add(grupo)
        tecnico = Trabajador.objects.create(user=self.usuario, telefono='0999999999')
        otro = Trabajador.objects.create(user=self.ajeno, telefono='0999999998')
        tipo, _ = TipoOrdenTrabajo.objects.get_or_create(nombre='Mantenimiento extraordinario')
        self.orden = OrdenTrabajo.objects.create(tipo=tipo, trabajador=tecnico, fecha=date.today(), nombre_contacto='Prueba')
        self.insumo = Insumo.objects.create(nombre='Cloro prueba', stock=Decimal('10'), unidad_base='kg')
        self.stock = InventarioTrabajador.objects.create(trabajador=tecnico, insumo=self.insumo, stock=Decimal('5'))
        self.stock_ajeno = InventarioTrabajador.objects.create(trabajador=otro, insumo=self.insumo, stock=Decimal('5'))
        self.client.force_login(self.usuario)
        self.url = reverse('ordenes_trabajo:consumir', args=[self.orden.pk])
        self.datos = dict(clave=str(uuid4()), producto=f'trabajador:{self.stock.pk}', cantidad='350', unidad='g')

    def verificar(self, stock, movimientos):
        self.stock.refresh_from_db()
        self.stock_ajeno.refresh_from_db()
        self.insumo.refresh_from_db()
        self.assertEqual(self.stock.stock, Decimal(stock))
        self.assertEqual(self.stock_ajeno.stock, Decimal('5'))
        self.assertEqual(self.insumo.stock, Decimal('10'))
        self.assertEqual(MovimientoInventario.objects.count(), movimientos)

    def test_consumo_y_reenvio(self):
        for _ in range(2):
            self.assertEqual(self.client.post(self.url, self.datos).status_code, 302)
        self.verificar('4.650', 1)
        self.assertEqual(MovimientoInventario.objects.get().orden_trabajo_id, self.orden.pk)

    def test_stock_insuficiente(self):
        self.client.post(self.url, dict(self.datos, cantidad='6000'))
        self.verificar('5', 0)

    def test_producto_ajeno(self):
        self.client.post(self.url, dict(self.datos, producto=f'trabajador:{self.stock_ajeno.pk}'))
        self.verificar('5', 0)

    def test_usuario_ajeno(self):
        self.client.force_login(self.ajeno)
        self.assertEqual(self.client.post(self.url, self.datos).status_code, 403)
        self.verificar('5', 0)

    def test_orden_cerrada(self):
        self.orden.estado = 'completada'
        self.orden.save(update_fields=['estado'])
        self.client.post(self.url, self.datos)
        self.verificar('5', 0)

    def test_cantidad_no_finita(self):
        self.client.post(self.url, dict(self.datos, cantidad='NaN'))
        self.verificar('5', 0)

    def test_pendiente_revision(self):
        self.orden.pendiente_revision = True
        self.orden.save(update_fields=['pendiente_revision'])
        self.client.post(self.url, self.datos)
        self.verificar('5', 0)
