"""Run many prompts through Anthropic's Message Batches API, at half the normal price.

A batch is asynchronous: most finish within an hour, and one that has not finished after
24 hours expires. Use it for work that nobody is waiting for.

- ``batch_branch(bot, prompts)`` is ``par_branch`` through a batch: one branch per prompt.
- ``submit_batch(requests)`` returns a ``BatchJob`` straight away. Save it to a file, and
  collect the results later, from another process if you like.

Anthropic bots only.

Example:
    >>> from bots.flows.batch import BatchJob, BatchRequest, submit_batch
    >>> job = submit_batch([BatchRequest(bot, f"Summarize:\\n{text}") for text in texts])
    >>> job.save("summaries.json")
    >>> # Later, perhaps after a restart:
    >>> for result in BatchJob.load("summaries.json").wait().results():
    ...     print(result.custom_id, result.error or result.text)
"""

import copy
import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

import anthropic

from bots.flows.functional_prompts import (
    Prompt,
    Response,
    ResponseNode,
    _call_branch_callback,
    _cleanup_temp_copy,
    _load_temp_copy,
    _save_temp_copy,
)
from bots.foundation.anthropic_bots import AnthropicBot, AnthropicMailbox, _is_transient_api_error, _usage_cost

logger = logging.getLogger(__name__)

__all__ = ["BatchJob", "BatchRequest", "BatchResult", "BatchSubmitError", "batch_branch", "submit_batch"]

# The API's limits for one batch. Larger submissions are split over several batches.
MAX_BATCH_REQUESTS = 100_000
MAX_BATCH_BYTES = 256_000_000

_CUSTOM_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_COUNT_KEYS = ("processing", "succeeded", "errored", "canceled", "expired")
_MAX_ATTEMPTS = 5  # for one submission or one results download
_MAX_FAILED_POLLS = 10  # in a row, before wait() gives up
_MIN_STATUS_TIMEOUT = 1.0  # seconds a status check gets when wait()'s own timeout is nearly up
_JOB_FILE_VERSION = 1

T = TypeVar("T")


@dataclass
class BatchRequest:
    """One prompt for one bot. The bot is read, never changed.

    Attributes:
        bot: Supplies the model, system message, tools, settings and conversation so far
        prompt: The user message to add to that conversation
        custom_id: Unique name, 1 to 64 letters, digits, "_" or "-"; generated when None
        cache_prefix: Text sent before the prompt in the same message, ending in a 1-hour
            cache breakpoint. Requests with the same bot setup and prefix can then share
            the cached text. Cache hits in a batch are best effort, and a 1-hour cache write
            costs twice the input price, so it pays off from the second read. An explicit
            prefix is cached even if the bot has ``cache="off"``.
    """

    bot: AnthropicBot
    prompt: str
    custom_id: Optional[str] = None
    cache_prefix: Optional[str] = None


@dataclass
class BatchResult:
    """What came back for one request.

    Attributes:
        custom_id: The request's custom_id
        text: The reply's text, or None if the request did not succeed. Empty if the reply
            holds only tool calls.
        error: None if it succeeded, else "errored: ...", "expired", "canceled" or "missing"
        stop_reason: Why the model stopped, for example "end_turn" or "max_tokens"
        usage: input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens
        cost: Dollars, with the batch discount and cache prices applied (0 if it failed:
            the API does not bill those)
        tool_calls: The tools the model asked for, as {"id", "name", "input"}. They have not
            been run; batch_branch runs them.
        message: The API's Message object, or None
    """

    custom_id: str
    text: Optional[str] = None
    error: Optional[str] = None
    stop_reason: Optional[str] = None
    usage: Dict[str, int] = field(default_factory=dict)
    cost: float = 0.0
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    message: Any = field(default=None, repr=False)


class BatchSubmitError(RuntimeError):
    """Submitting failed after some batches were already accepted.

    Attributes:
        job: A BatchJob for the batches that were accepted. They are running and will be
            billed: collect or cancel them.
    """

    def __init__(self, message: str, job: "BatchJob"):
        super().__init__(message)
        self.job = job


class BatchJob:
    """One submission: its batches, and which request went into which batch."""

    def __init__(self, entries: List[Dict[str, str]], api_key: Optional[str] = None):
        """Create a job from its request entries; use submit_batch() or load() instead.

        Args:
            entries: One {"custom_id", "model", "batch_id"} per request, in request order
            api_key: Anthropic API key (default: the ANTHROPIC_API_KEY environment variable)
        """
        self._entries = entries
        self._api_key = api_key
        self._client: Any = None
        self._ended: Dict[str, Dict[str, int]] = {}
        self._results: Optional[List[BatchResult]] = None

    @property
    def batch_ids(self) -> List[str]:
        """The API's batch IDs, more than one if the submission was split."""
        return list(dict.fromkeys(entry["batch_id"] for entry in self._entries))

    def save(self, path: str) -> None:
        """Write the job to a JSON file, so that load() can resume it. The API key is not saved."""
        temp_path = f"{path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump({"version": _JOB_FILE_VERSION, "requests": self._entries}, f, indent=1)
        os.replace(temp_path, path)

    @classmethod
    def load(cls, path: str, api_key: Optional[str] = None) -> "BatchJob":
        """Read a job written by save().

        Args:
            path: The file to read
            api_key: Anthropic API key (default: the ANTHROPIC_API_KEY environment variable).
                It must belong to the workspace that submitted the job.
        """
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") != _JOB_FILE_VERSION:
            raise ValueError(f"{path} is not a batch job file this version can read")
        return cls(data["requests"], api_key=api_key)

    def status(self) -> Dict[str, Any]:
        """Ask the API how far the job is.

        Returns:
            Dict[str, Any]: "processing", "succeeded", "errored", "canceled" and "expired"
                request counts over all batches, and "done", True once every batch has ended.
                The API keeps all counts except "processing" at zero until a batch ends.
        """
        return self._status()

    def _status(self, deadline: Optional[float] = None) -> Dict[str, Any]:
        """status(), with each request cut off at deadline (a time.monotonic() value) if given."""
        totals: Dict[str, Any] = dict.fromkeys(_COUNT_KEYS, 0)
        for batch_id in self.batch_ids:
            counts = self._ended.get(batch_id)
            if counts is None:
                client = self._get_client()
                if deadline is not None:
                    remaining = max(deadline - time.monotonic(), _MIN_STATUS_TIMEOUT)
                    client = client.with_options(max_retries=0, timeout=remaining)
                batch = client.messages.batches.retrieve(batch_id)
                counts = {key: getattr(batch.request_counts, key) for key in _COUNT_KEYS}
                if batch.processing_status == "ended":
                    self._ended[batch_id] = counts
            for key in _COUNT_KEYS:
                totals[key] += counts[key]
        totals["done"] = len(self._ended) == len(self.batch_ids)
        return totals

    def wait(self, poll: float = 30.0, timeout: Optional[float] = None) -> "BatchJob":
        """Block until every batch has ended. Returns this job, so results() can follow.

        Args:
            poll: Seconds between status checks
            timeout: Give up after this many seconds (default: None, wait until the API ends
                the batches, 24 hours at most). The status is always checked at least once,
                so 0 means "check now".

        Raises:
            TimeoutError: If timeout passes first. The batches keep running.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        failures = 0
        while True:
            try:
                if self._status(deadline)["done"]:
                    return self
                failures = 0
            except Exception as e:
                failures += 1
                if not _is_transient(e) or failures >= _MAX_FAILED_POLLS:
                    raise
                logger.warning("Batch status check failed, will try again: %s", e)
            delay = poll
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Batches still running after {timeout}s: {', '.join(self.batch_ids)}")
                delay = min(poll, remaining)
            time.sleep(delay)

    def results(self) -> List[BatchResult]:
        """Download the results, one per request, in request order. Failures are included.

        The API keeps results for 29 days after submission. Reading them does not add to the
        bots' metrics, because a job can be read again in another process; use each result's
        usage and cost.

        Raises:
            RuntimeError: If a batch is still running; call wait() first.
        """
        if self._results is None:
            if not self.status()["done"]:
                raise RuntimeError("The job is still running; call wait() before results()")
            answers: Dict[str, Any] = {}
            for batch_id in self.batch_ids:
                answers.update(_retry(lambda: self._download(batch_id), "Batch results download"))
            self._results = [_to_result(entry, answers.get(entry["custom_id"])) for entry in self._entries]
        return list(self._results)

    def cancel(self) -> None:
        """Ask the API to stop every batch that is still running.

        Requests that already finished keep their results and are billed. Cancelling takes a
        moment: call wait() before results().
        """
        self.status()
        for batch_id in self.batch_ids:
            if batch_id not in self._ended:
                self._get_client().messages.batches.cancel(batch_id)

    def _download(self, batch_id: str) -> Dict[str, Any]:
        """Results of one batch by custom_id; the API returns them in any order."""
        return {item.custom_id: item.result for item in self._get_client().messages.batches.results(batch_id)}

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = _make_client(self._api_key)
        return self._client


def submit_batch(requests: List[BatchRequest], api_key: Optional[str] = None) -> BatchJob:
    """Send requests to the Message Batches API and return without waiting for the replies.

    Each request's body is the one the bot would send itself. More than 100,000 requests or
    256 MB are split over several batches. Everything is checked and built before the first
    batch is sent.

    Args:
        requests: What to send. The bots are not changed, and may be used again at once.
        api_key: Anthropic API key (default: the bots' own key, then ANTHROPIC_API_KEY)

    Returns:
        BatchJob: Save it if the results matter: without the batch IDs you can't collect them

    Raises:
        ValueError: For an empty list, an empty prompt, a bad or repeated custom_id, bots with
            different API keys, or one request over 256 MB
        TypeError: If a bot is not an AnthropicBot
        BatchSubmitError: If a later batch of a split submission fails
    """
    if not requests:
        raise ValueError("No requests to submit")
    custom_ids = _assign_custom_ids(requests)
    api_key = api_key or _shared_api_key(requests)
    client = _make_client(api_key)
    items = [{"custom_id": custom_id, "params": _build_params(request)} for custom_id, request in zip(custom_ids, requests)]

    entries: List[Dict[str, str]] = []
    for chunk in _split(items):
        try:
            batch = _create_batch(client, chunk)
        except Exception as e:
            if not entries:
                raise
            job = BatchJob(entries, api_key=api_key)
            raise BatchSubmitError(
                f"Submitting failed after {len(entries)} of {len(items)} requests. Already running: "
                f"{', '.join(job.batch_ids)} ({e})",
                job,
            ) from e
        except BaseException as e:
            job = BatchJob(entries, api_key=api_key)
            _attach_job(e, job)
            logger.error(
                "Batch submission interrupted. Already running: %s. The batch being sent may exist too.",
                ", ".join(job.batch_ids) or "none",
            )
            raise
        logger.info("Submitted batch %s with %d requests", batch.id, len(chunk))
        entries.extend(
            {"custom_id": item["custom_id"], "model": item["params"]["model"], "batch_id": batch.id} for item in chunk
        )
    return BatchJob(entries, api_key=api_key)


def batch_branch(
    bot: AnthropicBot,
    prompts: List[Prompt],
    callback: Optional[Callable[[List[Response], List[ResponseNode]], None]] = None,
    poll: float = 30.0,
    timeout: Optional[float] = None,
) -> Tuple[List[Response], List[ResponseNode]]:
    """Branch once per prompt, like par_branch, through one batch at half the price.

    Blocks until the batch ends, usually within an hour. Each reply is then added to the
    bot's conversation tree. Tool calls in a reply are run at that point, one branch after
    another, and their results are stored on the branch, as par_branch does. The results are
    not sent back to the model: respond from the returned node to continue a branch.

    The bot's callbacks fire while the replies are added, not while the batch runs, and its
    metrics record the batch price.

    Args:
        bot: The bot to branch from
        prompts: One prompt per branch
        callback: Called as callback([response], [node]) after each branch that succeeded
        poll: Seconds between status checks
        timeout: Give up after this many seconds (default: None, wait until the batch ends)

    Returns:
        Tuple[List[Response], List[ResponseNode]]: Responses and response nodes, one per
            prompt. A branch that failed is None in both lists.

    Raises:
        TimeoutError: If timeout passes first. This and any other exception raised after the
            batch was accepted, Ctrl+C included, carries the BatchJob as its ``job``
            attribute: save it, wait on it or cancel it, because the batch is still billed.

    Example:
        >>> responses, nodes = batch_branch(bot, ["Review a.py", "Review b.py"], poll=60)
    """
    if not prompts:
        return [], []
    original_autosave = bot.autosave
    original_filename = getattr(bot, "filename", None)
    original_conversation = bot.conversation
    bot.autosave = False
    temp_file = None
    responses: List[Any] = [None] * len(prompts)
    nodes: List[Any] = [None] * len(prompts)
    try:
        temp_file = _save_temp_copy(bot)
        job = submit_batch([BatchRequest(bot, prompt) for prompt in prompts])
        try:
            results = job.wait(poll=poll, timeout=timeout).results()
        except BaseException as e:
            _attach_job(e, job)
            logger.warning("batch_branch stopped waiting; still running or uncollected: %s", ", ".join(job.batch_ids))
            raise
        for index, (prompt, result) in enumerate(zip(prompts, results)):
            try:
                branch_bot = _load_temp_copy(temp_file, bot)
                branch_bot.api_key = bot.api_key
                mailbox = branch_bot.mailbox = _BatchReplyMailbox(result)
                response = branch_bot.respond(prompt)
            except Exception:
                logger.exception("batch_branch: branch %d failed", index)
                continue
            # Not branch_bot.conversation: a tool that made the bot respond has moved it on.
            prompt_node = mailbox.prompt_node
            node = prompt_node.replies[0] if prompt_node.replies else branch_bot.conversation
            prompt_node.parent = original_conversation
            original_conversation.replies.append(prompt_node)
            responses[index], nodes[index] = response, node
            if callback:
                try:
                    _call_branch_callback(callback, branch_bot, [response], [node])
                except Exception:
                    logger.warning("batch_branch: callback failed", exc_info=True)
    finally:
        _cleanup_temp_copy(bot, temp_file, original_filename, original_autosave)
    return responses, nodes


class _BatchReplyMailbox(AnthropicMailbox):
    """Answers a bot's next message with a batch result, then gives it a normal mailbox again."""

    def __init__(self, result: BatchResult):
        super().__init__()
        self._result = result
        self.prompt_node: Any = None  # the node holding the batch prompt, once it is "sent"

    def send_message(self, bot: AnthropicBot, *args: Any, **kwargs: Any) -> Any:
        # Before anything else: a tool in this reply may copy the bot or make it respond.
        bot.mailbox = AnthropicMailbox()
        self.prompt_node = bot.conversation
        if self._result.error is not None:
            raise RuntimeError(f"Batch request {self._result.error}")
        self._record_usage(bot, self._result.message, is_batch=True)
        # process_response may edit the content list; leave the result as it was.
        return copy.deepcopy(self._result.message)


def _attach_job(error: BaseException, job: BatchJob) -> None:
    """Set error.job, so that whoever catches it can still collect or cancel the batches."""
    try:
        error.job = job  # type: ignore[attr-defined]
    except AttributeError:  # an exception class with __slots__
        pass


def _assign_custom_ids(requests: List[BatchRequest]) -> List[str]:
    """The custom_id for each request, generated where it is None, after checking them all."""
    given = [request.custom_id for request in requests if request.custom_id is not None]
    for custom_id in given:
        if not _CUSTOM_ID.fullmatch(custom_id):
            raise ValueError(f"custom_id must be 1 to 64 letters, digits, '_' or '-', not {custom_id!r}")
    repeated = [custom_id for custom_id, count in Counter(given).items() if count > 1]
    if repeated:
        raise ValueError(f"custom_id must be unique; repeated: {', '.join(repeated[:5])}")
    taken = set(given)
    custom_ids = []
    for index, request in enumerate(requests):
        custom_id = request.custom_id
        if custom_id is None:
            custom_id = f"request-{index}"
            suffix = 0
            while custom_id in taken:
                suffix += 1
                custom_id = f"request-{index}-{suffix}"
            taken.add(custom_id)
        custom_ids.append(custom_id)
    return custom_ids


def _shared_api_key(requests: List[BatchRequest]) -> Optional[str]:
    """The one API key the bots would use, or None. A batch belongs to a single key's workspace."""
    default = os.getenv("ANTHROPIC_API_KEY")
    keys = {key for key in (getattr(request.bot, "api_key", None) or default for request in requests) if key}
    if len(keys) > 1:
        raise ValueError("The bots have different API keys; pass api_key to say which one to use")
    return keys.pop() if keys else None


def _build_params(request: BatchRequest) -> Dict[str, Any]:
    """The body the bot would send for this prompt, leaving its conversation as it was."""
    bot = request.bot
    if not isinstance(bot, AnthropicBot):
        raise TypeError(f"Batches need an AnthropicBot, not {type(bot).__name__}")
    if not request.prompt or not request.prompt.strip():
        raise ValueError("A batch prompt must contain text")
    parent = bot.conversation
    pending = list(parent.pending_results)
    # _add_reply also moves pending tool results onto the prompt, which the API needs there.
    node = parent._add_reply(content=request.prompt, role="user")
    parent.replies.pop()
    parent.pending_results = pending
    params = bot.mailbox.build_request(bot, conversation=node, cache_prefix=request.cache_prefix)
    if "tools" in params:
        # The bot's own list, which the next request may mark differently.
        params["tools"] = copy.deepcopy(params["tools"])
    return params


def _split(items: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Group items into batches within the API's limits, keeping their order."""
    chunks: List[List[Dict[str, Any]]] = [[]]
    chunk_bytes = 0
    for item in items:
        # json.dumps escapes non-ASCII text, so this is never below the size actually sent.
        size = len(json.dumps(item)) + 1
        if size + 100 > MAX_BATCH_BYTES:
            raise ValueError(f"Request {item['custom_id']} is {size:,} bytes, over the limit for a batch")
        if chunks[-1] and (len(chunks[-1]) >= MAX_BATCH_REQUESTS or chunk_bytes + size + 100 > MAX_BATCH_BYTES):
            chunks.append([])
            chunk_bytes = 0
        chunks[-1].append(item)
        chunk_bytes += size
    return chunks


def _create_batch(client: Any, chunk: List[Dict[str, Any]]) -> Any:
    """Create one batch, retrying only when the API clearly turned the request away.

    After a timeout, a dropped connection or a 500 the batch may exist, and sending it again
    could pay for it twice, so those are raised. The SDK's own retries are turned off here
    for the same reason.
    """
    try:
        return _retry(
            lambda: client.with_options(max_retries=0).messages.batches.create(requests=chunk),
            "Batch submission",
            lambda e: getattr(e, "status_code", None) in (429, 503, 529),
        )
    except (anthropic.APIConnectionError, anthropic.InternalServerError):
        logger.error("Batch submission failed; it may still have been created. Check the Console before trying again.")
        raise


def _retry(call: Callable[[], T], what: str, should_retry: Optional[Callable[[Exception], bool]] = None) -> T:
    """Run call, trying again with growing delays while should_retry(error) holds."""
    should_retry = should_retry or _is_transient
    for attempt in range(_MAX_ATTEMPTS):
        try:
            return call()
        except Exception as e:
            if attempt == _MAX_ATTEMPTS - 1 or not should_retry(e):
                raise
            logger.warning("%s failed, trying again: %s", what, e)
            time.sleep(2.0**attempt)
    raise AssertionError("unreachable")


def _is_transient(error: Exception) -> bool:
    """Transient API errors, plus a connection lost while results are streaming.

    The SDK does not wrap the latter: it surfaces as its HTTP library's own error.
    """
    http_library_error = type(error).__module__.split(".")[0] in ("httpx", "httpx2", "httpcore", "httpcore2")
    return http_library_error or _is_transient_api_error(error)


def _make_client(api_key: Optional[str]) -> Any:
    api_key = api_key or os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("Anthropic API key not found. Set up 'ANTHROPIC_API_KEY' environment variable.")
    return anthropic.Anthropic(api_key=api_key, timeout=600.0)


def _to_result(entry: Dict[str, str], outcome: Any) -> BatchResult:
    """Turn the API's result for one request into a BatchResult."""
    custom_id = entry["custom_id"]
    if outcome is None:
        return BatchResult(custom_id, error="missing")
    if outcome.type == "errored":
        detail = getattr(outcome.error, "error", outcome.error)
        return BatchResult(custom_id, error=f"errored: {detail.type}: {detail.message}")
    if outcome.type != "succeeded":
        return BatchResult(custom_id, error=outcome.type)
    message = outcome.message
    usage = message.usage
    return BatchResult(
        custom_id,
        text="".join(block.text for block in message.content if block.type == "text" and block.text),
        stop_reason=message.stop_reason,
        usage={
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens or 0,
            "cache_read_input_tokens": usage.cache_read_input_tokens or 0,
        },
        cost=_usage_cost(entry["model"], usage, is_batch=True),
        tool_calls=[
            {"id": block.id, "name": block.name, "input": block.input} for block in message.content if block.type == "tool_use"
        ],
        message=message,
    )
