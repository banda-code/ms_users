import hashlib
import hmac
import logging
import os

from functools import lru_cache
from django.conf import settings
from redis import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

MAX_FALLOS = 8
VENTANA_SEGUNDOS = 300

LUA_FALLO = """
local intentos = redis.call('INCR', KEYS[1])
if intentos == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return intentos
"""


@lru_cache(maxsize=1)
def cliente_redis():
    return Redis(
        host=os.environ.get(
            "LOGIN_REDIS_HOST", "ms_login_redis"
        ),
        port=int(os.environ.get("LOGIN_REDIS_PORT", "6379")),
        password=os.environ["LOGIN_REDIS_PASSWORD"],
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
        health_check_interval=30,
    )


def clave_cuenta(email):
    normalizado = email.strip().casefold().encode("utf-8")

    huella = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        normalizado,
        hashlib.sha256,
    ).hexdigest()

    return f"pagos:login:fallos:v1:{huella}"


def evaluar_login(email):
    """
    Devuelve (permitido, segundos_de_espera).
    No modifica los contadores.
    """
    try:
        key = clave_cuenta(email)
        pipe = cliente_redis().pipeline(transaction=False)

        pipe.get(key)
        pipe.ttl(key)

        intentos, ttl = pipe.execute()
        intentos = int(intentos or 0)

        if intentos >= MAX_FALLOS:
            return False, max(int(ttl), 1)

        return True, 0

    except (RedisError, OSError, KeyError):
        logger.exception(
            "LOGIN_THROTTLE_REDIS_UNAVAILABLE"
        )
        # Disponibilidad priorizada durante una falla de Redis.
        return True, 0


def registrar_fallo(email):
    try:
        cliente_redis().eval(
            LUA_FALLO,
            1,
            clave_cuenta(email),
            VENTANA_SEGUNDOS,
        )

    except (RedisError, OSError, KeyError):
        logger.exception(
            "LOGIN_THROTTLE_RECORD_FAILED"
        )


def limpiar_fallos(email):
    try:
        cliente_redis().delete(clave_cuenta(email))

    except (RedisError, OSError, KeyError):
        logger.exception(
            "LOGIN_THROTTLE_CLEAR_FAILED"
        )
