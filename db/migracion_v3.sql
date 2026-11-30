-- Para bases ya creadas con una versión anterior del esquema (después de migracion_sesiones.sql).
-- Agrega banca personal (tipo y alias de cuenta, email y teléfono), deja opcional la sesión
-- en retiros_cajero y actualiza PIN_INCORRECTO, que ahora es oficial (doc 02 §6, HTTP 403).
USE banco_familiar;

ALTER TABLE titulares
  ADD COLUMN email    VARCHAR(150) NULL AFTER documento,
  ADD COLUMN telefono VARCHAR(30)  NULL AFTER email;

ALTER TABLE cuentas
  ADD COLUMN tipo  ENUM('CUENTA_CORRIENTE','CAJA_AHORRO') NOT NULL DEFAULT 'CUENTA_CORRIENTE' AFTER titular_id,
  ADD COLUMN alias VARCHAR(30) NULL UNIQUE AFTER tipo;

ALTER TABLE retiros_cajero MODIFY sesion_id BIGINT UNSIGNED NULL;

UPDATE codigos_error
   SET http_status = 403, descripcion = 'El PIN no coincide con el de la cuenta (solo cajero)', es_oficial = TRUE
 WHERE codigo = 'PIN_INCORRECTO';

CREATE OR REPLACE VIEW v_cuentas AS
SELECT c.numero_cuenta, t.nombre AS titular, c.tipo, c.alias, c.estado,
       c.saldo, c.saldo_reservado, c.saldo - c.saldo_reservado AS saldo_disponible
FROM cuentas c JOIN titulares t ON t.id = c.titular_id;
