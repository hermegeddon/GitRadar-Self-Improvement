#!/usr/bin/env python3
"""The judge: a decision model asks, for each top row, "does this repo already build the idea?"

Ranking by meaning puts repos that sound like the idea first; a decision model can tell a repo that
already is the product from one that only shares its words. It is asked over the "systemone" request
shape (a state, named questions, a probability back for each), which Ollama Cloud's Clef and
CommandCode's Jev both serve. Rows go in small batches - one state listing a few repos, one question per
repo - because the host answers about three requests a second whatever the concurrency: eighty single
questions take twenty-five seconds, sixteen batches of five take about six, and on the sealed exam the
batches of five ranked exactly as well as single questions (batches of ten lost one idea).

Off by default. When on, the idea's text and each judged repo's name, description and topics leave the
machine for the judge's host; the README says so. The token is read from the environment variable the
settings name, sent only to the judge's own address, and never followed through a redirect.
"""

import http.client
import os
from pathlib import Path
import random
import stat
import statistics
import subprocess
import sys
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

QUESTION = ("Does repository #{k} already build the idea described? "
            "(The same product, not just a related tool or a building block.)")
USER_AGENT = "gitradar-idea-check/1"
NEUTRAL = 0.5        # a row the judge could not answer keeps a middle score, neither lifted nor buried
RETRY_AFTER = 1.0    # one retry when the host says "too many requests", if the time allows


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer token to another host; refuse it instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _default_opener():
    return urllib.request.build_opener(_NoRedirect()).open


def _topics(row):
    topics = row.get("topics") or []
    if isinstance(topics, str):
        topics = [part.strip() for part in topics.replace(",", " ").split() if part.strip()]
    return topics


def state_for(idea, rows):
    """The idea, then each repo numbered from 1 with its description and topics."""
    lines = [f"Idea: {idea}", ""]
    for number, row in enumerate(rows, 1):
        topics = _topics(row)
        lines.append(f"#{number} {row['full_name']}: {row.get('description') or '(none)'}"
                     + (f" [topics: {', '.join(topics)}]" if topics else ""))
    return "\n".join(lines)


def _shifted(first, second, threshold):
    # Compare the decimal probabilities at inclusive cutoffs (e.g. 0.70 - 0.45).
    return abs(Decimal(str(first)) - Decimal(str(second))) >= Decimal(str(threshold))


def _negative_anchor(idea, rows):
    # A fixed positive example cannot represent arbitrary ideas.
    if any(word in idea.casefold() for word in ("weather", "forecast", "meteorolog")):
        name, description = "example/chess-opening-db", "Database of classical chess opening lines"
    else:
        name, description = "example/unrelated-weather-cli", "Displays local weather forecasts in the terminal"
    names = {row["full_name"].casefold() for row in rows}
    while name in names:
        name += "-sample"
    return {"full_name": name, "description": description}


class Judge:
    def __init__(self, url, model, token="", timeout=10, workers=8, batch=5, opener=None, sleeper=None,
                 calibrate=False, drift_threshold=0.20):
        self.url = url
        self.model = model
        self.token = token
        self.timeout = float(timeout or 10)
        self.workers = max(1, int(workers or 1))
        self.batch = max(1, int(batch or 1))
        self.opener = opener or _default_opener()
        self.sleeper = sleeper or time.sleep
        self.calibrate = calibrate
        self.drift_threshold = drift_threshold

    def ask(self, idea, rows, timeout):
        """{full_name: probability} for one batch of rows, or raises."""
        body = json.dumps({"model": self.model, "state": state_for(idea, rows),
                           "questions": {f"r{k}": {"type": "noul", "instructions": QUESTION.format(k=k)}
                                         for k in range(1, len(rows) + 1)}})
        request = urllib.request.Request(self.url, data=body.encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": USER_AGENT,
                                                  "Authorization": f"Bearer {self.token}"})
        with self.opener(request, timeout=timeout) as answer:
            payload = json.loads(answer.read().decode("utf-8", "replace"))
        scores = {}
        for k, row in enumerate(rows, 1):
            value = float(payload["answers"][f"r{k}"]["noul"])
            if not 0.0 <= value <= 1.0:
                raise ValueError("the judge answered outside 0 to 1")
            scores[row["full_name"]] = value
        return scores

    def judge(self, idea, rows, seconds, stopwatch=None):
        """({full_name: probability}, outcome) for the rows, inside ``seconds`` of wall time.

        A batch whose turn comes after the time is not sent; its rows count as stopped.
        """
        if not self.token:
            return {}, {"state": "unavailable", "detail": "no token in the environment",
                        "judged": 0, "asked": 0}
        stopwatch = stopwatch or time.monotonic
        opened = stopwatch()
        anchor = _negative_anchor(idea, rows) if self.calibrate and self.batch >= 3 else None
        size = self.batch - 1 if anchor else self.batch
        batches = [rows[start:start + size] for start in range(0, len(rows), size)]
        if anchor:
            rng = random.Random(5)
            for i, batch in enumerate(batches):
                batches[i] = [*batch, anchor]
                rng.shuffle(batches[i])

        def left():
            return seconds - (stopwatch() - opened)

        def one(batch):
            for attempt in (1, 2):
                if left() <= 0.5:
                    return batch, None, "stopped"
                try:
                    return batch, self.ask(idea, batch, min(self.timeout, left())), "ok"
                except urllib.error.HTTPError as error:
                    if error.code == 429 and attempt == 1 and left() > RETRY_AFTER + 1.0:
                        self.sleeper(RETRY_AFTER)
                        continue
                    return batch, None, f"HTTP {error.code}"
                except Exception as error:                 # noqa: BLE001 - counted and named
                    return batch, None, type(error).__name__
            return batch, None, "stopped"

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            answers = list(pool.map(one, batches))
        results, reasons = {}, {}
        drifting = set()
        drift_count = 0
        for batch, scores, state in answers:
            if scores is not None:
                if anchor:
                    probability = scores.pop(anchor["full_name"])
                    if Decimal(str(probability)) - Decimal("0.05") >= Decimal(str(self.drift_threshold)):
                        drifting.update(scores)
                        drift_count += 1
                results.update(scores)
            else:
                reasons[state] = reasons.get(state, 0) + len(batch) - int(anchor is not None)
        asked = len(rows) - reasons.get("stopped", 0)
        if not results:
            state = "failed" if asked else "stopped"
        elif len(results) < len(rows):
            state = "partial"
        else:
            state = "ok"
        detail = f"{len(results)} of {len(rows)} top rows judged"
        if reasons:
            detail += " (" + ", ".join(f"{count} {why}" for why, count in sorted(reasons.items())) + ")"
        if anchor:
            second, third = self._reread(rows, results, drifting, left, one)
            detail += f", 2nd read: {second}, 3rd read: {third}, drifting batches: {drift_count}"
        return results, {"state": state, "detail": detail, "judged": len(results), "asked": asked}

    def _reread(self, rows, results, drifting, left, one):
        """Only successful rereads change the score. First-pass coverage stays authoritative."""
        def collect(keys, seed):
            pending = [row for row in rows if row["full_name"] in keys]
            random.Random(seed).shuffle(pending)
            batches = [pending[i:i + self.batch] for i in range(0, len(pending), self.batch)]
            scores = {}
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                for _, answer, _ in pool.map(one, batches):
                    if answer is not None:
                        scores.update(answer)
            return scores

        boundary = {key for key, p in results.items()
                    if 0.35 <= p <= 0.65 or (key in drifting and 0.65 < p <= 0.85)}
        if not boundary or left() <= max(2.5, self.timeout * 0.5):
            return 0, 0
        second = collect(boundary, 6)
        disputed = {key for key, p in second.items() if _shifted(results[key], p, 0.25)}
        third = {}
        if disputed and left() > max(1.5, self.timeout * 0.4):
            third = collect(disputed, 7)
        for key, p in second.items():
            if key in third:
                results[key] = statistics.median([results[key], p, third[key]])
            else:
                results[key] = (results[key] + p) / 2.0
        return len(second), len(third)


def reorder(rows, scores):
    """Rows by the judge's probability, highest first; unanswered rows sit at the neutral middle.

    Ties keep the order the rows arrived in, so the meaning ranking still decides between equals.
    """
    place = {row["full_name"]: index for index, row in enumerate(rows)}
    return sorted(rows, key=lambda row: (-scores.get(row["full_name"], NEUTRAL), place[row["full_name"]]))

# GitRadar-specific TypeSafe credential is never loaded by the generic judge.
TYPESAFE_URL = 'https://api.typesafe.ai/v1/systemone'
TYPESAFE_MODEL = 'jev-1.16.0'


def typesafe_key():
    path = Path.home()/'.config'/'gitradar'/'typesafe.key'
    folder = path.parent.lstat()
    if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o077:
        raise PermissionError
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as fp:
        info = os.fstat(fp.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
        key = fp.read(513).decode('ascii').strip()
    if not key or len(key) > 512 or not key.isprintable() or ' ' in key:
        raise ValueError
    return key


def typesafe_post(state, count, key):
    if not 1 <= count <= 10 or len(state.encode()) > 16384:
        raise ValueError
    body = json.dumps({'model': TYPESAFE_MODEL, 'state': state,
                       'questions': {f'r{k}': {'type':'noul', 'instructions':QUESTION.format(k=k)}
                                     for k in range(1, count+1)}}).encode()
    # Direct TLS only. No host override, redirects, retries or proxy environment.
    conn = http.client.HTTPSConnection('api.typesafe.ai', timeout=4)
    try:
        conn.request('POST', '/v1/systemone', body, {'Authorization':'Bearer '+key,
                                                      'Content-Type':'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError
        raw = response.read(65537)
    finally:
        conn.close()
    if len(raw) > 65536:
        raise ValueError
    answers = json.loads(raw)['answers']
    return [answers[f'r{k}']['noul'] for k in range(1, count+1)]


class TypeSafe:
    def __init__(self, settings):
        self.valid = all(settings.get('judge.'+k) == v for k,v in {
            'enabled':True, 'url':TYPESAFE_URL, 'token_env':'TYPESAFE_API_KEY',
            'model':TYPESAFE_MODEL, 'top':10, 'workers':1, 'batch':10, 'timeout':5}.items())

    def judge(self, idea, rows, seconds, stopwatch=None):
        def fallback(reason, asked=0):
            return {}, {'state':'unavailable', 'detail':reason+'; kept local order',
                        'asked':asked, 'judged':0}
        if not self.valid or not 1 <= len(rows) <= 10 or seconds <= 0.5:
            return fallback('TypeSafe settings or budget unavailable')
        try:
            state = state_for(idea, rows)
            if len(state.encode()) > 16384:
                return fallback('TypeSafe input too large')
            proc = subprocess.run([sys.executable,'-I',os.path.abspath(__file__),'--typesafe'],
                                  input=json.dumps([state,len(rows)]), text=True, capture_output=True,
                                  env={'HOME':str(Path.home()), 'LANG':'C.UTF-8'},
                                  timeout=min(5,seconds), check=True)
            values = json.loads(proc.stdout)
            if values is None:
                return fallback('TypeSafe key missing or not private')
            if (not isinstance(values,list) or len(values) != len(rows) or
                    any(type(v) not in (int,float) or not 0 <= v <= 1 for v in values)):
                return fallback('Incomplete TypeSafe scores',len(rows))
            return dict(zip((row['full_name'] for row in rows), values)), {
                'state':'ok', 'detail':f'TypeSafe Jev judged {len(rows)} top rows',
                'asked':len(rows), 'judged':len(rows)}
        except (ValueError, OSError, subprocess.SubprocessError, TypeError, KeyError):
            return fallback('TypeSafe unavailable or timed out',len(rows))


if __name__ == '__main__' and sys.argv[1:] == ['--typesafe']:
    try:
        key = typesafe_key()
    except (OSError, ValueError):
        print('null')
    else:
        try:
            state, count = json.load(sys.stdin)
            print(json.dumps(typesafe_post(state, count, key), allow_nan=False))
        except Exception:
            sys.exit(1)  # No remote error text, idea or credentials in logs.
