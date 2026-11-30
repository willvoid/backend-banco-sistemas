"""Transferencias iniciadas por clientes de este banco.

Interna (doc 02, sección 2): una sola transacción local.
  1. Idempotencia: si la Idempotency-Key ya se usó, se devuelve el resultado guardado.
  2. Bloqueo de ambas cuentas con SELECT ... FOR UPDATE en orden de número de cuenta,
     para que dos transferencias cruzadas (A->B y B->A) no se bloqueen entre sí.
  3. Validaciones con los datos ya bloqueados: estados, límites y saldo.
  4. Débito, crédito, movimientos, consumo diario y registro, todo en el mismo COMMIT.

Interbancaria (doc 02, sección 4): este banco es el ORIGEN.
  1. Reserva: misma validación que la interna y el importe pasa a saldo_reservado.
  2. Envío firmado de POST /interbancario/creditos al destino, sin ningún bloqueo tomado.
  3. ACREDITADO -> la reserva se vuelve débito (COMPLETADA).
     RECHAZADO  -> se libera la reserva (FALLIDA).
  4. Sin respuesta -> no se asume nada: se consulta GET /interbancario/creditos/{id}; si el
     destino no lo tiene se reenvía (es idempotente); si tampoco responde queda PENDIENTE y
     la reconciliación lo resuelve después (job en segundo plano o endpoint manual).

Los rechazos locales también se registran (RECHAZADA) para que un reintento devuelva el
mismo error.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import ApiError, codigo_catalogo
from app.firma import hash_solicitud
from app.models import ConfigBanco, Cuenta, Transferencia
from app.schemas import SolicitudTransferencia
from app.services import remoto
from app.services.comun import (
    banco_registrado,
    bloquear_cuenta,
    bloquear_cuenta_por_id,
    config_banco,
    consumo_bloqueado,
    evento,
    exigir_clave_privada,
    fecha_local,
    movimiento,
    sumar_consumo,
    validar_limites,
)

MENSAJES = {
    "CUENTA_NO_EXISTE": "La cuenta destino no existe en este banco",
    "CUENTA_INACTIVA": "La cuenta de origen o de destino está bloqueada o cerrada",
    "FONDOS_INSUFICIENTES": "El saldo disponible no alcanza",
    "LIMITE_EXCEDIDO": "Se supera el límite por operación o el límite diario",
}
EN_CURSO = ("RESERVADA", "PENDIENTE")


def transferir(
    db: Session, titular_id: int, datos: SolicitudTransferencia, idempotency_key: str
) -> Transferencia:
    """Ejecuta la transferencia y devuelve su registro.

    Un rechazo local lanza ApiError con el código del catálogo (también en los reintentos).
    Una interbancaria puede volver COMPLETADA, FALLIDA (rechazada por el destino) o PENDIENTE.
    """
    # El titular entra en el hash: la misma clave usada por otro cliente es un conflicto.
    request_hash = hash_solicitud({**datos.model_dump(mode="json"), "titular_id": titular_id})
    previa = _buscar_previa(db, idempotency_key, request_hash)
    if previa is not None:
        return _resultado(previa)

    if datos.banco_destino == get_settings().banco_id:
        if datos.cuenta_origen == datos.cuenta_destino:
            raise ApiError("SOLICITUD_INVALIDA", "La cuenta de origen y de destino son la misma")
        ejecutar = _interna
    else:
        banco_registrado(db, datos.banco_destino)
        exigir_clave_privada()
        ejecutar = _reservar

    try:
        transferencia = ejecutar(db, titular_id, datos, idempotency_key, request_hash)
        db.commit()
    except IntegrityError:
        # Otra solicitud con la misma clave llegó primero: nada de esta se aplicó.
        db.rollback()
        previa = _buscar_previa(db, idempotency_key, request_hash)
        if previa is None:
            raise
        return _resultado(previa)
    except BaseException:
        db.rollback()
        raise

    if transferencia.estado == "RESERVADA":
        transferencia = enviar_credito(db, transferencia.id)
    return _resultado(transferencia)


def _buscar_previa(db: Session, clave: str, request_hash: str) -> Transferencia | None:
    previa = db.scalar(select(Transferencia).where(Transferencia.idempotency_key == clave))
    if previa is not None and previa.request_hash != request_hash:
        raise ApiError("CONFLICTO_IDEMPOTENCIA", "La Idempotency-Key ya se usó con otros datos")
    return previa


def _resultado(t: Transferencia) -> Transferencia:
    if t.estado == "RECHAZADA":
        raise ApiError(t.motivo_rechazo, MENSAJES.get(t.motivo_rechazo, "Transferencia rechazada"))
    return t


def _nueva(datos: SolicitudTransferencia, clave: str, request_hash: str, tipo: str, origen: Cuenta, fecha) -> Transferencia:
    return Transferencia(
        transfer_id=str(uuid.uuid4()),
        idempotency_key=clave,
        request_hash=request_hash,
        tipo=tipo,
        cuenta_origen_id=origen.id,
        banco_destino=datos.banco_destino,
        cuenta_destino=datos.cuenta_destino,
        importe=datos.importe,
        concepto=datos.concepto,
        fecha_local=fecha,
    )


def _consumo_de_hoy(db: Session, cfg: ConfigBanco, origen: Cuenta):
    fecha = fecha_local(cfg)
    consumo = consumo_bloqueado(db, origen.id, fecha)
    return fecha, consumo, (consumo.total if consumo else 0)


# --- Interna ---------------------------------------------------------------------------------
def _interna(
    db: Session, titular_id: int, datos: SolicitudTransferencia, clave: str, request_hash: str
) -> Transferencia:
    cuentas = {n: bloquear_cuenta(db, n) for n in sorted([datos.cuenta_origen, datos.cuenta_destino])}
    origen, destino = cuentas[datos.cuenta_origen], cuentas[datos.cuenta_destino]
    if origen is None or origen.titular_id != titular_id:
        raise ApiError("PROHIBIDO", "La cuenta de origen no pertenece al usuario")

    cfg = config_banco(db)
    fecha, consumo, usado_hoy = _consumo_de_hoy(db, cfg, origen)
    t = _nueva(datos, clave, request_hash, "INTERNA", origen, fecha)
    t.cuenta_destino_id = destino.id if destino else None

    if origen.estado != "ACTIVA":
        motivo = "CUENTA_INACTIVA"
    elif destino is None:
        motivo = "CUENTA_NO_EXISTE"
    elif destino.estado != "ACTIVA":
        motivo = "CUENTA_INACTIVA"
    else:
        motivo = validar_limites(cfg, origen, datos.importe, cfg.max_transferencia, usado_hoy)

    if motivo:
        t.estado, t.motivo_rechazo = "RECHAZADA", motivo
    else:
        origen.saldo -= datos.importe
        destino.saldo += datos.importe
        movimiento(db, origen, "DEBITO", datos.importe, "TRANSFERENCIA", t.transfer_id)
        movimiento(db, destino, "CREDITO", datos.importe, "TRANSFERENCIA", t.transfer_id)
        sumar_consumo(db, consumo, origen.id, fecha, datos.importe)
        t.estado = "COMPLETADA"

    db.add(t)
    evento(db, "TRANSFERENCIA", t.transfer_id, t.estado, codigo=t.motivo_rechazo)
    db.flush()  # la UNIQUE de idempotency_key salta acá si hubo una carrera
    return t


# --- Interbancaria: paso 1, reserva ------------------------------------------------------------
def _reservar(
    db: Session, titular_id: int, datos: SolicitudTransferencia, clave: str, request_hash: str
) -> Transferencia:
    origen = bloquear_cuenta(db, datos.cuenta_origen)
    if origen is None or origen.titular_id != titular_id:
        raise ApiError("PROHIBIDO", "La cuenta de origen no pertenece al usuario")

    cfg = config_banco(db)
    fecha, consumo, usado_hoy = _consumo_de_hoy(db, cfg, origen)
    t = _nueva(datos, clave, request_hash, "INTERBANCARIA", origen, fecha)

    if origen.estado != "ACTIVA":
        motivo = "CUENTA_INACTIVA"
    else:
        motivo = validar_limites(cfg, origen, datos.importe, cfg.max_transferencia, usado_hoy)

    if motivo:
        t.estado, t.motivo_rechazo = "RECHAZADA", motivo
    else:
        origen.saldo_reservado += datos.importe
        movimiento(db, origen, "RESERVA", datos.importe, "TRANSFERENCIA", t.transfer_id)
        # La reserva ya ocupa cupo del límite diario: si no, otra operación vería un total menor.
        sumar_consumo(db, consumo, origen.id, fecha, datos.importe)
        t.estado = "RESERVADA"

    db.add(t)
    evento(db, "TRANSFERENCIA", t.transfer_id, t.estado, codigo=t.motivo_rechazo)
    db.flush()
    return t


# --- Interbancaria: pasos 2 a 4 ----------------------------------------------------------------
def enviar_credito(db: Session, transferencia_id: int) -> Transferencia:
    """Paso 2: envía el crédito al destino. Si no hay respuesta clara, reconcilia en el acto."""
    t = db.get(Transferencia, transferencia_id)
    resultado = _interpretar_credito(_enviar(db, t))
    if resultado is None:
        return reconciliar(db, transferencia_id)
    return _aplicar(db, transferencia_id, *resultado)


def reconciliar(db: Session, transferencia_id: int) -> Transferencia:
    """Paso 4: consulta el estado real en el destino antes de decidir (doc 02 §4)."""
    t = db.get(Transferencia, transferencia_id)
    if t.estado not in EN_CURSO:
        return t
    banco = banco_registrado(db, t.banco_destino)
    consulta = remoto.llamar(banco, "GET", f"/interbancario/creditos/{t.transfer_id}")

    if consulta.tipo == "ERROR" and consulta.codigo == "NO_ENCONTRADO":
        # El destino confirma que no lo recibió: reenviar es seguro (idempotente por transfer_id).
        if t.intentos_envio >= get_settings().reconciliacion_max_intentos:
            return _aplicar(db, transferencia_id, "RECHAZADO", "NO_ENCONTRADO", "sin crédito en el destino tras los reintentos")
        resultado = _interpretar_credito(_enviar(db, t))
    elif consulta.tipo == "OK":
        resultado = _interpretar_credito(consulta)
    else:
        resultado = None

    if resultado is None:
        return _aplicar(db, transferencia_id, None, None)
    return _aplicar(db, transferencia_id, *resultado)


def _enviar(db: Session, t: Transferencia) -> remoto.Respuesta:
    banco = banco_registrado(db, t.banco_destino)
    origen = db.get(Cuenta, t.cuenta_origen_id)
    t.intentos_envio += 1
    t.ultimo_intento_en = _ahora()
    db.commit()
    cuerpo = {
        "transfer_id": t.transfer_id,
        "cuenta_destino": t.cuenta_destino,
        "banco_origen": get_settings().banco_id,
        "cuenta_origen": origen.numero_cuenta,
        "importe": t.importe,
        "moneda": "PYG",
        "concepto": t.concepto,
    }
    return remoto.llamar(banco, "POST", "/interbancario/creditos", cuerpo, t.transfer_id)


def _interpretar_credito(r: remoto.Respuesta) -> tuple[str, str | None, str | None] | None:
    """(estado remoto, motivo, detalle) o None si no se sabe qué pasó."""
    if r.tipo == "OK":
        estado = r.datos.get("estado")
        if estado == "ACREDITADO":
            return "ACREDITADO", None, None
        if estado == "RECHAZADO":
            motivo = r.datos.get("motivo_rechazo")
            return "RECHAZADO", motivo, motivo
        return None  # PENDIENTE u otro valor: todavía no hay resultado
    if r.tipo == "ERROR":
        # Rechazo de protocolo (firma, formato, banco no reconocido): el destino no acreditó.
        return "RECHAZADO", r.codigo, r.datos.get("mensaje")
    return None


def _aplicar(
    db: Session,
    transferencia_id: int,
    estado_remoto: str | None,
    motivo: str | None,
    detalle: str | None = None,
) -> Transferencia:
    """Pasa la transferencia a su estado final (o PENDIENTE) bajo bloqueo.

    El bloqueo de la fila evita que el job, el endpoint manual y el flujo normal resuelvan
    dos veces la misma transferencia. Orden de bloqueo: transferencia, cuenta, consumo.
    """
    try:
        t = db.scalar(
            select(Transferencia)
            .where(Transferencia.id == transferencia_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if t.estado not in EN_CURSO:
            db.commit()
            return t
        anterior = t.estado

        if estado_remoto == "ACREDITADO":
            origen = bloquear_cuenta_por_id(db, t.cuenta_origen_id)
            origen.saldo -= t.importe
            origen.saldo_reservado -= t.importe
            movimiento(db, origen, "DEBITO_RESERVA", t.importe, "TRANSFERENCIA", t.transfer_id)
            t.estado, t.proximo_reintento_en = "COMPLETADA", None
        elif estado_remoto == "RECHAZADO":
            origen = bloquear_cuenta_por_id(db, t.cuenta_origen_id)
            origen.saldo_reservado -= t.importe
            movimiento(db, origen, "LIBERACION_RESERVA", t.importe, "TRANSFERENCIA", t.transfer_id)
            consumo = consumo_bloqueado(db, origen.id, t.fecha_local)
            if consumo:
                consumo.total = max(consumo.total - t.importe, 0)
            t.estado, t.proximo_reintento_en = "FALLIDA", None
            t.motivo_rechazo = codigo_catalogo(motivo)
        else:
            espera = min(15 * 2 ** max(t.intentos_envio - 1, 0), 600)
            t.estado = "PENDIENTE"
            t.proximo_reintento_en = _ahora() + timedelta(seconds=espera)

        if t.estado != anterior:
            evento(db, "TRANSFERENCIA", t.transfer_id, t.estado, anterior, t.motivo_rechazo, detalle)
        db.commit()
        return t
    except BaseException:
        db.rollback()
        raise


# --- Consultas para el frontend ----------------------------------------------------------------
def obtener_propia(db: Session, titular_id: int, transfer_id: str) -> tuple[Transferencia, str]:
    """La transferencia y el número de cuenta origen, solo si la origen es del titular."""
    fila = db.execute(
        select(Transferencia, Cuenta.numero_cuenta)
        .join(Cuenta, Cuenta.id == Transferencia.cuenta_origen_id)
        .where(Transferencia.transfer_id == transfer_id, Cuenta.titular_id == titular_id)
    ).first()
    if fila is None:
        # Mismo error si no existe o es de otro: no se delata qué transferencias existen.
        raise ApiError("NO_ENCONTRADO", "No existe esa transferencia")
    return fila[0], fila[1]


def pendientes_para_reconciliar(db: Session, ahora: datetime) -> list[int]:
    """PENDIENTE con reintento vencido, o RESERVADA "colgada" (se cayó el proceso antes de enviar)."""
    colgada = ahora - timedelta(seconds=60)
    filas = db.scalars(
        select(Transferencia.id).where(
            Transferencia.tipo == "INTERBANCARIA",
            (
                (Transferencia.estado == "PENDIENTE")
                & (
                    Transferencia.proximo_reintento_en.is_(None)
                    | (Transferencia.proximo_reintento_en <= ahora)
                )
            )
            | ((Transferencia.estado == "RESERVADA") & (Transferencia.actualizado_en < colgada)),
        )
    )
    return list(filas)


def _ahora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)
