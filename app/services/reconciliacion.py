"""Job en segundo plano: resuelve operaciones que quedaron sin respuesta de otro banco.

- Transferencias interbancarias PENDIENTE (o RESERVADA si el proceso se cayó antes de
  enviar): consulta al destino y, si no tiene el crédito, lo reenvía.
- Retiros del cajero propio con tarjeta ajena: consulta al emisor, sin reenviar nunca.
"""

import asyncio
import logging

from fastapi.concurrency import run_in_threadpool

from app.config import get_settings
from app.database import SessionLocal
from app.services import cajero, transferencias

log = logging.getLogger("banco")


def reconciliar_pendientes() -> int:
    """Una pasada completa. Devuelve cuántas operaciones cambiaron de estado."""
    cambios = 0
    with SessionLocal() as db:
        for tid in transferencias.pendientes_para_reconciliar(db, transferencias._ahora()):
            try:
                antes = db.get(transferencias.Transferencia, tid).estado
                t = transferencias.reconciliar(db, tid)
                if t.estado != antes:
                    cambios += 1
                    log.info("Reconciliación: transferencia %s pasó a %s", t.transfer_id, t.estado)
            except Exception:
                db.rollback()
                log.exception("Reconciliación: error con la transferencia %s", tid)
        for rid in cajero.retiros_para_reconciliar(db):
            try:
                antes = db.get(cajero.RetiroCajero, rid).estado
                r = cajero.reconciliar_retiro(db, rid)
                if r.estado != antes:
                    cambios += 1
                    log.info("Reconciliación: retiro %s pasó a %s", r.operacion_id, r.estado)
            except Exception:
                db.rollback()
                log.exception("Reconciliación: error con el retiro %s", rid)
    return cambios


async def ciclo() -> None:
    intervalo = get_settings().reconciliacion_intervalo_seg
    while True:
        await asyncio.sleep(intervalo)
        try:
            await run_in_threadpool(reconciliar_pendientes)
        except Exception:
            log.exception("Reconciliación: falló la pasada")
