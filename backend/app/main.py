from fastapi import FastAPI

from app.core.database import lifespan

app = FastAPI(title="Argus", lifespan=lifespan)
