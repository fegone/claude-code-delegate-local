"""
delegate-local — MCP server.

Despacha agentes definidos en ~/.claude/agents/*.md (o equivalentes por proyecto) a un backend
OpenAI/Anthropic-compatible (LiteLLM, vLLM, llama.cpp server, DeepSeek API, AWS Bedrock, etc.)
con tool calling completo (read_file / write_file / run_bash), preservando el plan/sesión del
orquestador Claude Code que lo invoca.

Filosofía: el orquestador (Claude Code via OAuth, API key, o cualquier setup) decide qué
agentes delegar a backends alternativos cuando el usuario lo pida. Los agentes elegibles se
ejecutan vía esta tool. Los demás siguen vía Agent() normal.

License: MIT
"""
from __future__ import annotations

from delegate_state import enforce_isolation, isolation_environment, IsolationViolation, redacted_exception, workdir_forbidden, METADATA_FIELDS, metadata as job_metadata, persist_failed, owner_alive, watch_fields, sanitize_metadata
import delegate_policy
import dispatch_log
import delegate_state
import gemini_jobs as _gemini_jobs
import mini_suite_guard

import asyncio
import atexit
import fcntl
import functools
from functools import lru_cache
import hashlib
import inspect
import io
import json
import logging
import os
import pathlib
import pwd
import random
import re
import shutil
import signal
import stat
import subprocess
import time
import tempfile
import urllib.parse
import unicodedata
import uuid
from collections import deque
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from fastmcp import Context, FastMCP

# Logger del server. IMPORTANTE: este MCP habla por stdio, asi que nada de
# diagnostico puede ir a stdout (corromperia el protocolo). Sin handler
# configurado, logging usa lastResort, que emite WARNING+ por stderr.
log = logging.getLogger("delegate")

# ────────────────────────────────────────────────────────────────────────────────
# Config — overridable por env vars (registradas en ~/.claude/settings.json)
# ────────────────────────────────────────────────────────────────────────────────
AGENTS_DIR = pathlib.Path(
    os.getenv("DELEGATE_LOCAL_AGENTS_DIR", str(pathlib.Path.home() / ".claude" / "agents"))
)
LITELLM_URL = os.getenv("DELEGATE_LOCAL_URL", "http://localhost:4000/v1/messages")
LITELLM_KEY = os.getenv("DELEGATE_LOCAL_KEY", "")  # inyectado vía env desde Claude Code MCP config

# T09 · Conmutador de gateway (design §4.2, puntos 1-3; plan T09). UN env var para cambiar
# de orígen y otro para volver: `litellm` (default) no cambia absolutamente nada de lo que
# ya funciona hoy; `bifrost` toma el base URL de DELEGATE_BIFROST_URL y la autenticación de
# las virtual keys por carril. El resto del server (formato, streaming, caché, nudge, log)
# no se entera: el conmutador decide solo la URL y la key del despacho.
GATEWAY_LITELLM = "litellm"
GATEWAY_BIFROST = "bifrost"
GATEWAY_VALUES = (GATEWAY_LITELLM, GATEWAY_BIFROST)


def _gateway_from_env(raw: str | None) -> str:
    """Valida DELEGATE_GATEWAY. Un valor desconocido es error de ARRANQUE, no un fallback
    silencioso: es mejor caer aquí que despachar un día entero al gateway equivocado sin
    que nadie se dé cuenta."""
    val = (raw or GATEWAY_LITELLM).strip().lower()
    if not val:
        return GATEWAY_LITELLM
    if val not in GATEWAY_VALUES:
        raise ValueError(
            f"DELEGATE_GATEWAY desconocido: {raw!r} (validos: {' | '.join(GATEWAY_VALUES)})"
        )
    return val


def _gateway_from_file(path: str) -> str:
    """T16 · selector en archivo (`DELEGATE_GATEWAY_FILE`). Mismo rigor que un valor
    desconocido en el env: cualquier defecto es error de ARRANQUE, nunca fallback.
    Exige archivo regular (sin symlink), del uid actual, modo 0600 y JSON
    `{"selector": "<litellm|bifrost>"}`. Nunca imprime el contenido del archivo."""
    label = "DELEGATE_GATEWAY_FILE"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"{label} no se puede abrir ({exc.strerror})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{label} debe ser un archivo regular")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError(f"{label} debe tener modo 0600")
        if info.st_uid != os.geteuid():
            raise ValueError(f"{label} debe ser del uid que corre el MCP")
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise ValueError(f"{label} demasiado grande")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError(f"{label} no es JSON valido") from None
    sel = data.get("selector") if isinstance(data, dict) else None
    if not isinstance(sel, str) or sel not in GATEWAY_VALUES:
        raise ValueError(
            f"{label}: 'selector' debe ser un string en ({' | '.join(GATEWAY_VALUES)})"
        )
    return sel


_GATEWAY_FILE = os.getenv("DELEGATE_GATEWAY_FILE", "").strip()
if "DELEGATE_GATEWAY_FILE" in os.environ and not _GATEWAY_FILE:
    raise ValueError("DELEGATE_GATEWAY_FILE debe ser una ruta no vacia")
# Con archivo, el archivo manda sobre DELEGATE_GATEWAY; sin él, comportamiento de siempre.
GATEWAY = (
    _gateway_from_file(_GATEWAY_FILE)
    if _GATEWAY_FILE
    else _gateway_from_env(os.getenv("DELEGATE_GATEWAY"))
)
# Solo se exigen con el gateway bifrost; con litellm ni se miran.
BIFROST_URL = os.getenv("DELEGATE_BIFROST_URL", "").strip()
BIFROST_LOCAL_URL = os.getenv("DELEGATE_BIFROST_LOCAL_URL", "").strip()
BIFROST_API = os.getenv("DELEGATE_BIFROST_API", "litellm")
if GATEWAY == GATEWAY_BIFROST and BIFROST_API not in ("litellm", "openai"):
    raise ValueError("DELEGATE_BIFROST_API debe ser 'litellm' u 'openai'")
# Cada carril de Bifrost tiene su propia clave y su catálogo explícito.
BIFROST_VK_LOCAL = os.getenv("DELEGATE_BIFROST_VK_LOCAL", "").strip()
BIFROST_VK_CODE = os.getenv("DELEGATE_BIFROST_VK_CODE", "").strip()
if GATEWAY == GATEWAY_BIFROST and not BIFROST_URL:
    raise ValueError("DELEGATE_GATEWAY=bifrost exige DELEGATE_BIFROST_URL (design §4.2)")
if GATEWAY == GATEWAY_BIFROST:
    for _label, _base in (
        ("DELEGATE_BIFROST_URL", BIFROST_URL),
        ("DELEGATE_BIFROST_LOCAL_URL", BIFROST_LOCAL_URL),
    ):
        if not _base:
            continue
        try:
            _parsed = urllib.parse.urlsplit(_base)
            if (
                _parsed.scheme not in ("http", "https")
                or not _parsed.hostname
                or _parsed.username is not None
                or _parsed.password is not None
            ):
                raise ValueError("URL inválida")
        except ValueError:
            raise ValueError(
                f"{_label} debe ser una URL http(s) con host y sin userinfo"
            ) from None
DEFAULT_MODEL = os.getenv("DELEGATE_LOCAL_MODEL", "local-qwen-3-6-35b")
# Optional: auto-route coding agents to a coder-tuned alias when the caller does
# NOT pass model explicitly. OPT-IN — defaults
# to DEFAULT_MODEL, so nothing is rewritten unless you set a distinct alias via env:
#   DELEGATE_LOCAL_CODING_MODEL=<your-coding-model>
CODING_AGENTS = {"coder", "webdev", "backend", "devops", "frontend", "fullstack", "security"}
CODING_MODEL = os.getenv("DELEGATE_LOCAL_CODING_MODEL", DEFAULT_MODEL)
MODE_TAG = "MODE:LOCAL"
# Empirically tuned: coding agents with thinking ON that must run tests and iterate
# (run tests -> fix -> re-run) burn through a low turn budget generating and never
# reach the verify/fix phase. 25 gives room without context saturation. Cloud
# backends (large context, e.g. MiniMax M3 512K, DeepSeek API, Sonnet/Opus) are
# also fine at 25-30.
# Local backends (small thinking-on MoE coder models). A 15-turn budget BREAKS iterative
# coding tasks — the agent gets cut off with tests still red before it can run→fix→re-run.
# 25 is a validated floor for local coding; do NOT lower it.
LOCAL_MAX_TURNS = int(os.getenv("DELEGATE_LOCAL_MAX_TURNS", "25"))
# Cloud backends (MiniMax M3, DeepSeek API, Sonnet/Opus) tienen contextos grandes
# (M3 = 512K) y aguantan más turnos de análisis multi-archivo sin saturar.
# Se resuelve por modelo en _delegate_one_impl cuando max_turns no se pasa explícito.
CLOUD_MAX_TURNS = int(os.getenv("DELEGATE_CLOUD_MAX_TURNS", "60"))
# Auditoría 2026-09-24 §1: antes era 40 plano y cortaba tareas reales que un
# subagente resuelve en 90-180 tool calls (25-60 turnos). Deja de ser restricción
# operativa y pasa a guard-rail; los DEFAULTS por backend siguen conservadores
# (local 25: los MoE pequeños de oMLX saturan su contexto mucho antes de 40 turnos).
HARD_MAX_TURNS = int(os.getenv("DELEGATE_HARD_MAX_TURNS", "150"))
# Hard per-turn wall-clock ceiling. httpx read= only bounds the gap BETWEEN chunks, so a
# backend that dribbles one chunk every few minutes could otherwise keep a single turn
# alive indefinitely. This caps the whole backend call per turn; a hit is treated as a
# transient (retried) like a network drop. Generous default tolerates oMLX serial queues.
TURN_TIMEOUT = int(os.getenv("DELEGATE_TURN_TIMEOUT", "1800"))

# Deadline TOTAL de un despacho. TURN_TIMEOUT es por INTENTO, y los intentos se
# multiplican: BACKEND_MAX_RETRIES+1 intentos x max_turns turnos x 1800s da un techo
# nominal de ~50 HORAS por despacho. No es un hang infinito, pero operativamente da
# igual: el slot del proveedor queda ocupado por trabajo que ya nadie espera. Este
# deadline envuelve TODO (turnos, reintentos, backoff y ejecucion de herramientas) y
# convierte ese techo en algo predecible.
DISPATCH_TIMEOUT = int(os.getenv("DELEGATE_DISPATCH_TIMEOUT", "3600"))

# Margen minimo para que valga la pena empezar otro intento: si queda menos que esto
# antes del deadline, se corta con un error claro en vez de lanzar una llamada que
# morira a medias.
DISPATCH_MIN_SLICE = 30
# Real-world finding (2026-07-06 benchmark): a deep-reasoning "-max" tier alias
# (e.g. deepseek-v4-flash-max, glm-coding-plan-max) can burn its ENTIRE max_tokens
# budget on thinking before emitting any usable output — with DeepSeek this once
# meant 0 tool calls and an empty final_response at the 65536 default. Callers
# forgetting to pass a bigger max_tokens for a "-max" dispatch is a silent-failure
# footgun, not a real capability gap (verified: both models solved the same task
# fine once given enough budget). Auto-bump the default for any model alias whose
# name signals maximum reasoning effort, so this doesn't depend on remembering.
# How many times a tool-less turn gets prodded before the loop accepts it as finished.
# See the nudge block in the agentic loop for why ending on the first one is wrong.
# 2 is deliberate: one nudge catches the common "announced but didn't act" case, a second
# covers a model that acknowledges the nudge in prose before acting. Beyond that it is
# almost certainly genuinely done and further prodding just burns turns.
# Bajado a 1 el 2026-08-18: el system prompt ahora dice explicitamente "no anuncies,
# actua", que es el caso que cazaba el primer nudge. El segundo casi siempre solo
# repetia la respuesta anterior — medido en auditorias con GLM-5.3 y qwen-3-8-max,
# ambas gastaron 2 turnos para obtener dos veces la misma declaracion de completitud.
MAX_COMPLETION_NUDGES = int(os.getenv("DELEGATE_MAX_NUDGES", "1"))
# Kill switch for the cache_control breakpoints (see _apply_cache_control). On by default:
# without it, Anthropic-format backends reprocess the entire growing conversation on every
# turn of an agentic loop.
DELEGATE_PROMPT_CACHING = os.getenv("DELEGATE_PROMPT_CACHING", "1") not in ("0", "false", "False")
# F1a/T09 (hallazgo 15): a quién se le reenvía el reasoning de los turnos pasados.
#   - "auto" (default): solo a los providers que lo EXIGEN (deepseek-*: si no se le
#     devuelve su reasoning_content al continuar con tools, se desincroniza con él).
#   - "1": a todos (el override original de F1a).
#   - "0": a nadie: donde no lo piden solo infla la entrada.
# En "auto" NUNCA se manda a quien lo rechaza; solo deepseek-* lo necesita.
RESEND_REASONING = os.environ.get("DELEGATE_RESEND_REASONING", "auto").strip().lower()


def _is_deepseek_model(model: str | None) -> bool:
    """DeepSeek exige que se le reenvíe su reasoning_content previo (hallazgo 15)."""
    return str(model or "").lower().startswith("deepseek")


def _should_resend_reasoning(model: str | None) -> bool:
    """¿Se le manda al provider el reasoning de los turnos anteriores?

    DELEGATE_RESEND_REASONING: "auto" (default) = solo a quien lo necesita (deepseek-*),
    "1" = a todos, "0" = a nadie. Un valor desconocido cae en auto: mejor no mandar un
    campo a quien lo rechaza que caer en desincronización con quien lo exige.
    """
    if RESEND_REASONING in ("1", "true", "yes", "always"):
        return True
    if RESEND_REASONING in ("0", "false", "no", "never"):
        return False
    return _is_deepseek_model(model)


# T09 (hallazgo 15, revisión de Security): el replay del reasoning lo decide el modelo que
# RESPONDIÓ el turno, no el que se pidió. El bucle agéntico marca cada mensaje assistant con
# el `response_model`/`_served` real de ese turno; si el gateway hizo fallback (pedimos
# deepseek y contestó glm), devolverle el reasoning a glm es mandarle un campo que no pidió.
ANSWERED_MODEL_KEY = "_answered_model"
# Marca ausente = mensaje que no viene del bucle (histórico del cliente): se decide con el
# modelo pedido, como antes de este cambio.
_NO_PROVENANCE = object()


def _reasoning_target_for_turn(msg: dict, requested_model: str | None) -> str | None:
    """Modelo al que pertenece el reasoning de este turno del historial.

    Con ``_answered_model`` presente se usa ese valor tal cual: si está vacío/None (ruteo
    desconocido) devuelve None y ``_should_resend_reasoning(None)`` no reenvía nada —
    fail-safe: mejor no mandar un campo a quien no consta que lo exija.
    Sin la marca (histórico ajeno al bucle) se cae al modelo pedido.
    """
    answered = msg.get(ANSWERED_MODEL_KEY, _NO_PROVENANCE)
    if answered is _NO_PROVENANCE:
        return requested_model
    return answered or None
# F1b: cuantos tool_result recientes se mandan integros. Los mas viejos se reemplazan por
# una linea que dice que existieron. 0 desactiva el desalojo.
KEEP_TOOL_RESULTS = int(os.getenv("DELEGATE_KEEP_TOOL_RESULTS", "6"))
NUDGE_TEXT = (
    "You ended your turn without calling a tool. If the task is fully complete AND you "
    "have verified it (tests run and passing, files actually written), provide the complete "
    "final deliverable in this reply and stop. If you were about to do something — "
    "run tests, write a file, check a result — "
    "do it now by calling the tool. Do not describe an action instead of taking it."
)

DEFAULT_MAX_TOKENS = 65536
BIFROST_LOCAL_MAX_TOKENS_ENV = "DELEGATE_BIFROST_LOCAL_MAX_TOKENS"
try:
    BIFROST_LOCAL_MAX_TOKENS = int(os.getenv(BIFROST_LOCAL_MAX_TOKENS_ENV, "16384"))
except ValueError:
    raise ValueError(f"{BIFROST_LOCAL_MAX_TOKENS_ENV} must be an integer in 1..1_000_000") from None
if not 1 <= BIFROST_LOCAL_MAX_TOKENS <= 1_000_000:
    raise ValueError(f"{BIFROST_LOCAL_MAX_TOKENS_ENV} must be an integer in 1..1_000_000")
MAX_TIER_MAX_TOKENS = 150_000
MAX_TIER_SUFFIXES = ("-max",)  # extend here if new "-max"-style aliases appear

# The "-max" suffix is not the only signal. Some aliases reason heavily BY DEFAULT
# and hit the exact same wall with nothing in the name to warn you. Verified
# 2026-08-04: deepseek-v4-flash — which reasons at "high" out of the box, which is
# why no separate "-think" alias exists for it — burned ~16k tokens of reasoning and
# returned an EMPTY response at the 65536 default, reproducibly, on open-ended
# prompts. Matching only on the
# suffix left the plain aliases exposed to the failure the suffix rule was written
# to prevent. Prefix match, so a tier variant ("-max") and the plain alias both get
# the headroom.
HIGH_REASONING_PREFIXES = ("deepseek-v4-flash",)

# Hard per-provider output-token ceilings. A provider REJECTS a request whose
# max_tokens exceeds its cap, so the "-max" auto-bump above (and any over-eager
# explicit value) must be clamped to the target provider's limit. Verified live
# 2026-07-08: GLM/Z.ai (Anthropic endpoint) returns error 1210 "range [1,131072]"
# for max_tokens > 131072; DeepSeek V4 accepted 200000 without error → no cap here.
# Keyed by alias prefix; models not listed are treated as unbounded/unknown.
# F6b: avisar cuando quedan pocos turnos, no solo al principio.
# El presupuesto se anuncia UNA vez en el system prompt ("Turn budget: N"), pero el agente
# no lleva la cuenta: quema turnos en suites lentas (una de 2 min = un turno entero) y se
# entera de que se quedo sin margen cuando ya no puede escribir nada. Medido en Peptides
# 2026-08-20: 7 despachos, la mayoria muertos con `turn_limit_pending_tools`; el que siguio
# la regla "commitea antes de verificar" dejo el trabajo salvado y el que la ignoro perdio
# 20 minutos sin una linea. Esto pone esa regla en el mecanismo en vez de en el prompt.
TURN_WARN_REMAINING = 3

# ...pero a un agente de SOLO LECTURA ese mismo aviso le pide justo lo que no debe
# hacer. Medido el 2026-09-18 en LicitaRD: cuatro revisores 4R corrieron sobre el
# workdir del orquestador, que tenía cambios a medio hacer, y el aviso les dijo
# "ejecuta git add -A && git commit". Dos lo reportaron como intento de inyección y
# lo ignoraron; si alguno obedece, commitea el trabajo sin terminar de OTRO agente
# —y con `-A`, todo lo que hubiera en el árbol— firmado como suyo. El entregable de
# un revisor es su informe, no un commit.
AGENTES_DE_SOLO_LECTURA = ("review", "audit", "explor", "investig")


def _es_agente_de_solo_lectura(agent_name: str) -> bool:
    nombre = (agent_name or "").lower()
    return any(pista in nombre for pista in AGENTES_DE_SOLO_LECTURA)

PROVIDER_MAX_TOKENS_CAP = {
    "glm-": 131_072,  # GLM-5.2 via Z.ai Anthropic-native endpoint
    # Alibaba Token Plan (qwen3.8-max y familia). Verificado live 2026-08-09:
    # max_tokens=150000 -> "Range of max_tokens should be [1, 131072]". El alias
    # termina en "-max", asi que sin este cap el auto-bump a MAX_TIER_MAX_TOKENS
    # lo hace rechazar TODA request.
    "qwen-3-8": 131_072,
    # Xiaomi MiMo Token Plan (2026-09-24): max_completion_tokens range [1, 131072]
    # per its OpenAI-compatible API docs.
    "mimo-": 131_072,
}

# ── Concurrencia POR PROVEEDOR ──────────────────────────────────────────────────
# El cap de paralelismo NO es global: cada backend tiene su propio cuello de botella.
#
#   local-/ornith  → slots FÍSICOS del oMLX del Mac Studio (3 en total, 1 reservado
#                    para el día a día: Nicole, pipeline, Hermes). Subirlo satura la
#                    máquina y degrada trabajo de producción.
#   glm-/deepseek- → no usan esos slots (corren en Z.ai / DeepSeek). Su único límite
#                    real es la cuota del plan, que se consume más rápido pero no se
#                    "satura" como un servidor local.
#
# Semáforos INDEPENDIENTES por proveedor: 6 GLM + 6 DeepSeek = 12 corriendo a la vez,
# sin que ninguno le robe slots al otro ni al backend local.
# Override por proveedor: DELEGATE_CONCURRENCY_GLM, _DEEPSEEK, _LOCAL, _CODEX, ...
PROVIDER_CONCURRENCY = {
    # Per MODEL, not per provider (Felix, 2026-08-27). Longest prefix wins,
    # so these specific entries take precedence over the family ones below and
    # each model gets its own pool of six, shared across every open session.
    #
    # Two DeepSeek models at six each is twelve concurrent against DeepSeek.
    # z.ai measured clean at 6 and rate-limited at 9 (2026-08-18); there is no
    # equivalent measurement for DeepSeek, so this is the first number to
    # revisit if 429s start appearing.
    "deepseek-v4-flash": 6,
    "qwen-3-8-max": 6,
    # 🚨 GLM is the DELIBERATE exception: every glm-* alias shares ONE pool of six
    # (Felix, 2026-08-28). There is no "glm-coding-plan" entry on purpose, so the
    # family prefix below catches all of them — glm-coding-plan, -think, -max AND
    # glm-5-3-flash. Giving glm-5-3-flash its own six would have meant twelve
    # concurrent against z.ai, which measured clean at 6 and rate-limited at 9
    # (2026-08-18). They also bill the same flat coding plan, so separate pools
    # would only spend one quota twice as fast.
    # ornith and local- are the SAME GPU in two separate buckets, so this is
    # eight concurrent against oMLX. Measured 2026-08-27, clinic closed:
    # aggregate throughput PEAKS at 6 concurrent (121 tok/s) and DROPS at 8
    # (112 tok/s), while each individual request falls from 56 to 19 tok/s.
    # Nicole answers patients on this same lane and already drops to 20 tok/s
    # whenever Edgar runs OCR. This trades patient latency for agent throughput.
    "ornith": 6,
    "local-": 2,
    "glm-": 6,
    "deepseek-": 6,
    "minimax": 4,
    "grok": 4,
    "codex": 4,
    "gpt-": 4,
    # Alibaba Token Plan. 6 por decision de Felix (2026-08-09), a la par de
    # glm-/deepseek-. Medido ese dia sobre una corrida real: 241 requests
    # movieron 10.5M tokens de ENTRADA contra 247K de salida (ratio 42:1) — el
    # gasto aqui lo domina el contexto que cada turno rearrastra, no la
    # generacion. Con 6 en paralelo eso se multiplica, asi que la palanca de
    # ahorro es max_turns por despacho, NO este numero.
    "qwen-": 6,
    # Xiaomi MiMo Token Plan (2026-09-24). ONE shared pool for every mimo-* alias,
    # like GLM: same plan, same key, 100 RPM documented for the whole account.
    "mimo-": 6,
}
DEFAULT_PROVIDER_CONCURRENCY = int(os.getenv("DELEGATE_CONCURRENCY_DEFAULT", "4"))

# ── Failover when a model's pool is full (Felix, 2026-08-27) ────────────────────
#
# Six slots per model are shared across every open session. When all six are
# taken, a dispatch used to sit in the queue and then fail. Instead it now walks
# a chain of equivalent models.
#
# 🔴 LOCAL MODELS AND CODEX NEVER FAIL OVER, by explicit instruction:
#   * local-/ornith run on the Mac Studio and see PHI. A silent hop to a cloud
#     provider would take patient data off-premise and nobody would notice — the
#     whole point of running them locally. Enforced in code below, not in docs.
#   * codex/gpt- bill against the ChatGPT Plus plan, not an API key. Falling
#     over from it is meaningless; falling over TO it would burn plan quota.
#
# ⚠️ "The same level of thinking" is a NOMINAL mapping, not a measured one.
# Measured on these very models: GLM's -max does not think more than -think;
# Qwen 3.8's reasoning_effort does not scale at all (low 1,910 tk vs high 1,220);
# DeepSeek's medium/high/max are indistinguishable (7x variance inside one
# level). The chain preserves the NAME of the tier because that is the best
# available, not because the models were shown to reason alike.
#
# ⚠️ GLM and Qwen bill $0 (flat plans); DeepSeek bills per token. DeepSeek sits
# LAST in every chain so a busy afternoon does not quietly turn into an invoice.
NO_FAILOVER_PREFIXES = ("local-", "ornith", "codex", "gpt-")

FAILOVER_CHAINS = {
    "glm-coding-plan":       ["qwen-3-8-max", "deepseek-v4-flash"],
    "glm-coding-plan-think": ["qwen-3-8-max", "deepseek-v4-flash"],
    "glm-coding-plan-max":   ["qwen-3-8-max", "deepseek-v4-flash-max"],
    # No GLM in this chain: every glm-* alias shares one pool, so a hop from one
    # GLM to another would queue for the very slot that is already full.
    "glm-5-3-flash":         ["qwen-3-8-max", "deepseek-v4-flash"],
    "qwen-3-8-max":          ["glm-coding-plan-think", "deepseek-v4-flash"],
    "qwen-3-8-max-think":    ["glm-coding-plan-think", "deepseek-v4-flash"],
    "deepseek-v4-flash":     ["glm-coding-plan-think", "qwen-3-8-max"],
    "deepseek-v4-flash-max": ["glm-coding-plan-max", "qwen-3-8-max"],
    "minimax-m3":            ["glm-coding-plan-think", "qwen-3-8-max", "deepseek-v4-flash"],
    "grok-4-5":              ["glm-coding-plan-think", "qwen-3-8-max", "deepseek-v4-flash"],
    # No MiMo inside MiMo chains: all mimo-* share one pool (see PROVIDER_CONCURRENCY).
    "mimo-flash":            ["glm-5-3-flash", "qwen-3-8-max", "deepseek-v4-flash"],
    "mimo-flash-think":      ["glm-coding-plan-think", "qwen-3-8-max", "deepseek-v4-flash"],
    "mimo-pro":              ["glm-coding-plan-max", "qwen-3-8-max-think", "deepseek-v4-flash"],
}

# Seconds a FALLBACK waits for its own slot. Short on purpose: the point is to
# find a model with room now, not to queue four times over.
FAILOVER_GRACE = float(os.getenv("DELEGATE_FAILOVER_GRACE", "10"))


def _failover_enabled() -> bool:
    """Switch providers only when the server operator explicitly enables failover."""
    return os.getenv("DELEGATE_FAILOVER", "").strip().lower() in ("1", "true", "on", "yes")


def _is_no_failover(model: str) -> bool:
    """Local models and Codex are pinned to themselves, in both directions."""
    if not isinstance(model, str):
        return True
    m = model.lower()
    return any(m.startswith(p) for p in NO_FAILOVER_PREFIXES)


def _failover_candidates(model: str) -> list[str]:
    """Models to try after `model`, once its pool is full.

    Returns [] for anything local or Codex. Also filters the chain itself, so a
    chain edited later can never route a local model outward or a remote model
    into the GPU: the guard holds even if the table above is wrong.
    """
    if _is_no_failover(model) or not _failover_enabled():
        return []
    chain = FAILOVER_CHAINS.get((model or "").lower(), [])
    if GATEWAY == GATEWAY_BIFROST:
        if model not in BIFROST_CODE_ALIASES:
            return []
        return [m for m in chain if m in BIFROST_CODE_ALIASES]
    return [m for m in chain if not _is_no_failover(m)]


_provider_semaphores: dict[str, asyncio.Semaphore] = {}
_provider_sem_lock: asyncio.Lock | None = None


def _provider_key(model: str) -> str:
    """Bucket de concurrencia al que pertenece un modelo. Prefijo más largo gana, para
    que 'glm-coding-plan-max' y 'glm-' no caigan en buckets distintos por accidente."""
    if not isinstance(model, str):
        return "_default"
    m = model.lower()
    best = ""
    for prefix in PROVIDER_CONCURRENCY:
        if m.startswith(prefix) and len(prefix) > len(best):
            best = prefix
    return best or "_default"


def _provider_concurrency(key: str) -> int:
    """Slots del bucket. Env var por proveedor gana sobre la tabla."""
    env = "DELEGATE_CONCURRENCY_" + key.strip("-_").upper().replace("-", "_")
    raw = os.getenv(env)
    if raw:
        try:
            n = int(raw)
            if n >= 1:
                return n
        except ValueError:
            pass
    return PROVIDER_CONCURRENCY.get(key, DEFAULT_PROVIDER_CONCURRENCY)


async def _get_provider_semaphore(model: str) -> tuple[asyncio.Semaphore, str]:
    """Semáforo del proveedor de `model`, creado perezosamente. El lock evita que dos
    corutinas creen dos semáforos distintos para el mismo bucket bajo carga."""
    global _provider_sem_lock
    key = _provider_key(model)
    if _provider_sem_lock is None:
        _provider_sem_lock = asyncio.Lock()
    async with _provider_sem_lock:
        sem = _provider_semaphores.get(key)
        if sem is None:
            sem = asyncio.Semaphore(_provider_concurrency(key))
            _provider_semaphores[key] = sem
    return sem, key


def _provider_max_tokens_cap(model: str) -> int | None:
    """The hard output-token ceiling for a model's provider, or None if unbounded/unknown."""
    if not isinstance(model, str):
        return None
    m = model.lower()
    for prefix, cap in PROVIDER_MAX_TOKENS_CAP.items():
        if m.startswith(prefix):
            return cap
    return None


# ── Politica de presupuesto por ALIAS (explicita, no adivinada por el nombre) ────
# Inferir el presupuesto del SUFIJO del alias es fragil y ya produjo un fallo mudo:
# "qwen-3-8-max-think" razona alto pero termina en "-think", no en "-max", asi que no
# calificaba para el presupuesto ampliado y se quedaba en DEFAULT_MAX_TOKENS. El
# razonamiento se comia el presupuesto entero y la respuesta salia VACIA, sin error.
# Un alias listado aqui gana su valor explicito; uno no listado cae al heuristico de
# abajo (que se conserva para no romper aliases nuevos) y deja un warning para que se
# registre en vez de fallar en silencio.
MODEL_BUDGET_POLICY = {
    "qwen-3-8-max-think": 131_072,   # razona alto; cap del provider = 131072
    "qwen-3-8-max": 131_072,
    "qwen-3-8-max-high": 131_072,    # razona alto; mismo cap que -think
    "glm-coding-plan-max": 131_072,  # budget de thinking 64K
    "glm-coding-plan-think": 65_536,  # budget de thinking 16K
    "glm-coding-plan": 65_536,
    # Thinking CANNOT be disabled on glm-5.3-flash (z.ai only accepts
    # thinking.type "enabled"), and its budget is 16K. Left on the default it
    # can spend the whole allowance reasoning and return an EMPTY response.
    "glm-5-3-flash": 65_536,
    "glm-5-3-flash-low": 65_536,     # presupuesto 1k
    "glm-5-3-flash-medium": 65_536,  # presupuesto 4k
    "glm-5-3-flash-high": 65_536,    # presupuesto 16k
    "deepseek-v4-flash": 150_000,
    "deepseek-v4-flash-max": 150_000,
    # MiMo reasons by default ("thinking" enabled) and caps output at 131072.
    # mimo-flash runs with thinking disabled, so the default budget is enough.
    "mimo-flash": 65_536,
    "mimo-flash-think": 131_072,
    "mimo-pro": 131_072,
}


def _is_litellm_endpoint(endpoint: str | None) -> bool:
    """True si la URL apunta al proxy LiteLLM configurado (no a un provider directo).

    delegate_to_provider puede apuntar a z.ai/DeepSeek/etc. directo; ahi el header de
    LiteLLM no aplica (seria ignorado, pero no tiene por que viajar).
    """
    if not endpoint or not LITELLM_URL:
        return False
    try:
        a = urllib.parse.urlsplit(endpoint)
        b = urllib.parse.urlsplit(LITELLM_URL)
    except ValueError:
        return False
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


def _should_nudge(stop_reason: str | None, text: str | None) -> bool:
    """Si vale la pena re-preguntarle a un turno que no pidio herramientas.

    Solo cuando el turno termino NORMALMENTE y dijo algo: ahi la respuesta puede ser
    un anuncio a medias ("ahora corro los tests") que conviene interrogar.

    Un turno cortado por max_tokens (o filtrado, o truncado a media transmision) NO
    anuncio y paro: se quedo sin presupuesto, y volver a preguntar no lo arregla porque
    el turno siguiente lleva el mismo presupuesto y muere igual — un fallo se vuelve
    tres llamadas largas. Una respuesta vacia tampoco tiene nada que interrogar.
    """
    return stop_reason == "end_turn" and bool((text or "").strip())


def _policy_max_tokens(model: str) -> int | None:
    """Presupuesto explicito del alias, o None si no esta en la tabla."""
    if not isinstance(model, str):
        return None
    return MODEL_BUDGET_POLICY.get(model.lower().strip())


def _wants_max_tier_budget(model: str) -> bool:
    """True when a model needs the larger default token budget.

    Two ways to qualify: an explicit deep-reasoning tier ("-max" suffix), or an
    alias that reasons heavily by default and so hits the same starvation without
    advertising it in its name.
    """
    if not isinstance(model, str):
        return False
    m = model.lower()
    return m.endswith(MAX_TIER_SUFFIXES) or m.startswith(HIGH_REASONING_PREFIXES)


def _resolve_max_tokens(model: str, max_tokens: int | None) -> int:
    """None (caller didn't pass one) => model-aware default; explicit value otherwise.
    Either way the result is clamped to the provider's hard cap so a "-max" auto-bump
    (or an over-eager explicit value) can't trigger a provider rejection (GLM 1210)."""
    # Coerce/guard: a non-int or <= 0 value from a caller must not crash the clamp math
    # or send a nonsense max_tokens to the backend — fall back to the model-aware default.
    if max_tokens is not None:
        try:
            max_tokens = int(max_tokens)
        except (TypeError, ValueError):
            max_tokens = None
        else:
            if max_tokens <= 0:
                max_tokens = None
    if max_tokens is None:
        policy = _policy_max_tokens(model)
        if policy is not None:
            max_tokens = policy
        elif _wants_max_tier_budget(model):
            max_tokens = MAX_TIER_MAX_TOKENS
        else:
            max_tokens = DEFAULT_MAX_TOKENS
            if isinstance(model, str) and model.strip():
                log.warning(
                    "alias %r sin politica de presupuesto explicita; usando el default %d. "
                    "Si este modelo razona alto puede devolver respuesta vacia: agregalo a "
                    "MODEL_BUDGET_POLICY.", model, DEFAULT_MAX_TOKENS,
                )
    cap = _provider_max_tokens_cap(model)
    if cap is not None and max_tokens > cap:
        max_tokens = cap
    return max_tokens


# Backend transient-error retry policy. Only RETRYABLE_STATUS + network timeouts get
# retried; 4xx (bad payload/auth, incl. GLM's 1210 max_tokens error) are deterministic
# config bugs and fail fast so retries don't burn time/quota. Backoff = per-attempt
# seconds; a server Retry-After header (when present) overrides the backoff. Retries
# matter most for the cloud externals (429 rate-limits, transient 5xx) where a single
# blip would otherwise discard a whole multi-turn dispatch (and, for pay-per-token
# providers, the thinking tokens already billed).
BACKEND_MAX_RETRIES = 3
# 529 = "overloaded" de Anthropic/z.ai. Es transitorio por definición y estaba fuera de la
# lista: caía al error inmediato y descartaba el despacho entero. Verificado en vivo el
# 2026-08-17: z.ai devolvió 529 siete veces seguidas bajo concurrencia 3.
RETRYABLE_STATUS = {429, 500, 502, 503, 504, 529}
RETRY_BACKOFF = (1.0, 2.0, 4.0, 8.0)
# "No pude ni abrir el socket" casi siempre significa "el backend esta levantando", no
# "el backend esta roto". Medido en el proxy LiteLLM de Neola el 2026-08-28: un
# `launchctl kickstart -k` lo deja rechazando conexiones nuevas 65,3 s una vez y 55,4 s
# otra (hueco entre la ultima peticion servida y la primera de despues). uvicorn hace
# apagado ordenado -- "Waiting for connections to close" -- asi que deja terminar lo que
# ya iba a mitad de stream y rechaza SOLO lo nuevo; por eso se lo comen los despachos
# largos, que abren una conexion por turno.
#
# La escalera normal suma 1+2+4 = 7 s y ademas usa equal-jitter hacia ABAJO, o sea que en
# la practica se rinde entre los 3,5 y los 7 s. Un minuto caido contra siete segundos de
# paciencia: tres despachos de 10-15 turnos murieron por esto en una sola noche.
#
# Aqui el jitter va hacia ARRIBA: volver antes de tiempo es exactamente el fallo que se
# quiere evitar, y reintentar una conexion rechazada no gasta tokens ni pierde trabajo.
# La escalera se clampa en su ultimo escalon, asi que 7 reintentos dan
# 1+2+4+8+16+32+32 = 95 s de base (hasta ~119 s con jitter). El primer intento fue de 63 s
# y el test lo rechazo: quedaba 2,3 s POR DEBAJO del peor reinicio medido (65,3 s). Un
# margen que solo cubre el caso promedio no cubre nada.
CONNECT_MAX_RETRIES = 7
CONNECT_BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0)
# Techo del Retry-After del servidor. El cap viejo de 30s hacía que, cuando GLM pedía
# esperar 60-120s, el delegate volviera antes de tiempo y agravara el 429.
RETRY_AFTER_MAX = 120.0


class BackendStreamError(Exception):
    """An SSE `error` event arrived mid-stream (after 200 OK). `retryable` says whether
    the dispatch retry loop should retry it: transient (overload/timeout/server) → yes;
    deterministic (auth/invalid_request/not_found) → no, fail fast."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


# Anthropic/OpenAI error `type`s that are deterministic — retrying just burns time/quota.
_NON_RETRYABLE_STREAM_ERRORS = {
    "authentication_error", "permission_error", "invalid_request_error",
    "not_found_error", "invalid_api_key", "billing_error",
}


def _stream_error_retryable(err_type: str | None) -> bool:
    return (err_type or "").strip().lower() not in _NON_RETRYABLE_STREAM_ERRORS


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse a Retry-After header (seconds OR HTTP-date form) into a capped float, or None."""
    val = response.headers.get("retry-after")
    if not val:
        return None
    try:
        return max(0.0, min(float(val), RETRY_AFTER_MAX))
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(val)
        if dt is not None:
            import datetime
            now = datetime.datetime.now(dt.tzinfo)
            return max(0.0, min((dt - now).total_seconds(), RETRY_AFTER_MAX))
    except (TypeError, ValueError):
        pass
    return None


def _retry_delay(attempt: int, retry_after: float | None = None, *, connect: bool = False) -> float:
    """Segundos a esperar antes del próximo intento, con jitter.

    Sin jitter, varios agentes rebotados por el mismo 429 vuelven a golpear el backend
    EXACTAMENTE a la vez y se rebotan de nuevo. Con Retry-After el jitter va POR ENCIMA
    de lo pedido (nunca antes de lo que el servidor mandó); sin él se usa equal-jitter
    sobre el backoff exponencial.
    """
    if retry_after is not None:
        return retry_after + random.uniform(0.0, min(retry_after * 0.25, 5.0))
    if connect:
        # Jitter hacia ARRIBA, nunca hacia abajo: con equal-jitter el peor caso vuelve a
        # los 31,5 s y no cubre una ventana de reinicio de 55-65 s.
        base = CONNECT_BACKOFF[min(attempt, len(CONNECT_BACKOFF) - 1)]
        return base + random.uniform(0.0, base * 0.25)
    base = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
    return random.uniform(base * 0.5, base)


def _derive_base(url: str) -> str:
    """Strip a trailing /v1[/...] path segment to get the API base, robustly (handles
    endpoints not ending exactly in /v1/messages)."""
    p = urllib.parse.urlsplit(url)
    path = p.path
    idx = path.find("/v1/")
    if idx != -1:
        path = path[:idx]
    elif path.endswith("/v1"):
        path = path[:-3]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, path.rstrip("/"), "", ""))
# Bound each page and reject oversized reads that do not request a range.
MAX_READ_CHARS = 8000
# Guard: don't slurp a giant file fully into RAM before applying MAX_READ_CHARS.
MAX_READ_FILE_BYTES = int(os.getenv("DELEGATE_MAX_READ_FILE_BYTES", str(64 * 1024 * 1024)))
# Cap on a single write_file payload.
MAX_WRITE_BYTES = int(os.getenv("DELEGATE_MAX_WRITE_BYTES", str(8 * 1024 * 1024)))

# ── Agent-tool sandboxing ────────────────────────────────────────────────────
# run_bash kill-switch (default ON — coding agents need it to run tests) + bounds.
RUN_BASH_ENABLED = os.getenv("DELEGATE_RUN_BASH", "1").lower() not in ("0", "false", "no")
RUN_BASH_TIMEOUT = int(os.getenv("DELEGATE_RUN_BASH_TIMEOUT", "120"))
# Auditoría 2026-09-24 §3: una suite real (pytest -q sobre ~20 archivos de tests)
# tarda 160-190s, MÁS que el timeout plano de 120s: el process group moría a media
# suite y el agente no podía verificar su trabajo. Defaults por backend: cloud 600
# (DELEGATE_CLOUD_RUN_BASH_TIMEOUT), local 120 — conservador a propósito: los slots
# oMLX comparten GPU/event-loop y el semáforo _BASH_MAX_CONCURRENCY; un turno con K
# llamadas x 600s lo retendría K×600s. DELEGATE_RUN_BASH_TIMEOUT sigue siendo el
# override global explícito y gana sobre ambos defaults.
CLOUD_RUN_BASH_TIMEOUT = int(os.getenv("DELEGATE_CLOUD_RUN_BASH_TIMEOUT", "600"))
# Techo absoluto del `timeout` por llamada de run_bash (clamp [1, RUN_BASH_MAX]).
RUN_BASH_MAX = int(os.getenv("DELEGATE_RUN_BASH_MAX", "1800"))


# Coincidencia exacta con el nombre que se transmite. Los prefijos de presupuesto
# y las cadenas de failover no conceden acceso a ningún carril de Bifrost.
# Niveles de razonamiento (2026-12-14): 16 alias `<modelo>-<nivel>`, los nombres viejos siguen
# como sinónimos. Solo existe el nivel que el backend soporta de verdad.
BIFROST_LOCAL_LEVEL_ALIASES = frozenset(
    f"local-qwen-3-8{kind}-{level}"
    for kind in ("", "-abliterated")
    for level in ("off", "low", "medium", "xhigh")
)
BIFROST_CODE_LEVEL_ALIASES = frozenset({
    "deepseek-v4-flash-off", "deepseek-v4-flash-high",
    "qwen-3-8-max-high", "qwen-3-8-max-off", "mimo-pro-off",
    "glm-5-3-flash-low", "glm-5-3-flash-medium", "glm-5-3-flash-high",
})
BIFROST_LOCAL_ALIASES = frozenset({
    "local-qwen-3-6-35b", "ornith", "ornith-2-3-0-36b", "neola-soap",
}) | BIFROST_LOCAL_LEVEL_ALIASES
BIFROST_CODE_ALIASES = frozenset({
    "glm-5-3-flash", "qwen-3-8-max", "qwen-3-8-max-think",
    "deepseek-v4-flash", "deepseek-v4-flash-max", "minimax-m3",
}) | BIFROST_CODE_LEVEL_ALIASES


def _is_local_backend(model: str | None) -> bool:
    """Clasificación para presupuestos y tiempos de espera."""
    if GATEWAY == GATEWAY_BIFROST:
        return isinstance(model, str) and model in BIFROST_LOCAL_ALIASES
    m = str(model or "").lower()
    return m.startswith("local-") or m.startswith("ornith")


def _bifrost_endpoint(base: str | None = None) -> str:
    """Base de Bifrost convertida en endpoint de mensajes. La rama Anthropic usa la
    URL tal cual y la rama OpenAI la deriva con `_derive_base` (corta en `/v1/` y deja
    `.../litellm` → `.../litellm/v1/chat/completions`, auditoría §2.6 / design §4.2), así
    que la ruta es siempre `/litellm/...` y nunca `/anthropic/...`."""
    if base is None:
        base = BIFROST_URL
    if not base:
        raise ValueError("DELEGATE_GATEWAY=bifrost exige DELEGATE_BIFROST_URL (design §4.2)")
    base = base.rstrip("/")
    if base.endswith("/v1/messages"):
        return base
    if base.endswith("/litellm"):
        return f"{base}/v1/messages"
    return f"{base}/litellm/v1/messages"


def _gateway_for(
    model: str | None, url: str | None = None, key: str | None = None
) -> tuple[str, str]:
    """(endpoint, key) a los que va ESTE despacho según DELEGATE_GATEWAY (design §2.3).

    - `url`/`key` explícitos por despacho (`delegate_to_provider`) mandan sobre el
      conmutador: quien pide un backend propio lo recibe tal cual.
    - `litellm` (default): LITELLM_URL/LITELLM_KEY, idéntico a antes del T09.
    - `bifrost`: solo se aceptan los alias de los dos catálogos explícitos.
    """
    if GATEWAY == GATEWAY_BIFROST and not url:
        if not isinstance(model, str):
            raise ValueError("Alias no autorizado para Bifrost")
        if model in BIFROST_LOCAL_ALIASES:
            if not BIFROST_LOCAL_URL:
                raise ValueError("El carril local exige DELEGATE_BIFROST_LOCAL_URL")
            base, lane = BIFROST_LOCAL_URL, BIFROST_VK_LOCAL
        elif model in BIFROST_CODE_ALIASES:
            base, lane = BIFROST_URL, BIFROST_VK_CODE
        else:
            raise ValueError("Alias no autorizado para Bifrost")
        # URLs del entorno del operador: el guard SSRF solo valida provider_url
        # explícitos en delegate_to_provider, nunca estos gateways configurados.
        return _bifrost_endpoint(base), lane if key is None else key
    return url if url else LITELLM_URL, key if key is not None else LITELLM_KEY


def _served_from_headers(headers: object) -> dict[str, str]:
    """Cabeceras con las que Bifrost dice QUIÉN contestó de verdad (design §4.2, punto 4):
    `x-bifrost-provider`, `x-bifrost-resolved-model` y cualquier `x-bifrost-routing-info-*`.
    En LiteLLM no existen y sale vacío, así que hoy no cambia nada."""
    try:
        items = list(headers.items())  # type: ignore[union-attr]
    except Exception:
        return {}
    served: dict[str, str] = {}
    for k, v in items:
        lk = str(k).lower()
        if lk.startswith("x-bifrost-routing-info") or lk in (
            "x-bifrost-provider",
            "x-bifrost-resolved-model",
        ):
            served[lk] = str(v)
    return served


def _answered_by_note(requested: str | None, answered: str | None) -> str | None:
    """`answered_by: deepseek-flash (requested glm-5-3-flash)` cuando el que contestó NO es
    el alias pedido, None cuando coinciden o cuando no sabemos quién contestó (hallazgo 4:
    un fallback del gateway/proxy nunca más queda escondido)."""
    req = str(requested or "").strip()
    ans = str(answered or "").strip()
    if not req or not ans or ans.casefold() == req.casefold():
        return None
    return f"answered_by: {ans} (requested {req})"


def _default_bash_timeout(model: str | None) -> int:
    """Timeout default de run_bash para el backend de ESTE despacho.

    El override global DELEGATE_RUN_BASH_TIMEOUT (si está seteada) gana sobre los
    defaults por backend, para no romper despliegues que ya la usan.
    """
    env = os.getenv("DELEGATE_RUN_BASH_TIMEOUT")
    if env is not None:
        try:
            return int(env)
        except ValueError:
            pass
    return RUN_BASH_TIMEOUT if _is_local_backend(model) else CLOUD_RUN_BASH_TIMEOUT


def _resolve_bash_timeout(timeout, default) -> int:
    """`timeout` explícito (>0) clampeado a [1, RUN_BASH_MAX]; cualquier otra cosa
    (ausente, 0, negativo, basura del modelo) cae en el default del dispatch."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 1:
        timeout = default
    return max(1, min(int(timeout), RUN_BASH_MAX))
# Per-task ceiling inside delegate_batch. A hung provider (quota-saturated
# plan, dead endpoint) must return a clean per-task error instead of hanging
# the whole batch until the client gives up and cancels the MCP request
# (observed live: 811s hang -> remote-cancel -> STDIO desync -> -32000).
# El timeout de una tarea en batch DEBE cubrir el deadline del despacho individual mas
# el tiempo que la tarea pasa ESPERANDO SLOT en el semaforo del proveedor. Cuando ambos
# valian 1800s, el mismo trabajo se cancelaba en batch y seguia horas en individual, lo
# que hacia que los fallos parecieran aleatorios. Default = DISPATCH_TIMEOUT + margen de
# cola, para que batch nunca sea el que corta primero.
BATCH_QUEUE_GRACE = int(os.getenv("DELEGATE_BATCH_QUEUE_GRACE", "900"))
BATCH_TASK_TIMEOUT: int | None = int(
    os.getenv("DELEGATE_BATCH_TASK_TIMEOUT", str(DISPATCH_TIMEOUT + BATCH_QUEUE_GRACE))
)
# 0 (or negative) = no per-task limit. wait_for(timeout=0) would fail every task instantly.
if BATCH_TASK_TIMEOUT <= 0:
    BATCH_TASK_TIMEOUT = None
# Seconds between batch liveness pulses when no task finished (keeps clients from cancelling).
BATCH_HEARTBEAT_S = float(os.getenv("DELEGATE_BATCH_HEARTBEAT_S", "20")) or 20.0
_BASH_MAX_CONCURRENCY = int(os.getenv("DELEGATE_RUN_BASH_CONCURRENCY", "4"))
# Agent name must be a bare filename component (no path separators / traversal), since it
# is interpolated into agent-definition load paths.
_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

CONTEXT_SCOPE_HINT = (
    "Work in small groups of related files. Use read_file offset/limit for targeted ranges. "
    "Finish with enough turns left to verify your work."
)

@asynccontextmanager
async def _lifespan(_app):
    """Close the shared httpx client on server shutdown (was leaked before) and make sure
    no Codex job outlives the server."""
    if delegate_policy.worker_mcp_disabled():
        raise RuntimeError("delegate MCP is disabled in worker processes")
    try:
        _codex_install_shutdown_hooks()
        _codex_ensure_loaded()  # kill verified orphans from a dead predecessor right at start
    except Exception:  # noqa: BLE001 - never block server start
        logging.getLogger(__name__).exception("codex startup recovery failed")
    try:
        _claude_jobs.JOBS.recover()
        yield
    finally:
        _codex_kill_all()
        _dsh_jobs.JOBS.kill_all()
        _gemini_jobs.JOBS.kill_all()
        await _claude_jobs.JOBS.shutdown()
        global _http_client
        if _http_client is not None and not _http_client.is_closed:
            try:
                await _http_client.aclose()
            except Exception:
                pass


mcp = FastMCP("delegate-local", lifespan=_lifespan)

_TOOL_PROFILE = os.getenv("DELEGATE_TOOL_PROFILE", "full").strip().lower()


def _full_profile_tool(fn):
    if _TOOL_PROFILE != "async":
        mcp.tool()(fn)
    return fn


# ────────────────────────────────────────────────────────────────────────────────
# Helpers: cargar system prompts de agentes existentes
# ────────────────────────────────────────────────────────────────────────────────
_AGENT_DEFINITION_CAP = 64 * 1024


def _read_regular_under(root, parts, cap: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(root, flags | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        for part in parts[:-1]:
            fd = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        with os.fdopen(os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fd), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("single-link regular file required")
            data = file.read(cap + 1)
            if len(data) > cap:
                raise OSError("file exceeds byte limit")
            return data


def _parse_md_with_frontmatter(path: pathlib.Path, root: pathlib.Path | None = None) -> tuple[dict, str]:
    """Lee un .md con frontmatter YAML simple. Devuelve (frontmatter_dict, body_text)."""
    root = root or path.parent
    raw = _read_regular_under(root, path.relative_to(root).parts, _AGENT_DEFINITION_CAP).decode("utf-8")
    if not raw.startswith("---"):
        return ({}, raw)
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return ({}, raw)
    fm: dict[str, str] = {}
    for line in parts[1].strip().split("\n"):
        if ":" in line and not line.strip().startswith("#"):
            k, _, v = line.partition(":")
            fm[k.strip()] = v.strip()
    return (fm, parts[2].strip())


def _load_agent(name: str, workdir: str | None = None) -> tuple[dict, str, str] | None:
    """
    Carga la definición de un agente buscando en este orden:
      1° <workdir>/.claude/agents/<name>.md       (project AGENT)
      2° <workdir>/.claude/skills/<name>/SKILL.md (project SKILL — alternative location)
      3° AGENTS_DIR/<name>.md                     (global fallback ~/.claude/agents/)

    Devuelve (frontmatter_dict, body_text, source) o None.
      source ∈ {"project-agent", "project-skill", "global"}
    """
    # Reject anything that isn't a bare name — blocks path traversal via agent_name
    # (e.g. "../../etc/passwd") being interpolated into the load paths below.
    if not isinstance(name, str) or not _AGENT_NAME_RE.match(name):
        return None
    candidates: list[tuple[pathlib.Path, pathlib.Path, str]] = []
    if workdir:
        wd = pathlib.Path(workdir)
        candidates.append((wd / ".claude" / "agents" / f"{name}.md", wd, "project-agent"))
        candidates.append((wd / ".claude" / "skills" / name / "SKILL.md", wd, "project-skill"))
    candidates.append((AGENTS_DIR / f"{name}.md", AGENTS_DIR, "global"))

    for path, root, source in candidates:
        try:
            fm, body = _parse_md_with_frontmatter(path, root)
        except (OSError, UnicodeError):
            continue
        return fm, body, source
    return None


# ────────────────────────────────────────────────────────────────────────────────
# Tool definitions que se exponen AL AGENTE LOCAL (no a Claude Code)
# ────────────────────────────────────────────────────────────────────────────────
AGENT_TOOLS = [
    {
        "name": "read_file",
        "description": (
            "Lee un archivo con números de línea. Path relativo al workdir o absoluto. "
            "Para archivos grandes usa offset/limit para leer por rangos (paginar) en vez "
            "de re-leer; la respuesta indica cómo continuar."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Ruta del archivo"},
                "offset": {"type": "integer", "description": "Línea inicial (1-based). Default 1."},
                "limit": {"type": "integer", "description": "Cantidad de líneas a leer desde offset. Default: hasta el tope de tamaño."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Escribe o sobrescribe un archivo. Crea directorios padres si no existen.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Ruta del archivo"},
                "content": {"type": "string", "description": "Contenido completo"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "run_bash",
        "description": (
            "Ejecuta comando bash en el workdir. Devuelve exit_code, stdout, stderr. "
            "Timeout default 600s (cloud) / 120s (local). Para una suite lenta pasa "
            "`timeout` (1-1800) en vez de fragmentar el comando."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1800,
                    "description": (
                        "Timeout en segundos para ESTE comando (1-1800). "
                        "Default: 600 cloud / 120 local."
                    ),
                },
            },
            "required": ["command"],
        },
    },
]


_DIRECTORY_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_HTTP_HOME_STORES = (".ssh", ".gnupg", ".aws", ".config", ".claude", ".codex", ".gemini", ".docker",
                     ".kube", ".azure", ".password-store", "Library")


def _http_absolute(path: str) -> pathlib.Path:
    absolute = pathlib.Path("/" + os.path.abspath(path).lstrip("/"))
    # macOS supplies these root-owned aliases for the corresponding /private trees.
    if os.uname().sysname == "Darwin" and absolute.parts[1:2] in {("tmp",), ("var",), ("etc",)}:
        return pathlib.Path("/private", *absolute.parts[1:])
    return absolute


def _http_relative(root: pathlib.Path, path: str) -> pathlib.Path:
    if not isinstance(path, str) or not path:
        raise ValueError("path inválido")
    candidate = _http_absolute(os.path.join(root, path))
    if not candidate.is_relative_to(root):
        raise ValueError(f"path escapes workdir (blocked): {path}")
    return candidate.relative_to(root)


def _safe_resolve(workdir: str, path: str) -> str:
    """Check lexical confinement. Actual access must use descriptor-relative opens."""
    root = _http_absolute(workdir)
    return str(root / _http_relative(root, path))


def _http_path_in(path: pathlib.Path, root: pathlib.Path) -> bool:
    # Also cover filesystem aliases that differ only in case or Unicode normalization.
    return tuple(_http_path_key(part) for part in path.parts[:len(root.parts)]) == tuple(
        _http_path_key(part) for part in root.parts
    )


def _http_path_key(part: str) -> str:
    return unicodedata.normalize("NFD", part).casefold()


def _http_git_path(path: pathlib.Path) -> bool:
    return any(_http_path_key(part) == ".git" for part in path.parts)


# Secret file names the HTTP agent may not read or write (their content would return to the host model):
# .env and .env.*, private keys and certificates, SSH identities. Matched on the last path part, any case.
_HTTP_SECRET_NAME = re.compile(
    r"(?i)^(?:\.env(?:\..*)?|.*\.env|\.envrc|\.netrc|\.npmrc|\.pypirc|\.pgpass|\.git-credentials"
    r"|credentials(?:[._-].*)?\.json|.*\.(?:pem|key|p12|pfx|jks|keystore|tfvars)"
    r"|id_(?:rsa|ed25519|ecdsa|dsa|neola).*)$")
# The same names for the confined shell's Seatbelt profile (shared with the agy jail).
HTTP_SECRET_SB_REGEXES = _gemini_jobs.SECRET_SB_REGEXES


def _http_secret_name(relative: pathlib.Path) -> bool:
    return bool(relative.parts) and bool(_HTTP_SECRET_NAME.match(relative.name))


class _HTTPFilePolicy:
    """Shared checkout, credential, job-state and Git boundary for native tools and Seatbelt."""

    def __init__(self, workdir: str, *, extra_state=()):
        self.root = _http_absolute(workdir)
        real_root = _http_absolute(os.path.realpath(self.root))
        home = _http_absolute(os.path.realpath(pathlib.Path.home()))
        stores = set()
        for name in _HTTP_HOME_STORES:
            store = home / name
            stores.update((str(store), os.path.realpath(store)))
        state = delegate_state.state_directories((str(_codex_state_base()), *extra_state))
        self.protected = tuple(sorted(stores.union(state)))
        self.private = tuple(map(pathlib.Path, self.protected))
        if any(_http_path_in(home, root) or self.is_private(root) or _http_git_path(root)
               for root in (self.root, real_root)):
            raise ValueError("workdir forbidden")

    def is_private(self, path: pathlib.Path) -> bool:
        return any(_http_path_in(path, private) for private in self.private)

    def git_dirs(self, root_fd: int) -> tuple[str, ...]:
        """Validate Git metadata from the pinned checkout before allowing shell reads."""
        local_git = self.root / ".git"
        try:
            with ExitStack() as stack:
                try:
                    git_fd = _open_http_metadata(stack, root_fd, ".git")
                except FileNotFoundError:
                    return ()
                if stat.S_ISDIR(os.fstat(git_fd).st_mode):
                    _check_http_git_config(git_fd, require_config=True)
                    return (str(local_git),)

                prefix, marker, target = _read_http_metadata(git_fd).strip().partition(": ")
                admin = _http_absolute(os.path.join(self.root, target))
                common = admin.parent.parent
                if (prefix != "gitdir" or not marker or admin.parent.name != "worktrees"
                        or common.name != ".git" or self.is_private(common)):
                    raise ValueError("unverified linked worktree")
                common_fd = _open_http_absolute_directory(stack, common)
                admin_fd = _open_http_directories(stack, common_fd, ("worktrees", admin.name))
                for name, expected in (("commondir", common), ("gitdir", local_git)):
                    value = _read_http_metadata(_open_http_metadata(stack, admin_fd, name)).strip()
                    if not value or _http_absolute(os.path.join(admin, value)) != expected:
                        raise ValueError("unverified linked worktree")
                _check_http_git_config(common_fd, require_config=True)
                _check_http_git_config(admin_fd, require_config=False)
                return (str(local_git), str(common), str(admin))
        except (OSError, ValueError) as error:
            raise ValueError("shell_git_config") from error

    def target(self, path: str, *, write: bool) -> pathlib.Path:
        candidate = pathlib.Path(_safe_resolve(str(self.root), path))
        relative = candidate.relative_to(self.root)
        if self.is_private(candidate):
            raise ValueError("protected path")
        if _http_secret_name(relative):
            raise ValueError("protected secret file")
        if _http_git_path(relative) and (
            write or relative.parts[0] != ".git" or _http_git_path(pathlib.Path(*relative.parts[1:]))
            or "git-crypt" in map(_http_path_key, relative.parts[1:])
        ):
            raise ValueError("protected Git path")
        return relative

    def open_root(self, stack: ExitStack) -> int:
        return _open_http_absolute_directory(stack, self.root)


def _open_http_absolute_directory(stack: ExitStack, path: pathlib.Path) -> int:
    root = os.open(path.anchor, _DIRECTORY_OPEN_FLAGS)
    stack.callback(os.close, root)
    return _open_http_directories(stack, root, path.parts[1:])


def _open_http_directories(stack: ExitStack, parent: int, parts, *, create: bool = False) -> int:
    for part in parts:
        try:
            child = os.open(part, _DIRECTORY_OPEN_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(part, dir_fd=parent)
            except FileExistsError:
                pass
            child = os.open(part, _DIRECTORY_OPEN_FLAGS, dir_fd=parent)
        stack.callback(os.close, child)
        parent = child
    return parent


_HTTP_GIT_METADATA_BYTES = 1024 * 1024


def _open_http_metadata(stack: ExitStack, parent: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _read_http_metadata(fd: int) -> str:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Git metadata must be a single-link regular file")
    with os.fdopen(fd, "rb", closefd=False) as file:
        data = file.read(_HTTP_GIT_METADATA_BYTES + 1)
    if len(data) > _HTTP_GIT_METADATA_BYTES:
        raise ValueError("Git metadata too large")
    return data.decode("utf-8", errors="replace")


def _check_http_git_config(git_fd: int, *, require_config: bool) -> None:
    try:
        os.stat("git-crypt", dir_fd=git_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise ValueError("Git crypt metadata is protected")
    with ExitStack() as stack:
        for name in ("config", "config.worktree"):
            try:
                fd = _open_http_metadata(stack, git_fd, name)
            except FileNotFoundError:
                if name == "config" and require_config:
                    raise
            else:
                if _gemini_jobs._config_credential_problem(_read_http_metadata(fd)):
                    raise ValueError("Git config contains credentials")


def _kill_process_group(proc: "asyncio.subprocess.Process") -> None:
    """Kill the whole process group of a subprocess started with start_new_session=True,
    so children (shells, test runners) don't survive a timeout/cancellation."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # pgid == pid; a reused non-leader pid raises ESRCH
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass


# ── Entorno de los subprocesos ───────────────────────────────────────────────────
# ALLOWLIST, no denylist. `create_subprocess_*` sin `env=` hereda el entorno COMPLETO del
# servidor MCP: el shell del agente veía DELEGATE_LOCAL_KEY, LITELLM_MASTER_KEY y todo
# secreto exportado en la sesión. Un modelo externo con run_bash solo tenía que correr
# `env` para exfiltrarlas. Una denylist fallaría con la primera variable nueva; la
# allowlist falla hacia el lado seguro.
_ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "PWD", "LANG",
})
_ENV_ALLOWLIST_PREFIXES = ("LC_",)
# Escotilla para cuando una tarea legítima necesite una variable extra (nombres separados
# por coma). Es explícita a propósito: quien la abre sabe qué está dejando pasar.
_ENV_PASSTHROUGH = tuple(
    n.strip() for n in os.environ.get("DELEGATE_ENV_PASSTHROUGH", "").split(",") if n.strip()
)


def _child_env(extra: tuple[str, ...] = ()) -> dict[str, str]:
    """Entorno mínimo para un subproceso del agente: solo lo de la allowlist."""
    allowed = _ENV_ALLOWLIST | set(extra) | set(_ENV_PASSTHROUGH)
    return {
        k: v for k, v in os.environ.items()
        if k in allowed or k.startswith(_ENV_ALLOWLIST_PREFIXES)
    } | isolation_environment()


# ── Semáforo CROSS-PROCESS ───────────────────────────────────────────────────
# El asyncio.Semaphore por proveedor solo acota UN proceso, y cada sesión de Claude Code
# lanza su propia instancia de este server. Medido 2026-08-18: 4 instancias vivas a la vez,
# o sea el cap de 6 de `glm-` era en la práctica 24 contra el plan. Medido el mismo día
# contra z.ai, con prompts triviales Y con thinking + salida larga: 6 concurrentes pasan
# 6/6 limpio, 9 concurrentes devuelven 429. El cap por bucket está bien; lo que faltaba era
# que valiera entre procesos.
#
# flock y no un contador en disco: el kernel suelta el lock si el proceso muere, así que
# una sesión que se cae no deja slots fantasma bloqueando a las demás.
CROSS_PROCESS_SLOTS = os.getenv("DELEGATE_CROSS_PROCESS_SLOTS", "1").lower() not in (
    "0", "false", "no",
)
# ── Registro de despachos ───────────────────────────────────────────────────────
#
# Una linea por despacho. Nace el 2026-09-19 porque la auditoria de astra pregunto
# cada cuanto se dan tres cosas y NO SE PUDO RESPONDER: el delegate no guardaba nada.
# Sin esto, "arreglar el criterio de exito" es adivinar; con una semana de lineas se
# sabe si pasa a diario o una vez al mes.
#
# 🔒 Lo que se escribe es METADATO Y NADA MAS: ni la tarea, ni la respuesta, ni rutas
# del proyecto. Este fichero vive en el disco del que despacha y no debe poder
# reconstruir el trabajo — menos aun en los proyectos con PHI.
_LOG_PATH = dispatch_log.LOG_PATH
_LOG_MAX_BYTES = dispatch_log.LOG_MAX_BYTES
_LOG_FIELDS = (
    "success", "model", "response_model", "fallback_note", "terminal_text", "agent_name", "agent_source",
    "turns", "max_turns", "tool_calls", "malformed_calls", "deduped_calls",
    "evicted_tool_results", "nudges", "resumed_after_nudge", "elapsed_s",
    "tokens_in", "tokens_out", "cache_read_tokens", "cache_creation_tokens",
    "cache_hit_pct", "stop_reason", "hit_turn_limit", "incomplete",
    "bash_calls", "bash_failures", "last_bash_exit", "timeout_scope",
    "failed_over_from", "requested_model", "failover_note", "model_used", "failover_tried", "turn_failed",
)


_LOG_NAME_FIELDS = frozenset({"model", "response_model", "agent_name", "requested_model",
                              "model_used", "failed_over_from"})


def _log_dispatch(result: dict, requested: str, bucket: str, queued_s: float,
                  route: str = "http") -> None:
    """Record one finished HTTP dispatch or blocking Codex run. Best-effort: see dispatch_log."""
    try:
        rec: dict[str, Any] = {
            "route": route,
            "requested_model": dispatch_log.safe_name(requested),
            "bucket": bucket,
            "queued_s": round(queued_s, 1),
        }
        for k in _LOG_FIELDS:
            if k in result:
                rec[k] = dispatch_log.safe_name(result[k]) if k in _LOG_NAME_FIELDS else result[k]
        if result.get("success"):
            rec["status"] = "done"
            if result.get("terminal_text") is False:
                rec["hollow_success"] = True
                rec["failure_kind"] = "empty_final_message"
        else:
            # The KIND of a failure, never its text: it can quote the task back.
            kind = ("turn_limit" if result.get("hit_turn_limit") else
                    dispatch_log.classify(result.get("error"), result.get("failure_kind")))
            rec["failure_kind"] = kind
            rec["status"] = dispatch_log.status_for(kind)
    except Exception:  # noqa: BLE001 - telemetry never breaks a dispatch
        return
    dispatch_log.write(rec, _LOG_PATH, _LOG_MAX_BYTES)


_SLOT_DIR = pathlib.Path(enforce_isolation(
    os.getenv("DELEGATE_SLOT_DIR", os.path.expanduser("~/.cache/claude-delegate-local/slots"))
))
_SLOT_POLL = float(os.getenv("DELEGATE_SLOT_POLL", "0.5"))


class SlotWaitTimeout(Exception):
    """No hubo slot libre del proveedor dentro del tiempo de cola permitido."""


@asynccontextmanager
async def _cross_process_slot(bucket: str, limit: int, wait_max: float):
    """Toma uno de `limit` slots del proveedor, contando TODAS las instancias del server.

    No-op si se desactiva por env o si el directorio de slots no se puede crear: este
    candado acota el uso del plan, no protege datos — nunca debe ser el motivo por el que
    un despacho no corre.
    """
    if not CROSS_PROCESS_SLOTS or limit <= 0:
        yield
        return
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", bucket) or "_default"
    d = enforce_isolation(_SLOT_DIR / safe)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield
        return

    give_up = time.time() + wait_max
    fh = None
    while fh is None:
        for i in range(limit):
            fd = os.open(d / f"slot-{i}", os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_APPEND, 0o600)
            f = os.fdopen(fd, "a+")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fh = f
                break
            except OSError:
                f.close()
        if fh is not None:
            break
        if time.time() >= give_up:
            raise SlotWaitTimeout(
                f"sin slot libre de '{bucket}' ({limit} en total, compartidos entre todas "
                f"las sesiones) tras {wait_max:.0f}s en cola"
            )
        # Jitter: si N procesos esperan el mismo bucket, un poll fijo los hace reintentar
        # sincronizados y siempre gana el mismo.
        await asyncio.sleep(_SLOT_POLL * random.uniform(0.5, 1.5))
    try:
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


_bash_semaphore: asyncio.Semaphore | None = None
_shell_job: ContextVar[dict | None] = ContextVar("shell_job", default=None)


def _get_bash_semaphore() -> asyncio.Semaphore:
    global _bash_semaphore
    if _bash_semaphore is None:
        _bash_semaphore = asyncio.Semaphore(_BASH_MAX_CONCURRENCY)
    return _bash_semaphore


async def _drain_shell_output(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, int]:
    prefix = bytearray()
    total = 0
    while chunk := await stream.read(65536):
        total += len(chunk)
        prefix.extend(chunk[:limit - len(prefix)])
    return bytes(prefix), total


async def _run_bash(workdir: str, command: str, timeout=None,
                    default_timeout: int | None = None, *, read_only: bool = False) -> str:
    """Run a confined shell with private temp storage and bounded output."""
    if not RUN_BASH_ENABLED:
        return "ERROR: run_bash disabled (DELEGATE_RUN_BASH=0)"
    async with _get_bash_semaphore():
        try:
            parent = _codex_state_dir()
            job = _shell_job.get()
            if job is not None:
                if "temp" not in job:
                    job["temp"] = job["stack"].enter_context(
                        tempfile.TemporaryDirectory(prefix="http-shell-", dir=parent))
                return await _run_confined_shell(workdir, command, job["temp"], timeout, default_timeout, read_only)
            with tempfile.TemporaryDirectory(prefix="http-shell-", dir=parent) as temp:
                return await _run_confined_shell(workdir, command, temp, timeout, default_timeout, read_only)
        except (OSError, ValueError) as e:
            return f"ERROR: shell_confinement_failed ({redacted_exception(e)})"


async def _run_confined_shell(workdir, command, temp, timeout, default_timeout, read_only):
    try:
        policy = _HTTPFilePolicy(workdir, extra_state=(os.path.dirname(temp),))
    except ValueError:
        return "ERROR: shell_workdir_forbidden"
    with ExitStack() as stack:
        root_fd = policy.open_root(stack)
        try:
            git_dirs = policy.git_dirs(root_fd)
        except ValueError:
            return "ERROR: shell_git_config"
        profile = _gemini_jobs.build_profile(
            str(policy.root), tmp_dirs=(temp,), git_dirs=git_dirs, shell=True,
            read_only=read_only, protected_roots=policy.protected,
            secret_regexes=HTTP_SECRET_SB_REGEXES,
        )
        script = stack.enter_context(tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=temp))
        script.write(command)
        script.flush()
        proc = await _gemini_jobs.start_managed_process(
            _gemini_jobs.SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c",
            '_delegate_script=$1; shift; . "$_delegate_script"', "/bin/sh", script.name,
            cwd_fd=root_fd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=delegate_policy.child_env({**_child_env(), **_gemini_jobs.git_env(),
                                           "HOME": temp, "TMPDIR": temp}),
        )
        return await _collect_shell_result(proc, timeout, default_timeout)


async def _collect_shell_result(proc, timeout, default_timeout):
    eff_timeout = _resolve_bash_timeout(
        timeout, default_timeout if default_timeout else RUN_BASH_TIMEOUT
    )
    try:
        (out, out_size), (err, err_size) = await _gemini_jobs.collect_process_output(
            proc, _drain_shell_output(proc.stdout, 48004), _drain_shell_output(proc.stderr, 16004),
            timeout=eff_timeout,
        )
    except asyncio.TimeoutError:
        return (
            f"ERROR: command timeout ({eff_timeout}s). Re-ejecuta una version "
            f"acotada: anade head, -m 1, o restringe el path para que termine antes. "
            f"Si el comando NECESITA ese tiempo, re-emitelo con timeout (hasta "
            f"{RUN_BASH_MAX}s)."
        )
    if proc.returncode == 71 and err.startswith(b"sandbox-exec:"):
        return "ERROR: sandbox-exec failed"
    so = (out or b"").decode("utf-8", "replace")
    se = (err or b"").decode("utf-8", "replace")
    so_t, se_t = so[:12000], se[:4000]
    # Marcador de truncado: sin él, un resumen de fallos que cae después del corte
    # se ve "verde" para el modelo, que reporta éxito con tests rojos (fallo
    # histórico de esta tool: trabajo a medias reportado como éxito).
    so_note = (f"\n[... stdout truncado a 12000 ({out_size} bytes totales) — "
               f"re-ejecuta con grep/tail para ver el resto]") if len(so) > 12000 or out_size > len(out) else ""
    se_note = (f"\n[... stderr truncado a 4000 ({err_size} bytes totales) — "
               f"re-ejecuta para ver el resto]") if len(se) > 4000 or err_size > len(err) else ""
    return (
        f"exit_code: {proc.returncode}\n"
        f"--- stdout ---\n{so_t}{so_note}\n"
        f"--- stderr ---\n{se_t}{se_note}"
    )


def _read_file_page(file, args: dict) -> str:
    try:
        offset = max(1, int(args.get("offset") or 1))
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = max(0, int(args.get("limit") or 0))
    except (TypeError, ValueError):
        limit = 0
    out, chars, last, next_line = [], 0, offset - 1, None
    for index in range(1, offset + (limit or MAX_READ_CHARS) + 1):
        line = file.readline(MAX_READ_CHARS + 1)
        if not line:
            break
        if index < offset:
            while not line.endswith("\n") and len(line) == MAX_READ_CHARS + 1:
                line = file.readline(MAX_READ_CHARS + 1)
            continue
        if limit and index >= offset + limit:
            next_line = index
            break
        piece = f"{index}\t{line.rstrip(chr(10))}\n"
        if chars + len(piece) > MAX_READ_CHARS:
            next_line = index
            if not out:
                out.append(piece[:MAX_READ_CHARS] + "\n[línea truncada]\n")
                last, next_line = index, index + 1
            break
        out.append(piece)
        chars += len(piece)
        last = index
    header = f"[file {args['path']} | líneas {offset}-{last}]\n"
    continuation = f"[Continúa con read_file(path, offset={next_line})]" if next_line else ""
    return header + "".join(out) + continuation


def _read_http_file(workdir: str, args: dict) -> str:
    path = args["path"]
    policy = _HTTPFilePolicy(workdir)
    with ExitStack() as stack:
        root = policy.open_root(stack)
        relative = policy.target(path, write=False)
        if not relative.parts:
            return f"ERROR: {path!r} es un directorio, no un archivo."
        git_metadata = relative.parts[0] == ".git"
        if git_metadata:
            policy.git_dirs(root)
        try:
            parent = _open_http_directories(stack, root, relative.parts[:-1])
        except FileNotFoundError:
            return f"ERROR: no existe {path!r} y su directorio padre tampoco."
        try:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            # Use the same pinned parent as the failed open. Filter private state names.
            names = sorted(
                name for name in os.listdir(parent)
                if not policy.is_private(policy.root / relative.parent / name)
            )[:20]
            return f"ERROR: no existe {path!r}. En su directorio hay: {', '.join(names) or '(directorio vacio)'}."
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            return f"ERROR: {path!r} es un directorio, no un archivo."
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "ERROR: single-link regular file required"
        if info.st_size > MAX_READ_FILE_BYTES and not (args.get("offset") or args.get("limit")):
            return "ERROR: file too large for an unpaged read; use offset/limit"
        if git_metadata and _http_path_key(relative.name) in {"config", "config.worktree"}:
            # The delivered bytes must be the same ones checked for credentials.
            text = _read_http_metadata(fd)
            if _gemini_jobs._config_credential_problem(text):
                return "ERROR: protected Git config"
            return _read_file_page(io.StringIO(text), args)
        with os.fdopen(fd, encoding="utf-8", errors="replace", closefd=False) as file:
            return _read_file_page(file, args)


def _write_http_file(workdir: str, path: str, content: str) -> str:
    policy = _HTTPFilePolicy(workdir)
    with ExitStack() as stack:
        root = policy.open_root(stack)
        relative = policy.target(path, write=True)
        if not relative.parts:
            return f"ERROR: {path!r} es un directorio, no un archivo."
        parent = _open_http_directories(stack, root, relative.parts[:-1], create=True)
        # Truncate only after verifying the actual opened inode.
        fd = os.open(relative.name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o666, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "ERROR: single-link regular file required"
        with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as file:
            file.truncate(0)
            file.write(content)
    return f"OK: wrote {len(content)} bytes to {path}"


async def _execute_tool(workdir: str, name: str, args: dict[str, Any],
                        default_timeout: int | None = None, *, read_only: bool = False) -> str:
    """Ejecuta una tool del agente local. Devuelve string (limitado en tamaño)."""
    try:
        if name == "read_file":
            return await asyncio.to_thread(_read_http_file, workdir, args)
        if name == "write_file":
            if read_only:
                return "ERROR: read_only"
            content = args.get("content")
            if not isinstance(content, str):
                return "ERROR: content must be a string"
            if len(content.encode("utf-8", "ignore")) > MAX_WRITE_BYTES:
                return f"ERROR: content too large (> {MAX_WRITE_BYTES} bytes)"
            return await asyncio.to_thread(_write_http_file, workdir, args["path"], content)
        if name == "run_bash":
            cmd = args.get("command")
            if not isinstance(cmd, str):
                return "ERROR: command must be a string"
            return await _run_bash(
                workdir, cmd,
                timeout=args.get("timeout"), default_timeout=default_timeout,
                **({"read_only": True} if read_only else {}),
            )
        return f"ERROR: unknown tool {name}"
    except Exception as e:
        return f"ERROR: {redacted_exception(e)}"


# ────────────────────────────────────────────────────────────────────────────────
# Cliente HTTP al backend (LiteLLM proxy) — dual format
# ────────────────────────────────────────────────────────────────────────────────
# Modelos que requieren formato OpenAI (NO Anthropic-compatible vía /v1/messages
# de LiteLLM). DeepSeek y similares deben ir directo a /v1/chat/completions.
_OPENAI_FORMAT_PREFIXES: tuple[str, ...] = (
    "deepseek-",
    "openai-",
    "gpt-",
    "qwen-",  # qwen externos vía API (qwen local-* va por messages, ya funciona)
    "minimax-",   # MiniMax M3 — OpenAI-compatible; ruta nativa /v1/chat/completions
    "moonshot-",  # Kimi
    "kimi-",
    "grok-",      # xAI Grok — OpenAI-compatible (api.x.ai/v1); ruta nativa /v1/chat/completions
    "mimo-",      # Xiaomi MiMo Token Plan — OpenAI-compatible; the alias sets thinking via extra_body
    # NOTA: "glm-" fue removido de esta lista (2026-07-06) — Z.ai's GLM Coding Plan
    # está configurado en litellm_params contra el endpoint ANTHROPIC-NATIVO de Z.ai
    # (api_base: https://api.z.ai/api/anthropic, model: anthropic/glm-5.2), no un
    # endpoint OpenAI-compatible. Forzar glm-* por /v1/chat/completions hace que
    # LiteLLM traduzca OpenAI->Anthropic con drop_params:true, que descarta
    # silenciosamente el `thinking` configurado en el alias — glm-coding-plan-think
    # y -max dejaban de razonar de verdad sin dar error (verificado: 211 vs 196
    # completion_tokens entre think/plain, sin diferencia real). Sin el prefijo,
    # glm-* cae en la rama /v1/messages (Anthropic-nativo) donde el thinking del
    # alias SÍ se aplica (verificado: bloque `thinking` real, miles de chars).
)


def _is_openai_format(model: str) -> bool:
    """True si el modelo requiere /v1/chat/completions (formato OpenAI). Case-insensitive
    para que 'Grok-4.5' se enrute igual que 'grok-4.5'."""
    m = model.lower() if isinstance(model, str) else ""
    return any(m.startswith(p) for p in _OPENAI_FORMAT_PREFIXES)


def _anthropic_to_openai_request(
    messages: list[dict], system: str, tools: list[dict] | None, model: str, max_tokens: int
) -> dict:
    """Convierte payload Anthropic (messages + content blocks) → OpenAI chat format."""
    openai_messages: list[dict] = [{"role": "system", "content": system}]
    for msg in messages:
        role = msg["role"]
        content = msg["content"]
        if role == "user" and isinstance(content, str):
            openai_messages.append({"role": "user", "content": content})
        elif role == "user" and isinstance(content, list):
            # Tool results
            for block in content:
                if block.get("type") == "tool_result":
                    openai_messages.append({
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id", ""),
                        "content": str(block.get("content", "")),
                    })
        elif role == "assistant" and isinstance(content, list):
            text_parts: list[str] = []
            tool_calls: list[dict] = []
            reasoning_parts: list[str] = []
            for block in content:
                btype = block.get("type")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "thinking":
                    reasoning_parts.append(block.get("thinking", ""))
                elif btype == "tool_use":
                    tool_calls.append({
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            "arguments": json.dumps(block.get("input", {})),
                        },
                    })
            asst: dict[str, Any] = {"role": "assistant"}
            text_joined = "\n".join(t for t in text_parts if t)
            asst["content"] = text_joined or None
            reasoning_joined = "\n".join(r for r in reasoning_parts if r)
            # Hallazgo 15 / F1a: a DeepSeek hay que devolverle su reasoning_content en los
            # turnos con tools, si no se desincroniza; al resto solo le cobra entrada (los
            # thinking son 5-30K tokens por turno). `_should_resend_reasoning` aplica la
            # política DELEGATE_RESEND_REASONING (auto = solo deepseek-*, 1 = todos, 0 = nadie).
            # T09 (revisión de Security): se decide con el modelo que RESPONDIÓ ese turno
            # (`_answered_model`), no con el pedido. Un fallback de deepseek a glm ya no
            # recibe el reasoning de deepseek.
            if reasoning_joined and _should_resend_reasoning(
                _reasoning_target_for_turn(msg, model)
            ):
                asst["reasoning_content"] = reasoning_joined
            if tool_calls:
                asst["tool_calls"] = tool_calls
            openai_messages.append(asst)

    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": openai_messages,
    }
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
            for t in tools
        ]
    return payload


def _openai_to_anthropic_response(openai_resp: dict) -> dict:
    """Convierte respuesta OpenAI chat → estructura Anthropic-like (content blocks + stop_reason + usage).

    Preserva reasoning_content (DeepSeek/o1 thinking mode) como block tipo 'thinking'
    para que el loop principal lo reincluya en el siguiente request.
    """
    choice = openai_resp.get("choices", [{}])[0]
    msg = choice.get("message", {})
    content: list[dict] = []
    reasoning = msg.get("reasoning_content")
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    text = msg.get("content")
    if text:
        content.append({"type": "text", "text": text})
    for tc in msg.get("tool_calls") or []:
        truncated = False
        try:
            args = json.loads(tc.get("function", {}).get("arguments", "{}"))
        except (json.JSONDecodeError, TypeError):
            # F4: antes se ejecutaba con args={} en silencio, y el agente veia un error
            # incomprensible sobre parametros faltantes. Marcarlo permite decirle la verdad:
            # su llamada llego cortada y tiene que re-emitirla.
            args = {}
            truncated = True
        block = {
            "type": "tool_use",
            "id": tc.get("id", ""),
            "name": tc.get("function", {}).get("name", ""),
            "input": args,
        }
        if truncated:
            block["_input_truncated"] = True
        content.append(block)

    stop_map = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens",
                "content_filter": "content_filter"}
    finish = choice.get("finish_reason", "")
    usage = openai_resp.get("usage", {})
    prompt_toks = usage.get("prompt_tokens", 0)
    cached_toks = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    out = {
        "content": content,
        "stop_reason": stop_map.get(finish, "unknown") if isinstance(finish, str) else "unknown",
        "usage": {
            # input_tokens = entrada FRESCA (sin cache), para que sea consistente con el
            # formato Anthropic donde cache_read viene aparte. OpenAI mete los cacheados
            # dentro de prompt_tokens, así que los restamos y los exponemos como cache_read.
            "input_tokens": max(prompt_toks - cached_toks, 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "cache_read_input_tokens": cached_toks,
        },
    }
    # Hallazgo 4: el `model` que dijo el provider. Sin esto el loop devuelve siempre un
    # response_model vacío (streaming es el default) y un fallback pasa desapercibido.
    if openai_resp.get("model"):
        out["model"] = openai_resp["model"]
    return out


# Streaming al backend (default ON). Con stream:true el read-timeout de httpx aplica
# ENTRE chunks, no al request completo — un thinking largo que emite deltas continuos
# ya no puede morir por silencio total de N minutos, y el TTFT deja de depender de que
# el provider bufferee la respuesta entera. DELEGATE_STREAMING=0 revierte al modo
# request/response clásico sin tocar código.
DELEGATE_STREAMING = os.environ.get("DELEGATE_STREAMING", "1").lower() not in ("0", "false", "no")

# Timeout del cliente compartido: read= gap máximo entre chunks en streaming (y techo
# total en no-streaming). 600s tolera la cola serial de oMLX (max-concurrent=1: el
# primer byte espera a que termine el job anterior).
_HTTP_TIMEOUT = httpx.Timeout(connect=30.0, read=600.0, write=60.0, pool=30.0)
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    """Cliente httpx compartido (keep-alive/pooling) — antes se creaba y cerraba uno
    por turno, pagando handshake TCP+TLS en cada llamada del loop agéntico."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _http_client


async def _iter_sse_data(response: httpx.Response):
    """Itera los payloads `data:` de un stream SSE, ya parseados como JSON.
    Ignora comentarios/event:/id:; corta en [DONE] (OpenAI)."""
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if not data_lines:
                continue
            data = "\n".join(data_lines)
            data_lines = []
            if data.strip() == "[DONE]":
                return
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                continue
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        data = "\n".join(data_lines)
        if data.strip() != "[DONE]":
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                pass


async def _consume_anthropic_stream(response: httpx.Response) -> dict:
    """Acumula un stream SSE Anthropic (/v1/messages) en la misma estructura que
    devuelve el endpoint sin stream: {content, stop_reason, usage}."""
    content: list[dict] = []
    partial_json: dict[int, list[str]] = {}
    usage: dict[str, int] = {}
    stop_reason = "unknown"
    model: str | None = None

    def _block(idx: int) -> dict:
        while len(content) <= idx:
            content.append({})
        return content[idx]

    async for ev in _iter_sse_data(response):
        etype = ev.get("type")
        if etype == "message_start":
            msg0 = ev.get("message") or {}
            # Hallazgo 4: el `model` real llega en el primer evento del stream; antes se
            # tiraba aquí y response_model volvía siempre vacío con streaming activado.
            if isinstance(msg0.get("model"), str) and msg0["model"]:
                model = msg0["model"]
            for k, v in (msg0.get("usage") or {}).items():
                if isinstance(v, int):
                    usage[k] = v
        elif etype == "content_block_start":
            idx = ev.get("index", len(content))
            block = dict(ev.get("content_block") or {})
            if block.get("type") == "tool_use" and not isinstance(block.get("input"), dict):
                block["input"] = {}
            _block(idx)
            content[idx] = block
        elif etype == "content_block_delta":
            idx = ev.get("index", 0)
            delta = ev.get("delta") or {}
            dtype = delta.get("type")
            block = _block(idx)
            if dtype == "text_delta":
                block.setdefault("type", "text")
                block["text"] = block.get("text", "") + (delta.get("text") or "")
            elif dtype == "thinking_delta":
                block.setdefault("type", "thinking")
                block["thinking"] = block.get("thinking", "") + (delta.get("thinking") or "")
            elif dtype == "input_json_delta":
                partial_json.setdefault(idx, []).append(delta.get("partial_json") or "")
            elif dtype == "signature_delta":
                block["signature"] = block.get("signature", "") + (delta.get("signature") or "")
        elif etype == "message_delta":
            if (ev.get("delta") or {}).get("stop_reason"):
                stop_reason = ev["delta"]["stop_reason"]
            for k, v in (ev.get("usage") or {}).items():
                if isinstance(v, int):
                    usage[k] = v
        elif etype == "error":
            err = ev.get("error") or {}
            raise BackendStreamError(
                "backend_stream_error",
                retryable=_stream_error_retryable(err.get("type")),
            )

    for idx, parts in partial_json.items():
        if idx >= len(content):
            continue
        raw = "".join(parts)
        try:
            content[idx]["input"] = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            content[idx]["input"] = {}
    out = {
        "content": [b for b in content if b.get("type")],
        "stop_reason": stop_reason,
        "usage": usage,
    }
    if model:
        out["model"] = model
    return out


async def _consume_openai_stream(response: httpx.Response) -> dict:
    """Acumula un stream SSE OpenAI (/v1/chat/completions) en la forma de la respuesta
    sin stream, para reusar _openai_to_anthropic_response tal cual."""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = None
    usage: dict = {}
    model: str | None = None

    async for ev in _iter_sse_data(response):
        if ev.get("error"):
            err = ev["error"] if isinstance(ev["error"], dict) else {"message": str(ev["error"])}
            raise BackendStreamError(
                "backend_stream_error",
                retryable=_stream_error_retryable(err.get("type")),
            )
        if isinstance(ev.get("usage"), dict):
            usage = ev["usage"]
        # Hallazgo 4: cada chunk OpenAI trae `model` (en el primer chunk es el que
        # importa; después de un continue por chunk sin choices ya no se leería).
        if isinstance(ev.get("model"), str) and ev["model"]:
            model = ev["model"]
        choices = ev.get("choices") or []
        if not choices:
            continue
        choice = choices[0]
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or {}
        if delta.get("content"):
            text_parts.append(delta["content"])
        if delta.get("reasoning_content"):
            reasoning_parts.append(delta["reasoning_content"])
        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            slot = tool_calls.setdefault(
                idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            )
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]

    message: dict = {"role": "assistant", "content": "".join(text_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    # finish_reason=None (stream cortado sin evento final) se queda None → el mapper
    # lo reporta como "unknown" en vez de fingir un end_turn limpio sobre texto truncado.
    out = {
        "choices": [{"message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }
    if model:
        out["model"] = model
    return out


async def _raise_for_status_streamed(response: httpx.Response) -> None:
    """Check HTTP status without buffering or exposing the provider's error body."""
    if response.status_code >= 400:
        response.raise_for_status()


def _evict_old_tool_results(
    messages: list[dict], keep: int,
    seen_calls: dict[tuple[str, str], int] | None = None,
    call_key_by_id: dict[str, tuple[str, str]] | None = None,
) -> int:
    """Reemplaza el contenido de los tool_result viejos por una linea-resumen.

    F1b: sin esto el historial solo crece — un read_file puede meter ~50.000 chars
    (~13K tokens) y volver a viajar en CADA turno posterior. Medido en el propio harness:
    241 requests con 10.5M tokens de entrada contra 247K de salida (ratio 42:1).

    Conserva integros los ``keep`` mensajes de tool mas recientes, que son los que el
    modelo esta usando para decidir el turno actual. Los anteriores dejan una marca de que
    existieron, para que el modelo sepa que ya leyo ese archivo y no lo pida otra vez.

    Muta ``messages`` in place y devuelve cuantos bloques desalojo.
    """
    if keep <= 0:
        return 0
    # indices de los mensajes que llevan tool_result, de mas viejo a mas nuevo
    idxs = [
        i for i, m in enumerate(messages)
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
    ]
    evicted = 0
    remaining = 32 * 1024
    for position, i in enumerate(reversed(idxs)):
        for block in reversed(messages[i]["content"]):
            if not (isinstance(block, dict) and block.get("type") == "tool_result"):
                continue
            body = block.get("content")
            if not isinstance(body, str) or body.startswith("[desalojado"):
                continue
            size = len(body.encode("utf-8", "replace"))
            if position < keep and size <= remaining:
                remaining -= size
                continue
            block["content"] = (
                f"[desalojado para ahorrar contexto: {len(body)} chars de un turno anterior. "
                f"Si necesitas ese contenido otra vez, vuelve a pedirlo]"
            )
            evicted += 1
            # Auditoría 2026-09-24 §2 (fix P0-1): si este resultado es la única copia
            # que justificaba el dedup F3, su entrada de `seen_calls` DEBE morir con él.
            # Si no, el marker invita a re-pedir la llamada y el dedup responde "ya la
            # tenés" — falso, la evicción la borró — y el agente queda atrapado hasta
            # quemar todos los turnos (solo escapa cambiando offset/limit, que casi
            # nunca hace).
            if seen_calls is not None and call_key_by_id is not None:
                evicted_key = call_key_by_id.pop(block.get("tool_use_id"), None)
                if evicted_key is not None:
                    seen_calls.pop(evicted_key, None)
    for message in messages[:-2]:
        if message.get("role") != "assistant" or not isinstance(message.get("content"), list):
            continue
        for block in message["content"]:
            if block.get("type") == "tool_use" and block.get("name") == "write_file":
                arguments = block.get("input")
                if isinstance(arguments, dict) and isinstance(arguments.get("content"), str):
                    block["input"] = {**arguments, "content": "[contenido omitido del historial]"}
    return evicted

def _supports_prompt_caching(model: str) -> bool:
    """True for Anthropic-format backends known to honour ``cache_control``.

    Deliberately an allowlist, not a blanket. The Anthropic branch of ``_call_backend``
    also serves ``local-*`` aliases, which LiteLLM translates onward to an OpenAI-format
    server (oMLX) — that path has its own prefix cache and would either drop the marker
    or reject the request. Adding a provider here without checking it is how you turn a
    working backend into a 400.
    """
    if not isinstance(model, str):
        return False
    m = model.lower()
    return m.startswith(("glm-", "bedrock-", "claude-", "anthropic/"))


def _apply_cache_control(payload: dict, model: str) -> None:
    """Mark cacheable prefixes so an agentic loop stops paying for its whole history.

    Anthropic-format prompt caching is NOT automatic — it only happens where an explicit
    ``cache_control`` breakpoint is set. Verified 2026-08-08: neither this server nor the
    LiteLLM config set one anywhere, so every turn of every GLM dispatch reprocessed the
    full, growing conversation from scratch. On a long agentic run that is most of the
    wall-clock time, and it scales quadratically with turn count.

    Three breakpoints, well under Anthropic's limit of four:
      1. ``system`` — the agent definition, identical on every turn.
      2. the last tool definition — tools are identical on every turn, and marking the
         last one covers the whole block.
      3. the final message — moves forward each turn, so the conversation prefix is
         re-cached incrementally instead of recomputed.

    Mutates ``payload`` in place. No-op for backends not on the allowlist.
    """
    if not DELEGATE_PROMPT_CACHING or not _supports_prompt_caching(model):
        return

    # NO mutar los objetos compartidos con el loop agéntico ni AGENT_TOOLS: copiar la
    # LISTA y reemplazar solo su último elemento. Sin esto, cada turno dejaba un
    # cache_control huérfano en la historia compartida (verificado: 1 marca por turno,
    # acumulándose) hasta superar el límite de 4 breakpoints de la API Anthropic —
    # 400 invalid_request_error a mitad de dispatch en glm-*. AGENT_TOOLS (global,
    # compartido por todos los dispatches) quedaba marcado igualmente.
    if isinstance(payload.get("tools"), list) and payload["tools"]:
        payload["tools"] = list(payload["tools"])
    if isinstance(payload.get("messages"), list) and payload["messages"]:
        payload["messages"] = list(payload["messages"])

    mark = {"type": "ephemeral"}

    sys_val = payload.get("system")
    if isinstance(sys_val, str) and sys_val.strip():
        payload["system"] = [{"type": "text", "text": sys_val, "cache_control": mark}]

    tools = payload.get("tools")
    if isinstance(tools, list) and tools and isinstance(tools[-1], dict):
        tools[-1] = {**tools[-1], "cache_control": mark}

    msgs = payload.get("messages")
    if isinstance(msgs, list) and msgs and isinstance(msgs[-1], dict):
        last = dict(msgs[-1])
        content = last.get("content")
        if isinstance(content, str) and content.strip():
            last["content"] = [{"type": "text", "text": content, "cache_control": mark}]
            msgs[-1] = last
        elif isinstance(content, list) and content and isinstance(content[-1], dict):
            blocks = list(content)
            blocks[-1] = {**blocks[-1], "cache_control": mark}
            last["content"] = blocks
            msgs[-1] = last


def _public_provider_message(message: dict) -> dict:
    public = {key: value for key, value in message.items() if not key.startswith("_")}
    # Strip protocol metadata while preserving user data such as tool input keys.
    if isinstance(public.get("content"), list):
        public["content"] = [
            _public_provider_message(block) if isinstance(block, dict) else block
            for block in public["content"]
        ]
    return public


async def _call_backend(
    messages: list[dict],
    system: str,
    model: str,
    tools: list[dict] | None = None,
    max_tokens: int = 65536,
    url: str | None = None,
    key: str | None = None,
) -> dict:
    """
    Llama al backend. Detecta formato según modelo:
      - openai-format (deepseek-*, gpt-*, etc.) → /v1/chat/completions
      - resto (bedrock-*, local-qwen-*, etc.) → /v1/messages (Anthropic)
    Devuelve estructura Anthropic-like en ambos casos para que el loop sea uniforme.
    Con DELEGATE_STREAMING (default) consume el backend por SSE y acumula localmente.
    DELEGATE_GATEWAY (T09) elige el gateway: `litellm` (default, LITELLM_URL/KEY) o
    `bifrost` (DELEGATE_BIFROST_URL + virtual key del carril, ver `_gateway_for`).

    `url`/`key` se pasan EXPLÍCITAMENTE por dispatch (default = globals LITELLM_URL/KEY).
    Antes se mutaban globals para rutear a otro provider — una carrera bajo concurrencia
    (delegate_batch, delegate_to_provider) podía cruzar la key de un request con la URL de
    otro. Ahora son parámetros locales, nunca estado compartido.
    """
    # T09 · aquí DELEGATE_GATEWAY decide URL y virtual key del carril; el resto del
    # despacho (formato, streaming, caché, log) no se entera. Ver `_gateway_for`.
    endpoint, eff_key = _gateway_for(model, url=url, key=key)
    if isinstance(endpoint, str) and not endpoint.startswith("http"):
        # Un base URL sin esquema no sirve. En bifrost es error de config: caer en
        # silencio al otro gateway sería exactamente lo que el conmutador evita.
        if GATEWAY == GATEWAY_BIFROST and not url:
            raise ValueError(f"DELEGATE_BIFROST_URL sin esquema http(s): {BIFROST_URL!r}")
        endpoint = LITELLM_URL
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if eff_key:
        headers["x-api-key"] = eff_key
        headers["Authorization"] = f"Bearer {eff_key}"
    if _is_litellm_endpoint(endpoint):
        # Los reintentos se hacen AQUI, no en el proxy. Este loop distingue lo transitorio
        # (429/5xx, corte de red) de lo determinista (payload/auth), y conoce el estado del
        # dispatch; LiteLLM reintenta a ciegas. Con num_retries: 3 a ambos lados, un solo
        # blip se multiplicaba: 4 intentos nuestros x 4 del proxy = hasta 16 llamadas al
        # provider, que es justo lo que agrava un 429 y dispara fallas en cascada.
        # El header outranks num_retries del body, del deployment y de litellm_settings.
        # Verificado en LiteLLM 1.83.9 (litellm_pre_call_utils.py, _get_num_retries_from_request).
        headers["x-litellm-num-retries"] = "0"
    client = _get_http_client()

    bifrost_openai = (
        GATEWAY == GATEWAY_BIFROST and BIFROST_API == "openai" and not url
    )
    if bifrost_openai or _is_openai_format(model):
        # OpenAI format → /v1/chat/completions
        if bifrost_openai:
            # _gateway_for conserva su selección de carril y VK. Quitamos las
            # rutas de compatibilidad, incluidas las que añadió al base del carril.
            parsed = urllib.parse.urlsplit(endpoint)
            path = parsed.path.rstrip("/")
            while True:
                for suffix in ("/v1/messages", "/v1", "/litellm"):
                    if path.endswith(suffix):
                        path = path[:-len(suffix)].rstrip("/")
                        break
                else:
                    break
            base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        else:
            base = _derive_base(endpoint)
        oai_url = f"{base}/v1/chat/completions"
        payload = _anthropic_to_openai_request(messages, system, tools, model, max_tokens)
        if DELEGATE_STREAMING:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            async with client.stream("POST", oai_url, json=payload, headers=headers) as r:
                await _raise_for_status_streamed(r)
                # Las cabeceras de enrutado solo existen ANTES de consumir el body
                # (design §4.2, punto 4): quién resolvió de verdad el gateway.
                served = _served_from_headers(r.headers)
                openai_resp = await _consume_openai_stream(r)
            out = _openai_to_anthropic_response(openai_resp)
            if served:
                out["_served"] = served
            return out
        r = await client.post(oai_url, json=payload, headers=headers)
        r.raise_for_status()
        out = _openai_to_anthropic_response(r.json())
        served = _served_from_headers(r.headers)
        if served:
            out["_served"] = served
        return out
    else:
        # Anthropic format → /v1/messages
        headers["anthropic-version"] = "2023-06-01"
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [_public_provider_message(message) for message in messages],
        }
        if tools:
            payload["tools"] = tools
        _apply_cache_control(payload, model)
        if DELEGATE_STREAMING:
            payload["stream"] = True
            async with client.stream("POST", endpoint, json=payload, headers=headers) as r:
                await _raise_for_status_streamed(r)
                served = _served_from_headers(r.headers)
                out = await _consume_anthropic_stream(r)
            if served:
                out["_served"] = served
            return out
        r = await client.post(endpoint, json=payload, headers=headers)
        r.raise_for_status()
        resp = r.json()
        served = _served_from_headers(r.headers)
        if served and isinstance(resp, dict):
            resp["_served"] = served
        return resp


# ────────────────────────────────────────────────────────────────────────────────
# Internal implementation — shared by delegate_to_local_agent and delegate_batch
# ────────────────────────────────────────────────────────────────────────────────
def _dispatch_model(agent_name: str, model: str | None) -> str:
    if model is not None:
        return model
    if isinstance(agent_name, str) and agent_name.lower() in CODING_AGENTS:
        return CODING_MODEL
    return DEFAULT_MODEL


async def _delegate_one_impl(
    agent_name: str,
    task: str,
    workdir: str = ".",
    max_turns: int = 0,
    model: str | None = None,
    max_tokens: int | None = None,
    ctx: Context | None = None,
    url: str | None = None,
    key: str | None = None,
    mode_tag: str | None = None,
) -> dict:
    """
    Internal implementation of a single agent dispatch loop. Not exposed as an MCP tool —
    used by delegate_to_local_agent, delegate_batch, and delegate_to_provider.

    Same arguments and return shape as delegate_to_local_agent. `ctx` is optional and only
    used when present (skipped in batch mode where nested progress reporting gets messy).
    `url`/`key`/`mode_tag` override the default backend per dispatch WITHOUT mutating any
    global (see delegate_to_provider); default None => the module globals.
    """
    eff_mode = mode_tag if mode_tag is not None else MODE_TAG
    model = _dispatch_model(agent_name, model)

    # max_turns=0 (sentinel) => resolver por modelo: local 25 (benchmark 2026-07-03: 15
    # rompe tareas iterativas; conservalo), cloud 60 (auditoría 2026-09-24 §1).
    if not max_turns or max_turns <= 0:
        max_turns = LOCAL_MAX_TURNS if _is_local_backend(model) else CLOUD_MAX_TURNS
    max_turns = max(1, min(max_turns, HARD_MAX_TURNS))

    # max_tokens=None (sentinel) => resolver por alias: "-max" tiers get more headroom
    # so deep reasoning doesn't eat the whole budget with nothing left to answer with.
    max_tokens = _resolve_max_tokens(model, max_tokens)
    if GATEWAY == GATEWAY_BIFROST and url is None and _is_local_backend(model):
        max_tokens = min(max_tokens, BIFROST_LOCAL_MAX_TOKENS)

    workdir_abs = os.path.abspath(workdir)
    if not os.path.isdir(workdir_abs):
        return {"success": False, "error": f"workdir no existe: {workdir_abs}"}
    try:
        _HTTPFilePolicy(workdir_abs)
    except ValueError as error:
        return {"success": False, "failure_kind": "workdir_forbidden", "error": str(error)}

    agent = _load_agent(agent_name, workdir_abs)
    if agent is None:
        return {
            "success": False,
            "error": (
                f"agente '{agent_name}' no encontrado en:\n"
                f"  1° {workdir_abs}/.claude/agents/{agent_name}.md\n"
                f"  2° {workdir_abs}/.claude/skills/{agent_name}/SKILL.md\n"
                f"  3° {AGENTS_DIR}/{agent_name}.md"
            ),
            "available_hint": "usa list_local_agents() para ver disponibles globalmente",
        }
    frontmatter, body, agent_source = agent
    read_only = _es_agente_de_solo_lectura(agent_name)
    tools = [tool for tool in AGENT_TOOLS if not read_only or tool["name"] != "write_file"]

    delivery = "Return a concise review with evidence." if read_only else "Save large artifacts to files."
    full_system = (
        f"{eff_mode}\n"
        f"Agent: {agent_name}. Workdir: {workdir_abs}.\n"
        f"Today's date: {time.strftime('%Y-%m-%d')}.\n"
        f"Tools: {', '.join(tool['name'] for tool in tools)}. Turn budget: {max_turns}.\n"
        f"Use tools directly and keep intermediate messages short. {delivery} "
        f"Finish with a concise text response.\n{CONTEXT_SCOPE_HINT}\n"
        f"--- AGENT DEFINITION ---\n{body}"
    )

    messages: list[dict] = [{"role": "user", "content": task}]
    turn = 0
    tool_calls = 0
    malformed = 0
    total_in = 0
    total_out = 0
    total_cache_read = 0
    total_cache_creation = 0
    final_text = ""
    # Un anuncio anterior puede servir de diagnóstico, pero no acredita la entrega.
    terminal_text = ""
    turn_error = None
    response_model: str | None = None
    # Cabeceras x-bifrost-* de la última respuesta (design §4.2, punto 4): qué proveedor
    # resolvió el gateway. Vacío con LiteLLM — ahí esas cabeceras no existen.
    routing_info: dict[str, str] = {}
    stop_reason = "unknown"
    nudges = 0
    resumed_after_nudge = False
    # El nudge pide un VEREDICTO ("¿de verdad terminaste?"), no un entregable. Su
    # respuesta se guarda aparte para que no pise el trabajo — ver el bloque de
    # `awaiting_nudge_reply` mas abajo.
    awaiting_nudge_reply = False
    nudge_reply: str | None = None
    # F3: re-lecturas y re-greps identicos pagan I/O otra vez Y re-arrastran su resultado
    # (hasta ~13K tokens) por el resto del despacho. Clave -> turno en que se vio.
    seen_calls: dict[tuple[str, str], int] = {}
    # tool_use_id -> clave de dedup: lo que le permite a la evicción (F1b) limpiar la
    # entrada CORRECTA de seen_calls cuando desaloja SU tool_result (§2, fix P0-1).
    call_key_by_id: dict[str, tuple[str, str]] = {}
    deduped_calls = 0
    # Verdad de campo sobre los comandos: el runtime los EJECUTA, asi que conoce su codigo
    # de salida real. Hasta ahora esa informacion solo se le enseñaba al modelo y se perdia.
    # Es la unica defensa posible contra el fallo ya medido en julio con Ornith y repetido
    # el 2026-08-20 con qwen: el agente se auto-reporta exito con comandos que fallaron, o
    # dice que no pudo correr algo que si corrio limpio. Reportarlo NO interpreta el texto
    # del modelo: son hechos del subproceso.
    bash_calls = 0
    bash_failures = 0
    last_bash_exit: int | None = None
    t0 = time.time()
    deadline = t0 + DISPATCH_TIMEOUT

    evicted_blocks = 0
    # Auditoría 2026-09-24 §3: timeout default de run_bash según el backend de ESTE
    # despacho (cloud 600 / local 120); cada llamada puede pedir más vía `timeout`.
    bash_default_timeout = _default_bash_timeout(model)
    while turn < max_turns:
        # F1b: podar antes de armar el request, no despues — lo que se manda es lo que se cobra.
        evicted_blocks += _evict_old_tool_results(
            messages, KEEP_TOOL_RESULTS,
            seen_calls=seen_calls, call_key_by_id=call_key_by_id,
        )
        if time.time() >= deadline:
            return {
                "success": False,
                "error": (
                    f"dispatch timeout: supero el deadline total de {DISPATCH_TIMEOUT}s "
                    f"tras {turn} turnos. Subir con DELEGATE_DISPATCH_TIMEOUT."
                ),
                "timeout_scope": "dispatch",
                "turn_failed": turn,
                "final_response": final_text,
            }
        turn += 1
        if ctx:
            await ctx.report_progress(
                progress=turn,
                total=max_turns,
                message=f"agent '{agent_name}' turn {turn}/{max_turns}",
            )

        resp = None
        last_transient = None
        for attempt in range(max(BACKEND_MAX_RETRIES, CONNECT_MAX_RETRIES) + 1):
            try:
                remaining = deadline - time.time()
                if remaining < DISPATCH_MIN_SLICE:
                    return {
                        "success": False,
                        "error": (
                            f"dispatch timeout: quedan {max(0, int(remaining))}s del deadline "
                            f"total de {DISPATCH_TIMEOUT}s, insuficiente para otro intento."
                        ),
                        "timeout_scope": "dispatch",
                        "turn_failed": turn,
                        "final_response": final_text,
                    }
                resp = await asyncio.wait_for(
                    _call_backend(
                        messages, full_system, model, tools=tools,
                        max_tokens=max_tokens, url=url, key=key,
                    ),
                    # El intento nunca puede sobrevivir al deadline del despacho.
                    timeout=min(TURN_TIMEOUT, remaining),
                )
                break
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                # Retry only transient statuses; other 4xx (bad payload/auth, incl. GLM's
                # 1210 max_tokens error) are deterministic — retrying wastes time/quota.
                if turn == 1 and code in RETRYABLE_STATUS and attempt < BACKEND_MAX_RETRIES:
                    # `is not None`: un Retry-After: 0 explícito es válido ("reintenta ya")
                    # y con `or` caía al backoff, esperando de más.
                    delay = _retry_delay(attempt, _retry_after_seconds(e.response))
                    last_transient = f"HTTP {code}"
                    # Dormir más de lo que queda del deadline es tiempo tirado: el próximo
                    # intento moriría en el chequeo de DISPATCH_MIN_SLICE igual.
                    if delay > (deadline - time.time()) - DISPATCH_MIN_SLICE:
                        return {
                            "success": False,
                            "error": (
                                f"backend HTTP {code}; la espera de {delay:.1f}s no cabe "
                                f"en lo que queda del deadline de {DISPATCH_TIMEOUT}s"
                            ),
                            "timeout_scope": "dispatch",
                            "turn_failed": turn,
                            "final_response": final_text,
                        }
                    await asyncio.sleep(delay)
                    continue
                return {
                    "success": False,
                    "error": f"backend_http_{code}",
                    "turn_failed": turn,
                }
            except (httpx.TimeoutException, httpx.TransportError, asyncio.TimeoutError, BackendStreamError) as e:
                # Transient: network drop / connect-read timeout / per-turn deadline
                # (TURN_TIMEOUT) / mid-stream SSE error after 200 OK. A BackendStreamError
                # flagged non-retryable (auth/invalid_request/not_found) fails fast.
                retryable = getattr(e, "retryable", True)
                # No poder ABRIR el socket es su propio caso: el backend esta levantando,
                # no roto. Se le da una escalera mas larga (ver CONNECT_BACKOFF) porque
                # reintentar aqui no gasta tokens ni pierde trabajo, y rendirse tira el
                # despacho entero. El resto de transitorios mantienen la escalera corta.
                is_connect = isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                max_tries = CONNECT_MAX_RETRIES if is_connect else BACKEND_MAX_RETRIES
                if turn == 1 and is_connect and retryable and attempt < max_tries:
                    last_transient = redacted_exception(e)
                    delay = _retry_delay(attempt, connect=is_connect)
                    # Dormir mas de lo que queda del deadline es tiempo tirado: el proximo
                    # intento moriria en el chequeo de DISPATCH_MIN_SLICE igual.
                    if delay > (deadline - time.time()) - DISPATCH_MIN_SLICE:
                        return {
                            "success": False,
                            "error": (
                                f"backend {type(e).__name__}; la espera de {delay:.1f}s no "
                                f"cabe en lo que queda del deadline de {DISPATCH_TIMEOUT}s"
                            ),
                            "timeout_scope": "dispatch",
                            "turn_failed": turn,
                            "final_response": final_text,
                        }
                    await asyncio.sleep(delay)
                    continue
                return {
                    "success": False,
                    "error": f"backend_{type(e).__name__}",
                    "turn_failed": turn,
                }
            except Exception as e:
                return {
                    "success": False,
                    "error": f"backend_{type(e).__name__}",
                    "turn_failed": turn,
                }
        if resp is None:
            return {
                "success": False,
                "error": f"backend unavailable after {max(BACKEND_MAX_RETRIES, CONNECT_MAX_RETRIES) + 1} attempts (last: {last_transient})",
                "turn_failed": turn,
            }

        content = resp.get("content", [])
        stop_reason = resp.get("stop_reason")
        if stop_reason not in ("tool_use", "end_turn", "max_tokens", "content_filter"):
            stop_reason = "unknown"
        # Quien contesto DE VERDAD. El proxy puede haber caido en su propia cadena de
        # fallbacks (glm -> glm-think -> deepseek) sin decirselo a nadie, y hasta ahora
        # devolviamos el alias que el llamante PIDIO. Comparar dos modelos midiendo uno
        # solo es facilisimo si este campo no existe.
        served = resp.get("_served") or {}
        if served and not routing_info:
            routing_info = served
        response_model = (
            resp.get("model")
            or served.get("x-bifrost-resolved-model")
            or response_model
        )
        # T09 (revisión de Security): quién RESPONDIÓ este turno, sin arrastrar el valor del
        # turno anterior. Es lo que decide si su reasoning viaja en el próximo payload del
        # historial. Sin dato (ruteo desconocido) queda None => no se reenvía (fail-safe).
        answered_model = (
            resp.get("model") or served.get("x-bifrost-resolved-model") or None
        )
        usage = resp.get("usage", {})
        total_in += usage.get("input_tokens", 0)
        total_out += usage.get("output_tokens", 0)
        # Métricas de prompt-cache. En formato Anthropic (GLM-5.2, M3, etc. con caching
        # automático) cache_read/creation vienen APARTE de input_tokens; mide el ahorro de
        # cuota. Para el path OpenAI ya los normalizamos en _openai_to_anthropic_response.
        total_cache_read += usage.get("cache_read_input_tokens", 0)
        total_cache_creation += usage.get("cache_creation_input_tokens", 0)

        tool_uses = [b for b in content if b.get("type") == "tool_use"]
        texts = [b.get("text") for b in content if b.get("type") == "text"]
        terminal_text = "\n".join(t for t in texts if isinstance(t, str) and t.strip())
        if terminal_text:
            final_text = terminal_text

        # JSON válido puede llegar antes del cierre del stream. Exigir un cierre
        # coherente con los bloques antes de ejecutar siquiera la primera llamada.
        expected_stop = "tool_use" if tool_uses else "end_turn"
        # Security 2026-12-11 L2: some OpenAI-compatible servers (oMLX among them) finish a
        # complete tool-call turn with finish_reason "stop". That turn is whole, so accept it;
        # truncated turns (max_tokens, content_filter, unknown/missing) are still refused.
        complete = stop_reason == expected_stop or (tool_uses and stop_reason == "end_turn")
        if not complete:
            turn_error = f"incomplete turn: expected {expected_stop}, got {stop_reason}"
            if tool_uses:
                turn_error += " (pending tools skipped)"
            break
        if not tool_uses and not terminal_text:
            turn_error = "empty terminal response"
            break

        if awaiting_nudge_reply and tool_uses:
            # Retomo el trabajo: lo que venga despues SI es el entregable.
            awaiting_nudge_reply = False

        if not tool_uses:
            if awaiting_nudge_reply:
                nudge_reply = terminal_text
            # A tool-less turn is ambiguous: the agent may be finished, or it may have
            # merely ANNOUNCED an action and stopped. Breaking on the first one silently
            # accepts half-done work — verified 2026-08-08, a dispatch ended on "I'll run
            # the tests to verify everything works correctly." with a parsed variable never
            # wired into the query and 4 of its own tests failing, and still reported
            # success=True because final_text was non-empty and stop_reason was end_turn.
            # Nudge before believing it. A genuinely finished agent just restates that it's
            # done and costs one cheap turn; one that was mid-thought resumes working.
            #
            # BUT only when the turn ended NORMALLY and said something. A turn cut off at
            # max_tokens (or filtered, or truncated mid-stream) did not "announce and stop"
            # — it ran out of budget, and re-asking cannot fix that: the next turn carries
            # the same budget and dies the same way, so one dead dispatch becomes three long
            # calls. Same for an empty answer: there is no half-done claim to interrogate.
            # This is the qwen-3-8-max-think failure mode (reasoning eats the whole budget,
            # returns empty, no error) — it must fail fast and visibly instead of retrying.
            can_nudge = _should_nudge(stop_reason, terminal_text)
            if can_nudge and nudges < MAX_COMPLETION_NUDGES and turn < max_turns:
                nudges += 1
                awaiting_nudge_reply = True
                messages.append({
                    "role": "assistant",
                    "content": content,
                    ANSWERED_MODEL_KEY: answered_model,
                })
                messages.append({"role": "user", "content": NUDGE_TEXT})
                continue
            break  # finished, or out of nudges

        if nudges:
            # It produced tool calls only after being nudged — it was NOT done when it
            # first stopped. Surfaced in the result so the caller can distrust runs that
            # needed prodding.
            resumed_after_nudge = True

        # F2: en el ultimo turno permitido el modelo ya no vera ningun tool_result, asi que
        # ejecutar sus llamadas es trabajo tirado: I/O + hasta K x RUN_BASH_TIMEOUT de reloj
        # por despacho. Salimos con un diagnostico accionable en vez de gastarlo.
        if turn >= max_turns:
            wanted = ", ".join(sorted({str(tu.get("name")) for tu in tool_uses}))
            stop_reason = "turn_limit_pending_tools"
            final_text = (
                f"hit turn limit still wanting to run: {wanted} "
                f"(sube max_turns o acota la tarea; no se ejecutaron para no gastar tiempo)"
            )
            break

        messages.append({
            "role": "assistant",
            "content": content,
            ANSWERED_MODEL_KEY: answered_model,
        })
        tool_results = []
        for tu in tool_uses:
            # El deadline del despacho también acota la ejecución de tools: sin este
            # chequeo, un turno con K tool_use puede excederlo en K×RUN_BASH_TIMEOUT
            # mientras retiene el bash-semaphore global que comparten los demás
            # despachos (el chequeo del while solo corre al inicio del turno).
            if time.time() >= deadline:
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.get("id"),
                    "content": "ERROR: dispatch deadline reached; tool not executed",
                })
                continue
            tool_calls += 1
            name = tu.get("name")
            args = tu.get("input", {})
            tu_id = tu.get("id")
            if tu.get("_input_truncated"):
                # F4: no es que falten parametros — el JSON llego cortado por el backend.
                malformed += 1
                result = (
                    f"ERROR: tu llamada a '{name}' llego con el JSON de argumentos incompleto "
                    f"(truncado en transito). Re-emitela completa; si los argumentos son muy "
                    f"largos, acortalos."
                )
            elif name not in {"read_file", "write_file", "run_bash"} or not isinstance(args, dict):
                malformed += 1
                # F4: decir QUE falta, no solo que fallo. El schema ya esta en AGENT_TOOLS.
                schema = next(
                    (t.get("input_schema", {}) for t in AGENT_TOOLS if t.get("name") == name),
                    None,
                )
                if schema is not None and isinstance(args, dict):
                    required = ", ".join(schema.get("required", [])) or "(ninguno)"
                    got = ", ".join(sorted(args.keys())) or "(vacio)"
                    result = (
                        f"ERROR: args mal formados para '{name}'. "
                        f"Recibi: {got}. Requeridos: {required}. Re-emite la llamada completa."
                    )
                else:
                    valid = "read_file, write_file, run_bash"
                    result = (
                        f"ERROR: tool invalida ({name!r}). Las disponibles son: {valid}."
                    )
            else:
                # Only reads can be reused. Shell commands may mutate files even on failure.
                call_key = (str(name), json.dumps(args, sort_keys=True, default=str))
                prev_turn = seen_calls.get(call_key) if name == "read_file" else None
                if prev_turn is not None:
                    deduped_calls += 1
                    result = (
                        f"NOTA: llamada identica a la del turno {prev_turn}; su resultado ya "
                        f"esta en tu contexto y no se re-ejecuto. Si necesitas algo distinto, "
                        f"cambia offset/limit o el comando."
                    )
                else:
                    if name == "read_file":
                        seen_calls[call_key] = turn
                        if tu_id is not None:
                            call_key_by_id[tu_id] = call_key
                    else:
                        seen_calls.clear()
                        call_key_by_id.clear()
                    try:
                        result = await asyncio.wait_for(
                            _execute_tool(workdir_abs, name, args, default_timeout=bash_default_timeout,
                                          **({"read_only": True} if read_only else {})),
                            timeout=max(0, deadline - time.time()),
                        )
                    except TimeoutError:
                        result = "ERROR: dispatch deadline reached"
                    if name == "run_bash":
                        # _execute_tool devuelve "exit_code: N\n--- stdout ---..."
                        bash_calls += 1
                        first = result.split("\n", 1)[0]
                        if first.startswith("exit_code: "):
                            try:
                                last_bash_exit = int(first.split(": ", 1)[1].strip())
                            except ValueError:
                                last_bash_exit = None
                            if last_bash_exit not in (0, None):
                                bash_failures += 1
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tu_id,
                "content": result,
            })
        # El aviso va DENTRO del ultimo tool_result, no como bloque de texto aparte: un
        # content mixto (tool_result + text) sobrevive en la ruta Anthropic nativa pero
        # puede perderse al traducir a formato OpenAI, y este aviso es justo el que no
        # puede perderse.
        turns_left = max_turns - turn
        if tool_results and turns_left <= TURN_WARN_REMAINING:
            if turns_left <= 1:
                aviso = (
                    "\n\n[ULTIMO TURNO] No se ejecutara ninguna herramienta mas: las que "
                    "pidas ahora se descartan sin correr. Si tienes trabajo sin guardar, "
                    "ya no puedes guardarlo. Responde AHORA con tu resultado final y di "
                    "explicitamente que quedo a medias."
                )
            elif _es_agente_de_solo_lectura(agent_name):
                # Su entregable es el informe, no un commit: ver AGENTES_DE_SOLO_LECTURA.
                aviso = (
                    f"\n\n[QUEDAN {turns_left} TURNOS] PARA de leer. Escribe AHORA tu informe "
                    f"final en el mensaje de respuesta: ese es tu entregable.\n"
                    f"NO escribas archivos ni commitees: el arbol de trabajo no es tuyo y "
                    f"puede tener cambios a medio hacer de quien te despacho."
                )
            else:
                # Auditoría 2026-09-24 §6 (fix P0-4): el texto viejo ordenaba `git add -A &&
                # git commit` DENTRO del tool_result — el mensaje más reciente, gana al
                # system prompt — aunque el dispatch corriera sobre el árbol de OTRO, con
                # cambios a medio hacer (lo que ebce68a dejó afuera al eximir solo por
                # nombre de agente). Instrucción neutral para TODOS: persistir el estado
                # con write_file y declarar qué queda. Nada de git dentro de un tool_result.
                aviso = (
                    f"\n\n[QUEDAN {turns_left} TURNOS] PARA. No corras otra suite todavia.\n"
                    f"Persiste AHORA tu trabajo con write_file (informe/estado en un archivo "
                    f"del workdir) y responde que quedo hecho y que falta.\n"
                    f"Una suite lenta consume un turno entero. Lo que no persistas cuando se "
                    f"acaben los turnos se pierde."
                )
            last = tool_results[-1]
            last["content"] = f"{last.get('content', '')}{aviso}"

        messages.append({"role": "user", "content": tool_results})

    elapsed = time.time() - t0

    hit_turn_limit = stop_reason == "turn_limit_pending_tools"
    incomplete = hit_turn_limit or turn_error is not None
    # Hallazgo 4 (design §4.2): si contestó OTRO modelo que el alias pedido, la nota sale
    # a la vista en el resultado y en el dispatch log. Un fallback del proxy/gateway nunca
    # más queda escondido.
    fallback_note = _answered_by_note(model, response_model)

    return {
        "success": not incomplete,
        **({"error": turn_error} if turn_error else {}),
        "final_response": final_text if incomplete else terminal_text,
        "agent_name": agent_name,
        "agent_source": agent_source,
        "model": model,
        # El que PIDIO el llamante vs el que CONTESTO. Si el proxy cayo en su propia
        # cadena de fallbacks, los dos no coinciden y hasta ahora no habia forma de
        # saberlo desde aqui.
        "response_model": response_model,
        # "answered_by: deepseek-flash (requested glm-5-3-flash)" solo si hubo fallback.
        "fallback_note": fallback_note,
        # Quién resolvió el gateway (cabeceras x-bifrost-*), None con LiteLLM.
        "routing_info": routing_info or None,
        # False = el último turno no trajo texto y la entrega está incompleta.
        "terminal_text": bool(terminal_text.strip()),
        "workdir": workdir_abs,
        "turns": turn,
        "max_turns": max_turns,
        "tool_calls": tool_calls,
        "malformed_calls": malformed,
        "deduped_calls": deduped_calls,
        "evicted_tool_results": evicted_blocks,
        # How many times the agent stopped without calling a tool and had to be prodded,
        # and whether prodding actually made it resume work. A run with
        # resumed_after_nudge=True would have been reported as a clean success by the old
        # loop while leaving the task half-done — treat those results with suspicion.
        "nudges": nudges,
        # Texto de cierre tras un nudge que no llevó a otra llamada de herramientas.
        "nudge_reply": nudge_reply,
        "resumed_after_nudge": resumed_after_nudge,
        "elapsed_s": round(elapsed, 1),
        "tokens_in": total_in,
        "tokens_out": total_out,
        "cache_read_tokens": total_cache_read,
        "cache_creation_tokens": total_cache_creation,
        "cache_hit_pct": round(
            100 * total_cache_read / (total_in + total_cache_read + total_cache_creation), 1
        ) if (total_in + total_cache_read + total_cache_creation) else 0.0,
        "stop_reason": stop_reason,
        "hit_turn_limit": hit_turn_limit,
        "incomplete": incomplete,
        # Hechos del subproceso, NO afirmaciones del modelo. Si el agente dice "tests
        # verdes" y last_bash_exit no es 0, esta reportando algo que no ocurrio.
        # OJO: un codigo != 0 no siempre es un fallo (grep sin coincidencias sale 1),
        # por eso se exponen los hechos y no se marca incomplete automaticamente: una
        # bandera con falsos positivos deja de mirarse.
        "bash_calls": bash_calls,
        "bash_failures": bash_failures,
        "last_bash_exit": last_bash_exit,
    }


@asynccontextmanager
async def _provider_admission(semaphore, provider, grace):
    deadline = time.monotonic() + grace
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=max(0.001, grace))
    except TimeoutError:
        raise SlotWaitTimeout(f"provider queue timeout ({provider})") from None
    try:
        async with _cross_process_slot(provider, _provider_concurrency(provider),
                                       max(0, deadline - time.monotonic())):
            yield
    finally:
        semaphore.release()


def _log_once(out: dict, log: dict) -> None:
    _log_dispatch(out, log["requested"], log["bucket"], log["queued_s"])


async def _dispatch_bounded(
    agent_name: str,
    task: str,
    workdir: str = ".",
    max_turns: int = 0,
    model: str | None = None,
    max_tokens: int | None = None,
    ctx: Context | None = None,
    url: str | None = None,
    key: str | None = None,
    mode_tag: str | None = None,
) -> dict:
    log = {"requested": model, "bucket": "", "queued_s": 0.0}
    try:
        chain_id = delegate_policy.reserve_jobs(1)
    except ValueError as e:
        out = {"success": False, "error": str(e), "failure_kind": "budget"}
        _log_once(out, log)
        return {"success": False, "error": str(e)}
    with delegate_policy.chain_scope(chain_id), ExitStack() as stack:
        token = _shell_job.set({"stack": stack})
        try:
            async with asyncio.timeout(DISPATCH_TIMEOUT):
                out = await _dispatch_with_admission(agent_name, task, workdir, max_turns, model,
                                                     max_tokens, ctx, url, key, mode_tag, log=log)
        except TimeoutError:
            out = {"success": False, "error": "dispatch_deadline", "timeout_scope": "dispatch"}
        except asyncio.CancelledError:
            _log_once({"success": False, "error": "cancelled", "failure_kind": "cancelled"}, log)
            raise
        except Exception:
            _log_once({"success": False}, log)
            raise
        finally:
            _shell_job.reset(token)
        if isinstance(out, dict):
            _log_once(out, log)
        return out


async def _dispatch_with_admission(
    agent_name: str,
    task: str,
    workdir: str = ".",
    max_turns: int = 0,
    model: str | None = None,
    max_tokens: int | None = None,
    ctx: Context | None = None,
    url: str | None = None,
    key: str | None = None,
    mode_tag: str | None = None,
    log: dict | None = None,
) -> dict:
    """Admit a dispatch within bounded provider waits before starting any model work."""
    log = {} if log is None else log
    eff_model = _dispatch_model(agent_name, model)
    log["requested"] = eff_model
    if GATEWAY == GATEWAY_BIFROST and not url:
        try:
            _gateway_for(eff_model)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
    t_queue0 = time.monotonic()
    sem, prov = await _get_provider_semaphore(eff_model)
    log["bucket"] = prov
    try:
        async with _provider_admission(sem, prov, BATCH_QUEUE_GRACE):
            log["queued_s"] = time.monotonic() - t_queue0
            return await _delegate_one_impl(
                agent_name=agent_name, task=task, workdir=workdir, max_turns=max_turns,
                model=eff_model, max_tokens=max_tokens, ctx=ctx, url=url, key=key, mode_tag=mode_tag,
            )
    except SlotWaitTimeout as e:
        queue_error = str(e)

    tried = [eff_model]
    for alt in _failover_candidates(eff_model) if model is None and url is None else ():
        alt_sem, alt_prov = await _get_provider_semaphore(alt)
        try:
            async with _provider_admission(alt_sem, alt_prov, FAILOVER_GRACE):
                log.update(bucket=alt_prov, queued_s=time.monotonic() - t_queue0)
                out = await _delegate_one_impl(
                    agent_name=agent_name, task=task, workdir=workdir, max_turns=max_turns,
                    model=alt, max_tokens=max_tokens, ctx=ctx, mode_tag=mode_tag,
                )
                if isinstance(out, dict):
                    out.update(failed_over_from=eff_model, requested_model=eff_model, model_used=alt,
                               failover_note=f"requested {eff_model} but served by {alt} (provider pool full)")
                return out
        except SlotWaitTimeout:
            tried.append(alt)

    out = {
        "success": False,
        "error": queue_error + (
            " — failover probado sin hueco en: " + ", ".join(tried[1:])
            if len(tried) > 1 else ""),
        "timeout_scope": "provider_queue",
        "agent_name": agent_name,
        "model": eff_model,
        "failover_tried": tried[1:],
    }
    log.update(bucket=prov, queued_s=time.monotonic() - t_queue0)
    return out


# ────────────────────────────────────────────────────────────────────────────────
# Tool principal: delegate_to_local_agent (thin wrapper around _delegate_one_impl)
# ────────────────────────────────────────────────────────────────────────────────
@_full_profile_tool
async def delegate_to_local_agent(
    agent_name: str,
    task: str,
    workdir: str = ".",
    max_turns: int = 0,
    model: str | None = None,
    max_tokens: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """Run a Markdown agent with file and shell tools. Use delegate_batch for independent tasks.

    Args:
        agent_name: Agent name without .md.
        task: Complete task instructions.
        workdir: Project directory.
        max_turns: 0 selects 25 local or 60 cloud turns (hard cap 150).
        model: Pins the alias. Omit for coding/general defaults and optional failover.
        max_tokens: Per-turn token cap; None selects by model.
    """
    return await _dispatch_bounded(
        agent_name=agent_name,
        task=task,
        workdir=workdir,
        max_turns=max_turns,
        model=model,
        max_tokens=max_tokens,
        ctx=ctx,
    )


# ────────────────────────────────────────────────────────────────────────────────
# Tool batch: delegate_batch — N tasks en paralelo via asyncio.wait
# ────────────────────────────────────────────────────────────────────────────────
# Techo de tareas ACEPTADAS por llamada. Ya no es el limitador de concurrencia: eso lo
# hacen los semáforos por proveedor (PROVIDER_CONCURRENCY). Aquí solo se acota el tamaño
# del lote para que un error de tipeo no dispare 200 agentes. Un lote mixto de 12
# (6 GLM + 6 DeepSeek) corre entero en paralelo; 12 tareas del MISMO proveedor arrancan
# 6 y las otras 6 esperan en cola — se completan igual, no fallan.
MAX_BATCH_SIZE = int(os.getenv("DELEGATE_MAX_BATCH_SIZE", "12"))


@_full_profile_tool
async def delegate_batch(
    tasks: list[dict],
    ctx: Context | None = None,
    *,
    full: bool = False,
) -> dict:
    """Run independent Markdown agents concurrently, up to 12 by default. Results follow input order.

    Args:
        tasks: Dicts with agent_name, task and optional workdir, model, max_turns, max_tokens.
            Explicit model pins the alias. Omit for coding/general defaults and optional failover.
        full: Include telemetry and nudge replies and remove the 900-character response cap.
    """
    try:
        delegate_policy.check_submission()
        chain_id = delegate_policy.current_chain_id()
    except ValueError as e:
        return {"success": False, "error": str(e), "batch_size": 0, "results": []}
    if not isinstance(tasks, list) or len(tasks) == 0:
        return {
            "success": False,
            "error": "tasks must be a non-empty list",
            "batch_size": 0,
            "results": [],
        }

    if len(tasks) > MAX_BATCH_SIZE:
        return {
            "success": False,
            "error": (
                f"Max {MAX_BATCH_SIZE} tasks per batch call (got {len(tasks)}). "
                f"Split into multiple delegate_batch calls or call sequentially. "
                f"The cap matches typical local backend parallel slot count."
            ),
            "batch_size": len(tasks),
            "results": [],
        }

    async def _run_one_with_isolation(t: dict, idx: int) -> dict:
        """Wrap _delegate_one_impl so an exception in one task doesn't fail the whole batch."""
        if not isinstance(t, dict):
            return {
                "success": False,
                "error": f"task {idx} is not a dict (got {type(t).__name__})",
                "task_index": idx,
            }
        agent_name = t.get("agent_name")
        task_str = t.get("task")
        if not isinstance(agent_name, str) or not isinstance(task_str, str) \
                or not agent_name.strip() or not task_str.strip():
            return {
                "success": False,
                "error": f"task {idx} needs string 'agent_name' and 'task' (non-empty)",
                "task_index": idx,
            }
        agent_name = agent_name.strip()
        task_str = task_str.strip()
        try:
            # Semáforo POR PROVEEDOR: las tareas de backends distintos no compiten entre
            # sí. Lo que exceda los slots de su proveedor espera aquí en vez de saturar
            # el backend (o, en el caso local, de tumbar el trabajo de producción).
            # El semáforo por proveedor ahora lo aplica _dispatch_bounded, compartido
            # por TODAS las rutas de entrada (batch, directas y provider). Las tareas
            # de backends distintos no compiten entre sí; lo que exceda los slots de
            # su proveedor espera en cola en vez de saturar el plan.
            return await _dispatch_bounded(
                agent_name=agent_name,
                task=task_str,
                workdir=t.get("workdir", "."),
                max_turns=t.get("max_turns", 0),
                model=t.get("model"),
                max_tokens=t.get("max_tokens"),  # None sentinel -> resolved by alias inside
                ctx=None,  # nested per-task progress reporting omitted in batch
            )
        except Exception as e:
            return {
                "success": False,
                "error": f"batch task {idx} crashed: {redacted_exception(e)}",
                "task_index": idx,
                "agent_name": agent_name,
            }

    if ctx:
        await ctx.report_progress(
            progress=0,
            total=len(tasks),
            message=f"dispatching {len(tasks)} tasks in parallel",
        )

    t0 = time.time()

    async def _run_one_bounded(t: dict, idx: int) -> dict:
        try:
            return await asyncio.wait_for(
                _run_one_with_isolation(t, idx), timeout=BATCH_TASK_TIMEOUT
            )
        except asyncio.TimeoutError:
            return {
                "success": False,
                "error": (
                    f"batch task {idx} timed out after {BATCH_TASK_TIMEOUT}s "
                    "(tune with DELEGATE_BATCH_TASK_TIMEOUT)"
                ),
                "task_index": idx,
                "agent_name": t.get("agent_name", "?"),
            }

    with delegate_policy.chain_scope(chain_id):
        pending: dict[asyncio.Task, int] = {
            asyncio.create_task(_run_one_bounded(t, i)): i for i, t in enumerate(tasks)
        }
    results_by_idx: dict[int, dict] = {}
    try:
        while pending:
            done, _ = await asyncio.wait(
                set(pending), timeout=BATCH_HEARTBEAT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                idx = pending.pop(task)
                if task.cancelled():
                    # A cancelled subtask must not abort its siblings.
                    results_by_idx[idx] = {
                        "success": False,
                        "error": f"batch task {idx} was cancelled",
                        "task_index": idx,
                    }
                    continue
                try:
                    results_by_idx[idx] = task.result()
                except Exception as e:  # defensive: bounded wrapper should not raise
                    results_by_idx[idx] = {
                        "success": False,
                        "error": f"batch task {idx} crashed: {redacted_exception(e)}",
                        "task_index": idx,
                    }
            if ctx:
                # Liveness heartbeat every round, even when nothing finished: long
                # tasks used to leave the client silent until one landed (811 s hang).
                await ctx.report_progress(
                    progress=len(results_by_idx),
                    total=len(tasks),
                    message=f"{len(results_by_idx)}/{len(tasks)} tasks done",
                )
    except BaseException:
        # CancelledError = el cliente abortó la request MCP (user abort / timeout del
        # cliente). Pero la limpieza NO puede ser exclusiva de ese caso: si
        # ctx.report_progress lanza cualquier otra cosa, delegate_batch salía dejando las
        # tasks vivas, llamando al proveedor y reteniendo slots del semáforo que ya nadie
        # esperaba — los "agentes ocupando slot huérfano". Se recolectan los hijos y se
        # PROPAGA, para que FastMCP reconozca el fin en vez de emitir después una
        # respuesta para un id ya cancelado (ese desync tumbaba el STDIO -> -32000 en
        # cada llamada siguiente hasta reiniciar).
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        raise

    results = [results_by_idx[i] for i in range(len(tasks))]
    if not full:
        telemetry = {
            "routing_info", "turns", "max_turns", "tool_calls",
            "malformed_calls", "deduped_calls", "evicted_tool_results", "nudges",
            "nudge_reply", "resumed_after_nudge", "tokens_in", "tokens_out",
            "cache_read_tokens", "cache_creation_tokens", "cache_hit_pct",
            "bash_calls", "bash_failures", "last_bash_exit",
        }
        suffix = " [trunc]"
        for i, result in enumerate(results):
            compact = {key: value for key, value in result.items() if key not in telemetry}
            response = compact.get("final_response")
            if isinstance(response, str) and len(response) > 900:
                compact["final_response"] = response[:900 - len(suffix)] + suffix
            results[i] = compact
    elapsed = time.time() - t0

    successes = sum(1 for r in results if r.get("success"))
    failures = len(results) - successes

    return {
        "success": failures == 0,
        "batch_size": len(tasks),
        "successes": successes,
        "failures": failures,
        "elapsed_s": round(elapsed, 1),
        "results": results,
    }


# ────────────────────────────────────────────────────────────────────────────────
# Tools auxiliares
# ────────────────────────────────────────────────────────────────────────────────
@_full_profile_tool
async def list_local_agents() -> dict:
    """List globally installed Markdown agents and their declared models."""
    if not AGENTS_DIR.exists():
        return {"agents": [], "error": f"directorio no existe: {AGENTS_DIR}"}

    agents = []
    for path in sorted(AGENTS_DIR.glob("*.md")):
        name = path.stem
        loaded = _load_agent(name)  # global only — sin workdir
        if not loaded:
            continue
        fm, _body, _source = loaded
        agents.append({
            "name": name,
            "description": fm.get("description", "")[:200],
            "declared_model": fm.get("model", ""),
            "path": str(path),
        })
    return {"count": len(agents), "agents_dir": str(AGENTS_DIR), "agents": agents}


@mcp.tool()
async def local_backend_status() -> dict:
    """Check the default gateway and list its models."""
    out: dict[str, Any] = {
        "gateway": GATEWAY,
        "default_model": DEFAULT_MODEL,
        "agents_dir": str(AGENTS_DIR),
    }
    try:
        endpoint, key = _gateway_for(DEFAULT_MODEL)
    except ValueError as exc:
        return {**out, "error": str(exc)}
    out["configured_url"] = endpoint
    base = _derive_base(endpoint)
    health_base = base.removesuffix("/litellm") if GATEWAY == GATEWAY_BIFROST else base
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            t0 = time.time()
            health_path = "/health" if GATEWAY == GATEWAY_BIFROST else "/health/liveliness"
            r = await client.get(f"{health_base}{health_path}")
            out["liveness"] = r.text.strip()[:100]
            out["liveness_status"] = r.status_code
            out["liveness_ms"] = int((time.time() - t0) * 1000)
            headers = {}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            r2 = await client.get(f"{base}/v1/models", headers=headers)
            if r2.status_code == 200:
                data = r2.json()
                out["available_models"] = [m.get("id") for m in data.get("data", [])][:20]
            else:
                out["models_error"] = f"HTTP {r2.status_code}"
    except Exception as e:
        out["error"] = redacted_exception(e)
    # Responses and exception messages can echo credentials.
    def redact(value):
        if isinstance(value, str):
            return value.replace(key, "[redacted]") if key else value
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value
    out = {name: redact(value) for name, value in out.items()}
    return out


## ────────────────────────────────────────────────────────────────────────────────
## Codex backend — OpenAI Codex CLI as an autonomous agent, auth by ChatGPT plan.
## Officially supported by OpenAI (`codex exec` headless draws from the ChatGPT plan's
## 5-hour message window — NO API key, NO proxy, no ToS gray area). Codex is its OWN
## agent (does its own read/write/bash in a sandbox), so we shell out to it and return
## its final message — we do NOT drive it through the LLM tool loop like other backends.
## Privacy: cloud model → never use for projects with sensitive/regulated data (PHI/PII).
## ────────────────────────────────────────────────────────────────────────────────
CODEX_BIN = os.environ.get("DELEGATE_CODEX_BIN", "codex")
# Owner decision 2026-11-20: Sol 6.2 at low by default, medium only with a written reason.
# Historical bench 2026-10-26 (24 runs, both low): Terra 6.1 17/17, 25/25, 33/34 median, 58/59 in 244 s and 27.0k output tokens vs Sol 6.1 16/17, 25/25, 33/34, 58/59 in 785 s and 39.4k (3.2x time, 31% fewer tokens for Terra).
CODEX_DEFAULT_MODEL = os.environ.get("DELEGATE_CODEX_MODEL", "gpt-6.2-sol")
CODEX_DEFAULT_EFFORT = os.environ.get("DELEGATE_CODEX_EFFORT", "low")
# 'danger-full-access' lets Codex run with no sandbox — gated behind an explicit env flag
# so a routine dispatch can't request it.
CODEX_ALLOW_DANGER = os.getenv("DELEGATE_CODEX_ALLOW_DANGER", "0").lower() in ("1", "true", "yes")
# Cap on Codex stdout kept in RAM (only a tail is ever used for diagnostics; the final
# message comes from the -o file). Bounds memory for a verbose/long (up to 30 min) run.
CODEX_STDOUT_CAP = int(os.getenv("DELEGATE_CODEX_STDOUT_CAP", str(512 * 1024)))


async def _drain_capped(stream: asyncio.StreamReader, cap_bytes: int, on_chunk=None, observe=None) -> bytes:
    """Read a stream to EOF keeping only the last `cap_bytes` (ring buffer). Prevents an
    unbounded subprocess from exhausting RAM via communicate()."""
    buf: deque[bytes] = deque()
    size = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if observe is not None:
            observe(chunk)
        if on_chunk is not None:
            try:
                on_chunk()
            except Exception:  # noqa: BLE001 - activity tracking must never break the drain
                pass
        buf.append(chunk)
        size += len(chunk)
        while size > cap_bytes and len(buf) > 1:
            size -= len(buf.popleft())
    return b"".join(buf)
# Modelos que el plan ChatGPT (no API key) SÍ permite vía `codex exec`. Verificado
# en vivo con un ChatGPT Plus: los TRES sabores de GPT-5.6 (sol/terra/luna) + 5.5/5.4
# responden nativos; gpt-5.6 "pelado" y gpt-5.6-codex devuelven 400 "not supported
# when using Codex with a ChatGPT account" (esos requieren API key de pago).
#
# gpt-6-astra añadido el 2026-09-05, verificado en vivo igual que los demás: con
# `auth_mode: chatgpt` en ~/.codex/auth.json y sin OPENAI_API_KEY, contesta.
# ⚠️ EXIGE codex-cli >= 0.153.4: la 0.147.0 no conoce el modelo y falla. Es el
# primer GPT-6, no un sabor de 5.6, y por eso el id NO sigue el patrón "gpt-5.6-*".
# 💰 Razona mucho por defecto: 5.475 tokens para contestar "ASTRA-OK". En trabajo
# real come bastante más cuota que sol; no es el default de nada.
# Catálogo actualizado el 2026-09-30 con el catálogo vivo de un ChatGPT Plus
# (codex-cli 0.159.2), cuando gpt-6.1-sol era el default.
# ⚠️ Los ids gpt-6.1-* EXIGEN codex-cli >= 0.159: una CLI anterior no los conoce y
# falla. Se comprueba antes de lanzar (ver _codex_version_error); no se auto-actualiza.
# 2026-11-17 (Felix): 'sol' pasa a gpt-6.2-sol (probado por el plan de ChatGPT con
# codex-cli 0.169.0). gpt-6.2-astra entra al catálogo y el alias 'astra' apunta a él (Felix, mismo día).
# 2026-12-11 (Felix): gpt-6.3-astra entra al catálogo y 'astra' pasa a él (probado por el plan de
# ChatGPT con codex-cli 0.177.1; la 0.172.0 no lo listaba). gpt-6.2-astra sigue como '6.2-astra'.
# Generaciones: 6.2-sol (default) · 6.1-terra y 6.1-sol (banco 2026-10-26) · 6-astra
# (frontier) · 6-sol (anterior) · 6-luna (rápido y barato, ya no default) · 5.6-* (viejos)
# · 5.5/5.4 (legacy). Los ids ocultos del catálogo (reservas internas y el revisor
# automático) no se exponen a propósito.
CODEX_PLAN_MODELS = {
    "gpt-6.3-astra",
    "gpt-6.2-sol", "gpt-6.2-astra",
    "gpt-6.1-terra", "gpt-6.1-sol",
    "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-5.5", "gpt-5.4", "gpt-5.4-mini",
}
# Alias cortos → id real del modelo. Permite delegar diciendo solo "terra"/"sol"/"astra"/"luna".
# 'terra' apunta a gpt-6.1-terra. El viejo gpt-5.6-terra
# se pide por id completo o '5.6-terra'.
CODEX_MODEL_ALIASES = {
    "terra": "gpt-6.1-terra",
    "6.1-terra": "gpt-6.1-terra",
    "sol": "gpt-6.2-sol",
    "6.2-sol": "gpt-6.2-sol",
    "6.3-astra": "gpt-6.3-astra",
    "6.2-astra": "gpt-6.2-astra",
    "6.1-sol": "gpt-6.1-sol",
    "6-sol": "gpt-6-sol",
    "astra": "gpt-6.3-astra",
    "gpt-6-astra": "gpt-6-astra",
    "6-astra": "gpt-6-astra",
    "luna": "gpt-6-luna",
    "6-luna": "gpt-6-luna",
    "5.6-sol": "gpt-5.6-sol",
    "5.6-terra": "gpt-5.6-terra",
    "5.6-luna": "gpt-5.6-luna",
    "5.5": "gpt-5.5",
    "5.4": "gpt-5.4",
    "5.4-mini": "gpt-5.4-mini",
}
# Versión mínima de codex-cli por prefijo de modelo.
CODEX_MIN_VERSION = {"gpt-6.1-": (0, 159), "gpt-6.2-": (0, 169), "gpt-6.3-": (0, 177)}
_codex_version_cache: tuple | None = None


def _resolve_codex_model(model: str) -> str:
    """Acepta el id completo ('gpt-6.1-terra') o el alias corto ('terra')."""
    if not isinstance(model, str):
        return model
    return CODEX_MODEL_ALIASES.get(model.strip().lower(), model)


async def _codex_installed_version() -> tuple | None:
    """(major, minor, patch) de `codex --version`, cacheado; None si no se puede leer."""
    global _codex_version_cache
    try:
        binary = shutil.which(CODEX_BIN)
        if binary is None:
            return None
        info = os.stat(binary)
        fingerprint = (binary, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if _codex_version_cache is not None and _codex_version_cache[0] == fingerprint:
            return _codex_version_cache[1]
        proc = await _gemini_jobs.start_managed_process(
            binary, "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # The CLI may be a script that resolves its interpreter through PATH.
            env={"LC_ALL": "C", "PATH": os.environ.get("PATH", os.defpath)},
        )
        ((out, _),) = await _gemini_jobs.collect_process_output(
            proc, _drain_shell_output(proc.stdout, 4096), timeout=15,
        )
    except (FileNotFoundError, asyncio.TimeoutError, OSError):
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", out.decode("utf-8", "replace"))
    if not m:
        return None
    version = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    _codex_version_cache = (fingerprint, version)
    return version


async def _codex_version_error(model: str) -> str | None:
    """Mensaje de error si la CLI instalada es demasiado vieja para `model`, o None.
    Si la versión no se puede leer no se bloquea: que decida el propio codex."""
    for prefix, minimum in CODEX_MIN_VERSION.items():
        if model.startswith(prefix):
            have = await _codex_installed_version()
            if have is not None and have[:2] < minimum:
                return (
                    f"'{model}' requiere codex-cli >= {'.'.join(map(str, minimum))}, "
                    f"instalado {'.'.join(map(str, have))}. Actualiza codex "
                    f"(p. ej. `npm i -g @openai/codex@latest`); no se auto-actualiza."
                )
    return None


CODEX_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")


def _codex_is_astra(model: str) -> bool:
    return isinstance(model, str) and "astra" in model.lower()


CODEX_HOST_PROFILE = "delegate-host"
CODEX_DEFAULT_PROFILE = "delegate-default"


def _codex_host_filesystem(sandbox: str) -> str:
    """Inline TOML for the host permission profile."""
    access = "write" if sandbox == "workspace-write" else "read"
    filesystem = f'":minimal"="read", ":project_roots"={{"."="{access}"}}'
    if mini_suite_guard.enabled():
        for path in (mini_suite_guard.GUARDS_DIR, mini_suite_guard.override_path()):
            filesystem += f', {json.dumps(str(path), ensure_ascii=False)}="read"'
    return "{" + filesystem + "}"


# Default profile (no DELEGATE_ALLOWED_ROOT). The stock sandbox lets a job read the whole disk, and whatever
# it reads goes to the provider. Here the home directory is closed and only code, toolchains and shared
# skills are reopened: a denylist would miss the next credential store someone adds under $HOME.
# The reopened paths are the ones real jobs used (1,270 exec sessions, 2026-12-12 to 2026-12-22).
CODEX_HOME_READ = (
    "develop", "dev", "bin", "flutter", "fvm", ".fvm", ".nvm/versions", ".volta/tools", ".bun/bin", ".cargo/bin",
    ".rustup", ".pub-cache", ".npm/_npx", ".npm/_cacache", ".cache/uv", ".cache/ms-playwright",
    "Library/Caches/ms-playwright", "Library/Caches/pip", "Library/pnpm",
    ".local/bin", ".local/share/uv", ".local/pipx",
    ".gitconfig", ".gitignore_global", ".agents/skills", ".codex/skills",
    ".claude/skills", ".claude/roles", ".claude/docs", ".claude/design",
)
# Closed even if missing at launch: a job may outlive the moment they appear.
CODEX_HOME_ALWAYS_CLOSED = _HTTP_HOME_STORES + (".claude.json", ".zshrc", ".zshenv", ".netrc", ".npmrc", ".env")
# Secret stores outside $HOME, plus the scratch folder of every Claude session (transcripts, tool output).
CODEX_ROOT_CLOSED = ("/Volumes", f"/private/tmp/claude-{os.getuid()}", "/opt/homebrew/etc/wireguard")
# Financial and HR repos: only a job started inside them may read them.
CODEX_PRIVATE_REPOS = ("develop/NeolaDental/CPA", "develop/NeolaDental/HR-Neola")


def _codex_named_env_globs() -> tuple[str, ...]:
    """Close `name.env` but not the `flutter_native_integration.env` that Flutter generates in every build.

    Globs only support deny, so the exception is spelled as "the ending differs at the n-th letter"."""
    keep = "_integration"
    sizes = range(1, len(keep) + 1)
    return (*(f"**/*[!{keep[-n]}]{keep[len(keep) - n + 1:]}.env" for n in sizes),
            *(f"**/{keep[-n:]}.env" for n in sizes))  # names shorter than the exception


# `[!es]*` keeps .env.example and .env.sample readable; staging is closed by name.
CODEX_SECRET_GLOBS = ("**/.env", "**/.env.[!es]*", "**/.env.staging*", *_codex_named_env_globs(),
                      "**/secrets/**", "**/*password*.txt",
                      "**/*.pem", "**/*.key", "**/*.p12", "**/*.p8",
                      "**/*.keystore", "**/*.jks", "**/id_rsa", "**/id_ed25519")


def _codex_default_filesystem(sandbox: str, workdir_abs: str) -> str:
    """Inline TOML for the default permission profile."""
    def entry(path, access: str) -> str:
        return f"{json.dumps(str(path), ensure_ascii=False)}={json.dumps(access)}"

    home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
    write = sandbox == "workspace-write"
    entries = [entry(":root", "read")]
    # Close every child instead of the directory itself: git resolves worktree paths component by component
    # and fails if $HOME cannot be stat'ed. A `$HOME/*` glob does not work: it left ~/.claude readable.
    reopened = {rel for rel in CODEX_HOME_READ if "/" not in rel}
    try:
        children = set(os.listdir(home)) | set(CODEX_HOME_ALWAYS_CLOSED)
        entries += [entry(home / name, "none") for name in sorted(children - reopened)]
    except OSError:
        entries.append(entry(home, "none"))
    entries += [entry(home / rel, "read") for rel in CODEX_HOME_READ]
    # A job that runs inside a closed folder keeps its own project readable through :project_roots.
    workdir = pathlib.Path(os.path.realpath(workdir_abs))
    closed = [pathlib.Path(p) for p in CODEX_ROOT_CLOSED] + [home / rel for rel in CODEX_PRIVATE_REPOS]
    entries += [entry(path, "none") for path in closed if workdir != path]
    entries += [entry(home / top / glob, "none") for top in ("develop", "dev") for glob in CODEX_SECRET_GLOBS]
    if write:
        entries += [entry(":tmpdir", "write"), entry(":slash_tmp", "write")]
    if mini_suite_guard.enabled():
        entries += [entry(path, "read") for path in (mini_suite_guard.GUARDS_DIR, mini_suite_guard.override_path())]
    project = [entry(".", "write" if write else "read")]
    if write:
        # Same metadata the stock workspace-write sandbox protects.
        project += [entry(name, "read") for name in (".git", ".codex", ".agents")]
    project += [entry(glob, "none") for glob in CODEX_SECRET_GLOBS]
    entries.append('":project_roots"={' + ", ".join(project) + "}")
    return "{" + ", ".join(entries) + "}"


def _codex_cmd(model: str, workdir_abs: str, sandbox: str, out_file: str,
               task: str, effort: str = "", sqlite_home: str = "") -> list[str]:
    """Build the `codex exec` argv. The task is always last, after the "--" terminator.

    - forced_login_method="chatgpt": the plan login is the only allowed path (never an API key).
    - sqlite_home: per-job SQLite dir (codex 0.159.2 `sqlite_home` key; it wins over
      $CODEX_SQLITE_HOME). The login (auth.json) stays in the single shared CODEX_HOME.
    - --json: JSONL events on stdout, so the session/thread id can be recorded."""
    if effort not in CODEX_EFFORTS:
        raise ValueError(f"effort inválido: {effort!r}")
    # Host profile (DELEGATE_ALLOWED_ROOT set): the stock "read-only" sandbox can still READ the whole
    # disk, so use a permission profile that reads and writes only inside the workdir (plus the
    # platform minimum a shell needs). Measured 2026-12-12: reads outside the workdir fail.
    # Without it, the default profile closes the home directory except code and toolchains.
    profile = None
    if sandbox in ("read-only", "workspace-write"):
        profile = ((CODEX_HOST_PROFILE, _codex_host_filesystem(sandbox))
                   if os.getenv("DELEGATE_ALLOWED_ROOT") is not None
                   else (CODEX_DEFAULT_PROFILE, _codex_default_filesystem(sandbox, workdir_abs)))
    cmd = [
        CODEX_BIN, "exec",
        "-m", model,
        "-C", workdir_abs,
        *(["-c", f'default_permissions="{profile[0]}"',
           "-c", f"permissions.{profile[0]}.filesystem={profile[1]}"]
          if profile else ["-s", sandbox]),
        "--skip-git-repo-check",
        "--json",
        "-o", out_file,
        "-c", 'forced_login_method="chatgpt"',
    ]
    if not delegate_policy.nested_allowed():
        # "apps" and "plugins" would load the ChatGPT account's connectors (GitHub, finance, ...) into the worker.
        cmd += ["--ignore-user-config", "--disable", "hooks", "--disable", "skill_mcp_dependency_install",
                "--disable", "apps", "--disable", "plugins",
                "-c", 'mcp_servers.claude-delegate-local={command="/usr/bin/false",enabled=false}',
                "-c", 'mcp_servers.delegate-local={command="/usr/bin/false",enabled=false}']
    # Workers never spawn native Codex subagents (measured 2026-12: 536 child sessions = 37% of exec tokens).
    # Always on, nested or not: the depth/budget controls only cover MCP submissions, not native multi-agent.
    cmd += ["-c", "agents.enabled=false", "--disable", "multi_agent_v2", "--disable", "multi_agent"]
    if sqlite_home:
        cmd += ["-c", f"sqlite_home={json.dumps(sqlite_home)}"]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    # "--" termina las opciones: un task que empiece con '-' no se parsea como flag.
    cmd += ["--", task]
    return cmd


def _logs_codex_run(fn):
    """One log line per delegate_to_codex call, whichever of its exits it takes."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            requested = signature.bind(*args, **kwargs).arguments.get("model", CODEX_DEFAULT_MODEL)
        except TypeError:
            requested = None
        t0 = time.monotonic()

        def record(result):
            _log_dispatch({"elapsed_s": round(time.monotonic() - t0, 1), **result},
                          requested, "codex", 0.0, route="codex")

        try:
            result = await fn(*args, **kwargs)
        except asyncio.CancelledError:
            record({"success": False, "failure_kind": "cancelled"})
            raise
        except Exception:
            record({"success": False})
            raise
        record(result)
        return result

    return wrapper


@_full_profile_tool
@_logs_codex_run
async def delegate_to_codex(
    task: str,
    workdir: str = ".",
    model: str = CODEX_DEFAULT_MODEL,
    effort: str = CODEX_DEFAULT_EFFORT,
    sandbox: str = "workspace-write",
    timeout_s: int = 1800,
    allow_over_quota: bool = False,
    ctx: Context | None = None,
    *,
    preset: str | None = None,
    context_file: str | None = None,
    why: str | None = None,
) -> dict:
    """Run Codex CLI and wait. For background jobs use submit_codex. Never send PHI/PII.

    Args:
        task: Complete task instructions.
        workdir: Project directory.
        model: Model ID or alias, e.g. sol, astra, terra, luna.
        effort: low, medium, high, xhigh or max.
        sandbox: read-only, workspace-write or danger-full-access (server opt-in).
        timeout_s: Run limit in seconds.
        allow_over_quota: Bypass quota downgrade or refusal.
        preset: Use 'none' to omit the sockets instruction.
        context_file: Relative UTF-8 file under workdir, up to 64 KiB.
        why: Required for effort above low and for any astra model (1–300 characters).
    """
    try:
        delegate_policy.check_submission()
    except ValueError as e:
        return {"success": False, "error": str(e)}
    err, norm = await _validate_codex_request(task, workdir, model, effort, sandbox, why=why)
    if err:
        return err
    model, effort, workdir_abs = norm
    try:
        prompt = _codex_prompt(task, workdir_abs, preset, context_file)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    qerr, warning, downgrade = _codex_quota_gate(allow_over_quota)
    if qerr:
        return qerr
    if downgrade and effort != "low":
        warning = _codex_downgrade_warning(warning, f"delegate_to_codex ({task.strip()[:80]})", effort)
        effort = "low"
    effort, xw = _codex_xhigh_policy(effort, f"delegate_to_codex ({task.strip()[:80]})")
    if xw:
        warning = f"{warning}; {xw}" if warning else xw
    deadline = asyncio.get_running_loop().time() + timeout_s
    try:
        async with asyncio.timeout_at(deadline):
            locks = await _codex_wait_locks(workdir_abs, read_only=True) if sandbox == "read-only" else await _codex_wait_locks(workdir_abs)
    except TimeoutError:
        return {"success": False, "error": "codex timeout in queue"}
    except CodexLockError as e:
        return {"success": False, "error": f"admisión cerrada (fail closed): {redacted_exception(e)}"}
    if locks is None:
        return {"success": False,
                "error": f"sin slot de Codex libre tras {CODEX_LOCK_WAIT_S:.0f}s (límite compartido entre sesiones)"}
    try:
        try:
            chain_id = delegate_policy.reserve_jobs(1)
        except ValueError as e:
            return {"success": False, "error": str(e)}
        async with asyncio.timeout_at(deadline):
            if ctx:
                try:
                    await ctx.report_progress(progress=0, total=1, message=f"codex {model} corriendo…")
                except Exception:
                    pass
            effort, lw = _codex_launch_policy(effort, allow_over_quota, f"delegate_to_codex ({task.strip()[:80]})")
            for w in lw:
                if not warning or w not in warning:
                    warning = f"{warning}; {w}" if warning else w
            await _codex_stagger()
            with delegate_policy.chain_scope(chain_id):
                res = await _run_codex_job(
                    prompt, model, effort, workdir_abs, sandbox, max(0, deadline - asyncio.get_running_loop().time()),
                    pass_fds=tuple(h.fileno() for h in locks),
                )
    except TimeoutError:
        return {"success": False, "error": "codex timeout"}
    except CodexLockError as e:
        return {"success": False, "error": f"admisión cerrada (fail closed): {redacted_exception(e)}"}
    finally:
        _codex_release(locks)
    # Share what this run learned with every other server (no automatic retry here: the
    # caller is blocked on a single answer; submit_codex retries throttles by itself).
    try:
        if res.get("failure_kind") == "throttle":
            _codex_note_throttle(res, {"retry_count": CODEX_MAX_RETRIES})
        elif res.get("failure_kind") == "auth":
            _codex_mark_auth_failed()
    except CodexLockError as e:
        logging.getLogger(__name__).warning("codex shared state not updated: %s", redacted_exception(e))
    res.pop("made_progress", None)
    if warning:
        res["warning"] = warning
    return res


async def _codex_wait_locks(workdir_abs: str, *, read_only: bool = False) -> list | None:
    end = time.time() + CODEX_LOCK_WAIT_S
    ident = _codex_identity(workdir_abs)
    while True:
        gate = _codex_gate()
        if gate["state"] == "auth_failed":
            raise CodexLockError(gate["message"])
        locks = _codex_try_locks(workdir_abs, ident, gate, **({"read_only": True} if read_only else {}))
        if locks is not None:
            return locks
        if time.time() >= end:
            return None
        await asyncio.sleep(0.5 * random.uniform(0.8, 1.2))


def _codex_denied_dirs(home: str) -> set:
    names = (".ssh", ".codex", ".claude", ".aws", ".config", ".gnupg", "Library", ".codex-jobs")
    out = {os.path.realpath(os.path.join(home, n)) for n in names}
    out.add(os.path.realpath(_codex_state_base()))
    return out


_CODEX_CARD = "Your sandbox cannot open sockets: do not stop for that and do not return partial work."
_CODEX_TAG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_CODEX_CONTEXT_BYTES = 64 * 1024


def _codex_context_text(workdir: str, relative: str) -> str:
    if not isinstance(relative, str) or not relative or os.path.isabs(relative):
        raise ValueError("context_file debe ser una ruta relativa al workdir")
    parts = pathlib.Path(relative).parts
    if not parts or parts[-1] == "..":
        raise ValueError("context_file debe ser un archivo regular")
    # Walk from the resolved workdir without following symlinks, even during concurrent edits.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as stack:
            root = os.open(os.path.realpath(workdir), directory_flags)
            stack.callback(os.close, root)
            parents = [root]
            for part in parts[:-1]:
                if part == "..":
                    if len(parents) == 1:
                        raise ValueError("context_file escapa del workdir")
                    parents.pop()
                else:
                    child = os.open(part, directory_flags, dir_fd=parents[-1])
                    stack.callback(os.close, child)
                    parents.append(child)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parents[-1])
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("context_file debe ser un archivo regular")
                if info.st_nlink > 1:
                    raise ValueError("context_file no puede ser un hardlink")
                if info.st_size > _CODEX_CONTEXT_BYTES:
                    raise ValueError("context_file supera 64 KiB")
                data = file.read(_CODEX_CONTEXT_BYTES + 1)
                if len(data) > _CODEX_CONTEXT_BYTES:
                    raise ValueError("context_file supera 64 KiB")
    except (OSError, UnicodeError):
        raise ValueError("context_file debe ser legible y no contener enlaces simbólicos") from None
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise ValueError("context_file debe contener texto UTF-8") from None


def _codex_prompt(task: str, workdir: str, preset: str | None, context_file: str | None) -> str:
    add_card = preset != "none" and not re.search(r"\bsockets\b", task, re.IGNORECASE)
    if context_file is not None:
        context = _codex_context_text(workdir, context_file)
        task += f"\n\nContext file {context_file}:\n{context}"
    if add_card:
        task += f"\n\n{_CODEX_CARD}"
    return task


def _codex_workdir_error(real: str) -> dict | None:
    """Denylist and DELEGATE_ALLOWED_ROOT checks on an already-resolved workdir. Run at submit and again
    right before spawn (a directory can be swapped for a symlink while the job waits)."""
    if workdir_forbidden(real, (CODEX_STATE_DIR,)):
        return {"success": False, "failure_kind": "workdir_forbidden",
                "error": "workdir sensible: overlaps a protected job-state directory"}
    home = os.path.realpath(os.path.expanduser("~"))
    if real in ("/", home) or any(
        real == p or real.startswith(p + os.sep)
        for p in _codex_denied_dirs(home)
    ):
        return {"success": False, "error": f"workdir demasiado amplio o sensible: {real}"}
    root_env = os.getenv("DELEGATE_ALLOWED_ROOT")
    if root_env is not None:
        # Host profile: same confinement as validate_claude_workdir (realpath on both sides).
        try:
            allowed = pathlib.Path(root_env)
            if not allowed.is_absolute() or not pathlib.Path(real).is_relative_to(allowed.resolve(strict=True)):
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            return {"success": False, "failure_kind": "workdir_forbidden",
                    "error": "Codex workdir is outside DELEGATE_ALLOWED_ROOT"}
    return None


async def _validate_codex_request(
    task: str, workdir: str, model: str, effort: str, sandbox: str, *, why: str | None = None,
) -> tuple[dict | None, tuple[str, str, str]]:
    """Shared validation for delegate_to_codex and submit_codex.
    Returns (error_dict | None, (resolved_model, normalized_effort, workdir_abs))."""
    norm = (model, effort, workdir)
    for name, val in (("task", task), ("workdir", workdir), ("model", model),
                      ("effort", effort), ("sandbox", sandbox)):
        if not isinstance(val, str):
            return {"success": False, "error": f"{name} debe ser texto"}, norm
    effort = (effort or "").strip().lower() or "low"  # blank never leaves the choice to Codex
    if effort not in CODEX_EFFORTS:
        return {
            "success": False,
            "error": f"effort inválido: {effort!r} (válidos: low, medium, high, xhigh, max)",
        }, norm
    model = _resolve_codex_model(model)
    workdir_abs = os.path.abspath(os.path.expanduser(workdir))
    norm = (model, effort, workdir_abs)
    if not os.path.isdir(workdir_abs):
        return {"success": False, "error": f"workdir no existe: {workdir_abs}"}, norm
    real = os.path.realpath(workdir_abs)
    norm = (model, effort, real)  # callers spawn in the resolved path; _run_codex_job re-checks it
    werr = _codex_workdir_error(real)
    if werr:
        return werr, norm
    root_env = os.getenv("DELEGATE_ALLOWED_ROOT")
    if sandbox not in ("read-only", "workspace-write", "danger-full-access"):
        return {"success": False, "error": f"sandbox inválido: {sandbox}"}, norm
    if sandbox == "danger-full-access" and root_env is not None:
        return {"success": False, "failure_kind": "sandbox_forbidden",
                "error": "sandbox 'danger-full-access' is refused while DELEGATE_ALLOWED_ROOT is set"}, norm
    if sandbox == "danger-full-access" and not CODEX_ALLOW_DANGER:
        return {
            "success": False,
            "error": "sandbox 'danger-full-access' deshabilitado; set DELEGATE_CODEX_ALLOW_DANGER=1 para permitirlo.",
        }, norm
    if model not in CODEX_PLAN_MODELS:
        return {
            "success": False,
            "error": (
                f"modelo '{model}' no está en los permitidos por el plan ChatGPT "
                f"({sorted(CODEX_PLAN_MODELS)}). Con API key de pago habría más; "
                f"con suscripción, esos 400ean."
            ),
        }, norm
    ver_err = await _codex_version_error(model)
    if ver_err:
        return {"success": False, "error": ver_err}, norm
    if ((why is not None or effort != "low" or _codex_is_astra(model))
            and (not isinstance(why, str) or not why.strip() or len(why) > 300)):
        return {
            "success": False,
            "error": ("effort medium y cualquier effort distinto de low, y cualquier modelo astra "
                      "(incluso en low), requieren 'why' (1..300 caracteres)"),
        }, norm
    return None, norm


# ── failure classification (codex 0.159.2 has retry_429=false for direct requests, so a
# 429 surfaces as a failed exit and the retry policy has to live here) ───────────────────
_CODEX_AUTH_PAT = re.compile(
    r"refresh_token_reused|refresh token (?:was )?already (?:been )?used|log out and sign in again"
    r"|not logged in|\b401\b.{0,40}unauthorized|unauthorized.{0,40}\b401\b|invalid_grant",
    re.I | re.S)
_CODEX_QUOTA_PAT = re.compile(
    r"usage limit|hit your .{0,20}limit|insufficient_quota|exceeded your current quota|quota exceeded",
    re.I)
_CODEX_THROTTLE_PAT = re.compile(
    r"\b429\b|too many requests|rate[ _-]?limit|throttl|exceeded retry limit", re.I)
_CODEX_INFRA_PAT = re.compile(
    r"another codex process is using its local data|database is locked|connection (?:reset|refused|closed)"
    r"|\b50[234]\b|service unavailable|bad gateway|gateway time-?out|stream disconnected|timed out",
    re.I)
_CODEX_HINT_PATS = (
    re.compile(r"retry[-_ ]after[\"'\s:=]*(\d+(?:\.\d+)?)\s*(ms|s|sec|secs|seconds|m|min|minutes)?", re.I),
    re.compile(r"(?:try again|retry) in (\d+(?:\.\d+)?)\s*(ms|s|sec|secs|seconds|m|min|minutes)?", re.I),
)
_CODEX_HINT_MAX_S = 300.0
_CODEX_SESSION_RE = re.compile(r'"(?:thread_id|session_id)"\s*:\s*"([0-9A-Za-z-]{8,64})"')


def _codex_retry_hint(text: str) -> float | None:
    for pat in _CODEX_HINT_PATS:
        m = pat.search(text)
        if not m:
            continue
        val = float(m.group(1))
        unit = (m.group(2) or "s").lower()
        if unit == "ms":
            val /= 1000.0
        elif unit in ("m", "min", "minutes"):
            val *= 60.0
        val = min(val, _CODEX_HINT_MAX_S)
        return int(val) if val == int(val) else val
    return None


def _codex_classify_failure(returncode: int | None, text: str) -> dict:
    """kind: None (not a failure) | auth | quota | throttle | infra | other. Only a non-zero
    exit is classified: a successful run may MENTION "rate limit" while doing its work.
    Order matters: auth beats quota beats throttle (a quota error can also say 429)."""
    if returncode == 0:
        return {"kind": None, "retry_after_s": None}
    if _CODEX_AUTH_PAT.search(text):
        kind = "auth"
    elif _CODEX_QUOTA_PAT.search(text):
        kind = "quota"
    elif _CODEX_THROTTLE_PAT.search(text):
        kind = "throttle"
    elif _CODEX_INFRA_PAT.search(text):
        kind = "infra"
    else:
        kind = "other"
    return {"kind": kind, "retry_after_s": _codex_retry_hint(text) if kind == "throttle" else None}


_CODEX_OWN_ERROR_TYPES = frozenset({"error", "turn.failed", "thread.error", "stream_error"})


def _codex_own_error_text(stdout_text: str) -> str:
    """Only what Codex ITSELF reports: its `error` / `turn.failed` JSONL events and any line
    that is not a JSON event (stderr of the codex binary). Never command output
    (`command_execution`) or agent messages: a `gh` "not logged in" or a curl "401" inside the
    run must not look like a Codex auth failure."""
    keep: list[str] = []
    for line in stdout_text.splitlines():
        t = line.strip()
        if not t:
            continue
        if t.startswith("{"):
            try:
                ev = json.loads(t)
            except ValueError:
                keep.append(t)  # a broken line is not an event: treat as stderr text
                continue
            if isinstance(ev, dict) and ev.get("type") in _CODEX_OWN_ERROR_TYPES:
                keep.append(json.dumps({k: v for k, v in ev.items() if k != "type"}))
            continue  # every other event (items, messages, usage) is the agent's work
        keep.append(t)
    return "\n".join(keep)


CODEX_AUTH_MESSAGE = (
    "el login de Codex ya no es válido (refresh_token_reused / 401): ejecuta `codex login` en una terminal "
    "y relanza. Mientras tanto no se admiten jobs nuevos; se reanuda solo cuando auth.json cambie."
)


async def _run_codex_job(
    task: str, model: str, effort: str, workdir_abs: str, sandbox: str,
    timeout_s: int, on_proc=None, pass_fds: tuple = (), job_id: str | None = None,
    on_activity=None,
) -> dict:
    """Run one `codex exec` to completion (already-validated args). `on_proc(proc)` is
    called right after spawn so a job manager can kill the process group on cancel.
    Each run gets its own SQLITE_HOME under the state dir (the shared login stays in
    CODEX_HOME) to avoid SQLite contention between parallel agents."""
    sqlite_home = ""
    try:
        sqlite_home = str(enforce_isolation(_codex_state_dir() / "sqlite" / (job_id or f"run-{uuid.uuid4().hex[:12]}")))
        os.makedirs(sqlite_home, mode=0o700, exist_ok=True)
    except OSError as e:
        return {"success": False, "error": f"no se pudo crear el CODEX_SQLITE_HOME del job: {redacted_exception(e)}",
                "failure_kind": "infra"}
    try:
        # After the isolation checks above (IsolationViolation must come first), before any spawn.
        real = os.path.realpath(workdir_abs)
        werr = _codex_workdir_error(real) if os.path.isdir(real) else {"success": False, "error": "workdir no existe"}
        if werr is None and real != workdir_abs:
            werr = {"success": False, "error": "workdir changed since submit"}
        if werr is not None:
            werr.setdefault("failure_kind", "workdir_forbidden")
            return werr
        return await _run_codex_core(task, model, effort, workdir_abs, sandbox, timeout_s,
                                     on_proc, pass_fds, sqlite_home, on_activity)
    finally:
        shutil.rmtree(sqlite_home, ignore_errors=True)


async def _run_codex_core(
    task, model, effort, workdir_abs, sandbox, timeout_s, on_proc, pass_fds, sqlite_home, on_activity,
) -> dict:
    # The CLI writes its final message to the private directory for this run.
    out_file = os.path.join(sqlite_home, "last-message.txt")
    cmd = _codex_cmd(model, workdir_abs, sandbox, out_file, "-", effort, sqlite_home)
    t0 = time.time()
    child_env = delegate_policy.child_env(_child_env(("CODEX_HOME",)), pathlib.Path(sqlite_home).name)
    child_env["CODEX_SQLITE_HOME"] = sqlite_home
    try:
        with tempfile.TemporaryFile(dir=sqlite_home) as prompt_stdin:
            prompt_stdin.write(task.encode("utf-8"))
            prompt_stdin.seek(0)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=workdir_abs,
                stdin=prompt_stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,  # own process group -> kill the whole tree on timeout/cancel
                # Misma allowlist que run_bash. Codex se autentica con ~/.codex/auth.json, así
                # que le basta HOME + PATH; CODEX_HOME pasa explícito (un solo login compartido).
                # Que OPENAI_API_KEY quede fuera es deseado: el plan de ChatGPT es la única ruta.
                env=child_env,
                pass_fds=pass_fds,  # lock handles: held as long as the codex tree lives
            )
        if on_proc is not None:
            on_proc(proc, out_file)
    except FileNotFoundError:
        return {
            "success": False,
            "error": f"codex binary no encontrado ('{CODEX_BIN}'). Instala @openai/codex y loguéate con tu plan.",
        }

    progressed = False
    suffix = b""

    def observe(chunk):
        nonlocal progressed, suffix
        if not progressed:
            data = suffix + chunk
            progressed = bool(re.search(rb'"type"\s*:\s*"item\.(started|updated|completed)"', data))
            suffix = data[-128:]

    try:
        # Keep the progress flag even if the corresponding event ages out of the tail.
        stdout_data = await asyncio.wait_for(
            _drain_capped(proc.stdout, CODEX_STDOUT_CAP, on_activity, observe), timeout=timeout_s
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=CODEX_WAIT_AFTER_EOF_S)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass
    except asyncio.TimeoutError:
        _kill_process_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass
        _cleanup_file(out_file)
        return {
            "success": False,
            "error": f"codex timeout tras {timeout_s}s",
            "model": model,
            "effort": effort or "config-default",
            "elapsed_s": round(time.time() - t0, 1),
        }
    except BaseException:
        # ANY other failure — client cancel (CancelledError), broken pipe / OSError during
        # the drain, etc. — must still kill the codex process tree and remove the temp file.
        # Listing only Timeout/Cancelled left orphaned processes on an unexpected exception.
        _kill_process_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass
        _cleanup_file(out_file)
        raise

    stdout_text = (stdout_data or b"").decode("utf-8", "replace")
    elapsed = round(time.time() - t0, 1)
    m = _CODEX_SESSION_RE.search(stdout_text)
    session_id = m.group(1) if m else None
    base = {"model": model, "effort": effort or "config-default", "elapsed_s": elapsed}
    if session_id:
        base["session_id"] = session_id

    rc = proc.returncode
    if rc is None:
        # EOF but the process never reported an exit status: unknown is NOT success.
        _kill_process_group(proc)
        _cleanup_file(out_file)
        return {"success": False, "error": "codex no reportó código de salida (returncode desconocido)",
                "failure_kind": "infra", "exit_code": None, **base}

    # Errores conocidos del plan → mensaje claro. SOLO con exit no-cero: un run exitoso que
    # MENCIONE "rate limit" en su razonamiento no es una cuota agotada.
    if rc != 0:
        own = _codex_own_error_text(stdout_text)
        cls = _codex_classify_failure(rc, own)
        kind = cls["kind"]
        extra = {"failure_kind": kind, "exit_code": rc, "retry_after_s": cls["retry_after_s"],
                 "made_progress": progressed, **base}
        low = own.lower()
        if kind == "auth":
            _cleanup_file(out_file)
            return {"success": False, "error": CODEX_AUTH_MESSAGE, **extra}
        if kind == "quota":
            _cleanup_file(out_file)
            return {
                "success": False,
                "error": "límite del plan ChatGPT agotado (cuota semanal; mira used_percent en ~/.codex/sessions). Espera al reinicio de la ventana.",
                **extra,
            }
        if "not supported when using codex with a chatgpt account" in low:
            _cleanup_file(out_file)
            return {"success": False, "error": f"el plan ChatGPT no permite el modelo '{model}' vía Codex.",
                    **extra}

    final_message = ""
    try:
        final_message = _read_regular_under(sqlite_home, ("last-message.txt",), CODEX_STDOUT_CAP)
        final_message = final_message.decode("utf-8", "replace").strip()
    except OSError:
        pass
    finally:
        _cleanup_file(out_file)

    # Any non-zero exit is a failure — even if Codex wrote a partial final message before
    # dying. The partial is returned as diagnostic, not passed off as a successful result.
    if rc != 0:
        err = (f"codex throttled (429) con código {rc}" if kind == "throttle"
               else f"codex salió con código {rc}")
        out = {
            "success": False,
            "error": err,
            "final_response": final_message or None,
            **extra,
        }
        return out

    final_message = final_message or _codex_text_from_events(stdout_text)
    if not final_message:
        return {"success": False, "error": "codex_missing_final_message",
                "failure_kind": "infra", "exit_code": 0, **base}
    out = {
        "success": True,
        "model": model,
        "effort": effort or "config-default",
        "final_response": final_message,
        "elapsed_s": elapsed,
        "workdir": workdir_abs,
        "auth": "chatgpt-plan",
        "exit_code": 0,
    }
    if session_id:
        out["session_id"] = session_id
    return out


def _codex_text_from_events(stdout_text: str) -> str:
    """Use the last completed agent message when the CLI output file is empty."""
    for line in reversed(stdout_text.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            message = item.get("text")
            if isinstance(message, str) and message.strip():
                return message.strip()
    return ""


def _cleanup_file(path: str) -> None:
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


# ────────────────────────────────────────────────────────────────────────────────
# Codex job manager: submit / poll / cancel
#
# delegate_to_codex blocks until Codex finishes. For many parallel Codex runs the
# orchestrator needs to launch them, keep working and collect results later:
#   submit_codex(tasks) -> job ids immediately · poll_codex(ids) · cancel_codex(id)
# Jobs run on the server's event loop through _run_codex_job. A bounded FIFO queue and
# Account and project caps apply. Each checkout allows one writer or multiple
# CLI-sandboxed read-only jobs.
# State lives in memory and is mirrored to a small JSON file so that after a server
# restart jobs that were queued/running are reported as `lost`, never forgotten.
# ────────────────────────────────────────────────────────────────────────────────
CODEX_MAX_CONCURRENT = int(os.getenv("DELEGATE_CODEX_MAX_CONCURRENT", "8"))
CODEX_MAX_QUEUE = int(os.getenv("DELEGATE_CODEX_MAX_QUEUE", "32"))  # waiting (not running) jobs
CODEX_MAX_TIMEOUT_S = 7200
CODEX_JOBS_KEEP = 200  # finished jobs kept in memory / on disk
CODEX_POLL_WORDS = 120
CODEX_POLL_CHARS = 900
_CODEX_POLL_FULL_WORDS = 300
_CODEX_POLL_FULL_CHARS = 4000
_CODEX_FULL_ERROR_STATUSES = frozenset({"failed", "timeout", "lost", "auth_failed"})
CODEX_WATCHDOG_GRACE_S = 15.0
CODEX_LOCK_WAIT_S = float(os.getenv("DELEGATE_CODEX_LOCK_WAIT_S", "600"))  # delegate_to_codex only
# Private state dir (0700): per-server job files, slot locks, workdir locks.
# Optional explicit override; otherwise resolve the environment on each call.
CODEX_STATE_DIR: str | None = None
CODEX_SESSIONS_DIR = enforce_isolation(os.getenv("DELEGATE_CODEX_SESSIONS_DIR") or os.path.expanduser("~/.codex/sessions"))
CODEX_QUOTA_WARN = float(os.getenv("DELEGATE_CODEX_QUOTA_WARN", "65"))
CODEX_QUOTA_DOWNGRADE = float(os.getenv("DELEGATE_CODEX_QUOTA_DOWNGRADE_PCT", "70"))
CODEX_MAX_PER_PROJECT = int(os.getenv("DELEGATE_CODEX_MAX_PER_PROJECT", "6"))  # project = git common dir
# Token-spend guards (measured 2026-12: medium = 2x tokens/session vs low, xhigh/max = 3-5x).
CODEX_ALLOW_XHIGH = os.getenv("DELEGATE_CODEX_ALLOW_XHIGH", "0").lower() in ("1", "true", "yes")
CODEX_MEDIUP_PER_HOUR = min(int(os.getenv("DELEGATE_CODEX_MEDIUP_PER_HOUR", "20")), 1000)  # < 0 = unlimited; cap 1000 (stored timestamps)
CODEX_STAGGER_S = float(os.getenv("DELEGATE_CODEX_STAGGER_S", "2.5"))  # min gap between launches, account-wide
CODEX_MAX_RETRIES = 3  # per job, throttle only
CODEX_BACKOFF_S = (5, 10, 20, 40, 60)  # used when the server gives no retry hint
CODEX_ADAPT_THROTTLES = 3  # this many throttles ...
CODEX_ADAPT_WINDOW_S = 300  # ... within this window ...
CODEX_ADAPT_HOLD_S = 600  # ... halve admission for this long
CODEX_WAIT_AFTER_EOF_S = 10.0  # grace for the exit status after stdout EOF
CODEX_AUTH_FILE = os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "auth.json")
# Quota never blocks by default (the plan resets on its own); refusal only if this env is set.
CODEX_QUOTA_REFUSE = (float(os.environ["DELEGATE_CODEX_QUOTA_REFUSE_PCT"])
                      if os.getenv("DELEGATE_CODEX_QUOTA_REFUSE_PCT") else None)
_CODEX_TERMINAL = frozenset({"done", "failed", "cancelled", "timeout", "lost", "killed_on_restart",
                             "auth_failed"})
_CODEX_SECRET_FREE_FIELDS = (
    "id", "status", "model", "effort", "why", "tag", "workdir", "sandbox", "timeout_s", "task_preview",
    "submitted_at", "started_at", "finished_at", "pid", "error", "final_response",
    "out_file", "pstart", "project", "root", "queue_reason", "retry_count", "retry_at",
    "not_before", "last_activity", "exit_code", "session_id", "failure_kind", "policy_warning",
) + METADATA_FIELDS

_codex_jobs: dict[str, dict] = {}
_codex_queue: deque = deque()
# id -> {"task", "proc", "atask", "locks"}
_codex_rt: dict[str, dict] = {}
_codex_loaded = False
_codex_sid = f"{os.getpid()}-{uuid.uuid4().hex[:6]}"
_codex_owner_fh = None  # flock held for the life of this server: "this session is alive"
_codex_ticker: "asyncio.Task | None" = None
_codex_hooks_installed = False


def _codex_state_base() -> pathlib.Path:
    return pathlib.Path(enforce_isolation(CODEX_STATE_DIR or os.getenv("DELEGATE_CODEX_STATE_DIR")
                        or os.path.expanduser("~/.codex-jobs")))


def _codex_state_dir() -> pathlib.Path:
    d = _codex_state_base()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"state dir {d} is a symlink or not a directory")
    if st.st_uid != os.getuid():
        raise OSError(f"state dir {d} is not owned by this user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)  # raises if we cannot: refuse a dir others could write
    return d


def _codex_state_file() -> str:
    return str(_codex_state_dir() / f"jobs.{_codex_sid}.json")


def _truncate_words(text: str | None, limit: int = CODEX_POLL_WORDS,
                    char_limit: int = CODEX_POLL_CHARS) -> str | None:
    if not text:
        return text
    words = text.split()
    if len(words) > limit:
        text = " ".join(words[:limit]) + f" … [truncated, {len(words)} words total]"
    if len(text) > char_limit:
        text = text[:char_limit] + f" … [truncated, {len(text)} chars total]"
    return text


def _codex_failure_text(text: str | None) -> str | None:
    suffix = " [trunc]"
    if text and len(text) > _CODEX_POLL_FULL_CHARS:
        return text[:_CODEX_POLL_FULL_CHARS - len(suffix)] + suffix
    return text


def _codex_error(j: dict) -> str | None:
    error = j.get("error")
    return _codex_failure_text(error) if j["status"] in _CODEX_FULL_ERROR_STATUSES else error


def _codex_response(j: dict, full: bool = False) -> str | None:
    text = j.get("final_response")
    if j["status"] in _CODEX_FULL_ERROR_STATUSES:
        return _codex_failure_text(text)
    if full:
        if j.get("_loaded_snapshot"):
            return text  # snapshots already use the full poll limits
        return _truncate_words(text, _CODEX_POLL_FULL_WORDS, _CODEX_POLL_FULL_CHARS)
    return _truncate_words(text)


# ── process inspection (pid-reuse safe: never act on a pid alone) ───────────────────
def _ps_field(pid: int, field: str) -> str:
    try:
        r = subprocess.run(["ps", "-o", f"{field}=", "-p", str(int(pid))],
                           capture_output=True, text=True, timeout=5,
                           env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"})
        return " ".join(r.stdout.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def _codex_killpg(pid: int | None) -> None:
    if not pid or pid <= 1:
        return
    try:
        os.killpg(pid, signal.SIGKILL)  # pgid == pid (start_new_session); a reused non-leader pid -> ESRCH
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _codex_kill_all() -> None:
    """Kill every codex group this server started. Safe to call from a signal handler/atexit."""
    for jid, rt in list(_codex_rt.items()):
        proc = rt.get("proc")
        if proc is not None and proc.returncode is None:
            _codex_killpg(proc.pid)
            out = _codex_jobs.get(jid, {}).get("out_file")
            if out:
                _cleanup_file(out)


def _codex_install_shutdown_hooks() -> None:
    global _codex_hooks_installed
    if _codex_hooks_installed:
        return
    _codex_hooks_installed = True
    atexit.register(_codex_kill_all)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev = signal.getsignal(sig)

            def handler(signum, frame, _prev=prev):
                _codex_kill_all()
                if callable(_prev):
                    return _prev(signum, frame)
                if _prev == signal.SIG_IGN:
                    return None
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)

            signal.signal(sig, handler)
        except (ValueError, OSError):  # not the main thread
            pass


# ── cross-process locks (flock: the kernel frees them if the holder dies) ─────────────
def _flock_open(path: pathlib.Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "a+")


def _flock_try(path: pathlib.Path, mode: int = fcntl.LOCK_EX):
    # O_NOFOLLOW: a symlink planted as a lock/state file is refused, never followed.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    fh = os.fdopen(fd, "a+")
    try:
        fcntl.flock(fh, mode | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


class CodexLockError(RuntimeError):
    """Lock / shared-state storage unusable or caps invalid. Callers FAIL CLOSED: a job that
    cannot take its slot must not run (returning "no locks" would mean unlimited codex)."""


def _codex_caps() -> tuple[int, int]:
    g, p = CODEX_MAX_CONCURRENT, CODEX_MAX_PER_PROJECT
    if g <= 0 or p <= 0:
        raise CodexLockError(
            f"DELEGATE_CODEX_MAX_CONCURRENT ({g}) y DELEGATE_CODEX_MAX_PER_PROJECT ({p}) deben ser > 0")
    if p > g:
        raise CodexLockError(
            f"DELEGATE_CODEX_MAX_PER_PROJECT ({p}) no puede superar DELEGATE_CODEX_MAX_CONCURRENT ({g})")
    return g, p


def _codex_state_dir_safe() -> pathlib.Path:
    try:
        return _codex_state_dir()
    except OSError as e:
        raise CodexLockError(f"almacén de estado de Codex no disponible: {redacted_exception(e)}") from e


def _codex_identity_fs(real: str) -> tuple[str, str]:
    """Filesystem fallback of `git rev-parse --git-common-dir/--show-toplevel` (git missing,
    unsafe-directory, or a bare .git stub). (project, root); no repo -> (real, real)."""
    cur = real
    while True:
        g = os.path.join(cur, ".git")
        if os.path.isdir(g):
            return os.path.realpath(g), cur
        if os.path.isfile(g):  # linked worktree / submodule: "gitdir: <path>"
            try:
                line = open(g, encoding="utf-8").read().strip()
                if line.startswith("gitdir:"):
                    gd = os.path.realpath(os.path.join(cur, line[len("gitdir:"):].strip()))
                    cdf = os.path.join(gd, "commondir")
                    if os.path.isfile(cdf):
                        gd = os.path.realpath(os.path.join(gd, open(cdf, encoding="utf-8").read().strip()))
                    return gd, cur
            except OSError:
                pass
            return os.path.realpath(g), cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return real, real
        cur = parent


def _codex_identity(workdir: str) -> tuple[str, str]:
    """(project, root). project = canonical git common dir: every linked worktree of one repo
    shares it, so they count toward ONE per-project cap. root = the checkout/worktree top
    level: the exclusion unit, so two subdirs of one checkout conflict."""
    real = os.path.realpath(workdir)
    try:
        r = subprocess.run(
            ["git", "-C", real, "rev-parse", "--git-common-dir", "--show-toplevel"],
            capture_output=True, text=True, timeout=5,
            env={"LC_ALL": "C", "HOME": os.path.expanduser("~"),
                 "PATH": os.environ.get("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")},
        )
        lines = r.stdout.splitlines()
        if r.returncode == 0 and len(lines) >= 2:
            return os.path.realpath(os.path.join(real, lines[0])), os.path.realpath(lines[1])
    except (OSError, subprocess.SubprocessError):
        pass
    return _codex_identity_fs(real)


def _codex_project(workdir: str) -> str:
    return _codex_identity(workdir)[0]


# ── shared account state (flock-guarded JSON in the state dir) ─────────────────────────
# cooldown {not_before}, throttles [ts], adaptive {until, eff_global}, auth_failed {at},
# last_launch. One file for ALL servers: a 429 seen by any of them slows all of them.
def _read_nofollow(path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        return f.read()


def _write_json_atomic(path, data) -> None:
    """tmp file created O_EXCL|O_NOFOLLOW (never through a symlink), then atomic replace."""
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _quarantine(path) -> None:
    try:
        os.replace(path, f"{path}.bad-{int(time.time())}")
    except OSError:
        pass


def _num(v, hi: float | None = None) -> float | None:
    """A finite non-negative number (bool is not a number here), clamped to `hi`; else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    if v != v or v in (float("inf"), float("-inf")) or v < 0:
        return None
    return min(v, hi) if hi is not None else v


_CODEX_JOB_STATUSES = frozenset({"queued", "running"}) | _CODEX_TERMINAL
_CODEX_JOB_STR_FIELDS = ("model", "effort", "why", "tag", "workdir", "sandbox", "task_preview", "error", "out_file",
                         "pstart", "project", "root", "queue_reason", "session_id", "failure_kind", "policy_warning")
_CODEX_JOB_NUM_FIELDS = ("timeout_s", "submitted_at", "started_at", "finished_at", "retry_at",
                         "not_before", "last_activity")


def _codex_sanitize_job(jid, j) -> dict | None:
    """Validate one job read from a state file (another server's, or a dead one's). Anything
    with the wrong type is dropped field by field; a job without a usable id/status is None."""
    if not isinstance(jid, str) or not isinstance(j, dict):
        return None
    st = j.get("status")
    if not isinstance(st, str) or st not in _CODEX_JOB_STATUSES:
        return None
    out: dict = {"id": jid, "status": j["status"]}
    for k in _CODEX_JOB_STR_FIELDS:
        v = j.get(k)
        out[k] = v if isinstance(v, str) else None
    for k in _CODEX_JOB_NUM_FIELDS:
        out[k] = _num(j.get(k))
    pid = j.get("pid")
    out["pid"] = pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 else None
    ec = j.get("exit_code")
    out["exit_code"] = ec if isinstance(ec, int) and not isinstance(ec, bool) else None
    rc = j.get("retry_count")
    out["retry_count"] = rc if isinstance(rc, int) and not isinstance(rc, bool) and rc >= 0 else 0
    fr = j.get("final_response")
    out["final_response"] = fr if isinstance(fr, str) else None
    out.update(sanitize_metadata(j))
    out["_loaded_snapshot"] = True
    return out


def _codex_sanitize_shared(d: dict, now: float) -> tuple[dict, bool]:
    """(clean, was_malformed). Timestamps are clamped to now+1h so a bogus far-future value
    cannot freeze admission or launches."""
    clean: dict = {}
    bad = False
    hi = now + 3600
    cd = d.get("cooldown")
    if cd is not None:
        nb = _num(cd.get("not_before"), hi) if isinstance(cd, dict) else None
        if nb is None:
            bad = True
        else:
            clean["cooldown"] = {"not_before": nb, "reason": "throttle", "at": _num(cd.get("at")) or 0.0}
    th = d.get("throttles")
    if th is not None:
        if isinstance(th, list):
            ok = [t for t in (_num(x, now) for x in th) if t is not None]
            bad = bad or len(ok) != len(th)
            clean["throttles"] = ok[-50:]
        else:
            bad = True
    ad = d.get("adaptive")
    if ad is not None:
        until = _num(ad.get("until"), now + CODEX_ADAPT_HOLD_S) if isinstance(ad, dict) else None
        if until is None:
            bad = True
        else:
            clean["adaptive"] = {"since": _num(ad.get("since")) or 0.0, "until": until,
                                 "reason": ad.get("reason") if isinstance(ad.get("reason"), str) else ""}
    af = d.get("auth_failed")
    if af is not None:
        at = _num(af.get("at"), hi) if isinstance(af, dict) else None
        if at is None:
            bad = True
        else:
            clean["auth_failed"] = {"at": at, "by": af.get("by") if isinstance(af.get("by"), str) else ""}
    mu = d.get("mediup")
    if mu is not None:
        if isinstance(mu, list):
            ok = [t for t in (_num(x, now) for x in mu) if t is not None and now - t < 3600]
            clean["mediup"] = ok[-1000:]
        else:
            bad = True
    ll = d.get("last_launch")
    if ll is not None:
        v = _num(ll, now + 60)
        if v is None:
            bad = True
        else:
            clean["last_launch"] = v
    return clean, bad


def _codex_budget_tombstone() -> dict:
    """Exhausted medium+ budget for the next hour (used when shared.json had to be quarantined)."""
    return {"mediup": [time.time()] * 1000}


def _codex_shared_read() -> dict:
    base = _codex_state_dir_safe()
    path = base / "shared.json"
    try:
        raw = _read_nofollow(path)
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise CodexLockError(f"estado compartido de Codex ilegible: {redacted_exception(e)}") from e
    try:
        d = json.loads(raw)
    except ValueError:
        d = None
    if not isinstance(d, dict):
        logging.getLogger(__name__).warning("codex shared.json malformed; quarantined")
        _quarantine(path)
        clean = _codex_budget_tombstone()  # fail closed: the medium+ budget must not reset to full
        try:
            _write_json_atomic(path, clean)
        except OSError:
            pass
        return clean
    clean, bad = _codex_sanitize_shared(d, time.time())
    if bad:
        logging.getLogger(__name__).warning("codex shared.json had malformed fields; quarantined")
        _quarantine(path)
        clean.update(_codex_budget_tombstone())
        try:
            _write_json_atomic(path, clean)  # keep the valid part for every other server
        except OSError:
            pass
    return clean


def _codex_shared_update(fn):
    """Read-modify-write shared.json under an exclusive flock; returns fn(state)'s result."""
    base = _codex_state_dir_safe()
    try:
        fh = _flock_open(base / "shared.lock")
    except OSError as e:
        raise CodexLockError(f"lock del estado compartido no disponible: {redacted_exception(e)}") from e
    try:
        deadline = time.time() + 5
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    raise CodexLockError("timeout tomando el lock del estado compartido de Codex")
                time.sleep(0.005)
        st = _codex_shared_read()
        res = fn(st)
        _write_json_atomic(base / "shared.json", st)
        return res
    except OSError as e:
        raise CodexLockError(f"no se pudo escribir el estado compartido de Codex: {redacted_exception(e)}") from e
    finally:
        fh.close()


def _codex_gate() -> dict:
    """Account-wide admission state: ok | cooldown | auth_failed, plus the effective caps
    (halved while the adaptive window is active). Raises CodexLockError on bad caps/storage."""
    g, p = _codex_caps()
    st = _codex_shared_read()
    now = time.time()
    out = {"state": "ok", "message": None, "not_before": None, "cooldown_s_left": 0.0,
           "adaptive": False, "adaptive_until": None, "eff_global": g, "eff_project": p}
    af = st.get("auth_failed")
    if isinstance(af, dict):
        try:
            relogged = os.path.getmtime(CODEX_AUTH_FILE) > float(af.get("at", 0))
        except OSError:
            relogged = False
        if relogged:  # `codex login` rewrote auth.json after the failure
            _codex_shared_update(lambda s: s.pop("auth_failed", None))
        else:
            out.update(state="auth_failed", message=CODEX_AUTH_MESSAGE)
    ad = st.get("adaptive")
    if isinstance(ad, dict) and float(ad.get("until", 0)) > now:
        out["adaptive"], out["adaptive_until"] = True, float(ad["until"])
        out["eff_global"] = max(1, -(-g // 2))
        out["eff_project"] = min(max(1, -(-p // 2)), out["eff_global"])
    cd = st.get("cooldown")
    if out["state"] == "ok" and isinstance(cd, dict) and float(cd.get("not_before", 0)) > now:
        nb = float(cd["not_before"])
        out.update(state="cooldown", not_before=nb, cooldown_s_left=round(nb - now, 1),
                   message=f"cooldown de la cuenta por throttling (429): {nb - now:.0f}s")
    return out


def _codex_note_throttle(res: dict, j: dict) -> float | None:
    """Record a throttle (429) in the shared state: account-wide cooldown (server hint if any,
    else 5/10/20/40/60 s backoff with jitter) and the adaptive cap (3 throttles in 5 min ->
    admission halved for 10 min). Returns the delay if THIS job may retry, else None."""
    now = time.time()
    retries = int(j.get("retry_count") or 0)
    hint = res.get("retry_after_s")
    if hint:
        delay = float(hint) * random.uniform(1.0, 1.2)
    else:
        delay = CODEX_BACKOFF_S[min(retries, len(CODEX_BACKOFF_S) - 1)] * random.uniform(0.8, 1.2)
    g, _p = _codex_caps()

    def upd(st: dict) -> None:
        cd = st.get("cooldown") if isinstance(st.get("cooldown"), dict) else {}
        st["cooldown"] = {"not_before": max(float(cd.get("not_before", 0)), now + delay),
                          "reason": "throttle", "at": now}
        th = [t for t in st.get("throttles", []) if now - float(t) < CODEX_ADAPT_WINDOW_S] + [now]
        st["throttles"] = th
        ad = st.get("adaptive")
        if len(th) >= CODEX_ADAPT_THROTTLES and not (isinstance(ad, dict) and float(ad.get("until", 0)) > now):
            st["adaptive"] = {"since": now, "until": now + CODEX_ADAPT_HOLD_S,
                              "eff_global": max(1, -(-g // 2)),
                              "reason": f"{len(th)} throttles in {CODEX_ADAPT_WINDOW_S}s"}

    _codex_shared_update(upd)
    return delay if retries < CODEX_MAX_RETRIES else None


def _codex_mark_auth_failed() -> None:
    now = time.time()
    _codex_shared_update(lambda st: st.__setitem__("auth_failed", {"at": now, "by": _codex_sid}))


async def _codex_stagger() -> None:
    """Space launches by CODEX_STAGGER_S across ALL servers (shared last_launch)."""
    if CODEX_STAGGER_S <= 0:
        return
    now = time.time()

    def upd(st: dict) -> float:
        start = max(now, float(st.get("last_launch", 0)) + CODEX_STAGGER_S)
        st["last_launch"] = start
        return start

    start = _codex_shared_update(upd)
    if start > now:
        await asyncio.sleep(start - now)


def _codex_account_view() -> dict:
    try:
        g = _codex_gate()
    except CodexLockError as e:
        return {"state": "storage_error", "error": redacted_exception(e)}
    out = {"state": g["state"], "effective_max_concurrent": g["eff_global"],
           "effective_max_per_project": g["eff_project"]}
    if g["message"]:
        out["message"] = g["message"]
    if g["state"] == "cooldown":
        out["cooldown_s_left"] = g["cooldown_s_left"]
    if g["adaptive"]:
        out["adaptive_until"] = g["adaptive_until"]
    return out


def _codex_try_locks(workdir: str, ident: tuple[str, str] | None = None,
                     gate: dict | None = None, *, read_only: bool = False) -> list | None:
    """Non-blocking: the checkout-root lock + one per-project slot + one global slot (both
    within the EFFECTIVE caps). None = not available now (or the account gate is closed).
    Raises CodexLockError when storage or caps are broken: callers fail closed. The handles
    are passed to the codex child (pass_fds) so the locks live as long as the child does,
    even if this server is SIGKILLed."""
    _codex_caps()
    gate = gate or _codex_gate()
    if gate["state"] != "ok":
        return None
    project, root = ident or _codex_identity(workdir)
    held: list = []
    try:
        base = _codex_state_dir()
        slots = enforce_isolation(base / "slots")
        slots.mkdir(mode=0o700, exist_ok=True)
        enforce_isolation(base / "wd").mkdir(mode=0o700, exist_ok=True)
        proj_dir = enforce_isolation(slots / f"proj-{hashlib.sha1(project.encode()).hexdigest()}")
        proj_dir.mkdir(mode=0o700, exist_ok=True)
        checkout_lock = base / "wd" / f"{hashlib.sha1(root.encode()).hexdigest()}.lock"
        wd = _flock_try(checkout_lock, fcntl.LOCK_SH) if read_only else _flock_try(checkout_lock)
        if wd is None:
            return None
        held.append(wd)
        for d, n in ((proj_dir, gate["eff_project"]), (slots, gate["eff_global"])):
            for i in range(n):
                slot = _flock_try(d / f"slot-{i}")
                if slot is not None:
                    held.append(slot)
                    break
            else:
                _codex_release(held)
                return None
    except OSError as e:
        _codex_release(held)
        raise CodexLockError(f"almacén de locks de Codex no disponible: {redacted_exception(e)}") from e
    return held


def _codex_release(locks: list | None) -> None:
    # close only: LOCK_UN would drop the lock for the child that shares the open file description
    for fh in locks or []:
        try:
            fh.close()
        except OSError:
            pass


# ── weekly quota (reads the rate_limits Codex itself logs in ~/.codex/sessions) ───────
@lru_cache(maxsize=16)
def _codex_quota_windows(path: pathlib.Path, stamp: tuple) -> tuple:
    with path.open("rb") as file:
        file.seek(0, 2)
        file.seek(max(0, file.tell() - 262144))
        lines = file.read(262144).decode("utf-8", "replace").splitlines()
    windows = []
    for line in reversed(lines):
        if '"used_percent"' not in line:
            continue
        try:
            limits = json.loads(line)["payload"]["rate_limits"]
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(limits, dict):
            continue
        for key in ("primary", "secondary"):
            window = limits.get(key)
            if not isinstance(window, dict):
                continue
            minutes, percent, resets = (window.get(k) for k in ("window_minutes", "used_percent", "resets_at"))
            if isinstance(minutes, (int, float)) and minutes >= 7 * 24 * 60 and isinstance(percent, (int, float)):
                windows.append((resets if isinstance(resets, (int, float)) else None, float(percent)))
    return tuple(windows)


def _codex_weekly_used_percent() -> float | None:
    """Latest weekly used_percent still inside its window."""
    root = pathlib.Path(enforce_isolation(CODEX_SESSIONS_DIR))
    now = time.time()
    files = []
    try:
        for y in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True)[:2]:
            for m in sorted((p for p in y.iterdir() if p.is_dir()), reverse=True)[:2]:
                for d in sorted((p for p in m.iterdir() if p.is_dir()), reverse=True)[:3]:
                    for path in d.glob("*.jsonl"):
                        try:
                            info = path.stat()
                        except OSError:
                            continue
                        files.append((info.st_mtime_ns, path, info))
    except OSError:
        return None
    for _, path, info in sorted(files, reverse=True)[:8]:
        try:
            for resets, percent in _codex_quota_windows(
                    path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
                if resets is None or resets >= now:
                    return percent
        except OSError:
            continue
    return None


def _codex_quota_gate(allow_over_quota: bool) -> tuple[dict | None, str | None, bool]:
    pct = _codex_weekly_used_percent()
    if pct is None:
        return None, None, False
    if CODEX_QUOTA_REFUSE is not None and pct > CODEX_QUOTA_REFUSE and not allow_over_quota:
        return {
            "success": False, "quota_used_percent": pct,
            "error": (f"cuota semanal de Codex al {pct:g}% (> {CODEX_QUOTA_REFUSE:g}%): no se lanza nada. "
                      "Pasa allow_over_quota=true para forzarlo."),
        }, None, False
    warning = None
    if pct > CODEX_QUOTA_WARN:
        warning = f"cuota semanal de Codex al {pct:g}% (aviso > {CODEX_QUOTA_WARN:g}%)"
    return None, warning, pct >= CODEX_QUOTA_DOWNGRADE and not allow_over_quota


def _codex_xhigh_policy(effort: str, label: str) -> tuple[str, str | None]:
    """max/xhigh need DELEGATE_CODEX_ALLOW_XHIGH=1; otherwise they run as 'high' (job not failed)."""
    if effort in ("xhigh", "max") and not CODEX_ALLOW_XHIGH:
        return "high", (f"{label}: effort {effort!r} reducido a 'high' "
                        "(DELEGATE_CODEX_ALLOW_XHIGH=1 lo permite)")
    return effort, None


def _codex_mediup_take() -> bool:
    """Take one slot of the account-wide hourly medium-or-higher budget (shared.json, all servers)."""
    limit = CODEX_MEDIUP_PER_HOUR
    if limit < 0:
        return True

    def upd(st: dict) -> bool:
        now = time.time()
        used = [t for t in st.get("mediup", []) if now - float(t) < 3600]
        ok = len(used) < limit
        if ok:
            used.append(now)
        st["mediup"] = used
        return ok

    return bool(_codex_shared_update(upd))


def _codex_launch_policy(effort: str, allow_over_quota: bool, label: str, *,
                         take_budget: bool = True) -> tuple[str, list[str]]:
    """Re-applied right before a job launches (not only at submit): xhigh/max cap, weekly quota
    (>= threshold; missing telemetry counts as unknown and is NOT unrestricted), and the shared
    hourly budget for medium-or-higher jobs. Always downgrades, never refuses."""
    warns: list[str] = []
    effort, w = _codex_xhigh_policy(effort, label)
    if w:
        warns.append(w)
    if effort != "low" and not allow_over_quota:
        pct = _codex_weekly_used_percent()
        if pct is None:
            warns.append(f"{label}: effort {effort!r} reducido a 'low': cuota semanal de Codex desconocida "
                         "(sin telemetría); allow_over_quota=true lo permite")
            effort = "low"
        elif pct >= CODEX_QUOTA_DOWNGRADE:
            warns.append(_codex_downgrade_warning(None, label, effort))
            effort = "low"
    if effort != "low" and take_budget:
        try:
            ok = _codex_mediup_take()
        except Exception as e:  # noqa: BLE001 - unreadable state must lower effort, never fail the job
            logging.getLogger(__name__).warning("codex medium+ budget unavailable: %s", redacted_exception(e))
            ok = False
        if not ok:
            warns.append(f"{label}: effort {effort!r} reducido a 'low': presupuesto horario de jobs medium+ "
                         f"agotado (DELEGATE_CODEX_MEDIUP_PER_HOUR={CODEX_MEDIUP_PER_HOUR})")
            effort = "low"
    return effort, warns


def _codex_downgrade_warning(warning: str | None, job: str, effort: str) -> str:
    detail = f"{job}: effort {effort!r} reducido a 'low' por cuota semanal"
    return f"{warning}; {detail}" if warning else detail


# ── state: one file per server process ────────────────────────────────────────────────
_codex_saved_snapshot: tuple | None = None

def _codex_save() -> bool:
    """Mirror changed jobs to the private snapshot, atomically."""
    global _codex_saved_snapshot
    for jid, j in list(_codex_jobs.items()):
        if not _codex_rt.get(jid, {}).get("locks"):
            dispatch_log.finished("codex", j, _LOG_PATH, _LOG_MAX_BYTES)
    try:
        finished = [j for j in _codex_jobs.values() if j["status"] in _CODEX_TERMINAL]
        finished.sort(key=lambda j: j.get("finished_at") or 0)
        for j in finished[:-CODEX_JOBS_KEEP]:
            _codex_jobs.pop(j["id"], None)
            _codex_rt.pop(j["id"], None)
        for j in _codex_jobs.values():
            j.update(job_metadata(j, lambda text: _codex_response(j)))
            if j["status"] in _CODEX_FULL_ERROR_STATUSES:
                j["error"] = _codex_error(j)
                j["final_response"] = _codex_response(j, full=True)
        data = {
            "v": 2,
            "server": {"sid": _codex_sid, "pid": os.getpid(), "saved_at": time.time(),
                       "caps": {"global": CODEX_MAX_CONCURRENT, "project": CODEX_MAX_PER_PROJECT}},
            "jobs": {
                jid: {k: (_codex_response(j, full=True) if k == "final_response" else j.get(k))
                      for k in _CODEX_SECRET_FREE_FIELDS}
                for jid, j in _codex_jobs.items()
            },
        }
        path = _codex_state_file()
        snapshot = (path, data["server"]["caps"], data["jobs"])
        if snapshot != _codex_saved_snapshot or not os.path.exists(path):
            _write_json_atomic(path, data)
            _codex_saved_snapshot = snapshot
        for job in _codex_jobs.values():
            job.pop("persist_error", None)
        return True
    except OSError as e:
        persist_failed(_codex_jobs, "codex", e)
        return False


def _codex_recover(j: dict) -> None:
    """A job left queued/running by a dead server. Kill its codex only if the pid is still
    the SAME process (start time + cmdline carrying our unique -o file); never on pid alone."""
    pid, out = j.get("pid"), j.get("out_file")
    j["finished_at"] = time.time()
    if not pid:
        j["status"], j["error"] = "lost", "server restarted while the job was queued"
        return
    same = bool(
        j.get("pstart") and out
        and _ps_field(pid, "lstart") == j["pstart"]
        and out in _ps_field(pid, "command")
    )
    if same:
        try:
            same = os.getpgid(pid) == pid
        except OSError:
            same = False
    if same:
        _codex_killpg(pid)
        if out:
            _cleanup_file(out)
        j["status"] = "killed_on_restart"
        j["error"] = f"server restarted while the job ran; orphan codex (pid {pid}) killed"
    else:
        j["status"] = "lost"
        j["error"] = "server restarted while the job was running; result unknown (codex no longer running)"


def _codex_split_state(prev: dict) -> tuple[dict, dict]:
    """(jobs, server_meta) from a per-server state file; v1 files were a bare jobs dict."""
    if prev.get("v") and isinstance(prev.get("jobs"), dict):
        return prev["jobs"], prev.get("server") if isinstance(prev.get("server"), dict) else {}
    return prev, {}


def _codex_ensure_loaded() -> bool:
    """First use after start: take our liveness lock, then adopt the job files of DEAD
    sessions only (their owner lock is free). Live sessions' files are never touched."""
    global _codex_loaded, _codex_owner_fh
    if _codex_loaded and _codex_owner_fh is not None and not _codex_owner_fh.closed:
        return True
    _codex_loaded = False
    try:
        base = _codex_state_dir()
        if _codex_owner_fh is not None:
            _codex_owner_fh.close()
        _codex_owner_fh = _flock_try(base / f"owner.{_codex_sid}.lock")
    except OSError as e:
        logging.getLogger(__name__).warning("codex owner lock unavailable: %s", redacted_exception(e))
        _codex_owner_fh = None
    if _codex_owner_fh is None:
        return False
    _codex_loaded = True
    for f in sorted(base.glob("jobs.*.json")):
        sid = f.name[len("jobs."):-len(".json")]
        if sid == _codex_sid:
            continue
        try:
            lk = _flock_try(base / f"owner.{sid}.lock")
        except OSError:
            continue
        if lk is None:
            continue  # owner alive: not ours to touch
        try:
            bad = False
            try:
                try:
                    prev = json.loads(_read_nofollow(f))
                except (OSError, ValueError):
                    prev = None
                if not isinstance(prev, dict):
                    bad = True
                else:
                    for jid, raw_j in _codex_split_state(prev)[0].items():
                        j = _codex_sanitize_job(jid, raw_j)
                        if j is None:
                            bad = True
                            continue
                        if jid in _codex_jobs:
                            continue
                        if j["status"] in ("queued", "running"):
                            _codex_recover(j)
                        else:
                            dispatch_log.mark_seen("codex", jid)
                        _codex_jobs[jid] = j
            except Exception as e:  # noqa: BLE001 - a bad file must never break this server
                logging.getLogger(__name__).warning("codex state file %s unusable: %s", f.name, redacted_exception(e))
                bad = True
            if _codex_save():
                if bad:
                    _quarantine(f)
                else:
                    try:
                        f.unlink()
                    except OSError:
                        pass
        finally:
            lk.close()
    try:  # per-job sqlite dirs a SIGKILLed server could not remove
        for d in (base / "sqlite").iterdir():
            if time.time() - d.stat().st_mtime > 86400:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass

    return True


def _codex_fail_queued(err: Exception) -> None:
    """Lock storage / caps broken: fail closed. Queued jobs end `failed`, nothing runs."""
    for jid in list(_codex_queue):
        j = _codex_jobs.get(jid)
        _codex_queue.remove(jid)
        if j is not None and j["status"] == "queued":
            j["status"], j["error"], j["failure_kind"] = "failed", redacted_exception(err), "infra"
            j["finished_at"] = time.time()
            if jid in _codex_rt:
                _codex_rt[jid]["task"] = ""


def _codex_start(jid: str, locks: list) -> None:
    j, rt = _codex_jobs[jid], _codex_rt[jid]
    j["status"] = "running"
    j["started_at"] = j["last_activity"] = time.time()
    j["queue_reason"] = None
    rt["locks"] = locks
    with delegate_policy.chain_scope(rt.get("chain_id") or delegate_policy.current_chain_id()):
        atask = asyncio.get_running_loop().create_task(_codex_runner(jid))
    rt["atask"] = atask
    # Unconditional finalization: a task cancelled BEFORE its coroutine ran never reaches the
    # runner's `finally`, so the job would stay `running` holding its locks forever.
    atask.add_done_callback(lambda _t, _jid=jid: _codex_on_done(_jid))


def _codex_on_done(jid: str) -> None:
    j, rt = _codex_jobs.get(jid), _codex_rt.get(jid)
    if j is None or rt is None:
        return
    leaked = rt.get("locks")
    if j["status"] != "running" and not leaked:
        return  # the runner finalized normally
    proc = rt.get("proc")
    if proc is not None and proc.returncode is None:
        _codex_killpg(proc.pid)
    if j["status"] == "running":
        j["status"], j["error"] = "cancelled", "cancelled before the runner started"
        j["finished_at"] = time.time()
        rt["task"] = ""
    rt["proc"] = None
    _codex_release(rt.pop("locks", None))
    _codex_pump()


def _codex_pump(from_ticker: bool = False) -> None:
    """Start queued jobs (FIFO) while the account gate is open, the effective caps allow and
    the cross-process locks (checkout root + project slot + global slot) can be taken. Jobs
    that cannot start stay queued with a `queue_reason`; the ticker retries because other
    servers release locks without telling us."""
    global _codex_ticker
    try:
        gate = _codex_gate()
    except CodexLockError as e:
        logging.getLogger(__name__).warning("codex admission closed: %s", redacted_exception(e))
        _codex_fail_queued(e)
        _codex_save()
        return
    now = time.time()
    running = [j for j in _codex_jobs.values() if j["status"] == "running"]
    n = len(running)
    for jid in list(_codex_queue):
        j = _codex_jobs.get(jid)
        if j is None or j["status"] != "queued":
            _codex_queue.remove(jid)
            continue
        if time.monotonic() >= _codex_rt.get(jid, {}).get("deadline", float("inf")):
            j.update(status="timeout", queue_reason=None, error="codex timeout in queue", finished_at=now)
            _codex_queue.remove(jid)
            _codex_rt[jid]["task"] = ""
            continue
        if gate["state"] == "auth_failed":
            j["queue_reason"] = "auth_failed"
            if now - (j.get("submitted_at") or now) > 120:
                j.update(status="failed", failure_kind="auth", error=CODEX_AUTH_MESSAGE, finished_at=now)
                _codex_queue.remove(jid)
                if jid in _codex_rt:
                    _codex_rt[jid]["task"] = ""
            continue
        if gate["state"] == "cooldown" or (j.get("not_before") or 0) > now:
            j["queue_reason"] = "throttle_cooldown"
            continue
        if n >= gate["eff_global"]:
            j["queue_reason"] = "adaptive_cap" if gate["adaptive"] else "global_cap"
            continue
        root = j.get("root") or j["workdir"]
        try:
            locks = _codex_try_locks(j["workdir"], (j.get("project") or j["workdir"], root), gate,
                                     **({"read_only": True} if j.get("sandbox") == "read-only" else {}))
        except CodexLockError as e:
            _codex_fail_queued(e)
            break
        if locks is None:
            j["queue_reason"] = "waiting_for_slot"
            continue
        _codex_queue.remove(jid)
        n += 1
        _codex_start(jid, locks)
    _codex_save()
    if _codex_queue and not from_ticker and (
            _codex_ticker is None or _codex_ticker.done()
            or _codex_ticker.get_loop() is not asyncio.get_running_loop()):
        _codex_ticker = asyncio.get_running_loop().create_task(_codex_tick())


async def _codex_tick() -> None:
    while _codex_queue:
        await asyncio.sleep(0.5 * random.uniform(0.8, 1.2))
        _codex_pump(from_ticker=True)


async def _codex_watchdog(jid: str, timeout_s: float) -> None:
    """Hard stop for a running job, independent of poll and of _run_codex_job returning."""
    await asyncio.sleep(timeout_s + CODEX_WATCHDOG_GRACE_S)
    j, rt = _codex_jobs.get(jid), _codex_rt.get(jid)
    if j is None or j["status"] != "running":
        return
    j["watchdog_fired"] = True
    proc = rt.get("proc") if rt else None
    if proc is not None and proc.returncode is None:
        _codex_killpg(proc.pid)
    atask = rt.get("atask") if rt else None
    if atask is not None:
        atask.cancel()


def _codex_apply_result(jid: str, j: dict, rt: dict, res: dict) -> None:
    """Map one finished attempt to the job's state. A throttle may put the job BACK in the
    queue (status `queued`, reason throttle_cooldown); auth failures stop admission."""
    err = res.get("error") or ""
    kind = res.get("failure_kind")
    j["exit_code"] = res.get("exit_code")
    j["failure_kind"] = kind
    if res.get("session_id"):
        j["session_id"] = res["session_id"]
    j["final_response"] = res.get("final_response")
    j["error"] = err or None
    if res.get("success"):
        j["status"] = "done"
    elif err.startswith("codex timeout"):
        j["status"] = "timeout"
    elif kind == "auth":
        j["status"] = "auth_failed"
        try:
            _codex_mark_auth_failed()
        except CodexLockError as e:
            logging.getLogger(__name__).warning("auth_failed not recorded: %s", redacted_exception(e))
    elif kind == "throttle":
        try:
            delay = _codex_note_throttle(res, j)
        except CodexLockError as e:
            j["status"], j["error"] = "failed", f"{err}; {redacted_exception(e)}"
            return
        if (delay is None or res.get("made_progress") or res.get("final_response")
                or time.monotonic() + delay >= rt.get("deadline", float("inf"))):
            j["status"] = "failed"
            j["error"] = f"codex throttled (429) tras {j.get('retry_count', 0)} reintentos: {err}"
            return
        try:
            delegate_policy.reserve_jobs(1, chain_id=rt.get("chain_id"))
        except ValueError as e:
            j.update(status="failed", error=str(e), failure_kind="budget")
            return
        now = time.time()
        j["retry_count"] = int(j.get("retry_count") or 0) + 1
        j["retry_at"] = j["not_before"] = now + delay
        j["queue_reason"] = "throttle_cooldown"
        j["status"], j["error"] = "queued", None
        _codex_queue.appendleft(jid)  # keeps its place: it was admitted first
    else:
        j["status"] = "failed"


async def _codex_runner(jid: str) -> None:
    j, rt = _codex_jobs[jid], _codex_rt[jid]

    def on_proc(proc, out_file) -> None:
        rt["proc"] = proc
        j["pid"] = proc.pid
        j["out_file"] = out_file
        j["pstart"] = _ps_field(proc.pid, "lstart")
        _codex_save()

    def on_activity() -> None:
        now = time.time()
        j["last_activity"] = now
        if now - rt.get("last_save", 0) > 5:  # not on every chunk
            rt["last_save"] = now
            _codex_save()

    deadline = rt.get("deadline", time.monotonic() + j["timeout_s"])
    wd = asyncio.get_running_loop().create_task(_codex_watchdog(jid, max(0, deadline - time.monotonic())))
    try:
        async with asyncio.timeout_at(deadline):
            new_effort, lw = _codex_launch_policy(
                j["effort"], bool(rt.get("allow_over_quota")), jid,
                take_budget=not int(j.get("retry_count") or 0))
            if lw:
                j["policy_warning"] = "; ".join(lw)
            j["effort"] = new_effort
            await _codex_stagger()
            res = await _run_codex_job(
                rt["task"], j["model"], j["effort"], j["workdir"], j["sandbox"],
                max(0, deadline - time.monotonic()), on_proc=on_proc,
                pass_fds=tuple(h.fileno() for h in rt.get("locks") or ()),
                job_id=jid, on_activity=on_activity,
            )
        _codex_apply_result(jid, j, rt, res)
    except TimeoutError:
        proc = rt.get("proc")
        if proc is not None:
            _kill_process_group(proc)
        j.update(status="timeout", error="codex timeout")
    except asyncio.CancelledError:
        if j.get("watchdog_fired"):
            j["status"], j["error"] = "timeout", f"codex timeout (watchdog) tras {j['timeout_s']}s"
            proc = rt.get("proc")
            if proc is not None and proc.returncode is None:
                _codex_killpg(proc.pid)
        else:
            j["status"] = "cancelled"
            j["error"] = "cancelled"
            raise
    except CodexLockError as e:  # shared state unusable: fail closed
        j["status"], j["error"], j["failure_kind"] = "failed", redacted_exception(e), "infra"
    except Exception as e:  # noqa: BLE001 - a job must always reach a terminal state
        j["status"] = "failed"
        j["error"] = redacted_exception(e)
    finally:
        wd.cancel()
        if j["status"] != "queued":  # `queued` = put back for a throttle retry: keep its prompt
            j["finished_at"] = time.time()
            rt["task"] = ""  # free the (possibly large) prompt
        rt["proc"] = None
        _codex_release(rt.pop("locks", None))
        _codex_pump()


def _codex_owner_alive(base: pathlib.Path, sid: str) -> bool:
    return owner_alive(base, sid)


def _codex_remote_views(ids: list, full: bool = False) -> dict:
    """Jobs of OTHER servers, read-only from their state files (never adopted or modified)."""
    found: dict = {}
    try:
        base = _codex_state_dir()
        files = sorted(base.glob("jobs.*.json"))
    except OSError:
        return found
    for f in files:
        sid = f.name[len("jobs."):-len(".json")]
        if sid == _codex_sid:
            continue
        try:
            prev = json.loads(_read_nofollow(f))
        except (OSError, ValueError):
            continue
        if not isinstance(prev, dict):
            continue
        jobs, srv = _codex_split_state(prev)
        if not isinstance(jobs, dict) or not isinstance(srv, dict):
            continue
        hit = [i for i in ids if isinstance(i, str) and i in jobs and i not in found]
        if not hit:
            continue
        alive = _codex_owner_alive(base, sid)
        spid = srv.get("pid")
        owner = {"pid": spid if isinstance(spid, int) and not isinstance(spid, bool) else None,
                 "sid": sid, "alive": alive}
        for jid in hit:
            j = _codex_sanitize_job(jid, jobs[jid])
            if j is None:
                continue  # malformed entry: ignored (read-only, never rewritten from here)
            if not alive and j["status"] in ("queued", "running"):
                j["status"], j["error"] = "lost", "owner server is gone; the job can no longer progress"
            found[jid] = _codex_job_view(j, owner, full=full)
    return found


def _codex_job_view(j: dict, owner: dict | None = None, *, full: bool = False) -> dict:
    now = time.time()
    status = j["status"]
    submitted = j.get("submitted_at") or now
    if status == "queued":
        elapsed = now - submitted
    elif status == "running":
        elapsed = now - (j.get("started_at") or now)
    else:
        elapsed = (j.get("finished_at") or now) - (j.get("started_at") or submitted)
    view = {
        "id": j["id"], "status": status, "elapsed_s": round(max(elapsed, 0), 1),
        "model": j.get("model"), "workdir": j.get("workdir"),
        "task_preview": j.get("task_preview"),
    }
    if status == "queued":
        view["queued_s"] = round(max(now - submitted, 0), 1)
        if j.get("queue_reason"):
            view["queue_reason"] = j["queue_reason"]
        if owner is None and j["id"] in _codex_queue:
            view["queue_position"] = list(_codex_queue).index(j["id"]) + 1
        if (j.get("retry_at") or 0) > now:
            view["retry_in_s"] = round(j["retry_at"] - now, 1)
    if j.get("retry_count"):
        view["retry_count"] = j["retry_count"]
    if j.get("last_activity"):
        view["last_activity_age_s"] = round(max(now - j["last_activity"], 0), 1)
    for k in ("exit_code", "session_id", "failure_kind", "why", "tag", "policy_warning"):
        if j.get(k) is not None:
            view[k] = j[k]
    if owner is None:
        owner = {"pid": os.getpid(), "sid": _codex_sid, "alive": True}
    view["owner"] = owner
    if error := _codex_error(j):
        view["error"] = error
    response = _codex_response(j, full=full)
    if status in _CODEX_FULL_ERROR_STATUSES | {"done"} and response:
        view["final_response"] = response
    meta = job_metadata(j, lambda text: response)
    if response == j.get("final_response") and (meta.get("final_response_length") or 0) <= len(response or ""):
        meta.pop("truncated", None)
        meta.pop("final_response_length", None)
    view.update(meta)
    return view


@mcp.tool()
@dispatch_log.logs_refusals("codex")
async def submit_codex(tasks: list[dict], allow_over_quota: bool = False) -> dict:
    """Queue Codex jobs atomically. Start the returned watch with Monitor now.
    Each task needs task and accepts workdir, model, effort, sandbox, timeout_s, preset,
    context_file and tag. Non-low effort and any astra model require why (1–300 chars). Quota may cause a
    downgrade or refusal unless allow_over_quota=True. Never send PHI/PII.
    Done is not verification. See README for sandbox and context-file limits.
    """
    try:
        delegate_policy.check_submission()
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if not isinstance(tasks, list) or not tasks:
        return {"success": False, "error": "tasks debe ser una lista no vacía"}
    if not _codex_ensure_loaded():
        return {"success": False, "error": "codex_owner_lock_unavailable"}
    _codex_install_shutdown_hooks()
    qerr, warning, downgrade = _codex_quota_gate(allow_over_quota)
    if qerr:
        return qerr
    # Phase 1: validate everything. Nothing is started unless every element is valid.
    planned: list[dict] = []
    errors: list[dict] = []
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            errors.append({"index": i, "error": "elemento no es un objeto"})
            continue
        task = t.get("task")
        if not isinstance(task, str) or not task.strip():
            errors.append({"index": i, "error": "task vacío"})
            continue
        timeout_s = t.get("timeout_s", 1800)
        if (not isinstance(timeout_s, int) or isinstance(timeout_s, bool)
                or not 1 <= timeout_s <= CODEX_MAX_TIMEOUT_S):
            errors.append({"index": i, "error": f"timeout_s inválido (1..{CODEX_MAX_TIMEOUT_S})"})
            continue
        sandbox = t.get("sandbox", "workspace-write")
        why = t.get("why")
        tag = t.get("tag")
        if "tag" in t and (not isinstance(tag, str) or not _CODEX_TAG.fullmatch(tag)):
            errors.append({"index": i, "error": "tag inválido: usa [a-z0-9][a-z0-9-]{0,39}"})
            continue
        err, (model, effort, workdir_abs) = await _validate_codex_request(
            task, t.get("workdir", "."), t.get("model", CODEX_DEFAULT_MODEL),
            t.get("effort", CODEX_DEFAULT_EFFORT), sandbox, why=why,
        )
        if err:
            err.pop("success", None)
            errors.append({"index": i, **err})
            continue
        try:
            prompt = _codex_prompt(task, workdir_abs, t.get("preset"), t.get("context_file"))
        except ValueError as e:
            errors.append({"index": i, "error": str(e)})
            continue
        planned.append({"index": i, "task": prompt, "task_preview": task.strip()[:80],
                        "why": why, "tag": tag, "timeout_s": timeout_s, "sandbox": sandbox, "model": model,
                        "effort": effort, "workdir_abs": workdir_abs,
                        "ident": _codex_identity(workdir_abs)})
    # Check each distinct tag after async validation, before publishing any jobs.
    recent_tags = {tag for tag in {p["tag"] for p in planned} if tag
                   and delegate_state.tag_recently_used(tag)}
    for p in planned:
        tag = p["tag"]
        if tag in recent_tags:
            errors.append({"index": p["index"],
                           "error": f"tag '{tag}' was used in the last 10 minutes; pick a unique tag"})
    # Admission (fail closed): caps/storage must be sound and the account must not be in
    # auth_failure. Then RESERVE real slots for the new jobs; whatever cannot get one waits
    # in the queue, and the queue bound is checked against that real count (a slot taken by
    # another server counts as waiting, not as free).
    reserved: list = [None] * len(planned)

    def _drop_reservations() -> None:
        for r in reserved:
            _codex_release(r)

    if not errors:
        try:
            gate = _codex_gate()
            if gate["state"] == "auth_failed":
                return {"success": False, "error": gate["message"], "account": _codex_account_view()}
            _codex_pump()  # older queued jobs go first
            if not _codex_queue and gate["state"] == "ok":
                for i, p in enumerate(planned):
                    reserved[i] = _codex_try_locks(p["workdir_abs"], p["ident"], gate,
                                                   **({"read_only": True} if p["sandbox"] == "read-only" else {}))
        except CodexLockError as e:
            _drop_reservations()
            return {"success": False, "error": f"admisión cerrada (fail closed): {redacted_exception(e)}"}
        waiting = len(_codex_queue) + sum(1 for r in reserved if r is None)
        if waiting > CODEX_MAX_QUEUE:
            _drop_reservations()
            errors.append({"index": 0, "error": f"cola llena ({CODEX_MAX_QUEUE} en espera); reintenta luego"})
    if errors:
        bad = {e["index"] for e in errors}
        return {
            "success": False,
            "error": "submit rechazado: ningún job se lanzó porque hay tareas inválidas",
            "jobs": [next(e for e in errors if e["index"] == i) if i in bad else {"index": i}
                     for i in range(len(tasks))],
        }
    try:
        chain_id = delegate_policy.reserve_jobs(len(planned))
    except ValueError as e:
        _drop_reservations()
        return {"success": False, "error": str(e)}
    # Phase 2: create + start. No awaits between creation and the end of the loop.
    jobs_out: list[dict] = []
    for p, locks in zip(planned, reserved):
        jid = "cx-" + uuid.uuid4().hex[:12]
        effort = p["effort"]
        if downgrade and effort != "low":
            warning = _codex_downgrade_warning(warning, jid, effort)
            effort = "low"
        effort, xw = _codex_xhigh_policy(effort, jid)
        if xw:
            warning = f"{warning}; {xw}" if warning else xw
        _codex_jobs[jid] = {
            "id": jid, "status": "queued", "model": p["model"], "effort": effort,
            "why": p["why"], "tag": p["tag"],
            "workdir": os.path.realpath(p["workdir_abs"]), "sandbox": p["sandbox"],
            "timeout_s": p["timeout_s"], "task_preview": p["task_preview"],
            "submitted_at": time.time(), "started_at": None, "finished_at": None,
            "pid": None, "error": None, "final_response": None,
            "project": p["ident"][0], "root": p["ident"][1], "retry_count": 0,
        }
        _codex_rt[jid] = {"chain_id": chain_id, "task": p["task"], "proc": None, "atask": None, "locks": None,
                          "allow_over_quota": bool(allow_over_quota),
                          "deadline": time.monotonic() + p["timeout_s"]}
        if locks is not None:
            _codex_start(jid, locks)
        else:
            _codex_queue.append(jid)
        jobs_out.append({"index": p["index"], "id": jid})
    _codex_pump()
    for entry in jobs_out:
        job = _codex_jobs[entry["id"]]
        entry["status"] = job["status"]
        if error := _codex_error(job) or job.get("persist_error"):
            entry["error"] = error
    ids = [e["id"] for e in jobs_out]
    watch = watch_fields(ids)
    out = {"jobs": jobs_out, "max_concurrent": CODEX_MAX_CONCURRENT, "account": _codex_account_view(),
           **watch}
    if any(_codex_jobs[jid].get("persist_error") for jid in ids):
        out.update(success=False, error="codex_snapshot_unavailable")
    if warning:
        out["warning"] = warning
    return out


def _compact_poll(result: dict, *, full: bool) -> dict:
    if full or "jobs" not in result:
        return result
    compact = {key: value for key, value in result.items() if key not in {"account", "max_concurrent"}}
    compact["jobs"] = []
    for job in result["jobs"]:
        view = {key: value for key, value in job.items() if key != "why"}
        warnings = [warning for warning in view.pop("warnings", []) if warning != "very_short_run"]
        if warnings:
            view["warnings"] = warnings
        compact["jobs"].append(view)
    return compact


@mcp.tool()
async def poll_codex(ids: list[str], full: bool = False) -> dict:
    """Fetch Codex jobs by ID. Use full=True for larger previews and diagnostics.
    Done is not verification. Never send PHI/PII. See README for limits.
    """
    _codex_ensure_loaded()
    if not isinstance(ids, list):
        return {"success": False, "error": "ids debe ser una lista"}
    remote = _codex_remote_views(
        [i for i in ids if isinstance(i, str) and i not in _codex_jobs], full=full,
    )
    out = []
    for jid in ids:
        j = _codex_jobs.get(jid) if isinstance(jid, str) else None
        if j:
            out.append(_codex_job_view(j, full=full))
        else:
            out.append((remote.get(jid) if isinstance(jid, str) else None)
                       or {"id": jid, "status": "unknown"})
    result = {"jobs": out}
    if full:
        result["account"] = _codex_account_view()
    return _compact_poll(result, full=full)


@mcp.tool()
async def cancel_codex(id: str) -> dict:
    """Cancel a local Codex job by ID; completed jobs are unaffected."""
    _codex_ensure_loaded()
    j = _codex_jobs.get(id) if isinstance(id, str) else None
    if j is None:
        return {"id": id, "status": "unknown"}
    if j["status"] == "queued":
        try:
            _codex_queue.remove(id)
        except ValueError:
            pass
        j["status"] = "cancelled"
        j["error"] = "cancelled"
        j["finished_at"] = time.time()
        _codex_rt.get(id, {})["task"] = ""
        _codex_pump()
    elif j["status"] == "running":
        atask = _codex_rt[id].get("atask")
        if atask is not None:
            atask.cancel()
            # The runner's CancelledError path kills the process group and sets `cancelled`.
            await asyncio.wait({atask}, timeout=15)
        _codex_on_done(id)  # unconditional: a task cancelled before it started never ran its finally
    return _codex_job_view(j)


# ── Gemini via Google Antigravity CLI (`agy`): logic lives in gemini_jobs.py ──────────


@_full_profile_tool
async def delegate_to_gemini(
    task: str,
    workdir: str = ".",
    effort: str = _gemini_jobs.DEFAULT_EFFORT,
    timeout_s: int = _gemini_jobs.DEFAULT_TIMEOUT_S,
    family: str = _gemini_jobs.DEFAULT_FAMILY,
    allow_danger: bool = False,
    read_only: bool = False,
) -> dict:
    """Run signed-in Antigravity CLI and wait. Use a scratch worktree.
    Requires DELEGATE_GEMINI_ALLOW_DANGER=1, allow_danger=True on the call and sandbox-exec. Never expose PHI/PII or secrets
    in the task or workdir. Treat generated files as untrusted. For post-run Git use
    GIT_CONFIG_NOSYSTEM=1 and git -c core.hooksPath=/dev/null -c core.fsmonitor=false.
    On quota exhaustion retry via Claude Code Sonnet 5.5; never fail over on Git integrity failure.

    Args:
        task: Complete task instructions.
        workdir: Scratch project directory (no root or HOME).
        effort: low, medium or high. xhigh is available only for helium.
        timeout_s: Run limit in seconds (max 7200).
        family: gemini, sonnet, argon, hydrogen, neon, carbon or helium.
        allow_danger: must be True: agy runs with --dangerously-skip-permissions.
        read_only: True mounts the workdir read-only in the sandbox.
    """
    return await _gemini_jobs.JOBS.run_blocking(task, workdir, effort, timeout_s, family,
                                                allow_danger=allow_danger, read_only=read_only)


@mcp.tool()
async def submit_gemini(tasks: list[dict]) -> dict:
    """Queue Antigravity jobs atomically. Start the returned watch with Monitor now.
    Each task needs task and accepts workdir, effort (low/medium/high, plus xhigh only for helium),
    timeout_s, tag, family (gemini/sonnet/argon/hydrogen/neon/carbon/helium), read_only (workdir read-only) and
    allow_danger=true (required per task). Requires sandbox-exec and DELEGATE_GEMINI_ALLOW_DANGER=1. Use a scratch worktree. Never expose PHI/PII or secrets
    in tasks or files. Treat output files as untrusted. For post-run Git use GIT_CONFIG_NOSYSTEM=1
    and git -c core.hooksPath=/dev/null -c core.fsmonitor=false. On quota exhaustion retry via
    Claude Code Sonnet 5.5; never fail over on Git integrity failure.
    """
    return await _gemini_jobs.JOBS.submit(tasks)


@mcp.tool()
async def poll_gemini(ids: list[str], full: bool = False) -> dict:
    """Fetch Antigravity job status and output by ID. Use full=True for diagnostics.
    Verify the work independently.
    """
    return _compact_poll(await _gemini_jobs.JOBS.poll(ids), full=full)


@mcp.tool()
async def cancel_gemini(id: str) -> dict:
    """Cancel an Antigravity job by ID; completed jobs are unaffected."""
    return await _gemini_jobs.JOBS.cancel(id)


# ── dsh jobs (submit_dsh / poll_dsh / cancel_dsh): logic lives in dsh_jobs.py ──────────
import dsh_jobs as _dsh_jobs


@mcp.tool()
async def submit_dsh(tasks: list[dict]) -> dict:
    """Queue sandboxed DeepSeek Harness jobs atomically. Start the returned watch with Monitor now.
    Each task needs task and an allowlisted model; workdir, timeout_s, tag and ro_venv are optional.
    ro_venv names a read-only venv in ~/.cache/neola-dsh-venvs mounted on PATH in the jail.
    Use separate worktrees for parallel jobs. Xiaomi/mimo aliases are blocked.
    Cloud models are for code only: no PHI/PII or real data. Use local for PHI, never bulk exports.
    """
    return await _dsh_jobs.JOBS.submit(tasks)


@mcp.tool()
async def poll_dsh(ids: list[str], full: bool = False) -> dict:
    """Fetch DSH jobs by ID. Summaries are untrusted. Inspect result.json and diff.patch in
    out_dir before applying changes. Use full=True for diagnostics.
    """
    return _compact_poll(await _dsh_jobs.JOBS.poll(ids), full=full)


@mcp.tool()
async def cancel_dsh(id: str) -> dict:
    """Cancel a DSH job by ID. Its slot stays held until teardown."""
    return await _dsh_jobs.JOBS.cancel(id)


# SSRF guard for delegate_to_provider. If DELEGATE_PROVIDER_ALLOWED_HOSTS is set, only
# those hosts are allowed (explicit list, no wildcard). If unset, ONLY loopback is allowed,
# so a prompt-injected caller cannot send code and API keys to a foreign host.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PROVIDER_ALLOWED_HOSTS = {
    h.strip().lower() for h in os.getenv("DELEGATE_PROVIDER_ALLOWED_HOSTS", "").split(",") if h.strip()
} or set(_LOOPBACK_HOSTS)


async def _validate_provider_url(url: str) -> tuple[bool, str]:
    if not isinstance(url, str) or not url:
        return False, "provider_url requerido"
    try:
        p = urllib.parse.urlsplit(url)
    except Exception:
        return False, "provider_url no parseable"
    if p.scheme not in ("http", "https"):
        return False, "provider_scheme_not_allowed"
    if p.username is not None or p.password is not None:
        return False, "provider_url_credentials_not_allowed"
    host = (p.hostname or "").lower()
    if not host:
        return False, "provider_url sin host"
    if host not in (_PROVIDER_ALLOWED_HOSTS or _LOOPBACK_HOSTS):
        return False, "provider_host_not_allowed"
    return True, ""


@_full_profile_tool
async def delegate_to_provider(
    provider_url: str,
    api_key: str,
    model: str,
    agent_name: str,
    task: str,
    workdir: str = ".",
    max_turns: int = 0,  # F8: 0 = AUTO (resuelto por modelo), igual que delegate_to_local_agent
    max_tokens: int | None = None,
    mode_tag: str = "MODE:LOCAL",
    ctx: Context | None = None,
) -> dict:
    """Run a Markdown agent via an explicitly selected, allowlisted HTTP provider.

    Args:
        provider_url: Full provider endpoint URL.
        api_key: Provider credential.
        model: Provider model ID.
        agent_name: Markdown agent name.
        task: Complete task instructions.
        workdir: Project directory.
        max_turns: 0 selects by model.
        max_tokens: Per-turn cap.
        mode_tag: System prompt prefix.
    """
    ok, why = await _validate_provider_url(provider_url)
    if not ok:
        return {"success": False, "error": why}
    # No global mutation: the backend override travels as explicit per-dispatch params, so
    # concurrent providers/batches can never cross one request's key with another's URL.
    return await _dispatch_bounded(
        agent_name=agent_name, task=task, workdir=workdir,
        max_turns=max_turns, model=model, max_tokens=max_tokens,
        url=provider_url, key=api_key, mode_tag=mode_tag, ctx=ctx,
    )


import claude_jobs as _claude_jobs
from delegate_wait_jobs import wait_jobs

submit_claude = _claude_jobs.submit_claude
poll_claude = _claude_jobs.poll_claude
cancel_claude = _claude_jobs.cancel_claude
for _tool in (submit_claude, poll_claude, cancel_claude, wait_jobs):
    mcp.tool()(_tool)


# ────────────────────────────────────────────────────────────────────────────────
# Entrypoint
# ────────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    mcp.run()
