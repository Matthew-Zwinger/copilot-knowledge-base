import logging
import os


def main() -> None:
    import uvicorn

    from kb.app import create_app

    logging.basicConfig(
        level=os.environ.get("KB_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("KB_PORT", "8765")), log_level="warning")
