
import os

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string


def enviar_correo_activacion(*, usuario, enlace):
    """
    Envía un correo de activación multipart:
    texto plano + HTML institucional.

    No genera ni modifica tokens.
    No altera el estado del usuario.
    Propaga errores SMTP al código llamador.
    """

    if not enlace.startswith("https://"):
        raise ValueError(
            "El enlace de activación debe usar HTTPS."
        )

    nombre = (
        (usuario.first_name or "").strip()
        or "usuario"
    )

    logo_url = os.getenv(
        "EMAIL_LOGO_URL", ""
    ).strip()

    if logo_url and not logo_url.startswith("https://"):
        raise ValueError(
            "EMAIL_LOGO_URL debe utilizar HTTPS."
        )

    contexto = {
        "nombre": nombre,
        "enlace": enlace,
        "logo_url": logo_url,
    }

    mensaje_texto = render_to_string(
        "emails/activacion.txt",
        contexto,
    )

    mensaje_html = render_to_string(
        "emails/activacion.html",
        contexto,
    )

    return send_mail(
        subject=(
            "Activación de cuenta | "
            "Pagos en Línea - Armada Boliviana"
        ),
        message=mensaje_texto,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[usuario.email],
        html_message=mensaje_html,
        fail_silently=False,
    )
