"""
LC Vision Moviemaker
---------------------
A Prompt Enhancer built for planning a video as N independently-generated
segments instead of one continuous description. The problem this solves:
ask an LLM for one 25-second scene and it writes one flowing paragraph
that doesn't cut cleanly into 5-second pieces; generate each segment with
a fresh independent call and you lose character/setting/camera continuity
between them.

The fix used here: one LLM call, not N. The model sees the whole plan at
once (story, total length, segment count, MiniMax H3 mode) and writes all
N segments in a single response, using a delimiter format this node
controls (###SEGMENT_N###) rather than the fragile after-the-fact
delimiter-guessing a plain text splitter would need. Because it plans the
full arc together, later segments can explicitly continue from earlier
ones while each one still comes out as an independently usable,
self-contained MiniMax H3 prompt.

Output is up to MAX_SEGMENTS separate STRING sockets (segment_1..N). The
JS companion (web/lc_vision_moviemaker.js) adds/removes real output
sockets to match the current `segments` widget value -- ComfyUI's
RETURN_TYPES is fixed at class-definition time, so the Python side always
declares the full MAX_SEGMENTS and returns "" past whatever was requested.

Presets live in lc_vision_moviemaker_presets.json -- see that file's own
comment and README.md's licensing note.
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

from .lc_vision_caption import _image_input_to_base64_list, _sample_indices
from .lc_vision_generate import generate_with_recovery, release
from .lc_vision_loader import LCVisionModel, MODEL_TYPE, strip_thinking
from .lc_vision_styles import STYLE_TAG_OPTIONS, apply_style_tag_to_content

NODE_ID = "LCVisionMoviemaker"
NODE_DISPLAY_NAME = "LC Vision Moviemaker 🎥"

MAX_SEGMENTS = 20
PRESETS_PATH = Path(__file__).parent / "lc_vision_moviemaker_presets.json"
CUSTOM_PRESET_LABEL = "Custom"
# A brand-new node launches on this preset (rather than Custom, whose
# fresh/empty custom_system_prompt used to hard-error on first run) and it's
# also what Custom silently falls back to if custom_system_prompt is empty --
# no reference images needed, so it always works regardless of what's wired.
FALLBACK_PRESET = "Minimax H3 T2V"

_SEGMENT_RE = re.compile(r"###SEGMENT_(\d+)###\s*(.*?)(?=###SEGMENT_\d+###|\Z)", re.DOTALL)


def _load_presets() -> dict[str, dict]:
    try:
        with open(PRESETS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {name: entry for name, entry in data.get("presets", {}).items() if entry.get("system_prompt")}
    except Exception as exc:
        print(f"[LC Vision] Failed to load lc_vision_moviemaker_presets.json: {exc}")
        return {}


def _beat_grid(span: float) -> str:
    """The beat times written out for the model, about every 2.5 s, the last one a little before the end.
    Qwen3-VL 4B / 8B copy any number they are shown: the old 'land within the final 2.32 seconds' rule came back as
    scenes ending at 2.32 s (12-06). A ready list of stamps is copied too, so the scene fills the span."""
    return ", ".join(f"{t:.2f}" for t in _beat_times(span))


def _beat_times(span: float) -> list[float]:
    n = max(3, round(span / 2.5))
    last = max(0.5, span - max(1.0, span * 0.1))
    return [last * k / (n - 1) for k in range(n)]


def _base_instructions(segments: int, total_length: float, segment_length: float, reference_count: int, has_video: bool = False,
                       lengths: list[float] | None = None) -> str:
    """lengths: a Line Cuts plan gives every segment its own length; None = all segments segment_length long."""
    if lengths:
        each = "; ".join(f"segment {i} is {s:.2f} seconds long" for i, s in enumerate(lengths, start=1))
        intro = f"{segments} separate segments of uneven length ({each})"
        span = "span (its own length, listed above)"
        full_span = "span"
        grid = "; ".join(f"segment {i} ({s:.2f} seconds long): {_beat_grid(s)} seconds" for i, s in enumerate(lengths, start=1))
    else:
        intro = f"{segments} separate {segment_length:g}-second segments"
        span = f"{segment_length:.2f}-second span"
        full_span = f"{segment_length:.2f}-second span"
        grid = f"{_beat_grid(segment_length)} seconds"
    text = (
        f"You are planning a {total_length:g}-second video as {intro} -- {segments} SEPARATE generation calls to a "
        f"downstream video renderer that has NO memory of any other segment, later stitched "
        f"together into ONE continuous, unedited shot (not a series of cuts). Four rules follow "
        f"directly from that, and they are different rules, do not blur them together:\n"
        f"1) EACH SEGMENT HAS ITS OWN LOCAL CLOCK: every segment's timestamps restart from "
        f"0.00 -- this is a separate generation call, and the system stitching everything "
        f"together afterward handles the real global timing on its own. Do NOT try to calculate "
        f"or write running/global timestamps, and do not mention segment numbers, stitching, or "
        f"how the timing works anywhere in the text -- just describe your own "
        f"{span} as its own self-contained clip starting at 0.00, "
        f"exactly as if it were the only video you were asked to plan.\n"
        f"2) PEOPLE REPEAT: every segment's prompt must independently restate the full visual "
        f"description (appearance, clothing) of everyone on screen in it, since the renderer "
        f"cannot see any other segment.\n"
        f"3) SETTING STAYS FIXED: the location, environment, lighting, and time of day "
        f"established in segment 1 must carry over identically into every later segment -- "
        f"restate it the same way each time. Never silently change where the scene is happening "
        f"(e.g. outdoors to indoors) unless the story you were given explicitly says everyone "
        f"moves to a new place.\n"
        f"4) ACTION NEVER REPEATS: the events/poses/movement you describe must always move the "
        f"story forward from exactly where the previous segment ended. Never re-describe an "
        f"action, pose, or moment already covered in an earlier segment -- segment 2 continues "
        f"the story, it does not retell segment 1. This includes PHYSICAL PRESENCE: track exactly "
        f"where each person is and whether they are on-screen at the moment the previous segment "
        f"ended. If someone walked off-frame or left the scene, the next segment must either keep "
        f"them off-frame or show them explicitly re-entering -- they cannot simply be back in "
        f"position with no transition. And if something has already happened once (a kiss, an "
        f"embrace, an arrival), do not have it happen again from scratch in a later segment as if "
        f"for the first time -- move past it to what comes next.\n\n"
        f"Each segment should include several distinct beats spread across close to its own "
        f"full {full_span} -- do not stop after only one or two sentences. "
        f"Do NOT treat the segment's main action (e.g. a kiss, an arrival) as the end of the "
        f"segment -- once it happens, keep going: add what happens immediately after it "
        f"(reactions, small movements, repositioning) so the segment keeps filling time instead "
        f"of stopping. Exception: if the segment is built around a spoken line, do not pad it "
        f"with extra mouth- or speech-adjacent business to fill time -- see the dialogue rule "
        f"below; a shorter, cleaner segment beats a longer one that confuses the renderer's "
        f"mouth movement. That never means ending early: every line and action the story gives "
        f"still happens, in story order, across the whole span. Use these timestamps for the beats, in order, "
        f"one beat each: {grid}. Every one of them is used, the last one "
        f"included, so the segment fills its whole span. Actions that happen at the same moment share one "
        f"stamp.\n\n"
        f"If the story includes a specific spoken line (quoted dialogue), treat it as a single, "
        f"tightly bounded event: state it once, verbatim, in quotes, tied to an explicit short "
        f"timestamp window (e.g. \"at 0.50 seconds, she says, '...'\", clearly finishing within a "
        f"couple seconds). Do not describe any other mouth- or speech-adjacent business -- "
        f"sipping a drink, sighing, muttering, extra lip movement -- anywhere else in the "
        f"segment, before or after the line. A downstream renderer reading multiple mouth-"
        f"adjacent cues spread across a segment tends to keep the mouth moving for the whole "
        f"span between them instead of just the actual line, producing garbled, non-verbal "
        f"mouth movement instead of the real words. It is fine, and expected, for a dialogue "
        f"segment to have fewer distinct beats than a purely physical one -- delivering the "
        f"line cleanly takes priority over filling time with unrelated action.\n\n"
        f"Use only what you are given: never invent names, extra people, animals, objects, "
        f"relationships, dialogue or events that are not in the story or the pictures. Quoted "
        f"lines come only from the story, word for word. Call people what the story calls them, "
        f"or \"the woman\", \"the man\" when it names no one. When filling time, only small motion "
        f"fits (breathing, blinking, a glance, a shift of weight, hair or clothing moving), never "
        f"a new activity.\n\n"
    )
    if reference_count > 0:
        text += (
            f"You are shown {reference_count} reference image(s), labeled <Reference 1>, "
            f"<Reference 2>, etc. In every segment where a reference is on screen, describe that "
            f"reference's own visual details (appearance, clothing, distinguishing features) from "
            f"its actual image -- not just narrate the action involving it -- and refer to it as "
            f"<Picture N> (matching Reference N) tied to a [Shot N] label per your preset "
            f"instructions below. [Shot N] is a label identifying which reference a moment "
            f"involves -- it is NOT a directive to cut between camera angles. Describe one "
            f"continuous, unedited take per segment; do not cross-cut between shots or return to "
            f"an earlier shot mid-segment. Give every reference this individual treatment each "
            f"time it appears; never leave one described only generically.\n\n"
        )
    if has_video:
        text += (
            "You are also shown a reference video labeled <Target Video>, sampled as a "
            "sequence of frames. Use it to inform motion, pacing, camera style, and any "
            "subject appearance it establishes -- treat it as source material for how things "
            "move and look, not as a person you must separately describe the way <Reference N> "
            "images are described above.\n\n"
        )
    text += (
        "Output format (follow this exactly, nothing else):\n"
        "###SEGMENT_1###\n<segment 1 prompt text>\n"
        "###SEGMENT_2###\n<segment 2 prompt text>\n"
        f"... continue through ###SEGMENT_{segments}###. No preamble, no numbered-list "
        "formatting beyond the ###SEGMENT_N### markers themselves, no <think> or reasoning of "
        "any kind."
    )
    return text


_LINE_RE = re.compile(r"^\s*(\d+):(\d+(?:\.\d+)?)\s*-\s*(\d+):(\d+(?:\.\d+)?)\s+(.*)$")
_SPEAKER_RE = re.compile(r"^([^:\"]{1,40}):\s+(.*)$")


def _parse_transcript(text: str) -> list[dict]:
    """LC Load Audio / LC Dialogue / LC Transcribe lines ('0:01.20 - 0:03.40  Alice: hi') -> [{start, end, speaker, text}].
    The speaker is optional; '(no speaker)' counts as none. Lines in any other shape are skipped."""
    out = []
    for ln in (text or "").splitlines():
        m = _LINE_RE.match(ln)
        if not m:
            continue
        words = m.group(5).strip()
        speaker = ""
        sm = _SPEAKER_RE.match(words)
        if sm:
            speaker, words = sm.group(1).strip(), sm.group(2).strip()
            if speaker.lower() == "(no speaker)":
                speaker = ""
        words = words.strip().strip('"').strip()
        if words:
            out.append({"start": int(m.group(1)) * 60 + float(m.group(2)),
                        "end": int(m.group(3)) * 60 + float(m.group(4)), "speaker": speaker, "text": words})
    return out


def _lines_by_segment(lines: list[dict], segments: int, segment_length: float) -> list[list[dict]]:
    """Each line goes to the segment it starts in, timed on that segment's own clock."""
    out: list[list[dict]] = [[] for _ in range(segments)]
    for ln in lines:
        i = min(segments - 1, max(0, int(ln["start"] // segment_length)))
        local = dict(ln, start=ln["start"] - i * segment_length, end=ln["end"] - i * segment_length)
        out[i].append(local)
    return out


def _parse_plan(text: str) -> dict | None:
    """LC H3 Line Cuts' plan JSON -> {fps, lead_in, overlap_s, parts: [{start, end, seconds}]}; None when it isn't one.
    start/end are seconds on the recording clock (transcript time + lead_in); seconds = the NEW video in that clip."""
    try:
        data = json.loads(text)
        fps = float(data.get("fps") or 24.0)
        lead_in = float(data.get("lead_in") or 0.0)
        overlap_frames = float(data.get("overlap_frames") or 0.0)
        parts = []
        for p in data.get("parts") or []:
            seconds = float(p["seconds"])
            if seconds > 0:
                parts.append({"start": float(p.get("start") or 0.0), "end": float(p.get("end") or 0.0), "seconds": seconds})
    except Exception as exc:
        print(f"[LC Vision] Moviemaker: plan is not a Line Cuts plan ({exc}); ignoring it.")
        return None
    if not parts or fps <= 0:
        print("[LC Vision] Moviemaker: plan has no parts; ignoring it.")
        return None
    if len(parts) > MAX_SEGMENTS:
        print(f"[LC Vision] Moviemaker: plan has {len(parts)} parts; only the first {MAX_SEGMENTS} are planned.")
        parts = parts[:MAX_SEGMENTS]
    return {"fps": fps, "lead_in": lead_in, "overlap_s": overlap_frames / fps, "parts": parts}


def _lines_by_plan(lines: list[dict], plan: dict) -> list[list[dict]]:
    """Each line (+lead_in) goes to the part whose [start, end) holds its start (the last part when past the end),
    timed on that part's NEW-video clock (t - start). The Extend opening is added at the very end, with the shift."""
    parts, lead = plan["parts"], plan["lead_in"]
    out: list[list[dict]] = [[] for _ in parts]
    for ln in lines:
        t = ln["start"] + lead
        i = next((k for k, p in enumerate(parts) if p["start"] <= t < p["end"]), None)
        if i is None:
            i = 0 if t < parts[0]["start"] else len(parts) - 1
        s = parts[i]["start"]
        out[i].append(dict(ln, start=max(0.0, t - s), end=max(0.0, ln["end"] + lead - s)))
    return out


def _dialogue_instructions(per_segment: list[list[dict]], lengths: list[float] | None = None) -> str:
    text = (
        "SPOKEN LINES ARE FIXED: a real recording plays under this video. Its lines and their times are listed below "
        "for each segment. Do NOT write the spoken words yourself. Where a line is spoken, write its marker as a "
        "sentence of its own, in time order between your other beats, with who says it as seen on screen: "
        "[LINE 1 | the woman in the parka]. The marker is replaced with the real words at the real time afterward. "
        "Plan the beats around each line's time: the speaker faces the listener and keeps still while talking. "
        "Write no other dialogue, no humming or singing, and no mouth movement between lines. A segment with no "
        "lines has nobody speaking.\n"
    )
    for i, lines in enumerate(per_segment, start=1):
        text += f"Segment {i} ({lengths[i - 1]:.2f} seconds long):\n" if lengths else f"Segment {i}:\n"
        if not lines:
            text += "  (no lines: nobody speaks)\n"
        for n, ln in enumerate(lines, start=1):
            who = f" spoken by {ln['speaker']}" if ln["speaker"] else ""
            text += f"  [LINE {n}] from {ln['start']:.2f} to {ln['end']:.2f} seconds{who}: \"{ln['text']}\"\n"
    return text + "\n"


def _story_lines(story: str) -> list[str]:
    """The quoted lines the story asks for, in order ("You're picking up the Bill, right Cat?", "Cat?", "CAT!!!")."""
    return [q[1:-1].strip() for q in _QUOTED_RE.findall(story or "") if q[1:-1].strip()]


def _story_sentences(story: str) -> list[str]:
    """The story cut into sentences; a quote stays whole ('says "Cat?" as she...' is one sentence)."""
    out, cur, quote = [], "", None
    pairs = {'"': '"', "“": "”"}
    s = (story or "").strip()
    for i, ch in enumerate(s):
        cur += ch
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in pairs:
            quote = pairs[ch]
            continue
        nxt = s[i + 1] if i + 1 < len(s) else " "
        if (ch in ".!?" and nxt.isspace()) or (ch == "\n" and cur.strip()):
            if cur.strip():
                out.append(" ".join(cur.split()))
            cur = ""
    if cur.strip():
        out.append(" ".join(cur.split()))
    return out


def _story_beats(story: str, segments: int, segment_length: float, lengths: list[float] | None = None) -> list[tuple[int, float, str]]:
    """Every story sentence gets a beat stamp, in order, spread over all the stamps of all segments.
    -> [(segment index, local seconds, sentence)]. Several sentences share a stamp when there are more of them.
    lengths: each segment's own length (a Line Cuts plan); None = all segment_length."""
    slots = [(s, t) for s in range(segments) for t in _beat_times(lengths[s] if lengths else segment_length)]
    sents = _story_sentences(story)
    total, k = len(slots), len(sents)
    out = []
    for i, sentence in enumerate(sents):
        g = (i * total) // k if k >= total else (round(i * (total - 1) / (k - 1)) if k > 1 else 0)
        out.append((slots[g][0], slots[g][1], sentence))
    return out


def _story_plan(story: str, lines: list[str], segments: int, segment_length: float, lengths: list[float] | None = None) -> str:
    """The story itself, beat by beat, on the stamps. Qwen3-VL 4B / 8B with a picture otherwise describe the picture
    and drop the story: camera moves vanished, lines went missing or came first-line-only (12-06 tests)."""
    beats = _story_beats(story, segments, segment_length, lengths)
    if len(beats) < 2 and not lines:
        return ""
    text = ("STORY PLAN, follow it beat by beat: each beat happens at its stamp. Write each one out as a full "
            "visual description; camera moves stay camera moves")
    text += (", and every quoted line is said once, word for word, in quotes, at its stamp:\n" if lines else ":\n")
    for seg, t, sentence in beats:
        where = f"segment {seg + 1}, " if segments > 1 else ""
        text += f"  {where}at {t:.2f} seconds: {sentence}\n"
    return text + "Stamps with no beat get only small motion. Never end the scene before the last beat.\n\n"


def _line_times(story: str, segments: int, segment_length: float, lengths: list[float] | None = None) -> dict[str, tuple[int, float]]:
    """Where each quoted line sits in the plan: line -> (segment index, local seconds)."""
    out = {}
    for seg, t, sentence in _story_beats(story, segments, segment_length, lengths):
        for q in _QUOTED_RE.findall(sentence):
            out.setdefault(q[1:-1].strip(), (seg, t))
    return out


def _insert_line(seg: str, t: float, who: str, line: str) -> str:
    """A story line both passes dropped goes in by code, as its own sentence before the first beat after its time."""
    add = f'At {t:.2f} seconds, {who} says, "{line}"'
    add += "" if line[-1:] in ".!?" else "."
    for m in _POINT_RE.finditer(seg):
        if float(m.group(2)) > t + 0.01:
            start = 0
            for s in _SENT_END_RE.finditer(seg, 0, m.start()):
                start = s.end()
            return seg[:start] + add + " " + seg[start:]
    return seg.rstrip() + " " + add


def _q_norm(s: str) -> str:
    return _norm_words(s.replace("’", "'").replace("‘", "'"))


def _missing_story_lines(parsed: list[str], lines: list[str]) -> list[str]:
    """Matched against the quotes in the output, each used once: "Cat?" and "CAT!!!" are both just 'cat', and 'Cat'
    already sits inside the first line, so plain word matching would count them as there."""
    pool = [_q_norm(q[1:-1]) for q in _QUOTED_RE.findall(" ".join(s for s in parsed if s))]
    missing = []
    for ln in lines:
        n = _q_norm(ln)
        hit = next((i for i, q in enumerate(pool) if q == n or (len(n.split()) > 2 and n in q)), None)
        if hit is None:
            missing.append(ln)
        else:
            pool.pop(hit)
    return missing


def _norm_words(s: str) -> str:
    return " ".join(re.sub(r"[^\w\s']", " ", s.lower()).split())


_MARKER_RE = re.compile(r"\[\s*LINE\s*(\d+)\s*(?:\|\s*([^\]]*?))?\s*\]", re.IGNORECASE)


def _missing_lines(parsed: list[str], per_segment: list[list[dict]]) -> list[str]:
    issues = []
    for i, (seg, lines) in enumerate(zip(parsed, per_segment), start=1):
        marks = {int(m.group(1)) for m in _MARKER_RE.finditer(seg)}
        have = _norm_words(seg)
        for n, ln in enumerate(lines, start=1):
            if n not in marks and _norm_words(ln["text"]) not in have:
                issues.append(f"segment {i} is missing its [LINE {n} | who] marker")
    return issues


_STAMP_RE = re.compile(r"(\d+(?:\.\d+)?)(\s*seconds)")
_SENT_END_RE = re.compile(r"[.!?][\"'”’)\]]*\s+")
_QUOTED_RE = re.compile(r"\"[^\"]{2,}\"|“[^”]{2,}”")


def _drop_quoted(seg: str) -> str:
    """Every sentence with quoted words comes out: the real lines go back in from the transcript, anything else the
    model quoted is dialogue the recording doesn't have."""
    spans = []
    for q in _QUOTED_RE.finditer(seg):
        start = 0
        for m in _SENT_END_RE.finditer(seg, 0, q.start()):
            start = m.end()
        m = _SENT_END_RE.search(seg, q.end() - 2)  # from inside the quote, so 'says, "Hi." She' ends at the quote
        spans.append((start, max(m.end() if m else len(seg), q.end())))
    for a, b in sorted(spans, reverse=True):
        seg = seg[:a] + " " + seg[b:]
    return seg


_SPEECH_RE = re.compile(r"\b(speak\w*|spoke|voice\w*|whisper\w*|mutter\w*|murmur\w*|says?|said|saying|talk\w*|"
                        r"mouth\w*|lips?|hum\w*|sing\w*|sang)\b", re.IGNORECASE)


def _drop_speech(seg: str) -> str:
    """Sentences about talking that aren't the real lines come out ('her voice drops to a whisper', 'she stops
    speaking'): mouth-adjacent words keep H3's mouth moving between the lines."""
    out, start = [], 0
    for m in list(_SENT_END_RE.finditer(seg)) + [None]:
        end = m.end() if m else len(seg)
        sentence = seg[start:end]
        if not _SPEECH_RE.search(sentence):
            out.append(sentence)
        start = end
        if m is None:
            break
    return "".join(out)


def _sentence_bounds(seg: str, a: int, b: int) -> tuple[int, int]:
    start = 0
    for m in _SENT_END_RE.finditer(seg, 0, a):
        start = m.end()
    m = _SENT_END_RE.search(seg, b)
    return start, (m.end() if m else len(seg))


def _tidy(s: str) -> str:
    return re.sub(r"\s{2,}", " ", s).strip()


def _default_speaker(story: str) -> str:
    """Who says a line the transcript names no one for: 'she' / 'he' when the story only has one of them, else 'they'."""
    s = (story or "").lower()
    her = bool(re.search(r"\b(she|her|woman|girl|lady)\b", s))
    him = bool(re.search(r"\b(he|his|him|man|boy|guy)\b", s))
    return "she" if her and not him else "he" if him and not her else "they"


def _pin_lines(seg: str, lines: list[dict], default_who: str = "they") -> str:
    """The model's own timing drifts (a 4B model put a 0.00 s line at 1.20 s, and dropped another), so code writes the
    lines: each marker (or a sentence where the model quoted the words anyway) comes out, and 'At N seconds, who says,
    "..."' goes in at the real time, before the first beat that comes after it. A missing line is written in the same way."""
    whos = {}
    for n, ln in enumerate(lines, start=1):
        m = next((x for x in _MARKER_RE.finditer(seg) if int(x.group(1)) == n), None)
        if m:
            if (m.group(2) or "").strip():
                whos[n] = m.group(2).strip()
            seg = seg[:m.start()] + seg[m.end():]
    seg = _MARKER_RE.sub("", seg)  # stray markers for lines that don't exist
    seg = _drop_speech(_drop_quoted(seg))
    seg = re.sub(r"\s+([.,;:!?])", r"\1", _tidy(seg))
    seg = re.sub(r"([.!?][\"')]*)(?:\s*[.,;:])+", r"\1", seg)
    seg = re.sub(r"^[.,;:]\s*", "", seg)
    for n, ln in sorted(enumerate(lines, start=1), key=lambda x: x[1]["start"]):
        who = whos.get(n) or ln["speaker"] or default_who
        words = ln["text"] if ln["text"][-1:] in ".!?" else ln["text"] + "."
        verb = "say" if who.lower() in ("they", "we", "you") else "says"
        sentence = f"At {ln['start']:.2f} seconds, {who} {verb}, \"{words}\""
        at = len(seg)
        for m in _STAMP_RE.finditer(seg):
            if float(m.group(1)) > ln["start"] + 1e-6:
                at = _sentence_bounds(seg, m.start(), m.start())[0]
                break
        seg = _tidy(seg[:at] + " " + sentence + " " + seg[at:])
    return seg


def _parse_segments(text: str, segments: int) -> list[str]:
    found = {}
    for num, body in _SEGMENT_RE.findall(text):
        found.setdefault(int(num), _cut_restart(body.strip()))  # a model that loops writes SEGMENT_1 again: keep the first
    return [found.get(i, "") for i in range(1, segments + 1)]


def _cut_restart(seg: str) -> str:
    """Qwen3-VL 4B sometimes finishes the scene and starts it over from 0.00 inside the same segment (12-06 tests):
    everything from the sentence where the clock jumps back to the start is dropped."""
    top = 0.0
    for m in _POINT_RE.finditer(seg):
        t = float(m.group(2))
        if t <= 0.5 and top >= 2.0:
            start = 0
            for s in _SENT_END_RE.finditer(seg, 0, m.start()):
                start = s.end()
            return seg[:start].rstrip()
        top = max(top, t)
    return seg


_TIMESTAMP_RE = re.compile(r"(\d+(?:\.\d+)?)(\s*seconds)")
_META_LEAK_RE = re.compile(
    r"\bsegments?\b|\bstitched\b|\bcorresponds? to\b|\bcontinuity\b|\bwhen stitched\b",
    re.IGNORECASE,
)


def _timestamps(text: str) -> list[float]:
    return [float(v) for v, _ in _TIMESTAMP_RE.findall(text)]


def _shift_timestamps(text: str, offset: float) -> str:
    """Rewrite every local 'X.XX seconds' mention onto the global clock. The
    model plans each segment on its own local 0.00-based clock (rule 1 in
    _base_instructions) -- asking it to do the global running arithmetic
    itself proved unreliable in practice (it kept reverting to a local
    clock despite explicit instructions, or leaking the arithmetic into the
    prose as meta-commentary). Doing it here instead is exact every time."""
    if not text or offset == 0:
        return text

    def _repl(m: re.Match) -> str:
        return f"{float(m.group(1)) + offset:.2f}{m.group(2)}"

    return _TIMESTAMP_RE.sub(_repl, text)


# a point in time ("at 2.32 seconds", "by exactly 15.50 seconds"), never a duration ("for 2 seconds")
_POINT_RE = re.compile(
    r"\b((?:at|by|until|around|from)\s+(?:about\s+|exactly\s+|around\s+|roughly\s+)?)(\d+(?:\.\d+)?)(\s*seconds)",
    re.IGNORECASE,
)


def _even_out_timestamps(text: str, span: float) -> str:
    """Small models bunch the beats up: 0.00, 0.95, 1.32, 2.32 and then the last one at 15.50 of a 16 s scene (it obeys
    'the last action lands near the end' and nothing else). The max-stamp coverage check passes on that one late stamp.
    When one gap eats over 40% of the span, or the stamps run backwards, re-time them evenly in the order they appear,
    from the first stamp to the last (capped at the span). Only point-in-time stamps move; durations stay."""
    if not text:
        return text
    stamps = [float(m.group(2)) for m in _POINT_RE.finditer(text)]
    if len(stamps) < 3:
        return text
    first, last = stamps[0], min(max(stamps), span)
    if last - first < span * 0.5:
        return text  # stopped early: the coverage retry deals with that
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    if max(gaps) <= span * 0.4 and min(gaps) >= 0:
        return text
    step = (last - first) / (len(stamps) - 1)
    it = iter(range(len(stamps)))
    out = _POINT_RE.sub(lambda m: f"{m.group(1)}{first + next(it) * step:.2f}{m.group(3)}", text)
    print(f"[LC Vision] Moviemaker: timestamps were bunched ({', '.join(f'{s:g}' for s in stamps)} s); spread them evenly over {first:g}-{last:g} s.")
    return out


def _segment_issues(parsed: list[str], segment_length: float, lengths: list[float] | None = None) -> list[str]:
    """Catch cases the model itself gets wrong: stopping early, repeating one
    segment's action into the next instead of advancing the story, or
    leaking meta-commentary about the segmenting/timing scheme into the
    actual prompt text. Timestamps here are still each segment's own local
    clock (0.00-based) -- the global shift happens after this check.
    lengths: each segment's own length (a Line Cuts plan); None = all segment_length."""
    issues: list[str] = []
    for i, seg in enumerate(parsed, start=1):
        if lengths:
            segment_length = lengths[i - 1]
        min_coverage = segment_length * 0.5
        if not seg:
            issues.append(f"segment {i} is missing")
            continue
        if _META_LEAK_RE.search(seg):
            issues.append(
                f"segment {i} mentions the segmenting/timing scheme itself (e.g. 'segment', "
                f"'stitched', 'corresponds to') -- it must read as plain scene description only"
            )
        stamps = _timestamps(seg)
        if stamps and max(stamps) < min_coverage:
            issues.append(f"segment {i} stopped too early -- it must reach close to {segment_length:g} seconds")
    for i in range(len(parsed) - 1):
        a, b = parsed[i], parsed[i + 1]
        if a and b and difflib.SequenceMatcher(None, a, b).ratio() > 0.6:
            issues.append(f"segment {i + 2} repeats segment {i + 1}'s action instead of advancing the story")
    return issues


def _merge_best_segments(original: list[str], retry: list[str]) -> list[str]:
    """Pick the better version of each segment individually rather than an
    all-or-nothing swap -- a retry that only partially improves coverage
    (e.g. still borderline-short) would otherwise lose to a whole-block
    issue-count tie and the original's truncated segment would stick."""
    merged: list[str] = []
    for i, orig_seg in enumerate(original):
        retry_seg = retry[i] if i < len(retry) else ""
        if not retry_seg:
            merged.append(orig_seg)
        elif not orig_seg:
            merged.append(retry_seg)
        elif _META_LEAK_RE.search(orig_seg) and not _META_LEAK_RE.search(retry_seg):
            merged.append(retry_seg)
        elif _META_LEAK_RE.search(retry_seg) and not _META_LEAK_RE.search(orig_seg):
            merged.append(orig_seg)
        else:
            orig_cov = max(_timestamps(orig_seg), default=0.0)
            retry_cov = max(_timestamps(retry_seg), default=0.0)
            merged.append(retry_seg if retry_cov > orig_cov else orig_seg)
    return merged


class LCVisionMoviemaker:
    @classmethod
    def INPUT_TYPES(cls):
        presets = _load_presets()
        preset_names = [CUSTOM_PRESET_LABEL] + list(presets.keys())
        default_preset = FALLBACK_PRESET if FALLBACK_PRESET in presets else preset_names[0]
        return {
            "required": {
                "vision_model": (MODEL_TYPE, {"tooltip": "Handle from LC Vision Loader."}),
                "story": ("STRING", {"multiline": True, "default": "", "tooltip": "The overall scene or story to plan across every segment."}),
                "preset": (preset_names, {"default": default_preset, "tooltip": "Which MiniMax H3 mode/format to write each segment for. 'Custom' reads its system prompt from the custom_system_prompt socket instead (falls back to this default preset if that's left empty). Add more presets in lc_vision_moviemaker_presets.json."}),
                "length_seconds": ("FLOAT", {"default": 10.0, "min": 1.0, "max": 3600.0, "step": 0.5, "tooltip": "Total planned length across every segment combined."}),
                "segments": ("INT", {"default": 1, "min": 1, "max": MAX_SEGMENTS, "tooltip": f"Number of separate generation calls to plan for (max {MAX_SEGMENTS}). Output sockets grow to match -- add another wire and this raises automatically, or set it directly."}),
            },
            "optional": {
                "custom_system_prompt": ("STRING", {"multiline": True, "default": "", "tooltip": "Used only when preset is 'Custom' -- read directly instead of a lc_vision_moviemaker_presets.json entry. The structural timing/continuity/reference rules still apply on top of this."}),
                "style_tag": (STYLE_TAG_OPTIONS, {"default": "None", "tooltip": "Commits every segment to a specific visual style. 'None' leaves style unconstrained."}),
                "reference_image_1": ("IMAGE", {"tooltip": "For R2VA/FL2VA presets. Labeled <Reference 1> to the model, written back as <Picture 1> in segment text."}),
                "reference_image_2": ("IMAGE", {"tooltip": "Labeled <Reference 2> / <Picture 2>."}),
                "reference_image_3": ("IMAGE", {"tooltip": "Labeled <Reference 3> / <Picture 3>."}),
                "reference_image_4": ("IMAGE", {"tooltip": "Labeled <Reference 4> / <Picture 4>."}),
                "reference_video": ("IMAGE", {"tooltip": "A frame-sequence batch, labeled <Target Video>. Informs motion/style/continuity rather than being treated as a person to individually describe. Sampled down to video_max_frames."}),
                "video_max_frames": ("INT", {"default": 8, "min": 1, "max": 64, "tooltip": "Reference video frames are evenly sampled down to this count before sending -- sending every frame of a long clip would blow the token budget."}),
                "max_image_side": ("INT", {"default": 768, "min": 0, "max": 4096, "tooltip": "Downscale any reference longer edge to this before sending. 0 = no resize."}),
                "jpeg_quality": ("INT", {"default": 90, "min": 10, "max": 100, "tooltip": "JPEG encoding quality for references sent to the model."}),
                "end_pad_seconds": ("FLOAT", {"default": 0.5, "min": 0.0, "max": 10.0, "step": 0.1, "tooltip": "LLMs are consistently bad at judging elapsed time and tend to undershoot a stated duration. This much is silently shaved off length_seconds before it's ever shown to the model (proportionally, across every segment), so its own undershoot lands close to your real target instead of well short of it. Raise it if segments still stop noticeably early; 0 disables."}),
                "max_tokens": ("INT", {"default": 4096, "min": 64, "max": 32768, "tooltip": "Upper limit on generated tokens for the WHOLE response (all segments together) -- raise this along with segment count."}),
                "temperature": ("FLOAT", {"default": 0.7, "min": 0.0, "max": 2.0, "step": 0.05, "tooltip": "Sampling randomness. 0 = deterministic and literal, higher = more varied wording at some cost to focus."}),
                "top_p": ("FLOAT", {"default": 0.9, "min": 0.0, "max": 1.0, "step": 0.01, "tooltip": "Nucleus sampling threshold. Lower = more focused, higher = more varied."}),
                "repetition_penalty": ("FLOAT", {"default": 1.1, "min": 0.5, "max": 2.0, "step": 0.01, "tooltip": "Penalizes tokens the model has already used. 1.0 = no penalty."}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 2**32 - 1, "tooltip": "Sampling seed."}),
                # a widget, not forceInput: socket-only inputs are listed before story, and a bypassed Moviemaker passes
                # the first STRING input on, which put the raw transcript in the prompt (Ver 10, 2026-12-01)
                "transcript": ("STRING", {"multiline": False, "default": "", "tooltip":"Timed lines from LC Load Audio's transcript (or LC Dialogue / LC Transcribe). Each line lands in its segment word for word at its real time. Pair it with a voice reference (REF2VA) so H3 speaks the lines in that voice. Unplug it when LC H3 Audio Sync is on: quoted lines plus Sync = silence. end_pad_seconds is ignored while this is plugged in."}),
                "plan": ("STRING", {"forceInput": True, "tooltip": "Optional: LC H3 Line Cuts' plan (or LC Sound Pipe Out's plan). Segments follow its cuts: one segment per part, each its own length, timed on that clip's own clock."}),
            },
        }

    # segments_json is the LAST output. The JS keeps it last in node.outputs while it trims the segment_N sockets, so
    # in the UI it sits at slot `segments` (not MAX_SEGMENTS): _run returns it at both places.
    RETURN_TYPES = tuple(["STRING"] * (MAX_SEGMENTS + 1))
    RETURN_NAMES = tuple(f"segment_{i}" for i in range(1, MAX_SEGMENTS + 1)) + ("segments_json",)
    OUTPUT_TOOLTIPS = tuple([""] * MAX_SEGMENTS) + (
        "Every planned segment as one JSON list of strings, in order (empty segments left out).",)
    FUNCTION = "run"
    CATEGORY = "LC Vision"
    DESCRIPTION = (
        "Plans a video as N independently-generated segments in one LLM call, so each "
        "segment is a self-contained MiniMax H3 prompt while the whole arc stays continuous."
    )

    def run(self, *args, **kwargs):
        try:
            return self._run(*args, **kwargs)
        finally:
            release(kwargs.get("vision_model", args[0] if args else None))

    def _replace(self, vision_model, rules, request, picture, video, video_max_frames, max_image_side, jpeg_quality,
                 max_tokens, temperature, top_p, repetition_penalty, seed, segments):
        """Replace and motion presets: one prompt from <Picture 1> + <Video 1>. The segment, story and
        timing rules are skipped (they fight a shot-for-shot copy); the preset's rules are the whole system prompt."""
        if picture is None or video is None:
            raise ValueError("[LC Vision] Character Replace and Motion Transfer need reference_image_1 (the picture) and "
                             "reference_video (the clip).")
        content: list[dict] = [{"type": "text", "text": "Request: " + (request.strip() or "Replace the main performer.")}]
        pic = _image_input_to_base64_list(picture, max_image_side, jpeg_quality)[:1]
        content.append({"type": "text", "text": "\n<Picture 1>"})
        content += [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in pic]
        frames = _image_input_to_base64_list(video, max_image_side, jpeg_quality)
        keep = _sample_indices(len(frames), video_max_frames)
        secs = len(frames) / 24.0
        content.append({"type": "text", "text": f"\n<Video 1> ({secs:.2f} s at 24 fps, {len(keep)} of {len(frames)} "
                                                f"frames, evenly spaced; each one is labeled with its time)"})
        for i in keep:  # a time on every frame: the model counts cuts and shot times from these, not from the frame count
            content.append({"type": "text", "text": f"t={i / 24.0:.2f}s"})
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frames[i]}"}})
        if getattr(vision_model, "is_qwen3_family", False):
            content = [{"type": "text", "text": "/no_think"}] + content
        response = generate_with_recovery(
            vision_model,
            messages=[{"role": "system", "content": rules}, {"role": "user", "content": content}],
            max_tokens=max_tokens, temperature=temperature, top_p=top_p, repeat_penalty=repetition_penalty, seed=seed,
        )
        if not response or "choices" not in response or not response["choices"]:
            raise RuntimeError("[LC Vision] Model returned an empty response.")
        text = strip_thinking(response["choices"][0].get("message", {}).get("content", "") or "").strip()
        segments = max(1, min(MAX_SEGMENTS, int(segments)))
        out = [text] + [""] * (MAX_SEGMENTS - 1) + [json.dumps([text], ensure_ascii=False)]
        if segments < MAX_SEGMENTS:
            out[segments] = out[-1]
        return tuple(out)

    def _run(
        self,
        vision_model: LCVisionModel,
        story: str,
        preset: str,
        length_seconds: float,
        segments: int,
        custom_system_prompt: str = "",
        style_tag: str = "None",
        reference_image_1=None,
        reference_image_2=None,
        reference_image_3=None,
        reference_image_4=None,
        reference_video=None,
        video_max_frames: int = 8,
        max_image_side: int = 768,
        jpeg_quality: int = 90,
        end_pad_seconds: float = 0.5,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        top_p: float = 0.9,
        repetition_penalty: float = 1.1,
        seed: int = 0,
        transcript: str = "",
        plan: str = "",
    ) -> tuple:
        if vision_model is None or (getattr(vision_model, "llm", None) is None
                                    and getattr(vision_model, "build_params", None) is None):
            raise ValueError("[LC Vision] Moviemaker received no model -- connect an LC Vision Loader.")

        references = [reference_image_1, reference_image_2, reference_image_3, reference_image_4]
        reference_count = sum(1 for r in references if r is not None)
        has_video = reference_video is not None

        presets = _load_presets()
        if preset == CUSTOM_PRESET_LABEL:
            preset_system_text = custom_system_prompt.strip()
            if not preset_system_text:
                fallback_entry = presets.get(FALLBACK_PRESET)
                if not fallback_entry:
                    raise ValueError(
                        f"[LC Vision] preset is 'Custom' with no custom_system_prompt, and the "
                        f"fallback preset '{FALLBACK_PRESET}' isn't in lc_vision_moviemaker_presets.json "
                        f"-- provide a system prompt, pick a preset, or restore that preset."
                    )
                print(f"[LC Vision] preset is 'Custom' but custom_system_prompt is empty -- falling back to '{FALLBACK_PRESET}'.")
                preset_system_text = fallback_entry["system_prompt"]
        else:
            preset_entry = presets.get(preset)
            if not preset_entry:
                raise ValueError(f"[LC Vision] Preset '{preset}' not found in lc_vision_moviemaker_presets.json.")
            preset_system_text = preset_entry["system_prompt"]
            if preset_entry.get("needs_reference") and not reference_count:
                print(f"[LC Vision] Warning: preset '{preset}' expects reference image(s), but none were connected.")
            if preset_entry.get("mode") in ("replace", "motion"):
                return self._replace(vision_model, preset_system_text, story, reference_image_1, reference_video,
                                     video_max_frames, max_image_side, jpeg_quality, max_tokens, temperature, top_p,
                                     repetition_penalty, seed, segments)

        segments = max(1, min(MAX_SEGMENTS, int(segments)))
        ui_segments = segments  # how many segment_N sockets the UI shows: segments_json sits right after them
        cuts = _parse_plan(plan) if plan and plan.strip() else None
        lengths = [p["seconds"] for p in cuts["parts"]] if cuts else None
        if cuts:
            segments = len(lengths)
        # LLMs consistently undershoot a stated duration -- rather than describe the
        # real length_seconds and hope the model's own pacing lands on it, plan
        # against a slightly shorter number so its natural undershoot lands close
        # to the real target instead of well short of it. Applied to the total (not
        # per-segment) so it shrinks every segment proportionally and the clock math
        # in _base_instructions/_segment_issues stays internally consistent -- the
        # model is never shown a number our own validation doesn't also use.
        lines = _parse_transcript(transcript)
        if transcript and transcript.strip() and not lines:
            print("[LC Vision] Moviemaker: transcript plugged in but no timed lines found ('0:01.20 - 0:03.40  text'); ignoring it.")
        # A real recording sets the clock: no end pad, or the lines would drift off the track.
        if cuts:  # a Line Cuts plan sets every length, and a recording sets the clock: no end pad
            planned_length = sum(lengths)
            segment_length = planned_length / segments
            per_segment = _lines_by_plan(lines, cuts) if lines else []
        else:
            planned_length = float(length_seconds) if lines else max(1.0, length_seconds - max(0.0, end_pad_seconds))
            segment_length = planned_length / segments
            per_segment = _lines_by_segment(lines, segments, segment_length) if lines else []

        system_prompt = _base_instructions(segments, planned_length, segment_length, reference_count, has_video, lengths)
        story_lines = [] if per_segment else _story_lines(story)
        if per_segment:
            system_prompt += _dialogue_instructions(per_segment, lengths)
        else:
            system_prompt += _story_plan(story, story_lines, segments, segment_length, lengths)
        system_prompt += "\n\n" + preset_system_text

        content: list[dict] = [{"type": "text", "text": story.strip() or "Plan a scene."}]
        for idx, ref in enumerate(references, start=1):
            if ref is None:
                continue
            frames = _image_input_to_base64_list(ref, max_image_side, jpeg_quality)
            if not frames:
                continue
            content.append({"type": "text", "text": f"\n<Reference {idx}>"})
            for b64 in frames:
                content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

        if reference_video is not None:
            all_frames = _image_input_to_base64_list(reference_video, max_image_side, jpeg_quality)
            if all_frames:
                keep = _sample_indices(len(all_frames), video_max_frames)
                content.append({"type": "text", "text": f"\n<Target Video> ({len(keep)} of {len(all_frames)} frames)"})
                for i in keep:
                    content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{all_frames[i]}"}})

        content = apply_style_tag_to_content(content, style_tag)

        effective_content = content
        if getattr(vision_model, "is_qwen3_family", False):
            effective_content = [{"type": "text", "text": "/no_think"}] + content

        def _call(sys_prompt, user_content, temp, seed_val):
            response = generate_with_recovery(
                vision_model,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_content},
                ],
                max_tokens=max_tokens,
                temperature=temp,
                top_p=top_p,
                repeat_penalty=repetition_penalty,
                seed=seed_val,
                # small models keep writing segments nobody asked for until max_tokens runs out
                stop=[f"###SEGMENT_{segments + 1}###"],
            )
            if not response or "choices" not in response or not response["choices"]:
                raise RuntimeError("[LC Vision] Model returned an empty response.")
            return strip_thinking(response["choices"][0].get("message", {}).get("content", "") or "")

        raw = _call(system_prompt, effective_content, temperature, seed)
        parsed = _parse_segments(raw, segments)

        issues = _segment_issues(parsed, segment_length, lengths)
        if per_segment:
            issues += _missing_lines(parsed, per_segment)
        gone = _missing_story_lines(parsed, story_lines) if story_lines else []
        if gone:
            issues.append("these lines from the story are missing: " + ", ".join(f'"{g}"' for g in gone)
                          + " -- every story line goes in, word for word, in order, spread over the whole span")
        if issues:
            print(f"[LC Vision] Moviemaker: issues on first pass ({'; '.join(issues)}); retrying once.")
            retry_system = system_prompt + (
                "\n\nYour previous response had specific problems: " + "; ".join(issues) + ". "
                "Fix exactly these problems this time -- every segment from 1 through the total "
                "must be present with its own ###SEGMENT_N### marker, cover close to its full "
                "duration, and advance the story rather than repeating an earlier segment."
            )
            raw_retry = _call(retry_system, effective_content, max(0.2, temperature - 0.2), seed + 1)
            parsed_retry = _parse_segments(raw_retry, segments)
            merged = _merge_best_segments(parsed, parsed_retry)
            if per_segment:  # the version that keeps the real lines wins, whatever its length
                for i, lines in enumerate(per_segment):
                    ok = lambda s: bool(s) and not _missing_lines([s], [lines])
                    retry_seg = parsed_retry[i] if i < len(parsed_retry) else ""
                    if not ok(merged[i]):
                        merged[i] = retry_seg if ok(retry_seg) else (parsed[i] if ok(parsed[i]) else merged[i])
            if story_lines:  # the pass that keeps the most story lines wins, then the one that runs longest
                def score(p):
                    return (-len(_missing_story_lines(p, story_lines)), max((max(_timestamps(s), default=0.0) for s in p if s), default=0.0))
                merged = max((merged, parsed_retry, parsed), key=score)
            parsed = merged

        if per_segment:
            who = _default_speaker(story)
            parsed = [_pin_lines(seg, lines, who) if seg else seg for seg, lines in zip(parsed, per_segment)]
        else:  # a transcript's lines keep their real times; without one, spread bunched beats over the span
            parsed = [_even_out_timestamps(seg, lengths[i] if lengths else segment_length) for i, seg in enumerate(parsed)]
            gone = _missing_story_lines(parsed, story_lines) if story_lines else []
            if gone:  # both passes dropped them: code writes them in at their planned stamp
                print(f"[LC Vision] Moviemaker: model left out {', '.join(repr(g) for g in gone)}; written in at the planned time.")
                at, who = _line_times(story, segments, segment_length, lengths), _default_speaker(story)
                for g in gone:
                    i, t = at.get(g, (segments - 1, _beat_times(lengths[-1] if lengths else segment_length)[-1]))
                    if parsed[i]:
                        parsed[i] = _insert_line(parsed[i], t, who, g)

        if cuts:
            # Line Cuts: every part is its own clip. Part 1 starts at 0; parts 2+ are H3 Extend clips whose clock
            # carries overlap_frames of the previous clip before the new video starts.
            parsed = [seg if i == 0 else _shift_timestamps(seg, cuts["overlap_s"]) for i, seg in enumerate(parsed)]
            segments_json = json.dumps([s for s in parsed if s], ensure_ascii=False)
        else:
            # The model plans each segment on its own local 0.00-based clock (see rule 1
            # in _base_instructions) -- shift each one onto the global timeline here,
            # deterministically, rather than asking the model to track running totals.
            parsed = [_shift_timestamps(seg, segment_length * i) for i, seg in enumerate(parsed)]
            kept = list(parsed)
            while kept and not kept[-1]:
                kept.pop()
            segments_json = json.dumps(kept, ensure_ascii=False)

        padded = list(parsed) + [""] * (MAX_SEGMENTS - len(parsed))
        out = padded[:MAX_SEGMENTS] + [segments_json]
        # The UI shows only segment_1..segment_<segments widget> and then segments_json, so the socket ComfyUI asks
        # for is slot ui_segments. Any segment past it has no socket in the UI (segments_json carries them all).
        if ui_segments < MAX_SEGMENTS:
            out[ui_segments] = segments_json
        return tuple(out)


NODE_CLASS_MAPPINGS = {
    NODE_ID: LCVisionMoviemaker,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    NODE_ID: NODE_DISPLAY_NAME,
}
