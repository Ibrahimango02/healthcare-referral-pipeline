"""Run the worker: python -m intake.worker"""
from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv

# Must run before any of this project's own modules are imported below -
# extraction.py reads ANTHROPIC_MODEL at import time (not inside a function),
# so loading .env any later would miss it. load_dotenv() only fills in
# variables that aren't already set, so an explicit shell export or a Docker
# Compose `environment:` override still takes precedence over .env.
load_dotenv()

from temporalio.client import Client  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from .activities import parse_hl7, extract_fields, validate_referral, write_fhir  # noqa: E402
from .workflows import ReferralIntakeWorkflow  # noqa: E402

TASK_QUEUE = "referral-intake"


async def connect() -> Client:
    return await Client.connect(
        os.getenv("TEMPORAL_ADDRESS", "localhost:7233"),
        namespace=os.getenv("TEMPORAL_NAMESPACE", "default"),
        data_converter=pydantic_data_converter,
    )


def build_worker(client: Client, executor: ThreadPoolExecutor) -> Worker:
    return Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[ReferralIntakeWorkflow],
        activities=[parse_hl7, extract_fields, validate_referral, write_fhir],
        activity_executor=executor,  # activities are sync functions, run in threads
    )


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await connect()
    with ThreadPoolExecutor(max_workers=10) as executor:
        worker = build_worker(client, executor)
        print(f"worker listening on task queue '{TASK_QUEUE}'")
        await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
