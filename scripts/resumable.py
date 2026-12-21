import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from google.genai import errors

WORKERS = 4


def run_resumable(
    ids: list[str],
    work: Callable[[str], dict],
    summarise: Callable[[list[dict]], dict],
    output: Path,
    header: dict,
) -> list[dict]:
    """Process items, saving after each, and skip those already done under the same header.

    The free tier has a daily limit that may be below 50 requests. An API error stops the run;
    starting it again continues from there. An item the model failed on is a result like any other
    and is not retried, because retrying only failures would inflate the accuracy.
    """
    saved = json.loads(output.read_text()) if output.exists() else {}
    same = saved.get("key") == header["key"]
    done = {r["id"]: r for r in saved.get("results", [])} if same else {}
    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = {pool.submit(work, item): item for item in ids if item not in done}
        for job in as_completed(jobs):
            if job.cancelled():
                continue
            try:
                done[jobs[job]] = job.result()
            except errors.APIError as error:
                print(f"Stopped at {jobs[job]}: {error.code} {error.message}")
                for other in jobs:
                    other.cancel()
                continue
            results = sorted(done.values(), key=lambda r: r["id"])
            content = {**header, "summary": summarise(results), "results": results}
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n")
    return [done[item] for item in ids if item in done]
