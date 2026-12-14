from fastapi import FastAPI



def create_app(root):
    app = FastAPI()
    from app.modules.automation.api import create_router, mount_web
    app.include_router(create_router(root))
    mount_web(app)
    return app
