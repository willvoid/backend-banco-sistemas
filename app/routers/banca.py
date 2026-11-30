from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.auth import usuario_actual
from app.database import get_db
from app.models import Usuario
from app.schemas import AliasIn, BancoOut, CuentaPropiaOut, MovimientosOut
from app.services import banca

router = APIRouter(tags=["Banca personal (frontend propio)"])


@router.get("/bancos", response_model=list[BancoOut])
def listar_bancos(db: Session = Depends(get_db)):
    """Bancos del sistema para elegir el destino de una transferencia. Este banco va primero."""
    return banca.listar_bancos(db)


@router.patch("/cuentas/{numero_cuenta}/alias", response_model=CuentaPropiaOut)
def cambiar_alias(
    numero_cuenta: str, datos: AliasIn, usuario: Usuario = Depends(usuario_actual), db: Session = Depends(get_db)
):
    """Alias de una cuenta propia. Único en este banco; no viaja a otros bancos."""
    c = banca.cambiar_alias(db, usuario, numero_cuenta, datos.alias)
    return CuentaPropiaOut(
        numero_cuenta=c.numero_cuenta, tipo=c.tipo, alias=c.alias, estado=c.estado,
        saldo=c.saldo, saldo_disponible=c.saldo_disponible,
    )


@router.get("/cuentas/{numero_cuenta}/movimientos", response_model=MovimientosOut)
def listar_movimientos(
    numero_cuenta: str,
    tipo: Literal["TRANSFERENCIA_INTERNA", "TRANSFERENCIA_INTERBANCARIA", "CREDITO_INTERBANCARIO", "RETIRO_CAJERO"]
    | None = None,
    desde: datetime | None = None,
    hasta: datetime | None = None,
    limite: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
    usuario: Usuario = Depends(usuario_actual),
    db: Session = Depends(get_db),
):
    """Historial de una cuenta propia, más nuevo primero. Para la página siguiente, pasar el
    `siguiente_cursor` de la respuesta anterior."""
    return banca.listar_movimientos(db, usuario, numero_cuenta, tipo, desde, hasta, limite, cursor)
