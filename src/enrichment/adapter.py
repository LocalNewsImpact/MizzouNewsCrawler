"""The only module permitted to import backfield.

Each function calls one backfield node (or, for the content gate, litellm
directly), converts the result into a StepResult, and converts any exception
into StepResult(ok=False). Nothing here raises for a model failure and nothing
here touches the database (docs/BACKFIELD_IMPLEMENTATION.md §2).

Token usage: backfield's nodes do not return usage, so a litellm success
callback accumulates it into a ContextVar for the duration of each call. The
callback is registered once, lazily; with no accumulator set it is a no-op, so
other litellm users in the process are unaffected.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Iterator

from src.enrichment.cost import RATES, call_cost
from src.enrichment.types import ArticleInput, StepResult

logger = logging.getLogger(__name__)

#: How many times one node is asked before the article is given up on.
#:
#: Two, not more: the failures seen are a model sampling something its own
#: validator refuses, and a second draw is usually valid. A third would
#: mostly pay again for a prompt the model cannot satisfy. Retrying here
#: rather than in the orchestrator is what keeps the article's earlier
#: steps, which are otherwise discarded and re-paid for.
STEP_ATTEMPTS = 2

#: The OpenRouter providers this pipeline will accept for its model.
#: EMPTY BY DEFAULT: no pin, the whole pool.
#:
#: There was a pin -- AtlasCloud, SiliconFlow, Baidu -- and it was removed
#: on 2026-09-14 because the reason for it was a misreading.
#:
#: The history, from the trace export in
#: gs://mizzou-openrouter-logs/openrouter-traces:
#:
#:     2026-08-22, 14,441 articles enriched clean
#:         AtlasCloud 24, SiliconFlow 5, Baidu 1  (of 30 sampled)
#:     2026-09-07, 46% of articles failing
#:         StreamLake 90, Friendli 19, AtlasCloud 5, Baidu 5, Alibaba 1
#:         (of 120 sampled)
#:
#: StreamLake served three quarters of the September traffic and none of
#: August's, and the failures were all one step returning "a confidence
#: outside 0.0-1.0". That was read as a defective provider, and the
#: response was to pin the pool to the three that had worked in August.
#:
#: It was not a defect. 65 is 0.65. Providers do not agree on the scale --
#: asked for the same thing, AtlasCloud answers 65 where SiliconFlow
#: answers 0.7 -- and backfield's validator treats a scale difference as a
#: bad value. `_on_a_unit_scale` normalises the response before backfield
#: parses it, which is the fix; the pin was only ever a way of choosing
#: providers that happened to share our scale.
#:
#: Keeping it had a cost of its own. OpenRouter routes by price within the
#: pin, so every call went to the cheapest member -- and on 2026-09-14 that
#: member returned 400 to 594 of 594 requests while its status reported
#: healthy. `allow_fallbacks: False` meant there was nowhere else to go:
#: 99 of 111 articles failed and burned an attempt each. A three-provider
#: pin is a narrow place to stand when one of them breaks.
#:
#: Set ENRICHMENT_PROVIDERS to pin again without a deploy if a provider
#: turns out to be genuinely wrong rather than differently scaled. Measure
#: it first -- that is the mistake this comment exists to record.
ENRICHMENT_PROVIDERS = tuple(
    name.strip()
    for name in os.getenv("ENRICHMENT_PROVIDERS", "").split(",")
    if name.strip()
)

PROMPTS_DIR = Path(__file__).parent / "prompts"
GATE_PROMPT_VERSION = "content_gate-v1"
GATE_WINDOW_CHARS = 800
FOCUS_PROMPT_VERSION = "focus-v4"
#: The scope prompt is the bundled `geographic_scope` preset plus two rules,
#: passed to the node as its custom prompt (prompts/geographic_scope.md):
#: a local team at a state event is local, and a statewide story is
#: statewide in the state it is about. 1,810 Missouri stories in March 2026
#: were `statewide`; in a sample of 25, 7 were local teams at state events.
#: v4: a one-town story is `city_municipality` even when it names neighbors,
#: the county or a multi-county service area; `regional` is a county or a
#: wider area as the subject. In WSU, Leavenworth's storm recovery and a
#: Chewelah clinic's funding were `regional` and lost their central place.
#: v5: a story about one school, library, clinic or station of a district
#: that serves several towns is about that town; only a district-wide story
#: (levy, budget, election, policy) is `regional`.
#: v6: the same rules in 1,300 words instead of 1,900, and the examples now
#: reach the model. The node substitutes every `{...}` in a custom prompt as
#: a placeholder, so v1-v5's JSON example blocks were sent empty: the model
#: saw each headline but never its category or rationale.
SCOPE_PROMPT_VERSION = "geographic_scope-v6"
FOCUS_MAX_CHARS = 20000
DEFAULT_TIMEOUT_S = 300

_USAGE_ACC: ContextVar[list | None] = ContextVar("enrichment_usage_acc", default=None)
_CALLBACK_REGISTERED = False

#: Which dataset the calls being made right now are for. Read by the wrapper
#: below and put in the request body as `user`, which OpenRouter records as
#: `external_user` on the generation -- the only field that survives the trip
#: and can say what the money was spent on. It goes in `extra_body`, because a
#: `user` KEYWORD never reaches the wire; see `_label_calls_with_the_dataset`.
_DATASET: ContextVar[str | None] = ContextVar("enrichment_dataset", default=None)
_WRAPPED = False


#: The context window of every model this pipeline calls, from OpenRouter's
#: model API (https://openrouter.ai/api/v1/models, read 2026-10-15).
#:
#: REGISTERED WITH LITELLM, NOT LOOKED UP. backfield sizes every prompt from
#: `litellm.get_model_info`, and litellm builds that table from a JSON file it
#: DOWNLOADS FROM GITHUB on import. The file carried this model at 163,840
#: input tokens through at least 2026-10-05 and has since dropped every
#: `openrouter/deepseek` entry (marked deprecated 2026-09-28 upstream; OpenRouter
#: still serves the model). With no entry, backfield assumes 8,000 tokens, and
#: the places prompt -- about 7,300 tokens of instructions before any article --
#: failed for every article: 192 failures in the first WSU enrichment run of
#: 2026-10-15, from an image unchanged since the September runs that passed.
MODEL_CONTEXT: dict[str, dict[str, int]] = {
    "openrouter/deepseek/deepseek-v3.2": {
        "max_input_tokens": 163_840,
        "max_output_tokens": 147_456,
    },
}
_MODELS_REGISTERED = False


def _register_model_context() -> None:
    """Tell litellm the context window of each model in `MODEL_CONTEXT`, once."""
    global _MODELS_REGISTERED
    if _MODELS_REGISTERED:
        return
    try:
        import litellm
    except ImportError:
        return  # absent in the crawler venv; see `_register_usage_callback`
    entries: dict[str, dict[str, Any]] = {}
    for model, window in MODEL_CONTEXT.items():
        entry: dict[str, Any] = {
            "litellm_provider": model.split("/", 1)[0],
            "mode": "chat",
            "max_tokens": window["max_output_tokens"],
            **window,
        }
        rate = RATES.get(model)
        if rate is not None:
            entry["input_cost_per_token"] = float(rate["in"])
            entry["output_cost_per_token"] = float(rate["out"])
        entries[model] = entry
    register = getattr(litellm, "register_model", None)
    if register is None:
        logger.warning(
            "litellm has no register_model; prompt budgets fall back to its "
            "downloaded model table"
        )
        return
    register(entries)
    _MODELS_REGISTERED = True


def _register_usage_callback() -> None:
    """Attach a usage collector to litellm, once per process."""
    global _CALLBACK_REGISTERED
    if _CALLBACK_REGISTERED:
        return
    try:
        import litellm
    except ImportError:
        # Absent in the crawler venv; present in the enrichment image via
        # backfield-ai. Without it, node calls fail on their own and usage
        # accounting is moot — so registration is best-effort.
        return

    def _collect(kwargs, completion_response, start_time, end_time):  # noqa: ANN001
        acc = _USAGE_ACC.get()
        if acc is None:
            return
        usage = getattr(completion_response, "usage", None)
        if usage is not None:
            acc.append(
                (
                    int(getattr(usage, "prompt_tokens", 0) or 0),
                    int(getattr(usage, "completion_tokens", 0) or 0),
                )
            )

    litellm.success_callback.append(_collect)
    _CALLBACK_REGISTERED = True


#: Keys whose value is a confidence, wherever they appear in a response.
#: `agate_nodes.article_metadata.parse` reads `confidence`,
#: `subject_confidence`, `need_confidence` and `score` for the same thing.
CONFIDENCE_KEYS = ("confidence", "score")


def _as_fraction(value):
    """A confidence on whatever scale the provider used, as a fraction.

    65 IS 0.65, NOT A BAD VALUE.

    `deepseek-v3.2` is one model name in front of fifteen providers, and
    they do not agree on the scale. Asked for "a number from 0.0 to 1.0",
    AtlasCloud has returned 65 where SiliconFlow returned 0.7 for the same
    kind of question. Both are the model answering correctly; one is
    answering in percent.

    `agate_nodes` validates `0.0 <= confidence <= 1.0` in a pydantic
    field_validator, so a percentage raises there -- inside the vendored
    package, before the orchestrator sees the payload. The step fails, and
    a step failing discards every result the article has collected and
    re-pays for them: nine consecutive validations per article turn a
    per-call scale mismatch into a per-article failure. That is the shape
    of the 46% on 2026-09-07, which was read as one provider being
    defective rather than as two scales.

    So the response is put on one scale here, at the seam we own, before
    backfield parses it:

      [0, 1]     already a fraction; untouched.
      (1, 100]   a percentage; divided by 100.
      [-1, 0)    a magnitude carrying a sign; its absolute value.
      (-100, -1) a signed percentage; its absolute value over 100.
      otherwise  left alone -- beyond 100 either way is not a scale
                 difference and backfield should still refuse it.

    Exactly 1 is the one ambiguous value: 1.0 confident, or 1 percent.
    It is left as 1.0, because a model that reports a value at all
    rarely reports one percent, and 1.0 is what the earlier scale
    already meant.

    A SIGN IS NOT A JUDGEMENT, and that was measured rather than assumed.
    The same two articles, the same `temporal_orientation` question, one
    call each to four providers on 2026-09-14:

        article                     SiliconFlow  DeepInfra  Novita  GMICloud
        "candidates to debate"      future 0.95  future 0.95  future -0.95  future -0.95
        "Mapping Ireland's Records" future 0.95  future 0.95  future -1.0   future -1.0

    The CATEGORY is identical across all four. Only the sign differs, and
    the magnitudes match exactly. So the minus is not negating the answer
    -- the category it would negate is the one the other providers assert
    positively -- and the absolute value recovers a correct answer rather
    than laundering a wrong one.

    This surfaced only when the provider pin came off: Novita and GMICloud
    were never in it, so they had never served this pipeline's traffic.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    magnitude = abs(number)
    if magnitude <= 1.0:
        # `abs` matters only for a negative; a value already in [0, 1] is
        # returned as it arrived.
        return magnitude if number < 0 else value
    if magnitude <= 100.0:
        return magnitude / 100.0
    return value


def _rescale(node):
    """Rewrite every confidence in a decoded response, at any depth."""
    if isinstance(node, dict):
        return {
            key: (
                _as_fraction(child)
                if (key in CONFIDENCE_KEYS or key.endswith("_confidence"))
                else _rescale(child)
            )
            for key, child in node.items()
        }
    if isinstance(node, list):
        return [_rescale(child) for child in node]
    return node


def _on_a_unit_scale(response):
    """Put a completion's confidences on a unit scale, in place.

    Best-effort by design: a response that is not JSON, or has no
    confidence in it, is returned untouched rather than raising. This sits
    in front of every model call the pipeline makes, and must never be the
    reason one fails.
    """
    try:
        choices = response.choices
    except AttributeError:
        return response
    for choice in choices or ():
        message = getattr(choice, "message", None)
        content = getattr(message, "content", None)
        if not isinstance(content, str) or "confidence" not in content.lower():
            continue
        try:
            decoded = json.loads(content)
        except (ValueError, TypeError):
            continue
        rescaled = _rescale(decoded)
        if rescaled != decoded:
            try:
                message.content = json.dumps(rescaled)
            except (TypeError, AttributeError):
                continue
    return response


def _label_calls_with_the_dataset() -> None:
    """Put the dataset on every completion's request body, once per process.

    The node steps call through agate_runtime into agate_nodes, which makes
    its own requests and has no idea a dataset exists. Those are the larger
    share of the bill -- 193,081 OpenRouter calls in 30 days for ~17,000
    enriched articles -- so labelling only what this module calls directly
    would attribute a fraction and leave the rest looking like overhead.

    So the label goes on at the one place every call passes through: litellm
    itself. This module already reaches into litellm to collect usage; this is
    the same reach for the same reason, and the wrapper is a pass-through in
    every respect but the request body.

    It has to be the BODY. `backfield_ai.completion` resolves
    `litellm.completion` at call time, so this wrapper does intercept the node
    calls -- but a `user` keyword is dropped by litellm's openrouter transform
    before the request is built, so labelling them that way changed nothing
    anybody could see. See the wrapper for the measurement.
    """
    global _WRAPPED
    if _WRAPPED:
        return
    try:
        import litellm
    except ImportError:
        # Absent in the crawler venv, present in the enrichment image --
        # the same best-effort as the usage callback above.
        return

    inner = litellm.completion

    @wraps(inner)
    def labelled(*args: Any, **kwargs: Any) -> Any:
        # The label rides in `extra_body`, not in the `user` kwarg.
        #
        # `user` is a standard OpenAI parameter but it is NOT in litellm's
        # supported set for the openrouter provider -- 31 params for
        # `openrouter/deepseek/deepseek-v3.2-20251201` and `user` is not among
        # them -- so its transform drops the argument and nothing on the wire
        # carries it. Measured against litellm 1.97.0 by pointing `api_base` at
        # a local listener and reading the body it received:
        #
        #     user="WSU-Washington-State"              -> body: model, messages
        #     extra_body={"user": "WSU-..."}           -> body: ... user
        #
        # In production that showed up as a field that is always empty:
        # `external_user` was set on 2 of 193,081 OpenRouter traces in 30 days,
        # and both of those were 13-token test calls made by hand. Every
        # enrichment call said only that the money was spent, so the cost page
        # showed a per-dataset figure for the recorded side and nothing at all
        # for the billed one.
        #
        # A caller's own `user` is relocated rather than honoured where it sits,
        # because sitting there it does nothing.
        dataset = kwargs.pop("user", None) or _DATASET.get()
        if dataset:
            extra = dict(kwargs.get("extra_body") or {})
            extra.setdefault("user", dataset)
            kwargs["extra_body"] = extra
        if ENRICHMENT_PROVIDERS:
            # Routing goes in extra_body: litellm passes it through to
            # OpenRouter untouched. Verified against the trace export --
            # a pinned call was served by SiliconFlow, an unpinned control
            # issued seconds later by AtlasCloud, so the constraint binds
            # rather than being quietly dropped.
            #
            # A caller that has already asked for providers keeps its own.
            extra = dict(kwargs.get("extra_body") or {})
            extra.setdefault(
                "provider",
                {"only": list(ENRICHMENT_PROVIDERS), "allow_fallbacks": False},
            )
            kwargs["extra_body"] = extra
        return _on_a_unit_scale(inner(*args, **kwargs))

    litellm.completion = labelled
    _WRAPPED = True


@contextmanager
def for_dataset(slug: str | None) -> Iterator[None]:
    """Label every completion made inside this block."""
    _label_calls_with_the_dataset()
    token = _DATASET.set(slug or None)
    try:
        yield
    finally:
        _DATASET.reset(token)


def _labelled(fn: Callable[..., StepResult]) -> Callable[..., StepResult]:
    """Run a step with its article's dataset on every completion inside it.

    On the steps rather than around the orchestrator: every path to a model
    goes through one of these, each already holds the article, and the
    orchestrator can keep being handed a stand-in adapter by its tests
    without knowing this exists.
    """

    @wraps(fn)
    def run(article: ArticleInput, *args: Any, **kwargs: Any) -> StepResult:
        with for_dataset(getattr(article, "dataset_slug", None)):
            return fn(article, *args, **kwargs)

    return run


def _load(node: str) -> Callable[[dict, dict], dict]:
    """Resolve a backfield node runner. Isolated so tests can patch it."""
    module = import_module(f"agate_runtime.nodes.{node}")
    return getattr(module, f"run_{node}")


def _article_text(article: ArticleInput) -> str:
    return f"Headline: {article.title}\n\n{article.content}"


def publication_place(article: ArticleInput) -> str | None:
    """ "Seymour, Missouri": where the publication is, for the model to tell
    apart places that share a name. None when neither is known."""
    from src.enrichment.fips import STATE_NAME_TO_USPS

    state = (article.publication_state or "").strip()
    if len(state) == 2:
        names = {v: k for k, v in STATE_NAME_TO_USPS.items()}
        state = names.get(state.upper(), state).title()
    city = (article.publication_city or "").strip()
    place = ", ".join(part for part in (city, state) if part)
    return place or None


#: Appended after the article for the places step. A Seymour, Missouri
#: weekly's "Seymour" came back as Seymour, Tennessee, Indiana and Wisconsin,
#: and a Marshfield, Missouri weekly's "Marshfield" as Marshfield, Wisconsin:
#: the model was given the headline and body only, so a bare town name was a
#: guess among every town of that name. AFTER the article, not before it, so
#: the node's dateline anchor -- the article's first line -- is untouched;
#: in "City, State" form, so the node's own state inference reads it. It is
#: not article text: grounding reads `article.content`, so a place named only
#: here is never recorded as the story's geography.
PLACES_CONTEXT = (
    "\n\n[Publication context, not part of the article: published in {place}. "
    "Use this only to decide which of several places with the same name the "
    "article means: a place it names without a state is the one in or near "
    "{place} unless the article says otherwise. Do not report {place} "
    "because of this line.]"
)


def _places_text(article: ArticleInput) -> str:
    place = publication_place(article)
    text = _article_text(article)
    return text + PLACES_CONTEXT.format(place=place) if place else text


def _run_node(
    step: str,
    node: str,
    params: dict[str, Any],
    inputs: dict[str, Any],
    model: str,
    attempts: int = STEP_ATTEMPTS,
) -> StepResult:
    """Run one node, retrying it rather than losing the article.

    A step failing does not fail the step's article gracefully: the
    orchestrator discards EVERY result it has collected and rewinds the
    article whole, so five good steps are thrown away and paid for again
    because the sixth returned something unparseable.

    Measured on 191 articles enriched on 2026-09-07: 87 of them -- 46% --
    came back with nothing written, and the sampled cause was one step,
    `temporal_orientation`, returning a confidence outside 0.0-1.0 which
    the response validator refuses. Every earlier step had passed. About
    $0.46 of $1.38 bought results that were dropped.

    The rate is per-article, not per-call: an article needs nine
    consecutive validations, so a modest per-call defect rate compounds.
    Retrying the one step is the cheapest place to break that chain,
    because the model is sampling and a second draw is usually valid.

    The failure is also logged. Those 87 recorded no reason anywhere --
    the outcome carries the error and `persist_outcome` writes only the
    attempt counter for a transient failure -- so finding this needed
    articles re-run through the orchestrator by hand.
    """
    _register_usage_callback()
    _register_model_context()
    last_error: str | None = None

    for attempt in range(1, attempts + 1):
        token = _USAGE_ACC.set([])
        try:
            fn = _load(node)
            payload = fn(params, inputs)
            if not isinstance(payload, dict):
                raise TypeError(
                    f"node returned {type(payload).__name__}, expected dict"
                )
            usage = _USAGE_ACC.get() or []
            tokens_in = sum(u[0] for u in usage)
            tokens_out = sum(u[1] for u in usage)
            return StepResult(
                step=step,
                ok=True,
                payload=payload,
                error=None,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                cost_usd=call_cost(model, tokens_in, tokens_out),
            )
        except Exception as exc:  # a model failure is a result, not an exception
            last_error = f"{type(exc).__name__}: {exc}"[:500]
            logger.warning(
                "enrichment step %s failed on attempt %d of %d: %s",
                step,
                attempt,
                attempts,
                last_error,
            )
        finally:
            _USAGE_ACC.reset(token)

    return StepResult(
        step=step,
        ok=False,
        payload=None,
        error=last_error,
        input_tokens=0,
        output_tokens=0,
        cost_usd=Decimal("0"),
    )


@_labelled
def run_scope(article: ArticleInput, model: str) -> StepResult:
    return _run_node(
        "scope",
        "article_metadata",
        {
            "model": model,
            "prompt_preset": "geographic_scope",
            "meta_type": "geographic_scope",
            "llmTimeout": DEFAULT_TIMEOUT_S,
            "prompt": (PROMPTS_DIR / "geographic_scope.md")
            .read_text()
            .replace("{publication}", publication_place(article) or "not known"),
        },
        {"text": _article_text(article)},
        model,
    )


@_labelled
def run_preset(article: ArticleInput, preset: str, model: str) -> StepResult:
    return _run_node(
        preset,
        "article_metadata",
        {
            "model": model,
            "prompt_preset": preset,
            "meta_type": preset,
            "llmTimeout": DEFAULT_TIMEOUT_S,
        },
        {"text": _article_text(article)},
        model,
    )


@_labelled
def run_places(article: ArticleInput, model: str) -> StepResult:
    return _run_node(
        "places",
        "place_extract",
        {"model": model},
        {"text": _places_text(article)},
        model,
    )


@_labelled
def run_people(article: ArticleInput, model: str) -> StepResult:
    return _run_node(
        "people",
        "person_extract",
        {"model": model},
        {"text": _article_text(article)},
        model,
    )


@_labelled
def run_organizations(article: ArticleInput, model: str) -> StepResult:
    return _run_node(
        "organizations",
        "organization_extract",
        {"model": model},
        {"text": _article_text(article)},
        model,
    )


_VALID_VERDICTS = {"news", "paywall", "not_news"}


@_labelled
def run_content_gate(
    article: ArticleInput, model: str, prefix_chars: int = GATE_WINDOW_CHARS
) -> StepResult:
    """Head+middle windows, direct litellm call (docs/BACKFIELD_IMPLEMENTATION.md §5.6)."""
    try:
        import litellm

        body = article.content or ""
        mid = max(0, len(body) // 2 - prefix_chars // 2)
        text = (
            f"Headline: {article.title}\n\n"
            f"START:\n{body[:prefix_chars]}\n\n"
            f"MIDDLE:\n{body[mid:mid + prefix_chars]}"
        )
        prompt = (PROMPTS_DIR / "content_gate.md").read_text().replace("{text}", text)
        response = litellm.completion(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=60,
            timeout=DEFAULT_TIMEOUT_S,
            response_format={"type": "json_object"},
        )
        raw = response.choices[0].message.content or ""
        # Some providers wrap JSON in a code fence despite response_format.
        raw = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.M).strip()
        parsed = json.loads(raw)
        verdict = parsed.get("verdict")
        if verdict not in _VALID_VERDICTS:
            raise ValueError(f"verdict {verdict!r} not in {sorted(_VALID_VERDICTS)}")
        usage = response.usage
        tokens_in = int(getattr(usage, "prompt_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "completion_tokens", 0) or 0)
        return StepResult(
            step="content_gate",
            ok=True,
            payload={
                "verdict": verdict,
                "reason": str(parsed.get("reason", ""))[:200],
                "prompt_version": GATE_PROMPT_VERSION,
            },
            error=None,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=call_cost(model, tokens_in, tokens_out),
        )
    except Exception as exc:
        return StepResult(
            step="content_gate",
            ok=False,
            payload=None,
            error=f"{type(exc).__name__}: {exc}"[:500],
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal("0"),
        )


@_labelled
def run_focus(article: ArticleInput, model: str) -> StepResult:
    """The central-geography claim: which one city/town is this story about.

    Direct litellm call like the gate. Instructions lead and the article text
    trails so the shared prefix caches across articles. The model's central
    answer feeds point resolution; its mention list is advisory (place_extract
    remains the mention source of record). Validated 5-for-5 against stories
    where the name-match heuristic failed (2026-08-21)."""
    try:
        import litellm

        text = (
            f"Headline: {article.title}\n\n{(article.content or '')[:FOCUS_MAX_CHARS]}"
        )
        prompt = (
            (PROMPTS_DIR / "focus.md")
            .read_text()
            .replace("{publication}", publication_place(article) or "not known")
            .replace("{text}", text)
        )
        response = litellm.completion(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            # v2 quotes the phrase it reasoned from, for the central
            # geography and every mention. 300 truncated the JSON and the
            # parse failed with it.
            max_tokens=900,
            timeout=DEFAULT_TIMEOUT_S,
            temperature=0,
            response_format={"type": "json_object"},
        )
        raw = response.choices[0].message.content or ""
        raw = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.M).strip()
        parsed = json.loads(raw)
        central = parsed.get("central") or {}
        # A COUNTY-ONLY ANSWER IS AN ANSWER (focus-v2).
        #
        # v1 could only say "city", so a story centred on a county
        # reached for the county seat -- 24.1% of fabricated points were
        # that. v2 tells the model to give the county and leave the city
        # empty instead, and on a 10-article sample it did so for 3 of
        # them. Raising here would have failed the whole focus step for
        # exactly the articles the new prompt handles best.
        if not central.get("city") and not central.get("county"):
            raise ValueError("no central geography in focus response")
        usage = response.usage
        tokens_in = int(getattr(usage, "prompt_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "completion_tokens", 0) or 0)
        return StepResult(
            step="focus",
            ok=True,
            payload={
                "central": {
                    # `or None` rather than str(): `str(None)` is the
                    # string "None", which v1 would have written into
                    # point_place the moment a city came back null.
                    "city": str(central.get("city") or "")[:120] or None,
                    "county": str(central.get("county") or "")[:120] or None,
                    "state": str(central.get("state") or "")[:40] or None,
                    "evidence": str(central.get("evidence") or "")[:300] or None,
                },
                "mentions": [
                    {
                        "city": str(m.get("city") or "")[:120] or None,
                        "county": str(m.get("county") or "")[:120] or None,
                        "state": str(m.get("state") or "")[:40] or None,
                        "evidence": str(m.get("evidence") or "")[:300] or None,
                    }
                    for m in (parsed.get("mentions") or [])
                    if isinstance(m, dict) and (m.get("city") or m.get("county"))
                ][:25],
                "rationale": str(parsed.get("rationale", ""))[:300],
                "prompt_version": FOCUS_PROMPT_VERSION,
            },
            error=None,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=call_cost(model, tokens_in, tokens_out),
        )
    except Exception as exc:
        return StepResult(
            step="focus",
            ok=False,
            payload=None,
            error=f"{type(exc).__name__}: {exc}"[:500],
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal("0"),
        )
