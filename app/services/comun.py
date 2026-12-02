"""Piezas compartidas por los servicios: bloqueos de cuenta, límite diario y auditoría."""

import re
import secrets
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import ApiError
from app.firma import cargar_clave_privada
from app.models import Banco, ConfigBanco, ConsumoDiario, Cuenta, EventoOperacion, Movimiento

# Número de cuenta que se pone en la ruta de una llamada a otro banco (sin '/', '?', etc.).
NUMERO_REMOTO = re.compile(r"^[A-Za-z0-9-]{1,30}$")


def config_banco(db: Session) -> ConfigBanco:
    return db.get(ConfigBanco, 1)


def fecha_local(cfg: ConfigBanco) -> date:
    """Fecha en America/Asuncion: el límite diario se reinicia a las 00:00 locales (doc 01 §4)."""
    return datetime.now(ZoneInfo(cfg.zona_horaria)).date()


def bloquear_cuenta(db: Session, numero: str) -> Cuenta | None:
    return db.scalar(
        select(Cuenta)
        .where(Cuenta.numero_cuenta == numero)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def bloquear_cuenta_por_id(db: Session, cuenta_id: int) -> Cuenta:
    return db.scalar(
        select(Cuenta)
        .where(Cuenta.id == cuenta_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def consumo_bloqueado(db: Session, cuenta_id: int, fecha: date) -> ConsumoDiario | None:
    # Lectura con bloqueo: una lectura común vería la foto del inicio de la transacción.
    return db.scalar(
        select(ConsumoDiario)
        .where(ConsumoDiario.cuenta_id == cuenta_id, ConsumoDiario.fecha_local == fecha)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def sumar_consumo(
    db: Session, consumo: ConsumoDiario | None, cuenta_id: int, fecha: date, importe: int
) -> None:
    if consumo:
        consumo.total += importe
    else:
        db.add(ConsumoDiario(cuenta_id=cuenta_id, fecha_local=fecha, total=importe))


def validar_limites(
    cfg: ConfigBanco, cuenta: Cuenta, importe: int, tope_operacion: int, usado_hoy: int
) -> str | None:
    """Tope por operación, límite diario combinado y saldo disponible, en ese orden."""
    if importe > tope_operacion:
        return "LIMITE_EXCEDIDO"
    if usado_hoy + importe > cfg.max_diario_por_cuenta:
        return "LIMITE_EXCEDIDO"
    if cuenta.saldo_disponible < importe:
        return "FONDOS_INSUFICIENTES"
    return None


def movimiento(db: Session, cuenta: Cuenta, tipo: str, importe: int, origen: str, referencia: str) -> None:
    db.add(
        Movimiento(
            cuenta_id=cuenta.id,
            tipo=tipo,
            importe=importe,
            saldo_post=cuenta.saldo,
            reservado_post=cuenta.saldo_reservado,
            origen=origen,
            referencia_id=referencia,
        )
    )


def evento(
    db: Session,
    entidad: str,
    referencia: str,
    estado_nuevo: str,
    estado_anterior: str | None = None,
    codigo: str | None = None,
    detalle: str | None = None,
) -> None:
    db.add(
        EventoOperacion(
            entidad=entidad,
            referencia_id=referencia,
            estado_anterior=estado_anterior,
            estado_nuevo=estado_nuevo,
            codigo_error=codigo,
            detalle=detalle[:255] if detalle else None,
        )
    )


def banco_registrado(db: Session, banco_id: str) -> Banco:
    """Otro banco del registro (doc 06). El propio banco no cuenta como destino remoto."""
    banco = db.get(Banco, banco_id)
    if banco is None or not banco.activo or banco_id == get_settings().banco_id:
        raise ApiError("BANCO_NO_RECONOCIDO", f"Banco desconocido: {banco_id}")
    return banco


def exigir_clave_privada() -> None:
    """Sin clave privada no se puede firmar: se corta antes de reservar o registrar nada."""
    try:
        cargar_clave_privada(get_settings().private_key_path)
    except (OSError, ValueError):
        raise ApiError(
            "SERVICIO_NO_CONFIGURADO",
            "Este banco no tiene configurada su clave privada para hablar con otros bancos",
        ) from None


def generar_numero_cuenta(db: Session) -> str:
    """9 dígitos al azar (secrets, no random), reintentando si ya existe."""
    for _ in range(10):
        numero = f"{secrets.randbelow(10**9):09d}"
        if db.scalar(select(Cuenta.id).where(Cuenta.numero_cuenta == numero)) is None:
            return numero
    raise ApiError("ERROR_INTERNO", "No se pudo generar un número de cuenta, reintentá")
