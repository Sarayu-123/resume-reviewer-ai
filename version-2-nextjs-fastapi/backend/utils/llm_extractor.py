"""Conservative resume information extraction via LLM or rule-based fallback."""

import json
import logging
import math
import os
import re

import requests

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_OLLAMA_MODEL = "phi3"
AI_GATEWAY_CHAT_URL = "https://ai-gateway.vercel.sh/v1/chat/completions"

PROMPT = r"""
Extract structured information from the resume below. Return valid JSON only.
Use exactly this schema:
{
  "skills": [],
  "experience_years": null,
  "education": "Unknown",
  "keywords": []
}

EXPERIENCE RULES — FOLLOW STRICTLY:
- experience_years means total PROFESSIONAL EMPLOYMENT experience only.
- Count explicitly supported professional employment such as full-time, part-time, or contract jobs. Count freelance/self-employed work only when the resume clearly presents it as professional work and provides enough dates to estimate duration.
- Do NOT count internships, academic training, college or personal projects, coursework, volunteering, certifications, or years spent studying.
- Do not count an internship even if it has start and end dates. Do not combine internship duration with employment duration.
- Use dates only when they are explicitly present in the resume. Do not invent or infer missing start/end dates.
- When employment dates are provided, estimate total professional employment duration from those dates. Do not double-count overlapping employment periods.
- If the resume clearly indicates a fresher or explicitly indicates no professional employment experience, return 0.
- If employment status or dates are insufficient to determine total professional experience, return null. Do not return 0 merely because the resume has no experience section or because extraction is uncertain.
- A project, internship, or education entry alone does not establish professional employment experience.

OTHER RULES:
- Extract skills and keywords only when supported by the resume.
- Education may be a string or an object containing course/degree and institution.
- Do not invent skills, qualifications, employers, or dates.
- Return JSON only, with no Markdown fences or explanation.
"""

_DEGREE_PATTERNS = [
    re.compile(
        r"\b((?:bachelor|master|doctor)(?:'s)?\s+(?:of|in)\s+[a-z][a-z\s,&/()-]{2,60})",
        re.I,
    ),
    re.compile(
        r"\b((?:b\.?\s*tech|m\.?\s*tech|b\.?\s*e|m\.?\s*e|b\.?\s*sc|m\.?\s*sc|b\.?\s*s|m\.?\s*s|b\.?\s*c\.?\s*a|m\.?\s*c\.?\s*a|m\.?\s*b\.?\s*a|ph\.?\s*d)\.?(?:\s*(?:in|-|–|:)?\s*[a-z][a-z\s,&/()-]{2,55})?)",
        re.I,
    ),
]

_EXPLICIT_EXPERIENCE_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:professional|work|industry|full[- ]time)\s+experience\b",
    re.I,
)


def _fallback() -> dict:
    return {
        "skills": [],
        "experience_years": None,
        "education": "Unknown",
        "keywords": [],
    }


def _clean_string_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    cleaned = []
    seen = set()
    for item in value:
        if isinstance(item, str) and item.strip():
            normalized = re.sub(r"\s+", " ", item.strip().lower())
            if normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
    return cleaned


def _validate_extracted_dict(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object from LLM")

    experience = data.get("experience_years")
    if isinstance(experience, bool) or experience is None:
        experience = None
    else:
        try:
            experience = float(experience)
            if not math.isfinite(experience) or experience < 0 or experience > 60:
                experience = None
        except (TypeError, ValueError, OverflowError):
            experience = None

    education = data.get("education", "Unknown")
    if not isinstance(education, (str, dict)) or not education:
        education = "Unknown"

    return {
        "skills": _clean_string_list(data.get("skills")),
        "experience_years": experience,
        "education": education,
        "keywords": _clean_string_list(data.get("keywords")),
    }


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _extract_education_heuristic(text: str) -> str:
    """Extract a conservative degree phrase from resume text when no LLM is available."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    # Prefer lines near an Education heading when present.
    prioritized: list[str] = []
    in_education = False
    for line in lines:
        lower = line.lower()
        if re.search(r"\beducation\b", lower):
            in_education = True
            prioritized.append(line)
            continue
        if in_education:
            if re.search(
                r"\b(experience|projects?|skills|certifications?|achievements?)\b",
                lower,
            ) and len(line.split()) <= 4:
                in_education = False
            else:
                prioritized.append(line)

    candidates = prioritized + lines
    for line in candidates:
        for pattern in _DEGREE_PATTERNS:
            match = pattern.search(line)
            if match:
                degree = re.sub(r"\s+", " ", match.group(1)).strip(" ,;|-–:")
                # Trim trailing date ranges or GPA fragments from the same line.
                degree = re.split(
                    r"\s+(?:\d{4}|cgpa|gpa|percentage|grade)\b",
                    degree,
                    maxsplit=1,
                    flags=re.I,
                )[0].strip(" ,;|-–:")
                if len(degree) >= 3:
                    return degree[:100]
    return "Unknown"


def _heuristic_extract(text: str) -> dict:
    """Deterministic fallback when no local or remote LLM is configured."""
    education = _extract_education_heuristic(text)

    experience = None
    match = _EXPLICIT_EXPERIENCE_RE.search(text)
    if match:
        try:
            years = float(match.group(1))
            if math.isfinite(years) and 0 <= years <= 60:
                experience = round(years, 1)
        except ValueError:
            experience = None

    return {
        "skills": [],
        "experience_years": experience,
        "education": education,
        "keywords": [],
    }


def _extract_with_openai_compat(text: str) -> dict | None:
    """Use an OpenAI-compatible endpoint (or Vercel AI Gateway) when configured."""
    api_url = os.getenv("LLM_API_URL", "").strip()
    api_key = (
        os.getenv("LLM_API_KEY")
        or os.getenv("AI_GATEWAY_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()
    model = (
        os.getenv("LLM_MODEL")
        or os.getenv("AI_GATEWAY_MODEL")
        or ""
    ).strip()

    if not api_url and os.getenv("AI_GATEWAY_API_KEY"):
        api_url = AI_GATEWAY_CHAT_URL

    if not api_url or not api_key or not model:
        return None

    response = requests.post(
        api_url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": PROMPT + "\n\nRESUME TEXT:\n" + text[:12000],
                }
            ],
            "response_format": {"type": "json_object"},
        },
        timeout=(5, 60),
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"]
    return _validate_extracted_dict(json.loads(_strip_json_fences(content)))


def _extract_with_ollama(text: str) -> dict | None:
    """Use Ollama when configured or running in a non-Vercel local environment."""
    ollama_url = os.getenv("OLLAMA_URL")
    if ollama_url is None:
        ollama_url = "" if os.getenv("VERCEL") else DEFAULT_OLLAMA_URL
    ollama_url = ollama_url.strip()
    if not ollama_url:
        return None

    model = os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    response = requests.post(
        ollama_url,
        json={
            "model": model,
            "prompt": PROMPT + "\n\nRESUME TEXT:\n" + text[:12000],
            "stream": False,
            "format": "json",
        },
        timeout=(3, 120),
    )
    response.raise_for_status()
    raw_response = response.json().get("response", "")
    return _validate_extracted_dict(json.loads(_strip_json_fences(raw_response)))


def extract_with_llm(text: str) -> dict:
    """Extract resume fields via configured LLM, falling back to conservative heuristics."""
    if not isinstance(text, str) or not text.strip():
        return _fallback()

    try:
        cloud_result = _extract_with_openai_compat(text)
        if cloud_result is not None:
            return cloud_result

        ollama_result = _extract_with_ollama(text)
        if ollama_result is not None:
            return ollama_result
    except (requests.RequestException, ValueError, TypeError, KeyError, IndexError) as error:
        logger.warning("LLM extraction unavailable, using rule-based fallback: %s", error)

    return _heuristic_extract(text)
