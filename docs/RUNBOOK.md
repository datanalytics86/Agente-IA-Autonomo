# Runbook

Operación local y de producción. Los defaults dejan el sistema en demo: no envía, no cobra y no abre Instagram ni LinkedIn.

## Arranque en demo

PowerShell, desde la raíz del repositorio:

```powershell
cd engine
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade "pip==26.2"
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe main.py --mode demo
.\.venv\Scripts\python.exe main.py --mode status
```

Bash:

```bash
cd engine
python -m venv .venv
.venv/bin/python -m pip install --upgrade 'pip==26.2'
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python main.py --mode demo
.venv/bin/python main.py --mode status
```

`SECRET_KEY` vacío en demo usa un valor efímero del proceso. No se imprime la clave.

## API y admin

```powershell
$env:ADMIN_EMAIL = "admin@example.com"
$env:ADMIN_PASSWORD = "<definir en el entorno, no en el repo>"
.\.venv\Scripts\python.exe main.py --mode create-admin
$env:API_HOST = "127.0.0.1"
$env:API_PORT = "8000"
.\.venv\Scripts\python.exe main.py --mode api
```

`GET /healthz` responde `{"status":"ok"}`. El login es `POST /api/auth/login`. La cookie de sesión es HttpOnly. Las escrituras llevan `X-CSRF-Token`.

## Worker

Un solo proceso. El lock vive en la base.

```powershell
.\.venv\Scripts\python.exe main.py --mode worker
```

Si sending_armed está en falso (default), el worker no envía. Para armar outreach hacen falta las tres condiciones: `APP_MODE=prod`, `OUTREACH_ENABLED=true` y `settings_kv.sending_armed=true`, más la credencial del canal.

Después de aplicar la migración `a91c0e44b2d7`, sending_armed queda detenido. Solo se rearma con la aprobación del owner.

El camino que ya existe es la sesión del panel. En Configuración (`/config`), el botón Envíos llama a `PUT /api/settings` con la cookie de sesión y el header `X-CSRF-Token` copiado de la cookie `csrf_token`. El cuerpo mínimo es `{"sending_armed": true}`. El mismo botón, apagado, manda `{"sending_armed": false}`. No hace falta otro endpoint.

## Corrección de una supresión

Ninguna fila de supresión se borra. `DELETE /api/compliance/suppression` responde 422 y deja la fila. `erase_personal_data` solo quita el texto de `detail`. Ni ese borrado de detalle ni la retención L1 tocan `suppression_corrections`.

El origen no se elige. Lo fija el camino por el que entró la fila:

- `worker`: respuesta por IMAP, token web o `/api/public/baja`.
- `panel`: el alta del formulario, con la cookie de sesión. Hoy no hay una clave de API distinta de esa cookie, así que toda petición HTTP autenticada queda como `panel`. Es la opción estricta: el cliente no puede pedir `api`.
- `api`: solo un llamador de código que no pasa por el router. Guarda el actor que lo invocó.

Una fila `worker`, `panel` o con origen vacío no se corrige. Una baja del worker sobre una fila `panel` o `api` la deja en `worker` y con motivo `baja`. Un alta con un motivo que no está en la lista blanca deja la fila no corregible. Ninguno de los dos caminos se revierte.

El alta del panel es una solicitud del titular. El motivo queda fijo en `baja` y el formulario no lo pide. Si el cuerpo trae otro motivo, la API responde 422. `error_operador`, `duplicado` y `prueba` solo existen en un alta interna `api`, sin canal, nota, correo de origen ni fecha de solicitud. Si esos datos de una solicitud se mezclan con un motivo de la lista blanca, la API responde 422 y no guarda la fila.

La corrección es `POST /api/compliance/suppression/{id}/correction` con la cookie y `X-CSRF-Token`. El cuerpo es `{"motive": "texto", "evidence": "texto"}`. Los dos son obligatorios: si el motivo viene vacío, responde 422 y queda auditado. La fila se bloquea con `SELECT … FOR UPDATE` y se vuelve a leer. Solo se corrige si se cumplen las cuatro:

1. `origen` es `api`. Un alta del panel no se corrige, aunque el motivo guardado parezca de la lista blanca.
2. El motivo guardado, en minúsculas, sin tildes y tratando igual el guion, el guion bajo y el espacio, es exactamente `error_operador`, `duplicado` o `prueba`. `Error-Operador` cuenta. Cualquier otro texto, incluido el vacío, es una baja y no se corrige.
3. Hay un lead ligado y ese lead no tiene un mensaje entrante ni el evento `baja solicitada`. Si no se puede ligar, no se corrige.
4. El owner escribió motivo y evidencia.

Si se acepta, quedan `corrected_at` y `corrected_by` y deja de bloquear. Si el identificador estaba mal, no se revierte: se agrega el correcto con otro alta.

El alta del panel pide correo y/o `place_id`, canal (`telefono`, `otro_correo`, `presencial` u `otro`) y la fecha y hora de la solicitud. El formulario manda esa hora con el desfase local, no como si ya fuera UTC. Quién la cargó sale de la sesión y la fecha de carga es automática. Si el canal es `telefono` u `otro`, la nota es obligatoria y no debe llevar teléfono ni RUT. Si el canal es `otro_correo`, también se cierran el correo de origen y el `place_id` del lead, en una fila nueva o en una que ya existiera. Los locks van en el mismo orden que una baja del worker. Eso queda en `suppression_corrections` con resultado `manual_titular` y no se revierte.

Cada intento se inserta en `suppression_corrections`. No hay endpoint para editarla ni borrarla, y se guarda sin plazo. En Postgres un trigger rechaza `UPDATE`, `DELETE` y `TRUNCATE`. El downgrade de esa tabla falla si tiene filas. El de `origen` solo saca la columna. Si la auditoría de un rechazo no se puede escribir, la respuesta sigue siendo el 4xx y el log solo lleva el id y el tipo de error.

El dominio de envío sale de `outreach_from`. En producción es `deeppro.cl`: también cuentan sus subdominios (`algo.deeppro.cl`), no un nombre pegado (`xdeeppro.cl`). Si ese dominio es un host compartido (gmail y similares), solo cuenta la dirección exacta. El correo de un lead no se trata como nuestro. Una baja de un lead en ese dominio cierra su correo y su `place_id`, nunca el dominio ni un subdominio. La protección del dominio propio depende de `outreach_from`. Cada correo entrante deja en `pause_keys` el sha256 de la dirección del From (sin el nombre) y el Message-ID, por lead (o la huella de dirección, fecha, asunto y cuerpo); el extracto no guarda la dirección y esas huellas no se borran. El `provider_message_id` de un entrante nuevo es esa misma huella. En main el entrante no la tenía: cada reentrega insertaba otra fila en `messages` y esas filas viejas no se reescriben. Una reentrega de un entrante viejo puede sumar una fila con la huella; la supresión no se duplica. Para recalcularla, tomar el From y el Message-ID del buzón, o esos encabezados en el `raw_text` de la pausa mientras siga: `sha256` de la dirección (`parseaddr`, en minúsculas), el Message-ID sin `<>` y en minúsculas, y el id del lead, separados por un salto de línea. Sin Message-ID, la semilla es dirección, fecha, asunto, cuerpo y lead, separados por `|`. Un correo desde esa dirección queda `cerrado_interno` (fecha, remitente, Message-ID, clasificación `interno`), sin cuerpo y sin pausa. Si el registro falla, no se marca leído. Las dos pausas de un mismo correo (lead y dirección nueva) comparten `group_id`. `POST /api/compliance/pauses/{id}/lift` con `grupo: true` y una nota levanta las que siguen abiertas.

Un correo que no se puede leer, o que falla al aplicarse por un error que no es de la base ni de la red, abre una pausa preventiva: no salen envíos a ese correo ni a su `place_id`, y el texto queda para revisión. No es una supresión. Dura dos días hábiles (lunes a viernes, sin feriados). El vencimiento lo corre el job `pause_expiry`, no el poll de IMAP. Si hay un lead, al vencer se aplica la misma baja que un opt-out (correo, `place_id` y dominio del estudio, no un dominio compartido), con motivo `vencimiento_revision` y `origen=worker`. Sin lead no se convierte sola. Levantarla (`POST /api/compliance/pauses/{id}/lift`) exige una nota y guarda quién la levantó; si ya venció, responde 422. Si hay duda, `POST /api/compliance/pauses/{id}/baja` con `lead_id` la convierte en baja. El crudo se borra al resolver y, si sigue guardado, la retención L1 lo vacía a los 90 días. La fila no se borra. Un fallo de base o de IMAP no marca el correo leído y se reintenta. Solo se marca `\Seen` si la baja quedó commiteada o el registro de revisión ya está guardado.

Dos altas del mismo valor se resuelven con `INSERT` y, si choca la clave, un `SELECT … FOR UPDATE`. La baja del worker gana. Dos bajas toman los locks en orden de tipo y valor, y reintentan hasta tres veces si hay deadlock. Cada `FOR UPDATE` vuelve a fijar `SET LOCAL lock_timeout`, también después de revertir un savepoint. El IMAP lee por UID con `BODY.PEEK` y marca `\Seen` solo después del commit, si `UIDVALIDITY` no cambió. Un correo malformado no frena al resto: queda en el log con su UID y el tipo de error, sin el cuerpo, y solo entonces se marca leído para que no trabe el buzón. No se aplica como baja. Si el mismo `Message-ID` vuelve a entrar, no se duplica.

La carrera se corre en el job `postgres-restore` del CI, sobre una base `carrera` nueva. En local:

```bash
TEST_DATABASE_URL=postgresql+psycopg://USUARIO@127.0.0.1:5432/NOMBRE \
  python -m pytest tests/test_suppression_carrera.py -q
```

## Retención L1

No está en el scheduler y no corre en producción sola. Solo vacía `messages.body_text` y `messages.body_html` de un lead que no es cliente cuando el último mensaje tiene más de 90 días. Se vacían las dos versiones del cuerpo, texto y HTML, porque son el mismo contenido. Conserva fecha, dirección y clasificación. Un mensaje que seguía `queued` pasa a `blocked`, para que no salga vacío si después se rearman los envíos. No toca leads en `pagado`, `en_produccion`, `en_revision_cliente`, `entregado` o `postventa` (tampoco si quedaron en `revision` viniendo de ahí). No toca supresiones: el texto de `detail` es evidencia y solo lo borra `erase_personal_data`.

Desde `engine`, primero el conteo. Sin flags no escribe:

```bash
python -m worker.retention_l1
```

Después, un backup de la misma base que usa `DATABASE_URL`. `PGHOST`, `PGPORT`, `PGUSER` y `PGDATABASE` tienen que apuntar a esa base. El comando es el de `infra/scripts/backup.sh`, sin contraseña en la línea: si `PGPASSWORD` hace falta, queda en el entorno y no en el comando. El volcado y la escritura van encadenados:

```bash
mkdir -p ./backups
pg_dump --format=custom --file="./backups/agencia-antes-l1.dump" \
  --host="${PGHOST:-localhost}" \
  --port="${PGPORT:-5432}" \
  --username="${PGUSER:-agencia}" \
  --dbname="${PGDATABASE:-agencia}" \
  && python -m worker.retention_l1 --apply
```

## Simulación

No usa red. La misma semilla y los mismos días reescriben el mismo reporte.

```powershell
.\.venv\Scripts\python.exe main.py --mode simulate --days 14 --seed 42
```

El reporte queda en `docs/simulacion/reporte_seed42_d14.md`. En CI corre `--days 3`.

## Sitio y dashboard

```powershell
cd apps\site
npm ci
npm run build
npm test
cd ..\web
npm ci
npm run lint
npm test
npm run build
npm run e2e
```

El e2e levanta la API en `127.0.0.1:8765` y el sitio en `127.0.0.1:4321`, con base sqlite desechable. No cobra: el checkout falso dice que no hubo cobro y el webhook local marca el pago.

## Base de datos

SQLite por defecto: `engine/state/agencia.db` (no se versiona). Postgres 16 en Compose.

```powershell
.\.venv\Scripts\python.exe main.py --mode migrate-json
```

Ese modo copia el JSON legado, no lo reescribe, y se puede correr dos veces. Un JSON corrupto sale con código 1 y no crea la base.

Copia de seguridad: `infra/scripts/backup.ps1` o `backup.sh`. Conservan 14 archivos. Restaurar es reemplazar el archivo sqlite o el dump de Postgres y volver a levantar la API. Probar el restore en una copia, no sobre la base que está en uso.

## Cuando algo sale mal

| Síntoma | Qué mirar |
|---|---|
| No salen correos | Esperado si falta cualquiera de las tres llaves del candado o la credencial. Instagram, LinkedIn y WhatsApp frío quedan en cola manual. |
| Login 429 | Cinco intentos fallidos en 15 minutos. Esperar o reiniciar el proceso en demo. |
| Webhook 401 | Firma o secreto. Mercado Pago no confía en el cuerpo: consulta el pago. |
| `/demo/<token>` 410 | La pieza venció. |
| Dos workers | El segundo no toma el lock. Dejar uno. |
| Alto valor en revisión | Umbral 2.800.000 CLP o rubro forzado en demo. No se envía solo. |

## Producción

Seguir `docs/GO_LIVE.md`. Marca DEEP PRO CONSULTORES SpA, razón social DEEP PRO BUSINESS SOLUTIONS SpA, RUT 77.923.111-9. No hay envíos reales ni cobros reales en este runbook.

## Host nuevo

`infra/scripts/bootstrap-host.sh --check-only` verifica Debian 12 o Ubuntu 24.04. Abortar solo si hay reglas en iptables-legacy, `-P FORWARD DROP` en legacy, o dockerd en nftables con la alternativa puesta en iptables-legacy. Docker con `Firewall Backend: iptables` y la alternativa en `iptables-nft` es el caso normal. Sin `--check-only` instala iptables antes de ese chequeo, crea el usuario `deploy`, deja `/opt/agencia` en `deploy:deploy` modo 750 (el `.env` queda 600 de deploy), instala la llave de `DEPLOY_PUBKEY` si existe, Docker CE desde el repo de la distro y, si están en el árbol, el sudoers y los units de backup. El grupo `docker` equivale a root. No lo corras en una máquina que no sea el VPS.
