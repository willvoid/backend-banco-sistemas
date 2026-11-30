from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import Llamador, verificar_firma
from app.models import AutorizacionCajero
from app.schemas import AutorizacionCajeroOut, SolicitudAutorizacionCajero
from app.services.cajero import autorizar_retiro, consultar_autorizacion

router = APIRouter(prefix="/cajero", tags=["Cajero"])


def _salida(a: AutorizacionCajero) -> AutorizacionCajeroOut:
    return AutorizacionCajeroOut(
        operacion_id=a.operacion_id, estado=a.estado, motivo_rechazo=a.motivo_rechazo, fecha_hora=a.fecha_hora
    )


@router.post("/autorizaciones", response_model=AutorizacionCajeroOut)
def crear_autorizacion(
    datos: SolicitudAutorizacionCajero,
    llamador: Llamador = Depends(verificar_firma),
    db: Session = Depends(get_db),
):
    """Autoriza y debita un retiro sobre una cuenta de este banco (doc 03, sección 2).

    Responde 200 con AUTORIZADO, o RECHAZADO + motivo_rechazo (CUENTA_NO_EXISTE,
    PIN_INCORRECTO, CUENTA_INACTIVA, LIMITE_EXCEDIDO, FONDOS_INSUFICIENTES). Repetir la misma
    operacion_id devuelve el mismo resultado sin debitar dos veces. El PIN nunca se guarda.
    """
    return _salida(autorizar_retiro(db, llamador.banco_id, datos))


@router.get("/autorizaciones/{operacion_id}", response_model=AutorizacionCajeroOut)
def consultar(
    operacion_id: UUID,
    llamador: Llamador = Depends(verificar_firma),
    db: Session = Depends(get_db),
):
    """Estado de una autorización ya solicitada. Cada banco-cajero solo ve las suyas."""
    return _salida(consultar_autorizacion(db, llamador.banco_id, str(operacion_id)))
