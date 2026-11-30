"""Shared Gemini (Vertex AI) helper.

Settings come from backend/.env via common.env.load_env(): GOOGLE_APPLICATION_CREDENTIALS
(service-account key), GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION and GEMINI_MODEL.
"""

import json
import logging
import os
import re
import sys
import time
from typing import Optional

from google import genai
from google.genai import types

from common.env import gemini_location, gemini_model

# Thinking models return a "thought_signature" part next to the JSON; the SDK logs a
# warning for every such response. The JSON is still read correctly, so hide the noise.
logging.getLogger("google_genai.types").setLevel(logging.ERROR)

_client = None


def get_client():
    global _client
    if _client is None:
        project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        location = gemini_location()
        if not project:
            raise RuntimeError("GOOGLE_CLOUD_PROJECT is not set in backend/.env")
        _client = genai.Client(vertexai=True, project=project, location=location)
    return _client


def _parse_json(text: str):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


def generate_json(prompt: str, system: Optional[str] = None,
                  model: Optional[str] = None, temperature: float = 0.0,
                  retries: int = 3):
    """Call Gemini and return parsed JSON. Retries on API or parse errors."""
    model = model or gemini_model()
    config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=temperature,
        response_mime_type="application/json",
    )
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            response = get_client().models.generate_content(
                model=model, contents=prompt, config=config
            )
            return _parse_json(response.text)
        except Exception as error:  # API error or invalid JSON
            last_error = error
            wait = 2 ** attempt
            print(f"  ! Gemini call failed ({error}); retry in {wait}s",
                  file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"Gemini failed after {retries} attempts: {last_error}")