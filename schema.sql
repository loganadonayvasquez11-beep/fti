





PRAGMA foreign_keys = ON;


CREATE TABLE IF NOT EXISTS usuarios (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario    TEXT NOT NULL UNIQUE,
    nombre     TEXT NOT NULL,
    clave_hash TEXT NOT NULL,
    rol        TEXT NOT NULL CHECK (rol IN ('admin', 'vendedor')),
    telefono   TEXT DEFAULT '',
    email      TEXT DEFAULT '',
    activo     INTEGER NOT NULL DEFAULT 1,
    creado     TEXT NOT NULL,

    tipo_vendedor TEXT NOT NULL DEFAULT 'normal' CHECK (tipo_vendedor IN ('especial', 'normal'))
);


CREATE TABLE IF NOT EXISTS notificaciones_push (
    endpoint      TEXT PRIMARY KEY,
    usuario_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    clave_publica TEXT NOT NULL,
    clave_auth    TEXT NOT NULL,
    creado        TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS configuracion (
    clave TEXT PRIMARY KEY,
    valor TEXT
);


CREATE TABLE IF NOT EXISTS categorias (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    prefijo TEXT UNIQUE,
    activo INTEGER NOT NULL DEFAULT 1
);


CREATE TABLE IF NOT EXISTS productos (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo           TEXT NOT NULL UNIQUE,
    nombre           TEXT NOT NULL,
    imagen           TEXT DEFAULT NULL,
    categoria_id     INTEGER REFERENCES categorias(id),
    propietario      TEXT NOT NULL DEFAULT 'Francisco'
                     CHECK (propietario IN ('Francisco', 'Marcelis')),
    unidad           TEXT NOT NULL DEFAULT 'und',
    costo_usd        REAL NOT NULL DEFAULT 0,
    precio_mayor_usd REAL NOT NULL DEFAULT 0,
    stock            REAL NOT NULL DEFAULT 0,
    stock_minimo     REAL NOT NULL DEFAULT 0,
    vendidos         REAL NOT NULL DEFAULT 0,
    activo           INTEGER NOT NULL DEFAULT 1,
    creado           TEXT NOT NULL
);



CREATE TABLE IF NOT EXISTS clientes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    vendedor_id        INTEGER NOT NULL REFERENCES usuarios(id),
    nombre             TEXT NOT NULL,
    documento          TEXT DEFAULT '',
    telefono           TEXT DEFAULT '',
    direccion          TEXT DEFAULT '',
    tipo_pago          TEXT NOT NULL DEFAULT 'contado' CHECK (tipo_pago IN ('contado', 'credito')),
    dias_credito       INTEGER NOT NULL DEFAULT 0,
    limite_credito_usd REAL NOT NULL DEFAULT 0,
    activo             INTEGER NOT NULL DEFAULT 1,
    creado             TEXT NOT NULL,

    color              TEXT DEFAULT NULL CHECK (color IN ('verde', 'amarillo', 'rojo'))
);


CREATE TABLE IF NOT EXISTS ventas (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    numero           TEXT,
    fecha            TEXT NOT NULL,
    cliente_id       INTEGER NOT NULL REFERENCES clientes(id),
    vendedor_id      INTEGER NOT NULL REFERENCES usuarios(id),
    tipo_pago        TEXT NOT NULL CHECK (tipo_pago IN ('contado', 'credito')),
    dias_credito     INTEGER NOT NULL DEFAULT 0,
    moneda           TEXT NOT NULL CHECK (moneda IN ('USD', 'VES')),
    tasa             REAL NOT NULL DEFAULT 1,
    metodo_pago      TEXT DEFAULT '',
    subtotal         REAL NOT NULL DEFAULT 0,
    descuento_porcentaje INTEGER NOT NULL DEFAULT 0,
    descuento        REAL NOT NULL DEFAULT 0,
    iva              REAL NOT NULL DEFAULT 0,
    iva_porcentaje   INTEGER NOT NULL DEFAULT 0,
    total            REAL NOT NULL DEFAULT 0,
    total_usd        REAL NOT NULL DEFAULT 0,
    estado           TEXT NOT NULL DEFAULT 'pendiente'
                     CHECK (estado IN ('pendiente', 'aprobada', 'rechazada', 'anulada')),
    pagada           INTEGER NOT NULL DEFAULT 0,
    nota             TEXT DEFAULT '',
    aprobado_por     INTEGER REFERENCES usuarios(id),
    fecha_aprobacion TEXT,
    motivo           TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS venta_detalles (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id       INTEGER NOT NULL REFERENCES ventas(id) ON DELETE CASCADE,
    producto_id    INTEGER NOT NULL REFERENCES productos(id),
    cantidad       REAL NOT NULL,
    precio_lista   REAL NOT NULL,
    precio_unit    REAL NOT NULL,
    modificado     INTEGER NOT NULL DEFAULT 0,
    subtotal       REAL NOT NULL
);


CREATE TABLE IF NOT EXISTS presupuestos (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    vendedor_id    INTEGER NOT NULL REFERENCES usuarios(id),
    cliente_id     INTEGER NOT NULL REFERENCES clientes(id),
    creado         TEXT NOT NULL,
    actualizado    TEXT NOT NULL,
    tipo_pago      TEXT NOT NULL DEFAULT 'contado' CHECK (tipo_pago IN ('contado', 'credito')),
    metodo_pago    TEXT DEFAULT '',
    cuota_inicial  REAL NOT NULL DEFAULT 0,
    subtotal       REAL NOT NULL DEFAULT 0,
    descuento_porcentaje INTEGER NOT NULL DEFAULT 0,
    descuento      REAL NOT NULL DEFAULT 0,
    iva            REAL NOT NULL DEFAULT 0,
    iva_porcentaje INTEGER NOT NULL DEFAULT 0,
    total          REAL NOT NULL DEFAULT 0,
    nota           TEXT DEFAULT '',
    venta_id       INTEGER REFERENCES ventas(id)
);

CREATE TABLE IF NOT EXISTS presupuesto_detalles (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    presupuesto_id    INTEGER NOT NULL REFERENCES presupuestos(id) ON DELETE CASCADE,
    producto_id       INTEGER NOT NULL REFERENCES productos(id),
    cantidad          REAL NOT NULL,
    precio_lista      REAL NOT NULL,
    precio_unit       REAL NOT NULL,
    modificado        INTEGER NOT NULL DEFAULT 0,
    subtotal          REAL NOT NULL
);


CREATE TABLE IF NOT EXISTS deudas (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    cliente_id   INTEGER NOT NULL REFERENCES clientes(id),
    vendedor_id  INTEGER NOT NULL REFERENCES usuarios(id),
    venta_id     INTEGER REFERENCES ventas(id),
    concepto     TEXT NOT NULL DEFAULT '',
    monto_usd    REAL NOT NULL,
    fecha        TEXT NOT NULL,
    dias_credito INTEGER NOT NULL DEFAULT 0,
    vencimiento  TEXT NOT NULL,
    estado       TEXT NOT NULL DEFAULT 'activa'
                 CHECK (estado IN ('pendiente', 'activa', 'pagada', 'anulada')),
    creado_por   INTEGER REFERENCES usuarios(id)
);


CREATE TABLE IF NOT EXISTS abonos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    deuda_id      INTEGER NOT NULL REFERENCES deudas(id),
    fecha         TEXT NOT NULL,
    monto         REAL NOT NULL,
    moneda        TEXT NOT NULL CHECK (moneda IN ('USD', 'VES')),
    tasa          REAL NOT NULL DEFAULT 1,
    monto_usd     REAL NOT NULL,
    metodo        TEXT DEFAULT '',
    referencia    TEXT DEFAULT '',
    nota          TEXT DEFAULT '',
    registrado_por INTEGER REFERENCES usuarios(id),
    anulado       INTEGER NOT NULL DEFAULT 0
);


CREATE TABLE IF NOT EXISTS movimientos_stock (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    producto_id      INTEGER NOT NULL REFERENCES productos(id),
    fecha            TEXT NOT NULL,
    tipo             TEXT NOT NULL CHECK (tipo IN ('entrada', 'salida', 'ajuste', 'merma', 'devolucion')),
    cantidad         REAL NOT NULL,
    stock_resultante REAL NOT NULL,
    motivo           TEXT DEFAULT '',
    venta_id         INTEGER REFERENCES ventas(id),
    usuario_id       INTEGER REFERENCES usuarios(id)
);


CREATE TABLE IF NOT EXISTS auditoria (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha      TEXT NOT NULL,
    usuario_id INTEGER REFERENCES usuarios(id),
    accion     TEXT NOT NULL,
    detalle    TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS ix_clientes_vendedor ON clientes(vendedor_id);
CREATE INDEX IF NOT EXISTS ix_ventas_vendedor   ON ventas(vendedor_id, estado);
CREATE INDEX IF NOT EXISTS ix_deudas_cliente    ON deudas(cliente_id, estado);
CREATE INDEX IF NOT EXISTS ix_abonos_deuda      ON abonos(deuda_id);
CREATE INDEX IF NOT EXISTS ix_mov_producto      ON movimientos_stock(producto_id);


DROP VIEW IF EXISTS v_deudas;
CREATE VIEW v_deudas AS
SELECT d.*,
       c.nombre    AS cliente_nombre,
       c.documento AS cliente_documento,
       u.nombre    AS vendedor_nombre,
       COALESCE((SELECT SUM(a.monto_usd) FROM abonos a
                  WHERE a.deuda_id = d.id AND a.anulado = 0), 0) AS abonado_usd,
       d.monto_usd - COALESCE((SELECT SUM(a.monto_usd) FROM abonos a
                  WHERE a.deuda_id = d.id AND a.anulado = 0), 0) AS saldo_usd
  FROM deudas d
  JOIN clientes c ON c.id = d.cliente_id
  JOIN usuarios u ON u.id = d.vendedor_id;



CREATE TABLE IF NOT EXISTS archivos_historicos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    titulo TEXT NOT NULL,
    tipo TEXT NOT NULL,
    desde TEXT NOT NULL,
    hasta TEXT NOT NULL,
    generado TEXT NOT NULL,
    ruta TEXT NOT NULL,
    usuario_id INTEGER REFERENCES usuarios(id),
    estado TEXT NOT NULL DEFAULT 'listo'
);
