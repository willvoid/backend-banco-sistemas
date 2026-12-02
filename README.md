# API del banco (FastAPI) — Sistema Bancario Distribuido Simulado

Implementa el contrato del BCP simulado (docs 01-06, `05_openapi_v2.yaml`) sobre la base
`banco_familiar` (MySQL 8.0.16+), más una API propia para el frontend, el cajero y el back office.

## Puesta en marcha (VS Code)

1. Abrir **esta carpeta** (`banco_api`) en VS Code y aceptar las extensiones recomendadas.
2. Entorno y dependencias (ya hay un `.venv` creado). Para recrearlo: tarea **Crear entorno e instalar dependencias**
   (`Ctrl+Shift+P` → *Tasks: Run Task*), o en la terminal:
   ```powershell
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
3. Base de datos: ejecutar `db/schema_banco_familiar.sql` en MySQL (Workbench o consola). Crea la base y datos de prueba.
   Si la base ya existía, aplicar en orden las migraciones que falten: `db/migracion_sesiones.sql`, `db/migracion_v3.sql`.
4. Configurar `.env` (copiado de `.env.example`): `DB_PASSWORD`, `BANCO_ID`, `JWT_SECRET`, `ADMIN_API_KEY`, `ATM_API_KEY`.
5. Claves Ed25519: `python -m scripts.generar_claves`. La **privada no se comparte**. La pública se entrega al
   BCP en el formato oficial (base64 de 32 bytes, queda en `keys/publica.b64`; `--mostrar` la vuelve a imprimir).
6. Registro de bancos: cuando el BCP reparta `06_registro_bancos_v2.json`, cargarlo con
   `python -m scripts.importar_registro ruta/06_registro_bancos_v2.json` (llena la tabla `bancos`).
7. Ejecutar: `F5` → *API: uvicorn (debug)* (puerto 8001), o la tarea **Ejecutar API**.
   Documentación interactiva en <http://127.0.0.1:8001/docs>; salud en `/health`.
8. Tests: tarea **Tests** o `python -m pytest`. Los que necesitan MySQL se saltean si no se define
   `TEST_MYSQL_PORT`. Usan la base `banco_test`, que **se borra y se recrea**:
   ```powershell
   $env:TEST_MYSQL_PORT=3306; $env:TEST_MYSQL_PASSWORD="tu_clave"; python -m pytest
   ```

## Estructura

```
app/
  main.py            app FastAPI, routers, /health, job de reconciliación
  config.py          variables de entorno (.env)
  database.py        engine SQLAlchemy, sesión UTC
  models.py          modelos ORM (el esquema real es db/*.sql)
  schemas.py         esquemas Pydantic del OpenAPI y de la API propia
  errors.py          ApiError + formato {"error","mensaje"}
  firma.py           cadena canónica, firmar/verificar Ed25519, formato de clave del doc 06
  dependencies.py    verificar_firma (bancos), X-Admin-Key y X-Atm-Key
  banco_client.py    llamar_banco(): cliente firmado hacia otros bancos
  routers/           interbancario, cuentas, cajero (contrato); auth, transferencias, banca,
                     cajero_propio, admin (API propia)
  services/          lógica de negocio: transferencias, creditos, cajero, banca, admin,
                     remoto (cómo leer respuestas de otros bancos), reconciliacion
scripts/             generar_claves, importar_registro, cliente_prueba, crear_usuario, cargar_credenciales_prueba
tests/               sin MySQL: firma, errores, login. Con MySQL: todo lo demás
db/                  schema_banco_familiar.sql y migraciones
```

## Estado

| Parte | Endpoints | Estado |
|---|---|---|
| Contrato (otros bancos, con firma) | `POST/GET /interbancario/creditos`, `GET /cuentas/{n}`, `POST/GET /cajero/autorizaciones` | hecho |
| Transferencias (frontend) | `POST /transferencias` (interna e interbancaria), `GET /transferencias/{id}`, `POST /transferencias/{id}/reconciliar`, `GET /transferencias/resolver-destino` | hecho |
| Login y perfil | `POST /auth/login`, `/auth/logout`, `/auth/registro`, `GET/PATCH /auth/me`, `POST /auth/me/cuentas`, `POST /auth/cambiar-password` | hecho |
| Banca personal | `GET /bancos`, `PATCH /cuentas/{n}/alias`, `GET /cuentas/{n}/movimientos` | hecho |
| Cajero propio (`X-Atm-Key`) | `POST/GET /cajero/operaciones`, `POST /cajero/pin/validar`, `GET /cajero/cuentas/{n}`, `POST /cajero/saldo` | hecho |
| Back office (`X-Admin-Key`) | `POST /admin/cuentas`, `GET /admin/cuentas/{n}`, `PATCH /admin/cuentas/{n}/estado`, `PATCH /admin/cuentas/{n}/pin` | hecho |

Verificado de punta a punta con dos instancias reales (BCO2 y BCO1) con claves en el formato del doc 06:
transferencias en ambos sentidos, retiros con tarjeta de otro banco, rechazos, firma inválida y un banco
caído que se recupera (la transferencia queda PENDIENTE y el job la completa sola).

## Transferencias (`POST /transferencias`)

Requiere `Authorization: Bearer <token>` y el header `Idempotency-Key` (un UUID nuevo por cada transferencia
que el usuario confirma; los reintentos de esa misma operación usan la misma clave).

```json
{"cuenta_origen": "1001", "banco_destino": "BCO1", "cuenta_destino": "2001", "importe": 150000, "concepto": "opcional"}
```

- Validaciones, en orden: cuenta origen activa → (interna: destino existe y activa) → tope por operación
  (10.000.000) → límite diario combinado → saldo disponible. Un rechazo local responde el error del catálogo
  (`PROHIBIDO` 403 si la cuenta no es del usuario; `CUENTA_INACTIVA`, `LIMITE_EXCEDIDO`, `FONDOS_INSUFICIENTES` 409).
- **Interna** (`banco_destino` = este banco): una transacción, bloquea ambas cuentas en orden → `COMPLETADA`.
- **Interbancaria** (doc 02 §4): reserva el importe (`saldo_reservado`, ocupa cupo diario), envía el crédito firmado
  y responde `COMPLETADA`, `FALLIDA` (el destino la rechazó: reserva liberada, `motivo_rechazo`) o `PENDIENTE`.
- **Sin respuesta del destino** no se asume nada: consulta `GET /interbancario/creditos/{id}`; si el destino no
  lo tiene, lo reenvía (es idempotente); si tampoco responde queda `PENDIENTE` con la plata reservada.
  Un job cada `RECONCILIACION_INTERVALO_SEG` (30 s) la resuelve, con espera creciente entre intentos; tras
  `RECONCILIACION_MAX_INTENTOS` (5) envíos sin registro en el destino, queda `FALLIDA` y libera la reserva.
- Respuestas del destino: `200` = procesó; `4xx` con código (salvo 409) = rechazo sin procesar; timeout, red,
  `5xx`, `409` o respuesta ilegible = ambiguo → se consulta.

## Créditos recibidos (`POST /interbancario/creditos`)

Lo llama otro banco, firmado. Siempre responde **200** con `ACREDITADO` o `RECHAZADO` + `motivo_rechazo`
(`CUENTA_NO_EXISTE`, `CUENTA_INACTIVA`). Idempotencia por `(banco_origen, transfer_id)`; mismo id con otros datos →
`409`. `banco_origen` debe coincidir con `X-Bank-Id`. Importe máximo 10.000.000 (OpenAPI) → si no, `400`.
El concepto de más de 255 caracteres se recorta en vez de rechazarse.

## Retiros de cajero

- **Como emisor** (`POST /cajero/autorizaciones`, doc 03): valida en orden cuenta existe → PIN → activa → tope por
  retiro (1.500.000) → límite diario → saldo. Siempre `200` con `AUTORIZADO` o `RECHAZADO` (`PIN_INCORRECTO`, etc.).
  Idempotente por `(banco del cajero, operacion_id)`. El PIN no se guarda en ningún lado.
- **Cajero propio** (`/cajero/operaciones`, `X-Atm-Key`): tarjeta propia → se resuelve acá, sin red. Tarjeta de otro
  banco → este backend firma y llama al emisor (la clave privada nunca sale del servidor). Sin respuesta queda
  `PENDIENTE`: consultar `GET /cajero/operaciones/{id}` antes de entregar efectivo. Nunca se reenvía solo (habría
  que guardar el PIN). `POST /cajero/pin/validar` existe solo para tarjetas propias.
- **Consulta de saldo** (`POST /cajero/saldo`, `X-Atm-Key`), cuerpo `{"banco_cuenta", "numero_cuenta", "pin"}`:
  - Tarjeta propia: valida el PIN y devuelve el saldo disponible (saldo menos lo reservado). Errores:
    `CUENTA_NO_EXISTE` 404, `PIN_INCORRECTO` 403, `CUENTA_INACTIVA` 409.
  - Tarjeta de otro banco: el contrato no tiene consulta de saldo ni forma de validar un PIN sin retirar. El PIN no
    se envía; se consulta `GET /cuentas/{n}` al emisor y `saldo` viene solo si ese banco lo informa (si no, `null`).
  - `pin_verificado` es `true` solo en tarjetas propias. Las 3 oportunidades de PIN las cuenta la app.

## Banca personal

- `POST /auth/registro`: cliente nuevo + primera cuenta (saldo 0) + sesión. Si el documento ya es de un titular,
  `409 DOCUMENTO_REGISTRADO` (nadie puede apropiarse de las cuentas de otro sabiendo su C.I.).
- Cuentas `CUENTA_CORRIENTE` o `CAJA_AHORRO`, hasta 5 por cliente. Alias `^[a-z0-9._-]{3,30}$`, único en este banco
  (no viaja a otros bancos: el contrato solo conoce banco_id + número de cuenta).
- `GET /cuentas/{n}/movimientos`: más nuevo primero, con `direccion` (ENTRANTE/SALIENTE), filtros `tipo`, `desde`,
  `hasta`, y paginación con `siguiente_cursor`. Los créditos entrantes rechazados no aparecen.
- `GET /transferencias/resolver-destino?banco=&identificador=`: en este banco acepta número o alias; en otro banco
  consulta su `GET /cuentas/{n}` firmado.

## Back office (`X-Admin-Key`)

Alta de cuentas (crea el titular si no existe; un saldo inicial queda como movimiento `AJUSTE`), cambio de estado y
de PIN. `ADMIN_API_KEY` y `ATM_API_KEY` deben ser distintas; vacías, esas rutas responden `503`.

## Login del frontend (JWT)

Documento (C.I.) + contraseña → token `Authorization: Bearer <token>`. Crear usuarios con
`python -m scripts.crear_usuario <documento>` o, solo en desarrollo, `python -m scripts.cargar_credenciales_prueba`
(los valores de prueba están como constantes dentro del script).

La sesión se cierra tras `INACTIVIDAD_SEG` (300 s) sin actividad o a los `JWT_MINUTOS` (30) del login →
`401 SESION_EXPIRADA`. `POST /auth/logout` la cierra; cambiar la contraseña cierra las demás sesiones. Contraseñas
y PIN con bcrypt; tras 5 fallos seguidos el usuario se bloquea 15 min.

## Probar una llamada firmada

Cargar la clave pública en la fila del banco que vas a simular (ej. `BCO1`) y:

```powershell
python -m scripts.cliente_prueba GET /cuentas/1001 --banco BCO1
```

(En Git Bash anteponer `MSYS_NO_PATHCONV=1`, si no convierte `/cuentas/...` en una ruta de Windows.)

## Notas de interoperabilidad

- **Clave pública:** formato oficial base64 de 32 bytes (doc 02 §1, doc 06). Se acepta también PEM.
- **Cadena canónica en GET:** cuerpo vacío, la cadena termina en `\n` (igual que BCO3).
- **`PIN_INCORRECTO`:** oficial desde el 31/10, HTTP 403; en `POST /cajero/autorizaciones` viaja dentro de un 200.
- **Tope del retiro:** el OpenAPI pone `maximum: 1500000` en el importe de cajero, pero el caso 17 del plan pide
  `RECHAZADO LIMITE_EXCEDIDO`; se valida como regla de negocio (200 RECHAZADO), no como error de formato.
