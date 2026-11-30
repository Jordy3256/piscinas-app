from django.conf import settings
from django.utils.functional import SimpleLazyObject


def vapid_public_key(request):
    key = getattr(settings, "VAPID_PUBLIC_KEY", "") or ""
    key = key.replace("\n", "").replace("\r", "").strip()
    return {"VAPID_PUBLIC_KEY": key}


def _contar_novedades_admin(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return 0
    if not (user.is_superuser or user.is_staff):
        grupos = {g.name.strip().lower() for g in user.groups.all()}
        if not grupos & {"administradores", "administrador", "admins", "adimistradores"}:
            return 0
    try:
        from mantenimientos.models import NovedadMantenimiento
        return NovedadMantenimiento.objects.exclude(estado="resuelta").count()
    except Exception:
        return 0


def novedades_mantenimiento_admin(request):
    """Evaluar solo si la plantilla usa el contador; reutilizar en el render."""
    return {"novedades_mantenimiento_pendientes": SimpleLazyObject(
        lambda: _contar_novedades_admin(request)
    )}
