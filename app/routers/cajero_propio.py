from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import requerir_clave_atm
from app.schemas import (
    AutorizacionCajeroOut,
    CuentaCajeroOut,
    PinValidarIn,
    PinValidarOut,
    SolicitudAutorizacionCajero,
)
from app.services import cajero

# Rutas que usa la interfaz del cajero de ESTE banco. No llevan firma (no las llama otro banco)
# ni sesión (no hay un cliente logueado): se protegen con X-Atm-Key. La clave privada del
# banco nunca sale del backend: el cajero manda los datos y el backend firma si hace falta.
router = APIRouter(prefix="/cajero", tags=["Cajero propio (X-Atm-Key)"], dependencies=[Depends(requerir_clave_atm)])


@router.post("/operaciones", response_model=AutorizacionCajeroOut)
def operar(datos: SolicitudAutorizacionCajero, db: Session = Depends(get_db)):
    """Retiro con tarjeta propia (se resuelve acá) o de otro banco (se firma y se pide al emisor).

    Si el emisor no responde, devuelve PENDIENTE: consultar con GET /cajero/operaciones/{id}
    antes de reintentar o entregar efectivo.
    """
    return cajero.operar(db, datos)


@router.get("/operaciones/{operacion_id}", response_model=AutorizacionCajeroOut)
def consultar_operacion(operacion_id: UUID, db: Session = Depends(get_db)):
    return cajero.consultar_operacion(db, str(operacion_id))


@router.post("/pin/validar", response_model=PinValidarOut)
def validar_pin(datos: PinValidarIn, db: Session = Depends(get_db)):
    """Solo tarjetas propias: valida el PIN sin debitar, para habilitar el menú."""
    return cajero.validar_pin(db, datos.numero_cuenta, datos.pin)


@router.get("/cuentas/{numero_cuenta}", response_model=CuentaCajeroOut)
def consultar_cuenta(
    numero_cuenta: str,
    banco_cuenta: str = Query(min_length=1, max_length=10),
    db: Session = Depends(get_db),
):
    """Datos de la cuenta de la tarjeta. El saldo solo se informa para cuentas propias."""
    return cajero.consultar_cuenta(db, banco_cuenta, numero_cuenta)
