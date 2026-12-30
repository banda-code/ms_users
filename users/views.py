# users/views.py
import sys
from datetime import date
from .serializers import (
    LoginSerializer,
    CambiarPasswordSerializer,
    PerfilSerializer,
    UserCreateSerializer,
    UserSerializer,
    CustomTokenObtainPairSerializer,  # ✅ agregado
)
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework import request, status
from rest_framework_simplejwt.tokens import RefreshToken
from django.contrib.auth import authenticate
from .login_throttle import (
    evaluar_login,
    registrar_fallo,
    limpiar_fallos,
)
from .email_service import enviar_correo_activacion
from django.core.mail import send_mail
from django.conf import settings
from .models import User
from rest_framework import serializers as drf_serializers
from django.core.paginator import Paginator
import secrets
import requests as http_requests  # ✅ para llamadas HTTP a otros servicios
import os

# ── URLs de otros microservicios ─────────────────────────────────────
CERTIFICATES_SERVICE_URL = os.environ.get('CERTIFICATES_SERVICE_URL', 'http://localhost:8002')
PAYMENTS_SERVICE_URL     = os.environ.get('PAYMENTS_SERVICE_URL',     'http://localhost:8003')


# ── Helpers HTTP ─────────────────────────────────────────────────────

def get_department(dept_id, token=None):
    """Consulta ms_certificates para obtener un departamento por id"""
    try:
        internal_token = os.environ.get('INTERNAL_SERVICE_TOKEN', '')
        headers = {
            "Authorization": f"Internal {internal_token}",
            "Host": settings.PUBLIC_HOST
        }
        all_depts = get_all_departments(token)
        for d in all_depts:
            if str(d.get('id')) == str(dept_id):
                return d
        return None
    except Exception:
        return None


def get_all_departments(token=None):
    """Consulta ms_certificates para obtener todos los departamentos"""
    try:
        internal_token = os.environ.get('INTERNAL_SERVICE_TOKEN', '')
        headers = {
            "Authorization": f"Internal {internal_token}",
            "Host": settings.PUBLIC_HOST
        }
        response = http_requests.get(
            f"{CERTIFICATES_SERVICE_URL}/api/certificates/departments/",
            headers=headers,
            timeout=5
        )
        if response.status_code == 200:
            return response.json()
        return []
    except http_requests.exceptions.RequestException:
        return []


def get_pagos_departamento(dept_id, token=None):
    """Consulta ms_payments para obtener pagos de un departamento"""
    try:
        internal_token = os.environ.get('INTERNAL_SERVICE_TOKEN', '')
        headers = {
            "Authorization": f"Internal {internal_token}",
            "Host": settings.PUBLIC_HOST
        }
        response = http_requests.get(
            f"{PAYMENTS_SERVICE_URL}/api/payments/departamento-id/?department_id={dept_id}",
            headers=headers,
            timeout=75
        )
        if response.status_code == 200:
            return response.json()
        return []
    except http_requests.exceptions.RequestException:
        return []


# ── Serializer auxiliar ───────────────────────────────────────────────

class LogoutSerializer(drf_serializers.Serializer):
    refresh = drf_serializers.CharField()


# ── Vistas ────────────────────────────────────────────────────────────

class RegisterView(APIView):
    permission_classes = [AllowAny]
    serializer_class   = UserCreateSerializer

    def post(self, request):
        data = request.data

        required = ['email', 'password', 'first_name']
        for field in required:
            if not data.get(field):
                return Response(
                    {'error': f'El campo {field} es requerido'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email
        from django.db.models.functions import Lower, Trim
        from django.db import IntegrityError

        correo_original = data.get("email")

        if not isinstance(correo_original, str):
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        correo = correo_original.strip().lower()

        if len(correo) > 254:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            validate_email(correo)
        except ValidationError:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if "." not in correo.rsplit("@", 1)[-1]:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if User.objects.annotate(
            correo_normalizado=Lower(Trim("email"))
        ).filter(correo_normalizado=correo).exists():
            return Response(
                {'error': 'El email ya está registrado'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            user = User.objects.create_user(
                correo,
                correo,
                data['password'],
                first_name  = data.get('first_name', ''),
                last_name   = data.get('last_name',  ''),
                ci          = data.get('ci',          ''),
                phone       = data.get('phone',       ''),
                role        = 'citizen',
                is_active   = False,
                is_verified = False,
            )
        except IntegrityError:
            return Response(
                {"error": "El email ya está registrado"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ✅ Marca profile_completed si tiene los datos necesarios
        if user.first_name and user.last_name and user.ci:
            user.profile_completed = True
            user.save()

        from django.utils import timezone

        token = secrets.token_urlsafe(32)
        user.activation_token = token
        user.activation_token_created_at = timezone.now()
        user.save(update_fields=[
            "activation_token",
            "activation_token_created_at",
        ])

        url_activacion = (
            settings.FRONTEND_URL.rstrip("/")
            + "/activar/"
            + token
        )

        try:
            enviados = enviar_correo_activacion(
                usuario=user,
                enlace=url_activacion,
            )

            if enviados != 1:
                raise RuntimeError("SMTP_NOT_ACCEPTED")

        except Exception as exc:
            import logging

            logging.getLogger(__name__).error(
                "REGISTER_ACTIVATION_EMAIL_FAILED type=%s",
                type(exc).__name__
            )

            return Response(
                {
                    "code": "ACTIVATION_EMAIL_PENDING",
                    "message": (
                        "Cuenta creada, pero no fue posible enviar "
                        "el correo de activación. "
                        "Podrás solicitar un nuevo enlace."
                    )
                },
                status=status.HTTP_202_ACCEPTED
            )

        return Response(
            {'message': 'Cuenta creada. Revisa tu email para activarla.'},
            status=status.HTTP_201_CREATED
        )


class LoginView(APIView):
    permission_classes = [AllowAny]
    serializer_class   = LoginSerializer

    def post(self, request):
        email    = request.data.get('email')
        password = request.data.get('password')

        if not email or not password:
            return Response(
                {'error': 'Email y password son requeridos'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not isinstance(email, str) or not isinstance(password, str):
            return Response(
                {'error': 'Email y password son requeridos'},
                status=status.HTTP_400_BAD_REQUEST
            )

        permitido, espera = evaluar_login(email)

        if not permitido:
            respuesta = Response(
                {
                    'error': 'Demasiados intentos. Intenta nuevamente más tarde.',
                    'code': 'LOGIN_RATE_LIMITED',
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )
            respuesta['Retry-After'] = str(espera)
            return respuesta

        user = authenticate(request, username=email, password=password)

        if not user:
            # Django rechaza cuentas inactivas en authenticate().
            # Solo revelar el estado cuando la contraseña sea correcta.
            candidato = User.objects.filter(email__iexact=email).first()

            if (
                candidato is not None
                and not candidato.is_active
                and candidato.check_password(password)
            ):
                if not candidato.is_verified:
                    return Response(
                        {
                            'error': 'Tu cuenta está pendiente de activación. Revisa tu correo electrónico.',
                            'code': 'ACCOUNT_NOT_ACTIVATED'
                        },
                        status=status.HTTP_403_FORBIDDEN
                    )

                return Response(
                    {
                        'error': 'Tu cuenta está desactivada. Contacta al administrador.',
                        'code': 'ACCOUNT_DISABLED'
                    },
                    status=status.HTTP_403_FORBIDDEN
                )

            registrar_fallo(email)
            return Response(
                {'error': 'Credenciales incorrectas'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        limpiar_fallos(email)

        if not user.is_active:
            return Response(
                {'error': 'Cuenta desactivada'},
                status=status.HTTP_403_FORBIDDEN
            )

        # ✅ Usamos el serializer personalizado para incluir role, email, user_id en el JWT
        refresh = CustomTokenObtainPairSerializer.get_token(user)

        return Response({
            'user': {
                'id':                user.id,
                'email':             user.email,
                'username':          user.username,
                'first_name':        user.first_name,
                'last_name':         user.last_name,
                'ci':                user.ci,
                'phone':             user.phone,
                'fecha_nacimiento':  user.fecha_nacimiento.isoformat() if hasattr(user.fecha_nacimiento, 'isoformat') else user.fecha_nacimiento,
                'role':              user.role,
                'is_verified':       user.is_verified,
                'profile_completed': user.profile_completed,
            },
            'tokens': {
                'refresh': str(refresh),
                'access':  str(refresh.access_token),
            }
        })


class LogoutView(APIView):
    permission_classes = [AllowAny]
    serializer_class   = LogoutSerializer

    def post(self, request):
        try:
            refresh_token = request.data.get('refresh')
            token = RefreshToken(refresh_token)
            token.blacklist()
            return Response({'message': 'Sesión cerrada correctamente'})
        except Exception:
            return Response(
                {'error': 'Token inválido'},
                status=status.HTTP_400_BAD_REQUEST
            )


class PerfilView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class   = PerfilSerializer

    def get(self, request):
        user = request.user
        return Response({
            'id':                user.id,
            'email':             user.email,
            'username':          user.username,
            'first_name':        user.first_name,
            'last_name':         user.last_name,
            'ci':                user.ci,
            'phone':             user.phone,
            'fecha_nacimiento':  user.fecha_nacimiento.isoformat() if hasattr(user.fecha_nacimiento, 'isoformat') else user.fecha_nacimiento,
            'role':              user.role,
            'is_verified':       user.is_verified,
            'profile_completed': user.profile_completed,
            # ✅ department_id ya no es FK, consultamos si es necesario
            'department_id':     str(user.department_id) if user.department_id else None,
            'created_at':        user.created_at,
        })

    def put(self, request):
        user = request.user
        data = request.data

        # Campos protegidos: no se pueden modificar desde el perfil.
        campos_protegidos = {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "ci": user.ci,
            "email": user.email,
            "username": user.username,
            "role": user.role,
        }

        # Rechazar intentos de cambiar la identidad.
        # Se aceptan valores idénticos por compatibilidad
        # con el frontend actual.
        for campo, actual in campos_protegidos.items():
            if campo in data:
                recibido = data[campo]

                if str(recibido or "") != str(actual or ""):
                    return Response(
                        {
                            "error": (
                                f"No está permitido modificar "
                                f"el campo '{campo}'. "
                                "Solo puedes actualizar tu teléfono."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

        # Solo se permite modificar teléfono y fecha de nacimiento.
        campos_actualizados = []

        if "phone" in data:
            telefono = data["phone"]

            if not isinstance(telefono, str):
                return Response(
                    {"error": "El teléfono debe ser texto."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            telefono = telefono.strip()

            if len(telefono) > 20:
                return Response(
                    {"error": "El teléfono supera los 20 caracteres."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            user.phone = telefono
            campos_actualizados.append("phone")

        if "fecha_nacimiento" in data:
            fecha = data["fecha_nacimiento"]

            try:
                fecha = date.fromisoformat(fecha) if fecha else None
            except (ValueError, TypeError):
                return Response(
                    {"error": "Fecha de nacimiento inválida. Usa AAAA-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if fecha and fecha > date.today():
                return Response(
                    {"error": "La fecha de nacimiento no puede ser futura."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            user.fecha_nacimiento = fecha
            campos_actualizados.append("fecha_nacimiento")

        if campos_actualizados:
            user.save(update_fields=campos_actualizados)

        return Response({
            "id": user.id,
            "email": user.email,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "ci": user.ci,
            "phone": user.phone,
            "fecha_nacimiento": (
                user.fecha_nacimiento.isoformat()
                if user.fecha_nacimiento else None
            ),
            "role": user.role,
            "is_verified": user.is_verified,
            "profile_completed": user.profile_completed,
        })


class CambiarPasswordView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class   = CambiarPasswordSerializer

    def post(self, request):
        user            = request.user
        password_actual = request.data.get('password_actual')
        password_nueva  = request.data.get('password_nueva')

        if not password_actual or not password_nueva:
            return Response(
                {'error': 'Debes enviar password_actual y password_nueva'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not user.check_password(password_actual):
            return Response(
                {'error': 'La contraseña actual es incorrecta'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if len(password_nueva) < 8:
            return Response(
                {'error': 'La nueva contraseña debe tener al menos 8 caracteres'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user.set_password(password_nueva)
        user.save()
        return Response({'message': 'Contraseña actualizada correctamente'})


class ListarUsuariosView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class   = UserSerializer

    def get(self, request):
        if request.user.role not in ['admin', 'superadmin']:
            return Response(
                {'error': 'No tienes permiso'},
                status=status.HTTP_403_FORBIDDEN
            )

        page        = int(request.query_params.get('page',      1))
        page_size   = int(request.query_params.get('page_size', 10))
        search      = request.query_params.get('search', '')
        role_filter = request.query_params.get('role',   '')

        qs = User.objects.order_by('-created_at')

        if request.user.role == 'admin':
            qs = qs.filter(role='citizen')

        if search:
            qs = qs.filter(email__icontains=search)

        if role_filter:
            qs = qs.filter(role=role_filter)

        paginator = Paginator(qs, page_size)
        pagina    = paginator.get_page(page)

        data = [
            {
                'id':          u.id,
                'email':       u.email,
                'username':    u.username,
                'first_name':  u.first_name,
                'last_name':   u.last_name,
                'role':        u.role,
                'is_active':   u.is_active,
                'is_verified': u.is_verified,
                # ✅ ya no navegamos u.department.name
                'department_id': str(u.department_id) if u.department_id else None,
                'created_at':  u.created_at,
            }
            for u in pagina
        ]

        return Response({
            'count':    paginator.count,
            'next':     pagina.has_next(),
            'previous': pagina.has_previous(),
            'results':  data,
        })


class CrearUsuarioStaffAdminView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class   = UserCreateSerializer

    def post(self, request):
        if request.user.role != 'superadmin':
            return Response(
                {'error': 'No tienes permiso'},
                status=status.HTTP_403_FORBIDDEN
            )

        data = request.data
        rol  = data.get('role')

        if rol not in ['staff', 'admin']:
            return Response(
                {'error': 'Solo puedes crear usuarios staff o admin'},
                status=status.HTTP_400_BAD_REQUEST
            )

        required = ['email', 'password', 'username', 'department_id']
        for field in required:
            if not data.get(field):
                return Response(
                    {'error': f'El campo {field} es requerido'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError
        from django.db.models.functions import Lower, Trim

        correo_original = data.get("email")

        if not isinstance(correo_original, str):
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        correo = correo_original.strip().lower()

        try:
            validate_email(correo)

            if len(correo) > 254 or "." not in correo.rsplit("@", 1)[-1]:
                raise ValidationError("Correo inválido")

        except ValidationError:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if User.objects.annotate(
            correo_normalizado=Lower(Trim("email"))
        ).filter(correo_normalizado=correo).exists():
            return Response(
                {'error': 'El email ya está registrado'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # ✅ Verificamos que el departamento existe via HTTP
        token      = request.auth
        department = get_department(data['department_id'], token)
        if not department:
            return Response(
                {'error': 'Departamento no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        user = User.objects.create_user(
            email       = correo,
            username    = data['username'],
            password    = data['password'],
            first_name  = data.get('first_name', ''),
            last_name   = data.get('last_name',  ''),
            role        = rol,
            department_id = data['department_id'],  # ✅ solo el UUID
            is_verified = True,
        )

        return Response({
            'message':    f'Usuario {rol} creado exitosamente',
            'user': {
                'id':         user.id,
                'email':      user.email,
                'role':       user.role,
                'department': department.get('name'),  # ✅ del JSON del microservicio
            }
        }, status=status.HTTP_201_CREATED)


class ToggleActivarUsuarioView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class   = UserSerializer

    def put(self, request, pk):
        if request.user.role not in ['admin', 'superadmin']:
            return Response(
                {'error': 'No tienes permiso'},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            user = User.objects.get(id=pk)
        except User.DoesNotExist:
            return Response(
                {'error': 'Usuario no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        if user == request.user:
            return Response(
                {'error': 'No puedes desactivar tu propia cuenta'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user.is_active = not user.is_active
        user.save()

        estado = 'activado' if user.is_active else 'desactivado'
        return Response({
            'message':   f'Usuario {estado} correctamente',
            'is_active': user.is_active,
        })


class ActivarCuentaView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, token):
        from datetime import timedelta
        from django.db import transaction
        from django.utils import timezone

        mensaje_invalido = {
            "error": (
                "Este enlace ya fue usado, ha expirado o no es válido. "
                "Si ya activaste tu cuenta, inicia sesión. "
                "De lo contrario, solicita uno nuevo."
            ),
            "code": "ACTIVATION_LINK_INVALID",
        }

        with transaction.atomic():
            try:
                user = (
                    User.objects.select_for_update()
                    .get(activation_token=token)
                )
            except User.DoesNotExist:
                return Response(
                    mensaje_invalido,
                    status=status.HTTP_400_BAD_REQUEST
                )

            if user.is_active or user.is_verified:
                return Response(
                    mensaje_invalido,
                    status=status.HTTP_400_BAD_REQUEST
                )

            fecha = user.activation_token_created_at

            if (
                fecha is None
                or timezone.now() > fecha + timedelta(hours=48)
            ):
                user.activation_token = None
                user.activation_token_created_at = None
                user.save(update_fields=[
                    "activation_token",
                    "activation_token_created_at",
                ])

                return Response(
                    mensaje_invalido,
                    status=status.HTTP_400_BAD_REQUEST
                )

            user.is_active = True
            user.is_verified = True
            user.activation_token = None
            user.activation_token_created_at = None

            user.save(update_fields=[
                "is_active",
                "is_verified",
                "activation_token",
                "activation_token_created_at",
            ])

        return Response({
            "message": (
                "Cuenta activada correctamente. "
                "Ya puedes iniciar sesión."
            )
        })


class SolicitarResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = request.data.get('email')
        if not email:
            return Response(
                {'error': 'El email es requerido'},
                status=status.HTTP_400_BAD_REQUEST
            )

        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError
        from django.db.models.functions import Lower, Trim
        import logging

        if not isinstance(email, str) or len(email) > 254:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        correo = email.strip().lower()

        try:
            validate_email(correo)
            if "." not in correo.rsplit("@", 1)[-1]:
                raise ValidationError("Dominio incompleto")
        except ValidationError:
            return Response(
                {"error": "Revisa tu correo electrónico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        import hashlib
        import hmac
        from redis.exceptions import RedisError
        from .activation_resend import LIMITE_LUA
        from .login_throttle import cliente_redis

        huella = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            correo.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        prefijo = "pagos:reset:v1:" + huella

        try:
            permitido, espera = cliente_redis().eval(
                LIMITE_LUA,
                2,
                prefijo + ":cooldown",
                prefijo + ":hora",
            )
        except (RedisError, OSError, KeyError):
            import logging
            logging.getLogger(__name__).exception(
                "PASSWORD_RESET_REDIS_UNAVAILABLE"
            )
            return Response(
                {"error": "Servicio temporalmente no disponible."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        if int(permitido) != 1:
            respuesta = Response(
                {"error": "Demasiadas solicitudes. Intenta más tarde."},
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )
            respuesta["Retry-After"] = str(max(int(espera), 1))
            return respuesta

        coincidencias = list(
            User.objects.annotate(
                correo_normalizado=Lower(Trim("email"))
            ).filter(
                correo_normalizado=correo
            ).order_by("pk")[:2]
        )

        if len(coincidencias) != 1:
            if len(coincidencias) > 1:
                logging.getLogger(__name__).warning(
                    "PASSWORD_RESET_AMBIGUOUS_ACCOUNT"
                )

            return Response({
                "message": "Si el email existe, recibirás un enlace."
            })

        user = coincidencias[0]

        from django.utils import timezone

        token = secrets.token_urlsafe(32)
        user.reset_token = token
        user.reset_token_created_at = timezone.now()
        user.save(update_fields=[
            "reset_token",
            "reset_token_created_at",
        ])

        url_reset = f"{settings.FRONTEND_URL}/reset-password/{token}"
        try:
            enviados = send_mail(
                subject        = "Recuperar contraseña",
                message        = f"Hola {user.first_name},\n\nRecupera tu contraseña aquí:\n{url_reset}",
                from_email     = settings.DEFAULT_FROM_EMAIL,
                recipient_list = [user.email],
                fail_silently  = False,
            )
            if enviados != 1:
                raise RuntimeError("SMTP_NOT_ACCEPTED")

        except Exception as exc:
            import logging

            logging.getLogger(__name__).error(
                "PASSWORD_RESET_EMAIL_FAILED type=%s",
                type(exc).__name__
            )

            return Response({
                "message": "Si el email existe, recibirás un enlace."
            })

        return Response({'message': 'Si el email existe, recibirás un enlace.'})


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        token        = request.data.get('token')
        new_password = request.data.get('password')

        if not token or not new_password:
            return Response(
                {'error': 'Token y nueva contraseña son requeridos'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if len(new_password) < 8:
            return Response(
                {'error': 'La contraseña debe tener al menos 8 caracteres'},
                status=status.HTTP_400_BAD_REQUEST
            )

        from django.db import transaction

        with transaction.atomic():
            try:
                user = User.objects.select_for_update().get(reset_token=token)
            except User.DoesNotExist:
                return Response(
                    {'error': 'Token inválido o expirado'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            from datetime import timedelta
            from django.utils import timezone

            fecha_token = user.reset_token_created_at
            ahora = timezone.now()

            if (
                fecha_token is None
                or fecha_token > ahora
                or ahora >= fecha_token + timedelta(hours=1)
            ):
                return Response(
                    {
                        "error": (
                            "El enlace ha expirado o no es válido. "
                            "Solicita uno nuevo."
                        ),
                        "code": "RESET_LINK_EXPIRED",
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            user.set_password(new_password)
            user.reset_token = None
            user.reset_token_created_at = None

            user.save(update_fields=[
                "password",
                "reset_token",
                "reset_token_created_at",
            ])

            return Response({'message': 'Contraseña actualizada correctamente.'})

def get_resumen_daf_interno():
    """
    Obtiene estadísticas de todos los departamentos
    mediante una sola petición a ms_payments.
    """
    import hmac

    token = os.environ.get("INTERNAL_SERVICE_TOKEN", "")
    if not token:
        raise RuntimeError("Token interno no configurado")

    respuesta = http_requests.get(
        f"{PAYMENTS_SERVICE_URL}/api/payments/internal/resumen-daf/",
        headers={
            "Authorization": f"Internal {token}",
            "Host": settings.PUBLIC_HOST,
        },
        timeout=20,
    )

    respuesta.raise_for_status()
    datos = respuesta.json()

    if not isinstance(datos, dict):
        raise ValueError("Formato incorrecto del resumen DAF")

    return datos

class ResumenDepartamentosView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role != "superadmin":
            return Response(
                {"error": "No tienes permiso"},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            departamentos = get_all_departments(request.auth)

            # Una sola petición para obtener todas las estadísticas.
            resumen_pagos = get_resumen_daf_interno()

            ids_departamentos = [
                str(d["id"]) for d in departamentos
            ]

            # Una consulta a PostgreSQL para los administradores.
            admins = User.objects.filter(
                department_id__in=ids_departamentos,
                role="admin",
            ).values(
                "id",
                "department_id",
                "email",
                "first_name",
                "last_name",
                "is_active",
            )

            admins_por_depto = {
                dept_id: [] for dept_id in ids_departamentos
            }

            for admin in admins:
                dept_id = str(admin["department_id"])

                if dept_id in admins_por_depto:
                    admins_por_depto[dept_id].append({
                        "id": admin["id"],
                        "email": admin["email"],
                        "first_name": admin["first_name"],
                        "last_name": admin["last_name"],
                        "is_active": admin["is_active"],
                    })

            data = []

            for dept in departamentos:
                dept_id = str(dept["id"])

                estadisticas = resumen_pagos.get(dept_id, {})

                data.append({
                    "id": dept_id,
                    "nombre": dept["name"],
                    "admins": admins_por_depto.get(dept_id, []),
                    "total_pagos": estadisticas.get("total_pagos", 0),
                    "pagos_completados": estadisticas.get(
                        "pagos_completados", 0
                    ),
                    "monto_total": estadisticas.get("monto_total", 0),
                })

            return Response(data)

        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "Error cargando resumen del Panel DAF"
            )

            return Response(
                {
                    "error": (
                        "No se pudieron consultar las estadísticas. "
                        "Intente nuevamente."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


class AsignarAdminDepartamentoView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if request.user.role != 'superadmin':
            return Response(
                {'error': 'No tienes permiso'},
                status=status.HTTP_403_FORBIDDEN
            )

        user_id       = request.data.get('user_id')
        department_id = request.data.get('department_id')

        if not user_id or not department_id:
            return Response(
                {'error': 'user_id y department_id son requeridos'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response(
                {'error': 'Usuario no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        # ✅ Verificamos departamento via HTTP
        token      = request.auth
        department = get_department(department_id, token)
        if not department:
            return Response(
                {'error': 'Departamento no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        user.role          = 'admin'
        user.department_id = department_id  # ✅ solo el UUID
        user.save()

        return Response({
            'message':    f'{user.email} asignado como admin de {department["name"]}',
            'user_id':    user.id,
            'email':      user.email,
            'role':       user.role,
            'department': department['name'],
        })


class QuitarAdminDepartamentoView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if request.user.role != 'superadmin':
            return Response(
                {'error': 'No tienes permiso'},
                status=status.HTTP_403_FORBIDDEN
            )

        user_id = request.data.get('user_id')
        if not user_id:
            return Response(
                {'error': 'user_id es requerido'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response(
                {'error': 'Usuario no encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )

        user.role          = 'citizen'
        user.department_id = None  # ✅ limpiamos el UUID
        user.save()

        return Response({
            'message': f'{user.email} ya no es administrador',
            'user_id': user.id,
            'email':   user.email,
            'role':    user.role,
        })

class PagosPorDepartamentoIdView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        auth_header    = request.META.get('HTTP_AUTHORIZATION', '')
        internal_token = os.environ.get('INTERNAL_SERVICE_TOKEN', '')
        if auth_header != f"Internal {internal_token}":
            return Response({'error': 'No autorizado'}, status=status.HTTP_401_UNAUTHORIZED)

        dept_id = request.query_params.get('department_id')
        if not dept_id:
            return Response([])

        try:
            resp_c = http_requests.get(
                f"{settings.CERTIFICATES_SERVICE_URL}/api/certificates/tipos/",
                headers={"Authorization": f"Internal {internal_token}", "Host": settings.PUBLIC_HOST},
                timeout=5
            )
            cert_ids_dept = []
            if resp_c.status_code == 200:
                cert_ids_dept = [
                    c['id'] for c in resp_c.json()
                    if c.get('department', {}).get('id') == str(dept_id)
                ]

            resp_s = http_requests.get(
                f"{settings.SOLICITUDES_SERVICE_URL}/api/solicitudes/admin/todas/",
                headers={"Authorization": f"Internal {internal_token}", "Host": settings.PUBLIC_HOST},
                timeout=30
            )
            solic_ids_dept = []
            if resp_s.status_code == 200:
                solic_ids_dept = [
                    s['id'] for s in resp_s.json()
                    if s.get('certificate_type_id') in cert_ids_dept
                ]

            pagos = Payment.objects.filter(estado__in=['en_proceso', 'pagado'])
            data = []
            for p in pagos:
                if any(sid in solic_ids_dept for sid in (p.solicitud_ids or [])):
                    data.append({'id': p.id, 'estado': p.estado, 'monto': float(p.monto)})
            return Response(data)
        except Exception:
            return Response([])