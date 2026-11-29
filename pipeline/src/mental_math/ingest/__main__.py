"""Entry point: python -m mental_math.ingest"""
import asyncio
import logging
import os

from dotenv import load_dotenv

from . import run

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)

duckdb_path = os.getenv("DUCKDB_PATH", "data/mental_math.duckdb")
os.makedirs(os.path.dirname(os.path.abspath(duckdb_path)), exist_ok=True)

asyncio.run(
    run(
        pg_dsn=os.environ["DATABASE_URL"],
        duckdb_path=duckdb_path,
    )
)
