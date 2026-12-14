"""Register Automation Workshop inside the platform service."""
from .agent_reader import Reader
from .api import create_router, mount_web


def register_automation(app, data_root, model_factory):
    app.state.automation_tools = {}
    app.include_router(create_router(data_root / "automation", app.state.automation_tools, platform_app=app))
    getattr(app.state, "g1_readers", []).append(Reader(data_root))
    mount_web(app)

    @app.get("/api/automation/enabled")
    def automation_enabled():
        return {"enabled": True}
