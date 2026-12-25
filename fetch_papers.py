#!/usr/bin/env python3
"""Fetch recent arXiv papers, generate a curated HTML digest with Gemini, and send it via SMTP."""

from __future__ import annotations

import argparse
import html
import os
import re
import smtplib
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import requests
import yaml
from dotenv import load_dotenv

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 465
RETRYABLE_ERROR_MARKERS = (
    "429",
    "500",
    "503",
    "resource_exhausted",
    "unavailable",
    "overloaded",
    "timeout",
)


@dataclass
class RuntimeConfig:
    gemini_api_key: str | None
    email_user: str | None
    email_password: str | None
    email_recipients: list[str]
    smtp_host: str
    smtp_port: int


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch recent arXiv papers, summarize highlights with Gemini, and email an HTML newsletter."
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to the YAML configuration file (default: config.yaml).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch papers and generate the newsletter HTML without sending any email.",
    )
    parser.add_argument(
        "--output",
        help="Optional file path to save the generated HTML newsletter locally.",
    )
    parser.add_argument(
        "--fetch-only",
        action="store_true",
        help="Only query arXiv and print found papers; skips Gemini API and SMTP.",
    )
    return parser.parse_args(argv)


def resolve_config_path(config_arg: str) -> Path:
    path = Path(config_arg)
    if path.exists():
        return path
    if not path.is_absolute():
        fallback = Path(__file__).resolve().parent / config_arg
        if fallback.exists():
            return fallback
    raise FileNotFoundError(f"Configuration file not found: {config_arg}")


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)

    if not isinstance(data, dict):
        raise ValueError("Configuration file must contain a top-level YAML mapping.")

    arxiv_cfg = data.get("arxiv")
    if not isinstance(arxiv_cfg, dict):
        raise ValueError("Missing or invalid 'arxiv' section in config.")

    categories = arxiv_cfg.get("categories")
    if not isinstance(categories, list) or not categories:
        raise ValueError("'arxiv.categories' must be a non-empty list.")

    for idx, cat in enumerate(categories, start=1):
        if not isinstance(cat, dict):
            raise ValueError(f"Category #{idx} must be a mapping.")
        for key in ("name", "query", "limit"):
            if key not in cat:
                raise ValueError(f"Category #{idx} is missing required field '{key}'.")
        if not isinstance(cat["name"], str) or not cat["name"].strip():
            raise ValueError(f"Category #{idx} 'name' must be a non-empty string.")
        if not isinstance(cat["query"], str) or not cat["query"].strip():
            raise ValueError(f"Category #{idx} 'query' must be a non-empty string.")
        if not isinstance(cat["limit"], int) or isinstance(cat["limit"], bool) or cat["limit"] <= 0:
            raise ValueError(f"Category #{idx} 'limit' must be a positive integer.")

    gemini_cfg = data.get("gemini")
    if not isinstance(gemini_cfg, dict):
        raise ValueError("Missing or invalid 'gemini' section in config.")

    env_models_raw = os.environ.get("GEMINI_MODELS", "").strip()
    if env_models_raw:
        env_models = [m.strip() for m in env_models_raw.split(",") if m.strip()]
        if not env_models:
            raise ValueError("GEMINI_MODELS environment variable is set but contains no valid model names.")
        gemini_cfg["models"] = env_models

    models = gemini_cfg.get("models")
    if not isinstance(models, list) or not all(isinstance(m, str) and m.strip() for m in models) or not models:
        raise ValueError("'gemini.models' must be a non-empty list of model names.")

    newsletter_cfg = data.setdefault("newsletter", {})
    if not isinstance(newsletter_cfg, dict):
        raise ValueError("'newsletter' section must be a mapping.")

    return data


def _clean_env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def validate_env(require_gemini: bool, require_email: bool) -> RuntimeConfig:
    missing: list[str] = []
    invalid: list[str] = []

    gemini_api_key = _clean_env("GEMINI_API_KEY")
    email_user = _clean_env("EMAIL_USER")
    email_password = _clean_env("EMAIL_PASSWORD")
    email_recipient_raw = _clean_env("EMAIL_RECIPIENT")
    smtp_host = _clean_env("SMTP_HOST") or DEFAULT_SMTP_HOST
    smtp_port_raw = _clean_env("SMTP_PORT")

    if require_gemini and not gemini_api_key:
        missing.append("GEMINI_API_KEY")
    if require_email:
        if not email_user:
            missing.append("EMAIL_USER")
        if not email_password:
            missing.append("EMAIL_PASSWORD")

    smtp_port = DEFAULT_SMTP_PORT
    if smtp_port_raw is not None:
        try:
            smtp_port = int(smtp_port_raw)
            if smtp_port <= 0 or smtp_port > 65535:
                raise ValueError("port out of range")
        except ValueError:
            invalid.append(f"SMTP_PORT='{smtp_port_raw}' (must be an integer between 1 and 65535)")

    if email_recipient_raw:
        recipients = [addr.strip() for addr in email_recipient_raw.split(",") if addr.strip()]
        if require_email and not recipients:
            invalid.append("EMAIL_RECIPIENT (contains no valid email addresses)")
    elif email_user:
        recipients = [email_user]
    else:
        recipients = []

    if missing or invalid:
        lines = ["Environment validation failed:"]
        if missing:
            lines.append(f"  Missing required variables: {', '.join(missing)}")
        if invalid:
            lines.append(f"  Invalid variables: {', '.join(invalid)}")
        lines.append("Set them in your environment, GitHub Secrets, or a local .env file (see .env.example).")
        raise SystemExit("\n".join(lines))

    return RuntimeConfig(
        gemini_api_key=gemini_api_key,
        email_user=email_user,
        email_password=email_password,
        email_recipients=recipients,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
    )


def _get_text(element: ET.Element, tag: str, default: str = "") -> str:
    node = element.find(tag, ATOM_NS)
    if node is None or node.text is None:
        return default
    return " ".join(node.text.split())


def _extract_arxiv_id(entry_url: str) -> str:
    if "/abs/" not in entry_url:
        return ""
    raw_id = entry_url.split("/abs/", 1)[1].strip()
    return re.sub(r"v\d+$", "", raw_id)


def _format_authors(entry: ET.Element, max_authors: int = 5) -> str:
    names: list[str] = []
    for author_el in entry.findall("atom:author", ATOM_NS):
        name = _get_text(author_el, "atom:name")
        if name:
            names.append(name)
    if not names:
        return "Unknown authors"
    if len(names) > max_authors:
        return ", ".join(names[:max_authors]) + ", et al."
    return ", ".join(names)


def search_arxiv(
    query: str,
    limit: int,
    timeout_seconds: int = 15,
    user_agent: str = "arxiv-gemini-newsletter/1.0",
) -> list[dict[str, str]]:
    """Query the arXiv API over HTTPS and safely parse Atom XML entries."""
    params = {
        "search_query": query,
        "max_results": limit,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    headers = {"User-Agent": user_agent}
    papers: list[dict[str, str]] = []

    try:
        response = requests.get(
            ARXIV_API_URL,
            params=params,
            headers=headers,
            timeout=timeout_seconds,
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except requests.RequestException as exc:
        print(f"[WARN] arXiv request failed for query '{query}': {exc}", file=sys.stderr)
        return papers
    except ET.ParseError as exc:
        print(f"[WARN] Failed to parse arXiv XML response for query '{query}': {exc}", file=sys.stderr)
        return papers

    for entry in root.findall("atom:entry", ATOM_NS):
        title = _get_text(entry, "atom:title")
        abstract = _get_text(entry, "atom:summary")
        url_link = _get_text(entry, "atom:id")
        if not title or not url_link:
            continue

        published_raw = _get_text(entry, "atom:published")
        published = published_raw[:10] if len(published_raw) >= 10 else "N/A"
        authors = _format_authors(entry)
        arxiv_id = _extract_arxiv_id(url_link)
        explicit_doi = _get_text(entry, "arxiv:doi")
        doi = explicit_doi or (f"10.48550/arXiv.{arxiv_id}" if arxiv_id else "N/A")

        papers.append(
            {
                "title": title,
                "abstract": abstract or "Abstract not available.",
                "authors": authors,
                "published": published,
                "url": url_link,
                "arxiv_id": arxiv_id,
                "doi": doi,
            }
        )

    return papers


def collect_papers(config: dict[str, Any]) -> list[tuple[str, list[dict[str, str]]]]:
    """Fetch papers for every configured category with polite delays and cross-category deduplication."""
    arxiv_cfg = config["arxiv"]
    categories = arxiv_cfg["categories"]
    timeout_seconds = int(arxiv_cfg.get("timeout_seconds", 15))
    delay_seconds = float(arxiv_cfg.get("request_delay_seconds", 3))
    user_agent = str(arxiv_cfg.get("user_agent", "arxiv-gemini-newsletter/1.0"))

    seen_ids: set[str] = set()
    results: list[tuple[str, list[dict[str, str]]]] = []

    for index, category in enumerate(categories):
        name = category["name"].strip()
        query = category["query"].strip()
        limit = int(category["limit"])

        print(f"Fetching arXiv papers for category '{name}' (limit={limit})...")
        # Request slightly more when deduplication may drop overlaps? Keep exact limit for predictability.
        fetched = search_arxiv(
            query=query,
            limit=limit,
            timeout_seconds=timeout_seconds,
            user_agent=user_agent,
        )

        unique_papers: list[dict[str, str]] = []
        for paper in fetched:
            dedup_key = paper["arxiv_id"] or paper["url"]
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)
            unique_papers.append(paper)

        print(f"  -> {len(unique_papers)} unique paper(s) kept.")
        results.append((name, unique_papers))

        if index < len(categories) - 1 and delay_seconds > 0:
            time.sleep(delay_seconds)

    return results


def build_empty_newsletter_html(config: dict[str, Any], run_date: str) -> str:
    newsletter_cfg = config.get("newsletter", {})
    title = html.escape(str(newsletter_cfg.get("title", "Weekly arXiv Research Digest")))
    return (
        f"<!DOCTYPE html><html><body style=\"font-family: Arial, sans-serif; color: #222; line-height: 1.5;\">"
        f"<h2>{title}</h2>"
        f"<p><em>Date: {html.escape(run_date)} (UTC)</em></p>"
        f"<p>No matching papers were found on arXiv for the configured categories in this run.</p>"
        f"</body></html>"
    )


def strip_markdown_fences(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:html)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def build_prompt(
    categorized_papers: list[tuple[str, list[dict[str, str]]]],
    config: dict[str, Any],
    total_papers: int,
) -> str:
    newsletter_cfg = config.get("newsletter", {})
    title = str(newsletter_cfg.get("title", "Weekly arXiv Research Digest"))
    language = str(newsletter_cfg.get("language", "English"))
    domain_context = str(newsletter_cfg.get("domain_context", "the configured research topics"))
    configured_highlights = int(newsletter_cfg.get("highlights_count", 2))
    highlights_count = max(0, min(configured_highlights, total_papers))

    sections: list[str] = [
        f"You are preparing a technical research newsletter titled '{title}'.",
        f"Domain context: {domain_context}.",
        f"Total papers available: {total_papers}.",
        "",
    ]

    for category_name, papers in categorized_papers:
        sections.append(f"--- CATEGORY: {category_name} ({len(papers)} paper(s)) ---")
        if not papers:
            sections.append("No papers found for this category in this run.\n")
            continue
        for idx, paper in enumerate(papers, start=1):
            sections.append(
                f"Paper {idx}:\n"
                f"Title: {paper['title']}\n"
                f"Authors: {paper['authors']}\n"
                f"Published: {paper['published']}\n"
                f"DOI: {paper['doi']}\n"
                f"URL: {paper['url']}\n"
                f"Abstract: {paper['abstract']}\n"
            )

    instructions = [
        f"Compile the newsletter in {language} following these instructions strictly:",
        "1. Preserve every category section above and list every paper provided for that category. "
        "If a category has 0 papers, clearly state that no papers were found for it in this run.",
        "2. For each paper, display its Title (linked to its URL), Authors, Publication Date, DOI, "
        "and its original English Abstract.",
    ]
    if highlights_count > 0:
        instructions.append(
            f"3. Select the {highlights_count} most interesting or innovative paper(s) across all categories."
        )
        instructions.append(
            f"4. For those {highlights_count} selected paper(s), add a 'Critical Summary & Key Takeaways' section "
            f"(heading translated into {language}) explaining the technical innovation and practical impact "
            f"within {domain_context}."
        )
    instructions.append(
        "5. Output clean, email-safe HTML using semantic tags (<section>, <h2>, <h3>, <p>, <ul>, <li>, "
        "<strong>, <a>, inline CSS if helpful). Do NOT wrap the output in Markdown code fences such as ```html."
    )

    sections.extend(instructions)
    return "\n".join(sections)


def _is_retryable_error(error_message: str) -> bool:
    lowered = error_message.lower()
    return any(marker in lowered for marker in RETRYABLE_ERROR_MARKERS)


def generate_newsletter_with_gemini(
    categorized_papers: list[tuple[str, list[dict[str, str]]]],
    config: dict[str, Any],
    api_key: str,
    total_papers: int,
) -> str:
    # Imported lazily so --fetch-only works without initializing the Gemini client.
    from google import genai

    gemini_cfg = config["gemini"]
    models: list[str] = gemini_cfg["models"]
    max_retries = int(gemini_cfg.get("max_retries_per_model", 3))
    base_delay = float(gemini_cfg.get("retry_base_delay_seconds", 5))

    prompt = build_prompt(categorized_papers, config, total_papers)
    client = genai.Client(api_key=api_key)

    last_error: Exception | None = None
    for model in models:
        for attempt in range(max_retries):
            try:
                print(f"Generating newsletter with Gemini model '{model}' (attempt {attempt + 1}/{max_retries})...")
                response = client.models.generate_content(model=model, contents=prompt)
                raw_text = getattr(response, "text", None)
                if not isinstance(raw_text, str) or not raw_text.strip():
                    raise ValueError(f"Model '{model}' returned an empty response.")
                return strip_markdown_fences(raw_text)
            except Exception as exc:
                last_error = exc
                err_str = str(exc)
                print(f"[WARN] Error with model '{model}': {err_str}", file=sys.stderr)

                if _is_retryable_error(err_str) and attempt < max_retries - 1:
                    wait_seconds = base_delay * (2**attempt)
                    print(f"  Temporary error detected. Retrying in {wait_seconds:.0f}s...")
                    time.sleep(wait_seconds)
                    continue

                # Permanent errors (e.g., 404 / deprecated model) fall through to the next model.
                break

    raise RuntimeError(f"All configured Gemini models failed. Last error: {last_error}")


def html_to_plain_text(html_content: str) -> str:
    text = re.sub(r"<\s*(br|/p|/div|/h[1-6]|/li)\s*/?>", "\n", html_content, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def send_email(html_content: str, subject: str, runtime: RuntimeConfig) -> None:
    if not runtime.email_user or not runtime.email_password or not runtime.email_recipients:
        raise ValueError("Missing SMTP sender, password, or recipient configuration.")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = runtime.email_user
    msg["To"] = ", ".join(runtime.email_recipients)

    plain_fallback = html_to_plain_text(html_content)
    msg.attach(MIMEText(plain_fallback, "plain", "utf-8"))
    msg.attach(MIMEText(html_content, "html", "utf-8"))

    print(
        f"Sending email via {runtime.smtp_host}:{runtime.smtp_port} "
        f"to {len(runtime.email_recipients)} recipient(s)..."
    )
    if runtime.smtp_port == 465:
        with smtplib.SMTP_SSL(runtime.smtp_host, runtime.smtp_port, timeout=30) as server:
            server.login(runtime.email_user, runtime.email_password)
            server.sendmail(runtime.email_user, runtime.email_recipients, msg.as_string())
    else:
        with smtplib.SMTP(runtime.smtp_host, runtime.smtp_port, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(runtime.email_user, runtime.email_password)
            server.sendmail(runtime.email_user, runtime.email_recipients, msg.as_string())
    print("Email sent successfully!")


def save_output(html_content: str, output_path: str) -> None:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_content, encoding="utf-8")
    print(f"Saved HTML output to: {target.resolve()}")


def print_fetched_summary(categorized_papers: list[tuple[str, list[dict[str, str]]]]) -> None:
    print("\n=== arXiv Fetch Summary ===")
    for category_name, papers in categorized_papers:
        print(f"\n[{category_name}] ({len(papers)} paper(s))")
        if not papers:
            print("  (no papers found)")
            continue
        for idx, paper in enumerate(papers, start=1):
            print(f"  {idx}. {paper['title']}")
            print(f"     Authors: {paper['authors']}")
            print(f"     Published: {paper['published']} | DOI: {paper['doi']}")
            print(f"     URL: {paper['url']}")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)

    config_path = resolve_config_path(args.config)
    config = load_config(config_path)

    runtime = validate_env(
        require_gemini=not args.fetch_only,
        require_email=not args.fetch_only and not args.dry_run,
    )

    run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    print(f"Loaded config: {config_path}")
    categorized_papers = collect_papers(config)
    total_papers = sum(len(papers) for _, papers in categorized_papers)
    print(f"Total unique papers collected: {total_papers}")

    if args.fetch_only:
        print_fetched_summary(categorized_papers)
        return 0

    newsletter_cfg = config.get("newsletter", {})
    subject_template = str(newsletter_cfg.get("subject", "Weekly Research Digest ({date})"))
    subject = subject_template.replace("{date}", run_date)

    if total_papers == 0:
        send_on_empty = bool(newsletter_cfg.get("send_on_empty", False))
        print("[WARN] No papers found across all configured categories.")
        if not send_on_empty:
            print("Exiting cleanly without calling Gemini or sending email (newsletter.send_on_empty=false).")
            return 0
        newsletter_html = build_empty_newsletter_html(config, run_date)
    else:
        assert runtime.gemini_api_key is not None
        newsletter_html = generate_newsletter_with_gemini(
            categorized_papers=categorized_papers,
            config=config,
            api_key=runtime.gemini_api_key,
            total_papers=total_papers,
        )

    if args.output:
        save_output(newsletter_html, args.output)

    if args.dry_run:
        print("Dry run enabled: skipping email delivery.")
        if not args.output:
            print("\n--- Generated HTML Preview ---")
            print(newsletter_html)
        return 0

    send_email(newsletter_html, subject, runtime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
