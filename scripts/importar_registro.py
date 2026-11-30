"""Carga en la tabla `bancos` el registro oficial que distribuye el BCP (06_registro_bancos_v2.json).

Uso (desde banco_api/):
  python -m scripts.importar_registro ruta/06_registro_bancos_v2.json

Inserta o actualiza cada banco (nombre, url_base, clave pública). Las entradas todavía sin
completar en la plantilla del BCP (vacías o con "<...>") se saltean. Valida cada clave
antes de guardar: una clave inválida corta la importación sin cambiar nada.
"""

import json
import sys
from pathlib import Path

from app.database import SessionLocal
from app.firma import cargar_clave_publica
from app.models import Banco


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 1
    datos = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    bancos = []
    for entrada in datos.get("bancos", []):
        banco_id = (entrada.get("banco_id") or "").strip()
        url = (entrada.get("url_base") or "").strip()
        clave = (entrada.get("clave_publica") or "").strip()
        if not banco_id or not url or not clave or url.startswith("<") or clave.startswith("<"):
            print(f"  salteado {banco_id or '(sin id)'}: todavía sin completar")
            continue
        try:
            cargar_clave_publica(clave)
        except ValueError as exc:
            print(f"Clave pública inválida para {banco_id}: {exc}. No se importó nada.")
            return 1
        bancos.append((banco_id, (entrada.get("nombre") or banco_id).strip(), url.rstrip("/"), clave))

    with SessionLocal() as db:
        for banco_id, nombre, url, clave in bancos:
            banco = db.get(Banco, banco_id) or Banco(banco_id=banco_id)
            banco.nombre, banco.url_base, banco.clave_publica_pem, banco.activo = nombre[:100], url, clave, True
            db.add(banco)
            print(f"  {banco_id}: {nombre} -> {url}")
        db.commit()
    print(f"Importados {len(bancos)} banco(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
