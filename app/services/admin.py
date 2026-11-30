"""Back office del propio banco (X-Admin-Key): alta de cuentas, estado y PIN.

No es parte del contrato entre bancos ni de la banca personal: lo usa el equipo que opera
el banco. Un saldo inicial queda registrado como movimiento de AJUSTE para la auditoría.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Cuenta, Titular
from app.passwords import hash_secreto
from app.schemas import CuentaAdminOut, CuentaNuevaAdminIn
from app.services.comun import generar_numero_cuenta, movimiento


def crear_cuenta(db: Session, datos: CuentaNuevaAdminIn) -> CuentaAdminOut:
    try:
        titular = db.scalar(select(Titular).where(Titular.documento == datos.documento))
        if titular is None:
            titular = Titular(nombre=datos.nombre.strip(), documento=datos.documento)
            db.add(titular)
            db.flush()
        cuenta = Cuenta(
            numero_cuenta=datos.numero_cuenta or generar_numero_cuenta(db),
            titular_id=titular.id,
            tipo=datos.tipo,
            saldo=datos.saldo_inicial,
            pin_hash=hash_secreto(datos.pin) if datos.pin else None,
        )
        db.add(cuenta)
        db.flush()
        if datos.saldo_inicial:
            movimiento(db, cuenta, "CREDITO", datos.saldo_inicial, "AJUSTE", str(uuid.uuid4()))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError("CUENTA_YA_EXISTE", "Ya existe una cuenta con ese número") from None
    return salida(cuenta)


def obtener(db: Session, numero_cuenta: str) -> Cuenta:
    cuenta = db.scalar(select(Cuenta).where(Cuenta.numero_cuenta == numero_cuenta))
    if cuenta is None:
        raise ApiError("CUENTA_NO_EXISTE", "La cuenta no existe en este banco")
    return cuenta


def cambiar_estado(db: Session, numero_cuenta: str, estado: str) -> CuentaAdminOut:
    cuenta = obtener(db, numero_cuenta)
    cuenta.estado = estado
    db.commit()
    return salida(cuenta)


def cambiar_pin(db: Session, numero_cuenta: str, pin: str) -> CuentaAdminOut:
    cuenta = obtener(db, numero_cuenta)
    cuenta.pin_hash = hash_secreto(pin)
    db.commit()
    return salida(cuenta)


def salida(cuenta: Cuenta) -> CuentaAdminOut:
    return CuentaAdminOut(
        numero_cuenta=cuenta.numero_cuenta,
        titular=cuenta.titular.nombre,
        documento=cuenta.titular.documento,
        tipo=cuenta.tipo,
        estado=cuenta.estado,
        saldo=cuenta.saldo,
        tiene_pin=cuenta.pin_hash is not None,
    )
