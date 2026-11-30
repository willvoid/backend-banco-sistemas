"""Llamadas firmadas a otros bancos y cómo leer su respuesta.

El punto clave del doc 01 §6: "timeout no es resultado". Por eso cada respuesta se
clasifica en tres casos:
  OK      200 con JSON: el otro banco procesó la solicitud.
  ERROR   4xx con código del catálogo (salvo 409): la rechazó sin procesarla.
  AMBIGUO timeout, error de red, 5xx, 409 o respuesta ilegible: no se sabe qué pasó,
          hay que consultar antes de decidir.
"""

import logging
from dataclasses import dataclass, field

import httpx

from app.banco_client import llamar_banco
from app.models import Banco

log = logging.getLogger("banco")


@dataclass
class Respuesta:
    tipo: str  # OK | ERROR | AMBIGUO
    status: int | None = None
    datos: dict = field(default_factory=dict)

    @property
    def codigo(self) -> str | None:
        return self.datos.get("error")


def llamar(
    banco: Banco, metodo: str, ruta: str, cuerpo: dict | None = None, idempotency_key: str | None = None
) -> Respuesta:
    try:
        r = llamar_banco(banco, metodo, ruta, cuerpo, idempotency_key)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        log.warning("%s %s%s sin respuesta: %r", metodo, banco.banco_id, ruta, exc)
        return Respuesta("AMBIGUO")
    try:
        datos = r.json()
    except ValueError:
        datos = None
    if not isinstance(datos, dict):
        return Respuesta("AMBIGUO", r.status_code)
    if r.status_code == 200:
        return Respuesta("OK", 200, datos)
    if 400 <= r.status_code < 500 and r.status_code != 409 and datos.get("error"):
        return Respuesta("ERROR", r.status_code, datos)
    log.warning("%s %s%s respondió %s: %s", metodo, banco.banco_id, ruta, r.status_code, datos)
    return Respuesta("AMBIGUO", r.status_code, datos)
