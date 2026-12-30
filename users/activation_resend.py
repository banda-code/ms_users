import hashlib
import hmac
import logging
import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from redis.exceptions import RedisError

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .login_throttle import cliente_redis
from .models import User
from .email_service import enviar_correo_activacion


logger = logging.getLogger(__name__)

MENSAJE = {
    "message": (
        "Si existe una cuenta pendiente de activación "
        "asociada a este correo, recibirás un nuevo enlace."
    )
}

LIMITE_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    return {0, redis.call('TTL', KEYS[1])}
end

local cantidad = tonumber(redis.call('GET', KEYS[2]) or '0')

if cantidad >= 3 then
    return {0, redis.call('TTL', KEYS[2])}
end

redis.call('SET', KEYS[1], '1', 'EX', 120)

local nuevo = redis.call('INCR', KEYS[2])

if nuevo == 1 then
    redis.call('EXPIRE', KEYS[2], 3600)
end

return {1, 0}
"""


class ReenviarActivacionView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        recibido = request.data.get("email")

        if not isinstance(recibido, str) or len(recibido) > 254:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = recibido.strip().lower()

        try:
            validate_email(email)
        except ValidationError:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        huella = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            email.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        prefijo = "pagos:activacion:v1:" + huella

        try:
            permitido, espera = cliente_redis().eval(
                LIMITE_LUA,
                2,
                prefijo + ":cooldown",
                prefijo + ":hora",
            )

        except (RedisError, OSError, KeyError):
            logger.exception(
                "ACTIVATION_RESEND_REDIS_UNAVAILABLE"
            )
            return Response(
                {"error": "Servicio temporalmente no disponible."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if int(permitido) != 1:
            respuesta = Response(
                {
                    "error": (
                        "Demasiadas solicitudes. "
                        "Intenta nuevamente más tarde."
                    )
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
            respuesta["Retry-After"] = str(max(int(espera), 1))
            return respuesta

        try:
            usuarios = list(
                User.objects.annotate(
                    correo_normalizado=Lower(Trim("email"))
                )
                .filter(correo_normalizado=email)
                .order_by("pk")[:2]
            )
        except Exception as exc:
            logger.error(
                "ACTIVATION_RESEND_LOOKUP_FAILED type=%s",
                type(exc).__name__,
            )
            return Response(
                {"error": "Servicio temporalmente no disponible."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if len(usuarios) != 1:
            if len(usuarios) > 1:
                logger.warning(
                    "ACTIVATION_RESEND_AMBIGUOUS_ACCOUNT"
                )
            return Response(MENSAJE)

        usuario = usuarios[0]

        if usuario.is_active or usuario.is_verified:
            return Response(MENSAJE)

        token_anterior = usuario.activation_token
        fecha_anterior = usuario.activation_token_created_at

        token_nuevo = secrets.token_urlsafe(32)

        try:
            actualizados = User.objects.filter(
                pk=usuario.pk,
                is_active=False,
                is_verified=False,
                activation_token=token_anterior,
            ).update(
                activation_token=token_nuevo,
                activation_token_created_at=timezone.now(),
            )
        except Exception as exc:
            logger.error(
                "ACTIVATION_RESEND_UPDATE_FAILED type=%s",
                type(exc).__name__,
            )
            return Response(
                {"error": "Servicio temporalmente no disponible."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if actualizados != 1:
            return Response(MENSAJE)

        enlace = (
            settings.FRONTEND_URL.rstrip("/")
            + "/activar/"
            + token_nuevo
        )

        try:
            enviados = enviar_correo_activacion(
                usuario=usuario,
                enlace=enlace,
            )

            if enviados != 1:
                raise RuntimeError("SMTP_SEND_NOT_ACCEPTED")

        except Exception as exc:
            logger.error(
                "ACTIVATION_RESEND_SMTP_FAILED type=%s",
                type(exc).__name__,
            )

            try:
                User.objects.filter(
                    pk=usuario.pk,
                    activation_token=token_nuevo,
                    is_active=False,
                    is_verified=False,
                ).update(
                    activation_token=token_anterior,
                    activation_token_created_at=fecha_anterior,
                )
            except Exception as restauracion_error:
                logger.error(
                    "ACTIVATION_RESEND_RESTORE_FAILED type=%s",
                    type(restauracion_error).__name__,
                )

        return Response(MENSAJE)
