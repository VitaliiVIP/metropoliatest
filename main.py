import os
import json
import random
import re
import secrets
import subprocess
import sys
import tempfile
import textwrap
import time
from uuid import uuid4

import httpx
from flask import Flask, jsonify, render_template, request, session
from openai import OpenAI
from dotenv import load_dotenv
from pptx import Presentation

load_dotenv()

app = Flask(__name__)
secret_key = os.getenv("FLASK_SECRET_KEY")
if not secret_key:
    secret_key = secrets.token_hex(32)
    print("WARNING: FLASK_SECRET_KEY is not set in .env, using a random key.", flush=True)
app.secret_key = secret_key
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

quiz_states = {}
gemini_cache = {}
PDF_TIMEOUT = 60

VIDEO_ERROR = (
    "Could not read this video. It may be private, unavailable or too long. "
    "Try another video or upload a file."
)

pdf_text_global = None
chunks_global = []
chunk_index_global = 0
questions = 0
right_answers = 0
questions_amount = 10
final_text = ""

def get_quiz_state():
    # Ensure each browser has its own session_id cookie
    sid = session.get("session_id")
    if not sid:
        sid = str(uuid4())
        session["session_id"] = sid

    # Create state if not exists
    if sid not in quiz_states:
        quiz_states[sid] = {
            "pdf_text": None,
            "chunks": [],
            "chunk_index": 0,
            "chunk_order": [],
            "source": "file",
            "current_chunk": "",
            "questions": 0,
            "right_answers": 0,
            "questions_amount": questions_amount,
            "history": [],
            "q_start": None,
        }
    return quiz_states[sid]

#prompt
def generate_question(text_chunk, source="file", asked=()):
    if source == "video":
        source_rule = (
            "- The text is a transcript of a video. Write the question so it stands on its own: "
            "do NOT start it with a phrase like \"According to...\" and do not mention the source at all "
            "unless it is truly needed. If you must mention the source, call it \"the video\" "
            "(never \"the text\", \"the transcript\" or \"the passage\")."
        )
    else:
        source_rule = ""

    asked_rule = ""
    if asked:
        listed = "\n".join(f"    - {q} -> {a}" for q, a in asked)
        asked_rule = (
            "- These questions were already asked. Do NOT repeat or reword any of them, and do NOT ask about "
            "the same fact or have the same correct answer. Pick a different fact from the text:\n" + listed
        )

    prompt = f"""
    You are an AI that generates quiz questions from study material.

    Based ONLY on the following text:

    \"\"\"{text_chunk}\"\"\"

    Create ONE multiple-choice question with EXACTLY:
    - 1 correct answer
    - 2 wrong answers (both plausible but incorrect, clearly different from each other)
    - All three answers should have a similar length and style, so the correct one is not obvious.

    IMPORTANT RULES:
    - The "question" field MUST ALWAYS be written in English.
    - "correct_answer" and "wrong_answer" MUST be written in the SAME language as the text above, and in no other language.
      If the text is in English, both answers MUST be in English. Only if the text itself is in another language, keep the answers in that language (do not translate them).
    - Ask about the subject matter. Ignore greetings, introductions, small talk and technical problems.
    - Do NOT write negative questions (with NOT, EXCEPT, or "not mentioned").
    - The correct answer MUST be directly supported by the text, and both wrong answers MUST be false according to it.
    {source_rule}
    {asked_rule}
    - Answer ONLY with valid JSON.
    - No explanations.
    - No extra text.
    - No backticks.
    - No markdown.

    JSON format:
    {{
      "question": "...",
      "correct_answer": "...",
      "wrong_answer": "...",
      "wrong_answer_2": "..."
    }}
    """

    response = client.responses.create(
        model="gpt-4.1-mini",
        input=prompt,
    )

    raw_text = getattr(response, "output_text", None)

    if not raw_text:
        try:
            part = response.output[0].content[0].text
            # in some SDK versions .text is an object with .value
            raw_text = getattr(part, "value", part)
        except Exception:
            raw_text = ""

    print("RAW LLM OUTPUT:", repr(raw_text))  # debug

    raw_text = re.sub(r"^```(?:json)?|```$", "", (raw_text or "").strip()).strip()
    data = json.loads(raw_text)
    data["answers"] = shuffle_answers(data["correct_answer"], data["wrong_answer"], data["wrong_answer_2"])
    return data

def shuffle_answers(correct, wrong, wrong2):
    answers = [
        {"text": correct, "is_correct": True},
        {"text": wrong, "is_correct": False},
        {"text": wrong2, "is_correct": False}
    ]
    random.shuffle(answers)
    return answers

#pdftotext
def extract_pdf_text(file):
    worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_worker.py")
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    try:
        file.save(path)
        result = subprocess.run([sys.executable, worker, path], capture_output=True, timeout=PDF_TIMEOUT)
    finally:
        os.remove(path)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-300:])
    return result.stdout.decode("utf-8", "replace").replace("\r\n", "\n")

def extract_pptx_text(file):
    prs = Presentation(file)
    text = ""
    for slide in prs.slides:
        for shape in slide.shapes:
            if hasattr(shape, "text"):
                text += shape.text + "\n"
    return text


def extract_docx_text(file):
    from docx import Document

    doc = Document(file)
    lines = [p.text for p in doc.paragraphs if p.text.strip()]
    # text inside tables
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text.strip():
                    lines.append(cell.text)
    return "\n".join(lines)


def extract_youtube_text(url):
    """Download the subtitles of a YouTube video and return them as text (one line per caption)."""
    match = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})", url)
    if not match:
        raise ValueError("Could not find a video id in this link.")
    video_id = match.group(1)

    from youtube_transcript_api import YouTubeTranscriptApi

    try:
        api = YouTubeTranscriptApi()
        available = list(api.list(video_id))
        # prefer English (en, en-US, en-GB...), manual subtitles before auto-generated;
        # if there is no English at all, take the first available language
        english = [t for t in available if t.language_code.lower().startswith("en")]
        english.sort(key=lambda t: t.is_generated)
        transcript = english[0] if english else available[0]
        parts = transcript.fetch()
    except AttributeError:
        # older versions of youtube-transcript-api
        parts = YouTubeTranscriptApi.get_transcript(video_id)

    lines = []
    for part in parts:
        t = getattr(part, "text", None)
        if t is None:
            t = part["text"]
        lines.append(t.replace("\n", " "))
    return "\n".join(lines)


def clean_transcript(text):
    lines = []
    for line in text.splitlines():
        line = re.sub(r"^\s*\[?\(?(?:\d{1,2}:)?\d{1,2}:\d{2}\)?\]?\s*", "", line).strip()
        if not line:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            lines.extend(textwrap.wrap(sentence, 400))
    return "\n".join(lines)


def ask_gemini(video_id, prompt, timeout):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")

    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    response = httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": key},
        json={
            "contents": [{
                "parts": [
                    {"file_data": {"file_uri": f"https://www.youtube.com/watch?v={video_id}"}},
                    {"text": prompt},
                ]
            }],
            "generationConfig": {"maxOutputTokens": 32768},
        },
        timeout=timeout,
    )
    if response.status_code != 200:
        raise RuntimeError(f"Gemini returned {response.status_code}: {response.text[:300]}")

    result = response.json()
    candidate = (result.get("candidates") or [{}])[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    text = clean_transcript("\n".join(p.get("text", "") for p in parts if not p.get("thought")))
    if not text:
        raise RuntimeError(f"Gemini returned no text: {candidate.get('finishReason')}")

    print("Gemini tokens:", result.get("usageMetadata", {}).get("totalTokenCount"), flush=True)
    return text


def extract_gemini_text(url):
    match = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})", url)
    if not match:
        raise ValueError("Could not find a video id in this link.")
    video_id = match.group(1)
    if video_id in gemini_cache:
        return gemini_cache[video_id]

    try:
        text = ask_gemini(
            video_id,
            "Transcribe everything said in this video from beginning to end, one sentence per line, "
            "without timestamps or speaker names, in the language spoken.",
            110,
        )
        lines = text.splitlines()
        if len(lines) < 5 or len(set(lines)) < len(lines) * 0.6:
            raise RuntimeError("Gemini transcript is not usable")
    except (RuntimeError, httpx.HTTPError) as e:
        print("Gemini transcript failed:", e, flush=True)
        if "Gemini returned 4" in str(e):
            raise
        text = ask_gemini(
            video_id,
            "Write detailed study notes covering everything explained in this video, in order, "
            "from beginning to end. Include all facts, definitions, numbers, names and examples. "
            "Use full plain sentences, one per line, without headings, bullets, markdown or timestamps. "
            "Write in the language spoken in the video. Do not add anything that is not in the video. "
            "Do not mention the video itself.",
            55,
        )

    if len(gemini_cache) >= 50:
        gemini_cache.pop(next(iter(gemini_cache)), None)
    gemini_cache[video_id] = text
    return text


def get_video_text(url):
    try:
        text = extract_youtube_text(url)
        if text.strip():
            return text
    except (ValueError, ImportError):
        raise
    except Exception as e:
        print("YouTube transcript failed:", type(e).__name__, flush=True)
    return extract_gemini_text(url)


def split_into_chunks(text, max_chars=1350):
    chunks = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) > max_chars:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current:
        chunks.append(current)
    return chunks

def pick_chunk_indices(n_chunks, amount):
    """Spread `amount` questions evenly over all chunks of the file."""
    if n_chunks >= amount:
        return [i * n_chunks // amount for i in range(amount)]
    # file too short: use every chunk, then start over
    return [i % n_chunks for i in range(amount)]


def next_chunk(state):
    idx = state["chunk_order"][state["chunk_index"] % len(state["chunk_order"])]
    state["chunk_index"] += 1
    chunk = state["chunks"][idx]
    state["current_chunk"] = chunk
    return chunk


def _words(t):
    return {w for w in re.findall(r"\w+", t.lower()) if len(w) > 2 or w.isdigit()}


def _overlap(a, b):
    a, b = _words(a), _words(b)
    return len(a & b) / len(a | b) if a and b else 0


def is_repeat(question, answer, asked):
    for q, a in asked:
        if _overlap(question, q) >= 0.6 or _overlap(answer, a) >= 0.7:
            return True
        if _overlap(question + " " + answer, q + " " + a) >= 0.5:
            return True
    return False


def next_question(state):
    asked = state.setdefault("asked", [])
    fallback = None
    for attempt in range(6):
        if attempt % 2 == 0:
            chunk = next_chunk(state)
        try:
            data = generate_question(chunk, state["source"], asked)
        except (ValueError, KeyError, TypeError) as e:
            print("Question parse failed:", e, flush=True)
            continue
        fallback = (data, chunk)
        if not is_repeat(data["question"], data["correct_answer"], asked):
            break
    if fallback is None:
        raise RuntimeError("Could not generate a question")
    data, chunk = fallback
    state["current_chunk"] = chunk
    asked.append((data["question"], data["correct_answer"]))
    return data


def public_history(state):
    """History for the browser: without the source passages and cached explanations."""
    hidden = ("chunk", "explanation", "quote")
    return [{k: v for k, v in h.items() if k not in hidden} for h in state["history"]]


def llm_text(prompt):
    response = client.responses.create(model="gpt-4.1-mini", input=prompt)
    raw_text = getattr(response, "output_text", None)
    if not raw_text:
        try:
            part = response.output[0].content[0].text
            raw_text = getattr(part, "value", part)
        except Exception:
            raw_text = ""
    return raw_text or ""


def _norm(t):
    return re.sub(r"\s+", " ", t).strip().lower()


@app.route("/explain", methods=["POST"])
def explain():
    state = get_quiz_state()
    data = request.get_json(silent=True) or {}
    try:
        number = int(data.get("number"))
    except (TypeError, ValueError):
        return jsonify(error="Bad request."), 400

    item = next((h for h in state["history"] if h["number"] == number), None)
    if not item or not item.get("chunk"):
        return jsonify(error="Question not found (the session may have expired)."), 404

    if item["is_right"]:
        return jsonify(error="Explanations are only available for wrong answers."), 400

    if "explanation" not in item:
        # split the passage into sentences; the AI only picks numbers, the app shows the real text
        flat = re.sub(r"\s+", " ", item["chunk"]).strip()
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", flat) if x.strip()]
        numbered = "\n".join(f"[{i + 1}] {sent}" for i, sent in enumerate(sentences))

        prompt = f"""
        You are a tutor. Someone answered a quiz question about a study text.
        The text is split into numbered sentences:

        {numbered}

        Question: {item["question"]}
        Correct answer: {item["correct"]}
        Given answer: {item["user_answer"]}

        Explain why the given answer is wrong and why the correct answer is right. Use ONLY the text above.
        Write 2-4 sentences in English.
        Call the wrong answer "the given answer" if you need to refer to it; never say "student" or "student's answer".
        Also give "sources": the numbers (1 to 3) of the sentences above that best support the correct answer.

        Answer ONLY with valid JSON, no markdown, no backticks:
        {{"explanation": "...", "sources": [1, 2]}}
        """
        raw = llm_text(prompt).strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw).strip()
        try:
            result = json.loads(raw)
            explanation = str(result.get("explanation", "")).strip()
            ids = [n for n in result.get("sources", []) if isinstance(n, int)]
        except Exception as e:
            print("Explanation parse failed:", e, repr(raw))
            return jsonify(error="Could not generate an explanation. Try again."), 502

        if not explanation:
            return jsonify(error="Could not generate an explanation. Try again."), 502

        chosen = sorted({i for i in ids if 1 <= i <= len(sentences)})[:3]
        if not chosen and sentences:
            # fallback: the sentence sharing the most words with the question and the correct answer
            words = {w for w in re.findall(r"\w+", (item["question"] + " " + item["correct"]).lower()) if len(w) > 3}
            scores = [len(words & set(re.findall(r"\w+", sent.lower()))) for sent in sentences]
            if max(scores) > 0:
                chosen = [scores.index(max(scores)) + 1]

        quote = " ".join(sentences[i - 1] for i in chosen)
        if len(quote) > 500:
            quote = quote[:500].rsplit(" ", 1)[0] + "..."
        item["explanation"] = explanation
        item["quote"] = quote

    return jsonify(explanation=item["explanation"], quote=item["quote"])


@app.route("/", methods=["GET", "POST"])
def index():
    state = get_quiz_state()

    if request.method == "POST":
        file = request.files.get("pdf")
        youtube_url = request.form.get("youtube_url", "").strip()
        has_file = bool(file and file.filename != "")

        # === New quiz start ===
        if has_file or youtube_url:
            if has_file:
                filename = file.filename.lower()

                if filename.endswith(".pdf"):
                    try:
                        text = extract_pdf_text(file)
                    except subprocess.TimeoutExpired:
                        return "This file is too large or complex. Try a smaller file."
                    except RuntimeError as e:
                        print("PDF failed:", e, flush=True)
                        return "Could not read this PDF file."
                elif filename.endswith(".pptx"):
                    text = extract_pptx_text(file)
                elif filename.endswith(".docx"):
                    try:
                        text = extract_docx_text(file)
                    except ImportError:
                        return "Server is missing the python-docx package (pip install python-docx)."
                else:
                    return "Unsupported file type (use .pdf, .pptx or .docx)"
            else:
                try:
                    text = get_video_text(youtube_url)
                except ImportError:
                    return "Server is missing the youtube-transcript-api package (pip install youtube-transcript-api)."
                except ValueError as e:
                    return str(e)
                except Exception as e:
                    print("Video failed:", e, flush=True)
                    return VIDEO_ERROR

            if not text.strip():
                return "No text found in the file or video."

            # reset THIS USER'S state
            state["pdf_text"] = text
            state["source"] = "file" if has_file else "video"
            state["chunk_index"] = 0
            state["questions"] = 0
            state["right_answers"] = 0
            state["history"] = []
            try:
                amount = int(request.form.get("questions_amount", questions_amount))
            except ValueError:
                amount = questions_amount
            # allowed: 10..40 in steps of 5
            if amount not in range(10, 41, 5):
                amount = questions_amount
            state["questions_amount"] = amount
            size = max(450, min(1350, len(text) // amount))
            state["chunks"] = [c for c in split_into_chunks(text, size) if c.strip()]
            state["asked"] = []
            state["chunk_order"] = pick_chunk_indices(len(state["chunks"]), amount)

            ai_output = next_question(state)
            state["q_start"] = time.time()

            return render_template(
                "quiz.html",
                data=ai_output,
                result=None,
                questions=state["questions"],
                right_answers=state["right_answers"],
                questions_amount=state["questions_amount"],
            )

        # === Answer to a question ===
        action = request.form.get("action")
        if action == "answer":
            if not state["pdf_text"]:
                return "No file uploaded for this session"

            correct = request.form.get("correct")
            user_answer = request.form.get("answer")

            elapsed = round(time.time() - state["q_start"]) if state.get("q_start") else 0
            is_right = user_answer == correct

            state["questions"] += 1
            if is_right:
                state["right_answers"] += 1
                result = "Yes!"
            else:
                result = "No :("

            state["history"].append({
                "number": state["questions"],
                "question": request.form.get("question", ""),
                "correct": correct,
                "user_answer": user_answer,
                "is_right": is_right,
                "seconds": elapsed,
                "chunk": state.get("current_chunk", ""),
            })

            q = state["questions"]
            r = state["right_answers"]

            if q >= state["questions_amount"]:
                score = r / q
                if score == 1:
                    final_text = "Excellent! You are fully prepared with this topic."
                elif score >= 0.8:
                    final_text = "Good! You answered almost all questions!"
                elif score >= 0.55:
                    final_text = "Not bad! Keep going."
                else:
                    final_text = "I would recommend you to spend more time for this topic and try again."

                return render_template(
                    "score.html",
                    questions=q,
                    right_answers=r,
                    questions_amount=state["questions_amount"],
                    final_text=final_text,
                    history=public_history(state),
                    source_label="the video" if state["source"] == "video" else "the text",
                )

            # next question
            if not state["chunks"]:
                state["chunks"] = split_into_chunks(state["pdf_text"])
            if not state["chunk_order"]:
                state["chunk_order"] = pick_chunk_indices(len(state["chunks"]), state["questions_amount"])

            ai_output = next_question(state)
            state["q_start"] = time.time()

            return render_template(
                "quiz.html",
                data=ai_output,
                result=result,
                questions=q,
                right_answers=r,
                questions_amount=state["questions_amount"],
            )

        return "Invalid request"

    return render_template("index.html")

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "80")),
        debug=os.getenv("FLASK_DEBUG") == "1",
    )
