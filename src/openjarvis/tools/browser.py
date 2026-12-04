"""Browser automation tools — Playwright-based web interaction."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.security.browser_guard import (
    BrowserGuard,
    NicoBrowserError,
    validate_browser_url,
)
from openjarvis.tools._stubs import BaseTool, ToolSpec


class _BrowserSession:
    """Manages a shared Playwright browser session (lazy init)."""

    def __init__(self) -> None:
        self._playwright = None
        self._browser = None
        self._page = None
        self._guard: BrowserGuard | None = None
        self._admission: Any = None

    def _admit_browser(self) -> None:
        """Take the browser workload slot before Chromium is launched.

        Browser automation is a 1.5 GB process on a 16 GB host, so it is
        admitted as its own workload: it never starts while the user is talking
        and it never runs two sessions at once. A refusal is explicit and no
        browser process is started. Admission is best effort here -- a machine
        where the controller cannot be built (no config yet) keeps the previous
        behaviour instead of losing browser automation.
        """
        try:
            from openjarvis.core.config import load_config
            from openjarvis.nico.admission import (
                Workload,
                get_admission_controller,
            )
            from openjarvis.nico.profile import nico_active

            config = load_config()
            # Admission control is NICO's scheduler policy. Plain OpenJarvis
            # keeps its previous behaviour: the foundation has no NICO budgets
            # to respect.
            if not nico_active(config):
                return
            controller = get_admission_controller(config)
            decision = controller.begin(
                Workload.BROWSER, memory_gb=1.5, reason="browser automation"
            )
        except Exception:  # noqa: BLE001 - admission must not break the tool
            return
        if not decision.allowed:
            raise NicoBrowserError(
                "Browser automation deferred: "
                + (decision.deferred_reason or "the machine is busy")
                + ". No browser process was started; retry when it is free."
            )
        self._admission = controller

    def _ensure_browser(self) -> None:
        if self._page is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise ImportError(
                "playwright not installed. Install with: uv sync --extra browser"
            )
        self._admit_browser()
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=True)
        # The browser accepts download events so an approved tool can save one,
        # but BrowserGuard cancels every download unless a tool explicitly
        # opens the gate. A page cannot silently save a file to disk.
        self._page = self._browser.new_page(accept_downloads=True)
        self._guard = BrowserGuard().install(self._page)

    @property
    def page(self):
        self._ensure_browser()
        return self._page

    @property
    def guard(self) -> BrowserGuard | None:
        self._ensure_browser()
        return self._guard

    def set_downloads_allowed(self, allowed: bool) -> None:
        """Open or close the one-download gate on the active guard."""
        self._ensure_browser()
        if self._guard is not None:
            self._guard.allow_downloads = bool(allowed)

    def close(self) -> None:
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()
        self._playwright = self._browser = self._page = self._guard = None
        if self._admission is not None:
            self._admission.end("browser")
            self._admission = None


_session = _BrowserSession()


def _guard_report() -> dict[str, Any]:
    """Return the active browser guard's report without trusting mocks."""
    try:
        guard = getattr(_session, "guard", None)
        report = getattr(guard, "report", None)
        if not callable(report):
            return {}
        data = report()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _validate_output_path(raw: str) -> tuple[Path | None, str]:
    """Resolve a screenshot destination under the file policy.

    Screenshots are writes, so they obey ``security.allowed_dirs`` and the
    sensitive-file policy just like ``file_write``. System and credential
    directories are refused even when no allow-list is configured.
    """
    from openjarvis.security.file_policy import is_sensitive_file
    from openjarvis.tools._paths import resolve_allowed_dirs

    path = Path(raw).expanduser()
    try:
        allowed = [
            Path(item).expanduser().resolve() for item in resolve_allowed_dirs(None)
        ]
    except ValueError as exc:
        return None, f"invalid allowed_dirs policy: {exc}"

    if allowed and not path.is_absolute():
        path = allowed[0] / path
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        return None, f"cannot resolve path: {exc}"

    if is_sensitive_file(resolved):
        return None, f"{raw} is a sensitive file."
    if allowed and not any(
        resolved == root or resolved.is_relative_to(root) for root in allowed
    ):
        return None, f"{raw} is outside security.allowed_dirs."

    protected: list[Path] = []
    home = Path.home()
    for name in (".ssh", ".gnupg", ".openjarvis"):
        protected.append(home / name)
    for env_name in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(env_name)
        if value:
            protected.append(Path(value))
    protected.extend([Path("/etc"), Path("/boot"), Path("/dev")])
    if any(
        resolved == root.resolve() or resolved.is_relative_to(root.resolve())
        for root in protected
        if root.exists()
    ):
        return None, f"{raw} is in a protected system or credential directory."

    return resolved, ""


# ---------------------------------------------------------------------------
# Tool 1: BrowserNavigateTool
# ---------------------------------------------------------------------------


@ToolRegistry.register("browser_navigate")
class BrowserNavigateTool(BaseTool):
    """Navigate to a URL in the browser."""

    tool_id = "browser_navigate"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_navigate",
            description=(
                "Navigate to a URL in the browser."
                " Returns the page title and text content."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL to navigate to.",
                    },
                    "wait_for": {
                        "type": "string",
                        "description": (
                            "Wait condition: 'load', 'domcontentloaded',"
                            " or 'networkidle'. Default: 'load'."
                        ),
                    },
                },
                "required": ["url"],
            },
            category="browser",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        url = str(params.get("url", "") or "").strip()
        if not url:
            return ToolResult(
                tool_name="browser_navigate",
                content="No URL provided.",
                success=False,
            )

        wait_for = params.get("wait_for", "load")
        if wait_for not in ("load", "domcontentloaded", "networkidle"):
            wait_for = "load"

        # URL, credentials and SSRF policy — never skipped. The guard is also
        # installed on the page, so redirects and subresources are checked
        # independently of this initial navigation.
        try:
            url = validate_browser_url(url)
        except NicoBrowserError as exc:
            return ToolResult(
                tool_name="browser_navigate",
                content=f"Navigation blocked: {exc}",
                success=False,
            )

        try:
            page = _session.page
            response = page.goto(url, wait_until=wait_for)
            final_url = getattr(page, "url", "")
            if isinstance(final_url, str) and final_url:
                try:
                    validate_browser_url(final_url)
                except NicoBrowserError as exc:
                    return ToolResult(
                        tool_name="browser_navigate",
                        content=f"Navigation blocked after redirect: {exc}",
                        success=False,
                    )
            title = page.title()
            text_content = page.inner_text("body")
            if len(text_content) > 5000:
                text_content = text_content[:5000] + "\n\n[Content truncated]"

            status = response.status if response else None
            metadata: dict[str, Any] = {
                "url": url,
                "title": title,
                "status": status,
            }
            guard_report = _guard_report()
            if guard_report:
                metadata["browser_guard"] = guard_report
            return ToolResult(
                tool_name="browser_navigate",
                content=f"Title: {title}\n\n{text_content}",
                success=True,
                metadata=metadata,
            )
        except ImportError:
            return ToolResult(
                tool_name="browser_navigate",
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="browser_navigate",
                content=f"Navigation error: {exc}",
                success=False,
            )


# ---------------------------------------------------------------------------
# Tool 2: BrowserClickTool
# ---------------------------------------------------------------------------


@ToolRegistry.register("browser_click")
class BrowserClickTool(BaseTool):
    """Click an element on the page."""

    tool_id = "browser_click"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_click",
            description=(
                "Click an element on the current page. Pass the text you see"
                " on the element (button label, link title), a CSS selector,"
                " or a short description like 'first video result'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": (
                            "Visible text of the element, a CSS selector, or"
                            " a short description (e.g. 'first video result')."
                        ),
                    },
                    "by_text": {
                        "type": "boolean",
                        "description": (
                            "If true, click by text content"
                            " instead of CSS selector. Default: false."
                        ),
                    },
                    "target": {
                        "type": "string",
                        "description": "Alias for selector.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Alias for selector, for visible element text.",
                    },
                    "element": {
                        "type": "string",
                        "description": "Alias for selector.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Alias for selector.",
                    },
                },
                # Require one accepted spelling without forcing callers to
                # use ``selector`` when an advertised alias is supplied.
                "anyOf": [
                    {"required": ["selector"]},
                    {"required": ["target"]},
                    {"required": ["text"]},
                    {"required": ["element"]},
                    {"required": ["query"]},
                ],
            },
            category="browser",
        )

    _ORDINALS = {"first": 0, "second": 1, "third": 2, "fourth": 3, "last": -1}

    # Filler words stripped from natural-language descriptions before
    # keyword matching ("the first video result" -> "video"). Derive the
    # ordinal entries from the supported mapping so adding one cannot leave it
    # behind as a literal role-name keyword.
    _DESC_STOPWORDS = frozenset(
        "the a an top main big red blue green"
        " result results item element link button option entry row".split()
    ) | frozenset(_ORDINALS)

    def execute(self, **params: Any) -> ToolResult:
        # Models routinely name this param `target`, `text`, `element` or
        # `query` instead of `selector`; rejecting those costs the whole
        # workflow, so accept the common aliases.
        selector = str(
            params.get("selector")
            or params.get("target")
            or params.get("text")
            or params.get("element")
            or params.get("query")
            or ""
        ).strip()
        if not selector:
            return ToolResult(
                tool_name="browser_click",
                content=(
                    "No selector provided. Pass the visible text of the"
                    " element or a CSS selector."
                ),
                success=False,
            )

        by_text = params.get("by_text", False)

        try:
            page = _session.page
            strategy = self._resolve_and_click(page, selector, by_text)
            return ToolResult(
                tool_name="browser_click",
                content=f"Clicked element: {selector}",
                success=True,
                metadata={
                    "selector": selector,
                    "by_text": by_text,
                    "strategy": strategy,
                },
            )
        except NicoBrowserError as exc:
            return ToolResult(
                tool_name="browser_click",
                content=f"Click blocked: {exc}",
                success=False,
            )
        except ImportError:
            return ToolResult(
                tool_name="browser_click",
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="browser_click",
                content=f"Click error: {exc}",
                success=False,
            )

    def _resolve_and_click(self, page: Any, selector: str, by_text: bool) -> str:
        """Resolve *selector* through a strategy ladder and click it.

        LLMs pass anything from precise CSS to plain descriptions like
        "first video result". Strategies from most to least precise: CSS,
        exact text, fuzzy text, YouTube results video title, role-based
        keyword match. Existence is checked with ``count()`` (instant, no
        actionability wait) so bad strategies cost milliseconds; only a
        strategy that actually matched gets a real click timeout. Searches
        the main frame first, then child iframes (consent dialogs and ad
        overlays live there). Returns the name of the winning strategy;
        raises with a list of visible clickable elements when nothing
        matched, so the model can retry sensibly.
        """
        import re

        words = [w for w in re.split(r"\W+", selector.lower()) if w]
        ordinal = next((self._ORDINALS[w] for w in words if w in self._ORDINALS), None)

        def candidates(frame: Any) -> list:
            cands = []
            if not by_text:
                cands.append(("css", frame.locator(selector)))
            cands.append(("text-exact", frame.get_by_text(selector, exact=True)))
            cands.append(
                ("text-fuzzy", frame.get_by_text(re.compile(re.escape(selector), re.I)))
            )
            # YouTube search results: "first video result" must click a
            # video title, not the "Videos" filter chip — so this outranks
            # the generic role-based keyword match below.
            try:
                url = frame.url or ""
            except Exception:
                url = ""
            if "youtube." in url and ("video" in words or "result" in words):
                cands.append(("youtube-result", frame.locator("a#video-title")))
            keywords = [w for w in words if w not in self._DESC_STOPWORDS]
            if keywords:
                pat = re.compile(".*".join(re.escape(k) for k in keywords), re.I)
                for role in ("link", "button"):
                    cands.append((f"role-{role}", frame.get_by_role(role, name=pat)))
            return cands

        def actionable_matches(locator: Any) -> list[Any]:
            """Return click-ordered matches, excluding hidden or disabled ones."""
            count = locator.count()
            matches = []
            # A locator can match hidden mobile/desktop duplicates before the
            # visible control.  Build the actionable sequence first so an
            # ordinal such as "first" means the first element a user can
            # actually click, not the first raw DOM match.
            for index in range(count):
                match = locator.nth(index)
                try:
                    if not match.is_visible() or not match.is_enabled():
                        continue
                except Exception:
                    # The click remains the final Playwright actionability
                    # check, including stability and event-receivability.
                    pass
                matches.append(match)

            if ordinal is not None:
                index = len(matches) - 1 if ordinal == -1 else ordinal
                return [matches[index]] if 0 <= index < len(matches) else []
            return matches

        last_error: Exception | None = None
        for index, frame in enumerate(page.frames):
            for strategy, locator in candidates(frame):
                try:
                    matches = actionable_matches(locator)
                    if not matches:
                        continue
                except Exception:
                    continue  # e.g. selector isn't valid CSS — next rung
                for match in matches:
                    try:
                        self._check_form_action(match)
                        match.click(timeout=8000 if index == 0 else 4000)
                        return strategy
                    except NicoBrowserError:
                        raise
                    except Exception as exc:
                        last_error = exc
                        continue

        hint = ""
        try:
            texts = page.evaluate(
                """(limit) => Array.from(
                    document.querySelectorAll('a, button, [role=button], [role=link]')
                ).map(e => (e.innerText || e.getAttribute('aria-label') || '').trim())
                 .filter(t => t && t.length < 80)
                 .filter((t, i, arr) => arr.indexOf(t) === i)
                 .slice(0, limit)""",
                15,
            )
            if texts:
                hint = " Visible clickable elements: " + "; ".join(texts)
        except Exception:
            pass
        detail = f" Last error: {last_error}" if last_error else ""
        raise RuntimeError(
            f"No element matched '{selector}' in the main page or its"
            f" {len(page.frames) - 1} iframe(s).{hint}{detail}"
        )

    @staticmethod
    def _check_form_action(match: Any) -> None:
        """Block a submit control whose form action is not a safe web URL.

        The page-level request guard also catches this, but checking before the
        click gives the model a specific refusal instead of a mysterious
        navigation failure. Real Playwright elements return a string; mocks
        and non-form elements are left to the browser guard.
        """
        try:
            action = match.evaluate(
                "el => { const f = el.form; return f ? f.action : ''; }"
            )
        except Exception:
            return
        if isinstance(action, str) and action and not action.startswith("about:"):
            validate_browser_url(action)


# ---------------------------------------------------------------------------
# Tool 3: BrowserTypeTool
# ---------------------------------------------------------------------------


@ToolRegistry.register("browser_type")
class BrowserTypeTool(BaseTool):
    """Type text into a form field."""

    tool_id = "browser_type"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_type",
            description=(
                "Type text into a form field on the current page."
                " Can clear the field first or append to existing content."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector of the input field.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Text to type into the field.",
                    },
                    "clear": {
                        "type": "boolean",
                        "description": (
                            "If true, clear the field before typing. Default: true."
                        ),
                    },
                    "allow_secret": {
                        "type": "boolean",
                        "description": (
                            "Allow typing into a password field. Default: false. "
                            "File uploads are never allowed."
                        ),
                    },
                },
                "required": ["selector", "text"],
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        selector = params.get("selector", "")
        text = params.get("text", "")

        if not selector:
            return ToolResult(
                tool_name="browser_type",
                content="No selector provided.",
                success=False,
            )
        if not text:
            return ToolResult(
                tool_name="browser_type",
                content="No text provided.",
                success=False,
            )

        clear = params.get("clear", True)
        allow_secret = bool(params.get("allow_secret", False))

        try:
            page = _session.page
            field_info = None
            try:
                field_info = page.eval_on_selector(
                    selector,
                    "el => ({tag: (el.tagName || '').toLowerCase(), "
                    "type: (el.type || '').toLowerCase()})",
                )
            except Exception:
                # Let the actual fill/type action report an invalid selector.
                field_info = None
            if isinstance(field_info, dict):
                field_type = str(field_info.get("type", "")).lower()
                if field_type == "file":
                    return ToolResult(
                        tool_name="browser_type",
                        content=(
                            "Blocked: typing into a file-upload field is not allowed."
                        ),
                        success=False,
                    )
                if field_type == "password" and not allow_secret:
                    return ToolResult(
                        tool_name="browser_type",
                        content=("Blocked: password fields require allow_secret=true."),
                        success=False,
                    )

            if clear:
                page.fill(selector, text)
            else:
                page.type(selector, text)

            metadata: dict[str, Any] = {"selector": selector}
            if isinstance(field_info, dict) and field_info.get("type") == "password":
                metadata["secret_field"] = True
            return ToolResult(
                tool_name="browser_type",
                content=f"Typed text into: {selector}",
                success=True,
                metadata=metadata,
            )
        except ImportError:
            return ToolResult(
                tool_name="browser_type",
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="browser_type",
                content=f"Type error: {exc}",
                success=False,
            )


# ---------------------------------------------------------------------------
# Tool 4: BrowserScreenshotTool
# ---------------------------------------------------------------------------


@ToolRegistry.register("browser_screenshot")
class BrowserScreenshotTool(BaseTool):
    """Take a screenshot of the current page."""

    tool_id = "browser_screenshot"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_screenshot",
            description=(
                "Take a screenshot of the current browser page."
                " Returns the screenshot as base64-encoded data."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Optional file path to save the screenshot.",
                    },
                    "full_page": {
                        "type": "boolean",
                        "description": (
                            "If true, capture the full scrollable page. Default: false."
                        ),
                    },
                },
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        path = params.get("path")
        full_page = params.get("full_page", False)

        resolved_path = None
        if path:
            resolved_path, path_error = _validate_output_path(str(path))
            if path_error:
                return ToolResult(
                    tool_name="browser_screenshot",
                    content=f"Access denied: {path_error}",
                    success=False,
                )

        try:
            page = _session.page
            screenshot_bytes = page.screenshot(full_page=full_page)

            if resolved_path is not None:
                with open(resolved_path, "wb") as f:
                    f.write(screenshot_bytes)

            b64_data = base64.b64encode(screenshot_bytes).decode("utf-8")

            description = "Screenshot taken"
            if full_page:
                description += " (full page)"
            if path:
                description += f", saved to {path}"

            metadata: dict[str, Any] = {"screenshot_base64": b64_data}
            if resolved_path is not None:
                metadata["path"] = str(resolved_path)
            return ToolResult(
                tool_name="browser_screenshot",
                content=description,
                success=True,
                metadata=metadata,
            )
        except ImportError:
            return ToolResult(
                tool_name="browser_screenshot",
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="browser_screenshot",
                content=f"Screenshot error: {exc}",
                success=False,
            )


# ---------------------------------------------------------------------------
# Tool 5: BrowserExtractTool
# ---------------------------------------------------------------------------


@ToolRegistry.register("browser_extract")
class BrowserExtractTool(BaseTool):
    """Extract content from the current page."""

    tool_id = "browser_extract"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_extract",
            description=(
                "Extract content from the current browser page."
                " Supports extracting text, links, or tables."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": (
                            "CSS selector to extract from. Default: 'body'."
                        ),
                    },
                    "extract_type": {
                        "type": "string",
                        "description": (
                            "Type of extraction: 'text', 'links',"
                            " or 'tables'. Default: 'text'."
                        ),
                    },
                },
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        selector = params.get("selector", "body")
        extract_type = params.get("extract_type", "text")

        if extract_type not in ("text", "links", "tables"):
            return ToolResult(
                tool_name="browser_extract",
                content=(
                    f"Invalid extract_type: '{extract_type}'."
                    " Must be 'text', 'links', or 'tables'."
                ),
                success=False,
            )

        try:
            page = _session.page

            if extract_type == "text":
                content = page.inner_text(selector)
                if len(content) > 10000:
                    content = content[:10000] + "\n\n[Content truncated]"
                return ToolResult(
                    tool_name="browser_extract",
                    content=content,
                    success=True,
                    metadata={"selector": selector, "extract_type": extract_type},
                )

            elif extract_type == "links":
                links = page.eval_on_selector_all(
                    f"{selector} a[href]",
                    """elements => elements.map(el => ({
                        href: el.href,
                        text: el.innerText.trim()
                    }))""",
                )
                lines = []
                for link in links:
                    text = link.get("text", "")
                    href = link.get("href", "")
                    lines.append(f"- [{text}]({href})")
                content = "\n".join(lines) if lines else "No links found."
                if len(content) > 10000:
                    content = content[:10000] + "\n\n[Content truncated]"
                return ToolResult(
                    tool_name="browser_extract",
                    content=content,
                    success=True,
                    metadata={
                        "selector": selector,
                        "extract_type": extract_type,
                        "num_links": len(links),
                    },
                )

            else:  # tables
                tables_text = page.eval_on_selector_all(
                    f"{selector} table",
                    """elements => elements.map(el => el.innerText)""",
                )
                if tables_text:
                    content = "\n\n---\n\n".join(tables_text)
                else:
                    content = "No tables found."
                if len(content) > 10000:
                    content = content[:10000] + "\n\n[Content truncated]"
                return ToolResult(
                    tool_name="browser_extract",
                    content=content,
                    success=True,
                    metadata={
                        "selector": selector,
                        "extract_type": extract_type,
                        "num_tables": len(tables_text),
                    },
                )

        except ImportError:
            return ToolResult(
                tool_name="browser_extract",
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="browser_extract",
                content=f"Extract error: {exc}",
                success=False,
            )


_UPLOAD_EXTENSIONS = frozenset(
    {
        ".csv",
        ".docx",
        ".gif",
        ".jpeg",
        ".jpg",
        ".json",
        ".md",
        ".pdf",
        ".png",
        ".pptx",
        ".txt",
        ".webp",
        ".xlsx",
    }
)
_DOWNLOAD_EXTENSIONS = frozenset(
    {
        ".csv",
        ".docx",
        ".gif",
        ".htm",
        ".html",
        ".jpeg",
        ".jpg",
        ".json",
        ".md",
        ".pdf",
        ".png",
        ".pptx",
        ".txt",
        ".webp",
        ".xlsx",
        ".xml",
        ".zip",
    }
)
_MAX_TRANSFER_BYTES = 25 * 1024 * 1024


def _nico(config: Any = None) -> Any:
    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    return getattr(config, "nico", None)


def upload_domains(config: Any = None) -> list[str]:
    """Return the configured upload allow-list (empty denies every upload)."""
    raw = str(getattr(_nico(config), "browser_upload_domains", "") or "")
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


def host_allowed_for_upload(url: str, config: Any = None) -> bool:
    """Return whether *url*'s host is explicitly allowed for uploads."""
    from urllib.parse import urlparse

    host = (urlparse(str(url or "")).hostname or "").lower()
    if not host:
        return False
    for pattern in upload_domains(config):
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]) or host == pattern[2:]:
                return True
        elif host == pattern or host.endswith("." + pattern):
            return True
    return False


def validate_upload_path(raw: str) -> tuple[Path | None, str]:
    """Validate a local file before it is handed to a file input."""
    from openjarvis.security.file_policy import is_sensitive_file
    from openjarvis.tools._paths import resolve_allowed_dirs

    path = Path(str(raw or "")).expanduser()
    if not path.is_absolute():
        try:
            roots = [
                Path(item).expanduser().resolve() for item in resolve_allowed_dirs(None)
            ]
        except ValueError as exc:
            return None, f"invalid allowed_dirs policy: {exc}"
        if not roots:
            return None, "an upload needs an absolute path or security.allowed_dirs."
        path = roots[0] / path
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        return None, f"cannot resolve path: {exc}"
    if not resolved.is_file():
        return None, f"{raw} is not a file."
    try:
        roots = [
            Path(item).expanduser().resolve() for item in resolve_allowed_dirs(None)
        ]
    except ValueError as exc:
        return None, f"invalid allowed_dirs policy: {exc}"
    if roots and not any(
        resolved == root or resolved.is_relative_to(root) for root in roots
    ):
        return None, f"{raw} is outside security.allowed_dirs."
    if is_sensitive_file(resolved):
        return None, f"{raw} is a sensitive file."
    if resolved.suffix.lower() not in _UPLOAD_EXTENSIONS:
        return None, (
            f"{resolved.suffix or '(no extension)'} files may not be uploaded; "
            "only documents, images and plain data are allowed."
        )
    if resolved.stat().st_size > _MAX_TRANSFER_BYTES:
        return None, "Uploads are limited to 25 MB."
    return resolved, ""


def validate_download_destination(
    suggested_name: str,
    destination: str = "",
    config: Any = None,
) -> tuple[Path | None, str]:
    """Resolve and constrain where an approved download may be saved."""
    name = Path(str(suggested_name or "")).name
    if not name:
        return None, "the download did not report a file name."
    if Path(name).suffix.lower() not in _DOWNLOAD_EXTENSIONS:
        return None, (
            f"{Path(name).suffix or '(no extension)'} downloads are refused; "
            "executables, scripts and installers are never saved."
        )
    raw = str(destination or "").strip()
    configured = str(getattr(_nico(config), "browser_download_dir", "") or "").strip()
    if raw:
        resolved, reason = _validate_output_path(raw)
        if resolved is None:
            return None, reason
    elif configured:
        resolved, reason = _validate_output_path(str(Path(configured) / name))
        if resolved is None:
            return None, reason
    else:
        resolved, reason = _validate_output_path(name)
        if resolved is None:
            return None, (
                "no download directory is configured; set nico.browser_download_dir "
                f"or security.allowed_dirs ({reason})"
            )
    if resolved.exists():
        return None, f"{resolved} already exists; choose a new destination."
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved, ""


@ToolRegistry.register("browser_download")
class BrowserDownloadTool(BaseTool):
    """Download one file to an approved directory."""

    tool_id = "browser_download"
    is_local = False

    def __init__(self, config: Any = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Download one file by clicking a link (selector) or navigating "
                "to a URL. Saves into nico.browser_download_dir or "
                "security.allowed_dirs; refuses executables and scripts."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Direct download URL."},
                    "selector": {"type": "string", "description": "Link to click."},
                    "destination": {"type": "string", "description": "Save path."},
                },
                "required": [],
            },
            category="browser",
            timeout_seconds=120.0,
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        url = str(params.get("url", "") or "").strip()
        selector = str(params.get("selector", "") or "").strip()
        if not url and not selector:
            return ToolResult(
                tool_name=self.tool_id,
                content="Give a download URL or a link selector.",
                success=False,
            )
        try:
            page = _session.page
            _session.set_downloads_allowed(True)
            try:
                with page.expect_download(timeout=60_000) as info:
                    if url:
                        page.goto(url)
                    else:
                        page.click(selector)
                download = info.value
                name = str(getattr(download, "suggested_filename", "") or "")
                target, reason = validate_download_destination(
                    name,
                    str(params.get("destination", "") or ""),
                    self._config,
                )
                if target is None:
                    download.cancel()
                    return ToolResult(
                        tool_name=self.tool_id, content=reason, success=False
                    )
                download.save_as(str(target))
            finally:
                _session.set_downloads_allowed(False)
        except ImportError:
            return ToolResult(
                tool_name=self.tool_id,
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name=self.tool_id, content=f"Download error: {exc}", success=False
            )
        size = target.stat().st_size
        if size > _MAX_TRANSFER_BYTES:
            target.unlink(missing_ok=True)
            return ToolResult(
                tool_name=self.tool_id,
                content="The download exceeded the 25 MB limit and was removed.",
                success=False,
            )
        return ToolResult(
            tool_name=self.tool_id,
            content=str(target),
            success=True,
            metadata={"path": str(target), "bytes": size, "guard": _guard_report()},
        )


@ToolRegistry.register("browser_upload")
class BrowserUploadTool(BaseTool):
    """Upload one approved local file to an allow-listed site."""

    tool_id = "browser_upload"
    is_local = False

    def __init__(self, config: Any = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Attach one local file to a file input. The page host must be "
                "listed in nico.browser_upload_domains and the file must be a "
                "document or image inside security.allowed_dirs."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "File input selector.",
                    },
                    "path": {"type": "string", "description": "Local file path."},
                },
                "required": ["selector", "path"],
            },
            category="browser",
            timeout_seconds=120.0,
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        selector = str(params.get("selector", "") or "").strip()
        if not selector:
            return ToolResult(
                tool_name=self.tool_id,
                content="A file input selector is required.",
                success=False,
            )
        path, reason = validate_upload_path(str(params.get("path", "") or ""))
        if path is None:
            return ToolResult(tool_name=self.tool_id, content=reason, success=False)
        try:
            page = _session.page
            if not host_allowed_for_upload(page.url, self._config):
                return ToolResult(
                    tool_name=self.tool_id,
                    content=(
                        f"Uploads to {page.url} are not allowed. Add the host to "
                        "nico.browser_upload_domains first."
                    ),
                    success=False,
                )
            page.set_input_files(selector, str(path))
            attached = page.evaluate(
                "(sel) => { const el = document.querySelector(sel); "
                "return !!(el && el.files && el.files.length); }",
                selector,
            )
        except ImportError:
            return ToolResult(
                tool_name=self.tool_id,
                content=(
                    "playwright not installed. Install with: uv sync --extra browser"
                ),
                success=False,
            )
        except Exception as exc:
            return ToolResult(
                tool_name=self.tool_id, content=f"Upload error: {exc}", success=False
            )
        if not attached:
            return ToolResult(
                tool_name=self.tool_id,
                content="The file input did not accept the file.",
                success=False,
            )
        return ToolResult(
            tool_name=self.tool_id,
            content=f"Attached {path.name} ({path.stat().st_size} bytes)",
            success=True,
            metadata={"path": str(path), "selector": selector},
        )


__all__ = [
    "BrowserClickTool",
    "BrowserDownloadTool",
    "BrowserExtractTool",
    "BrowserNavigateTool",
    "BrowserScreenshotTool",
    "BrowserTypeTool",
    "BrowserUploadTool",
    "host_allowed_for_upload",
    "upload_domains",
    "validate_download_destination",
    "validate_upload_path",
]
