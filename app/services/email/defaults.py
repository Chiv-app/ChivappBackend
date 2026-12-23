"""Default email templates seeded on startup. Admin can edit via panel."""

from __future__ import annotations

from app.services.email.email_builder import build_email_layout

APP_NAME = "Chivapp"

EMAIL_TEMPLATE_DEFAULTS: list[dict] = [
    {
        "slug": "welcome",
        "name": "Bienvenida",
        "description": "Se envía al crear una cuenta con correo y contraseña.",
        "subject": "¡Bienvenido a Chivapp, {{user_name}}!",
        "available_variables": [
            "user_name",
            "user_email",
            "app_name",
            "login_url",
        ],
        "html_body": build_email_layout(
            category_badge="Bienvenida",
            badge_bg="#DCFCE7",
            badge_color="#15803D",
            title="¡Bienvenido a {{app_name}}!",
            greeting="Hola {{user_name}},",
            lead_text="Tu cuenta ha sido creada exitosamente con el correo <strong>{{user_email}}</strong>. Desde Chivapp puedes descubrir músicos, gestionar reservas y coordinar tus presentaciones.",
            info_items=[
                ("Correo registrado", "{{user_email}}"),
                ("Plataforma", "{{app_name}}"),
            ],
            cta_label="Ir a Chivapp",
            cta_url="{{login_url}}",
            secondary_note="Si no creaste esta cuenta, puedes ignorar este mensaje.",
        ),
        "text_body": """
Hola {{user_name}},

¡Bienvenido a {{app_name}}!

Tu cuenta quedó creada con el correo {{user_email}}.

Ingresa aquí: {{login_url}}

Si no creaste esta cuenta, ignora este mensaje.
""".strip(),
    },
    {
        "slug": "email_verification",
        "name": "Verificación de correo",
        "description": "Enlace para confirmar el correo electrónico de la cuenta.",
        "subject": "Confirma tu correo en {{app_name}}",
        "available_variables": [
            "user_name",
            "user_email",
            "app_name",
            "action_url",
            "expires_hours",
        ],
        "html_body": build_email_layout(
            category_badge="Seguridad",
            badge_bg="#FEF3C7",
            badge_color="#92400E",
            title="Confirma tu correo electrónico",
            greeting="Hola {{user_name}},",
            lead_text="Para activar tu cuenta en {{app_name}} y mantenerla protegida, confirma que esta dirección de correo te pertenece pulsando el siguiente botón:",
            cta_label="Verificar mi correo",
            cta_url="{{action_url}}",
            secondary_note="⏳ Este enlace expira en {{expires_hours}} horas. Si no creaste una cuenta, puedes ignorar este mensaje.",
        ),
        "text_body": """
Hola {{user_name}},

Confirma tu correo en {{app_name}} visitando:
{{action_url}}

El enlace expira en {{expires_hours}} horas.
Si no creaste una cuenta, ignora este mensaje.
""".strip(),
    },
    {
        "slug": "password_reset",
        "name": "Restablecer contraseña",
        "description": "Enlace para crear una nueva contraseña.",
        "subject": "Restablece tu contraseña en {{app_name}}",
        "available_variables": [
            "user_name",
            "user_email",
            "app_name",
            "action_url",
            "expires_hours",
        ],
        "html_body": build_email_layout(
            category_badge="Seguridad",
            badge_bg="#FEE2E2",
            badge_color="#991B1B",
            title="Restablece tu contraseña",
            greeting="Hola {{user_name}},",
            lead_text="Recibimos una solicitud para restablecer la contraseña asociada a <strong>{{user_email}}</strong>. Haz clic en el botón para crear tu nueva contraseña:",
            cta_label="Crear nueva contraseña",
            cta_url="{{action_url}}",
            secondary_note="⏳ El enlace expira en {{expires_hours}} horas. Si tú no solicitaste este cambio, no te preocupes; tu cuenta sigue segura y puedes ignorar este mensaje.",
        ),
        "text_body": """
Hola {{user_name}},

Restablece tu contraseña en {{app_name}}:
{{action_url}}

El enlace expira en {{expires_hours}} horas.
Si no solicitaste este cambio, ignora este mensaje.
""".strip(),
    },
    {
        "slug": "ensemble_invite",
        "name": "Invitación a integrante",
        "description": "Un líder invita a alguien a unirse a su agrupación.",
        "subject": "{{leader_name}} te invitó a unirte a su agrupación en {{app_name}}",
        "available_variables": [
            "member_name",
            "member_email",
            "leader_name",
            "app_name",
            "action_url",
            "expires_days",
            "specialties",
        ],
        "html_body": build_email_layout(
            category_badge="Agrupación",
            badge_bg="#EDE9FE",
            badge_color="#5B21B6",
            title="Te invitaron a una agrupación musical",
            greeting="Hola {{member_name}},",
            lead_text="<strong>{{leader_name}}</strong> te agregó como integrante en {{app_name}}. Crea tu contraseña para activar tu cuenta, ver convocatorias y coordinar tus presentaciones:",
            info_items=[
                ("Líder / Grupo", "{{leader_name}}"),
                ("Especialidades", "{{specialties}}"),
            ],
            cta_label="Crear mi contraseña y unirme",
            cta_url="{{action_url}}",
            secondary_note="⏳ El enlace de invitación expira en {{expires_days}} días.",
        ),
        "text_body": """
Hola {{member_name}},

{{leader_name}} te invitó a unirte a su agrupación en {{app_name}}.
Especialidades: {{specialties}}

Crea tu contraseña aquí:
{{action_url}}

El enlace expira en {{expires_days}} días.
""".strip(),
    },
    {
        "slug": "booking_member_invite",
        "name": "Convocatoria a evento",
        "description": "Un líder convoca a un integrante para un evento confirmado.",
        "subject": "Convocatoria: {{leader_name}} te convocó a {{event_type}}",
        "available_variables": [
            "member_name",
            "leader_name",
            "app_name",
            "event_type",
            "event_date",
            "event_time",
            "event_location",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Convocatoria",
            badge_bg="#FEF9C3",
            badge_color="#854D0E",
            title="Nueva convocatoria para evento",
            greeting="Hola {{member_name}},",
            lead_text="<strong>{{leader_name}}</strong> te ha convocado a una presentación en {{app_name}}. Revisa los datos y confirma tu asistencia:",
            info_items=[
                ("Tipo de evento", "{{event_type}}"),
                ("Fecha", "{{event_date}}"),
                ("Hora de inicio", "{{event_time}} (Hora Perú)"),
                ("Ubicación", "{{event_location}}"),
            ],
            cta_label="Ver convocatoria y responder",
            cta_url="{{action_url}}",
            secondary_note="Por favor responde a la brevedad para que el líder pueda cerrar la formación del grupo.",
        ),
        "text_body": """
Hola {{member_name}},

{{leader_name}} te convocó a {{event_type}}.
Fecha: {{event_date}}
Hora: {{event_time}} (Hora Perú)
Ubicación: {{event_location}}

Responde aquí: {{action_url}}
""".strip(),
    },
    {
        "slug": "booking_request_received",
        "name": "Solicitud de cotización recibida",
        "description": "Se envia al cliente cuando genera una solicitud de cotización confirmando la recepcion.",
        "subject": "Solicitud de cotización enviada al músico para {{event_type}}",
        "available_variables": [
            "contractor_name",
            "musician_name",
            "app_name",
            "event_type",
            "event_date",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Solicitud Recibida",
            badge_bg="#E0F2FE",
            badge_color="#0369A1",
            title="¡Hemos recibido tu solicitud!",
            greeting="Hola {{contractor_name}},",
            lead_text="Hemos notificado a <strong>{{musician_name}}</strong> sobre tu interés para el evento de {{event_type}} programado para el {{event_date}}.",
            cta_label="Ver estado de mi solicitud",
            cta_url="{{action_url}}",
            secondary_note="Te avisaremos por este medio en cuanto el músico responda con su cotización.",
        ),
        "text_body": """
Hola {{contractor_name}},

Hemos notificado a {{musician_name}} sobre tu solicitud para {{event_type}} el {{event_date}}.

Puedes ver el estado de tu solicitud aquí:
{{action_url}}

Te avisaremos cuando el músico responda.
""".strip(),
    },
    {
        "slug": "booking_new_request",
        "name": "Nueva solicitud de cotización",
        "description": "Se envía al músico cuando un cliente genera una solicitud de cotización.",
        "subject": "¡Nueva solicitud de {{contractor_name}} para {{event_type}} en {{app_name}}!",
        "available_variables": [
            "musician_name",
            "contractor_name",
            "app_name",
            "event_type",
            "event_date",
            "event_time",
            "event_location",
            "event_description",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Nueva Solicitud",
            badge_bg="#E0F2FE",
            badge_color="#0369A1",
            title="¡Tienes una nueva solicitud de cotización!",
            greeting="Hola {{musician_name}},",
            lead_text="El cliente <strong>{{contractor_name}}</strong> está interesado en tu agrupación y te ha enviado una solicitud de cotización en {{app_name}}:",
            info_items=[
                ("Cliente", "{{contractor_name}}"),
                ("Tipo de evento", "{{event_type}}"),
                ("Fecha del evento", "{{event_date}}"),
                ("Hora de inicio", "{{event_time}} (Hora Perú)"),
                ("Lugar / Dirección", "{{event_location}}"),
                ("Detalles / Mensaje", "{{event_description}}"),
            ],
            cta_label="Ver solicitud y cotizar",
            cta_url="{{action_url}}",
            secondary_note="Responde a tiempo para asegurar la reserva y brindar un excelente servicio.",
        ),
        "text_body": """
Hola {{musician_name}},

El cliente {{contractor_name}} te ha enviado una nueva solicitud de cotización en {{app_name}}:

Tipo de evento: {{event_type}}
Fecha: {{event_date}}
Hora: {{event_time}} (Hora Perú)
Ubicación: {{event_location}}
Detalles: {{event_description}}

Revisa la solicitud y envía tu cotización aquí:
{{action_url}}
""".strip(),
    },
    {
        "slug": "profile_approved",
        "name": "Perfil verificado y aprobado",
        "description": "Se envía al usuario cuando su perfil de músico o contratista es aprobado por el administrador.",
        "subject": "¡Felicidades {{user_name}}! Tu perfil ha sido verificado en {{app_name}}",
        "available_variables": [
            "user_name",
            "role_label",
            "app_name",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Verificación",
            badge_bg="#DCFCE7",
            badge_color="#15803D",
            title="¡Tu perfil ha sido verificado!",
            greeting="Hola {{user_name}},",
            lead_text="Nos alegra informarte que el equipo de {{app_name}} revisó y verificó tu perfil de <strong>{{role_label}}</strong>. Desde ahora muestra la etiqueta «Verificado».",
            info_items=[
                ("Estado", "Verificado y Aprobado"),
                ("Tipo de perfil", "{{role_label}}"),
                ("Plataforma", "{{app_name}}"),
            ],
            cta_label="Ir a mi panel",
            cta_url="{{action_url}}",
            secondary_note="La etiqueta «Verificado» da más confianza a quien te quiere contratar.",
        ),
        "text_body": """
Hola {{user_name}},

Nos alegra informarte que el equipo de {{app_name}} revisó y verificó tu perfil de {{role_label}}. Desde ahora muestra la etiqueta «Verificado».

Puedes acceder a tu panel aquí:
{{action_url}}
""".strip(),
    },
    {
        "slug": "profile_rejected",
        "name": "Perfil requiere correcciones",
        "description": "Se envía al usuario cuando su perfil requiere correcciones tras la revisión del administrador.",
        "subject": "Tu perfil de {{role_label}} requiere correcciones en {{app_name}}",
        "available_variables": [
            "user_name",
            "role_label",
            "reason",
            "app_name",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Revisión de Perfil",
            badge_bg="#FEF3C7",
            badge_color="#92400E",
            title="Tu perfil requiere algunos ajustes",
            greeting="Hola {{user_name}},",
            lead_text="El equipo de {{app_name}} revisó tu perfil de <strong>{{role_label}}</strong> y solicita que realices las siguientes correcciones antes de poder verificarlo:",
            info_items=[
                ("Tipo de perfil", "{{role_label}}"),
                ("Motivo / Ajuste requerido", "{{reason}}"),
            ],
            cta_label="Editar y corregir mi perfil",
            cta_url="{{action_url}}",
            secondary_note="Una vez que apliques los cambios, vuelve a enviar tu perfil para completar la verificación.",
        ),
        "text_body": """
Hola {{user_name}},

El equipo de {{app_name}} revisó tu perfil de {{role_label}} y solicita que realices unas correcciones antes de poder verificarlo:

Motivo / Ajuste:
{{reason}}

Edita y corrige tu perfil aquí:
{{action_url}}
""".strip(),
    },
    {
        "slug": "profile_unpublished",
        "name": "Perfil despublicado temporalmente",
        "description": "Se envía al usuario cuando un administrador despublica su perfil.",
        "subject": "Tu perfil de {{role_label}} fue despublicado en {{app_name}}",
        "available_variables": [
            "user_name",
            "role_label",
            "reason",
            "app_name",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Moderación de Perfil",
            badge_bg="#FEE2E2",
            badge_color="#991B1B",
            title="Tu perfil ya no es visible en el directorio",
            greeting="Hola {{user_name}},",
            lead_text="El equipo de {{app_name}} despublicó temporalmente tu perfil de <strong>{{role_label}}</strong> por el siguiente motivo:",
            info_items=[
                ("Tipo de perfil", "{{role_label}}"),
                ("Motivo", "{{reason}}"),
            ],
            cta_label="Revisar y corregir mi perfil",
            cta_url="{{action_url}}",
            secondary_note="Realiza los ajustes necesarios y vuelve a enviar tu perfil a revisión para volver a aparecer en el directorio.",
        ),
        "text_body": """
Hola {{user_name}},

El equipo de {{app_name}} despublicó temporalmente tu perfil de {{role_label}}.

Motivo:
{{reason}}

Revisa y corrige tu perfil aquí para volver a enviarlo a revisión:
{{action_url}}
""".strip(),
    },
    {
        "slug": "account_unverified",
        "name": "Verificación de cuenta removida",
        "description": "Se envía al usuario cuando un administrador retira la verificación de su cuenta.",
        "subject": "Actualización sobre la verificación de tu cuenta en {{app_name}}",
        "available_variables": [
            "user_name",
            "reason",
            "app_name",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Verificación de Cuenta",
            badge_bg="#FEE2E2",
            badge_color="#991B1B",
            title="La verificación de tu cuenta fue removida",
            greeting="Hola {{user_name}},",
            lead_text="El equipo de {{app_name}} retiró temporalmente la verificación de tu cuenta por el siguiente motivo:",
            info_items=[
                ("Motivo", "{{reason}}"),
            ],
            cta_label="Revisar mi perfil",
            cta_url="{{action_url}}",
            secondary_note="Mientras tu cuenta no esté verificada, tu perfil no será visible públicamente. Revisa tus datos o contacta a soporte si necesitas ayuda.",
        ),
        "text_body": """
Hola {{user_name}},

El equipo de {{app_name}} retiró temporalmente la verificación de tu cuenta.

Motivo:
{{reason}}

Revisa tu perfil aquí:
{{action_url}}
""".strip(),
    },
    {
        "slug": "booking_quoted",
        "name": "Cotización recibida",
        "description": "Se envía al contratista cuando el músico responde su solicitud con una cotización.",
        "subject": "¡{{musician_name}} te ha enviado una cotización en {{app_name}}!",
        "available_variables": [
            "contractor_name",
            "musician_name",
            "app_name",
            "event_type",
            "price",
            "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Cotización Recibida",
            badge_bg="#E0F2FE",
            badge_color="#0369A1",
            title="¡Tienes una cotización para tu evento!",
            greeting="Hola {{contractor_name}},",
            lead_text="<strong>{{musician_name}}</strong> ha respondido a tu solicitud para el evento <strong>{{event_type}}</strong> con una cotización:",
            info_items=[
                ("Músico / Agrupación", "{{musician_name}}"),
                ("Tipo de evento", "{{event_type}}"),
                ("Monto cotizado", "S/ {{price}}"),
            ],
            cta_label="Ver cotización y confirmar",
            cta_url="{{action_url}}",
            secondary_note="Revisa la cotización en Chivapp para aceptar el contrato y asegurar la fecha de tu evento.",
        ),
        "text_body": """
Hola {{contractor_name}},

{{musician_name}} ha respondido a tu solicitud para el evento {{event_type}} con una cotización de S/ {{price}}.

Revisa la cotización y confirma tu reserva aquí:
{{action_url}}
""".strip(),
    },
    {
        "slug": "booking_review_reminder",
        "name": "Recordatorio de reseña del evento",
        "description": "Se envía 5 horas después de iniciar el evento para pedir una reseña.",
        "subject": "Tu evento ha finalizado, ¡déjanos tu reseña!",
        "available_variables": ["user_name", "other_party_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Reseña Pendiente",
            title="¿Cómo estuvo el evento?",
            greeting="Hola {{user_name}}",
            lead_text="Esperamos que tu evento haya sido un éxito. Ha llegado el momento de calificar la experiencia con {{other_party_name}}.",
            body_extra_html="<p>Las reseñas ayudan a mantener la confianza y seguridad en nuestra comunidad. ¡Te tomará menos de un minuto!</p>",
            cta_label="Dejar mi reseña",
            cta_url="{{action_url}}",
        ),
        "text_body": """
Hola {{user_name}},

Esperamos que el evento haya sido un éxito.
Por favor, tómate un minuto para calificar tu experiencia con {{other_party_name}}.

Déjanos tu reseña aquí:
{{action_url}}
""",
    },
    {
        "slug": "booking_confirmed_musician",
        "name": "Reserva confirmada (Músico)",
        "description": "Se envía al músico cuando el contratista realiza el pago y se confirma la reserva.",
        "subject": "¡Reserva confirmada! {{event_type}}",
        "available_variables": ["musician_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Confirmado",
            title="¡Tienes un nuevo evento confirmado!",
            greeting="Hola {{musician_name}}",
            lead_text="El contratista ha completado el pago total para tu evento de {{event_type}}. ¡La reserva está oficialmente confirmada!",
            body_extra_html="<p>Puedes revisar los detalles del evento, ubicación y horario desde tu panel.</p>",
            cta_label="Ver evento",
            cta_url="{{action_url}}",
        ),
        "text_body": """
Hola {{musician_name}},

El contratista ha completado el pago para tu evento de {{event_type}}. ¡La reserva está confirmada!

Revisa los detalles aquí:
{{action_url}}
""",
    },
    {
        "slug": "booking_confirmed_contractor",
        "name": "Reserva confirmada (Contratista)",
        "description": "Se envía al contratista después de realizar el pago total.",
        "subject": "Pago exitoso - Reserva confirmada",
        "available_variables": ["contractor_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Confirmado",
            title="¡Tu evento está asegurado!",
            greeting="Hola {{contractor_name}}",
            lead_text="Hemos recibido tu pago para el evento de {{event_type}} exitosamente.",
            body_extra_html="<p>Tu dinero está seguro. El músico ya fue notificado y puedes coordinar los últimos detalles desde el chat de tu reserva.</p>",
            cta_label="Ver mi reserva",
            cta_url="{{action_url}}",
        ),
        "text_body": """
Hola {{contractor_name}},

Hemos recibido tu pago para el evento de {{event_type}}. ¡La reserva está confirmada!

Revisa los detalles y coordina por el chat aquí:
{{action_url}}
""",
    },
    {
        "slug": "booking_member_accepted_leader",
        "name": "Integrante aceptó invitación al evento",
        "description": "Se envía al músico líder cuando un integrante acepta ir al evento.",
        "subject": "{{member_name}} confirmó su asistencia al evento",
        "available_variables": ["leader_name", "member_name", "event_type", "event_date", "event_time", "app_name"],
        "html_body": build_email_layout(
            category_badge="Equipo actualizado",
            title="Integrante confirmado",
            greeting="Hola {{leader_name}}",
            lead_text="{{member_name}} acaba de aceptar tu invitación para participar en el evento de {{event_type}}.",
            body_extra_html="<p><strong>Fecha:</strong> {{event_date}}<br><strong>Hora:</strong> {{event_time}}</p><p>El integrante ya tiene acceso a los detalles y al chat de coordinación.</p>",
        ),
        "text_body": """
Hola {{leader_name}},

{{member_name}} ha aceptado participar en tu evento de {{event_type}} el {{event_date}} a las {{event_time}}.
""",
    },
    {
        "slug": "booking_quote_updated",
        "name": "Cotización de reserva actualizada",
        "description": "Se envía al contratista cuando el músico actualiza la cotización.",
        "subject": "¡{{musician_name}} ha actualizado la cotización en {{app_name}}!",
        "available_variables": ["contractor_name", "musician_name", "app_name", "event_type", "price", "action_url"],
        "html_body": build_email_layout(
            category_badge="Cotización Actualizada",
            title="Cotización actualizada",
            greeting="Hola {{contractor_name}},",
            lead_text="<strong>{{musician_name}}</strong> ha actualizado la cotización para el evento <strong>{{event_type}}</strong>.",
            info_items=[
                ("Músico / Agrupación", "{{musician_name}}"),
                ("Tipo de evento", "{{event_type}}"),
                ("Monto actualizado", "S/ {{price}}"),
            ],
            cta_label="Ver cotización y confirmar",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{contractor_name}},

{{musician_name}} ha actualizado la cotización para tu evento de {{event_type}} a S/ {{price}}.

Revisa la cotización y confirma tu reserva aquí:
{{action_url}}"""
    },
    {
        "slug": "booking_quote_accepted",
        "name": "Cotización de reserva aceptada",
        "description": "Se envía al músico cuando el contratista acepta la cotización.",
        "subject": "¡{{contractor_name}} ha aceptado tu cotización en {{app_name}}!",
        "available_variables": ["musician_name", "contractor_name", "app_name", "event_type", "price", "action_url"],
        "html_body": build_email_layout(
            category_badge="Cotización Aceptada",
            title="¡Cotización aceptada!",
            greeting="Hola {{musician_name}},",
            lead_text="<strong>{{contractor_name}}</strong> ha aceptado tu cotización para el evento <strong>{{event_type}}</strong> por S/ {{price}}.",
            body_extra_html="<p>El contratista está procediendo con el pago.</p>",
            cta_label="Ver reserva",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{musician_name}},

{{contractor_name}} ha aceptado tu cotización para el evento {{event_type}}.

Está procediendo con el pago.

Ver detalles:
{{action_url}}"""
    },
    {
        "slug": "payment_validated_contractor",
        "name": "Pago exitoso (Contratista)",
        "description": "Se envía al contratista después de procesar su pago.",
        "subject": "Pago exitoso - Reserva confirmada",
        "available_variables": ["contractor_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Confirmado",
            title="¡Tu evento está asegurado!",
            greeting="Hola {{contractor_name}},",
            lead_text="Hemos recibido tu pago para el evento de {{event_type}} exitosamente.",
            body_extra_html="<p>Tu dinero está seguro. El músico ya fue notificado.</p>",
            cta_label="Ver mi reserva",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{contractor_name}},

Hemos recibido tu pago para el evento de {{event_type}}.

Revisa los detalles aquí:
{{action_url}}"""
    },
    {
        "slug": "payment_validated_musician",
        "name": "Pago validado (Músico)",
        "description": "Se envía al músico cuando se valida el pago del evento.",
        "subject": "¡Pago validado y reserva confirmada! {{event_type}}",
        "available_variables": ["musician_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Confirmado",
            title="¡Tienes un nuevo evento confirmado!",
            greeting="Hola {{musician_name}},",
            lead_text="El pago para tu evento de {{event_type}} ha sido procesado exitosamente. ¡La reserva está confirmada!",
            cta_label="Ver evento",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{musician_name}},

El pago para tu evento de {{event_type}} ha sido procesado. ¡La reserva está confirmada!

Ver detalles:
{{action_url}}"""
    },
    {
        "slug": "payment_rejected",
        "name": "Pago rechazado",
        "description": "Se envía al contratista cuando falla el pago.",
        "subject": "Problema con tu pago de reserva - {{event_type}}",
        "available_variables": ["user_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Atención",
            badge_bg="#FEF2F2",
            badge_color="#991B1B",
            title="Hubo un problema con tu pago",
            greeting="Hola {{user_name}},",
            lead_text="Tuvimos un inconveniente al procesar tu pago para el evento de {{event_type}}.",
            body_extra_html="<p>Por favor, intenta realizar el pago nuevamente para asegurar tu reserva.</p>",
            cta_label="Reintentar pago",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{user_name}},

Tuvimos un inconveniente al procesar tu pago para el evento de {{event_type}}.

Por favor, inténtalo nuevamente aquí:
{{action_url}}"""
    },
    {
        "slug": "booking_rejected",
        "name": "Reserva rechazada",
        "description": "Se envía cuando se rechaza una solicitud.",
        "subject": "Actualización sobre tu reserva de {{event_type}}",
        "available_variables": ["user_name", "other_party_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Reserva Rechazada",
            badge_bg="#F1F5F9",
            badge_color="#475569",
            title="Reserva rechazada",
            greeting="Hola {{user_name}},",
            lead_text="La solicitud para el evento de {{event_type}} con <strong>{{other_party_name}}</strong> ha sido rechazada.",
            cta_label="Ver detalles",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{user_name}},

La solicitud para el evento de {{event_type}} con {{other_party_name}} ha sido rechazada.

Ver detalles:
{{action_url}}"""
    },
    {
        "slug": "booking_cancelled",
        "name": "Reserva cancelada",
        "description": "Se envía cuando se cancela una reserva confirmada.",
        "subject": "Reserva cancelada - {{event_type}}",
        "available_variables": ["user_name", "other_party_name", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Cancelado",
            badge_bg="#FEF2F2",
            badge_color="#991B1B",
            title="Reserva cancelada",
            greeting="Hola {{user_name}},",
            lead_text="La reserva para el evento de {{event_type}} con <strong>{{other_party_name}}</strong> ha sido cancelada.",
            cta_label="Ver detalles",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{user_name}},

La reserva para el evento de {{event_type}} con {{other_party_name}} ha sido cancelada.

Ver detalles:
{{action_url}}"""
    },
    {
        "slug": "booking_reschedule",
        "name": "Cambio de fecha de una reserva",
        "description": "Se envía a ambas partes en cada paso: propuesta, aceptación, rechazo, retiro o vencimiento.",
        "subject": "{{headline}} - {{event_type}}",
        "available_variables": [
            "user_name", "headline", "message", "event_type", "current_schedule",
            "proposed_schedule", "refund_note", "app_name", "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Cambio de fecha",
            badge_bg="#FEF9C3",
            badge_color="#854D0E",
            title="{{headline}}",
            greeting="Hola {{user_name}},",
            lead_text="{{message}}",
            info_items=[
                ("Evento", "{{event_type}}"),
                ("Antes", "{{current_schedule}}"),
                ("Propuesta", "{{proposed_schedule}}"),
            ],
            cta_label="Ver la reserva",
            cta_url="{{action_url}}",
            secondary_note="{{refund_note}}",
        ),
        "text_body": """Hola {{user_name}},

{{message}}

Evento: {{event_type}}
Antes: {{current_schedule}}
Propuesta: {{proposed_schedule}}

{{refund_note}}

Ver la reserva:
{{action_url}}"""
    },
    {
        "slug": "booking_member_reschedule",
        "name": "Cambio de fecha para integrantes",
        "description": "Cambió la fecha de un show: el integrante debe volver a confirmar.",
        "subject": "Cambió la fecha: {{event_type}} con {{leader_name}}",
        "available_variables": [
            "member_name", "leader_name", "event_type", "current_schedule",
            "proposed_schedule", "event_location", "app_name", "action_url",
        ],
        "html_body": build_email_layout(
            category_badge="Cambio de fecha",
            badge_bg="#FEF9C3",
            badge_color="#854D0E",
            title="Cambió la fecha del show",
            greeting="Hola {{member_name}},",
            lead_text="El show con <strong>{{leader_name}}</strong> tiene nueva fecha. Confirma otra vez si puedes ir:",
            info_items=[
                ("Evento", "{{event_type}}"),
                ("Antes", "{{current_schedule}}"),
                ("Ahora", "{{proposed_schedule}}"),
                ("Lugar", "{{event_location}}"),
            ],
            cta_label="Confirmar si puedo ir",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{member_name}},

El show con {{leader_name}} tiene nueva fecha. Confirma otra vez si puedes ir.

Evento: {{event_type}}
Antes: {{current_schedule}}
Ahora: {{proposed_schedule}}
Lugar: {{event_location}}

Responde aquí: {{action_url}}"""
    },
    {
        "slug": "login_otp",
        "name": "Código de Inicio de Sesión",
        "description": "Se envía al usuario con el código temporal para iniciar sesión.",
        "subject": "Tu código de acceso para {{app_name}}",
        "available_variables": ["user_name", "app_name", "otp_code"],
        "html_body": build_email_layout(
            category_badge="Acceso",
            badge_bg="#EFF6FF",
            badge_color="#1E3A8A",
            title="Código de inicio de sesión",
            greeting="Hola {{user_name}},",
            lead_text="Tu código de verificación de 6 dígitos para acceder a tu cuenta es:",
            body_extra_html="<div style='text-align: center; margin: 32px 0;'><span style='font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #0F172A;'>{{otp_code}}</span></div><p>Este código expira en 10 minutos. Si no solicitaste este acceso, puedes ignorar este correo.</p>",
            cta_label=None,
            cta_url=None,
        ),
        "text_body": """Hola {{user_name}},

Tu código de verificación para acceder a {{app_name}} es:
{{otp_code}}

Este código expira en 10 minutos.
"""
    },
    {
        "slug": "payout_data_changed",
        "name": "Cambio de datos de cobro",
        "description": "Aviso de seguridad al músico cuando se modifican sus datos de cobro.",
        "subject": "Cambiaron tus datos de cobro en {{app_name}}",
        "available_variables": ["user_name", "app_name", "changed_fields", "support_email"],
        "html_body": build_email_layout(
            category_badge="Seguridad",
            badge_bg="#FEF2F2",
            badge_color="#991B1B",
            title="Cambiaron tus datos de cobro",
            greeting="Hola {{user_name}},",
            lead_text="Se modificaron los datos con los que recibes tus pagos: {{changed_fields}}.",
            body_extra_html="<p>Si fuiste tú, no tienes que hacer nada. Si no reconoces este cambio, cambia tu contraseña de inmediato y escríbenos a {{support_email}} para que revisemos tu cuenta antes de enviar un pago.</p>",
            cta_label=None,
            cta_url=None,
        ),
        "text_body": """Hola {{user_name}},

Se modificaron los datos con los que recibes tus pagos en {{app_name}}: {{changed_fields}}.

Si fuiste tú, no tienes que hacer nada. Si no reconoces este cambio, cambia tu contraseña de inmediato y escríbenos a {{support_email}} para que revisemos tu cuenta antes de enviar un pago.
"""
    },
    {
        "slug": "booking_refund_sent",
        "name": "Reembolso enviado",
        "description": "Se envía al contratante cuando Chivapp le transfirió el reembolso de una reserva cancelada.",
        "subject": "Te enviamos tu reembolso de S/ {{amount}}",
        "available_variables": ["user_name", "amount", "reference", "event_type", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Reembolso",
            badge_bg="#ECFDF5",
            badge_color="#065F46",
            title="Tu reembolso fue enviado",
            greeting="Hola {{user_name}},",
            lead_text="Te transferimos <strong>S/ {{amount}}</strong> por la reserva cancelada de {{event_type}}. Referencia de la operación: <strong>{{reference}}</strong>.",
            body_extra_html="<p>Según tu banco o billetera, puede tardar unas horas en verse reflejado. Si no lo ves en 48 horas, escríbenos a soporte@chiv.app con la referencia.</p>",
            cta_label="Ver la reserva",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{user_name}},

Te transferimos S/ {{amount}} por la reserva cancelada de {{event_type}}.
Referencia de la operación: {{reference}}

Según tu banco o billetera, puede tardar unas horas en verse reflejado. Si no lo ves en 48 horas, escríbenos a soporte@chiv.app con la referencia.

Ver la reserva:
{{action_url}}"""
    },
    {
        "slug": "support_reply",
        "name": "Respuesta de soporte",
        "description": "Se envía a quien escribió a soporte (con o sin cuenta) cuando un administrador responde.",
        "subject": "Respondimos tu mensaje",
        "available_variables": ["user_name", "message", "response", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Soporte",
            title="Respondimos tu mensaje",
            greeting="Hola {{user_name}},",
            lead_text='<span style="white-space: pre-line;">{{response}}</span>',
            info_items=[("Tu mensaje", "{{message}}")],
            cta_label="Ir a {{app_name}}",
            cta_url="{{action_url}}",
            secondary_note="Si necesitas algo más, vuelve a escribirnos desde el botón de ayuda o a soporte@chiv.app.",
        ),
        "text_body": """Hola {{user_name}},

{{response}}

Tu mensaje:
{{message}}

Si necesitas algo más, vuelve a escribirnos desde el botón de ayuda o a soporte@chiv.app.
{{action_url}}"""
    },
    {
        "slug": "ensemble_join_request",
        "name": "Invitación a una agrupación (músico con cuenta)",
        "description": "Se envía a un músico que ya tiene cuenta cuando un líder lo invita a su agrupación. Debe aceptar o rechazar.",
        "subject": "{{leader_name}} te invitó a su agrupación en {{app_name}}",
        "available_variables": ["member_name", "leader_name", "app_name", "action_url", "specialties"],
        "html_body": build_email_layout(
            category_badge="Agrupación",
            badge_bg="#EDE9FE",
            badge_color="#5B21B6",
            title="Te invitaron a una agrupación",
            greeting="Hola {{member_name}},",
            lead_text="<strong>{{leader_name}}</strong> quiere sumarte como integrante en {{app_name}}. No pasa nada hasta que tú aceptes: entra a tu panel y elige si te unes o no.",
            info_items=[
                ("Líder / Grupo", "{{leader_name}}"),
                ("Especialidades", "{{specialties}}"),
            ],
            cta_label="Responder la invitación",
            cta_url="{{action_url}}",
            secondary_note="Si no conoces a esta persona, puedes rechazar la invitación o ignorar este correo.",
        ),
        "text_body": """Hola {{member_name}},

{{leader_name}} quiere sumarte como integrante en {{app_name}}.
No pasa nada hasta que tú aceptes: entra a tu panel y elige si te unes o no.

Especialidades: {{specialties}}

Responder la invitación:
{{action_url}}

Si no conoces a esta persona, puedes rechazar la invitación o ignorar este correo."""
    },
    {
        "slug": "musician_payout_completed",
        "name": "Pago al músico realizado",
        "description": "Se envía al músico cuando Chivapp le transfirió el pago de una reserva o un retiro.",
        "subject": "Te pagamos S/ {{amount}}",
        "available_variables": ["user_name", "amount", "paid_date", "booking_id", "app_name", "action_url"],
        "html_body": build_email_layout(
            category_badge="Pago",
            badge_bg="#ECFDF5",
            badge_color="#065F46",
            title="Tu pago fue enviado",
            greeting="Hola {{user_name}},",
            lead_text="Te transferimos <strong>S/ {{amount}}</strong> el {{paid_date}}. Referencia: <strong>{{booking_id}}</strong>.",
            body_extra_html="<p>Según tu banco o billetera, puede tardar unas horas en verse reflejado. Si no lo ves en 48 horas, escríbenos a soporte@chiv.app.</p>",
            cta_label="Ver mis ingresos",
            cta_url="{{action_url}}",
        ),
        "text_body": """Hola {{user_name}},

Te transferimos S/ {{amount}} el {{paid_date}}.
Referencia: {{booking_id}}

Según tu banco o billetera, puede tardar unas horas en verse reflejado. Si no lo ves en 48 horas, escríbenos a soporte@chiv.app.

Ver mis ingresos:
{{action_url}}"""
    },
]
