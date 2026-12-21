from google import genai
from google.genai import types


def create_client(attempts: int = 6) -> genai.Client:
    """A client that waits out the free tier's per-minute limits and short overloads.

    The SDK does not retry unless asked to. The key is read from GEMINI_API_KEY.
    """
    retries = types.HttpRetryOptions(attempts=attempts, initial_delay=5)
    return genai.Client(http_options=types.HttpOptions(retry_options=retries))
