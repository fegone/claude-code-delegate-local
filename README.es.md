# claude-code-delegate-local

[English](README.md) · Español

[![MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

## Índice

- [¿Para qué sirve?](#para-qué-sirve)
- [Características](#características)
- [Instalación rápida](#instalación-rápida)
- [Elige un gateway](#elige-un-gateway)
- [Configuración](#configuración)
- [Herramientas expuestas](#herramientas-expuestas)
- [Backends y familias de modelos](#backends-y-familias-de-modelos)
- [Avisos al terminar](#avisos-al-terminar)
- [Concurrencia y modelos de respaldo](#concurrencia-y-modelos-de-respaldo)
- [Búsqueda de agentes en 3 niveles](#búsqueda-de-agentes-en-3-niveles)
- [Enrutamiento automático según el modelo](#enrutamiento-automático-según-el-modelo)
- [Buenas prácticas](#buenas-prácticas)
- [Documentación adicional](#documentación-adicional)
- [Cambios recientes](#cambios-recientes)
- [Cómo contribuir](#cómo-contribuir)
- [Licencia](#licencia)

## ¿Para qué sirve?

`delegate-local` es un servidor MCP para Claude Code. Mantén Claude Code como orquestador y envía tareas individuales a un modelo local, una API en la nube, la CLI de Codex, la CLI de Google Antigravity o un lanzador de DeepSeek Harness.

## Características

- Ejecuta agentes definidos en Markdown con herramientas de archivos y ejecución opcional de comandos mediante un backend HTTP.
- Ejecuta agentes independientes en un lote síncrono o envía tareas a las CLI y monitorea su avance en segundo plano.
- Comprueba el estado del backend y descubre las definiciones de agentes desde el orquestador.

## Instalación rápida

Usa Python 3.11 o posterior, uv y Claude Code. Elige un gateway en la sección siguiente y ejecuta estos comandos desde la copia local del repositorio con sus variables de entorno en el comando de registro.

```bash
uv sync --locked
claude mcp add delegate-local \
  --scope user \
  -- uv run --directory "$(pwd)" python server.py
```

Reinicia Claude Code después de registrar el servidor MCP o modificarlo. Instala el monitor en tu PATH con `uv tool install --force .`. Comprueba que la terminal que usa Claude Code pueda ejecutar `delegate-wait --help`.

## Elige un gateway

| Gateway | Cuándo elegirlo | Qué configurar |
| --- | --- | --- |
| [Bifrost](https://github.com/maximhq/bifrost) (recomendado) | Gateway en Go diseñado para ofrecer baja latencia. El proyecto usa Bifrost en producción. | URL base, URL local opcional, modo de API y claves virtuales si se requieren. |
| LiteLLM (predeterminado en el código) | Proxy en Python compatible con muchos proveedores. | Endpoint de mensajes y clave del proxy si se requiere. Parte del [ejemplo YAML de LiteLLM](examples/litellm.example.yaml). |

Define las variables de abajo en el entorno del servidor MCP de Claude Code con `--env NAME=value` al registrar el servidor. Define `DELEGATE_LOCAL_MODEL` si necesitas otro alias de modelo predeterminado. El alias debe existir en el backend configurado.

### Bifrost

```dotenv
DELEGATE_GATEWAY=bifrost
DELEGATE_BIFROST_URL=https://bifrost.example.invalid
DELEGATE_BIFROST_API=litellm
```

- `DELEGATE_BIFROST_URL` es obligatoria. Las dos variables de URL aceptan direcciones HTTP(S) con host y sin credenciales incrustadas.
- Los alias `local-*` y `ornith*` usan `DELEGATE_BIFROST_LOCAL_URL` si está configurada y `DELEGATE_BIFROST_URL` en caso contrario. Se autentican con `DELEGATE_BIFROST_VK_LOCAL`. Los demás alias usan `DELEGATE_BIFROST_URL` y `DELEGATE_BIFROST_VK_CODE`. Configura las claves virtuales correspondientes si tu gateway las requiere. Las solicitudes envían la clave configurada como token Bearer y como `x-api-key`.
- Con una URL base, el modo predeterminado `DELEGATE_BIFROST_API=litellm` envía los mensajes de Anthropic a `/litellm/v1/messages` y los alias con formato OpenAI a `/litellm/v1/chat/completions`. Si la base termina en `/litellm`, se agrega `/v1/messages`. Si ya es un endpoint completo que termina en `/v1/messages`, se usa tal cual para los mensajes de Anthropic. Define `DELEGATE_BIFROST_API=openai` para enviar todos los modelos que pasan por el gateway a `/v1/chat/completions` en la base seleccionada, quitando los sufijos de compatibilidad.
- `DELEGATE_BIFROST_LOCAL_MAX_TOKENS` limita los tokens de salida de los alias locales. Su valor predeterminado es `16384` y acepta enteros de `1` a `1000000`.

Consulta el [ejemplo de entorno de Bifrost](examples/bifrost.env.example) para ver los ajustes opcionales. El [kit de Bifrost](https://github.com/fegone/delegate-bifrost-kit) incluye una configuración lista para usar e instaladores para macOS y WSL2.

### LiteLLM

```dotenv
DELEGATE_GATEWAY=litellm
DELEGATE_LOCAL_URL=http://localhost:4000/v1/messages
# DELEGATE_LOCAL_KEY=<clave-del-proxy>
```

LiteLLM se selecciona si el selector está vacío o sin configurar. `DELEGATE_LOCAL_URL` usa el endpoint de arriba de forma predeterminada. Las solicitudes con formato Anthropic usan ese endpoint directamente. Los alias con formato OpenAI usan `/v1/chat/completions` en la base derivada de ese endpoint. Define `DELEGATE_LOCAL_KEY` si tu proxy requiere autenticación. Las solicitudes la envían como token Bearer y como `x-api-key`. Configura las credenciales de los proveedores en el entorno del proxy.

### Selección al iniciar y comprobaciones de estado

Puedes definir `DELEGATE_GATEWAY_FILE` con una ruta no vacía para que el archivo tenga prioridad sobre `DELEGATE_GATEWAY` al iniciar. Usa un archivo regular que pertenezca al usuario del proceso MCP, con modo `0600`, sin enlace simbólico y con un máximo de 4096 bytes de JSON en UTF-8, como `{"selector":"bifrost"}` o `{"selector":"litellm"}`. Un archivo inválido o un selector activo desconocido impide el arranque.

Ejecuta `local_backend_status` para comprobar el estado y los modelos disponibles para el alias predeterminado. LiteLLM consulta `/health/liveliness` y `/v1/models` en la base derivada. Bifrost consulta `/health` tras quitar el sufijo `/litellm` de esa base y consulta `/v1/models` en la base derivada. Con una URL base de Bifrost sin sufijos, la consulta de modelos usa `/litellm/v1/models` en ambos modos de API.

## Configuración

Define estas variables en el entorno MCP de Claude Code.

| Variable | Valor predeterminado | Uso |
| --- | --- | --- |
| `DELEGATE_LOCAL_URL` | `http://localhost:4000/v1/messages` | Endpoint de LiteLLM. |
| `DELEGATE_LOCAL_KEY` | Sin configurar | Clave enviada como token Bearer y como `x-api-key`. |
| `DELEGATE_LOCAL_MODEL` | `local-qwen-3-6-35b` | Alias HTTP predeterminado. |
| `DELEGATE_LOCAL_CODING_MODEL` | `DELEGATE_LOCAL_MODEL` | Alias para los agentes de programación reconocidos cuando se omite `model`. |
| `DELEGATE_LOCAL_AGENTS_DIR` | `~/.claude/agents` | Directorio global de agentes Markdown. |
| `DELEGATE_GATEWAY` | `litellm` | Selecciona `litellm` o `bifrost`. |
| `DELEGATE_GATEWAY_FILE` | Sin configurar | Reemplaza el selector al iniciar. Usa un archivo regular de tu propiedad con modo `0600` y contenido `{"selector":"bifrost"}` o su equivalente para LiteLLM. |
| `DELEGATE_BIFROST_URL` | Sin configurar | URL base HTTP(S) de Bifrost, sin credenciales en la URL. |
| `DELEGATE_BIFROST_LOCAL_URL` | `DELEGATE_BIFROST_URL` | URL base opcional para `local-*` y `ornith*`. |
| `DELEGATE_BIFROST_API` | `litellm` | Usa rutas bajo `/litellm` o configura `openai` para usar `/v1/chat/completions` en las dos rutas. |
| `DELEGATE_BIFROST_VK_LOCAL`, `DELEGATE_BIFROST_VK_CODE` | Sin configurar | Claves virtuales para la ruta local y la de los demás modelos, respectivamente. |
| `DELEGATE_BIFROST_LOCAL_MAX_TOKENS` | 16384 | Tope de tokens de salida en la ruta local de Bifrost. |
| `DELEGATE_PROVIDER_ALLOWED_HOSTS` | Sin configurar | Lista de hosts permitidos para llamadas explícitas, separados por comas. |
| `DELEGATE_TOOL_PROFILE` | `full` | Catálogo de herramientas. Usa `async` para exponer solo las nueve herramientas de tareas CLI y `local_backend_status`. |
| `DELEGATE_LOCAL_MAX_TURNS`, `DELEGATE_CLOUD_MAX_TURNS`, `DELEGATE_HARD_MAX_TURNS` | 25 / 60 / 150 | Presupuestos automáticos de turnos para modelos locales y de nube, seguidos del tope absoluto. |
| `DELEGATE_MAX_BATCH_SIZE` | 12 | Máximo de tareas por lote HTTP. |
| `DELEGATE_TURN_TIMEOUT`, `DELEGATE_DISPATCH_TIMEOUT` | 1800 / 3600 | Límites de tiempo por llamada y por ejecución, en segundos. |
| `DELEGATE_BATCH_TASK_TIMEOUT` | 4500 con los valores predeterminados | Plazo por tarea del lote en segundos. Por defecto suma el plazo de ejecución y el margen de cola. Usa `0` para desactivarlo. |
| `DELEGATE_BATCH_QUEUE_GRACE`, `DELEGATE_BATCH_HEARTBEAT_S` | 900 / 20 | Margen de cola y frecuencia de avisos de progreso del lote, en segundos. |
| `DELEGATE_CONCURRENCY_DEFAULT` | 4 | Tamaño del grupo HTTP cuando el modelo no coincide con un grupo específico. |
| `DELEGATE_CROSS_PROCESS_SLOTS`, `DELEGATE_SLOT_DIR`, `DELEGATE_SLOT_POLL` | `1` / `~/.cache/claude-delegate-local/slots` / 0.5 | Cupos HTTP compartidos, directorio de bloqueos e intervalo de reintento en segundos. |
| `DELEGATE_FAILOVER`, `DELEGATE_FAILOVER_GRACE` | 0 / 10 | Activa el respaldo HTTP al omitir `model` y fija la espera de cupo en segundos. |
| `DELEGATE_STREAMING`, `DELEGATE_PROMPT_CACHING` | 1 / 1 | Activa el streaming HTTP y los marcadores de caché en los modelos compatibles. |
| `DELEGATE_RESEND_REASONING` | `auto` | Reenvía el razonamiento para DeepSeek en modo automático. Usa `always` o `never` para cambiarlo. |
| `DELEGATE_MAX_NUDGES`, `DELEGATE_KEEP_TOOL_RESULTS` | 1 / 6 | Recordatorios de finalización y cantidad de resultados recientes de herramientas que se conservan. |
| `DELEGATE_MAX_READ_FILE_BYTES`, `DELEGATE_MAX_WRITE_BYTES` | 64 MiB / 8 MiB | Límites de tamaño de archivo para las herramientas del agente HTTP. |
| `DELEGATE_RUN_BASH` | 1 | Habilita la ejecución de comandos para los agentes HTTP. |
| `DELEGATE_RUN_BASH_TIMEOUT`, `DELEGATE_CLOUD_RUN_BASH_TIMEOUT`, `DELEGATE_RUN_BASH_MAX` | 120 / 600 / 1800 | Plazos para comandos locales y de nube y tope absoluto, en segundos. |
| `DELEGATE_RUN_BASH_CONCURRENCY`, `DELEGATE_ENV_PASSTHROUGH` | 4 / sin configurar | Máximo de comandos simultáneos y variables adicionales para procesos hijos, separadas por comas. |
| `DELEGATE_LOG`, `DELEGATE_LOG_PATH`, `DELEGATE_LOG_MAX_BYTES` | `1` / `~/.cache/claude-delegate-local/dispatches.jsonl` / 8 MiB | Registro de ejecuciones, ruta del registro y umbral de rotación. |
| `DELEGATE_CODEX_BIN`, `DELEGATE_CODEX_MODEL`, `DELEGATE_CODEX_EFFORT` | `codex` / `gpt-6.2-sol` / `low` | Ejecutable, modelo y esfuerzo de Codex. |
| `CODEX_HOME` | `~/.codex` | Directorio de configuración y autenticación de Codex. |
| `DELEGATE_CODEX_STATE_DIR`, `DELEGATE_CODEX_SESSIONS_DIR` | `~/.codex-jobs` / `~/.codex/sessions` | Estado de tareas y registros de sesión usados para consultar la cuota. |
| `DELEGATE_CODEX_MAX_CONCURRENT`, `DELEGATE_CODEX_MAX_PER_PROJECT`, `DELEGATE_CODEX_MAX_QUEUE` | 8 / 6 / 32 | Límites global, por proyecto y de tareas en cola. |
| `DELEGATE_CODEX_STAGGER_S`, `DELEGATE_CODEX_LOCK_WAIT_S` | 2.5 / 600 | Intervalo entre inicios y espera de bloqueo de la llamada síncrona, en segundos. |
| `DELEGATE_CODEX_QUOTA_WARN`, `DELEGATE_CODEX_QUOTA_DOWNGRADE_PCT`, `DELEGATE_CODEX_QUOTA_REFUSE_PCT` | 65 / 70 / sin configurar | Umbrales de uso semanal para avisos, reducción de esfuerzo y rechazo de solicitudes. |
| `DELEGATE_CODEX_ALLOW_DANGER`, `DELEGATE_CODEX_STDOUT_CAP` | 0 / 512 KiB | Habilita `danger-full-access` y fija el tamaño del búfer de salida estándar. |
| `DELEGATE_AGY_BIN` | Sin configurar | Ruta opcional a la CLI de Antigravity. |
| `DELEGATE_GEMINI_ALLOW_DANGER`, `DELEGATE_GEMINI_AGY_SANDBOX_FLAG` | 0 / 1 | Habilitación requerida para Antigravity y su opción `--sandbox` (activa por defecto, lo que rompe la shell de agy). `0` hace funcionar la shell pero deja al worker leer el llavero con `/usr/bin/security`; ver docs/CODEX-HOST.md. El aislamiento externo siempre está activo. |
| `DELEGATE_GEMINI_STATE_DIR` | `~/.gemini-jobs` | Estado de tareas de Antigravity. |
| `DELEGATE_GEMINI_MAX_CONCURRENT`, `DELEGATE_GEMINI_MAX_QUEUE` | 4 / 32 | Límites de concurrencia y cola de Antigravity por servidor. |
| `DELEGATE_DSH_LAUNCHER` | Sin configurar | Ruta al lanzador. Es obligatoria para usar las herramientas dsh. |
| `DELEGATE_DSH_MODELS_FILE` | Ruta interna | Configura la ruta a tu lista de modelos permitidos. Consulta [el ejemplo](examples/dsh-models.json). |
| `DELEGATE_DSH_STATE_DIR` | `~/.dsh-jobs` | Estado de tareas de DeepSeek Harness. |
| `DELEGATE_DSH_MAX_CONCURRENT`, `DELEGATE_DSH_MAX_PER_PROJECT`, `DELEGATE_DSH_MAX_QUEUE` | 2 / 2 / 16 | Límites global, por proyecto y de tareas en cola. |
| `DELEGATE_DSH_STAGGER_S`, `DELEGATE_DSH_KILL_GRACE_S` | 5 / 60 | Intervalo entre inicios y margen de cancelación, en segundos. |
| `DELEGATE_WAIT_INTERVAL`, `DELEGATE_WAIT_TAG_LOOKBACK_S` | 5 / 600 | Intervalo de consulta y ventana de búsqueda por etiqueta, en segundos. La ventana también se usa al comprobar si una etiqueta ya se usó. |
| `DELEGATE_TEST_ISOLATION`, `DELEGATE_TEST_ISOLATION_ROOT` | Sin configurar | Protección de almacenamiento para pruebas. Si existe la primera variable, la segunda debe indicar una ruta absoluta. |

### Suites de pruebas en el Mac mini

Configura `DELEGATE_MINI_SUITE_GUARD=1` en el entorno del servidor MCP para bloquear Jest, Vitest, Mocha, Playwright y pytest en tareas delegadas en equipos cuyo nombre corto empiece por `mac-mini-2`. Ejecuta las suites con `suite-dispatch --mem 12G <repo> -- <comando>` o en CI.

Las suites locales están permitidas bajo `~/develop/NeolaDental/call-crm`. Félix puede habilitar otras suites locales durante cuatro horas con `touch ~/.claude/mini-heavy-ok`.

## Herramientas expuestas

| Herramienta | Uso |
| --- | --- |
| `delegate_to_local_agent` | Ejecuta un agente definido en Markdown en el backend configurado y espera el resultado. |
| `delegate_batch` | Ejecuta tareas de agentes Markdown en paralelo y devuelve los resultados en el orden de entrada. |
| `delegate_to_provider` | Ejecuta un agente Markdown con una URL, una clave y un modelo explícitos. |
| `list_local_agents` | Lista las definiciones de agentes globales y sus metadatos. |
| `local_backend_status` | Comprueba el backend configurado y lista sus modelos disponibles. |
| `delegate_to_codex` | Ejecuta una tarea con la CLI de Codex y espera el resultado. |
| `submit_codex` | Envía tareas a Codex y devuelve sus identificadores y un comando de seguimiento. |
| `poll_codex` | Consulta el estado y la salida de las tareas de Codex por identificador. |
| `cancel_codex` | Cancela una tarea de Codex en cola o en ejecución que pertenece a este servidor. |
| `delegate_to_gemini` | Ejecuta una tarea con la CLI de Antigravity y espera el resultado. |
| `submit_gemini` | Envía tareas a Antigravity y devuelve sus identificadores y un comando de seguimiento. |
| `poll_gemini` | Consulta el estado y la salida de las tareas de Antigravity por identificador. |
| `cancel_gemini` | Cancela una tarea de Antigravity en cola o en ejecución que pertenece a este servidor. |
| `submit_dsh` | Envía tareas a DeepSeek Harness y devuelve sus identificadores y un comando de seguimiento. |
| `poll_dsh` | Consulta el estado y la salida de las tareas de DeepSeek Harness por identificador. |
| `cancel_dsh` | Cancela una tarea de DeepSeek Harness en cola o en ejecución que pertenece a este servidor. |

Las herramientas de agentes HTTP aceptan `max_turns=0` para seleccionar el límite automáticamente. Los valores predeterminados son 25 turnos para modelos locales y 60 para modelos en la nube, con un tope absoluto de 150. `delegate_batch` acepta hasta 12 tareas de forma predeterminada y limita cada respuesta final a 900 caracteres, salvo que indiques `full=True`. Usa `full=True` para incluir las métricas y las respuestas a repreguntas de cada tarea.

Los agentes HTTP vuelven a ejecutar cada comando. Las escrituras y los comandos invalidan las lecturas en caché. Las solicitudes al proveedor omiten los metadatos internos de los mensajes.

## Backends y familias de modelos

- **HTTP.** Usa LiteLLM, Bifrost o un endpoint compatible explícito. Configura alias para inferencia local, por ejemplo con llama.cpp, o para proveedores en la nube como DeepSeek, Qwen, MiniMax, GLM y Bedrock.
- **CLI de Codex.** Inicia sesión con ChatGPT mediante `codex login`. El valor predeterminado es `gpt-6.2-sol` con esfuerzo `low`. El servidor acepta `gpt-6.3-astra`, `gpt-6.2-{sol,astra}`, `gpt-6.1-{sol,terra}`, `gpt-6-{sol,astra,luna}`, `gpt-5.6-{sol,terra,luna}`, `gpt-5.5`, `gpt-5.4` y `gpt-5.4-mini`. Usa `sol` o `6.2-sol` para `gpt-6.2-sol`, `astra` o `6.3-astra` para `gpt-6.3-astra`, `6.2-astra` para `gpt-6.2-astra`, `terra` para `gpt-6.1-terra` y `luna` para `gpt-6-luna`. La versión mínima de la CLI es 0.177 para 6.3, 0.169 para 6.2 y 0.159 para 6.1.
- **CLI de Antigravity.** Instala `agy` e inicia sesión antes de usarlo. Requiere `sandbox-exec` de macOS y `DELEGATE_GEMINI_ALLOW_DANGER=1`. Los valores de `family` son `gemini` (predeterminado, `gemini-3.8-flash-*`), `sonnet` (`claude-sonnet-5-5-*`) y `argon`, `hydrogen`, `neon` o `carbon` (`gemini-4-<family>-*`), y `helium` (`gemini-helium-*`). Cada familia admite `low`, `medium` (predeterminado) y `high`; `helium` también admite `xhigh`. Si se detecta un error de cuota, la respuesta puede incluir `quota_exhausted` y un modelo sugerido en `failover`.
- **DeepSeek Harness.** Configura un lanzador y una lista de modelos permitidos. Cada tarea requiere `model`. Se rechazan los alias desconocidos, deshabilitados o que empiecen con `mimo` o `xiaomi`. El servidor lee el archivo `result.json` del lanzador e indica el directorio de ejecución para su revisión.

## Avisos al terminar

1. Llama a `submit_codex`, `submit_gemini` o `submit_dsh` con una lista de objetos de tarea. Si el envío se acepta, la llamada devuelve los identificadores y un comando `watch` mientras las tareas quedan en cola o en ejecución.
2. Ejecuta ese comando con la herramienta Monitor de Claude Code o con Bash en segundo plano. El monitor lee los archivos locales de estado e imprime una línea al terminar cada tarea. El servidor MCP por sí solo no envía avisos de finalización.
3. La línea del monitor incluye el estado final, el tiempo transcurrido y una vista previa del resultado. Consulta con `full=True` solo si la vista previa dice `[trunc]`. Usa `cancel_*` para detener tareas del servidor actual. Revisa el trabajo y ejecuta las comprobaciones del proyecto antes de integrarlo.

Cada objeto incluye `task` y puede indicar `workdir` y `timeout_s`. El directorio predeterminado es `.`. Codex admite `model`, `effort` y `sandbox` (`workspace-write` de forma predeterminada). Antigravity admite `family` y `effort`. dsh requiere `model`.

```bash
delegate-wait cx-example gm-example dsh-example
delegate-wait --all --fail-fast --timeout 1800 --tag docs-refresh --expect 2
```

Cada tarea admite una etiqueta opcional `tag` con el formato `[a-z0-9][a-z0-9-]{0,39}`. Usa una etiqueta nueva para cada envío. Las tareas de un mismo envío pueden compartir etiqueta. Si ya quedó registrada en un envío reciente, se rechaza su reutilización. Inicia el monitor por etiqueta en el mismo turno del envío y usa `--expect` para indicar cuántas tareas esperas. Este modo busca al menos esa cantidad de tareas con la misma etiqueta dentro de la ventana de búsqueda, que por defecto es de 10 minutos. Usa la misma configuración de directorios de estado y ventana de búsqueda en el servidor y en el monitor.

`--all` retiene la salida hasta que terminen todas las tareas. Agrega `--fail-fast` con `--all` para mostrar el primer fallo detectado y salir sin cancelar tareas. Las líneas de texto incluyen una vista previa depurada de hasta 450 caracteres y agregan `[trunc]` si se recortó. `--json` imprime un objeto por línea. Los códigos de salida son 0 si todas terminaron correctamente, 1 si alguna terminó sin éxito, 2 si todavía faltan tareas después de 30 segundos y 3 si vence primero el plazo del monitor. Si termina el proceso propietario, sus tareas pueden aparecer como `lost`.

`poll_codex` recorta las respuestas exitosas a 120 palabras y 900 caracteres antes de agregar avisos de truncamiento. Usa `full=True` para aplicar los límites de 300 palabras y 4000 caracteres. El texto de error de Codex tiene un tope de 4000 caracteres. Las consultas muestran errores de persistencia y metadatos de truncamiento cuando corresponde. Usa `full=True` para ver los contadores de cuota y el motivo del esfuerzo de Codex, los límites de concurrencia de DSH o los avisos de ejecuciones breves de las tres CLI.

## Concurrencia y modelos de respaldo

Las llamadas HTTP usan el grupo con el prefijo coincidente más largo. Todos los alias `glm-*` comparten seis cupos. `deepseek-v4-flash*`, `qwen-3-8-max*` y `ornith*` tienen seis cupos por grupo y `local-*` tiene dos. Usa `DELEGATE_CONCURRENCY_<BUCKET>` para cambiar un límite, con letras mayúsculas y guiones bajos en lugar de signos. Un `model` explícito fija el alias. Con `DELEGATE_FAILOVER=1` y `model` omitido, un grupo saturado puede probar otro modelo antes de empezar. `local-*`, `ornith*`, `codex*` y `gpt-*` quedan fuera de esas cadenas.

Codex y dsh tienen límites compartidos globales y por proyecto, con una tarea concurrente por copia de trabajo. Los worktrees vinculados comparten el límite por proyecto. Usa un worktree separado para cada tarea de edición en paralelo. Codex reintenta hasta tres veces las tareas asíncronas limitadas por tasa y puede reducir temporalmente la admisión tras varios incidentes. Antigravity tiene límites propios de cola y concurrencia por servidor.

### Esfuerzo y cuota semanal de Codex

Las dos herramientas de ejecución de Codex requieren un motivo `why` de 1 a 300 caracteres, con al menos un carácter que no sea espacio, si el esfuerzo normalizado difiere de `low`. Los valores admitidos son `low`, `medium`, `high`, `xhigh` y `max`. Si el esfuerzo está vacío, la CLI lo selecciona y también se requiere `why`.

Cuando el uso semanal está disponible en los registros locales de sesión, superar el 65 % genera un aviso. Si supera el 70 %, cualquier esfuerzo distinto de `low` se reduce a `low`. El control de cuota solo rechaza solicitudes si se supera el umbral opcional `DELEGATE_CODEX_QUOTA_REFUSE_PCT`. `allow_over_quota=True` evita la reducción y el rechazo por cuota, y conserva el aviso de uso.

## Búsqueda de agentes en 3 niveles

Las herramientas HTTP buscan la definición del agente en este orden:

1. `<workdir>/.claude/agents/<name>.md`
2. `<workdir>/.claude/skills/<name>/SKILL.md`
3. `<agents-dir>/<name>.md`, donde `<agents-dir>` corresponde a `DELEGATE_LOCAL_AGENTS_DIR`

## Enrutamiento automático según el modelo

Para el enrutamiento HTTP, los prefijos `deepseek-`, `openai-`, `gpt-`, `qwen-`, `minimax-`, `moonshot-`, `kimi-`, `grok-` y `mimo-` seleccionan el formato de chat de OpenAI. Los demás alias usan el formato de mensajes de Anthropic. Bifrost en modo `openai` usa el formato de chat en ambas rutas. De forma predeterminada, las solicitudes elegibles de DeepSeek reenvían el razonamiento entre turnos de herramientas.

## Buenas prácticas

- Limita cada tarea a un directorio específico del proyecto e indica cómo verificar el resultado.
- Excluye información médica protegida (PHI), información personal identificable (PII) y secretos de las instrucciones, archivos, contexto y etiquetas que uses con backends en la nube. Esta es una regla de uso. Las comprobaciones del directorio y el aislamiento no inspeccionan el contenido en busca de datos sensibles.
- Codex, Antigravity y dsh rechazan directorios de trabajo que se superponen con el estado de cualquier proveedor, ya sea en su ubicación predeterminada o configurada. Esto incluye los directorios superiores, los subdirectorios y los destinos de enlaces simbólicos. Codex y Antigravity también rechazan la raíz del sistema, el directorio personal y sus subdirectorios protegidos.
- De forma predeterminada, las herramientas de archivos HTTP limitan las rutas al directorio de trabajo. La herramienta de comandos HTTP usa los permisos de la cuenta que ejecuta el servidor. Desactívala con `DELEGATE_RUN_BASH=0` si solo necesitas herramientas de archivos. Las URL explícitas de proveedores deben usar HTTP(S). En ausencia de una lista de hosts permitidos, la validación bloquea los hosts conocidos de metadatos y las direcciones de enlace local obtenidas al resolver el host.
- Las dos herramientas de ejecución de Codex aceptan `context_file` dentro del directorio de trabajo. Usa una ruta relativa a un archivo regular, legible y en UTF-8 de hasta 64 KiB, sin enlaces simbólicos en la ruta ni enlaces duros al archivo. Su contenido se agrega a las instrucciones. Codex agrega su instrucción estándar sobre sockets, salvo si especificas `preset="none"` o la tarea ya contiene la palabra `sockets`.

## Documentación adicional

- [Arquitectura](docs/ARCHITECTURE.md)
- [Ejemplos](docs/EXAMPLES.md)
- [Solución de problemas](docs/TROUBLESHOOTING.md)

## Cambios recientes

La versión 0.8.0 cambia el modelo predeterminado y las reglas de cuota de Codex, incorpora archivos de contexto y seguimiento por etiquetas, acorta los resultados y amplía las familias de modelos de Antigravity. Consulta el [registro de cambios](CHANGELOG.md#080---2026-11-29).

## Cómo contribuir

Consulta la [guía de contribución](CONTRIBUTING.md) para reportar errores, proponer ideas y enviar pull requests. Reporta las vulnerabilidades de forma privada según la [política de seguridad](SECURITY.md).

## Licencia

[MIT](LICENSE)
