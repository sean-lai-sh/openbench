#!/usr/bin/env python3
"""Benchmark runner core for the agent-harness comparison.

For each (task, harness, trial) cell this runner:
  1. materializes the task workspace into a disposable temp dir (snapshot
     ``workspace/`` copy, or git ``workspace.toml`` archive export),
  2. dynamically imports the harness adapter and calls its ``run()`` per
     ADAPTER_SPEC.md (or uses the built-in ``null`` negative-control adapter),
  3. runs ``tasks/<task>/checker.sh`` with cwd=<temp dir> and env
     ``TASK_DIR=<absolute task dir>`` (checker exit 0 == task success),
  4. appends one JSON line describing the cell to the results log.

The loop is resumable: a cell whose ``run_id`` already appears in the results
log is skipped unless ``--force`` is given. Adapter exceptions are captured
into the row's ``error`` field rather than crashing the loop.

Python3 stdlib only. macOS-compatible (adapters enforce timeouts via
subprocess, never the ``timeout`` command).
"""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager

from .bump_clis import (DOCKERFILE as CLI_PINS_DOCKERFILE, PIN_BY_KEY,
                        image_pin_mismatches, parse_image_pin_labels,
                        pinned_versions, reported_version, resolve_pin_key)
from .failure_class import STALLED, classify_failure, classify_failure_reason
from .config import load_config
from .paths import (PACKAGE_DIR, SOURCE_ROOT, TasksDirError,
                    default_adapters_dir, default_results_path,
                    default_tasks_dir, docker_workdir_parent,
                    ensure_package_path_on_sys_path, resolve_tasks_dir)
from .scrub import build_context as build_scrub_context, scrub_text
from .workspace import (
    WorkspaceError,
    has_git_workspace,
    has_snapshot_workspace,
    materialize_workspace,
)

HERE = PACKAGE_DIR
REPO = SOURCE_ROOT  # checkout root for editable/source installs

DEFAULT_RESULTS_PATH = default_results_path()
DEFAULT_ADAPTERS_DIR = default_adapters_dir()
DEFAULT_TASKS_DIR = default_tasks_dir() or os.path.join(os.getcwd(), "tasks")
DEFAULT_MODEL = "gpt-5.5-medium"
DEFAULT_MAX_CONSECUTIVE_INFRA = 3
NEAR_ZERO_TOKEN_LIMIT = 100
INFRA_FAILURE_CLASSES = frozenset({"infra", "rate_limited"})
PREFLIGHT_TASK = "make-it-run"
PREFLIGHT_REQUIRED_FILES = ("instruction.md", "checker.sh")
PROXY_HARNESSES = {"codex", "pi", "claude", "opencode", "cursor", "devin", "grokbuild"}
PROXY_CODEX_SUBSCRIPTION_MODELS = {
    "gpt-5.5-medium", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
}
PROXY_CHAT_MODELS = {"glm-5.2", "glm-4.7-flash", "deepseek-v4-flash", "kimi-k2.7-code", "kimi-k3"}
PROXY_OPENROUTER_MODELS = {"laguna-s-2.1", "inkling"}
PROXY_CLAUDE_MODELS = PROXY_CHAT_MODELS | {"claude-opus-4-8", "gpt-5.6-sol"}
CHECKER_CAPTURE_LIMIT = 8000
CHECKER_CAPTURE_TRUNCATED_PREFIX = "[truncated to last 8000 chars]\n"
WORKSPACE_EVIDENCE_MAX_BYTES = 2 * 1024 * 1024
WORKSPACE_EVIDENCE_MAX_TOTAL_BYTES = 8 * 1024 * 1024
WORKSPACE_EVIDENCE_MAX_FILES = 2000
WORKSPACE_EVIDENCE_META_KEY = "\0manifest"
CONTAINER_CLI_VERSIONS_PATH = "/etc/openbench-cli-versions.json"
_CONTAINER_CLI_VERSION_CACHE = {}

# Ordered field list for each results row. New provenance fields are appended
# so older logs that predate them stay readable (report derives a score from
# ``success`` when the field is absent).
ROW_FIELDS = (
    "run_id", "ts_iso", "harness", "model", "task", "trial",
    "success", "completed", "error", "wall_time_s", "t_env_setup_s", "t_agent_s", "t_checker_s", "tokens",
    "tokens_input_uncached", "tokens_cache_read", "tokens_cache_write",
    "tokens_output", "tokens_reasoning", "usage_raw", "token_basis",
    "tokens_proxy_input_uncached", "tokens_proxy_cache_read", "tokens_proxy_cache_write",
    "tokens_proxy_output", "tokens_proxy_reasoning", "tokens_proxy_calls",
    "sampling_observed", "token_basis_proxy", "proxy_capture_truncated",
    "usage_evidence_grade", "usage_ranking_eligible",
    "usage_ranking_exclusion_reason",
    "tokens_fresh", "turns", "cmd", "checker_exit", "exec_mode", "score", "harness_version",
    "harness_version_source", "failure_class", "failure_reason", "agent_mode", "workspace_changed", "checker_stdout", "checker_stderr", "checker_workspace_files",
    "final_workspace_tar", "final_workspace_tar_sha256", "final_workspace_tar_bytes",
    "final_workspace_status", "final_workspace_bytes", "final_workspace_skip_reason",
    "image_digest", "candidate_provenance", "version_drift", "timeout_s",
    "workspace_source",
    "last_activity_age_s",
    "host",
    "replies_ok",
    "replies_throttled",
    "paced_wait_s",
    "model_context_window",
    "model_max_tokens",
    "turn_mode",
    "turn1_exit",
    "provider_pin_sha256",
    "provider_versions",
    "machine",
    "runner_commit",
    "pin_source",
    "pin_source_class",
    "provider_loaded_version",
    "loaded_anthropic",
    "load_proof_basis",
    "load_proof",
    "installed_anthropic",
    "failure_subclass",
    "provider_loaded_source",
    "provider_loaded_mismatch",
    "probe_method",
    "checker_timeout_s",
    "checker_wall_time_s",
    "env_failure",
    "env_cause",
    "free_disk_gb",
    "lock_wait_s",
    "checker_lock",
    "rerun_of",
    "rescored_from",
    "suspect_startup_exit",
    "quarantine",
    "agent_image",
    "agent_image_digest",
    # True only when the checker did not return a pass/fail grade (timeout,
    # missing toolchain, docker launch failure). Exit 0 and 1 stay false.
    # Older logs omit the field; readers treat a missing value as false.
    "checker_defect",
    # Secondary grade for polyglot-rust-c only: the same in-image checker
    # with the only-main.rs directory check skipped. 1 or 0. Null for every
    # other task, and when the checker did not grade. Older logs omit it;
    # a missing value is null, not a fail. It does not change ``score``.
    "functional_pass",
)


# Bounded local process-group termination policy.
LOCAL_TERMINATION_ATTEMPTS = 4
LOCAL_TERMINATION_WAIT_S = 0.25


class VersionDriftError(RuntimeError):
    """Raised when a local execution lane does not match Dockerfile CLI pins."""


def _pin_key_for_harness(harness, candidate=None):
    base = harness
    if candidate is not None:
        # Manifest proxy_adapter is accounting metadata; only config variants
        # actually execute their base_adapter CLI.
        base = getattr(candidate, "base_adapter", None)
    if base and base.startswith("codex_"):
        base = "codex"
    try:
        return resolve_pin_key(base)
    except (TypeError, ValueError):
        return None


def host_version_drift(harnesses, candidates=None, dockerfile=CLI_PINS_DOCKERFILE,
                       subprocess_runner=subprocess.run):
    """Return host-vs-pin mismatches for harnesses with Dockerfile CLI pins."""
    candidates = candidates or {}
    pins = pinned_versions(dockerfile)
    drift = []
    checked = set()
    for harness in harnesses:
        key = _pin_key_for_harness(harness, candidates.get(harness))
        if key is None or key in checked:
            continue
        checked.add(key)
        pin = PIN_BY_KEY[key]
        expected = pins.get(key)
        if expected is None:
            raise VersionDriftError(f"Dockerfile has no {pin.arg} pin for {harness}")
        try:
            proc = subprocess_runner(
                [pin.cli, "--version"], capture_output=True, text=True,
                timeout=15, stdin=subprocess.DEVNULL,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            actual = None
            raw = exc.__class__.__name__
        else:
            raw = ((proc.stdout or "") + (proc.stderr or "")).strip()
            actual = reported_version(raw) if proc.returncode == 0 else None
        if actual != expected:
            drift.append({
                "harness": harness, "key": key, "package": pin.package,
                "cli": pin.cli, "expected": expected,
                "actual": actual or "unavailable", "raw": raw,
            })
    return drift


def image_version_drift(image, harnesses, candidates=None,
                        dockerfile=CLI_PINS_DOCKERFILE,
                        subprocess_runner=subprocess.run):
    """Return ``(mismatches, available)`` from one cheap Docker inspect."""
    try:
        proc = subprocess_runner(
            ["docker", "inspect", "--format", "{{json .Config.Labels}}", image],
            capture_output=True, text=True, timeout=20,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return [], False
    if proc.returncode != 0:
        return [], False

    labels = parse_image_pin_labels(proc.stdout)
    pins = pinned_versions(dockerfile)
    keys = []
    for harness in harnesses:
        key = _pin_key_for_harness(harness, (candidates or {}).get(harness))
        if key is None or key in keys:
            continue
        if key not in pins:
            raise VersionDriftError(f"Dockerfile has no {PIN_BY_KEY[key].arg} pin for {harness}")
        keys.append(key)
    return image_pin_mismatches(pins, labels, keys), True


def version_drift_refusal(host_drift, image_drift=None,
                          image="openbench-harness:latest"):
    image_drift = image_drift or []
    lines = ["Refusing to start: CLI versions do not match Dockerfile pins."]
    for item in host_drift:
        lines.append(
            f"  {item['harness']}: host={item['actual']} pin={item['expected']} "
            f"({item['cli']} --version)"
        )
    for item in image_drift:
        lines.append(
            f"  {item['harness']}: image={item['actual']} pin={item['expected']}"
        )
    if host_drift:
        lines.append("Fix host CLIs: python3 -m obench.bump_clis --sync-host")
    if image_drift:
        lines.append(f"Fix the image: docker build -t {image} obench/docker")
    lines.extend([
        "Or update pins and build: python3 -m obench.bump_clis --apply",
        "To waive once (all rows will record version_drift=true): --allow-version-drift",
    ])
    return "\n".join(lines)


def make_run_id(
    harness,
    task,
    model,
    trial,
    candidate_digest=None,
    *,
    full_candidate_digest=False,
):
    """Deterministic identity for a cell, including declarative candidate content."""
    digest = (
        candidate_digest
        if full_candidate_digest
        else candidate_digest[:12]
        if candidate_digest
        else None
    )
    group = f"{harness}@{digest}" if digest else harness
    return f"{group}:{task}:{model}:trial{trial}"


def truncate_checker_output(text, limit=CHECKER_CAPTURE_LIMIT):
    """Return ``text`` bounded to its last ``limit`` chars with a marker."""
    text = text or ""
    if len(text) <= limit:
        return text
    return CHECKER_CAPTURE_TRUNCATED_PREFIX + text[-limit:]


def _environment_values(environ=None):
    environ = environ or os.environ
    return sorted({value for value in environ.values() if value and len(value) >= 4},
                  key=len, reverse=True)


def redact_environment_values(text, environ=None):
    """Redact exact inherited environment values from checker output."""
    text = text or ""
    for value in _environment_values(environ):
        text = text.replace(value, "<REDACTED_ENV>")
    return text


class EnvValueRedactor:
    """Streaming exact-value redactor for inherited environment values."""

    def __init__(self, environ=None):
        self.values = _environment_values(environ)
        self.keep = max((len(v) for v in self.values), default=1) - 1
        self.pending = ""

    def feed(self, chunk):
        text = self.pending + (chunk or "")
        redacted = self._redact(text)
        if len(redacted) <= self.keep:
            self.pending = redacted
            return ""
        if self.keep:
            emit, self.pending = redacted[:-self.keep], redacted[-self.keep:]
        else:
            emit, self.pending = redacted, ""
        return emit

    def close(self):
        text = self._redact(self.pending)
        self.pending = ""
        return text

    def _redact(self, text):
        for value in self.values:
            text = text.replace(value, "<REDACTED_ENV>")
        return text


def redact_truncation_boundary(text):
    """Redact the first partial token retained after tail truncation.

    If truncation cuts through a secret, the retained suffix starts immediately
    after the marker and may not match the original env value or generic secret
    regexes. Over-redact that leading token fragment before persistence.
    """
    if not text.startswith(CHECKER_CAPTURE_TRUNCATED_PREFIX):
        return text
    body = text[len(CHECKER_CAPTURE_TRUNCATED_PREFIX):]
    # If truncation retained the suffix of a secret token, exact/pattern scrubbers
    # may not recognize it. Redact a plausible leading secret fragment while
    # leaving punctuation-only tails (common in tests/log separators) intact.
    body = re.sub(
        r"^(\s*)(?=\S{8,})(?=\S*[A-Za-z0-9])\S+",
        r"\1<REDACTED_BOUNDARY>", body, count=1,
    )
    return CHECKER_CAPTURE_TRUNCATED_PREFIX + body


def scrub_workspace_evidence_paths(evidence):
    """Redact sensitive relative paths in workspace evidence keys."""
    if not isinstance(evidence, dict):
        return evidence
    try:
        context = build_scrub_context()
        scrubbed = {}
        for path, item in evidence.items():
            if path == WORKSPACE_EVIDENCE_META_KEY:
                key_base = path
            else:
                key_base = scrub_text(redact_environment_values(str(path)), context)
                key_base = key_base or "<REDACTED_PATH>"
            key = key_base
            n = 2
            while key in scrubbed:
                key = f"{key_base}#{n}"
                n += 1
            scrubbed[key] = item
        return scrubbed
    except Exception:  # noqa: BLE001 - never fail a row while redacting paths
        return {WORKSPACE_EVIDENCE_META_KEY: {"skipped": "path_redaction_failed"}}


def scrub_checker_output(text):
    """Redact high-risk local/secret tokens before persisting checker output."""
    try:
        redacted = redact_environment_values(text or "")
        redacted = scrub_text(redacted, build_scrub_context())
        return redact_truncation_boundary(redacted)
    except Exception:  # noqa: BLE001 - never persist unsanitized checker output
        return "<CHECKER_OUTPUT_REDACTION_FAILED>"


class TailCapture:
    """Bounded text capture that keeps only the final ``limit`` chars."""

    def __init__(self, limit=CHECKER_CAPTURE_LIMIT):
        self.limit = limit
        self.total_chars = 0
        self.tail = ""

    def append(self, chunk):
        if not chunk:
            return
        self.total_chars += len(chunk)
        self.tail = (self.tail + chunk)[-self.limit:]

    def text(self):
        if self.total_chars <= self.limit:
            return self.tail
        return CHECKER_CAPTURE_TRUNCATED_PREFIX + self.tail


class StreamingScoreParser:
    """Incrementally parse SCORE lines without retaining full stdout."""

    def __init__(self, max_line_chars=CHECKER_CAPTURE_LIMIT):
        self.score = None
        self.max_line_chars = max_line_chars
        self._buf = ""

    def feed(self, chunk):
        self._buf += chunk
        lines = self._buf.split("\n")
        self._buf = lines.pop()
        if len(self._buf) > self.max_line_chars:
            self._buf = self._buf[-self.max_line_chars:]
        for line in lines:
            self._consume_line(line)

    def close(self):
        if self._buf:
            self._consume_line(self._buf)
            self._buf = ""
        return self.score

    def _consume_line(self, line):
        line = line.strip()
        if not line.startswith("SCORE:"):
            return
        try:
            val = float(line[len("SCORE:"):].strip())
        except ValueError:
            return
        self.score = max(0.0, min(1.0, val))


def _read_stream(pipe, capture, score_parser=None, redactor=None):
    try:
        with pipe:
            read1 = getattr(getattr(pipe, "buffer", None), "read1", None)
            while True:
                if read1 is not None:
                    data = read1(4096)
                    chunk = data.decode("utf-8", errors="replace") if data else ""
                else:
                    chunk = pipe.read(4096)
                if not chunk:
                    break
                safe_chunk = redactor.feed(chunk) if redactor is not None else chunk
                capture.append(safe_chunk)
                if score_parser is not None:
                    score_parser.feed(chunk)
    except Exception:  # noqa: BLE001 - stream capture must not crash a cell
        pass
    finally:
        if redactor is not None:
            capture.append(redactor.close())


def parse_score(stdout):
    """Return the partial-credit score from a checker's stdout, or None.

    A checker MAY print ``SCORE: <float>`` lines; the **last parseable** one
    wins. Values are clamped to [0.0, 1.0]. A malformed value (not a float) is
    ignored as if absent, so a trailing garbage line can't erase an earlier
    valid score. Returns None when no parseable SCORE line is present.
    """
    score = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("SCORE:"):
            continue
        try:
            val = float(line[len("SCORE:"):].strip())
        except ValueError:
            continue  # malformed -> treat this line as absent
        score = max(0.0, min(1.0, val))
    return score


def _extract_version(module):
    """Call a module's optional ``version() -> str | None`` defensively.

    Returns the string it yields, or None if the function is missing, returns a
    non-string, or raises. Never propagates an adapter's error.
    """
    fn = getattr(module, "version", None)
    if not callable(fn):
        return None
    try:
        v = fn()
    except Exception:  # noqa: BLE001 - a broken version() must not fail the run
        return None
    return v if isinstance(v, str) else None


def probe_version(harness, adapters_dir, candidate=None):
    """Best-effort host harness version string for local-mode row stamping.

    The built-in ``null`` control reports ``"builtin"``. Real harnesses import
    their adapter and call its optional ``version()``; any failure yields None.
    Callers should cache this (one probe per harness per invocation).
    """
    if harness == "null":
        return "builtin"
    if candidate is not None:
        try:
            return candidate.version()
        except Exception:  # noqa: BLE001
            return None
    try:
        module = load_adapter(adapters_dir, harness)
    except Exception:  # noqa: BLE001
        return None
    return _extract_version(module)


def parse_container_cli_versions(text):
    """Parse ``/etc/openbench-cli-versions.json`` into ``{harness: version}``.

    The Docker image writes a simple JSON object with harness adapter names as
    keys (for example ``grokbuild`` for the ``grok`` CLI). Only string values are
    accepted; malformed JSON, arrays, or non-string values yield an empty dict
    so a broken/old image is visible as ``harness_version=null`` rather than
    crashing an in-flight benchmark cell.
    """
    try:
        data = json.loads(text or "")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, str)}


def read_container_cli_versions(image, image_digest=None):
    """Return CLI versions stamped inside a Docker image, cached per digest.

    Reads ``CONTAINER_CLI_VERSIONS_PATH`` with ``docker run --rm <image> cat``.
    The cache key is the immutable image digest/ID when available, falling back
    to the image ref only when Docker cannot provide one (for example in unit
    tests or a broken daemon path).
    """
    if not image and not image_digest:
        return {}
    cache_key = image_digest or docker_image_digest(image) or image
    if cache_key in _CONTAINER_CLI_VERSION_CACHE:
        return dict(_CONTAINER_CLI_VERSION_CACHE[cache_key])
    image_ref = image_digest or image
    try:
        proc = subprocess.run(
            ["docker", "run", "--rm", image_ref, "cat", CONTAINER_CLI_VERSIONS_PATH],
            capture_output=True, text=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        versions = {}
    else:
        versions = parse_container_cli_versions(proc.stdout) if proc.returncode == 0 else {}
    _CONTAINER_CLI_VERSION_CACHE[cache_key] = dict(versions)
    return versions


def harness_version_for_source(harness, exec_used, host_version, docker_image=None,
                               image_digest=None,
                               container_versions_reader=read_container_cli_versions):
    """Return ``(version, source)`` for a row after the actual exec lane is known."""
    if exec_used == "docker":
        if harness == "null":
            return "builtin", "container"
        versions = container_versions_reader(docker_image, image_digest)
        # Ablation variants (codex_v1, codex_v2, ...) run the stock codex CLI
        # with a different CODEX_HOME; the binary version is codex's.
        base = harness.split("_", 1)[0] if harness.startswith("codex_") else harness
        return versions.get(harness) or versions.get(base), "container"
    return host_version, "host"


def null_run(instruction, workdir, model, timeout_s):
    """Built-in negative-control adapter: does nothing, claims to complete.

    Because it never edits ``workdir``, the task checker must fail, so every
    cell run with ``--harness null`` should record ``success=false``.
    """
    return {
        "completed": True,
        "error": None,
        "output_tail": "",
        "tokens": None,
        "turns": None,
        "cmd": "null",
    }


def load_adapter(adapters_dir, name):
    """Dynamically import ``<adapters_dir>/<name>.py`` and return the module.

    The module must expose ``run(instruction, workdir, model, timeout_s)`` per
    ADAPTER_SPEC.md. Raises ``FileNotFoundError`` if the adapter file is absent.
    """
    ensure_package_path_on_sys_path()
    path = os.path.join(adapters_dir, f"{name}.py")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"adapter not found: {path}")
    spec = importlib.util.spec_from_file_location(f"bench_adapter_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "run"):
        raise AttributeError(f"adapter '{name}' has no run() function")
    return module


def _raise_with_exec_used(exc, exec_used, env_setup_s=None, agent_wall_time_s=None):
    setattr(exc, "bench_exec_used", exec_used)
    if isinstance(env_setup_s, (int, float)) and env_setup_s >= 0:
        setattr(exc, "bench_env_setup_s", env_setup_s)
    if isinstance(agent_wall_time_s, (int, float)) and agent_wall_time_s >= 0:
        setattr(exc, "bench_agent_wall_time_s", agent_wall_time_s)
    raise exc


def _with_phase_timings(result, env_setup_s=None, agent_wall_time_s=None):
    """Attach runner phase timing hints to an adapter result when known."""
    if not isinstance(result, dict):
        return result
    if (not isinstance(env_setup_s, (int, float))
            and not isinstance(agent_wall_time_s, (int, float))):
        return result
    result = dict(result)
    if isinstance(env_setup_s, (int, float)) and env_setup_s >= 0:
        result["host_env_setup_s"] = env_setup_s
    if isinstance(agent_wall_time_s, (int, float)) and agent_wall_time_s >= 0:
        result["host_agent_wall_time_s"] = agent_wall_time_s
    return result


@contextmanager
def _temporary_environ(updates):
    """Temporarily overlay environment variables for one adapter call."""
    if not updates:
        yield
        return
    old = {key: os.environ.get(key) for key in updates}
    try:
        for key, value in updates.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _proxy_env(proxy_ctx, cell_token, for_docker=False):
    if not proxy_ctx:
        return None
    base = proxy_ctx["docker_base_url"] if for_docker else proxy_ctx["local_base_url"]
    return {
        "OPENBENCH_PROXY": "1",
        "OPENBENCH_PROXY_BASE_URL": base,
        "OPENBENCH_PROXY_CELL_TOKEN": cell_token,
    }


def _proxy_docker_args(proxy_ctx):
    if not proxy_ctx:
        return None
    return ["--add-host", "host.docker.internal:host-gateway"]


def proxy_supported_for_cell(harness, model):
    """True when --proxy has proven adapter wiring for this harness/model."""
    if harness == "codex":
        # Open models reach the LiteLLM bridge through the proxy's ``bridge``
        # route (adapters/codex.py _bridge_base_url), so they meter too.
        return (model in PROXY_CODEX_SUBSCRIPTION_MODELS
                or model in PROXY_CHAT_MODELS)
    if harness == "pi":
        # Open models route via the provider extension's proxied baseUrl
        # (adapters/pi.py _pi_provider_ext), same mechanism as opencode.
        return (model in PROXY_CODEX_SUBSCRIPTION_MODELS
                or model in PROXY_CHAT_MODELS
                or model in PROXY_OPENROUTER_MODELS)
    if harness == "claude":
        return model in PROXY_CLAUDE_MODELS
    if harness == "opencode":
        return model in PROXY_CHAT_MODELS or model in PROXY_OPENROUTER_MODELS
    if harness == "grokbuild":
        return model in {"glm-5.2", "deepseek-v4-flash", "kimi-k2.7-code", "kimi-k3", "laguna-s-2.1", "inkling", "gpt-5.6-sol"}
    # Cursor's model stream requires its private HTTP/2 agent protocol, which
    # the stdlib HTTP/1.1 proxy cannot meter; Devin performs inference behind
    # Cognition's cloud boundary. See both adapter docstrings.
    return False


def _proxy_sampling_for_cell(harness, model):
    """Non-secret sampling metadata requested by the adapter, for ledger context."""
    subscription_models = {
        "gpt-5.5-medium": "gpt-5.5",
        "gpt-5.6-sol": "gpt-5.6-sol",
        "gpt-5.6-terra": "gpt-5.6-terra",
        "gpt-5.6-luna": "gpt-5.6-luna",
    }
    if harness == "codex" and model in subscription_models:
        return {"model": subscription_models[model], "reasoning_effort": "medium"}
    if harness == "pi" and model in subscription_models:
        return {"provider": "openai-codex", "model": subscription_models[model], "thinking": "medium"}
    if harness == "opencode" and model in PROXY_CHAT_MODELS | PROXY_OPENROUTER_MODELS:
        return {"model": model, "variant": "medium"}
    if harness == "claude" and model in PROXY_CLAUDE_MODELS:
        return {"model": model, "effort": "medium"}
    if harness == "grokbuild" and proxy_supported_for_cell(harness, model):
        return {"model": model, "reasoning_effort": "medium"}
    return {}


def _write_proxy_cell_metadata(proxy_ctx, cell_token, harness, model):
    if not proxy_ctx or not cell_token:
        return
    ledger_dir = proxy_ctx.get("ledger_dir")
    if not ledger_dir:
        return
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", cell_token)
    meta = {
        "source": "runner_configured",
        "harness": harness,
        "model": model,
        "sampling": _proxy_sampling_for_cell(harness, model),
    }
    try:
        os.makedirs(str(ledger_dir), exist_ok=True)
        with open(os.path.join(str(ledger_dir), safe + ".meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, sort_keys=True)
    except OSError:
        pass


def task_docker_spec(task_dir):
    """Return an optional pinned image/workdir declared by task.toml."""
    path = os.path.join(task_dir, "task.toml")
    if not os.path.isfile(path):
        return None, "/work"
    try:
        import tomllib
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return None, "/work"
    return data.get("docker_image"), data.get("docker_workdir", "/work")


# Same /app boundary the generated Harbor checker.sh uses when it rewrites
# tests onto the graded workspace.
_HARBOR_APP_RE = re.compile(
    r"(?<![A-Za-z0-9_])/app(?=/|[\"'`]|$|\s|[.,;:)])"
)


def align_docker_workspace(task_workdir, instruction):
    """Return ``(container_workdir, instruction, rewritten)`` for a docker cell.

    Harbor tasks tell the agent to write under ``/app``. A docker cell that
    bind-mounts the graded workspace at ``/work`` discards those writes. When
    the task left the workdir at the default ``/work``, mount at ``/app`` and
    leave the instruction unchanged. A task that chose some other mount gets
    the local-mode ``/app`` substitution aimed at that container path.
    """
    workdir = task_workdir or "/work"
    text = instruction or ""
    if not _HARBOR_APP_RE.search(text):
        return workdir, text, False
    if workdir == "/app":
        return workdir, text, False
    if workdir == "/work":
        return "/app", text, False
    rewritten = _HARBOR_APP_RE.sub(workdir, text)
    return workdir, rewritten, rewritten != text


def checker_run_was_defect(checker_exit):
    """True when the checker did not grade the workspace.

    Exit 0 (pass) and exit 1 (fail) are verdicts. A timeout, a docker launch
    failure, or any other status means the checker itself did not score.
    """
    return checker_exit not in (0, 1)


def _checker_invokes_docker(task_dir):
    """True when checker.sh already starts a container itself.

    Those checkers run on the host: they need the host docker client and host
    paths. Wrapping them again would nest docker.
    """
    path = os.path.join(task_dir, "checker.sh")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    return "docker run" in text or "docker create" in text


def _safe_container_workdir(path):
    """Accept an absolute container path with no mount-injection characters."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    if path != os.path.normpath(path) or ".." in path.split("/"):
        return None
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", path):
        return None
    return path


def hydrate_image_workdir(image, container_workdir, workdir):
    """Copy a task image's native workdir into the disposable host workspace."""
    try:
        proc = subprocess.run(
            ["docker", "create", image], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out creating task image {image!r}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"cannot create task image {image!r}: {proc.stderr.strip()}")
    container = proc.stdout.strip()
    try:
        try:
            copied = subprocess.run(
                ["docker", "cp", f"{container}:{container_workdir}/.", workdir],
                capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"timed out hydrating {container_workdir}") from exc
        if copied.returncode != 0:
            raise RuntimeError(f"cannot hydrate {container_workdir}: {copied.stderr.strip()}")
    finally:
        try:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=30)
        except subprocess.TimeoutExpired:
            pass


def _local_adapter_worker_main(spec_path, result_path):
    """Execute one local adapter in an owned worker process."""
    try:
        with open(spec_path, encoding="utf-8") as fh:
            spec = json.load(fh)
        candidate = None
        candidate_path = spec.get("candidate_path")
        if candidate_path:
            from .candidates import load_candidate
            candidate = load_candidate(candidate_path, spec["adapters_dir"])
            if candidate.identity_digest != spec.get("candidate_digest"):
                raise RuntimeError(
                    "candidate identity changed after runner preflight"
                )
        harness = spec["harness"]
        if harness == "null":
            result = null_run(
                spec["instruction"],
                spec["workdir"],
                spec["model"],
                spec["timeout_s"],
            )
        else:
            adapter = candidate or load_adapter(spec["adapters_dir"], harness)
            result = adapter.run(
                spec["instruction"],
                spec["workdir"],
                spec["model"],
                spec["timeout_s"],
            )
        payload = {"ok": True, "result": result}
    except BaseException as exc:  # child must always leave parent-readable evidence
        payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=8),
        }
    pending_path = result_path + ".pending"
    fd = os.open(pending_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(pending_path, result_path)
    # Keep the session leader alive until the supervisor has consumed the
    # durable payload and terminates the complete process group.
    while True:
        signal.pause()


def _owned_process_group_exists(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_owned_process_group(
        proc, attempts=LOCAL_TERMINATION_ATTEMPTS,
        wait_s=LOCAL_TERMINATION_WAIT_S):
    """Boundedly terminate and verify one process group created by this runner."""
    pgid = proc.pid
    for attempt in range(attempts):
        if not _owned_process_group_exists(pgid):
            try:
                proc.wait(timeout=0)
            except (subprocess.TimeoutExpired, ChildProcessError):
                pass
            return True
        sig = signal.SIGTERM if attempt == 0 else signal.SIGKILL
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        try:
            proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            pass
        if not _owned_process_group_exists(pgid):
            return True
    return not _owned_process_group_exists(pgid)


def _run_local_adapter_supervised(
        harness, instruction, workdir, model, timeout_s, adapters_dir,
        candidate, proxy_env, execution_context):
    """Run a local adapter in a dedicated process group owned by this cell."""
    with tempfile.TemporaryDirectory(prefix="obench_local_adapter_") as tmp:
        spec_path = os.path.join(tmp, "spec.json")
        result_path = os.path.join(tmp, "result.json")
        spec = {
            "harness": harness,
            "instruction": instruction,
            "workdir": workdir,
            "model": model,
            "timeout_s": timeout_s,
            "adapters_dir": adapters_dir,
            "candidate_path": (
                candidate.path if candidate is not None else None
            ),
            "candidate_digest": (
                candidate.identity_digest if candidate is not None else None
            ),
        }
        fd = os.open(spec_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(spec, fh)
            fh.flush()
            os.fsync(fh.fileno())
        env = dict(os.environ)
        env.update(proxy_env)
        execution_context["activate"]()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "obench.run",
                "--local-adapter-worker",
                spec_path,
                result_path,
            ],
            env=env,
            start_new_session=True,
        )
        execution_context["local_process"] = proc
        try:
            while not os.path.isfile(result_path):
                returncode = proc.poll()
                if returncode is not None:
                    raise RuntimeError(
                        f"local adapter worker exited {returncode} without a result"
                    )
                time.sleep(0.01)
            with open(result_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            if not payload.get("ok"):
                raise RuntimeError(
                    "local adapter worker failed: "
                    + str(payload.get("error") or payload.get("traceback"))
                )
            return payload["result"]
        finally:
            terminated = _terminate_owned_process_group(proc)
            if execution_context.get("local_process") is proc:
                execution_context.pop("local_process", None)
            if not terminated:
                raise RuntimeError(
                    "local adapter worker process group survived bounded cleanup"
                )


def invoke_adapter(exec_mode, harness, instruction, workdir, model, timeout_s,
                   adapters_dir, docker_image, docker_fallback,
                   proxy_ctx=None, cell_token=None, candidate=None,
                   container_workdir="/work", execution_context=None):
    """Run the harness for one cell, honoring the execution mode.

    Returns ``(result_dict, exec_used)`` where ``exec_used`` is ``"local"`` or
    ``"docker"``. In ``docker`` mode each cell runs in a fresh container (the
    same adapter, unchanged, via ``entry.py``); if the daemon or image is
    unavailable and ``docker_fallback`` is set, execution falls back to local
    and ``exec_used`` reflects that. The built-in ``null`` control runs the same
    way in either mode (its container path proves the plumbing without auth).
    """
    fallback_env_setup_s = None
    if exec_mode == "docker":
        from . import docker_exec  # lazy: local mode never needs docker
        docker_start = time.monotonic()
        try:
            result = docker_exec.run_in_container(
                harness, instruction, workdir, model, timeout_s,
                adapters_dir, docker_image,
                extra_docker_args=_proxy_docker_args(proxy_ctx),
                extra_env=_proxy_env(proxy_ctx, cell_token, for_docker=True),
                candidate_spec_bytes=(candidate.spec_bytes if candidate is not None else None),
                candidate_auth_files=candidate.auth_files if candidate is not None else None,
                candidate_pass_env=candidate.pass_env if (candidate is not None and candidate.kind == "manifest") else None,
                candidate_config_dir=(candidate.config_dir if candidate is not None
                                      and candidate.kind == "config-variant" else None),
                candidate_config_contents=(candidate.config_contents if candidate is not None
                                           and candidate.kind == "config-variant" else None),
                candidate_inherit_env=(candidate.inherit_env if candidate is not None
                                       and candidate.kind == "manifest" else False),
                # A manifest's proxy_adapter is accounting metadata only; it
                # must never grant that stock adapter's credentials.
                base_harness=candidate.base_adapter if candidate is not None else None,
                candidate_persist_auth=bool(
                    candidate is not None and getattr(candidate, "persist_auth", False)),
                container_workdir=container_workdir,
                container_observer=(
                    execution_context["container_observer"]
                    if execution_context is not None else None
                ),
            )
            return result, "docker"
        except docker_exec.DockerUnavailable as exc:
            fallback_env_setup_s = round(time.monotonic() - docker_start, 3)
            if not docker_fallback:
                _raise_with_exec_used(
                    exc, "docker", env_setup_s=fallback_env_setup_s,
                    agent_wall_time_s=0.0)
            print(f"WARN docker unavailable ({exc}); falling back to local")
        except Exception as exc:  # noqa: BLE001 - caller records row failure
            _raise_with_exec_used(
                exc,
                "docker",
                env_setup_s=getattr(exc, "bench_env_setup_s", None),
                agent_wall_time_s=getattr(
                    exc, "bench_agent_wall_time_s",
                    round(time.monotonic() - docker_start, 3),
                ),
            )

    local_start = time.monotonic()
    try:
        proxy_env = _proxy_env(proxy_ctx, cell_token, for_docker=False)
        if execution_context is not None:
            result = _run_local_adapter_supervised(
                harness,
                instruction,
                workdir,
                model,
                timeout_s,
                adapters_dir,
                candidate,
                proxy_env,
                execution_context,
            )
        else:
            with _temporary_environ(proxy_env):
                if harness == "null":
                    result = null_run(instruction, workdir, model, timeout_s)
                else:
                    adapter = candidate or load_adapter(adapters_dir, harness)
                    result = adapter.run(instruction, workdir, model, timeout_s)
        if fallback_env_setup_s is not None:
            result = _with_phase_timings(
                result,
                env_setup_s=fallback_env_setup_s,
                agent_wall_time_s=round(time.monotonic() - local_start, 3),
            )
        return result, "local"
    except Exception as exc:  # noqa: BLE001 - caller records row failure
        _raise_with_exec_used(
            exc,
            "local",
            env_setup_s=fallback_env_setup_s,
            agent_wall_time_s=round(time.monotonic() - local_start, 3),
        )


def read_instruction(task_dir):
    """Return the contents of ``<task_dir>/instruction.md``."""
    with open(os.path.join(task_dir, "instruction.md"), encoding="utf-8") as fh:
        return fh.read()


def capture_workspace_files(workdir, max_bytes=WORKSPACE_EVIDENCE_MAX_BYTES,
                            max_total_bytes=WORKSPACE_EVIDENCE_MAX_TOTAL_BYTES,
                            max_files=WORKSPACE_EVIDENCE_MAX_FILES):
    """Return bounded recursive evidence for files visible to the checker.

    Paths are workspace-relative POSIX strings. Regular files up to
    ``max_bytes`` get sha256, byte size, and mtime; larger or unsafe entries are
    listed as skipped without hashing. Traversal uses directory/file descriptors
    with no-follow opens so symlink races cannot escape the workspace.
    """
    evidence = {}
    hashed_bytes = 0
    entries_seen = 0

    def add_meta(reason):
        evidence[WORKSPACE_EVIDENCE_META_KEY] = {"skipped": reason}

    def add(rel, item):
        if len(evidence) >= max_files:
            add_meta(f"file_count_limit>{max_files}")
            return False
        evidence[rel] = item
        return True

    def rel_join(parent, name):
        return f"{parent}/{name}" if parent else name

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)

    try:
        root_fd = os.open(workdir, dir_flags | nofollow)
    except OSError as exc:
        add_meta(f"scan_error:{type(exc).__name__}")
        return evidence

    stack = [("", root_fd)]

    def finish():
        while stack:
            _, pending_fd = stack.pop()
            try:
                os.close(pending_fd)
            except OSError:
                pass
        return evidence

    while stack:
        rel_dir, dir_fd = stack.pop()
        try:
            try:
                names = sorted(os.listdir(dir_fd))
            except OSError as exc:
                target = rel_dir or "."
                if not add(target, {"skipped": f"scan_error:{type(exc).__name__}"}):
                    return finish()
                continue
            for name in names:
                if name in {".git", "__pycache__"}:
                    continue
                entries_seen += 1
                if entries_seen > max_files:
                    add_meta(f"entry_count_limit>{max_files}")
                    return finish()
                rel = rel_join(rel_dir, name)
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError as exc:
                    if not add(rel, {"skipped": f"stat_error:{type(exc).__name__}"}):
                        return finish()
                    continue
                item = {"bytes": st.st_size, "mtime": st.st_mtime}
                if stat.S_ISDIR(st.st_mode):
                    try:
                        child_fd = os.open(name, dir_flags | nofollow, dir_fd=dir_fd)
                        child_st = os.fstat(child_fd)
                        if not stat.S_ISDIR(child_st.st_mode):
                            os.close(child_fd)
                            item["skipped"] = "not_directory"
                            if not add(rel, item):
                                return finish()
                        else:
                            stack.append((rel, child_fd))
                    except OSError as exc:
                        item["skipped"] = f"open_dir_error:{type(exc).__name__}"
                        if not add(rel, item):
                            return finish()
                    continue
                if not stat.S_ISREG(st.st_mode):
                    item["skipped"] = "not_regular"
                    if not add(rel, item):
                        return finish()
                    continue
                if st.st_size > max_bytes:
                    item["skipped"] = f"too_large>{max_bytes}"
                    if not add(rel, item):
                        return finish()
                    continue
                if hashed_bytes + st.st_size > max_total_bytes:
                    item["skipped"] = f"total_bytes_limit>{max_total_bytes}"
                    if not add(rel, item):
                        return finish()
                    continue
                try:
                    h = hashlib.sha256()
                    fd = os.open(name, file_flags, dir_fd=dir_fd)
                    try:
                        opened_st = os.fstat(fd)
                        item = {"bytes": opened_st.st_size, "mtime": opened_st.st_mtime}
                        if not stat.S_ISREG(opened_st.st_mode):
                            item["skipped"] = "not_regular"
                        elif opened_st.st_size > max_bytes:
                            item["skipped"] = f"too_large>{max_bytes}"
                        elif hashed_bytes + opened_st.st_size > max_total_bytes:
                            item["skipped"] = f"total_bytes_limit>{max_total_bytes}"
                        else:
                            remaining = opened_st.st_size
                            while remaining > 0:
                                chunk = os.read(fd, min(1024 * 1024, remaining))
                                if not chunk:
                                    item["skipped"] = "changed_during_read"
                                    break
                                h.update(chunk)
                                remaining -= len(chunk)
                            if "skipped" not in item:
                                item["sha256"] = h.hexdigest()
                                hashed_bytes += opened_st.st_size
                    finally:
                        os.close(fd)
                except OSError as exc:
                    item["skipped"] = f"read_error:{type(exc).__name__}"
                if not add(rel, item):
                    return finish()
        finally:
            os.close(dir_fd)
    return evidence


def docker_image_digest(image):
    """Best-effort immutable identity for the docker image used by a cell."""
    if not image:
        return None
    for fmt in ("{{index .RepoDigests 0}}", "{{.Id}}"):
        try:
            proc = subprocess.run(
                ["docker", "inspect", "--format", fmt, image],
                capture_output=True, text=True, timeout=20,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        value = (proc.stdout or "").strip()
        if proc.returncode == 0 and value and value != "<no value>":
            return value
    return None


def _kill_process_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _descendant_pids(root_pid):
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=2,
        )
    except Exception:  # noqa: BLE001 - best-effort cleanup helper
        return set()
    if proc.returncode != 0:
        return set()
    children = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, set()).add(pid)
    found = set()
    stack = list(children.get(root_pid, ()))
    while stack:
        pid = stack.pop()
        if pid in found:
            continue
        found.add(pid)
        stack.extend(children.get(pid, ()))
    return found


def _track_descendants(root_pid, seen, stop_event):
    while not stop_event.is_set():
        seen.update(_descendant_pids(root_pid))
        stop_event.wait(0.05)


def _kill_pids(pids):
    current = os.getpid()
    for pid in sorted(set(pids), reverse=True):
        if pid <= 1 or pid == current:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _close_pipe(pipe):
    if pipe is None:
        return
    try:
        pipe.close()
    except OSError:
        pass


def _run_checker_in_task_image(task_dir, workdir, timeout_s, checker_env,
                                task_image, container_workdir):
    """Run checker.sh inside ``task_image`` (``BENCH_TASK_IMAGE``).

    The host often lacks the task toolchain (rustc, g++). The image has it.
    The graded workspace is mounted at ``container_workdir`` and ``TASK_DIR``
    points at the task directory mounted read-only inside the container.
    Harbor checker.sh rewrites ``/app`` to its cwd, so cwd is that mount.
    """
    mount = _safe_container_workdir(container_workdir) or "/app"
    task_mount = "/openbench-task"
    name = "obench-checker-%d-%s" % (os.getpid(), os.urandom(4).hex())
    cmd = [
        "docker", "run", "--rm", "--name", name,
        "-v", "%s:%s" % (os.path.abspath(workdir), mount),
        "-v", "%s:%s:ro" % (os.path.abspath(task_dir), task_mount),
        "-w", mount,
        "-e", "TASK_DIR=%s" % task_mount,
        "-e", "BENCH_TASK_IMAGE=%s" % task_image,
        "-e", "TMPDIR=/tmp",
        "-e", "HOME=/root",
    ]
    if checker_env and str(checker_env.get("OPENBENCH_SOLUTION_OVERLAY") or "") == "1":
        cmd += ["-e", "OPENBENCH_SOLUTION_OVERLAY=1"]
    cmd += [str(task_image), "bash", "%s/checker.sh" % task_mount]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        subprocess.run(
            ["docker", "rm", "-f", name], capture_output=True, text=True, timeout=30,
        )
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="replace")
        return (
            "timeout", None,
            truncate_checker_output(redact_environment_values(out)),
            truncate_checker_output(redact_environment_values(err)),
        )
    except FileNotFoundError as exc:
        return 127, None, "", "docker client missing: %s" % exc
    stdout = redact_environment_values(proc.stdout or "")
    stderr = redact_environment_values(proc.stderr or "")
    return (
        proc.returncode,
        parse_score(stdout),
        truncate_checker_output(stdout),
        truncate_checker_output(stderr),
    )



# Checkers for tasks whose tests bind a fixed local port (torch.distributed
# MASTER_PORT) cannot run concurrently on a shared network namespace. A
# host-wide flock serializes them; agent phases stay parallel. Put the lock
# file on a path every container on the host mounts (OBENCH_CHECKER_LOCK).
CHECKER_LOCK_DEFAULT = "/tmp/obench-checker.lock"
_PORT_BINDING_MARKERS = (b"MASTER_PORT", b"init_process_group")


def checker_binds_port(task_dir) -> bool:
    forced = os.environ.get("OBENCH_CHECKER_LOCK_TASKS", "").strip()
    name = os.path.basename(os.path.normpath(str(task_dir)))
    if forced:
        return name in {t.strip() for t in forced.split(",") if t.strip()}
    for root, _dirs, files in os.walk(os.path.join(str(task_dir), "checker_data")):
        for fn in files:
            if not fn.endswith((".py", ".sh")):
                continue
            try:
                with open(os.path.join(root, fn), "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if any(m in data for m in _PORT_BINDING_MARKERS):
                return True
    return False


class CheckerLock:
    """Exclusive flock held for the checker phase; no-op when ``path`` is None."""

    def __init__(self, path):
        self.path = path
        self._fh = None

    def __enter__(self):
        if self.path:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self._fh = open(self.path, "a")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None
        return False


def checker_lock_for(task_dir) -> CheckerLock:
    if not checker_binds_port(task_dir):
        return CheckerLock(None)
    return CheckerLock(os.environ.get("OBENCH_CHECKER_LOCK", "").strip() or CHECKER_LOCK_DEFAULT)


def run_checker(task_dir, workdir, timeout_s, checker_env=None, task_image=None,
                container_workdir=None):
    """Run ``<task_dir>/checker.sh`` with cwd=workdir and TASK_DIR set.

    ``task_image`` is exported as ``BENCH_TASK_IMAGE`` so a pinned-image task's
    checker runs in the SAME image the agent ran in, without restating the
    digest. When the checker does not already launch Docker, this function
    runs checker.sh inside that image: the host has no rustc, and a host-side
    checker records a correct answer as a wrong answer. Checkers that already
    ``docker run`` stay on the host so they can use the host docker client.
    Checkers used to hardcode their own copy of the digest, which desynced on
    every image rebuild: docker then refused to start the checker (exit 125)
    and the cell was recorded as the model answering wrongly. 13 cells were
    corrupted that way before the classifier learned to treat non-verdict
    exits as infra.

    Returns ``(checker_exit, raw_score, stdout, stderr)`` where
    ``checker_exit`` is the integer exit code (or the string ``"timeout"``) and
    ``raw_score`` is the float from the checker's last parseable ``SCORE:`` line,
    or None if it printed none. Captured stdout/stderr are bounded tails. The
    checker decides task success (exit 0 == success); the adapter never does.
    ``checker_env`` may provide a caller-owned sanitized environment.
    ``container_workdir`` is the in-image mount for the graded workspace
    (Harbor cells use ``/app``).
    """
    if task_image and not _checker_invokes_docker(task_dir):
        return _run_checker_in_task_image(
            task_dir, workdir, timeout_s, checker_env, task_image,
            container_workdir or "/app",
        )
    checker = os.path.join(task_dir, "checker.sh")
    env = dict(os.environ) if checker_env is None else dict(checker_env)
    env["TASK_DIR"] = os.path.abspath(task_dir)
    from .checker_verdict import prepend_checker_pythonpath
    prepend_checker_pythonpath(env)
    # Checkers mktemp their verifier log dirs under ${TMPDIR:-/tmp}, then bind-
    # mount them into a container. colima only shares $HOME, so a /tmp mount
    # resolves VM-local and the verifier's reward file vanishes on the host
    # (third occurrence of the docker_workdir_parent() wall; see paths.py).
    env["TMPDIR"] = docker_workdir_parent()
    if task_image:
        env["BENCH_TASK_IMAGE"] = str(task_image)
    env.pop("OPENBENCH_SOLUTION_OVERLAY", None)
    stdout_capture = TailCapture()
    stderr_capture = TailCapture()
    score_parser = StreamingScoreParser()
    proc = subprocess.Popen(
        ["bash", "-c", 'bash "$1"; rc=$?; sleep 0.1; exit "$rc"',
         "checker-wrapper", checker],
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    descendant_pids = set()
    tracker_stop = threading.Event()
    tracker_thread = threading.Thread(
        target=_track_descendants, args=(proc.pid, descendant_pids, tracker_stop),
        daemon=True,
    )
    tracker_thread.start()
    stdout_thread = threading.Thread(
        target=_read_stream,
        args=(proc.stdout, stdout_capture, score_parser, EnvValueRedactor()),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_stream,
        args=(proc.stderr, stderr_capture, None, EnvValueRedactor()),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    try:
        returncode = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        _kill_pids(descendant_pids | _descendant_pids(proc.pid))
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        returncode = "timeout"
    finally:
        descendant_pids.update(_descendant_pids(proc.pid))
        tracker_stop.set()
        tracker_thread.join(timeout=1)
        _kill_pids(descendant_pids)

    # If the checker shell exited but background descendants inherited the
    # pipes, reap the whole checker process group so capture cannot leak threads
    # or processes beyond this cell.
    stdout_thread.join(timeout=1)
    stderr_thread.join(timeout=1)
    if stdout_thread.is_alive() or stderr_thread.is_alive():
        _kill_process_group(proc)
        _kill_pids(descendant_pids)
        _close_pipe(proc.stdout)
        _close_pipe(proc.stderr)
        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)

    raw_score = None if returncode == "timeout" else score_parser.close()
    return returncode, raw_score, stdout_capture.text(), stderr_capture.text()


class ResultsLogError(RuntimeError):
    """Raised when a results JSONL cannot be safely resumed."""


@contextmanager
def results_file_lock(results_path):
    """Lease the canonical sidecar lock for a results-writer transaction."""
    absolute_results_path = os.path.abspath(results_path)
    lock_path = absolute_results_path + ".lock"
    try:
        os.makedirs(os.path.dirname(absolute_results_path), exist_ok=True)
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError as exc:
        raise ResultsLogError(
            f"cannot open results lock {lock_path}: {exc}"
        ) from exc
    try:
        try:
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise ResultsLogError(
                f"cannot acquire results lock {lock_path}: {exc}"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def load_existing_run_ids(results_path):
    """Return the set of ``run_id`` values already present in the results log.

    Corrupt (non-JSON) lines fail closed: silent skip would drop those run_ids
    from the resume set and risk duplicate cells on the next append.
    """
    ids = set()
    if not os.path.isfile(results_path):
        return ids
    invalid = 0
    line_no = 0
    with open(results_path, encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                invalid += 1
                continue
            if not isinstance(row, dict):
                invalid += 1
                continue
            rid = row.get("run_id")
            if rid is not None:
                ids.add(rid)
    if invalid:
        raise ResultsLogError(
            f"{results_path} has {invalid} corrupt JSONL line(s) "
            f"(last scan ended near line {line_no}); fix the file or pass "
            "--force to ignore resume state"
        )
    return ids


def append_row(results_path, row, *, reject_duplicate=False, stage4_pins=None,
               host_class=None):
    """Append one durable JSON line while serializing concurrent writers.

    When ``reject_duplicate`` is true, the run id is checked under the same
    lock as the append. This closes the race where two resumed invocations both
    observe a missing cell and append it after running concurrently.

    A scored Stage 4 row is rejected before the write when it lacks a GCP
    vm name and instance id, load-proof, or the stage pins, and a Mac mini
    host cannot write one. An unscored Stage 4 row keeps ``stage``,
    ``scored``, and the gate/trace markers that made it unscored. Any other
    row keeps the ``ROW_FIELDS`` line it has always had.
    """
    from obench.stage4 import ordered_results_row
    ordered = ordered_results_row(
        row, ROW_FIELDS, host=host_class, pins=stage4_pins,
    )
    with results_file_lock(results_path):
        if reject_duplicate and ordered.get("run_id") in load_existing_run_ids(
                results_path):
            return False
        with open(results_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ordered) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return True


def preflight_results_path(results_path):
    """Return the sidecar path for an invocation's smoke-test row."""
    stem, _extension = os.path.splitext(results_path)
    return stem + ".preflight.jsonl"


def is_near_zero_infra(row):
    """True for infra/rate-limit failures with absent or sub-100 token spend."""
    if row.get("failure_class") not in INFRA_FAILURE_CLASSES:
        return False
    tokens = row.get("tokens")
    return tokens is None or (
        isinstance(tokens, (int, float)) and not isinstance(tokens, bool)
        and tokens < NEAR_ZERO_TOKEN_LIMIT
    )


def row_error_summary(row):
    """Return a compact diagnostic for a reliability-gate refusal."""
    for key in ("error", "output_tail", "checker_stderr", "checker_stdout"):
        value = row.get(key)
        if value:
            lines = [line.strip() for line in str(value).splitlines() if line.strip()]
            if lines:
                return lines[-1][-500:]
    return "no error detail reported"


def circuit_breaker_message(streak, row):
    return (
        f"ABORT: infra circuit breaker tripped after {streak} consecutive "
        "near-zero-token infra/rate_limited cells; "
        f"last_error={row_error_summary(row)}"
    )


def preflight_refusal_message(row):
    return (
        "Refusing to start: preflight smoke ended with "
        f"failure_class={row.get('failure_class')} tokens={row.get('tokens')}; "
        f"last_error={row_error_summary(row)}. "
        "Use --allow-preflight-failure to override."
    )


def _task_is_preflight_candidate(task_dir):
    if not all(
        os.path.exists(os.path.join(task_dir, name)) for name in PREFLIGHT_REQUIRED_FILES
    ):
        return False
    return has_snapshot_workspace(task_dir) or has_git_workspace(task_dir)


def select_preflight_task(tasks_dir):
    """Pick a smoke task from ``tasks_dir``.

    Prefer ``make-it-run`` when present (OpenBench checkout behavior). Otherwise
    use the first runnable task (sorted by display name). Raise ``TasksDirError``
    when nothing suitable exists.
    """
    from .validate_tasks import discover_tasks

    if not os.path.isdir(tasks_dir):
        raise TasksDirError(
            f"preflight smoke: tasks directory not found: {tasks_dir}"
        )
    names = []
    for _tier, name, task_dir in discover_tasks([("tasks", tasks_dir)]):
        if _task_is_preflight_candidate(task_dir):
            names.append(name)
    if PREFLIGHT_TASK in names:
        return PREFLIGHT_TASK
    if names:
        return names[0]
    raise TasksDirError(
        "preflight smoke: no runnable task found under "
        f"{tasks_dir}. Add a task with instruction.md, workspace/ (or "
        f"workspace.toml), and checker.sh, or place {PREFLIGHT_TASK!r} there."
    )


def default_transcripts_dir(results_path):
    """Base dir for transcripts: a ``transcripts/`` sibling of the results log.

    Co-locating transcripts with their results log keeps them together and
    means an ephemeral (temp) results path parks its transcripts in the same
    ephemeral tree -- so nothing leaks into the repo during tests. Override with
    ``--transcripts-dir``.
    """
    return os.path.join(os.path.dirname(os.path.abspath(results_path)),
                        "transcripts")


def transcript_path(transcripts_dir, results_stem, run_id):
    """Local path for a cell's transcript: <base>/<results-stem>/<run_id>.txt.

    ``run_id`` contains ``:`` separators; sanitize to a filesystem-safe token so
    the file name is portable and unambiguous.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", run_id)
    return os.path.join(transcripts_dir, results_stem, safe + ".txt")


FINAL_WORKSPACE_MAX_BYTES = int(os.environ.get(
    "OBENCH_FINAL_WORKSPACE_MAX_BYTES", str(2 * 1024 ** 3)))


def final_workspace_tar_path(transcripts_dir, results_stem, run_id):
    """Local path for a cell's final-workspace tarball, next to its transcript."""
    base = transcript_path(transcripts_dir, results_stem, run_id)
    return base[:-len(".txt")] + ".workspace.tar.gz"


def save_final_workspace(workdir, dest, max_bytes=None):
    """Tar the workspace the checker will see, so the cell can be re-checked.

    Returns ``{"path", "sha256", "bytes"}``, or ``{"skipped": reason}`` when
    the workspace is larger than ``max_bytes`` (uncompressed regular files).
    Symlinks are stored as links, never followed.
    """
    import tarfile
    limit = FINAL_WORKSPACE_MAX_BYTES if max_bytes is None else max_bytes
    total = 0
    for root, dirs, files in os.walk(workdir, followlinks=False):
        for name in files:
            fp = os.path.join(root, name)
            if os.path.isfile(fp) and not os.path.islink(fp):
                total += os.path.getsize(fp)
    if total > limit:
        return {"skipped": f"workspace {total} bytes > limit {limit}",
                "status": "skipped_oversize", "workspace_bytes": total}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".partial"
    with tarfile.open(tmp, "w:gz") as tf:
        tf.add(workdir, arcname="workspace", recursive=True)
    digest = hashlib.sha256()
    with open(tmp, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    os.replace(tmp, dest)
    return {"path": dest, "sha256": digest.hexdigest(),
            "bytes": os.path.getsize(dest), "status": "saved",
            "workspace_bytes": total}


def write_transcript(path, row, body):
    """Write one cell's full agent transcript to ``path`` (creating dirs).

    LOCAL-ONLY (user directive): transcripts are the raw, UNSCRUBBED harness
    output and may contain absolute home paths, usernames, hostnames, or leaked
    secrets. They are never published as-is -- run ``obench/scrub.py --check``
    for a manual review pass, then ``obench/scrub.py`` to emit scrubbed copies,
    before sharing any transcript. The runner writes originals here and builds
    no publishing path of any kind.
    """
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    os.chmod(parent, 0o700)
    header = (
        f"# transcript {row['run_id']}\n"
        f"# harness={row['harness']} model={row['model']} "
        f"task={row['task']} trial={row['trial']} ts={row['ts_iso']}\n"
        "# LOCAL-ONLY -- unscrubbed. Review with obench/scrub.py --check before sharing.\n\n"
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(header)
        fh.write(body or "")
        fh.flush()
        os.fsync(fh.fileno())


def _adapter_wall_time_s(start_monotonic, result, exec_used):
    """Elapsed adapter wall time, honoring docker_exec's own clock if larger."""
    elapsed = time.monotonic() - start_monotonic
    if exec_used == "docker" and isinstance(result, dict):
        host_elapsed = result.get("host_wall_time_s")
        if isinstance(host_elapsed, (int, float)) and host_elapsed >= 0:
            elapsed = max(elapsed, host_elapsed)
    return round(elapsed, 3)


def _agent_wall_time_s(start_monotonic, result, exec_used):
    """Elapsed agent/CLI wall time, excluding setup/preflight when available."""
    elapsed = time.monotonic() - start_monotonic
    if isinstance(result, dict):
        host_elapsed = result.get("host_agent_wall_time_s")
        if isinstance(host_elapsed, (int, float)) and host_elapsed >= 0:
            elapsed = host_elapsed
    return round(elapsed, 3)


def _add_host_env_setup_s(row, result, exec_used):
    """Fold host-side preflight/staging timing into the setup phase."""
    if not isinstance(result, dict):
        return
    host_setup = result.get("host_env_setup_s")
    if isinstance(host_setup, (int, float)) and host_setup >= 0:
        row["t_env_setup_s"] = round((row.get("t_env_setup_s") or 0.0) + host_setup, 3)


def _num(value, default=None):
    return int(value) if isinstance(value, (int, float)) else default


def _empty_proxy_usage():
    return {
        "tokens_proxy_input_uncached": None,
        "tokens_proxy_cache_read": None,
        "tokens_proxy_cache_write": None,
        "tokens_proxy_output": None,
        "tokens_proxy_reasoning": None,
    }


def proxy_split_from_usage(usage):
    """Normalize provider usage JSON to the row's proxy split fields."""
    out = _empty_proxy_usage()
    if not isinstance(usage, dict):
        return out

    # pi-normalized shape: input, cacheRead, cacheWrite, output, reasoning.
    if {"input", "output"} & set(usage) and "totalTokens" in usage:
        inp = _num(usage.get("input"))
        out_tok = _num(usage.get("output"))
        if inp is not None and out_tok is not None:
            out.update({
                "tokens_proxy_input_uncached": inp,
                "tokens_proxy_cache_read": _num(usage.get("cacheRead"), 0),
                "tokens_proxy_cache_write": _num(usage.get("cacheWrite"), 0),
                "tokens_proxy_output": out_tok,
                "tokens_proxy_reasoning": _num(usage.get("reasoning")),
            })
        return out

    # OpenAI/Codex Responses and Anthropic Messages shapes.
    if "input_tokens" in usage or "output_tokens" in usage:
        inp = _num(usage.get("input_tokens"))
        details = usage.get("input_tokens_details") or {}
        anthropic_cache_shape = (
            "cache_read_input_tokens" in usage
            or "cache_creation_input_tokens" in usage
        )
        cache_read = _num(usage.get("cache_read_input_tokens"), None)
        if cache_read is None:
            cache_read = _num(usage.get("cached_input_tokens"), None)
        if cache_read is None and isinstance(details, dict):
            cache_read = _num(details.get("cached_tokens"), 0)
        cache_write = _num(
            usage.get("cache_creation_input_tokens")
            or usage.get("cache_write_tokens")
            or (details.get("cache_write_tokens") if isinstance(details, dict) else None),
            0,
        )
        out_tok = _num(usage.get("output_tokens"))
        out_details = usage.get("output_tokens_details") or {}
        reasoning = _num(usage.get("reasoning_output_tokens"), None)
        if reasoning is None and isinstance(out_details, dict):
            reasoning = _num(out_details.get("reasoning_tokens"))
        if inp is not None and out_tok is not None:
            input_uncached = inp if anthropic_cache_shape else max(0, inp - (cache_read or 0) - (cache_write or 0))
            out.update({
                "tokens_proxy_input_uncached": input_uncached,
                "tokens_proxy_cache_read": cache_read or 0,
                "tokens_proxy_cache_write": cache_write or 0,
                "tokens_proxy_output": out_tok,
                "tokens_proxy_reasoning": reasoning,
            })
        return out

    # OpenAI-compatible chat completions shape.
    if "prompt_tokens" in usage or "completion_tokens" in usage:
        prompt = _num(usage.get("prompt_tokens"))
        details = usage.get("prompt_tokens_details") or {}
        cache_read = _num(usage.get("prompt_cache_hit_tokens"), None)
        if cache_read is None and isinstance(details, dict):
            cache_read = _num(details.get("cached_tokens"), 0)
        uncached = _num(usage.get("prompt_cache_miss_tokens"), None)
        if uncached is None and prompt is not None:
            uncached = max(0, prompt - (cache_read or 0))
        completion = _num(usage.get("completion_tokens"))
        out_details = usage.get("completion_tokens_details") or {}
        reasoning = _num(usage.get("reasoning_tokens"), None)
        if reasoning is None and isinstance(out_details, dict):
            reasoning = _num(out_details.get("reasoning_tokens"))
        if uncached is not None and completion is not None:
            out.update({
                "tokens_proxy_input_uncached": uncached,
                "tokens_proxy_cache_read": cache_read or 0,
                "tokens_proxy_cache_write": _num(usage.get("prompt_cache_write_tokens"), 0),
                "tokens_proxy_output": completion,
                "tokens_proxy_reasoning": reasoning,
            })
        return out

    return out


def _add_proxy_totals(total, split):
    for key in _empty_proxy_usage():
        val = split.get(key)
        if isinstance(val, int):
            total[key] = (total.get(key) or 0) + val


def read_proxy_ledger(ledger_dir, token, wait_s=0.0, stable_s=0.1):
    if not ledger_dir or not token:
        return []
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", token)
    path = os.path.join(str(ledger_dir), safe + ".jsonl")
    deadline = time.monotonic() + max(wait_s, 0.0)
    last_size = None
    stable_since = None
    while wait_s and time.monotonic() < deadline:
        try:
            size = os.path.getsize(path)
        except OSError:
            time.sleep(0.02)
            continue
        if size > 0 and size == last_size:
            if stable_since is None:
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= stable_s:
                break
        else:
            last_size = size
            stable_since = None
        time.sleep(0.02)
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return rows


LOAD_PROOF_INPUTS = ("anthropic_pin", "module_hook_log", "image_scan_copies", "embedded_version")


def carry_load_proof_inputs(row, result):
    """Copy the adapter's pin and hook evidence onto the row.

    ``_apply_load_proof`` reads them from the row; without the pin it returns
    early and ``load_proof_basis`` stays blank even when every request's
    User-Agent proves the loaded version.
    """
    if not isinstance(result, dict):
        return row
    for key in LOAD_PROOF_INPUTS:
        value = result.get(key)
        if value is not None and row.get(key) is None:
            row[key] = value
    return row


def _apply_load_proof(row):
    """``load_proof_basis`` / ``load_proof`` from the UA or the module hook."""
    pin = str(row.get("anthropic_pin") or "").strip()
    if not pin:
        return row
    from obench.load_proof import judge_load_proof
    emb = str(row.get("embedded_version") or "")
    verdict = judge_load_proof(
        pin=pin,
        ua_version=str(row.get("loaded_anthropic") or ""),
        hook=row.get("module_hook_log"),
        copies=row.get("image_scan_copies"),
        embedded_version=emb,
        # A built-in version with no outside load is a compiled-in build.
        # A build that loaded a node_modules copy is judged on that copy.
        compiled=bool(emb) and not ((row.get("module_hook_log") or {}).get("loaded")),
    )
    row.update(verdict)
    return row


def apply_proxy_ledger(row, ledger_rows):
    """Populate proxy-measured token fields from scrubbed ledger rows.

    Truncated captures are surfaced on the row and must not claim
    ``token_basis_proxy=proxy_measured`` — partial ledgers are not a full meter.
    """
    records = [r for r in (ledger_rows or []) if isinstance(r, dict)]
    truncated = any(r.get("capture_truncated") for r in records)
    if truncated:
        row["proxy_capture_truncated"] = True
    calls = [r for r in records if isinstance(r.get("usage"), dict)]
    # Zero is meaningful evidence for admission checks; do not collapse it to None.
    row["tokens_proxy_calls"] = len(calls)
    # Non-2xx rows are a provider signal. All-2xx ledgers omit these keys so an
    # OpenCode result that never saw an error stays byte-identical.
    error_statuses = []
    error_body = ""
    for rec in records:
        status = rec.get("status")
        if isinstance(status, bool) or not isinstance(status, int):
            continue
        if status < 200 or status >= 300:
            error_statuses.append(int(status))
            if not error_body and isinstance(rec.get("error"), str) and rec["error"]:
                error_body = rec["error"]
    if error_statuses:
        row["requests_error"] = len(error_statuses)
        row["ledger_statuses"] = error_statuses
        if error_body and not row.get("provider_error"):
            row["provider_error"] = error_body
    # Provider-pacing wait injected by the proxy (sums over every request, not
    # just usage-bearing ones): the wait lands inside wall_time_s, so latency is
    # only comparable across paced and unpaced runs when this is subtracted.
    # SDK version from each request's User-Agent (obench.provider_ua).
    from obench.provider_ua import aggregate as _ua_aggregate
    row["loaded_anthropic"] = _ua_aggregate(r.get("loaded_anthropic") for r in records) or None
    _apply_load_proof(row)
    paced_ms = sum(r.get("paced_wait_ms") or 0 for r in records)
    row["paced_wait_s"] = round(paced_ms / 1000.0, 3)
    if not calls:
        return row
    totals = _empty_proxy_usage()
    samplings = []
    seen_sampling = set()
    for rec in calls:
        _add_proxy_totals(totals, proxy_split_from_usage(rec.get("usage")))
        sampling = rec.get("sampling_observed")
        if isinstance(sampling, dict) and sampling:
            key = json.dumps(sampling, sort_keys=True, separators=(",", ":"))
            if key not in seen_sampling:
                seen_sampling.add(key)
                samplings.append(sampling)
    row.update(totals)
    row["sampling_observed"] = samplings or None
    if not truncated:
        row["token_basis_proxy"] = "proxy_measured"
    return row


def _populate_proxy_row(row, proxy_ctx, cell_token, wait_s=0.0):
    if not proxy_ctx or not cell_token:
        return row
    return apply_proxy_ledger(
        row, read_proxy_ledger(proxy_ctx.get("ledger_dir"), cell_token, wait_s=wait_s))


def _finalize_proxy_cell(row, proxy_ctx, cell_token):
    """Seal one managed cell and populate only complete proxy accounting."""
    if not proxy_ctx or not cell_token:
        return row
    server = proxy_ctx.get("_proxy_server")
    if server is None:
        row["proxy_capture_truncated"] = True
        row["token_basis_proxy"] = None
        return row
    try:
        if not server.cell_is_registered(cell_token):
            server.register_cell(cell_token)
        server.seal_cell(cell_token, timeout_s=5.0)
        ledger_rows = read_proxy_ledger(
            proxy_ctx.get("ledger_dir"), cell_token, wait_s=0.0)
        if not ledger_rows or ledger_rows[-1].get("record_type") != "ledger_seal":
            raise ResultsLogError("managed proxy ledger is missing its durable seal")
        seal = ledger_rows[-1]
        requests = [
            record for record in ledger_rows
            if record.get("record_type") == "request"
        ]
        if seal.get("record_count") != len(requests):
            raise ResultsLogError(
                "managed proxy ledger record count does not match seal")
        apply_proxy_ledger(row, requests)
    except Exception as exc:  # preserve checker verdict, invalidate accounting
        row["proxy_capture_truncated"] = True
        row["token_basis_proxy"] = None
        if row.get("error") is None:
            row["error"] = f"proxy ledger finalization failed: {exc}"
    return row


def _stall_watchdog_loop(
        proxy_server, cell_token, stall_timeout, kill_callback,
        stalled_event, poll_interval=10.0, stop_event=None,
        termination_outcome=None):
    """Daemon watchdog: monitor proxy liveness and kill on stall.

    Polls the proxy's cell_last_activity_age(cell_token) every
    poll_interval seconds.  If age >= stall_timeout (meaning no proxied
    model call arrived within the window), invokes kill_callback() and
    marks ``stalled_event`` only after bounded termination finishes.

    Liveness is defined as model-call ARRIVAL, not completion.  Every
    proxied HTTP request bumps last_activity_monotonic on the cell's
    ledger, so a legitimately long model turn (minutes of streaming) does
    NOT trigger the watchdog.
    """
    while True:
        if stop_event is not None and stop_event.wait(poll_interval):
            return
        if stop_event is None:
            time.sleep(poll_interval)
        if stalled_event.is_set():
            return
        try:
            age = proxy_server.cell_last_activity_age(cell_token)
        except Exception:
            continue
        if age is not None and age >= stall_timeout:
            confirmed = False
            if termination_outcome is not None:
                termination_outcome["started"].set()
            try:
                confirmed = bool(kill_callback())
            except Exception:
                pass
            if termination_outcome is not None:
                termination_outcome["confirmed"] = confirmed
            stalled_event.set()
            return


def _apply_sdk_drift(row, result):
    """Force infra when the adapter reports the provider SDK left its pin.

    The checker may already have exited. A drifted SDK is not a comparable
    trial, so the stored class stays infra even if the checker produced a
    verdict. ``class_for_report`` keeps that exclusion via ``failure_reason``.

    ``provider_loaded_mismatch`` is the version the OpenCode process itself
    resolved. When that text is non-empty it is the failure reason, ahead of
    a cache-only ``sdk_drift`` string.
    """
    from .cell_columns import stamp_env_columns
    stamp_env_columns(row)
    if not isinstance(result, dict):
        return row
    drift = result.get("sdk_drift")
    drift_text = drift.strip() if isinstance(drift, str) else ""
    mismatch = result.get("provider_loaded_mismatch")
    mismatch_text = mismatch.strip() if isinstance(mismatch, str) else ""
    if not drift_text and not mismatch_text:
        return row
    if drift_text:
        row["sdk_drift"] = drift_text
    if mismatch_text:
        row["provider_loaded_mismatch"] = mismatch_text
    row["failure_class"] = "infra"
    row["failure_reason"] = mismatch_text or drift_text
    row["success"] = False
    row["score"] = 0.0
    return row


def _stable_temp_parent() -> str:
    """A temp parent that is not ``tempfile.tempdir``.

    ``tempfile.tempdir`` is cached per process. Once a cell's ``TMPDIR`` is
    cached there, the next cell's ``mkdtemp(dir=None)`` is created inside the
    previous cell. Callers pass this parent as ``dir=`` and never assign
    ``tempfile.tempdir``.
    """
    override = os.environ.get("OPENBENCH_CELL_TEMP_PARENT", "").strip()
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK):
        return "/tmp"
    return tempfile.gettempdir()


def make_cell_temp_root(exec_mode: str = "local") -> str:
    """A fresh directory owned by one cell, outside the cached tempdir."""
    if exec_mode == "docker":
        parent = docker_workdir_parent()
    else:
        parent = _stable_temp_parent()
    return tempfile.mkdtemp(prefix="obench-cell-", dir=parent)


@contextmanager
def _cell_temp_scope(root: str):
    """Point agent temp files at ``root`` without touching ``tempfile.tempdir``.

    ``TMPDIR``/``TMP``/``TEMP`` are what the agent subprocess inherits.
    ``mkdtemp`` calls in this process that omit ``dir=`` are given ``root``
    so a cached ``tempfile.tempdir`` cannot place them in another cell.
    """
    keys = ("TMPDIR", "TMP", "TEMP")
    saved_env = {key: os.environ.get(key) for key in keys}
    original_mkdtemp = tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        if kwargs.get("dir") is None:
            if len(args) >= 3 and args[2] is not None:
                return original_mkdtemp(*args, **kwargs)
            kwargs["dir"] = root
            if len(args) >= 3:
                args = args[:2]
        return original_mkdtemp(*args, **kwargs)

    os.environ["TMPDIR"] = root
    os.environ["TMP"] = root
    os.environ["TEMP"] = root
    tempfile.mkdtemp = mkdtemp
    try:
        yield
    finally:
        tempfile.mkdtemp = original_mkdtemp
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _attach_functional_pass(row, task, workdir, task_dir, task_image,
                            container_workdir, timeout_s):
    """Fill the secondary polyglot grade. Does not change ``score``.

    A failure here stays null. The primary verdict is already on the row.
    """
    row["functional_pass"] = None
    if task != "polyglot-rust-c" or row.get("checker_defect"):
        return
    try:
        from .functional_pass import functional_pass
        row["functional_pass"] = functional_pass(
            task, workdir, task_dir, task_image,
            container_workdir=container_workdir or "/app",
            timeout_s=timeout_s,
        )
    except Exception:  # noqa: BLE001 - secondary grade must not flip the cell
        row["functional_pass"] = None


def run_cell(harness, task, model, trial, timeout_s, tasks_dir, adapters_dir,
             checker_timeout_s, exec_mode="local",
             docker_image=None, docker_fallback=False, harness_version=None,
             container_versions_reader=read_container_cli_versions,
             transcripts_dir=None, results_stem="", proxy_ctx=None,
             candidate=None, version_drift=False, workspace_observer=None,
             stall_timeout=None):
    """Execute one (task, harness, trial) cell and return its results row.

    Materializes the task workspace into a temp dir (snapshot ``workspace/``
    copytree, or git ``workspace.toml`` archive), invokes the adapter (or the
    built-in null adapter), runs the checker, and cleans up. Adapter and
    checker failures are recorded in the row rather than raised. Staging
    failures (including setup scripts) are recorded as ``failure_class=infra``.
    A checker that exceeds ``checker_timeout_s`` records
    ``checker_exit="timeout"``, ``success=false``.

    Scoring: exit 0 => success=true, score=1.0 (a SCORE line can't lower a pass).
    Nonzero exit => success=false, score = the checker's SCORE line if any, else
    0.0. Timeout => score 0.0. For polyglot-rust-c only, ``functional_pass`` is
    a secondary grade of that same saved workspace inside the task image, with
    the only-main.rs directory check skipped. It does not change ``score``.
    Every other task leaves ``functional_pass`` null. Local mode stamps
    ``harness_version`` from the
    host adapter probe; docker mode stamps it from the in-container versions
    file and records ``harness_version_source`` accordingly.

    When ``transcripts_dir`` is set, the cell's full agent transcript
    (adapter ``full_output`` if present, else ``output_tail``) is persisted
    LOCAL-ONLY to ``<transcripts_dir>/<results_stem>/<run_id>.txt``. See
    ``write_transcript`` for the local-only handling rule.
    """
    run_id = make_run_id(
        harness, task, model, trial,
        candidate.identity_digest if candidate is not None else None,
    )
    cell_token = None
    proxy_harness = (candidate.base_adapter or candidate.proxy_adapter) if candidate is not None else harness
    # Manifests must explicitly route traffic; only config variants inherit the
    # base adapter's proven proxy support.
    if candidate is not None and candidate.kind == "manifest":
        from .candidates import candidate_proxy_capable
        proxy_capable = candidate_proxy_capable(candidate)
    else:
        proxy_capable = proxy_supported_for_cell(proxy_harness, model)
    active_proxy_ctx = proxy_ctx if proxy_capable else None
    proxy_server = None
    if active_proxy_ctx:
        from . import proxy as counting_proxy  # lazy: stdlib proxy only needed for --proxy
        cell_token = counting_proxy.new_cell_token()
        proxy_server = active_proxy_ctx.get("_proxy_server")
        if proxy_server is None:
            raise RuntimeError("proxy context is missing its server")
        _write_proxy_cell_metadata(active_proxy_ctx, cell_token, proxy_harness, model)
    # Absolute so the checker (run with cwd=temp workdir) and TASK_DIR resolve
    # correctly regardless of the caller's cwd or a relative --tasks-dir.
    task_dir = os.path.abspath(os.path.join(tasks_dir, task))
    task_image, task_workdir = task_docker_spec(task_dir)
    prepared_instruction = None
    instruction_was_rewritten = False
    if exec_mode == "docker" and os.path.isfile(os.path.join(task_dir, "instruction.md")):
        task_workdir, prepared_instruction, instruction_was_rewritten = align_docker_workspace(
            task_workdir, read_instruction(task_dir))
    if exec_mode == "docker" and task_image:
        docker_image = task_image
    if os.path.exists(os.path.join(task_dir, "DROPPED.md")):
        raise SystemExit(
            f"task {task!r} is dropped from the active set "
            f"(see {os.path.join(task_dir, 'DROPPED.md')}); refusing to schedule it")
    row = {
        "run_id": run_id,
        "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        # Which machine produced this row. The estate is two hosts with
        # different container runtimes (Docker Desktop vs colima) and different
        # available API keys, so arms silently land on different machines --
        # tb-mid ran deepseek on the laptop (the only host with its key) and
        # the rest on the mini, which makes cross-arm WALL TIME confounded and
        # was impossible to detect from the rows themselves.
        "host": platform.node(),
        "harness": harness,
        "model": model,
        "task": task,
        "trial": trial,
        "success": False,
        "completed": False,
        "error": None,
        "wall_time_s": None,
        "t_env_setup_s": None,
        "t_agent_s": None,
        "t_checker_s": None,
        "tokens": None,
        "tokens_input_uncached": None,
        "tokens_cache_read": None,
        "tokens_cache_write": None,
        "tokens_output": None,
        "tokens_reasoning": None,
        "usage_raw": None,
        "token_basis": None,
        "tokens_proxy_input_uncached": None,
        "tokens_proxy_cache_read": None,
        "tokens_proxy_cache_write": None,
        "tokens_proxy_output": None,
        "tokens_proxy_reasoning": None,
        "tokens_proxy_calls": None,
        "sampling_observed": None,
        "token_basis_proxy": None,
        "tokens_fresh": None,
        "turns": None,
        "cmd": None,
        "output_tail": "",
        "checker_exit": None,
        "exec_mode": None,
        "score": 0.0,
        "harness_version": None,
        "harness_version_source": None,
        "failure_class": None,
        "failure_reason": None,
        "workspace_changed": None,
        "checker_stdout": None,
        "checker_stderr": None,
        "checker_workspace_files": None,
        "final_workspace_tar": None,
        "final_workspace_tar_sha256": None,
        "final_workspace_tar_bytes": None,
        "final_workspace_status": None,
        "final_workspace_bytes": None,
        "final_workspace_skip_reason": None,
        "image_digest": None,
        "candidate_provenance": candidate.provenance if candidate is not None else None,
        "version_drift": bool(version_drift),
        "timeout_s": timeout_s,
        "workspace_source": None,
        "last_activity_age_s": None,
        "model_context_window": None,
        "model_max_tokens": None,
        "replies_ok": None,
        "replies_throttled": None,
        "paced_wait_s": None,
        "checker_defect": False,
        "functional_pass": None,
        "checker_timeout_s": checker_timeout_s,
        "checker_wall_time_s": 0.0,
        "env_failure": False,
        "env_cause": None,
        "installed_anthropic": None,
        "failure_subclass": None,
        "free_disk_gb": None,
        "lock_wait_s": None,
        "checker_lock": None,
        "rerun_of": None,
        "rescored_from": None,
        "suspect_startup_exit": False,
        "quarantine": None,
        "agent_image": None,
        "agent_image_digest": None,
    }

    # Namespaced tasks (e.g. terminal-bench/feal) contain "/"; keep the prefix
    # a single path component.
    # Docker mode bind-mounts this dir; on colima the default macOS /var/folders
    # temp path is NOT shared into the VM and mounts as an EMPTY dir, so create
    # it somewhere the VM can see (same policy as docker_exec instruction files).
    # The cell root is explicit. mkdtemp(dir=None) would follow the process-wide
    # tempfile.tempdir cache and drop this workspace inside another cell.
    supplied_root = os.environ.get("OBENCH_CELL_TEMP_ROOT", "").strip()
    owns_cell_root = not supplied_root
    cell_root = supplied_root or make_cell_temp_root(exec_mode)
    env_setup_start = time.monotonic()
    workdir_parent = cell_root
    cell_temp_scope = _cell_temp_scope(cell_root)
    cell_temp_scope.__enter__()
    try:
        workdir = tempfile.mkdtemp(
            prefix=f"bench_{harness}_{task.replace('/', '_')}_", dir=cell_root)
    except BaseException:
        if owns_cell_root:
            shutil.rmtree(cell_root, ignore_errors=True)
        cell_temp_scope.__exit__(*sys.exc_info())
        raise
    try:
        # Materialize a pristine workspace into the disposable temp dir. Never
        # touch the source under tasks/ (snapshot copy or git archive export).
        # Staging runs on the host for both --exec local and --exec docker; the
        # container bind-mounts the already-staged workdir at task_workdir
        # (/app for Harbor instructions, otherwise /work).
        try:
            if exec_mode == "docker" and task_image:
                staged_workspace = tempfile.mkdtemp(prefix="obench_task_overlay_", dir=workdir_parent)
                try:
                    row["workspace_source"] = materialize_workspace(task_dir, staged_workspace)
                    hydrate_image_workdir(task_image, task_workdir, workdir)
                    for root, dirs, files in os.walk(workdir):
                        for name in dirs + files:
                            if os.path.islink(os.path.join(root, name)):
                                raise RuntimeError("task image workdir contains a symlink")
                    shutil.copytree(staged_workspace, workdir, dirs_exist_ok=True)
                finally:
                    shutil.rmtree(staged_workspace, ignore_errors=True)
                with open(os.path.join(workdir, ".openbench-image-hydrated"), "w", encoding="utf-8") as fh:
                    fh.write(task_image + "\n")
            else:
                row["workspace_source"] = materialize_workspace(task_dir, workdir)
        except (WorkspaceError, RuntimeError) as exc:
            row["error"] = f"workspace materialization failed: {exc}"
            row["t_env_setup_s"] = round(time.monotonic() - env_setup_start, 3)
            row["exec_mode"] = exec_mode
            row["failure_class"] = "infra"
            row["failure_reason"] = "workspace_materialization"
            return _populate_proxy_row(row, active_proxy_ctx, cell_token)
        initial_workspace_files = capture_workspace_files(workdir)

        if prepared_instruction is None:
            instruction = read_instruction(task_dir)
        else:
            instruction = prepared_instruction
        if instruction_was_rewritten:
            row["instruction_app_rewrite"] = True
        elif exec_mode == "local" and os.environ.get("OBENCH_HARBOR_APP_REWRITE") == "1":
            # Opt-in for Harbor imports run locally: point the agent at its workspace,
            # the same /app -> cwd rewrite the generated checker.sh applies to tests.
            rewritten = _HARBOR_APP_RE.sub(os.path.abspath(workdir), instruction)
            if rewritten != instruction:
                row["instruction_app_rewrite"] = True
                instruction = rewritten
        row["t_env_setup_s"] = round(time.monotonic() - env_setup_start, 3)

        start = time.monotonic()

        # Stall-kill watchdog: only active when proxy provides a liveness signal.
        # Liveness is model-call ARRIVAL, so a legitimately long streaming turn
        # does NOT trigger the kill.
        stalled_event = threading.Event()
        watchdog_stop = None
        watchdog_thread = None
        cell_ctx = None
        if stall_timeout and proxy_server is not None and cell_token:
            activation_lock = threading.Lock()
            termination_outcome = {
                "confirmed": None,
                "started": threading.Event(),
            }

            def _activate_proxy_cell():
                with activation_lock:
                    if not proxy_server.cell_is_registered(cell_token):
                        proxy_server.register_cell(cell_token)

            def _observe_container(name):
                _activate_proxy_cell()
                cell_ctx["container_name"] = name

            cell_ctx = {
                "activate": _activate_proxy_cell,
                "container_observer": _observe_container,
            }

            def _kill_owned_execution():
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    proc = cell_ctx.get("local_process")
                    if proc is not None:
                        return _terminate_owned_process_group(proc)
                    cname = cell_ctx.get("container_name")
                    if cname:
                        from .docker_exec import force_remove_container
                        return force_remove_container(cname)
                    time.sleep(0.02)
                return False

            watchdog_stop = threading.Event()
            watchdog_thread = threading.Thread(
                target=_stall_watchdog_loop,
                args=(
                    proxy_server,
                    cell_token,
                    stall_timeout,
                    _kill_owned_execution,
                    stalled_event,
                    min(10.0, max(stall_timeout / 4.0, 0.05)),
                    watchdog_stop,
                    termination_outcome,
                ),
                daemon=True,
            )
            # Registration is performed by the execution observer so host or
            # Docker setup time cannot consume the no-first-call stall budget.
            watchdog_thread.start()
        elif proxy_server is not None and cell_token:
            proxy_server.register_cell(cell_token)
        from .checker_venv import (
            AgentEnvironmentError,
            checker_split_enabled,
            guard_agent_phase,
            note_agent_image,
        )
        from .checker_env import (
            CheckerEnvError, check_free_disk, free_disk_gb, mark_env_failure, min_free_gb,
        )
        try:
            row["free_disk_gb"] = check_free_disk(
                cell_root, min_free_gb(checker_split_enabled()))
        except CheckerEnvError as exc:
            # Stop before the agent: no model spend on a cell that cannot be checked.
            row["free_disk_gb"] = free_disk_gb(cell_root)
            mark_env_failure(row, exc.cause, str(exc))
            row["error"] = str(exc)
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), {},
            )
        try:
            note_agent_image(row)
            if checker_split_enabled():
                guard_agent_phase()
        except AgentEnvironmentError as exc:
            row["env_failure"] = True
            row["env_cause"] = "agent_image_drift"
            row["failure_class"] = "infra"
            row["failure_reason"] = str(exc)
            row["error"] = str(exc)
            row["success"] = False
            row["score"] = 0.0
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), {},
            )
        adapter_exc = None
        try:
            result, exec_used = invoke_adapter(
                exec_mode, harness, instruction, workdir, model, timeout_s,
                adapters_dir, docker_image, docker_fallback,
                proxy_ctx=active_proxy_ctx, cell_token=cell_token,
                candidate=candidate, container_workdir=task_workdir,
                execution_context=cell_ctx,
            )
        except Exception as exc:  # noqa: BLE001 - never crash the loop on an adapter
            adapter_exc = exc
        finally:
            if watchdog_stop is not None:
                watchdog_stop.set()
            if watchdog_thread is not None:
                if termination_outcome["started"].is_set():
                    watchdog_thread.join()
                else:
                    watchdog_thread.join(timeout=1.0)
        if adapter_exc is not None:
            exc = adapter_exc
            exec_used = getattr(exc, "bench_exec_used", exec_mode)
            row["error"] = "".join(traceback.format_exception(exc)).strip()
            env_extra = getattr(exc, "bench_env_setup_s", None)
            if isinstance(env_extra, (int, float)) and env_extra >= 0:
                row["t_env_setup_s"] = round((row.get("t_env_setup_s") or 0.0) + env_extra, 3)
            agent_elapsed = getattr(exc, "bench_agent_wall_time_s", None)
            if not isinstance(agent_elapsed, (int, float)) or agent_elapsed < 0:
                agent_elapsed = time.monotonic() - start
            row["t_agent_s"] = round(agent_elapsed, 3)
            row["wall_time_s"] = round(time.monotonic() - start, 3)
            row["exec_mode"] = exec_used
            version_harness = proxy_harness or harness
            row["harness_version"], row["harness_version_source"] = harness_version_for_source(
                version_harness, exec_used, harness_version, docker_image, None,
                container_versions_reader,
            )
            if stalled_event.is_set() and proxy_ctx:
                row["last_activity_age_s"] = round(
                    proxy_ctx.get("_proxy_server", proxy_ctx).cell_last_activity_age(cell_token) or 0, 1
                ) if hasattr(proxy_ctx.get("_proxy_server", proxy_ctx), "cell_last_activity_age") else None
                row["failure_class"] = STALLED
            else:
                row["failure_class"] = classify_failure(row, "", timeout_s)
            from .cell_columns import stamp_env_columns
            return stamp_env_columns(
                _populate_proxy_row(row, active_proxy_ctx, cell_token, wait_s=2.0)
            )
        row["wall_time_s"] = _adapter_wall_time_s(start, result, exec_used)
        row["t_agent_s"] = _agent_wall_time_s(start, result, exec_used)
        _add_host_env_setup_s(row, result, exec_used)
        row["exec_mode"] = exec_used
        if exec_used == "docker":
            row["image_digest"] = result.get("image_digest")
        version_harness = proxy_harness or harness
        row["harness_version"], row["harness_version_source"] = harness_version_for_source(
            version_harness, exec_used, harness_version, docker_image, row["image_digest"],
            container_versions_reader,
        )
        if exec_used == "docker" and result.get("candidate_version"):
            row["harness_version"] = result["candidate_version"]
            row["harness_version_source"] = "container"

        # Fold the adapter's self-reported fields into the row.
        row["completed"] = bool(result.get("completed", False))
        row["error"] = result.get("error")
        row["tokens"] = result.get("tokens")
        row["tokens_input_uncached"] = result.get("tokens_input_uncached")
        row["tokens_cache_read"] = result.get("tokens_cache_read")
        row["tokens_cache_write"] = result.get("tokens_cache_write")
        row["tokens_output"] = result.get("tokens_output")
        row["tokens_reasoning"] = result.get("tokens_reasoning")
        row["usage_raw"] = result.get("usage_raw")
        row["replies_ok"] = result.get("replies_ok")
        row["replies_throttled"] = result.get("replies_throttled")
        replies_error = result.get("replies_error")
        if isinstance(replies_error, int) and not isinstance(replies_error, bool) and replies_error > 0:
            row["replies_error"] = replies_error
        provider_error_text = result.get("provider_error")
        if isinstance(provider_error_text, str) and provider_error_text:
            row["provider_error"] = provider_error_text
        row["model_context_window"] = result.get("model_context_window")
        row["model_max_tokens"] = result.get("model_max_tokens")
        row["token_basis"] = ("unmetered" if candidate is not None
                              and getattr(candidate, "unmetered", False)
                              else result.get("token_basis"))
        row["tokens_fresh"] = result.get("tokens_fresh")
        if row["tokens_fresh"] is None:
            inp = row["tokens_input_uncached"]
            out = row["tokens_output"]
            if isinstance(inp, int) and isinstance(out, int):
                row["tokens_fresh"] = inp + out
        row["turns"] = result.get("turns")
        row["cmd"] = result.get("cmd")
        row["output_tail"] = result.get("output_tail") or ""
        row["agent_mode"] = result.get("agent_mode")
        row["turn_mode"] = result.get("turn_mode")
        turn1_exit = result.get("turn1_exit")
        if isinstance(turn1_exit, int) and not isinstance(turn1_exit, bool):
            row["turn1_exit"] = turn1_exit
        installed_sdk = result.get("installed_anthropic")
        # Every row records the SDK on disk; "missing" when pinned but absent.
        if isinstance(installed_sdk, str) and installed_sdk.strip():
            row["installed_anthropic"] = installed_sdk.strip()
        elif row.get("installed_anthropic") is None:
            row["installed_anthropic"] = "none"
        pin_sha = result.get("provider_pin_sha256")
        if isinstance(pin_sha, str) and pin_sha.strip():
            row["provider_pin_sha256"] = pin_sha.strip()
        pin_source = result.get("pin_source")
        if isinstance(pin_source, str) and pin_source.strip():
            row["pin_source"] = pin_source.strip()
            from obench.pin_source_class import pin_source_class
            row["pin_source_class"] = (
                str(result.get("pin_source_class") or "").strip()
                or pin_source_class(pin_source)
            )
        provider_versions = result.get("provider_versions")
        if isinstance(provider_versions, dict):
            row["provider_versions"] = {
                str(key): str(value)
                for key, value in provider_versions.items()
                if isinstance(key, str) and isinstance(value, str) and key and value
            }
        loaded_version = result.get("provider_loaded_version")
        if isinstance(loaded_version, str) and loaded_version.strip():
            row["provider_loaded_version"] = loaded_version.strip()
        loaded_source = result.get("provider_loaded_source")
        if isinstance(loaded_source, str) and loaded_source.strip() in {
            "preload", "strace", "embedded", "none",
        }:
            row["provider_loaded_source"] = loaded_source.strip()
        # How the loaded version was proven (strace/embedded); step8_gate needs it.
        probe_method = result.get("probe_method")
        if isinstance(probe_method, str) and probe_method.strip() in {"strace", "embedded"}:
            row["probe_method"] = probe_method.strip()
        loaded_mismatch = result.get("provider_loaded_mismatch")
        if isinstance(loaded_mismatch, str) and loaded_mismatch.strip():
            row["provider_loaded_mismatch"] = loaded_mismatch.strip()
        carry_load_proof_inputs(row, result)
        # Comparison-arm adapters (Pi, Codex, Hermes) report pin, launch and trace
        # settings here. In docker it is the only way back: the adapter runs in
        # the container, where the host ledger dir is not mounted. In-memory only
        # (not a ROW_FIELDS column); smoke launchers read it from the row.
        harness_settings = result.get("harness_settings")
        if isinstance(harness_settings, dict):
            row["harness_settings"] = harness_settings
        full_output = result.get("full_output")
        classifier_output = full_output if full_output is not None else row["output_tail"]
        _populate_proxy_row(row, active_proxy_ctx, cell_token, wait_s=2.0)

        # Stall detection: if the watchdog fired, reclassify and skip checker.
        if stalled_event.is_set() and proxy_ctx:
            ps = proxy_ctx.get("_proxy_server", proxy_ctx)
            if hasattr(ps, "cell_last_activity_age"):
                row["last_activity_age_s"] = round(ps.cell_last_activity_age(cell_token) or 0, 1)
            row["failure_class"] = STALLED
            if (
                cell_ctx is not None
                and termination_outcome.get("confirmed") is False
                and row.get("error") is None
            ):
                row["error"] = (
                    "stall watchdog exhausted bounded termination attempts"
                )
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
            )

        # Persist the full agent transcript LOCAL-ONLY (prefer the untruncated
        # full_output; fall back to the ~2000-char output_tail). Never let a
        # transcript-write failure break the benchmark loop.
        if transcripts_dir:
            body = full_output
            if body is None:
                body = row["output_tail"]
            try:
                write_transcript(
                    transcript_path(transcripts_dir, results_stem, run_id),
                    row, body,
                )
            except Exception:  # noqa: BLE001 - transcript IO must not fail a cell
                pass

        # LSP was requested and the worktree config could not be written.
        # That is infra: do not let a later checker turn it into a wrong answer.
        if not row["completed"] and result.get("failure_class") == "infra":
            from .failure_class import THINKING_SIGNATURE_REPLAY, is_thinking_signature_replay
            if not result.get("env_cause") and is_thinking_signature_replay(result):
                # Signature-400 on a replayed thinking block: the harness built
                # that request, so it stays a scored agent fail.
                row["failure_class"] = "wrong_answer"
                row["failure_subclass"] = THINKING_SIGNATURE_REPLAY
                row["failure_reason"] = str(result.get("error") or THINKING_SIGNATURE_REPLAY)
                row["success"] = False
                row["score"] = 0.0
                row["checker_exit"] = None
                return _apply_sdk_drift(
                    _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
                )
            # Adapter infra (for example a provider pin mismatch) is an
            # unscored env failure, never an agent fail. Rerun it.
            from .checker_env import mark_env_failure
            mark_env_failure(
                row, str(result.get("env_cause") or "adapter_infra"),
                str(result.get("error") or "infra"),
            )
            row["checker_exit"] = None
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
            )

        # A hung tool call is killed at the no-progress limit. Do not let the
        # checker turn that into a solved cell or an infra row.
        if not row["completed"] and result.get("failure_class") == "timeout":
            row["failure_class"] = "timeout"
            row["failure_reason"] = str(result.get("error") or "timeout")
            row["success"] = False
            row["score"] = 0.0
            row["checker_exit"] = "timeout"
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
            )

        # The checker is the sole authority on task success (and score). Capture
        # the workspace just before it runs so unauditable rows can be replayed.
        try:
            current_workspace_files = capture_workspace_files(workdir)
            row["workspace_changed"] = current_workspace_files != initial_workspace_files
            row["checker_workspace_files"] = scrub_workspace_evidence_paths(
                current_workspace_files)
            if not transcripts_dir:
                row["final_workspace_status"] = "not_saved_no_transcripts_dir"
            if transcripts_dir:
                try:
                    saved = save_final_workspace(workdir, final_workspace_tar_path(
                        transcripts_dir, results_stem, run_id))
                except Exception as exc:  # noqa: BLE001 - never fail a cell on this
                    saved = {"skipped": f"save_failed: {type(exc).__name__}",
                             "status": "skipped_error"}
                row["final_workspace_status"] = saved.get("status")
                row["final_workspace_bytes"] = saved.get("workspace_bytes")
                if "path" in saved:
                    row["final_workspace_tar"] = saved["path"]
                    row["final_workspace_tar_sha256"] = saved["sha256"]
                    row["final_workspace_tar_bytes"] = saved["bytes"]
                else:
                    row["final_workspace_tar"] = None
                    row["final_workspace_tar_sha256"] = None
                    row["final_workspace_tar_bytes"] = None
                    row["final_workspace_skip_reason"] = saved["skipped"]
            checker_lock = checker_lock_for(task_dir)
            lock_wait_start = time.monotonic()
            checker_lock.__enter__()
            row["lock_wait_s"] = round(time.monotonic() - lock_wait_start, 3)
            row["checker_lock"] = checker_lock.path
            # The checker timeout and t_checker_s start only once the lock is held.
            checker_start = time.monotonic()
            checker_root = None
            try:
                checker_image = task_image or (
                    docker_image if exec_used == "docker" else None)
                from .checker_venv import checker_split_enabled, prepare_checker_root
                if checker_split_enabled():
                    checker_root = prepare_checker_root(cell_root)
                    from .checker_env import verify_split_checker_venv
                    verify_split_checker_venv(checker_root, task_dir)
                    os.environ["H2_CHECKER_VENV_ROOT"] = str(checker_root)
                checker_exit, raw_score, checker_stdout, checker_stderr = run_checker(
                    task_dir, workdir, checker_timeout_s, task_image=checker_image,
                    container_workdir=task_workdir)
            finally:
                os.environ.pop("H2_CHECKER_VENV_ROOT", None)
                row["t_checker_s"] = round(time.monotonic() - checker_start, 3)
                row["checker_wall_time_s"] = row["t_checker_s"]
                checker_lock.__exit__(None, None, None)
        except CheckerEnvError as exc:
            row["checker_exit"] = None
            mark_env_failure(row, exc.cause, str(exc))
            row["error"] = row["error"] or str(exc)
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
            )
        except Exception:  # noqa: BLE001
            row["checker_exit"] = None
            row["checker_defect"] = True
            if row["error"] is None:
                row["error"] = traceback.format_exc(limit=4).strip()
            row["failure_class"] = classify_failure(row, classifier_output, timeout_s)
            return _apply_sdk_drift(
                _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
            )
        row["checker_stdout"] = scrub_checker_output(checker_stdout)
        row["checker_stderr"] = scrub_checker_output(checker_stderr)
        row["checker_exit"] = checker_exit
        row["checker_defect"] = checker_run_was_defect(checker_exit)
        if checker_exit == "timeout":
            row["checker_hit_cap"] = True
        from .checker_verdict import apply_explicit_verdict, expects_explicit_verdict
        if expects_explicit_verdict(task_dir):
            apply_explicit_verdict(
                row, checker_exit, raw_score,
                classify_failure, classify_failure_reason,
                classifier_output, timeout_s,
            )
        else:
            row["success"] = (checker_exit == 0)
            # exit 0 is a full pass (score 1.0) regardless of any SCORE line; a
            # nonzero exit takes the SCORE line for partial credit, else 0.0.
            row["score"] = 1.0 if checker_exit == 0 else (
                raw_score if raw_score is not None else 0.0)
            row["failure_class"] = classify_failure(row, classifier_output, timeout_s)
            row["failure_reason"] = classify_failure_reason(row, classifier_output)
        _attach_functional_pass(
            row, task, workdir, task_dir, checker_image, task_workdir,
            checker_timeout_s)
        from .checker_env import classify_checker_output
        from .checker_venv import checker_split_enabled
        infra_cause = classify_checker_output(
            checker_exit, checker_stdout, checker_stderr, checker_split_enabled())
        if infra_cause:
            mark_env_failure(row, infra_cause, f"checker infrastructure failure: {infra_cause}")
        return _apply_sdk_drift(
            _populate_proxy_row(row, active_proxy_ctx, cell_token), result,
        )
    finally:
        try:
            _finalize_proxy_cell(row, active_proxy_ctx, cell_token)
            if workspace_observer is not None:
                try:
                    workspace_observer(workdir)
                except Exception:  # evidence collection must not alter the cell verdict
                    pass
            shutil.rmtree(workdir, ignore_errors=True)
            if owns_cell_root:
                shutil.rmtree(cell_root, ignore_errors=True)
        finally:
            cell_temp_scope.__exit__(None, None, None)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--local-adapter-worker":
        if len(argv) != 3:
            print(
                "local adapter worker requires SPEC_PATH RESULT_PATH",
                file=sys.stderr,
            )
            return 2
        return _local_adapter_worker_main(argv[1], argv[2])
    parser = argparse.ArgumentParser(description="Agent-harness comparison runner.")
    parser.add_argument("--task", required=True,
                        help="comma-separated task name(s)")
    parser.add_argument("--harness", default=None,
                        help="comma-separated stock harness or candidate names")
    parser.add_argument("--model", default=None,
                        help=f"canonical model name (default: {DEFAULT_MODEL})")
    parser.add_argument("--trials", type=int, default=None,
                        help="trials per (task, harness) cell (default: 1)")
    parser.add_argument("--trial", type=int, default=None,
                        help="run only this trial number (for matrix wrappers; "
                             "default: run 1..--trials)")
    parser.add_argument("--timeout", type=int, default=2400,
                        help="per-cell adapter timeout in seconds (default: 2400)")
    parser.add_argument("--checker-timeout", type=int, default=120,
                        help="checker.sh timeout in seconds. The default 120 "
                             "uses the per-task budget (600 for torch-tensor, "
                             "torch-pipeline, model-extraction, sam-cell-seg). "
                             "Any other value overrides that budget. "
                             "On timeout the row records checker_exit='timeout' "
                             "and env_cause='checker_timeout'")
    parser.add_argument("--force", action="store_true",
                        help="re-run cells even if their run_id already exists")
    parser.add_argument("--results-path", default=None,
                        help="override the results.jsonl path "
                             "(default: <repo|cwd>/results/results.jsonl)")
    parser.add_argument("--adapters-dir", default=None,
                        help="override the adapters directory "
                             "(default: packaged obench/adapters)")
    parser.add_argument("--candidate", action="append", default=[], metavar="SPEC",
                        help="candidate TOML path or harness pack ref "
                             "org/name[@version][:manifest] (repeatable)")
    parser.add_argument("--tasks-dir", default=None,
                        help="override the tasks directory "
                             "(default: ./tasks or ./.openbench/tasks)")
    parser.add_argument("--transcripts-dir", default=None,
                        help="base dir for LOCAL-ONLY per-cell transcripts "
                             "(default: a 'transcripts/' sibling of the results "
                             "log). Transcripts are unscrubbed; review with "
                             "obench/scrub.py --check before sharing.")
    parser.add_argument("--exec", dest="exec_mode", default="local",
                        choices=("local", "docker"),
                        help="execution backend: 'local' (host, default) or "
                             "'docker' (one disposable container per cell)")
    parser.add_argument("--docker-image", default="openbench-harness:latest",
                        help="image for --exec docker "
                             "(default: openbench-harness:latest)")
    parser.set_defaults(docker_fallback=False)
    parser.add_argument("--docker-fallback", dest="docker_fallback",
                        action="store_true",
                        help="in --exec docker, allow falling back to local when "
                             "the daemon/image is unavailable (homogenizes the "
                             "whole run to local at preflight; aborts if a "
                             "mid-run per-cell fallback would mix exec lanes)")
    parser.add_argument("--no-docker-fallback", dest="docker_fallback",
                        action="store_false",
                        help=argparse.SUPPRESS)
    parser.add_argument("--allow-version-drift", action="store_true",
                        help="run despite host/image CLI pin mismatch and mark every row")
    parser.add_argument("--max-consecutive-infra", type=int,
                        default=DEFAULT_MAX_CONSECUTIVE_INFRA, metavar="N",
                        help="abort after N consecutive near-zero-token infra/rate-limit "
                             "cells (default: 3; 0 disables)")
    parser.add_argument("--preflight-smoke", action="store_true",
                        help="run one smoke cell (make-it-run if present, else "
                             "first runnable task) into a sidecar before main cells")
    parser.add_argument("--allow-preflight-failure", action="store_true",
                        help="start main cells even if the requested preflight smoke fails")
    parser.add_argument("--stall-timeout", type=int, default=None,
                        help="kill stalled cells after N seconds of zero proxied model calls; "
                             "disabled when --proxy is off (no liveness signal); "
                             "default comes from OPENBENCH_STALL_TIMEOUT env or 600s")
    parser.add_argument("--proxy", action="store_true",
                        help="start one owned counting proxy and inject it into "
                             "supported harness/model cells (Cursor and Devin are unsupported)")
    args = parser.parse_args(argv)
    if args.max_consecutive_infra < 0:
        parser.error("--max-consecutive-infra must be >= 0")

    cfg = load_config()
    if args.results_path is None:
        args.results_path = cfg.results_path or default_results_path()
    if args.adapters_dir is None:
        args.adapters_dir = default_adapters_dir()
    if args.model is None:
        args.model = cfg.model or DEFAULT_MODEL
    if args.trials is None:
        args.trials = cfg.trials if cfg.trials is not None else 1
    if args.harness is None:
        args.harness = ",".join(cfg.harnesses) if cfg.harnesses else ""
    try:
        # Explicit --tasks-dir wins; else config tasks_dir; else discovery.
        tasks_override = args.tasks_dir or cfg.tasks_dir
        args.tasks_dir = resolve_tasks_dir(tasks_override)
    except TasksDirError as exc:
        parser.error(str(exc))

    tasks = [t.strip() for t in args.task.split(",") if t.strip()]
    harnesses = [h.strip() for h in args.harness.split(",") if h.strip()]
    from .candidates import load_candidates, candidate_proxy_capable
    try:
        candidates = load_candidates(args.candidate, args.adapters_dir)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    collisions = sorted(set(harnesses) & set(candidates))
    if collisions:
        parser.error("candidate name collides with --harness: " + ",".join(collisions))
    for name in candidates:
        if name not in harnesses:
            harnesses.append(name)
    if not harnesses:
        parser.error("at least one --harness or --candidate is required")

    # Docker fallback can turn a nominal Docker invocation into a mixed run, so
    # it must satisfy the same host gate. Every Docker invocation also checks
    # its build-time pin labels with one inspect before any cell can execute.
    host_drift = []
    image_drift = []
    try:
        if args.exec_mode == "local" or args.docker_fallback:
            host_drift = host_version_drift(harnesses, candidates)
        if args.exec_mode == "docker":
            declared_images = []
            has_undeclared = False
            for task in tasks:
                declared, _ = task_docker_spec(
                    os.path.abspath(os.path.join(args.tasks_dir, task)))
                if declared:
                    declared_images.append(declared)
                else:
                    has_undeclared = True
            preflight_images = sorted(set(declared_images))
            if declared_images and args.docker_fallback:
                print(
                    "Version preflight failed: --docker-fallback is incompatible "
                    "with tasks that declare docker_image",
                    file=sys.stderr,
                )
                return 2
            if has_undeclared or not preflight_images:
                preflight_images.append(args.docker_image)
            image_available = True
            for image in preflight_images:
                drift, available = image_version_drift(image, harnesses, candidates)
                image_drift.extend(drift)
                if not available:
                    image_available = False
                    hint = f"docker build -t {image} obench/docker"
                    if not args.docker_fallback:
                        print(
                            f"Version preflight failed: cannot inspect Docker image "
                            f"{image!r}. Build it with: {hint}",
                            file=sys.stderr,
                        )
                        return 2
                    print(
                        f"WARN: cannot inspect Docker image {image!r}; "
                        f"falling back to the validated host lane. Build it with: {hint}",
                        file=sys.stderr,
                    )
                    # Do not let a later per-cell Docker retry bypass an inconclusive
                    # image gate. The host lane was validated above because fallback
                    # is enabled, so force this whole invocation onto that lane.
                    args.exec_mode = "local"
    except (OSError, VersionDriftError) as exc:
        print(f"Version preflight failed: {exc}", file=sys.stderr)
        return 2

    drift = host_drift or image_drift
    if (host_drift or image_drift) and not args.allow_version_drift:
        print(version_drift_refusal(
            host_drift, image_drift, args.docker_image), file=sys.stderr)
        return 2
    if host_drift or image_drift:
        print("WARN: version drift allowed; every emitted row will be marked", file=sys.stderr)

    transcripts_dir = args.transcripts_dir or default_transcripts_dir(args.results_path)
    results_stem = os.path.splitext(os.path.basename(args.results_path))[0]

    stall_timeout = args.stall_timeout if args.stall_timeout is not None else (
        int(os.environ.get("OPENBENCH_STALL_TIMEOUT", "0")) or None
    )
    if args.proxy and stall_timeout is None:
        stall_timeout = 600
    try:
        existing = set() if args.force else load_existing_run_ids(args.results_path)
    except ResultsLogError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # Probe each harness's version at most once per invocation (a version()
    # probe may spawn a subprocess), then stamp the cached value into every row.
    versions = {h: probe_version(h, args.adapters_dir, candidates.get(h)) for h in harnesses}

    if args.trial is not None and args.trial < 1:
        parser.error("--trial must be >= 1")
    trial_numbers = [args.trial] if args.trial is not None else range(1, args.trials + 1)

    proxy_ctx = None
    proxy_server = None
    if args.proxy:
        from . import proxy as counting_proxy
        ledger_parent = os.environ.get("OPENBENCH_PROXY_LEDGER_DIR") or tempfile.mkdtemp(
            prefix="openbench_proxy_", dir=os.environ.get("OPENBENCH_DOCKER_TMPDIR") or None)
        listen_host = "0.0.0.0" if args.exec_mode == "docker" else "127.0.0.1"
        subbridge_origin = "http://127.0.0.1:8317"
        if "grokbuild" in harnesses and args.model == "gpt-5.6":
            # Meter before CLIProxyAPI on a dedicated route, so mixed-harness
            # runs cannot redirect unrelated OpenAI-compatible cells.
            bridge_base = os.environ.get("CLIPROXYAPI_BASE_URL") or "http://127.0.0.1:8317/v1"
            from urllib.parse import urlsplit, urlunsplit
            parsed_bridge = urlsplit(bridge_base)
            if parsed_bridge.scheme not in {"http", "https"} or not parsed_bridge.netloc:
                parser.error("CLIPROXYAPI_BASE_URL must be an absolute HTTP(S) URL")
            if parsed_bridge.username is not None or parsed_bridge.password is not None:
                parser.error("CLIPROXYAPI_BASE_URL must not contain URL-embedded credentials")
            if parsed_bridge.query or parsed_bridge.fragment:
                parser.error("CLIPROXYAPI_BASE_URL must not contain a query or fragment")
            subbridge_origin = urlunsplit((parsed_bridge.scheme, parsed_bridge.netloc, "", "", ""))
        proxy_server, _thread = counting_proxy.start_in_thread(
            listen_host, 0, ledger_parent, subbridge_upstream=subbridge_origin,
            require_registered_tokens=args.exec_mode == "docker")
        port = proxy_server.server_address[1]
        proxy_ctx = {
            "ledger_dir": ledger_parent,
            "local_base_url": f"http://127.0.0.1:{port}",
            "docker_base_url": f"http://host.docker.internal:{port}",
            "_proxy_server": proxy_server,
        }
        proxy_names = {h: (candidates[h].proxy_adapter if h in candidates else h)
                       for h in harnesses}
        manifest_proxy = {
            h for h, candidate in candidates.items()
            if candidate_proxy_capable(candidate)
        }
        unsupported = sorted(
            h for h, base in proxy_names.items()
            if h not in manifest_proxy and base not in PROXY_HARNESSES
        )
        unsupported_cells = [
            h for h, base in proxy_names.items()
            if h not in manifest_proxy and base in PROXY_HARNESSES
            and not proxy_supported_for_cell(base, args.model)
        ]
        if unsupported:
            print("WARN --proxy does not wire these harnesses yet: " + ",".join(unsupported))
        if unsupported_cells:
            print("WARN --proxy does not wire these harness/model cells yet: "
                  + ",".join(f"{h}:{args.model}" for h in unsupported_cells))
        print(f"PROXY listening={proxy_ctx['local_base_url']} ledger_dir={ledger_parent}")

    ran = 0
    skipped = 0
    infra_streak = 0
    try:
        if args.preflight_smoke:
            try:
                smoke_task = select_preflight_task(args.tasks_dir)
            except TasksDirError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            smoke_harness = harnesses[0]
            smoke_candidate = candidates.get(smoke_harness)
            from .checker_timeout import effective_checker_timeout
            smoke_row = run_cell(
                smoke_harness, smoke_task, args.model, 0, args.timeout,
                args.tasks_dir, args.adapters_dir,
                effective_checker_timeout(smoke_task, args.tasks_dir, args.checker_timeout),
                exec_mode=args.exec_mode, docker_image=args.docker_image,
                docker_fallback=args.docker_fallback,
                harness_version=versions.get(smoke_harness),
                transcripts_dir=transcripts_dir, results_stem=results_stem,
                proxy_ctx=proxy_ctx,
                candidate=smoke_candidate,
                version_drift=bool(drift),
                stall_timeout=stall_timeout,
            )
            smoke_path = preflight_results_path(args.results_path)
            append_row(smoke_path, smoke_row)
            print(
                f"PREFLIGHT {smoke_row['run_id']} failure_class="
                f"{smoke_row.get('failure_class')} tokens={smoke_row.get('tokens')} "
                f"results={smoke_path}"
            )
            if is_near_zero_infra(smoke_row):
                message = preflight_refusal_message(smoke_row)
                if not args.allow_preflight_failure:
                    print(message, file=sys.stderr)
                    return 2
                print("WARN: " + message, file=sys.stderr)

        for harness in harnesses:
            for task in tasks:
                for trial in trial_numbers:
                    candidate = candidates.get(harness)
                    run_id = make_run_id(
                        harness, task, args.model, trial,
                        candidate.identity_digest if candidate is not None else None,
                    )
                    if run_id in existing:
                        skipped += 1
                        print(f"SKIP {run_id}")
                        continue
                    from .checker_timeout import effective_checker_timeout
                    row = run_cell(
                        harness, task, args.model, trial, args.timeout,
                        args.tasks_dir, args.adapters_dir,
                        effective_checker_timeout(task, args.tasks_dir, args.checker_timeout),
                        exec_mode=args.exec_mode, docker_image=args.docker_image,
                        docker_fallback=args.docker_fallback,
                        harness_version=versions.get(harness),
                        transcripts_dir=transcripts_dir, results_stem=results_stem,
                        proxy_ctx=proxy_ctx,
                        candidate=candidate,
                        version_drift=bool(drift),
                        stall_timeout=stall_timeout,
                    )
                    # Fail-closed on mixed lanes: a mid-run docker→local fallback
                    # must not land in the same results file as docker cells.
                    # (Whole-run preflight homogenization sets exec_mode=local.)
                    if (args.exec_mode == "docker"
                            and args.docker_fallback
                            and row.get("exec_mode") == "local"):
                        print(
                            f"FATAL: docker→local fallback on {run_id}; refusing "
                            "mixed exec_mode lanes (re-run with a working image, "
                            "or omit --docker-fallback for fail-closed docker).",
                            file=sys.stderr,
                        )
                        return 2
                    appended = append_row(
                        args.results_path, row, reject_duplicate=not args.force)
                    if not appended:
                        skipped += 1
                        existing.add(run_id)
                        print(f"SKIP-RACE {run_id}")
                        continue
                    existing.add(run_id)
                    ran += 1
                    status = "ok" if row["success"] else "fail"
                    print(f"RUN  {run_id} success={row['success']} score={row['score']} "
                          f"completed={row['completed']} checker_exit={row['checker_exit']} "
                          f"exec={row['exec_mode']} [{status}]")
                    if is_near_zero_infra(row):
                        infra_streak += 1
                        if (args.max_consecutive_infra
                                and infra_streak >= args.max_consecutive_infra):
                            print(circuit_breaker_message(infra_streak, row), file=sys.stderr)
                            return 2
                    else:
                        infra_streak = 0
    finally:
        if proxy_server is not None:
            proxy_server.shutdown()
            proxy_server.server_close()

    print(f"\nDone. ran={ran} skipped={skipped} results={args.results_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
