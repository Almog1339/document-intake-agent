from google import genai
from google.genai import types

MODEL = "gemini-embedding-2"
DIMENSIONS = 768


# The prefixes are the format Google documents for asymmetric search with this model.
def as_document(title: str, text: str) -> str:
    return f"title: {title} | text: {text}"


def as_query(text: str) -> str:
    return f"task: search result | query: {text}"


def embed(client: genai.Client, texts: list[str]) -> list[list[float]]:
    # Each text is its own Content; a plain list of strings can be merged into one embedding.
    response = client.models.embed_content(
        model=MODEL,
        contents=[types.Content(parts=[types.Part(text=text)]) for text in texts],
        config=types.EmbedContentConfig(output_dimensionality=DIMENSIONS),
    )
    vectors = [embedding.values for embedding in response.embeddings]
    if len(vectors) != len(texts):
        raise RuntimeError(f"Expected {len(texts)} embeddings, received {len(vectors)}")
    return vectors
