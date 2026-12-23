import os
import sys
import base64
import json
import re
import time
import mimetypes
from rich import print
from rich.markup import escape
from mistralai.client import Mistral

# Mistral OCR block type -> element category (edit as needed)
CATEGORY_MAP = {
    "title": "Section-header",
    "text": "Text",
    "list": "List-item",
    "table": "Table",
    "image": "Picture",
    "equation": "Formula",
    "caption": "Caption",
    "header": "Page-header",
    "footer": "Page-footer",
}

DEFAULT_IMAGE = "images/bonds_table.png"
PROMPT = 'retrieve [{"instrument_name":"str", "valuation":"int"}]. return response in JSON format'

# Print the prompt before the chat call (debug)
SHOW_PROMPT = True

# Chat models supported by this script (model id -> settings).
#   efforts:     reasoning_effort values the model accepts
#   temperature: sampling temperature (Mistral 5 recommends 1.0 with top_p=1.0, greedy decoding is not advised)
# Mistral 5 Nano/Flash are public previews (released 2026-12-17), 1M context, text + image input.
MODELS = {
    "mistral-small-2603": {"efforts": ("none", "high"), "default_effort": "none", "temperature": 0},
    "mistral-large-4": {"efforts": ("low", "medium", "high"), "default_effort": "low", "temperature": 0},
    "mistral-5-nano": {"efforts": ("low", "high", "max"), "default_effort": "low", "temperature": 1.0},
    "mistral-5-flash": {"efforts": ("low", "high", "max"), "default_effort": "low", "temperature": 1.0},
}
# Fallback for model ids not listed above (no effort parameter sent)
DEFAULT_MODEL_SETTINGS = {"efforts": None, "default_effort": None, "temperature": 0}

# Reasoning effort override. None = use the model's default_effort from MODELS above.
# Can also be passed as the 2nd command line argument. Valid values per model:
# Small 4: "none" or "high". Large 4: "low", "medium" or "high". Mistral 5 Nano/Flash: "low", "high" or "max".
REASONING_EFFORT = None

# Max completion tokens. None = not sent. Mistral 5 reasoning can eat the whole budget and leave an empty answer,
# so raise this (or lower the effort) if you get "empty answer".
MAX_TOKENS = None
# Print the model's thinking (only returned when reasoning is on)
SHOW_THINKING = True

# OCR + chat mode: also send the image to the chat model (False = the chat model gets the OCR text only)
OCR_CHAT_WITH_IMAGE = False

# Regional endpoint. Default is the EU endpoint; override with MISTRAL_SERVER_URL.
# Global (no location commitment): https://api.mistral.ai
SERVER_URL = os.environ.get("MISTRAL_SERVER_URL", "https://api.eu.mistral.ai")


def print_prompt(prompt):
    """Print the prompt before the chat call (debug)."""
    print(f"=== PROMPT ({len(prompt)} characters) ===")
    # escape(): the prompt contains square brackets, which rich would otherwise treat as markup
    print(escape(prompt))
    print("=== END OF PROMPT ===")


def encode_image(image_path):
    """Read an image file and return it as a base64 data URL."""
    mime_type = mimetypes.guess_type(image_path)[0] or "image/png"
    with open(image_path, "rb") as f:
        image_data = base64.b64encode(f.read()).decode("utf-8")
    return f"data:{mime_type};base64,{image_data}"


def normalize_table_html(html):
    """
    Normalize Mistral table HTML:
    <br/> and line breaks become spaces, header row goes into <thead>, the rest into <tbody>.
    """
    html = re.sub(r"<br\s*/?>", " ", html)
    html = re.sub(r"\s+", " ", html).strip()
    match = re.match(r"^<table>(<tr>.*?</tr>)(.*)</table>$", html, re.DOTALL)
    if match and "<th>" in match.group(1):
        html = f"<table><thead>{match.group(1)}</thead><tbody>{match.group(2)}</tbody></table>"
    return html


def _parse_table_rows(html):
    """
    Parse simple Mistral table HTML into rows of cells: [[(text, colspan), ...], ...].
    <br> and line breaks inside a cell become "\n", other tags are removed, entities are kept.
    """
    rows = []
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.DOTALL | re.IGNORECASE):
        cells = []
        for attrs, inner in re.findall(r"<t[dh]([^>]*)>(.*?)</t[dh]>", row_html, flags=re.DOTALL | re.IGNORECASE):
            inner = re.sub(r"<br\s*/?>", "\n", inner, flags=re.IGNORECASE)
            inner = re.sub(r"<[^>]+>", "", inner)
            lines = [re.sub(r"[ \t]+", " ", line).strip() for line in inner.split("\n")]
            text = "\n".join(line for line in lines if line)
            span = re.search(r"colspan=[\"']?(\d+)", attrs)
            cells.append((text, int(span.group(1)) if span else 1))
        if cells:
            rows.append(cells)
    return rows


def _rows_to_html(header, body):
    """Build <table><thead>..</thead><tbody>..</tbody></table>, "\n" inside a cell becomes <br>."""
    def cell(tag, text):
        return f"<{tag}>" + text.replace("\n", "<br>") + f"</{tag}>"
    head = "<tr>" + "".join(cell("th", c) for c in header) + "</tr>"
    rows = "".join("<tr>" + "".join(cell("td", c) for c in row) + "</tr>" for row in body)
    return f"<table><thead>{head}</thead><tbody>{rows}</tbody></table>"


def table_to_elements(html):
    """
    Give a Mistral table (table_format="html") the same HTML structure as dots.ocr returns:
    the header row in <thead> with <th> cells, the other rows in <tbody>, line breaks inside a cell as <br>.
    The header row is the first row without a colspan cell. Rows above it that span the columns are titles
    (e.g. "Transaktionen dieser Abrechnung"), they are returned as Text elements before the table.
    The content of the cells is not changed.
    """
    rows = _parse_table_rows(html)
    header_idx = next((i for i, cells in enumerate(rows) if all(span == 1 for _, span in cells)), None)
    if header_idx is None:
        return [{"category": "Table", "text": html}]

    elements = []
    for cells in rows[:header_idx]:
        elements.extend({"category": "Text", "text": text} for text, _ in cells if text)

    header = [text for text, _ in rows[header_idx]]
    body = [[text for text, _ in cells] for cells in rows[header_idx + 1:]]
    elements.append({"category": "Table", "text": _rows_to_html(header, body)})
    return elements


def blocks_to_elements(page, dots_style_tables=False):
    """
    Convert Mistral OCR blocks of one page into a list of elements:
    {"category": ..., "text": ...}. Bounding boxes are not needed by the pipeline, so they are left out.
    With dots_style_tables the tables get the same HTML structure as the dots.ocr output (see table_to_elements).
    """
    elements = []
    for block in page.blocks:
        text = block.content
        # With table_format="html", a table block's content is already the full table HTML
        if block.type == "table" and text and dots_style_tables:
            elements.extend(table_to_elements(text))
            continue
        if block.type == "table" and text:
            text = normalize_table_html(text)
        elements.append({
            "category": CATEGORY_MAP.get(block.type, block.type),
            "text": text
        })
    return elements


def run_ocr(client, model, data_url):
    """
    Run Mistral OCR on the image and print the extracted elements, one list per page.
    Returns the list of per-page element lists. No extraction step.
    """
    ocr_response = client.ocr.process(
        model=model,
        document={
            "type": "image_url",
            "image_url": data_url
        },
        table_format="html",
        extract_footer=True,
        confidence_scores_granularity="page",
        include_blocks=True
    )

    # OCR is billed per page, not per token. Print everything the API returns in usage_info
    # (field names may differ by SDK version), so any token fields would show up here too.
    usage_info = getattr(ocr_response, "usage_info", None)
    if usage_info is not None:
        print(f"OCR pages processed: {getattr(usage_info, 'pages_processed', 'n/a')}")
        print(f"OCR usage_info: {usage_info}")

    results = []
    for page in ocr_response.pages:
        if page.confidence_scores:
            print(f"Page {page.index} confidence: {page.confidence_scores.average_page_confidence_score}")

        if not page.blocks:
            print(f"Page {page.index}: no blocks returned (needs OCR 4 or newer with include_blocks=True)")
            continue

        # OCR only: dots.ocr-style tables, as in the pipeline (OCR + chat keeps the flat normalized tables)
        elements = blocks_to_elements(page, dots_style_tables=True)
        results.append(elements)

        print(f"=== EXTRACTED JSON, page {page.index + 1} ===")
        print(json.dumps(elements, indent=2, ensure_ascii=False))

    return results


def effective_effort(model):
    """Reasoning effort actually sent: the override if set, else the model's default (None = not sent)."""
    return REASONING_EFFORT or MODELS.get(model, DEFAULT_MODEL_SETTINGS)["default_effort"]


def split_content(content):
    """
    Split message content into (answer_text, thinking_text).
    Without reasoning the content is a plain string; with reasoning it is a list of chunks
    (a thinking chunk and a text chunk).
    """
    if isinstance(content, str):
        return content, ""
    answer, thinking = [], []
    for chunk in content:
        kind = getattr(chunk, "type", None)
        if kind == "thinking":
            for part in getattr(chunk, "thinking", None) or []:
                thinking.append(getattr(part, "text", "") or "")
        elif kind == "text":
            answer.append(getattr(chunk, "text", "") or "")
    return "".join(answer), "".join(thinking)


def run_chat(client, model, data_url, prompt):
    """
    Send the prompt, and the image if data_url is given, to a Mistral chat model (e.g. Mistral Small).
    With data_url=None the call is text-only. Returns the extracted JSON.
    """
    content = [{"type": "text", "text": prompt}]
    if data_url:
        content.append({"type": "image_url", "image_url": data_url})

    settings = MODELS.get(model, DEFAULT_MODEL_SETTINGS)

    extra_params = {}
    effort = effective_effort(model)
    if effort:
        allowed = settings["efforts"]
        if allowed and effort not in allowed:
            raise ValueError(f"{model} does not support reasoning_effort={effort!r}, use one of {allowed}")
        extra_params["reasoning_effort"] = effort
    if MAX_TOKENS:
        extra_params["max_tokens"] = MAX_TOKENS

    chat_response = client.chat.complete(
        model=model,
        messages=[
            {
                "role": "user",
                "content": content
            }
        ],
        response_format={"type": "json_object"},
        temperature=settings["temperature"],
        top_p=1,  # Large 4 rejects temperature=0 unless top_p is 1 (greedy sampling); Mistral 5 recommends top_p=1.0
        **extra_params
    )

    # Token usage per call; prompt tokens include the image tokens
    usage = chat_response.usage
    print(f"Chat tokens: prompt={usage.prompt_tokens}, completion={usage.completion_tokens}")

    answer, thinking = split_content(chat_response.choices[0].message.content)
    if SHOW_THINKING and thinking:
        print("=== THINKING ===")
        print(escape(thinking))
    if not answer.strip():
        raise RuntimeError(
            f"{model} returned an empty answer (finish_reason={chat_response.choices[0].finish_reason}). "
            "Reasoning probably used the whole token budget: lower REASONING_EFFORT or raise MAX_TOKENS."
        )
    result = json.loads(answer)
    print("=== EXTRACTED JSON ===")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return result


def run_ocr_then_chat(client, ocr_model, chat_model, data_url, prompt):
    """
    Two steps: Mistral OCR reads the page, then a chat model extracts the JSON from the OCR text
    (and from the image too, if OCR_CHAT_WITH_IMAGE is True). The prompt is sent unchanged,
    the OCR text is appended after it. Returns the extracted JSON.
    """
    # Step 1: OCR
    ocr_start = time.perf_counter()
    ocr_response = client.ocr.process(
        model=ocr_model,
        document={
            "type": "image_url",
            "image_url": data_url
        },
        table_format="html",
        extract_footer=True,
        confidence_scores_granularity="page",
        include_blocks=True
    )
    ocr_elapsed = time.perf_counter() - ocr_start

    elements = []
    for page in ocr_response.pages:
        if page.confidence_scores:
            print(f"OCR page {page.index} confidence: {page.confidence_scores.average_page_confidence_score}")
        if not page.blocks:
            print(f"OCR page {page.index}: no blocks returned (needs OCR 4 or newer with include_blocks=True)")
            continue
        elements.extend(blocks_to_elements(page))

    if not elements:
        raise RuntimeError(f"OCR model {ocr_model} returned no text blocks, cannot run the chat step")

    usage_info = getattr(ocr_response, "usage_info", None)
    print(f"OCR: {len(elements)} blocks, pages processed: {getattr(usage_info, 'pages_processed', 'n/a')}, "
          f"time: {ocr_elapsed:.2f} s")

    ocr_text = json.dumps(elements, ensure_ascii=False)
    if SHOW_PROMPT:
        print("=== OCR TEXT SENT TO THE CHAT MODEL ===")
        print(escape(json.dumps(elements, indent=2, ensure_ascii=False)))
        print("=== END OF OCR TEXT ===")

    # Step 2: chat model, with the OCR text appended after the prompt
    chat_prompt = prompt + "\n\nDocument text extracted by OCR (JSON list of blocks):\n" + ocr_text
    chat_start = time.perf_counter()
    result = run_chat(client, chat_model, data_url if OCR_CHAT_WITH_IMAGE else None, chat_prompt)
    chat_elapsed = time.perf_counter() - chat_start
    print(f"Chat time: {chat_elapsed:.2f} s (image sent: {OCR_CHAT_WITH_IMAGE})")
    return result


def main():
    # Model to run: an OCR model (e.g. "mistral-ocr-4-1") or a chat model:
    # "mistral-small-2603" (Small 4), "mistral-large-4", "mistral-5-nano", "mistral-5-flash"
    # Override from the command line: python test_extraction_mistral.py mistral-5-flash [effort]
    global REASONING_EFFORT
    model = sys.argv[1] if len(sys.argv) > 1 else "mistral-5-flash"
    if len(sys.argv) > 2:
        REASONING_EFFORT = sys.argv[2]
    # Optional OCR model. If set together with a chat model, OCR runs first and the chat model gets its text
    # (see OCR_CHAT_WITH_IMAGE). Set to None to send the image straight to the chat model.
    ocr_model = "mistral-ocr-4-1"
    image_path = DEFAULT_IMAGE

    api_key = os.environ["MISTRAL_API_KEY"]
    client = Mistral(api_key=api_key, server_url=SERVER_URL)
    print(f"Using endpoint: {SERVER_URL}")
    print(f"Model: {model}, OCR model: {ocr_model}, image: {image_path}, "
          f"reasoning effort: {effective_effort(model) or 'API default'}")

    data_url = encode_image(image_path)

    # Time the inference call only (not client setup or image encoding)
    start = time.perf_counter()
    if "ocr" in model:
        run_ocr(client, model, data_url)
    else:
        if SHOW_PROMPT:
            print_prompt(PROMPT)
        if ocr_model:
            run_ocr_then_chat(client, ocr_model, model, data_url, PROMPT)
        else:
            run_chat(client, model, data_url, PROMPT)
    elapsed = time.perf_counter() - start
    print(f"Inference time: {elapsed:.2f} s")


if __name__ == "__main__":
    main()