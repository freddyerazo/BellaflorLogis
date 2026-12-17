-- ============================================================
--  045_courier_correos_cliente.sql
--  Fedex-Ups See: registro de los correos de estado de envio enviados
--  al cliente, uno por factura comercial (dartis_ventas.id_comercializadora).
--  Se escribe despues de que Gmail acepta el envio: si el correo falla,
--  no queda registrado. Se guarda cada envio (no solo el ultimo) para
--  tener el historial de reenvios.
-- ============================================================

CREATE TABLE IF NOT EXISTS courier_correos_cliente (
    id                  BIGSERIAL PRIMARY KEY,
    id_comercializadora INTEGER     NOT NULL,
    enviado_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    destinatarios       TEXT[]      NOT NULL DEFAULT '{}',
    asunto              TEXT
);

CREATE INDEX IF NOT EXISTS courier_correos_cliente_ic_idx
    ON courier_correos_cliente (id_comercializadora, enviado_at DESC);

-- Igual que la 044: sin politica = solo la conexion propia de BLIS.
ALTER TABLE courier_correos_cliente ENABLE ROW LEVEL SECURITY;
