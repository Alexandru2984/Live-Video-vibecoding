import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "websocket_project.settings")

import django
from django.conf import settings
from django.core.asgi import get_asgi_application
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
from channels.security.websocket import AllowedHostsOriginValidator, OriginValidator

# Inițializează Django ÎNAINTE de a importa rute/consumers
django.setup()

django_asgi_app = get_asgi_application()

# Importuri care ating modele/config – abia după inițializare
import chat.routing  # noqa: E402

websocket_application = AuthMiddlewareStack(URLRouter(chat.routing.websocket_urlpatterns))
if settings.DEBUG:
    websocket_application = AllowedHostsOriginValidator(websocket_application)
else:
    websocket_application = OriginValidator(websocket_application, settings.WEBSOCKET_ORIGINS)

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": websocket_application,
})
