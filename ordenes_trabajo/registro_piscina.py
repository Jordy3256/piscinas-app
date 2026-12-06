from decimal import Decimal, InvalidOperation

CHECKS = (("aspirado", "Aspirado"), ("cepillado", "Cepillado"), ("recoleccion_basura", "Recolección de basura"), ("limpieza_filtros", "Limpieza de filtros"), ("retrolavado_arena", "Retrolavado de arena"), ("limpieza_filos", "Limpieza de filos"), ("cloro_granulado", "Cloro granulado"), ("tricloro", "Tricloro"), ("alguicida", "Alguicida"), ("metasilicato", "Metasilicato"), ("floculante", "Floculante"))
MEDICIONES = (("ph_inicio", "pH inicial", 14), ("cl_inicio", "Cloro inicial (ppm)", 100), ("ph_final", "pH final", 14), ("cl_final", "Cloro final (ppm)", 100))

def campos_piscina(orden):
    datos = orden.datos_piscina or {}
    return {"checks": [(k, label, datos.get(k, False)) for k, label in CHECKS], "mediciones": [(k, label, datos.get(k, ""), maximo) for k, label, maximo in MEDICIONES], "inspeccion": datos.get("inspeccion", "")}

def leer_piscina(post):
    datos = {k: post.get(k) == "on" for k, _ in CHECKS}
    for k, label, maximo in MEDICIONES:
        valor = post.get(k, "").strip()
        if not valor:
            continue
        try:
            n = Decimal(valor)
            if not n.is_finite() or not 0 <= n <= maximo or n.as_tuple().exponent < -2:
                raise InvalidOperation
        except InvalidOperation:
            raise ValueError(f"{label}: valor inválido.")
        datos[k] = str(n)
    datos["inspeccion"] = post.get("inspeccion", "").strip()[:2000]
    return datos
