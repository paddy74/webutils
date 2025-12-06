from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger(__name__)

URLLike = str  # | "URL"


def _normalize_url(url: URLLike) -> str:
    """
    Normalize a URL-like object to a stripped string.

    :param url: URL-like object, typically a string or object implementing ``__str__``.
    :type url: URLLike
    :return: Normalized URL string, or an empty string if ``url`` is ``None``.
    :rtype: str
    """
    return str(url).strip() if url is not None else ""


def _is_valid_url(url: str) -> bool:
    """
    Check whether a URL is syntactically valid for HTTP/HTTPS.

    A URL is considered valid if:

    * The scheme is ``http`` or ``https``.
    * The URL has a non-empty network location (``netloc``).

    :param url: URL string to validate.
    :type url: str
    :return: ``True`` if the URL is valid, otherwise ``False``.
    :rtype: bool
    """
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _ensure_output_dir(
    output_dir: str | Path,
    strict: bool,
) -> Path | None:
    """
    Ensure that the output directory exists and is writable.

    The directory is created if it does not exist. Writability is checked using
    :func:`os.access` with ``os.W_OK``.

    Behavior depends on ``strict``:

    * ``strict=True``:
      - Any failure to resolve, create, or validate the directory results in an exception.
    * ``strict=False``:
      - Failures are logged and the function returns ``None``.

    :param output_dir: Directory path to create or validate.
    :type output_dir: Union[str, Path]
    :param strict: If ``True``, raise on errors; if ``False``, log and return ``None``.
    :type strict: bool
    :return: Resolved directory path if successful; otherwise ``None`` when ``strict`` is ``False``.
    :rtype: Path | None
    :raises ValueError: If the directory cannot be resolved and ``strict`` is ``True``.
    :raises OSError: If the directory cannot be created and ``strict`` is ``True``.
    :raises NotADirectoryError: If the path exists but is not a directory and ``strict`` is ``True``.
    :raises PermissionError: If the directory is not writable and ``strict`` is ``True``.
    """
    try:
        p = Path(output_dir).expanduser().resolve()
    except Exception as e:  # pragma: no cover - highly environment-specific
        logger.error("Could not resolve output directory %r: %s", output_dir, e)
        if strict:
            raise ValueError(f"Invalid directory path: {output_dir}") from e
        return None

    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.error("Failed to create directory %s: %s", p, e)
        if strict:
            raise OSError(f"Could not create directory: {p}") from e
        return None

    if not p.is_dir():
        logger.error("Path exists but is not a directory: %s", p)
        if strict:
            raise NotADirectoryError(f"Not a directory: {p}")
        return None

    if not os.access(p, os.W_OK):
        logger.error("Directory not writable: %s", p)
        if strict:
            raise PermissionError(f"Directory not writable: {p}")
        return None

    logger.debug("Output directory OK: %s", p)
    return p


def _guess_extension(url: str, content_type: str | None) -> str:
    """
    Guess a file extension from content type and URL.

    :param url: The URL being fetched.
    :type url: str
    :param content_type: The ``Content-Type`` header value, if available.
    :type content_type: str | None
    :return: A file extension starting with ``.``.
    :rtype: str
    """
    ctype = (content_type or "").lower()

    if "html" in ctype:
        return ".html"
    if ctype.startswith("text/"):
        return ".txt"

    # Fallback: use the path suffix, if any, otherwise ``.bin``.
    path = urlparse(url).path
    suffix = Path(path).suffix
    return suffix or ".bin"


async def _fetch_and_write(
    session: aiohttp.ClientSession,
    semaphore: asyncio.Semaphore,
    output_dir: Path,
    index: int,
    url: str,
    strict: bool,
) -> Path | None:
    """
    Fetch a URL using ``aiohttp`` and write the response body to a file.

    The file name is generated using the index as ``url_XXXX.ext`` where ``XXXX``
    is a zero-padded integer and ``ext`` is derived from the content type or URL.

    Behavior depends on ``strict``:

    * ``strict=True``:
      - HTTP errors (status >= 400), network failures, or write errors cause exceptions.
    * ``strict=False``:
      - Errors are logged and the function returns ``None``.

    :param session: Shared ``aiohttp`` client session.
    :type session: aiohttp.ClientSession
    :param semaphore: Concurrency limiter for outbound requests.
    :type semaphore: asyncio.Semaphore
    :param output_dir: Directory where the file will be written.
    :type output_dir: Path
    :param index: Sequential index used to generate the file name.
    :type index: int
    :param url: URL to fetch.
    :type url: str
    :param strict: If ``True``, propagate errors; if ``False``, log and return ``None``.
    :type strict: bool
    :return: Path to the written file, or ``None`` if processing failed and ``strict`` is ``False``.
    :rtype: Path | None
    :raises aiohttp.ClientError: For network-related issues when ``strict`` is ``True``.
    :raises OSError: If the file cannot be written and ``strict`` is ``True``.
    """
    async with semaphore:
        try:
            logger.debug("Fetching URL: %s", url)
            async with session.get(url) as resp:
                status = resp.status
                if status >= 400:
                    msg = f"HTTP {status} for URL: {url}"
                    logger.error(msg)
                    if strict:
                        raise aiohttp.ClientResponseError(
                            request_info=resp.request_info,
                            history=resp.history,
                            status=status,
                            message=msg,
                            headers=resp.headers,
                        )
                    return None

                data = await resp.read()
                ext = _guess_extension(url, resp.headers.get("Content-Type"))
        except Exception as e:
            logger.error("Error fetching %s: %s", url, e)
            if strict:
                raise
            return None

    filename = f"url_{index:04d}{ext}"
    file_path = output_dir / filename

    try:
        logger.debug("Writing response for %s -> %s", url, file_path)
        await asyncio.to_thread(file_path.write_bytes, data)
        return file_path
    except Exception as e:
        logger.error("Failed writing file for %s: %s", url, e)
        if strict:
            raise
        return None


async def scrape_and_store(  # noqa: C901
    urls: Iterable[URLLike],
    output_dir: str | Path,
    strict: bool = False,
    concurrency: int = 5,
) -> list[Path]:
    """
    Asynchronously fetch a collection of URLs and store their raw responses.

    This function performs the following high-level steps:

    #. Validate and prepare the output directory.
    #. Normalize and validate each URL.
    #. Fetch each valid URL using :mod:`aiohttp`, subject to a concurrency limit.
    #. Write the raw response body to a file in the output directory.

    The behavior is controlled by the ``strict`` parameter:

    * ``strict=False`` (default):

      * Invalid URLs are logged and skipped.
      * Directory-related failures are logged and cause an early return of an empty list.
      * HTTP/network failures are logged and skipped.
      * File write failures are logged and the corresponding result is omitted.
      * The function attempts to complete processing without raising exceptions
        for validation or I/O issues.

    * ``strict=True``:

      * Invalid URLs cause a :class:`ValueError` to be raised.
      * Directory-related failures raise :class:`ValueError`,
        :class:`OSError`, :class:`NotADirectoryError`, or :class:`PermissionError`.
      * HTTP errors and network failures raise :class:`aiohttp.ClientError` (or subclasses).
      * File write failures propagate the underlying exception.
      * The function fails fast when encountering invalid input or I/O problems.

    The ``concurrency`` parameter controls the maximum number of concurrent
    outbound HTTP requests performed via a semaphore.

    :param urls: Iterable of URL-like objects to process.
    :type urls: Iterable[URLLike]
    :param output_dir: Directory path where output files will be stored.
    :type output_dir: Union[str, Path]
    :param strict: Toggle between tolerant (``False``) and strict (``True``) behavior.
    :type strict: bool
    :param concurrency: Maximum number of concurrent HTTP requests.
    :type concurrency: int
    :return: List of paths to successfully written response files.
    :rtype: list[Path]
    :raises ValueError: If ``strict`` is ``True`` and no valid URLs are provided or a URL is invalid.
    :raises OSError: If ``strict`` is ``True`` and the directory cannot be created or written to.
    :raises NotADirectoryError: If ``strict`` is ``True`` and the path is not a directory.
    :raises PermissionError: If ``strict`` is ``True`` and the directory is not writable.
    :raises aiohttp.ClientError: For HTTP/network failures when ``strict`` is ``True``.
    :raises Exception: Any unexpected exceptions from underlying calls when ``strict`` is ``True``.
    """
    logger.info(
        "Starting scrape_and_store (strict=%s, concurrency=%d)", strict, concurrency
    )

    out_dir = _ensure_output_dir(output_dir, strict=strict)
    if out_dir is None:
        logger.error("Output directory unavailable; aborting scrape.")
        return []

    valid_urls: list[str] = []

    for raw in urls:
        url = _normalize_url(raw)
        if not url:
            msg = f"Skipping empty URL input: {raw!r}"
            logger.warning(msg)
            if strict:
                raise ValueError(msg)
            continue

        if not _is_valid_url(url):
            msg = f"Invalid URL: {url}"
            logger.warning(msg)
            if strict:
                raise ValueError(msg)
            continue

        valid_urls.append(url)

    if not valid_urls:
        logger.warning("No valid URLs found.")
        if strict:
            raise ValueError("No valid URLs were provided.")
        return []

    if concurrency < 1:
        msg = f"Concurrency must be >= 1, got {concurrency}"
        logger.error(msg)
        if strict:
            raise ValueError(msg)
        concurrency = 1

    semaphore = asyncio.Semaphore(concurrency)
    timeout = aiohttp.ClientTimeout(total=30)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        tasks = [
            _fetch_and_write(
                session=session,
                semaphore=semaphore,
                output_dir=out_dir,
                index=i,
                url=url,
                strict=strict,
            )
            for i, url in enumerate(valid_urls, start=1)
        ]

        logger.info("Processing %d valid URLs", len(tasks))
        results = await asyncio.gather(*tasks)

    written = [p for p in results if p is not None]

    logger.info("Finished scrape_and_store; wrote %d files", len(written))

    return written
