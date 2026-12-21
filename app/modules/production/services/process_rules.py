"""What a process does to the materials that go through it together.

Decided with the business owner (21 Dec 2026):

  COMMON SFG — the inputs become ONE output. Several materials go in and a
  single semi-finished article comes out:

      Mixing · Blending · Bar Forming · Krugger · Stuffing · Enrobing · Chocolate

  SEPARATE SFG — every other process. Each material keeps its own identity: ten
  raw materials roasted on one job card come out as ten semi-finished articles,
  not one. Sorting, Roasting, De-seeding, Blanching, Slicing, Dicing, Slivering,
  Flavouring and Weighing all work this way.

Where it matters: a merged process run (job_card_v2.create_merged_process_run)
puts several products on ONE shared process card. For a common-SFG process that
card produces one shared SFG feeding every product's packaging card. For a
separate-SFG process the card has no single output: each product keeps its own
SFG, carried on its own packaging card's input_code, and the card's boxes and
hand-offs are per product.

The frontend mirror is lib/processCatalog.ts (COMMON_SFG_PROCESSES /
isCommonSfgProcess). Keep the two lists in step.
"""
from __future__ import annotations

import re

#: As the process dropdown spells them (frontend PROCESS_OPTIONS).
COMMON_SFG_PROCESSES: tuple[str, ...] = (
    "Mixing", "Blending", "Bar Forming", "Krugger", "Stuffing", "Enrobing", "Chocolate",
)

# Matched as fragments of the lower-cased name, so the route master's spellings
# ("Create WIP: Blend & Form", "Enrobe / Choco-Coat", "Mixing + Krugger",
# "Kruger") classify like the dropdown's. A combined step is common when any part
# of it is: once something has been mixed in, there is one output.
_COMMON_FRAGMENTS: tuple[str, ...] = (
    "mix", "blend", "bar form", "krug", "stuff", "enrob", "choco",
)


def is_common_sfg_process(name) -> bool:
    """True when the process turns its inputs into ONE common SFG."""
    text = " ".join(str(name or "").lower().replace("_", " ").split())
    return bool(text) and any(f in text for f in _COMMON_FRAGMENTS)


# ── SFG names: article + process short form ────────────────────────────────
#
# An SFG is named by rule, not typed (decided 21 Dec 2026):
#
#     <article> · WIP · <short form of the process(es) it has been through>
#
# the shape the SFG catalogue already uses ("5 Grain Cereal · WIP · BlendForm",
# "… · WIP · DeSeed+Stuff"). The article is the RAW MATERIAL while a process
# keeps materials apart ("Cashew 320 · WIP · Roast"), and the product once a
# common-SFG process has combined them ("Dry Fruit Mix · WIP · Roast+Mix").

#: Short form per process, as the dropdown spells it (lower-cased).
PROCESS_SHORT_FORMS: dict[str, str] = {
    "sorting": "Sort", "flavouring": "Flav", "blending": "Blend", "bar forming": "Form",
    "roasting": "Roast", "de-seeding": "DeSeed", "deseeding": "DeSeed", "blanching": "Blanch",
    "slicing": "Slice", "dicing": "Dice", "slivering": "Sliver", "chocolate": "Choco",
    "stuffing": "Stuff", "enrobing": "Enrobe", "weighing": "Weigh", "mixing": "Mix",
    "krugger": "Krug", "kruger": "Krug", "x-ray": "Xray", "xray": "Xray", "salting": "Salt",
    # the route master's combined operations, as the SFG catalogue already abbreviates them
    "roast & flavour/salt": "RoastFlav", "blend & form": "BlendForm", "blanch & slice": "BlanchSlice",
    "enrobe / choco-coat": "Enrobe",
}

# Packing-family steps make the finished good, not an SFG.
_PACKING_FRAGMENTS: tuple[str, ...] = ("pack", "carton", "flow wrap", "blister", "sealing")


def process_parts(name) -> list[str]:
    """A job card's process name as its steps, in order: "Roasting + Flavouring +
    Mixing" -> ["Roasting", "Flavouring", "Mixing"]. A leading "Create WIP:" is
    dropped. Only "+" separates steps ("Roast & Flavour/Salt" is one)."""
    text = str(name or "").strip()
    if text.lower().startswith("create wip:"):
        text = text[len("create wip:"):]
    return [p for p in (" ".join(part.split()) for part in text.split("+")) if p]


def is_packing_process(part) -> bool:
    text = str(part or "").lower()
    return any(f in text for f in _PACKING_FRAGMENTS)


def short_form(part) -> str | None:
    """The short form of one process step; None for a packing step (no SFG).
    A process not in the table is its own name run together ("Hand Rolling" ->
    "HandRolling"), so an unlisted process still names its SFG."""
    if is_packing_process(part):
        return None
    text = " ".join(str(part or "").lower().split())
    if not text:
        return None
    if text in PROCESS_SHORT_FORMS:
        return PROCESS_SHORT_FORMS[text]
    return "".join(w[:1].upper() + w[1:] for w in re.split(r"[^a-z0-9]+", text) if w) or None


def sfg_name(article, shorts) -> str:
    """"<article> · WIP · <Short+Short>"."""
    return f"{' '.join(str(article or '').split())} · WIP · {'+'.join(shorts)}"


def output_template(process_name, fg_sku_name, rm_names) -> list[dict]:
    """The SFG outputs a job card's process makes, one line each, in order.

    Walks the steps of the process name. A step that keeps materials apart makes
    one SFG per raw material; a common-SFG step (is_common_sfg_process) makes
    ONE, named after the product, and everything after it is that one stream.
    The short forms accumulate, so the name says what the material has been
    through. Packing steps make no SFG and add no line.

    Each line: {seq, process, article, sfg_name, is_final}. is_final marks the
    lines whose kg add up to the card's own output — the last step's, when that
    step is not followed by packing (then the card's output is the finished good).
    """
    from app.modules.production.services.seam_mint_service import _base_recipe, _titled

    parts = process_parts(process_name)
    base = _base_recipe(fg_sku_name)
    product = " ".join(str(_titled(base) if base else (fg_sku_name or "")).split()) or "Output"
    seen: set[str] = set()
    streams: list[str] = []
    for n in rm_names or []:
        name = " ".join(str(n or "").split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            streams.append(name)
    merged = not streams
    making = [i for i, p in enumerate(parts) if short_form(p)]
    last_making = making[-1] if making else None
    ends_in_sfg = bool(parts) and last_making == len(parts) - 1

    lines: list[dict] = []
    shorts: list[str] = []
    for i, part in enumerate(parts):
        short = short_form(part)
        if not short:
            continue
        shorts = shorts + [short]
        if is_common_sfg_process(part):
            merged = True
        final = ends_in_sfg and i == last_making
        for article in ([product] if merged else streams):
            lines.append({"seq": len(lines) + 1, "process": part, "article": article,
                          "sfg_name": sfg_name(article, shorts), "is_final": final})
    return lines


async def separate_outputs(conn, job_card_id: int) -> list[dict]:
    """The per-product outputs of a merged process card that has NO shared SFG.

    One entry per packaging card hanging off it: {job_card_id, plan_line_id,
    fg_sku_name, sfg_code}. sfg_code is the product's own SFG (the packaging
    card's input_code) when its route names one, else the product's article
    name — a box and a WIP lot must carry SOME item code, and with no SFG#### the
    article is the only identity it has.

    [] for every other card: one that is not part of a merged run, or whose run
    produces a shared SFG (output_code set).
    """
    rows = await conn.fetch(
        """
        SELECT c.job_card_id, c.plan_line_id, c.fg_sku_name, c.input_code
          FROM job_card_v2 p
          JOIN job_card_v2 c ON c.prev_job_card_id = p.job_card_id AND c.deleted_at IS NULL
         WHERE p.job_card_id = $1
           AND p.deleted_at IS NULL
           AND p.process_group_id IS NOT NULL
           AND p.output_code IS NULL
         ORDER BY c.job_card_id
        """,
        job_card_id,
    )
    return [{"job_card_id": r["job_card_id"], "plan_line_id": r["plan_line_id"],
             "fg_sku_name": r["fg_sku_name"],
             "sfg_code": (r["input_code"] or "").strip() or (r["fg_sku_name"] or "").strip() or None}
            for r in rows]
