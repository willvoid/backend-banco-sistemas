"""Esquemas según 05_openapi_v2.yaml, más la API propia de este banco.

Los topes de importe de transferencias y retiros NO se validan aquí a propósito: superarlos
debe responder LIMITE_EXCEDIDO (409), no SOLICITUD_INVALIDA (400). Los valida la lógica
de negocio contra config_banco. La excepción es SolicitudCredito: el OpenAPI fija
maximum 10.000.000 para el crédito entrante, así que ahí sí es un error de formato.
"""

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, EmailStr, Field

# MySQL devuelve DATETIME sin zona; la base trabaja en UTC. Se marca como UTC al responder.
FechaUTC = Annotated[
    datetime, AfterValidator(lambda d: d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d)
]

# Longitudes de las columnas de la base: sin esto, un valor largo terminaría en un 500.
NumeroCuenta = Annotated[str, Field(min_length=1, max_length=30)]
BancoId = Annotated[str, Field(min_length=1, max_length=10)]
Concepto = Annotated[str, Field(max_length=255)]
# El concepto que manda OTRO banco se recorta en vez de rechazarse: el contrato no le fija
# un largo y rechazar un crédito por eso sería imponerle una regla a los otros grupos.
ConceptoEntrante = Annotated[str, BeforeValidator(lambda v: v[:255] if isinstance(v, str) else v)]
TipoCuenta = Literal["CUENTA_CORRIENTE", "CAJA_AHORRO"]
EstadoCuenta = Literal["ACTIVA", "BLOQUEADA", "CERRADA"]
Pin = Annotated[str, Field(pattern=r"^\d{4}$")]


class ErrorOut(BaseModel):
    error: str
    mensaje: str


# --- Créditos interbancarios (este banco como destino) ---------------------------------
class SolicitudCredito(BaseModel):
    transfer_id: UUID
    cuenta_destino: NumeroCuenta
    banco_origen: BancoId
    cuenta_origen: NumeroCuenta
    importe: int = Field(ge=1, le=10_000_000, description="Guaraníes, entero")
    moneda: Literal["PYG"]
    concepto: ConceptoEntrante | None = None


class CreditoOut(BaseModel):
    transfer_id: UUID
    estado: Literal["ACREDITADO", "RECHAZADO", "PENDIENTE"]
    motivo_rechazo: str | None = None
    fecha_hora: FechaUTC | None = None


# --- Cuentas ---------------------------------------------------------------------------
class CuentaOut(BaseModel):
    banco_id: str
    numero_cuenta: str
    estado: EstadoCuenta
    titular: str | None = None


# --- Cajero (este banco como emisor) ---------------------------------------------------
class SolicitudAutorizacionCajero(BaseModel):
    operacion_id: UUID
    banco_cuenta: BancoId
    numero_cuenta: NumeroCuenta
    pin: str = Field(max_length=72, repr=False, description="Nunca registrar en logs ni en auditoría")
    importe: int = Field(ge=1)
    moneda: Literal["PYG"] = "PYG"


class AutorizacionCajeroOut(BaseModel):
    operacion_id: UUID
    estado: Literal["AUTORIZADO", "RECHAZADO", "PENDIENTE"]
    motivo_rechazo: str | None = None
    fecha_hora: FechaUTC | None = None


# --- Transferencias (frontend propio) ----------------------------------------------------
class SolicitudTransferencia(BaseModel):
    cuenta_origen: NumeroCuenta
    banco_destino: BancoId
    cuenta_destino: NumeroCuenta
    importe: int = Field(ge=1)
    concepto: Concepto | None = None


class TransferenciaOut(BaseModel):
    transfer_id: UUID
    estado: Literal["RECIBIDA", "RESERVADA", "COMPLETADA", "FALLIDA", "PENDIENTE", "RECHAZADA"]
    motivo_rechazo: str | None = None
    tipo: Literal["INTERNA", "INTERBANCARIA"]
    cuenta_origen: str
    banco_destino: str
    cuenta_destino: str
    importe: int
    concepto: str | None = None
    fecha_hora: FechaUTC | None = None


class BancoOut(BaseModel):
    banco_id: str
    nombre: str


class DestinoOut(BaseModel):
    banco: str
    numero_cuenta: str
    titular: str | None = None
    activa: bool


class MovimientoOut(BaseModel):
    id: str = Field(description="transfer_id u operacion_id de la operación")
    tipo: Literal["TRANSFERENCIA_INTERNA", "TRANSFERENCIA_INTERBANCARIA", "CREDITO_INTERBANCARIO", "RETIRO_CAJERO"]
    direccion: Literal["ENTRANTE", "SALIENTE"]
    importe: int
    estado: str
    motivo_rechazo: str | None = None
    banco_contraparte: str | None = None
    cuenta_contraparte: str | None = None
    concepto: str | None = None
    fecha_hora: FechaUTC


class MovimientosOut(BaseModel):
    movimientos: list[MovimientoOut]
    siguiente_cursor: str | None = None


# --- Login, registro y perfil (frontend propio) ------------------------------------------
class LoginIn(BaseModel):
    documento: str = Field(min_length=1, max_length=30, description="C.I. del titular")
    password: str = Field(min_length=1, max_length=72, repr=False)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Segundos hasta el tope absoluto de la sesión")
    inactividad_seg: int = Field(description="Segundos sin actividad tras los cuales se cierra la sesión")


class RegistroIn(BaseModel):
    documento: str = Field(pattern=r"^\d{5,12}$", description="C.I., solo dígitos")
    nombre: str = Field(min_length=1, max_length=150)
    password: str = Field(min_length=8, max_length=72, repr=False)
    email: EmailStr | None = None
    telefono: str | None = Field(default=None, max_length=30)
    tipo_cuenta: TipoCuenta = "CAJA_AHORRO"


class RegistroOut(TokenOut):
    numero_cuenta: str


class CambioPasswordIn(BaseModel):
    password_actual: str = Field(min_length=1, max_length=72, repr=False)
    password_nueva: str = Field(min_length=8, max_length=72, repr=False)


class PerfilIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=150)
    email: EmailStr | None = None
    telefono: str | None = Field(default=None, max_length=30)


class CuentaPropiaOut(BaseModel):
    numero_cuenta: str
    tipo: TipoCuenta
    alias: str | None = None
    estado: EstadoCuenta
    saldo: int
    saldo_disponible: int


class PerfilOut(BaseModel):
    nombre: str
    documento: str
    email: str | None = None
    telefono: str | None = None
    cuentas: list[CuentaPropiaOut]


class NuevaCuentaIn(BaseModel):
    tipo: TipoCuenta


class AliasIn(BaseModel):
    alias: str = Field(pattern=r"^[a-z0-9._-]{3,30}$", description="Minúsculas, dígitos, '.', '_' o '-'")


# --- Cajero propio (interfaz del cajero de este banco, X-Atm-Key) -------------------------
class PinValidarIn(BaseModel):
    numero_cuenta: NumeroCuenta
    pin: str = Field(max_length=72, repr=False)


class PinValidarOut(BaseModel):
    valido: bool
    motivo_rechazo: str | None = None


class CuentaCajeroOut(BaseModel):
    banco_id: str
    numero_cuenta: str
    titular: str | None = None
    estado: EstadoCuenta
    tipo: str | None = None
    saldo: int | None = Field(default=None, description="Solo para cuentas propias; null = no disponible")


class SaldoCajeroIn(BaseModel):
    banco_cuenta: BancoId
    numero_cuenta: NumeroCuenta
    pin: str = Field(max_length=72, repr=False, description="Se valida solo en tarjetas propias; nunca se guarda")


class SaldoCajeroOut(BaseModel):
    banco_id: str
    numero_cuenta: str
    titular: str | None = None
    estado: EstadoCuenta
    saldo: int | None = Field(default=None, description="Saldo disponible; null = el banco emisor no lo informa")
    pin_verificado: bool = Field(description="True solo en tarjetas propias: el contrato no permite validar el PIN de otro banco sin retirar")


# --- Back office (X-Admin-Key) -------------------------------------------------------------
class CuentaNuevaAdminIn(BaseModel):
    documento: str = Field(pattern=r"^\d{5,12}$")
    nombre: str = Field(min_length=1, max_length=150, description="Se usa si el titular no existe")
    numero_cuenta: NumeroCuenta | None = Field(default=None, description="Si se omite, se genera")
    tipo: TipoCuenta = "CUENTA_CORRIENTE"
    saldo_inicial: int = Field(default=0, ge=0)
    pin: Pin | None = None


class EstadoIn(BaseModel):
    estado: EstadoCuenta


class PinIn(BaseModel):
    pin: Pin


class CuentaAdminOut(BaseModel):
    numero_cuenta: str
    titular: str
    documento: str
    tipo: TipoCuenta
    estado: EstadoCuenta
    saldo: int
    tiene_pin: bool
