from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from app.routes import pvbtPoint, pvbtCurve, getParameters, auth, optAnalitical, pvbtRadialCurve, skinEvolution, designPlot, exportRadial, exportLinear, optRadial, admin, me
from app.dependencies import setup_middlewares
from app.core.security import get_current_user
from app.core.rate_limit import api_limiter
from app.core import config, db_gateway, simulations_store


@asynccontextmanager
async def lifespan(_app):
    for name in ("DATABASE_URL", "SECRET_KEY"):
        if not getattr(config, name):
            print(f"AVISO: variavel {name} nao definida -- login/cadastro vao responder 503")
    if config.DATABASE_URL:
        try:
            # cria a tabela do tour ja no deploy: quem existe agora nao ve o tour sozinho
            db_gateway.ensure_onboarding_table()
            simulations_store.ensure_table()
            db_gateway.ensure_bootstrap_admins()
        except db_gateway.GatewayError:
            print("AVISO: nao foi possivel preparar as tabelas do app agora; tento de novo no primeiro acesso")
    yield
    db_gateway.close_pool()


app = FastAPI(title="Meu Projeto FastAPI", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
setup_middlewares(app)
# Toda rota de calculo/exportacao exige sessao valida + limite de requisicoes por IP.
PROTECTED = [Depends(api_limiter), Depends(get_current_user)]
app.include_router(auth.router)
app.include_router(pvbtPoint.router, dependencies=PROTECTED)
app.include_router(pvbtCurve.router, dependencies=PROTECTED)
app.include_router(getParameters.router, dependencies=PROTECTED)
app.include_router(optAnalitical.router, dependencies=PROTECTED)
app.include_router(pvbtRadialCurve.router, dependencies=PROTECTED)
app.include_router(skinEvolution.router, dependencies=PROTECTED)
app.include_router(designPlot.router, dependencies=PROTECTED)
app.include_router(exportRadial.router, dependencies=PROTECTED)
app.include_router(exportLinear.router, dependencies=PROTECTED)
app.include_router(optRadial.router, dependencies=PROTECTED)
app.include_router(admin.router, dependencies=[Depends(api_limiter)])
app.include_router(me.router, dependencies=[Depends(api_limiter)])

@app.get("/")
def home():
    return {"message": "API FastAPI rodando!"}
