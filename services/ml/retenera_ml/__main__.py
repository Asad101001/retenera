"""Entry point: python -m retenera_ml"""

import logging

import uvicorn

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

if __name__ == "__main__":
    uvicorn.run("retenera_ml.main:app", host="0.0.0.0", port=8001, log_level="info")
