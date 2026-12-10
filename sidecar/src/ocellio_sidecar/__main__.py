import uvicorn
from ocellio_sidecar.app import create_app
from ocellio_sidecar.models import BGEEncoder
from ocellio_sidecar.settings import settings

uvicorn.run(create_app(BGEEncoder()), host=settings.host, port=settings.port)
