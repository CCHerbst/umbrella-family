"""Staged AI Content Guide & Language Detection pipeline with pluggable
OpenRouter LLM + TypeSafe AI Jev (Decisions API) providers and async job runner.

Pure Python stdlib only — zero external dependencies.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from evidence import gather_evidence, resolve_media_identity
from guide_schema import (
    ALL_CATEGORIES,
    CATEGORY_IDS,
    EXTRACTION_SYSTEM_PROMPT,
    INTENSITIES,
    INTENSITY_RANK,
    LANGUAGE_CATEGORIES,
    LANGUAGE_CATEGORY_SET,
    PROMPT_VERSION,
    REVIEW_SYSTEM_PROMPT,
    RUBRIC_VERSION,
    SCHEMA_VERSION,
    VISUAL_CATEGORY_SET,
    format_dialogue_excerpt_line,
    format_hms,
    format_time_frame,
    highest_intensity,
    normalize_guide_category,
    normalize_guide_intensity,
    now_iso,
    sanitize_clinical_text,
    sort_guide_rows,
    validate_content_guide,
    validate_event,
)
from language_detector import (
    build_anchor_srt,
    build_dialogue_scene_map,
    detect_language_events,
    parse_subtitle_cues,
    pick_dialogue_reference_anchor,
)

DEFAULT_OPENROUTER_MODEL = os.environ.get('OPENROUTER_MODEL', 'google/gemini-2.5-flash')
DEFAULT_SEARCH_MODEL = os.environ.get('OPENROUTER_SEARCH_MODEL', 'perplexity/sonar')
DEFAULT_REVIEW_MODEL = os.environ.get('OPENROUTER_REVIEW_MODEL', DEFAULT_OPENROUTER_MODEL)
DEFAULT_JEV_MODEL = os.environ.get('OPENROUTER_JEV_MODEL', 'typesafe/jev-latest')
MAX_GUIDE_BUDGET_USD = float(os.environ.get('MAX_GUIDE_COST_USD', '0.35'))
MAX_GUIDE_SECONDS = float(os.environ.get('MAX_GUIDE_SECONDS', '140'))

STAGE_LABELS = {
    'queued': 'Queued',
    'identifying_title': 'Identifying title',
    'gathering_evidence': 'Gathering evidence',
    'analyzing_scenes': 'Analyzing scenes & language',
    'checking_results': 'Checking results',
    'ready': 'Ready',
    'partial': 'Ready (partial coverage)',
    'ambiguous': 'Disambiguation needed',
    'failed': 'Failed',
    'cancelled': 'Cancelled',
}


class ProviderError(RuntimeError):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _extract_json_block(text):
    """Parse a JSON object from raw LLM output (handles accidental markdown fences)."""
    raw = str(text or '').strip()
    if not raw:
        raise ProviderError('malformed_output', 'Model returned empty output', retryable=True)
    if raw.startswith('```'):
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
    try:
        return json.loads(raw)
    except ValueError:
        m = re.search(r'\{[\s\S]*\}', raw)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                pass
    raise ProviderError('malformed_output', 'Model output was not valid JSON', retryable=True)


def _extraction_json_schema():
    return {
        'name': 'content_guide_extraction',
        'strict': True,
        'schema': {
            'type': 'object',
            'additionalProperties': False,
            'required': ['events', 'limitations'],
            'properties': {
                'events': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'additionalProperties': False,
                        'required': [
                            'startSeconds', 'endSeconds', 'timingStatus',
                            'timingUncertaintySeconds', 'situation', 'categories',
                            'primaryCategory', 'reason', 'evidenceIds',
                            'contentConfidence', 'editionMatch',
                        ],
                        'properties': {
                            'startSeconds': {'type': ['integer', 'null']},
                            'endSeconds': {'type': ['integer', 'null']},
                            'timingStatus': {'type': 'string', 'enum': ['verified', 'approximate', 'unknown', 'conflicting']},
                            'timingUncertaintySeconds': {'type': ['integer', 'null']},
                            'situation': {'type': 'string'},
                            'categories': {
                                'type': 'array',
                                'items': {
                                    'type': 'object',
                                    'additionalProperties': False,
                                    'required': ['category', 'intensity'],
                                    'properties': {
                                        'category': {'type': 'string', 'enum': list(CATEGORY_IDS)},
                                        'intensity': {'type': 'string', 'enum': list(INTENSITIES)},
                                    },
                                },
                            },
                            'primaryCategory': {'type': 'string', 'enum': list(CATEGORY_IDS)},
                            'reason': {'type': 'string'},
                            'evidenceIds': {'type': 'array', 'items': {'type': 'string'}},
                            'contentConfidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
                            'editionMatch': {'type': 'string', 'enum': ['exact', 'probable', 'unknown']},
                        },
                    },
                },
                'limitations': {'type': 'array', 'items': {'type': 'string'}},
            },
        },
    }


class OpenRouterProvider:
    """OpenRouter Chat Completions + Web Search + Telemetry adapter."""

    def __init__(self, api_key=None, model=None, search_model=None, review_model=None,
                 base_url='https://openrouter.ai/api/v1', timeout=55.0):
        self.api_key = (api_key or os.environ.get('OPENROUTER_API_KEY') or '').strip()
        self.model = (model or DEFAULT_OPENROUTER_MODEL).strip()
        self.search_model = (search_model or DEFAULT_SEARCH_MODEL).strip()
        self.review_model = (review_model or self.model).strip()
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.usage = {
            'calls': 0,
            'promptTokens': 0,
            'completionTokens': 0,
            'estimatedCostUsd': 0.0,
            'modelsUsed': [],
        }

    def is_configured(self):
        return bool(self.api_key)

    def _post(self, endpoint, payload, timeout=None):
        if not self.api_key:
            raise ProviderError('auth_error', 'OPENROUTER_API_KEY is not configured')
        if self.usage['estimatedCostUsd'] >= MAX_GUIDE_BUDGET_USD:
            raise ProviderError('budget_exceeded', 'Per-guide API budget cap reached')
        url = endpoint if endpoint.startswith('https://') else (self.base_url + endpoint)
        body = json.dumps(payload).encode('utf-8')
        headers = {
            'Authorization': 'Bearer ' + self.api_key,
            'Content-Type': 'application/json',
            'HTTP-Referer': 'https://cleancut.up.railway.app',
            'X-Title': 'CleanCut Studio',
            'User-Agent': 'UmbrellaFamilyFilterStudio/2.0',
        }
        req = Request(url, data=body, headers=headers, method='POST')
        try:
            with urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read(2 * 1024 * 1024).decode('utf-8', 'ignore'))
        except HTTPError as err:
            code = err.code
            detail = ''
            try:
                detail = err.read(4096).decode('utf-8', 'ignore')
            except Exception:
                pass
            err.close()
            if code in (401, 403):
                raise ProviderError('auth_error', 'OpenRouter authentication failed (HTTP %d)' % code)
            if code == 429:
                raise ProviderError('rate_limited', 'OpenRouter rate limit reached (HTTP 429)', retryable=True)
            if code >= 500:
                raise ProviderError('provider_error', 'OpenRouter server error (HTTP %d)' % code, retryable=True)
            raise ProviderError('provider_error', 'OpenRouter HTTP %d: %s' % (code, detail[:200]))
        except (TimeoutError, OSError, URLError) as exc:
            raise ProviderError('timeout', 'OpenRouter request timed out or network failed: %s' % exc, retryable=True)

    def _extract_citations(self, data, msg):
        """Extract real web citation URLs attached by Perplexity Sonar or OpenRouter :online."""
        urls = []
        for raw in (data.get('citations') or []):
            if isinstance(raw, str) and raw.startswith('http') and raw not in urls:
                urls.append(raw)
        for ann in (msg.get('annotations') or []):
            if not isinstance(ann, dict):
                continue
            uc = ann.get('url_citation') if isinstance(ann.get('url_citation'), dict) else ann
            u = uc.get('url') if isinstance(uc, dict) else None
            if isinstance(u, str) and u.startswith('http') and u not in urls:
                urls.append(u)
        return urls

    def _chat_completion(self, messages, model=None, json_schema=None, use_response_format=True, timeout=None, extra_body=None):
        chosen_model = model or self.model
        payload = {
            'model': chosen_model,
            'temperature': 0.1,
            'messages': messages,
        }
        if isinstance(extra_body, dict):
            payload.update(extra_body)
        if use_response_format:
            if json_schema:
                payload['response_format'] = {'type': 'json_schema', 'json_schema': json_schema}
            else:
                payload['response_format'] = {'type': 'json_object'}
        data = self._post('/chat/completions', payload, timeout=timeout)
        self.usage['calls'] += 1
        if chosen_model not in self.usage['modelsUsed']:
            self.usage['modelsUsed'].append(chosen_model)
        u = data.get('usage') or {}
        pt = int(u.get('prompt_tokens') or 0)
        ct = int(u.get('completion_tokens') or 0)
        self.usage['promptTokens'] += pt
        self.usage['completionTokens'] += ct
        cost = float(u.get('cost') or ((pt * 0.0000005) + (ct * 0.0000015)))
        self.usage['estimatedCostUsd'] = round(self.usage['estimatedCostUsd'] + cost, 6)

        choices = data.get('choices') or []
        if not choices:
            raise ProviderError('malformed_output', 'Model returned no choices', retryable=True)
        msg = choices[0].get('message') or {}
        if msg.get('refusal'):
            raise ProviderError('refusal', 'Model refused request: %s' % str(msg['refusal'])[:160])
        return msg.get('content') or '', self._extract_citations(data, msg)

    def chat_json(self, system_prompt, user_data, model=None, json_schema=None,
                  max_retries=2, use_response_format=True):
        chosen_model = model or self.model
        last_err = None
        messages = [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': json.dumps(user_data, ensure_ascii=False)},
        ]
        send_rf = bool(use_response_format)
        for attempt in range(max_retries + 1):
            try:
                content, _ = self._chat_completion(
                    messages,
                    model=chosen_model,
                    json_schema=json_schema if attempt == 0 else None,
                    use_response_format=send_rf,
                )
                return _extract_json_block(content), content
            except ProviderError as err:
                last_err = err
                if err.code in ('refusal', 'auth_error', 'budget_exceeded'):
                    raise
                # Many search/upstream models reject response_format with HTTP 400 -> retry once cleanly without it!
                if send_rf and 'HTTP 400' in str(err) and attempt < max_retries:
                    send_rf = False
                    continue
                if not err.retryable or attempt >= max_retries:
                    raise
                if err.code == 'malformed_output':
                    messages.append({
                        'role': 'user',
                        'content': 'Your previous output was not valid JSON matching the schema (%s). '
                                   'Return valid JSON only without inventing any missing evidence.' % err,
                    })
                time.sleep(min(2.0, 0.4 * (attempt + 1)))
        raise last_err or ProviderError('provider_error', 'Unknown OpenRouter failure')

    def search_parental_guides(self, media):
        """Stage B web search adapter using parallel focused Perplexity Sonar queries
        (full parental guide breakdown + dedicated Sex/Nudity/Depicted-Nudity deep dive)
        with automatic fallback to OpenRouter's built-in `:online` web search plugin.
        """
        if not self.is_configured():
            return []
        ep_part = ''
        if media.get('type') == 'episode' and media.get('seasonNumber') is not None:
            ep_part = ' Season %d Episode %d' % (media['seasonNumber'], media['episodeNumber'])
            if media.get('episodeTitle'):
                ep_part += ' "%s"' % media['episodeTitle']
        edition_part = (' (%s)' % media['edition']) if media.get('edition') else ''
        title_desc = '%s "%s" (%s)%s%s (IMDb: %s)' % (
            media.get('type', 'movie'), media.get('title', ''), media.get('releaseYear') or 'year unknown',
            edition_part, ep_part, media.get('imdb') or 'unknown',
        )

        general_query = (
            'Search published parental content guides and scene-by-scene advisories (Kids-In-Mind, IMDb Parents Guide, '
            'Common Sense Media, DoesTheDogDie, Parent Previews, BBFC, VidAngel/VideoSkip guides) specifically for %s.\n'
            'CRITICAL: Do NOT just give a 1-sentence MPAA rating summary. List EVERY SPECIFIC CONCERNING SCENE '
            'individually in chronological order — naming the characters, location, what happens visually, and the '
            'surrounding plot beat or dialogue context so each scene can be matched against a time-aligned transcript. '
            'Cover Sex & Nudity (every live-action nude/intimate scene AND every depicted nude drawing, sketch, '
            'sketchbook, photograph, TV screen display, or painting showing topless/nude figures separately), '
            'Violence & Gore (shootings, fights, injuries), Peril & Frightening Scenes, Death & Suicide/Self-Harm, '
            'Abuse/Intimidation, Disturbing Imagery, and Substance Use (drinking/smoking/drugs). Include explicit '
            'timestamps ONLY if a published source lists them. Do NOT mix in scenes from other episodes or remakes.\n'
            'Return ONLY a valid JSON object (no markdown fences) with this exact structure: '
            '{"sources":[{"title":"...","url":"https://...","sourceClass":"published_timestamped_guide|official_advisory_or_review","editionMatch":"probable|unknown","text":"detailed scene-by-scene factual breakdown of every specific concerning scene cited by this source"}]}'
            % title_desc
        )
        nudity_query = (
            'Search specifically the Sex & Nudity sections of Kids-In-Mind, IMDb Parents Guide, Common Sense Media, '
            'Parent Previews, and Doesthedogdie for %s.\n'
            'List EVERY SINGLE occurrence of nudity, partial nudity, toplessness, sexual content, or depicted nudity '
            'in chronological order from the opening scene to the credits — including ALL non-live depictions shown on screen '
            '(such as nude/topless drawings, sketches, sketchbooks, photographs, paintings, TV/news broadcasts, or artwork '
            'showing bare breasts or anatomy), AND list EVERY repeated appearance of a nude drawing/photo separately with '
            'its exact story beat, characters present, and what is said right around it so it can be matched to dialogue timestamps.\n'
            'Return ONLY a valid JSON object (no markdown fences) with this exact structure: '
            '{"sources":[{"title":"...","url":"https://...","sourceClass":"published_timestamped_guide|official_advisory_or_review","editionMatch":"probable|unknown","text":"complete chronological list of every sex, nudity, and depicted-nudity (drawings/sketches/photos/TV) moment from this source"}]}'
            % title_desc
        )
        sys_msg = (
            'You are a thorough parental guide researcher. Retrieve specific scene-by-scene details from '
            'published parental advisories (Kids-In-Mind, IMDb Parents Guide, Common Sense Media, Parent Previews, '
            'DoesTheDogDie) with real source URLs. Name every concrete individual scene — including depicted nudity '
            'in drawings, sketches, photos, or TV broadcasts — rather than vague rating summaries. '
            'Never invent URLs or timestamps not present in retrieved sources. Output valid JSON only.'
        )

        online_fallback = self.model if self.model.endswith(':online') else (self.model + ':online')
        search_models = [self.search_model]
        if online_fallback not in search_models:
            search_models.append(online_fallback)

        def _run_search(query_text, fallback_title):
            messages = [
                {'role': 'system', 'content': sys_msg},
                {'role': 'user', 'content': query_text},
            ]
            content = ''
            citations = []
            last_err = None
            for smodel in search_models:
                extra = {'web_search_options': {'search_context_size': 'high'}} if 'sonar' in smodel.lower() else None
                for use_extra in ([extra, None] if extra else [None]):
                    try:
                        content, citations = self._chat_completion(
                            messages, model=smodel, use_response_format=False, timeout=38.0, extra_body=use_extra,
                        )
                        if content and content.strip():
                            break
                    except ProviderError as err:
                        last_err = err
                        if err.code in ('auth_error', 'budget_exceeded'):
                            raise
                        if use_extra is not None and 'HTTP 400' in str(err):
                            continue
                        break
                if content and content.strip():
                    break

            if not content or not content.strip():
                if last_err:
                    raise last_err
                return []

            results = []
            try:
                parsed = _extract_json_block(content)
                for idx, item in enumerate((parsed.get('sources') or [])[:8]):
                    if isinstance(item, dict) and item.get('text'):
                        url = item.get('url') or (citations[idx] if idx < len(citations) else None)
                        results.append({
                            'title': item.get('title') or fallback_title,
                            'url': url,
                            'sourceClass': item.get('sourceClass') or 'official_advisory_or_review',
                            'sourceType': 'openrouter_web_search',
                            'editionMatch': item.get('editionMatch') or 'unknown',
                            'text': str(item.get('text'))[:6000],
                        })
            except ProviderError:
                clean_prose = str(content).strip()[:6000]
                if len(clean_prose) >= 60:
                    results.append({
                        'title': '%s (%s)' % (fallback_title, media.get('title', '')),
                        'url': citations[0] if citations else None,
                        'sourceClass': 'official_advisory_or_review',
                        'sourceType': 'openrouter_web_search',
                        'editionMatch': 'unknown',
                        'text': clean_prose,
                    })
            return results

        # Run general parental guide search & dedicated Sex/Nudity/Depicted-Nudity deep dive in parallel
        out = []
        errors = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_gen = pool.submit(_run_search, general_query, 'Web Parental Guide Research')
            f_nud = pool.submit(_run_search, nudity_query, 'Sex & Nudity Scene Research')
            for fut in (f_gen, f_nud):
                try:
                    out.extend(fut.result())
                except ProviderError as err:
                    if err.code in ('auth_error', 'budget_exceeded'):
                        raise
                    errors.append(err)

        if not out and errors:
            raise errors[0]

        # Deduplicate by URL (merging complementary details from general + nudity deep-dive searches)
        merged = []
        by_key = {}
        for item in out:
            key = (item.get('url') or '').strip().lower() or ('title:' + (item.get('title') or '').strip().lower())
            if key in by_key:
                prev = by_key[key]
                if item['text'] not in prev['text']:
                    prev['text'] = (prev['text'] + '\n\n' + item['text'])[:8000]
            else:
                by_key[key] = dict(item)
                merged.append(by_key[key])
        return merged[:10]


class JevDecisionProvider:
    """TypeSafe AI Jev ('System One' decision model) via OpenRouter Decisions API.

    Uses typed Choice / Score / Noul primitives for zero-drift classification,
    calibrated confidence scores, contextual language disambiguation, and fast
    independent Stage-F evidence auditing (~$0.042/M input, free output).
    """

    DECISIONS_URL = 'https://openrouter.ai/api/alpha/decisions'

    def __init__(self, api_key=None, model=None, timeout=12.0, post_fn=None):
        self.api_key = (api_key or os.environ.get('OPENROUTER_API_KEY') or '').strip()
        self.model = (model or DEFAULT_JEV_MODEL).strip()
        self.timeout = timeout
        self._post_fn = post_fn
        self._tripped = False
        self.usage = {'calls': 0, 'model': self.model}

    def is_configured(self):
        return bool(self.api_key or self._post_fn is not None) and not self._tripped

    def decide(self, state, questions):
        if self._tripped:
            raise ProviderError('provider_error', 'Jev Decisions circuit breaker open')
        if not self.api_key and self._post_fn is None:
            raise ProviderError('auth_error', 'OPENROUTER_API_KEY required for Jev Decisions API')
        payload = {
            'model': self.model,
            'state': state,
            'questions': questions,
        }
        if self._post_fn is not None:
            self.usage['calls'] += 1
            return self._post_fn(payload)
        req = Request(
            self.DECISIONS_URL,
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'Authorization': 'Bearer ' + self.api_key,
                'Content-Type': 'application/json',
                'HTTP-Referer': 'https://filter-studio-production.up.railway.app',
                'X-Title': 'CleanCut Studio',
                'User-Agent': 'UmbrellaFamilyFilterStudio/2.0',
            },
            method='POST',
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                self.usage['calls'] += 1
                return json.loads(resp.read(524288).decode('utf-8', 'ignore'))
        except HTTPError as err:
            code = err.code
            err.close()
            if code in (400, 401, 403, 404, 405, 422):
                self._tripped = True
            raise ProviderError('provider_error', 'Jev Decisions HTTP %d' % code, retryable=(code >= 500 or code == 429))
        except Exception as exc:
            raise ProviderError('timeout', 'Jev Decisions request failed: %s' % exc, retryable=True)

    def classify_language_candidates(self, candidates, max_items=60):
        """Pass 2 contextual language disambiguator using Jev Noul + Choice + Score."""
        subtype_criteria = {
            'benign': 'Innocent homonym, proper character name, sincere religious prayer/discussion, or non-offensive usage',
            'profanity': 'Swear words or expletives',
            'vulgar_language': 'Crude or obscene expressions',
            'religious_disrespect': 'Irreverent or profane use of sacred names (excluding sincere religious references)',
            'sexual_language': 'Explicit or suggestive sexual references in speech',
            'slurs': 'Derogatory identity-based slurs',
            'verbal_abuse': 'Threatening, degrading, or hostile verbal abuse',
        }
        verdicts = []
        consecutive_failures = 0
        for cand in candidates[:max_items]:
            if self._tripped or consecutive_failures >= 2:
                verdicts.append(None)
                continue
            state = (
                'Subtitle line: "%s"\nSurrounding dialogue context: "%s"\nFlagged candidate subtype: %s'
                % (cand['cueText'][:280], cand['contextWindow'][:520], cand['proposedSubtype'])
            )
            try:
                res = self.decide(state, {
                    'is_concerning': {
                        'type': 'noul',
                        'instructions': (
                            'Is the subtitle line genuinely concerning inappropriate language for a parental guide '
                            '(NOT an innocent homonym, character name, or sincere religious discussion/prayer)?'
                        ),
                    },
                    'subtype': {
                        'type': 'choice',
                        'instructions': 'Classify the primary language subtype of the subtitle line.',
                        'criteria': subtype_criteria,
                    },
                    'intensity': {
                        'type': 'score',
                        'instructions': 'Rate severity independent of context: low (mild), moderate, high (strong/explicit), very_high (extreme/hateful).',
                        'criteria': ['low', 'moderate', 'high', 'very_high'],
                    },
                })
                consecutive_failures = 0
                answers = res.get('answers') or res.get('results') or res
                prob = answers.get('is_concerning')
                if isinstance(prob, dict):
                    prob = prob.get('probability', prob.get('value', 0.5))
                prob = float(prob if prob is not None else 0.5)
                sub_ans = answers.get('subtype')
                chosen_sub = sub_ans.get('choice') if isinstance(sub_ans, dict) else str(sub_ans or 'benign')
                int_ans = answers.get('intensity')
                chosen_int = int_ans.get('level') or int_ans.get('choice') if isinstance(int_ans, dict) else str(int_ans or 'moderate')
                chosen_int = normalize_guide_intensity(chosen_int) or cand['proposedIntensity']
                if prob < 0.45 or chosen_sub == 'benign' or chosen_sub not in LANGUAGE_CATEGORY_SET:
                    verdicts.append({'concerning': False, 'method': 'dictionary+jev'})
                else:
                    conf = 'high' if prob >= 0.80 else ('medium' if prob >= 0.60 else 'low')
                    verdicts.append({
                        'concerning': True,
                        'subtype': chosen_sub,
                        'intensity': chosen_int,
                        'confidence': conf,
                        'method': 'dictionary+jev',
                    })
            except Exception:
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    self._tripped = True
                verdicts.append(None)  # Fallback per-item to deterministic contextual heuristic
        return verdicts

    def review_events(self, events, evidence_texts, sources_by_id, max_items=40):
        """Stage F independent auditor via Jev Noul + Score primitives."""
        audit_map = {}
        consecutive_failures = 0
        for ev in events[:max_items]:
            if self._tripped or consecutive_failures >= 2:
                break
            snippets = []
            for eid in ev.get('evidenceIds', [])[:3]:
                src = sources_by_id.get(eid) or {}
                txt = (evidence_texts.get(eid) or src.get('summary') or '')[:900]
                snippets.append('[%s | %s | edition=%s | timecodes=%s]: %s' % (
                    eid, src.get('sourceClass'), src.get('editionMatch'), src.get('timecodesPresent'), txt,
                ))
            state = (
                'Candidate Event:\n'
                '- Time: %s (status=%s)\n- Situation: %s\n- Categories: %s\n- Intensity: %s\n- Reason: %s\n\n'
                'Cited Evidence:\n%s'
                % (
                    ev.get('timeFrame'), ev.get('timingStatus'), ev.get('situation'),
                    ', '.join(c['category'] for c in ev.get('categories', [])),
                    ev.get('intensity'), ev.get('reason'),
                    '\n'.join(snippets),
                )
            )
            try:
                res = self.decide(state, {
                    'evidence_supports_event': {
                        'type': 'noul',
                        'instructions': 'Does the cited evidence genuinely support that this scene/content occurs without fabrication?',
                    },
                    'timing_is_honest': {
                        'type': 'noul',
                        'instructions': 'Is the event timingStatus honest relative to the cited evidence (i.e. not claiming verified without exact timecodes)?',
                    },
                    'intensity_check': {
                        'type': 'score',
                        'instructions': 'Independently rate the content intensity of the described event.',
                        'criteria': ['low', 'moderate', 'high', 'very_high'],
                    },
                })
                consecutive_failures = 0
                ans = res.get('answers') or res.get('results') or res
                sup = ans.get('evidence_supports_event')
                sup_p = float(sup.get('probability', sup.get('value', 0.7)) if isinstance(sup, dict) else (sup if sup is not None else 0.7))
                tim = ans.get('timing_is_honest')
                tim_p = float(tim.get('probability', tim.get('value', 0.7)) if isinstance(tim, dict) else (tim if tim is not None else 0.7))
                icheck = ans.get('intensity_check')
                jev_int = icheck.get('level') or icheck.get('choice') if isinstance(icheck, dict) else None
                jev_int = normalize_guide_intensity(jev_int)

                conf = 'high' if sup_p >= 0.80 else ('medium' if sup_p >= 0.55 else 'low')
                notes = []
                status = 'reviewed'
                if sup_p < 0.45:
                    status = 'needs_review'
                    notes.append('Independent Jev audit rated evidence support low (%.0f%%).' % (sup_p * 100))
                if tim_p < 0.50:
                    status = 'needs_review'
                    notes.append('Timing status may exceed evidence precision (Jev timing check %.0f%%).' % (tim_p * 100))
                if jev_int and abs(INTENSITY_RANK[jev_int] - INTENSITY_RANK[ev['intensity']]) >= 2:
                    status = 'needs_review'
                    notes.append('Intensity disagreement: Jev scored "%s" vs candidate "%s".' % (jev_int, ev['intensity']))
                audit_map[ev['id']] = {
                    'reviewStatus': status,
                    'contentConfidence': conf,
                    'reviewNote': ' '.join(notes) if notes else None,
                }
            except Exception:
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    self._tripped = True
                continue
        return audit_map


# --- Stage E: Reconcile, Deduplicate & Detect Conflicting Timings ---
def _situation_tokens(text):
    words = re.findall(r'[a-z]{3,}', str(text or '').lower())
    stop = {'the', 'and', 'with', 'for', 'from', 'that', 'this', 'character', 'characters', 'scene', 'dialogue'}
    return {w for w in words if w not in stop}


def reconcile_events(events):
    """Sort chronologically, consolidate corroborated duplicates, and flag materially conflicting timings.

    Never merges long unrelated intervals just because both share violence or profanity.
    """
    if not events:
        return []

    ordered = sort_guide_rows(list(events))
    merged = []

    for ev in ordered:
        ev_copy = dict(ev)
        ev_copy['categories'] = [dict(c) for c in ev.get('categories', [])]
        ev_copy['evidenceIds'] = list(ev.get('evidenceIds', []))
        ev_tokens = _situation_tokens(ev_copy.get('situation', ''))
        is_lang = all(c['category'] in LANGUAGE_CATEGORY_SET for c in ev_copy['categories'])

        consolidated = False
        for existing in merged:
            ex_is_lang = all(c['category'] in LANGUAGE_CATEGORY_SET for c in existing['categories'])
            if is_lang != ex_is_lang:
                continue
            same_primary = existing['primaryCategory'] == ev_copy['primaryCategory']
            ex_tokens = _situation_tokens(existing.get('situation', ''))
            overlap_words = len(ev_tokens & ex_tokens)
            sim = (overlap_words / max(1, min(len(ev_tokens), len(ex_tokens)))) if (ev_tokens and ex_tokens) else 0.0

            # Case 1: Both timed & closely overlapping on the same scene/concern -> corroborate & consolidate
            if (existing.get('startSeconds') is not None and ev_copy.get('startSeconds') is not None):
                s1, e1 = existing['startSeconds'], existing['endSeconds']
                s2, e2 = ev_copy['startSeconds'], ev_copy['endSeconds']
                overlaps = (s2 <= e1 + 15) and (s1 <= e2 + 15)
                combined_span = max(e1, e2) - min(s1, s2)
                if overlaps and same_primary and (sim >= 0.45 or (s1 == s2 and e1 == e2)) and combined_span <= 420:
                    existing['startSeconds'] = min(s1, s2)
                    existing['endSeconds'] = max(e1, e2)
                    for eid in ev_copy['evidenceIds']:
                        if eid not in existing['evidenceIds']:
                            existing['evidenceIds'].append(eid)
                    # Merge categories keeping higher intensity
                    cat_map = {c['category']: c['intensity'] for c in existing['categories']}
                    for c in ev_copy['categories']:
                        prev_i = cat_map.get(c['category'])
                        if prev_i is None or INTENSITY_RANK[c['intensity']] > INTENSITY_RANK[prev_i]:
                            cat_map[c['category']] = c['intensity']
                    existing['categories'] = [{'category': k, 'intensity': v} for k, v in cat_map.items()]
                    existing['intensity'] = highest_intensity(existing['categories'])
                    # Upgrade confidence when corroborated by >1 distinct source
                    if len(existing['evidenceIds']) >= 2 and existing.get('contentConfidence') == 'medium':
                        existing['contentConfidence'] = 'high'
                    existing['timeFrame'] = format_time_frame(
                        existing['startSeconds'], existing['endSeconds'], existing['timingStatus'],
                    )
                    consolidated = True
                    break

                # Case 2: Clearly the same named scene reported by different sources with materially conflicting timings (>90s off!)
                if not is_lang and same_primary and sim >= 0.65 and abs(s1 - s2) > 90:
                    if set(existing['evidenceIds']) != set(ev_copy['evidenceIds']):
                        existing['timingStatus'] = 'conflicting'
                        ev_copy['timingStatus'] = 'conflicting'
                        existing['reviewStatus'] = 'needs_review'
                        ev_copy['reviewStatus'] = 'needs_review'
                        note = 'Sources disagree on timing for this scene (%s vs %s).' % (
                            format_hms(s1), format_hms(s2),
                        )
                        existing['reviewNote'] = sanitize_clinical_text(note, 240)
                        ev_copy['reviewNote'] = sanitize_clinical_text(note, 240)

            # Case 3: Duplicate untimed event with identical primary category and strong textual similarity
            elif existing.get('startSeconds') is None and ev_copy.get('startSeconds') is None:
                if same_primary and sim >= 0.65:
                    for eid in ev_copy['evidenceIds']:
                        if eid not in existing['evidenceIds']:
                            existing['evidenceIds'].append(eid)
                    consolidated = True
                    break

        if not consolidated:
            merged.append(ev_copy)

    return sort_guide_rows(merged)


def build_cache_key(media, language='en'):
    parts = [
        str(media.get('imdb') or media.get('id') or '').lower(),
        str(media.get('type') or 'movie').lower(),
        str(media.get('seasonNumber') if media.get('seasonNumber') is not None else ''),
        str(media.get('episodeNumber') if media.get('episodeNumber') is not None else ''),
        re.sub(r'\s+', ' ', str(media.get('edition') or 'unspecified').strip().lower()),
        str(language or media.get('language') or 'en').lower()[:16],
        SCHEMA_VERSION,
        RUBRIC_VERSION,
    ]
    return '|'.join(parts)


# --- Full Staged Pipeline ---
def generate_content_guide(
    request,
    llm_provider=None,
    jev_provider=None,
    tmdb_api_key=None,
    fetcher_tmdb=None,
    fetcher_imdb=None,
    subtitle_fetcher=None,
    web_search_fn=None,
    progress_cb=None,
    cancel_event=None,
    existing_revisions=None,
):
    """Execute the full staged Content Guide + Language Detection pipeline (Sections 2–10)."""
    started_at = time.monotonic()

    def _check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise ProviderError('cancelled', 'Generation cancelled by user')
        if time.monotonic() - started_at > MAX_GUIDE_SECONDS:
            raise ProviderError('timeout', 'Guide generation exceeded time limit')

    def _stage(stage_name):
        if progress_cb:
            progress_cb(stage_name, STAGE_LABELS.get(stage_name, stage_name))

    # --- Stage A: Resolve Identity ---
    _stage('identifying_title')
    _check_cancel()
    id_res = resolve_media_identity(
        request,
        tmdb_api_key=tmdb_api_key,
        fetcher_tmdb=fetcher_tmdb,
        fetcher_imdb=fetcher_imdb,
    )
    if id_res['status'] == 'ambiguous':
        return {
            'status': 'ambiguous',
            'errorCode': 'ambiguous_title',
            'message': id_res['message'],
            'candidates': id_res['candidates'],
        }
    media = id_res['media']
    limitations = list(id_res.get('limitations') or [])
    cache_key = build_cache_key(media, language=request.get('language') or media.get('language'))

    # Setup providers
    openrouter_key = request.get('_openrouterApiKey') or os.environ.get('OPENROUTER_API_KEY')
    subdl_key = request.get('_subdlApiKey') or os.environ.get('SUBDL_API_KEY')
    opensubtitles_key = request.get('_opensubtitlesApiKey') or os.environ.get('OPENSUBTITLES_API_KEY')
    model_choice = request.get('model') or DEFAULT_OPENROUTER_MODEL
    use_jev = bool(request.get('useJev', True))
    use_web_search = bool(request.get('useWebSearch', True))
    fetch_subs = bool(request.get('fetchSubtitles', True))

    llm = llm_provider
    if llm is None and openrouter_key:
        llm = OpenRouterProvider(api_key=openrouter_key, model=model_choice)

    jev = jev_provider
    if jev is None and use_jev and openrouter_key:
        jev = JevDecisionProvider(api_key=openrouter_key)

    # --- Stage B: Gather Evidence ---
    _stage('gathering_evidence')
    _check_cancel()
    search_adapter = web_search_fn
    if search_adapter is None and use_web_search and llm is not None and llm.is_configured():
        search_adapter = llm.search_parental_guides

    ev_bundle = gather_evidence(
        media,
        evidence_assets=request.get('evidenceAssets') or [],
        fetch_subtitles=fetch_subs,
        web_search_fn=search_adapter,
        subtitle_fetcher=subtitle_fetcher,
        overview=id_res.get('overview') or '',
        subdl_api_key=subdl_key,
        opensubtitles_api_key=opensubtitles_key,
    )
    sources = ev_bundle['sources']
    sources_by_id = {s['id']: s for s in sources}
    evidence_texts = ev_bundle['evidenceTexts']
    subtitle_records = ev_bundle['subtitleRecords']
    dialogue_coverage = ev_bundle['dialogueCoverage']
    limitations.extend(ev_bundle['limitations'])

    # Parse primary subtitle track (if present) for runtime hint, dialogue scene map & reference anchor
    primary_cues = []
    dialogue_map = ''
    reference_anchor = None
    anchor_srt = ''
    if subtitle_records:
        parsed_sub = parse_subtitle_cues(subtitle_records[0]['text'])
        primary_cues = parsed_sub['cues']
        if primary_cues:
            dialogue_map = build_dialogue_scene_map(primary_cues)
            reference_anchor = pick_dialogue_reference_anchor(primary_cues)
            anchor_srt = build_anchor_srt(primary_cues)
            # Flag edition runtime mismatch if known runtime differs materially (>3 min) from subtitle length!
            if media.get('runtimeSeconds') and parsed_sub['durationSeconds'] > 0:
                diff = abs(int(media['runtimeSeconds']) - parsed_sub['durationSeconds'])
                if diff > 180:
                    limitations.append(
                        'Subtitle timeline length (%s) differs from resolved runtime (%s) by %d min; '
                        'subtitle edition may differ from your playback cut.'
                        % (format_hms(parsed_sub['durationSeconds']), format_hms(media['runtimeSeconds']), diff // 60)
                    )
            elif not media.get('runtimeSeconds') and parsed_sub['durationSeconds'] > 0:
                media['runtimeSeconds'] = parsed_sub['durationSeconds'] + 180  # credits headroom

    if not sources:
        return {
            'status': 'failed',
            'errorCode': 'unavailable_sources',
            'message': 'No evidence sources (subtitles, parental guides, or uploaded assets) were available for "%s". '
                       'Configure OPENROUTER_API_KEY for web research or attach an SRT/parental guide.' % media['title'],
            'limitations': limitations,
        }

    # --- Stage C: Analyze Scenes & Language ---
    _stage('analyzing_scenes')
    _check_cancel()

    candidate_events = []
    raw_llm_response = None
    llm_partial_error = None
    language_stats = None

    # C1. Hybrid Language Detection on time-aligned subtitles/transcripts
    if subtitle_records:
        sub_rec = subtitle_records[0]
        lang_classifier = jev.classify_language_candidates if (jev is not None and jev.is_configured()) else None
        lang_res = detect_language_events(
            sub_rec['text'],
            evidence_id=sub_rec['sourceId'],
            edition_match=sub_rec['editionMatch'],
            audio_language=sub_rec.get('language') or media.get('language') or 'en',
            classifier=lang_classifier,
        )
        candidate_events.extend(lang_res['events'])
        limitations.extend(lang_res['limitations'])
        language_stats = lang_res['stats']

    # C2. Structured-JSON LLM Extraction for Visual & Thematic Scenes (grounded in evidence + SRT map)
    non_sub_sources = [s for s in sources if s['sourceClass'] != 'time_aligned_captions']
    if llm is not None and llm.is_configured() and (non_sub_sources or dialogue_map):
        evidence_payload = []
        for s in sources:
            if s['sourceClass'] == 'time_aligned_captions':
                # Supply dense 30s time-coded dialogue transcript with explicit integer seconds so the
                # LLM can accurately anchor visual/thematic scenes to real startSeconds/endSeconds windows.
                evidence_payload.append({
                    'id': s['id'],
                    'sourceClass': s['sourceClass'],
                    'title': s['title'],
                    'editionMatch': s['editionMatch'],
                    'supports': s['supports'],
                    'timecodesPresent': True,
                    'excerpt': (
                        'Full chronological time-aligned dialogue transcript (format: [HH:MM:SS (startSeconds) - HH:MM:SS (endSeconds)] dialogue). '
                        'Actively match each visual/thematic scene from the parental guide sources to its dialogue window in this transcript '
                        'to produce timingStatus="approximate" with exact startSeconds/endSeconds copied from these timestamps '
                        '(and cite BOTH the parental guide source ID and this subtitle source ID in evidenceIds). '
                        'Do NOT mark dialogue-anchored visual boundaries as "verified":\n'
                        + dialogue_map
                    ),
                })
            else:
                evidence_payload.append({
                    'id': s['id'],
                    'sourceClass': s['sourceClass'],
                    'title': s['title'],
                    'url': s.get('url'),
                    'editionMatch': s['editionMatch'],
                    'supports': s['supports'],
                    'timecodesPresent': s['timecodesPresent'],
                    'excerpt': evidence_texts.get(s['id'], s['summary'])[:4500],
                })

        user_payload = {
            'media': media,
            'audienceAge': int(request.get('audienceAge') or 13),
            'note': (
                'Extract specific, distinct visual and thematic parental content scenes grounded in the supplied sources '
                '(break general category advisories into individual scenes wherever the sources + transcript identify them). '
                'For EVERY visual/thematic scene that corresponds to identifiable dialogue in the time_aligned_captions transcript, '
                'locate its start and end window in the transcript, copy startSeconds and endSeconds from the matching transcript timestamps, '
                'set timingStatus="approximate" with timingUncertaintySeconds (typically 20-45), and include BOTH the advisory source ID '
                'and the subtitle source ID in evidenceIds. Be sure to include ALL depicted nudity shown on screen (drawings, sketches, '
                'sketchbooks, photos, paintings, or TV displays showing bare breasts/nude figures) tagged with "nudity", emitting a '
                'SEPARATE timestamped event for EACH distinct appearance across the film (even when dialogue only says "this drawing" or '
                '"the picture"), and for any continuous multi-minute nudity or intimate scene cover the ENTIRE start-to-finish window '
                'without leaving uncovered gaps in the middle. Only leave timingStatus="unknown" if the scene truly has no recognizable anchor '
                'in the transcript. Individual dialogue profanity/language occurrences are already handled by the dedicated language scanner; '
                'only include language events here if a non-subtitle advisory highlights something absent from subtitles.'
            ),
            'sources': evidence_payload,
        }
        try:
            extracted, raw_llm_response = llm.chat_json(
                EXTRACTION_SYSTEM_PROMPT,
                user_payload,
                json_schema=_extraction_json_schema(),
                max_retries=2,
            )
            for idx, raw_ev in enumerate(extracted.get('events') or [], 1):
                if not isinstance(raw_ev, dict):
                    continue
                ev_item = dict(raw_ev)
                ev_item.setdefault('id', 'scene_%03d' % idx)
                # Downgrade overclaimed 'verified' timing deterministically rather than crashing whole guide
                if ev_item.get('timingStatus') == 'verified':
                    cited = [sources_by_id[e] for e in (ev_item.get('evidenceIds') or []) if e in sources_by_id]
                    exact_ok = any(
                        s['sourceClass'] in ('human_reviewed_timing', 'timestamped_media_analysis')
                        and s['editionMatch'] == 'exact' and s['timecodesPresent']
                        for s in cited
                    )
                    if not exact_ok:
                        ev_item['timingStatus'] = 'approximate' if ev_item.get('startSeconds') is not None else 'unknown'
                        if ev_item['timingStatus'] == 'approximate' and not ev_item.get('timingUncertaintySeconds'):
                            ev_item['timingUncertaintySeconds'] = 30
                try:
                    valid_ev = validate_event(
                        ev_item, sources_by_id, runtime_seconds=media.get('runtimeSeconds'), strict_ids=True,
                    )
                    candidate_events.append(valid_ev)
                except ValueError:
                    # Drop invalid/fabricated candidate rows strictly (Section 9: retain valid independently supported rows only)
                    continue
            for lim in extracted.get('limitations') or []:
                clean_lim = sanitize_clinical_text(lim, 240)
                if clean_lim and clean_lim not in limitations:
                    limitations.append(clean_lim)
        except ProviderError as err:
            llm_partial_error = err
            if not candidate_events:
                return {
                    'status': 'failed',
                    'errorCode': err.code,
                    'message': str(err),
                    'limitations': limitations,
                }
            limitations.append('AI scene extraction returned an error (%s); retaining verified/deterministic detections only.' % err.code)
    elif llm is None or not llm.is_configured():
        limitations.append(
            'OpenRouter API key not configured; ran deterministic subtitle/language analysis only (visual/thematic AI extraction skipped).'
        )

    # --- Stage D & E: Validate & Reconcile ---
    _check_cancel()
    validated_rows = []
    for ev in candidate_events:
        try:
            validated_rows.append(
                validate_event(ev, sources_by_id, runtime_seconds=media.get('runtimeSeconds'), strict_ids=True)
            )
        except ValueError:
            continue
    reconciled_rows = reconcile_events(validated_rows)

    # Attach timestamp-matched scene dialogue excerpts to visual/thematic rows when subtitles exist
    if subtitle_records:
        all_sub_cues = [c for rec in subtitle_records for c in (rec.get('cues') or [])]
        if all_sub_cues:
            for row in reconciled_rows:
                if row.get('excerptLines') or row.get('startSeconds') is None:
                    continue
                s_start = float(row['startSeconds'])
                s_end = float(row.get('endSeconds') or (s_start + 30.0))
                window_cues = [
                    c for c in all_sub_cues
                    if float(c['endSeconds']) >= s_start - 5.0 and float(c['startSeconds']) <= s_end + 5.0
                ]
                if window_cues:
                    row['excerptLines'] = [
                        {
                            'time': format_hms(int(round(float(c['startSeconds'])))),
                            'textMasked': format_dialogue_excerpt_line(c.get('text', ''), reveal_non_slurs=False),
                            'textRevealed': format_dialogue_excerpt_line(c.get('text', ''), reveal_non_slurs=True),
                            'isMatch': False,
                        }
                        for c in window_cues[:4]
                        if (c.get('text') or '').strip()
                    ]

    # --- Stage F: Independent Review (Jev preferred, OpenRouter secondary reviewer fallback) ---
    _stage('checking_results')
    _check_cancel()
    reviewer_used = 'deterministic_only'
    if reconciled_rows:
        if jev is not None and jev.is_configured():
            audit_map = jev.review_events(reconciled_rows, evidence_texts, sources_by_id)
            if audit_map:
                reviewer_used = 'jev:' + jev.model
                for row in reconciled_rows:
                    verdict = audit_map.get(row['id'])
                    if verdict:
                        row['reviewStatus'] = verdict['reviewStatus']
                        row['contentConfidence'] = verdict['contentConfidence']
                        if verdict.get('reviewNote'):
                            row['reviewNote'] = verdict['reviewNote']
        if reviewer_used == 'deterministic_only' and llm is not None and llm.is_configured() and request.get('runSecondPassReview', True):
            try:
                rev_payload = {
                    'media': media,
                    'sources': [{'id': s['id'], 'sourceClass': s['sourceClass'], 'editionMatch': s['editionMatch'],
                                 'timecodesPresent': s['timecodesPresent'], 'summary': s['summary']} for s in sources],
                    'candidates': [{
                        'id': r['id'], 'timeFrame': r['timeFrame'], 'timingStatus': r['timingStatus'],
                        'situation': r['situation'], 'categories': r['categories'], 'intensity': r['intensity'],
                        'reason': r['reason'], 'evidenceIds': r['evidenceIds'],
                        'sceneDialogue': [
                            '%s %s' % (ln.get('time', ''), ln.get('textMasked', ''))
                            for ln in (r.get('excerptLines') or [])[:4]
                        ],
                    } for r in reconciled_rows[:60]],
                }
                rev_out, _ = llm.chat_json(REVIEW_SYSTEM_PROMPT, rev_payload, model=llm.review_model, max_retries=1)
                reviewer_used = 'llm:' + llm.review_model
                verdicts_by_id = {
                    str(v.get('id')): v for v in (rev_out.get('verdicts') or []) if isinstance(v, dict)
                }
                kept = []
                for row in reconciled_rows:
                    v = verdicts_by_id.get(row['id'])
                    if v:
                        decision = str(v.get('decision') or 'keep').lower()
                        if decision == 'drop' and not row.get('isLanguageEvent'):
                            continue
                        if decision == 'needs_review':
                            row['reviewStatus'] = 'needs_review'
                            if v.get('note'):
                                row['reviewNote'] = sanitize_clinical_text(v['note'], 240)
                        elif decision == 'keep':
                            row['reviewStatus'] = 'reviewed'
                    kept.append(row)
                reconciled_rows = kept
                for omitted in rev_out.get('omittedCategories') or []:
                    limitations.append('Independent review noted possibly omitted category in sources: %s' % sanitize_clinical_text(omitted, 80))
            except Exception:
                limitations.append('Independent LLM second-pass review did not complete; rows remain marked unreviewed.')

    # Compute honest visual coverage (Section 7: full transcript alone NEVER establishes full visual coverage!)
    has_exact_visual = any(
        s['sourceClass'] in ('human_reviewed_timing', 'timestamped_media_analysis') and s['editionMatch'] == 'exact'
        for s in sources
    )
    has_any_visual_advisory = any(
        s['sourceClass'] in ('human_reviewed_timing', 'timestamped_media_analysis',
                             'published_timestamped_guide', 'official_advisory_or_review')
        for s in sources
    )
    if has_exact_visual:
        coverage = 'full_review'
    elif has_any_visual_advisory:
        coverage = 'partial'
    else:
        coverage = 'insufficient'
        if subtitle_records:
            limitations.append(
                'Only subtitle/dialogue evidence was available; visual-only content (nudity, violence, disturbing imagery without dialogue) is NOT fully covered.'
            )

    if not any(r.get('timingStatus') in ('verified', 'approximate') for r in reconciled_rows) and reconciled_rows:
        limitations.append('Scene timing unavailable: all extracted items are untimed advisories ("Not established").')

    # Deduplicate limitations preserving order
    dedup_lims = []
    for lim in limitations:
        if lim and lim not in dedup_lims:
            dedup_lims.append(lim)

    # --- Stage G: Deterministic Final Validation + Human Revisions Preservation ---
    duration_ms = int((time.monotonic() - started_at) * 1000)
    telemetry = {
        'promptVersion': PROMPT_VERSION,
        'schemaVersion': SCHEMA_VERSION,
        'rubricVersion': RUBRIC_VERSION,
        'reviewer': reviewer_used,
        'durationMs': duration_ms,
        'evidenceHashes': [s['contentHash'] for s in sources if s.get('contentHash')],
        'llmUsage': llm.usage if llm is not None else {'calls': 0, 'promptTokens': 0, 'completionTokens': 0, 'estimatedCostUsd': 0.0, 'modelsUsed': []},
        'jevCalls': jev.usage['calls'] if jev is not None else 0,
        'languageStats': language_stats,
        'cacheKey': cache_key,
    }

    guide = validate_content_guide({
        'id': request.get('existingGuideId') or ('gd_' + uuid.uuid4().hex[:12]),
        'media': media,
        'audienceAge': int(request.get('audienceAge') or 13),
        'coverage': coverage,
        'dialogueCoverage': dialogue_coverage,
        'rows': reconciled_rows,
        'sources': sources,
        'limitations': dedup_lims,
        'referenceAnchor': reference_anchor,
        'anchorSrt': anchor_srt,
        'telemetry': telemetry,
        'generatedAt': now_iso(),
    })

    if existing_revisions:
        guide = apply_human_revisions_to_guide(guide, existing_revisions)

    final_status = 'partial' if llm_partial_error else 'ready'
    _stage(final_status)
    return {
        'status': final_status,
        'cacheKey': cache_key,
        'guide': guide,
        'rawResponse': raw_llm_response,
    }


def apply_human_revisions_to_guide(guide, revisions):
    """Apply persisted human edits cleanly on top of a guide without regeneration ever overwriting them."""
    if not revisions:
        return guide
    rev_by_event = {r['event_id']: r for r in revisions}
    sources_by_id = {s['id']: s for s in guide.get('sources', [])}
    out_rows = []
    seen = set()
    for row in guide.get('rows', []):
        ev_id = row['id']
        seen.add(ev_id)
        rev = rev_by_event.get(ev_id)
        if not rev:
            out_rows.append(row)
            continue
        if rev.get('deleted'):
            continue
        patch = rev.get('patch') or {}
        merged = dict(row)
        merged.update(patch)
        non_toggle_keys = [k for k in patch.keys() if k != 'enabled']
        if non_toggle_keys:
            merged['humanEdited'] = True
            merged['reviewStatus'] = patch.get('reviewStatus') or 'reviewed'
        if merged.get('timingStatus') == 'verified':
            merged['editionMatch'] = 'exact'
        merged['timeFrame'] = format_time_frame(
            merged.get('startSeconds'), merged.get('endSeconds'), merged.get('timingStatus'),
        )
        out_rows.append(validate_event(
            merged, sources_by_id, runtime_seconds=guide['media'].get('runtimeSeconds'), strict_ids=False,
        ))

    # Also retain any human-added custom rows not present in regenerated rows
    for ev_id, rev in rev_by_event.items():
        if ev_id in seen or rev.get('deleted'):
            continue
        patch = rev.get('patch') or {}
        if patch.get('situation') and patch.get('categories'):
            custom_row = dict(patch, id=ev_id, humanEdited=True, reviewStatus='reviewed')
            if not custom_row.get('evidenceIds'):
                custom_row['evidenceIds'] = [guide['sources'][0]['id']] if guide.get('sources') else ['human_review']
            try:
                out_rows.append(validate_event(
                    custom_row, sources_by_id, runtime_seconds=guide['media'].get('runtimeSeconds'), strict_ids=False,
                ))
            except ValueError:
                continue

    updated = dict(guide)
    updated['rows'] = sort_guide_rows(out_rows)
    return validate_content_guide(updated)


class GuideJobManager:
    """Async background job runner persisted in SQLite with cancellation and cache hits."""

    def __init__(self, store, max_workers=2):
        self.store = store
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='guide-job')
        self._cancel_events = {}
        self._lock = threading.Lock()

    def submit(self, request, tmdb_api_key=None, llm_provider=None, jev_provider=None,
               subtitle_fetcher=None, web_search_fn=None):
        force_refresh = bool(request.get('forceRefresh', False))
        # Fast-path cache check if IMDb/mediaId is already explicit and forceRefresh is False
        imdb_raw = str(request.get('mediaId') or request.get('imdb') or '').strip().lower()
        if not force_refresh and re.fullmatch(r'tt\d{7,10}', imdb_raw) and not request.get('evidenceAssets'):
            probe_media = {
                'imdb': imdb_raw,
                'type': str(request.get('mediaType') or request.get('media_type') or 'movie').lower(),
                'seasonNumber': request.get('seasonNumber'),
                'episodeNumber': request.get('episodeNumber'),
                'edition': request.get('edition'),
                'language': request.get('language') or 'en',
            }
            ckey = build_cache_key(probe_media, probe_media['language'])
            cached = self.store.get_guide_by_cache_key(ckey)
            if cached and (cached.get('rows') or cached.get('coverage') == 'full_review'):
                job_id = 'job_' + uuid.uuid4().hex[:12]
                job = self.store.create_job(job_id, ckey, request, status='ready', stage='ready',
                                            stage_label='Ready (cached)', guide_id=cached['id'])
                return {'job': job, 'cached': True, 'guide': cached}

        job_id = 'job_' + uuid.uuid4().hex[:12]
        cancel_ev = threading.Event()
        with self._lock:
            self._cancel_events[job_id] = cancel_ev
        # Strip transient API key before saving request JSON to SQLite!
        safe_req = {k: v for k, v in request.items() if not str(k).startswith('_')}
        job = self.store.create_job(job_id, '', safe_req, status='running', stage='queued', stage_label='Queued')

        def _worker():
            try:
                def _on_stage(stage, label):
                    self.store.update_job(job_id, stage=stage, stage_label=label)

                # Look up any existing guide/revisions to preserve human edits on refresh
                existing_revs = []
                existing_guide_id = request.get('existingGuideId')
                if existing_guide_id:
                    existing_revs = self.store.list_revisions(existing_guide_id)

                result = generate_content_guide(
                    request,
                    llm_provider=llm_provider,
                    jev_provider=jev_provider,
                    tmdb_api_key=tmdb_api_key,
                    subtitle_fetcher=subtitle_fetcher,
                    web_search_fn=web_search_fn,
                    progress_cb=_on_stage,
                    cancel_event=cancel_ev,
                    existing_revisions=existing_revs,
                )
                status = result['status']
                if status in ('ready', 'partial'):
                    ckey = result['cacheKey']
                    prev = self.store.get_guide_by_cache_key(ckey)
                    guide_obj = result['guide']
                    if prev:
                        guide_obj['id'] = prev['id']
                        revs = self.store.list_revisions(prev['id'])
                        if revs:
                            guide_obj = apply_human_revisions_to_guide(guide_obj, revs)
                    saved = self.store.save_guide(ckey, guide_obj, raw_response=result.get('rawResponse'))
                    self.store.update_job(
                        job_id, cache_key=ckey, status=status, stage=status,
                        stage_label=STAGE_LABELS.get(status, 'Ready'), guide_id=saved['id'],
                    )
                elif status == 'ambiguous':
                    self.store.update_job(
                        job_id, status='ambiguous', stage='ambiguous',
                        stage_label=STAGE_LABELS['ambiguous'],
                        error_code='ambiguous_title', error_message=result.get('message'),
                        candidates=result.get('candidates') or [],
                    )
                else:
                    self.store.update_job(
                        job_id, status='failed', stage='failed', stage_label='Failed',
                        error_code=result.get('errorCode') or 'generation_failed',
                        error_message=result.get('message') or 'Generation failed',
                    )
            except ProviderError as err:
                st = 'cancelled' if err.code == 'cancelled' else 'failed'
                self.store.update_job(
                    job_id, status=st, stage=st, stage_label=STAGE_LABELS.get(st, 'Failed'),
                    error_code=err.code, error_message=str(err),
                )
            except Exception as exc:
                self.store.update_job(
                    job_id, status='failed', stage='failed', stage_label='Failed',
                    error_code='internal_error', error_message=sanitize_clinical_text(str(exc), 240),
                )
            finally:
                with self._lock:
                    self._cancel_events.pop(job_id, None)

        self.executor.submit(_worker)
        return {'job': job, 'cached': False}

    def cancel(self, job_id):
        with self._lock:
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()
        return self.store.mark_job_cancelled(job_id)

    def shutdown(self):
        self.executor.shutdown(wait=False)
