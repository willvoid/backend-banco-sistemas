from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.orm import Session

from app.auth import usuario_actual
from app.database import get_db
from app.errors import ApiError
from app.models import Transferencia, Usuario
from app.schemas import DestinoOut, SolicitudTransferencia, TransferenciaOut
from app.services import banca
from app.services.transferencias import EN_CURSO, obtener_propia, reconciliar, transferir

# API propia para el frontend de ESTE banco: no es parte del contrato entre bancos.
router = APIRouter(prefix="/transferencias", tags=["Transferencias (frontend propio)"])


def _salida(t: Transferencia, cuenta_origen: str) -> TransferenciaOut:
    return TransferenciaOut(
        transfer_id=t.transfer_id,
        estado=t.estado,
        motivo_rechazo=t.motivo_rechazo,
        tipo=t.tipo,
        cuenta_origen=cuenta_origen,
        banco_destino=t.banco_destino,
        cuenta_destino=t.cuenta_destino,
        importe=t.importe,
        concepto=t.concepto,
        fecha_hora=t.creado_en,
    )


@router.post("", response_model=TransferenciaOut)
def crear_transferencia(
    datos: SolicitudTransferencia,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=64),
    usuario: Usuario = Depends(usuario_actual),
    db: Session = Depends(get_db),
):
    """Transfiere desde una cuenta propia. Requiere login (Bearer) e Idempotency-Key (UUID sugerido).

    - banco_destino = este banco: transferencia interna, responde COMPLETADA.
    - otro banco: interbancaria. Responde COMPLETADA, FALLIDA (el destino la rechazó, con
      motivo_rechazo) o PENDIENTE (sin respuesta del destino; se resuelve sola).
    Un rechazo local (saldo, límites, estado) responde el error del catálogo.
    Repetir la misma Idempotency-Key devuelve el mismo resultado sin debitar dos veces.
    """
    t = transferir(db, usuario.titular_id, datos, idempotency_key)
    return _salida(t, datos.cuenta_origen)


@router.get("/resolver-destino", response_model=DestinoOut)
def resolver_destino(
    banco: str = Query(min_length=1, max_length=10),
    identificador: str = Query(min_length=1, max_length=30, description="Número de cuenta o alias (alias solo en este banco)"),
    _: Usuario = Depends(usuario_actual),
    db: Session = Depends(get_db),
):
    """A quién se le va a transferir, antes de confirmar. No reserva ni mueve nada."""
    return banca.resolver_destino(db, banco, identificador)


@router.get("/{transfer_id}", response_model=TransferenciaOut)
def consultar_transferencia(
    transfer_id: UUID, usuario: Usuario = Depends(usuario_actual), db: Session = Depends(get_db)
):
    t, cuenta_origen = obtener_propia(db, usuario.titular_id, str(transfer_id))
    return _salida(t, cuenta_origen)


@router.post("/{transfer_id}/reconciliar", response_model=TransferenciaOut)
def reconciliar_transferencia(
    transfer_id: UUID, usuario: Usuario = Depends(usuario_actual), db: Session = Depends(get_db)
):
    """Fuerza la consulta al banco destino de una interbancaria PENDIENTE, sin esperar al job."""
    t, cuenta_origen = obtener_propia(db, usuario.titular_id, str(transfer_id))
    if t.estado not in EN_CURSO:
        raise ApiError("SOLICITUD_INVALIDA", f"La transferencia ya está resuelta ({t.estado})", 409)
    return _salida(reconciliar(db, t.id), cuenta_origen)
