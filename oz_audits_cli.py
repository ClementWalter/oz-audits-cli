#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "browser-cookie3==0.20.1",
#     "click==8.5.0",
#     "playwright==1.64.1",
#     "rich==15.0.0",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""CLI to read OpenZeppelin audit reports using browser cookies for auth.

Uses installed Google Chrome through Playwright to render the audit site
with session cookies imported from Chrome or supplied through stdin.
"""

import json
import logging
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

import click
from playwright.sync_api import Error as PlaywrightError, sync_playwright
from rich.console import Console
from rich.table import Table

logger = logging.getLogger(__name__)

BASE_URL = "https://audits.openzeppelin.com"
CONFIG_DIR = Path.home() / ".config" / "oz-audits"
CONFIG_FILE = CONFIG_DIR / "config.json"

VAULT_DOCUMENT = "oz-audits config.json"
# Status and prompts go to stderr; stdout carries data only.
console = Console(stderr=True)
out = Console()


# -- Config management --------------------------------------------------------


def load_config() -> dict:
    """Prefer vault credentials, retaining local configuration during outages."""
    config = vault_config()
    if config:
        return config
    if not CONFIG_FILE.exists():
        return {}
    return json.loads(CONFIG_FILE.read_text())


def broker_helper() -> str:
    """Path of the `claudine-secret` vault broker, which most installs do not have."""
    return shutil.which("claudine-secret") or str(Path.home() / ".local/bin/claudine-secret")


def auth_broker(operation: str, config: dict | None = None) -> dict:
    """Use the shared vault broker without exposing credentials in arguments."""
    import subprocess

    helper = broker_helper()
    args = [helper, "auth", operation, "oz-audits"]
    if operation == "status":
        args.append("--json")
    try:
        result = subprocess.run(
            args, input=json.dumps(config) if config is not None else None,
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode not in (0, 3) or not result.stdout.strip():
            return {}
        payload = json.loads(result.stdout)
        if operation == "load" and result.returncode != 0:
            return {}
        return payload if isinstance(payload, dict) else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def vault_config() -> dict:
    """Prefer pending credentials and 1Password through the shared broker."""
    # A login made while the broker was absent must not revert to stale vault data.
    if CONFIG_FILE.with_suffix(".pending").exists() and CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text())
    return auth_broker("load")


def save_config(config: dict) -> None:
    """Keep a protected working copy and sync successful login credentials."""
    import tempfile

    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    marker = CONFIG_FILE.with_suffix(".pending")
    marker.touch(mode=0o600)
    # Atomic replacement prevents truncated credentials after a crash.
    descriptor, temporary = tempfile.mkstemp(prefix=".auth-", dir=CONFIG_FILE.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(json.dumps(config, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, CONFIG_FILE)
    finally:
        Path(temporary).unlink(missing_ok=True)
    metadata = auth_broker("save", config)
    if metadata.get("source") == "vault" and not metadata.get("pending"):
        marker.unlink(missing_ok=True)
    elif Path(broker_helper()).exists():
        logging.getLogger(__name__).warning("Login saved locally; 1Password synchronization is pending.")



def _parse_cookie_header(cookie_str: str) -> list[dict]:
    """Convert a raw Cookie header string into Playwright cookie dicts.

    Playwright needs structured cookies with name, value, domain, path.
    Cookies prefixed with __Secure- or __Host- require the secure flag.
    """
    cookies = []
    for pair in cookie_str.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        name, _, value = pair.partition("=")
        name = name.strip()
        cookie = {
            "name": name,
            "value": value.strip(),
            "domain": "audits.openzeppelin.com",
            "path": "/",
        }
        # Secure-prefixed cookies require the secure flag per spec
        if name.startswith("__Secure-") or name.startswith("__Host-"):
            cookie["secure"] = True
        cookies.append(cookie)
    return cookies


# -- Browser helpers ----------------------------------------------------------


# Linux Chrome packages put these launchers on PATH; the binary need not live at /opt/google/chrome.
LINUX_CHROME_NAMES = ("google-chrome", "google-chrome-stable")
CHROME_INSTALL_HINTS = {
    "linux": (
        "Install Google Chrome (Debian/Ubuntu: 'wget https://dl.google.com/linux/direct/"
        "google-chrome-stable_current_amd64.deb && sudo apt install -y ./google-chrome-stable_current_amd64.deb'), "
        "check 'google-chrome --version', then retry. It runs headless: no display is needed."
    ),
    "darwin": "Install Google Chrome from https://www.google.com/chrome into /Applications, then retry.",
}


def _chrome_launch_options() -> dict:
    """Headless installed Chrome: Playwright's `chrome` channel, or on Linux the `google-chrome` on PATH."""
    options = {"channel": "chrome", "headless": True}
    if sys.platform.startswith("linux"):
        executable = next(filter(None, map(shutil.which, LINUX_CHROME_NAMES)), None)
        if executable:
            options = {"executable_path": executable, "headless": True}
    return options


def _chrome_install_hint() -> str:
    """The install step for this platform's Chrome."""
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    return CHROME_INSTALL_HINTS.get(platform, "Install Google Chrome, then retry.")


def _launch_browser(playwright):
    """Use installed Chrome independently of Playwright's browser cache."""
    logger.info("Launching Chrome…")
    options = _chrome_launch_options()
    logger.debug("Chrome launch options: %s", options)
    try:
        return playwright.chromium.launch(**options)
    except PlaywrightError as exc:
        logger.debug("Chrome launch failed", exc_info=True)
        raise click.ClickException(
            f"Could not launch Google Chrome. {_chrome_install_hint()} Use --verbose for browser diagnostics."
        ) from exc


SESSION_EXPIRED_MESSAGE = (
    "Session expired: the audit site rejected the stored credentials. "
    "Sign in again at https://audits.openzeppelin.com in Google Chrome (or Dia), then retry. "
    "In a terminal: run 'oz-audits login --browser chrome' (or dia), then re-run this command."
)
SIGN_IN_MESSAGE = (
    "Not signed in to OpenZeppelin Audits. Sign in at https://audits.openzeppelin.com in Google Chrome "
    "(or Dia) on this computer, then retry: the session is read from the browser. If macOS asks to allow "
    "access to \"Chrome Safe Storage\" (or \"Dia Safe Storage\"), click Always Allow. "
    "In a terminal: 'oz-audits login --browser chrome --org <org>'."
)
# Where a Claude Desktop user sets what `login --org` stores in a terminal.
ORG_SETTING = "OZ_AUDITS_ORG"


def _is_auth_failure(response) -> bool:
    """A stale session token still renders the page shell; only its API calls get 401/403."""
    return response.status in (401, 403) and response.url.startswith(f"{BASE_URL}/api/")


def _watch_auth_failures(page) -> list[str]:
    """Collect URLs of rejected API calls so an expired session is not reported as a page error."""
    failures: list[str] = []

    def record(response) -> None:
        if _is_auth_failure(response):
            logger.debug("Auth rejected (%s): %s", response.status, response.url)
            failures.append(response.url)

    page.on("response", record)
    return failures


def _check_page(page, auth_failures: list[str] | None = None) -> None:
    """Reject sign-in redirects, expired sessions and application error screens."""
    if "/sign-in" in page.url or auth_failures:
        raise click.ClickException(SESSION_EXPIRED_MESSAGE)
    if page.get_by_role("heading", name="This page couldn’t load", exact=True).count() or (
        page.get_by_text("This page couldn’t load", exact=True).count()
    ):
        raise click.ClickException(
            "The audit site returned 'This page couldn’t load' with a valid session. "
            "Check the page in Chrome; the audit path may be wrong or the site may be down."
        )


# Cookie that carries the signed-in user; a store without a live one has no session to offer.
SESSION_COOKIE = "__Secure-better-auth.session_token"
# Browsers a session is read from, in order, with their cookie stores under $HOME on macOS.
BROWSER_COOKIE_GLOBS = {
    "chrome": ("Library/Application Support/Google/Chrome*/Default/Cookies",
               "Library/Application Support/Google/Chrome*/Profile */Cookies"),
    "dia": ("Library/Application Support/Dia/User Data/Default/Cookies",
            "Library/Application Support/Dia/User Data/Profile */Cookies"),
}
BROWSER_NAMES = {"chrome": "Chrome", "dia": "Dia"}


def _cookie_jar(browser: str, cookie_file: str | None):
    """The browser's OZ cookie jar; Dia is a Chromium browser browser_cookie3 does not list."""
    import browser_cookie3

    if browser == "dia":
        return browser_cookie3.ChromiumBased(
            browser="Dia", cookie_file=cookie_file, domain_name="audits.openzeppelin.com",
            osx_cookies=[f"~/{g}" for g in BROWSER_COOKIE_GLOBS["dia"]],
            os_crypt_name="chrome", osx_key_service="Dia Safe Storage", osx_key_user="Dia",
        ).load()
    return browser_cookie3.chrome(cookie_file=cookie_file, domain_name="audits.openzeppelin.com")


def _browser_cookie_header(browser: str = "chrome", cookie_file: str | None = None) -> str:
    """Import only OZ cookies so unrelated browser credentials stay out of the vault."""
    name = BROWSER_NAMES[browser]
    try:
        jar = _cookie_jar(browser, cookie_file)
    except Exception as exc:
        logger.debug("%s cookie import failed", name, exc_info=True)
        raise click.ClickException(
            f"Could not read {name} cookies. Unlock the browser credential store, "
            "or use 'login --cookie-stdin --org <org>' with a Cookie header from DevTools."
        ) from exc
    header = "; ".join(
        f"{cookie.name}={cookie.value}" for cookie in jar
        if cookie.domain.lstrip(".") == "audits.openzeppelin.com" and not cookie.is_expired()
    )
    if not header:
        raise click.ClickException(
            f"No OZ cookies found in {name}. Sign in at https://audits.openzeppelin.com, "
            f"then retry; use --cookie-file for another {name} profile."
        )
    return header


def _browser_session(exclude: str | None = None) -> str:
    """The first browser's live OZ session other than `exclude`, or an error saying where to sign in.

    On macOS a browser without a cookie store is skipped before browser_cookie3 asks the keychain.
    Dia exists only on macOS.
    """
    for browser, globs in BROWSER_COOKIE_GLOBS.items():
        if sys.platform == "darwin":
            if not any(any(Path.home().glob(g)) for g in globs):
                continue
        elif browser != "chrome":
            continue
        try:
            header = _browser_cookie_header(browser)
        except click.ClickException as exc:
            logger.debug("No %s session: %s", BROWSER_NAMES[browser], exc.message)
            continue
        if f"{SESSION_COOKIE}=" in header and header != exclude:
            return header
    raise click.ClickException(SIGN_IN_MESSAGE)


def with_session(config: dict, run):
    """`run(cookie)` with the saved session, else the browser's; an expired one is retried once with the browser's.

    The cookie that worked is saved for later runs; one that did not never replaces the saved one.
    """
    cookie = config.get("cookie", "")
    if not cookie:
        cookie = _browser_session()
        result = run(cookie)
        save_config({**config, "cookie": cookie})
        return result
    try:
        return run(cookie)
    except click.ClickException as exc:
        if exc.message != SESSION_EXPIRED_MESSAGE:
            raise
        try:
            fresh = _browser_session(exclude=cookie)
        except click.ClickException:
            raise exc from None
        result = run(fresh)
        save_config({**config, "cookie": fresh})
        return result


def _site_path(path: str) -> str:
    """Reduce a site path or a full audits.openzeppelin.com URL to `/<org>/...`.

    Query string, `#fragment` and trailing slashes are dropped: the site routes
    on the path alone. Idempotent, so callers may normalize more than once.
    """
    host = urlsplit(BASE_URL).netloc
    path = path.strip()
    # A URL pasted without its scheme parses as a path starting with the host.
    if path.startswith(f"{host}/") or path == host:
        path = f"https://{path}"
    parts = urlsplit(path)
    if (parts.scheme or parts.netloc) and parts.netloc != host:
        raise click.BadParameter(f"{path} is not on {BASE_URL}; pass /<org>/<audit-slug>")
    return "/" + parts.path.strip("/")


def _internal_links(anchors: list[dict]) -> list[dict]:
    """Site links among `anchors` as `{text, href}`, hrefs on this site shown as site paths.

    A text-less anchor (a table row or icon link) is labelled by its href unless
    a labelled anchor already links there.
    """
    host = urlsplit(BASE_URL).netloc
    links: list[dict] = []
    for anchor in anchors:
        href = anchor["href"].strip()
        parts = urlsplit(href)
        if parts.netloc:
            if parts.netloc != host or parts.scheme not in ("", "http", "https"):
                continue
            href = href[href.index(host) + len(host):] or "/"
        elif parts.scheme or not href.startswith("/"):
            continue
        links.append({"text": anchor["text"].strip(), "href": href})
    labelled = {link["href"] for link in links if link["text"]}
    seen: set[str] = set()
    kept: list[dict] = []
    for link in links:
        if not link["text"]:
            if link["href"] in labelled or link["href"] in seen:
                continue
            seen.add(link["href"])
            link = {"text": link["href"], "href": link["href"]}
        kept.append(link)
    return kept


def fetch_page(cookie_str: str, path: str, wait_ms: int = 8000) -> dict:
    """Render a page using Playwright and return text + links.

    Launches installed Chrome headlessly, injects session cookies, navigates
    to the page, waits for JS to render, then extracts content.
    Returns dict with 'text', 'html', 'links', 'url' keys.
    """
    url = f"{BASE_URL}{_site_path(path)}"
    cookies = _parse_cookie_header(cookie_str)

    with sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context()
        context.add_cookies(cookies)
        page = context.new_page()
        auth_failures = _watch_auth_failures(page)

        logger.debug("Navigating to %s", url)
        page.goto(url, wait_until="domcontentloaded")
        # Wait for JS to render the SPA content
        page.wait_for_timeout(wait_ms)

        final_url = page.url
        _check_page(page, auth_failures)

        # Extract rendered text content
        text = page.evaluate("() => document.body.innerText")
        html = page.content()

        anchors = page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]')).map(a => ({
                text: a.innerText.trim() || a.getAttribute('aria-label') || a.getAttribute('title') || '',
                href: a.getAttribute('href'),
            }))"""
        )
        links = _internal_links(anchors)

        browser.close()

    return {"text": text, "html": html, "links": links, "url": final_url}


# -- CLI commands -------------------------------------------------------------


@click.group(epilog="\b\nExamples:\n  oz-audits login --browser chrome --org your-org\n  oz-audits ls\n  oz-audits read /your-org/your-audit -o audit.txt\n  oz-audits search /your-org/your-audit \"critical\"\n  oz-audits auth-status --json")
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging.")
def cli(verbose: bool):
    """Read OpenZeppelin audit reports.

    First run 'login' to store your browser cookies and organization
    slug, then use 'ls', 'read', 'links', or 'search' to explore
    audit content.
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )


def _require_org(config: dict) -> str:
    """Return the organization slug from config or raise a clear error.

    The slug is the URL path segment under audits.openzeppelin.com that
    identifies your organization's project area (e.g. the "<org>" in
    https://audits.openzeppelin.com/<org>). `$OZ_AUDITS_ORG` (the extension's
    setting) wins over the one stored by the 'login' command.
    """
    setting = os.environ.get(ORG_SETTING, "").strip()
    # Claude Desktop passes an unfilled optional setting as its raw `${user_config.…}` template.
    org = (setting if setting and not setting.startswith("${") else config.get("org", "")).strip().strip("/")
    if not org:
        raise click.ClickException(
            "No organization slug configured: fill 'Organization' in the OpenZeppelin Audits extension's settings "
            "(Claude Desktop → Settings → Extensions), the part after audits.openzeppelin.com/ in your project's "
            f"address. In a terminal: run 'login --org <org>' or set {ORG_SETTING}."
        )
    return org


@cli.command(epilog="\b\nExamples:\n  oz-audits login --browser chrome --org your-org\n  oz-audits login --browser dia --org your-org\n  oz-audits login --cookie-stdin --org your-org < cookie.txt")
@click.option("--cookie-stdin", is_flag=True, help="Read the Cookie header from stdin without echoing it.")
@click.option("--org", default=None, help="Organization slug, e.g. your-org.")
@click.option("--browser", type=click.Choice(list(BROWSER_COOKIE_GLOBS)), help="Import the signed-in session of this browser.")
@click.option("--cookie-file", type=click.Path(exists=True, dir_okay=False), help="Cookies database of a specific profile of --browser; requires --browser.")
def login(cookie_stdin: bool, org: str | None, browser: str | None, cookie_file: str | None):
    """Store browser cookies and organization slug for authentication.

    \b
    Without --browser or --cookie-stdin, prompts for the Cookie header:
      1. Open https://audits.openzeppelin.com in your browser and log in
      2. Open DevTools (F12) > Network tab
      3. Refresh the page, click any request to audits.openzeppelin.com
      4. In the request headers, find the "Cookie:" header
      5. Copy the FULL cookie string and paste it here
      6. Enter your organization slug (the path segment in the URL,
         e.g. the "<org>" in audits.openzeppelin.com/<org>)
    """
    if cookie_stdin and browser:
        raise click.UsageError("Choose either --browser or --cookie-stdin.")
    if cookie_file and not browser:
        raise click.UsageError("--cookie-file requires --browser.")
    config = load_config()
    if (cookie_stdin or browser) and not (org or config.get("org")):
        raise click.ClickException("Provide --org with --cookie-stdin or --browser.")

    console.print("[bold]OpenZeppelin Audits CLI — Login[/]\n")
    if not (cookie_stdin or browser):
        console.print("Sign in at https://audits.openzeppelin.com in Chrome.")
        console.print("Copy the full Cookie header from a site request in DevTools → Network.")

    existing = config.get("cookie", "")
    if existing and not (cookie_stdin or browser):
        console.print(
            "[dim]Press Enter to keep existing cookie, or paste a new one.[/]"
        )

    if browser:
        cookie = _browser_cookie_header(browser, cookie_file)
    elif cookie_stdin:
        cookie = sys.stdin.read().strip()
    else:
        cookie = click.prompt(
            "Paste Cookie header value", default=existing if existing else None,
            show_default=False, hide_input=True,
        )
    if not cookie.strip():
        raise click.ClickException("Cookie header is empty; copy it from your signed-in browser session.")

    existing_org = config.get("org", "")
    org = org or existing_org or click.prompt(
        "Organization slug (path segment, e.g. 'your-org')",
        default=existing_org if existing_org else None,
        show_default=bool(existing_org),
    )

    config["cookie"] = cookie.strip()
    config["org"] = org.strip().strip("/")

    # Validate by fetching the organization's project page
    console.print("\n[yellow]Validating (launching Chrome)…[/]")
    fetch_page(config["cookie"], f"/{config['org']}", wait_ms=5000)
    # Invalid sessions must not replace working local or vault credentials.
    save_config(config)

    console.print("[green bold]Logged in successfully![/]")
    console.print(f"[dim]Config saved to {CONFIG_FILE}[/]")


def _links_table(title: str, text_header: str, href_header: str, links: list[dict]) -> Table:
    """Table of page links whose href column is never cut, since an href is fed back to `read`."""
    table = Table(title=title)
    table.add_column(text_header, style="cyan")
    widest = max((len(link["href"]) for link in links), default=0)
    table.add_column(href_header, style="green", no_wrap=True, min_width=widest)
    for link in links:
        table.add_row(link["text"], link["href"])
    return table


def _links_lines(links: list[dict]) -> str:
    """One `text<TAB>href` line per link: no table, so no console width can cut an href."""
    return "\n".join(f"{link['text']}\t{link['href']}" for link in links)


def _echo_links(title: str, text_header: str, href_header: str, links: list[dict], fmt: str) -> None:
    """Print links as plain lines (default), JSON, or a `rich` table for a human."""
    if fmt == "json":
        click.echo(json.dumps(links, ensure_ascii=False))
    elif fmt == "pretty":
        # crop=False: a piped or 80-column console must soft-wrap, never truncate.
        out.print(_links_table(title, text_header, href_header, links), crop=False)
    else:
        click.echo(_links_lines(links))


def _links_format(as_json: bool, pretty: bool) -> str:
    if as_json and pretty:
        raise click.UsageError("Pass either --json or --pretty, not both.")
    return "json" if as_json else "pretty" if pretty else "text"


_json_option = click.option("--json", "as_json", is_flag=True, help="Print the links as a JSON list of {text, href}.")
_pretty_option = click.option("--pretty", is_flag=True, help="Print a rich table for a human at a terminal.")


@cli.command(name="ls", epilog="\b\nExamples:\n  oz-audits ls\n  oz-audits ls --json\n  oz-audits ls --pretty --wait 12000")
@click.option("--wait", "-w", default=8000, help="Wait ms for JS render.")
@_json_option
@_pretty_option
def list_audits(wait: int, as_json: bool, pretty: bool):
    """List available audits on your organization's project page.

    Prints one `title<TAB>path` line per link, then the page text; --json
    prints only the links.
    """
    fmt = _links_format(as_json, pretty)
    config = load_config()
    org = _require_org(config)
    result = with_session(config, lambda cookie: fetch_page(cookie, f"/{org}", wait_ms=wait))

    if fmt == "json":
        _echo_links("Audit Links", "Title", "Path", result["links"], fmt)
        return
    if result["links"]:
        _echo_links("Audit Links", "Title", "Path", result["links"], fmt)

    text = result["text"]
    click.echo(text[:5000])


@cli.command(epilog="\b\nExamples:\n  oz-audits read /your-org/your-audit\n  oz-audits read https://audits.openzeppelin.com/your-org/your-audit/issues -o audit.txt")
@click.argument("path")
@click.option(
    "--output", "-o", type=click.Path(), default=None,
    help="Save output to file instead of printing.",
)
@click.option("--wait", "-w", default=8000, help="Wait ms for JS render.")
def read(path: str, output: str | None, wait: int):
    """Read a specific audit page by its path.

    PATH is the URL path relative to the base, e.g. /<org>/some-audit-id.
    """
    path = _site_path(path)

    result = with_session(load_config(), lambda cookie: fetch_page(cookie, path, wait_ms=wait))
    text = result["text"]

    if output:
        out_path = Path(output)
        out_path.write_text(text, encoding="utf-8")
        console.print(f"[green]Saved to {out_path}[/green]")
    else:
        click.echo(text)


@cli.command(epilog="\b\nExamples:\n  oz-audits html /your-org -o page.html")
@click.argument("path")
@click.option(
    "--output", "-o", type=click.Path(), default=None,
    help="Save raw HTML to file.",
)
@click.option("--wait", "-w", default=8000, help="Wait ms for JS render.")
def html(path: str, output: str | None, wait: int):
    """Fetch rendered HTML of a page.

    PATH is the URL path relative to the base, e.g. /<org>.
    """
    path = _site_path(path)

    result = with_session(load_config(), lambda cookie: fetch_page(cookie, path, wait_ms=wait))

    if output:
        out_path = Path(output)
        out_path.write_text(result["html"], encoding="utf-8")
        console.print(f"[green]Saved HTML to {out_path}[/green]")
    else:
        click.echo(result["html"])


@cli.command(epilog="\b\nExamples:\n  oz-audits links /your-org/your-audit/issues\n  oz-audits links /your-org/your-audit/issues | cut -f2 | grep /issue/\n  oz-audits links https://audits.openzeppelin.com/your-org/your-audit/issues --json\n  oz-audits links /your-org --pretty")
@click.argument("path")
@click.option("--wait", "-w", default=8000, help="Wait ms for JS render.")
@_json_option
@_pretty_option
def links(path: str, wait: int, as_json: bool, pretty: bool):
    """List all internal links on a page, e.g. an audit's issue paths.

    Prints one `text<TAB>href` line per link, each href whole. On
    /<org>/<audit-slug>/issues that lists every issue path
    /<org>/<audit-slug>/issue/<issue-slug>, ready for `read`, `submit`,
    `edit` or `remove`; the audit root itself only links its sections.
    PATH is a site path or the full URL.
    """
    fmt = _links_format(as_json, pretty)
    path = _site_path(path)

    result = with_session(load_config(), lambda cookie: fetch_page(cookie, path, wait_ms=wait))
    found = result["links"]

    if not found and fmt != "json":
        console.print("[yellow]No internal links found on this page.[/yellow]")
        return

    _echo_links(f"Links on {path}", "Text", "Href", found, fmt)


@cli.command(epilog="\b\nExamples:\n  oz-audits search /your-org/your-audit \"critical\"")
@click.argument("path")
@click.argument("query")
@click.option("--wait", "-w", default=8000, help="Wait ms for JS render.")
def search(path: str, query: str, wait: int):
    """Search page content for a keyword.

    Prints lines from the extracted text that contain QUERY (case-insensitive).
    """
    path = _site_path(path)

    result = with_session(load_config(), lambda cookie: fetch_page(cookie, path, wait_ms=wait))
    text = result["text"]

    query_lower = query.lower()
    matches = [line for line in text.splitlines() if query_lower in line.lower()]

    if not matches:
        console.print(f"[yellow]No matches for '{query}' on {path}[/yellow]")
        return

    console.print(f"[bold]{len(matches)} matches for '{query}':[/bold]\n")
    for line in matches:
        click.echo(line)


# Valid values for the "Proposed Resolution" dropdown as rendered in the UI.
RESOLUTION_CHOICES = (
    "Resolved",
    "Partially Resolved",
    "Acknowledged, will resolve",
    "Acknowledged, not resolved",
)

# Only these resolutions render the PR and commit fields, and the form then requires one of them.
CODE_RESOLUTIONS = ("resolved", "partially resolved")


def _check_code_references(resolution: str, pr: str | None, commit: tuple[str, ...]) -> None:
    """Reject PR/commit combinations the dialog for `resolution` cannot accept."""
    if resolution.lower() in CODE_RESOLUTIONS:
        if not pr and not commit:
            raise click.ClickException(
                f"'{resolution}' requires --pr or --commit."
            )
    elif pr or commit:
        raise click.ClickException(
            f"'{resolution}' has no PR or commit fields; drop --pr and --commit."
        )


# The create and edit dialogs share one form; only the button that opens it and the one that sends it differ.
DIALOG_BUTTONS = {
    False: ("Submit Official Response", "Submit Response"),
    True: ("Edit Official Response", "Update Response"),
}


def _response_options(command):
    """Attach the response form's options, shared by `submit` and `edit`."""
    for option in reversed((
        click.argument("path"),
        click.option(
            "--resolution",
            "-r",
            type=click.Choice(RESOLUTION_CHOICES, case_sensitive=False),
            default="Resolved",
            help="Proposed Resolution dropdown value.",
        ),
        click.option(
            "--response",
            "-m",
            required=True,
            help="Response Details body text (plain text, newlines preserved).",
        ),
        click.option(
            "--pr",
            default=None,
            help="Pull Request URL (e.g. https://github.com/org/repo/pull/123).",
        ),
        click.option(
            "--commit",
            "-c",
            multiple=True,
            help="Commit URL or hash. Repeat to add multiple commits.",
        ),
        click.option("--wait", "-w", default=8000, help="Wait ms for JS render."),
        click.option(
            "--dry-run",
            is_flag=True,
            help="Fill the form but do not send it. Saves a screenshot for verification.",
        ),
        click.option(
            "--screenshot",
            type=click.Path(),
            default=None,
            help="Save a screenshot of the filled form (helpful with --dry-run).",
        ),
    )):
        command = option(command)
    return command


@cli.command(epilog="\b\nExamples:\n  oz-audits submit /your-org/your-audit/issue/your-issue --response \"Fixed in the linked PR.\" --pr https://github.com/org/repo/pull/123 --dry-run --screenshot /tmp/preview.png\n  oz-audits submit /your-org/your-audit/issue/your-issue -r \"Acknowledged, not resolved\" -m \"Accepted risk.\"")
@_response_options
def submit(
    path: str,
    resolution: str,
    response: str,
    pr: str | None,
    commit: tuple[str, ...],
    wait: int,
    dry_run: bool,
    screenshot: str | None,
):
    """Submit an official response to an OZ audit issue.

    PATH is the issue URL path, e.g.
    /<org>/<audit-slug>/issue/<issue-slug>

    Resolved and Partially Resolved need --pr or --commit; the acknowledged
    resolutions take neither (their form has no such fields).
    Use --dry-run to fill the form without submitting (useful for preview).
    """
    _check_code_references(resolution, pr, commit)

    path = _site_path(path)

    with_session(
        load_config(),
        lambda cookie: _submit(cookie, path, resolution, response, pr, commit, wait, dry_run, screenshot, edit=False),
    )


@cli.command(epilog="\b\nExamples:\n  oz-audits edit /your-org/your-audit/issue/your-issue -r \"Resolved\" -m \"Fixed in the linked PR.\" --pr https://github.com/org/repo/pull/123 --dry-run --screenshot /tmp/preview.png")
@_response_options
def edit(
    path: str,
    resolution: str,
    response: str,
    pr: str | None,
    commit: tuple[str, ...],
    wait: int,
    dry_run: bool,
    screenshot: str | None,
):
    """Replace the official response already posted on an OZ audit issue.

    PATH is the issue URL path, e.g.
    /<org>/<audit-slug>/issue/<issue-slug>

    The new resolution, text, PR and commits replace the old ones entirely:
    commits not passed again are removed. Use --dry-run to preview.
    """
    _check_code_references(resolution, pr, commit)

    path = _site_path(path)

    with_session(
        load_config(),
        lambda cookie: _submit(cookie, path, resolution, response, pr, commit, wait, dry_run, screenshot, edit=True),
    )


def _submit(
    cookie: str,
    path: str,
    resolution: str,
    response: str,
    pr: str | None,
    commit: tuple[str, ...],
    wait: int,
    dry_run: bool,
    screenshot: str | None,
    edit: bool,
) -> None:
    """Fill, and unless `dry_run` send, the create or `edit` response dialog of the issue at `path`."""
    open_label, send_label = DIALOG_BUTTONS[edit]
    url = f"{BASE_URL}{_site_path(path)}"
    cookies = _parse_cookie_header(cookie)

    with sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context()
        context.add_cookies(cookies)
        page = context.new_page()
        auth_failures = _watch_auth_failures(page)

        logger.debug("Navigating to %s", url)
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(wait)

        _check_page(page, auth_failures)

        # The Audit Experience Survey is a fixed-position widget that intercepts
        # pointer events over the bottom-right corner. Hide it so Playwright can
        # reliably click the dialog controls beneath it.
        page.evaluate(
            """() => {
                const s = document.querySelector('div.fixed.bottom-6.right-6');
                if (s) s.style.display = 'none';
            }"""
        )

        # Open the dialog.
        submit_btn = page.query_selector(f'button:has-text("{open_label}")')
        if submit_btn is None:
            browser.close()
            hint = (
                "The issue has no response yet: use `submit`."
                if edit
                else "The issue may already have a response: use `edit`."
            )
            raise click.ClickException(
                f"Could not find '{open_label}' button on page. {hint} "
                "Also verify the path points to an issue page and that your "
                "account has permission to respond."
            )
        submit_btn.click(force=True)
        page.wait_for_selector('[role="dialog"]', timeout=10_000)
        page.wait_for_timeout(1000)

        # Select the Proposed Resolution. The dropdown default is already
        # "Resolved" — skip the click if that matches to avoid flicker.
        current = page.evaluate(
            "() => document.querySelector('[role=\"dialog\"] [role=\"combobox\"] span')?.innerText?.trim()"
        )
        if (current or "").lower() != resolution.lower():
            page.query_selector('[role="dialog"] [role="combobox"]').click()
            page.wait_for_timeout(500)
            # Match option by case-insensitive text.
            page.evaluate(
                """(target) => {
                    const opts = Array.from(document.querySelectorAll('[role="option"]'));
                    const hit = opts.find(o => o.innerText.trim().toLowerCase() === target.toLowerCase());
                    if (hit) hit.click();
                }""",
                resolution,
            )
            page.wait_for_timeout(500)

        # Fill the Response Details TipTap editor. It's contenteditable so we
        # focus it and type the text (newlines included).
        editor = page.query_selector('[role="dialog"] [contenteditable="true"]')
        if editor is None:
            browser.close()
            raise click.ClickException("Response editor not found in dialog.")
        editor.click()
        page.wait_for_timeout(200)
        # Clear the current text (the edit dialog is prefilled), then insert the response.
        page.keyboard.press("ControlOrMeta+A")
        page.keyboard.press("Delete")
        # type() preserves newlines and is safer than setting innerHTML for
        # TipTap's internal document model.
        editor.type(response, delay=1)
        page.wait_for_timeout(300)

        # Fill the Pull Request URL if provided; clear a prefilled one otherwise.
        pr_input = page.query_selector('[role="dialog"] input#pr-link')
        if pr:
            if pr_input is None:
                browser.close()
                raise click.ClickException("PR input not found in dialog.")
            pr_input.fill(pr)
            page.wait_for_timeout(200)
        elif pr_input is not None:
            pr_input.fill("")

        # The edit dialog lists the previous commits, one row each with a remove button: drop
        # the rows this response does not reuse, and empty the one row the form always keeps.
        commit_inputs = '[role="dialog"] input[placeholder*="commit"]'
        while len(page.query_selector_all(commit_inputs)) > max(1, len(commit)):
            page.query_selector_all(commit_inputs)[-1].evaluate(
                "(i) => i.parentElement.querySelector('button').click()"
            )
            page.wait_for_timeout(200)
        if not commit:
            for leftover in page.query_selector_all(commit_inputs):
                leftover.fill("")

        # Add each commit. The dialog ships with one empty input + "Add commit"
        # button; we fill the first empty input, then click Add commit for
        # subsequent entries.
        for idx, c in enumerate(commit):
            # The commit inputs are identified by their placeholder.
            inputs = page.query_selector_all(
                '[role="dialog"] input[placeholder*="commit"]'
            )
            if idx >= len(inputs):
                # Need to add a new input row.
                add_btn = page.query_selector(
                    '[role="dialog"] button:has-text("Add commit")'
                )
                if add_btn is None:
                    browser.close()
                    raise click.ClickException("Add commit button not found.")
                add_btn.click()
                page.wait_for_timeout(300)
                inputs = page.query_selector_all(
                    '[role="dialog"] input[placeholder*="commit"]'
                )
            inputs[idx].fill(c)
            page.wait_for_timeout(200)

        # Screenshot the filled form for audit trail / dry-run verification.
        if screenshot:
            page.screenshot(path=screenshot, full_page=True)
            console.print(f"[green]Screenshot saved to {screenshot}[/green]")

        if dry_run:
            console.print(
                "[yellow bold]Dry run — form filled but NOT submitted.[/]"
            )
            browser.close()
            return

        # Click the final Submit Response button inside the dialog. It becomes
        # enabled once the required fields are populated; wait briefly to let
        # the form validate.
        page.wait_for_timeout(500)
        final_btn = page.query_selector(
            f'[role="dialog"] button:has-text("{send_label}")'
        )
        if final_btn is None:
            browser.close()
            raise click.ClickException(f"Final {send_label} button not found.")
        # Check disabled state — if disabled, the required fields aren't valid.
        is_disabled = page.evaluate(
            """(btn) => btn.disabled || btn.hasAttribute('disabled')""",
            final_btn,
        )
        if is_disabled:
            browser.close()
            raise click.ClickException(
                f"{send_label} button is disabled — response text or PR/commit "
                "may not have been registered by the form. Try --dry-run with "
                "--screenshot to inspect."
            )
        final_btn.click()

        # Wait for the dialog to close (indicates submission).
        try:
            page.wait_for_selector(
                '[role="dialog"]', state="detached", timeout=15_000
            )
            console.print(
                f"[green bold]{'Updated' if edit else 'Submitted'} response for[/] {path}"
            )
        except Exception:
            # Dialog did not close — capture current state for debugging.
            err_shot = screenshot or f"/tmp/oz_submit_error_{path.split('/')[-1]}.png"
            page.screenshot(path=err_shot, full_page=True)
            console.print(
                f"[red]Dialog did not close after submit. Screenshot: {err_shot}[/]"
            )
        finally:
            browser.close()


@cli.command(epilog="\b\nExamples:\n  oz-audits remove /your-org/your-audit/issue/your-issue\n  oz-audits remove /your-org/your-audit/issue/your-issue -y")
@click.argument("path")
@click.option("--wait", "-w", default=8000, help="Wait ms for JS render.")
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip the 'are you sure?' CLI confirmation prompt.",
)
def remove(path: str, wait: int, yes: bool):
    """Remove a previously-submitted official response from an issue.

    PATH is the issue URL path, e.g.
    /<org>/<audit-slug>/issue/<issue-slug>

    Only works when a response is already on file — the sidebar shows a
    "Remove Response" button in that case. If no response is present, the
    command exits with a clear message and does not alter state.
    """
    path = _site_path(path)
    if not yes and not sys.stdin.isatty():
        console.print(f"[yellow]Dry run: would remove the official response on {path}. Pass --yes to remove it.[/]")
        return
    if not yes and not click.confirm(
        f"Permanently remove the official response on {path}?", default=False
    ):
        console.print("[yellow]Aborted.[/]")
        return

    with_session(load_config(), lambda cookie: _remove(cookie, path, wait))


def _remove(cookie: str, path: str, wait: int) -> None:
    """Remove the official response on the issue at `path`, if one is on file."""
    url = f"{BASE_URL}{_site_path(path)}"
    cookies = _parse_cookie_header(cookie)

    with sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context()
        context.add_cookies(cookies)
        page = context.new_page()
        auth_failures = _watch_auth_failures(page)

        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(wait)

        _check_page(page, auth_failures)

        # Same fixed-position widget that blocks clicks on submit — hide it.
        page.evaluate(
            """() => {
                const s = document.querySelector('div.fixed.bottom-6.right-6');
                if (s) s.style.display = 'none';
            }"""
        )

        remove_btn = page.query_selector('button:has-text("Remove Response")')
        if remove_btn is None:
            browser.close()
            console.print(
                "[yellow]No 'Remove Response' button found — no response is "
                "currently on file for this issue.[/]"
            )
            return

        remove_btn.click(force=True)

        # Removal may open a confirmation dialog (role=dialog or alertdialog)
        # with a destructive "Remove" / "Delete" / "Confirm" action button.
        # Wait briefly for the dialog, then click any button whose text starts
        # with Remove/Delete/Confirm/Yes. If no dialog appears, the click above
        # may have been the whole flow — we still wait for the "Remove Response"
        # button to disappear as proof of success.
        try:
            page.wait_for_selector(
                '[role="dialog"], [role="alertdialog"]', timeout=3000
            )
            page.wait_for_timeout(500)
            confirm_btn = page.evaluate_handle(
                """() => {
                    const d = document.querySelector('[role="dialog"], [role="alertdialog"]');
                    if (!d) return null;
                    const candidates = Array.from(d.querySelectorAll('button'));
                    // Prefer destructive/primary action words first, avoid Cancel.
                    const priority = ['remove', 'delete', 'confirm', 'yes'];
                    for (const word of priority) {
                        const hit = candidates.find(b => {
                            const t = b.innerText.trim().toLowerCase();
                            return t && t.includes(word) && !t.includes('cancel');
                        });
                        if (hit) return hit;
                    }
                    return null;
                }"""
            )
            if confirm_btn:
                try:
                    confirm_btn.as_element().click()
                except Exception:
                    pass
        except Exception:
            # No confirmation dialog — the click itself was the full action.
            pass

        # Success indicator: the "Submit Official Response" button is back
        # (or "Remove Response" is gone). Poll briefly.
        page.wait_for_timeout(2000)
        still_present = page.query_selector('button:has-text("Remove Response")')
        if still_present is None:
            console.print(f"[green bold]Removed response for[/] {path}")
        else:
            err_shot = f"/tmp/oz_remove_error_{path.split('/')[-1]}.png"
            page.screenshot(path=err_shot, full_page=True)
            console.print(
                f"[red]Remove did not take effect. Screenshot: {err_shot}[/]"
            )
        browser.close()


@cli.command("auth-status", epilog="\b\nExamples:\n  oz-audits auth-status\n  oz-audits auth-status --json")
@click.option("--json", "as_json", is_flag=True, help="Return credential metadata without secrets.")
def auth_status(as_json: bool) -> None:
    """Inspect vault synchronization."""
    metadata = auth_broker("status") or {
        "connector": "oz-audits", "account": "default", "source": "unavailable",
        "configured": False, "pending": False, "last_sync": None,
    }
    metadata["legacy_available"] = CONFIG_FILE.exists()
    if CONFIG_FILE.with_suffix(".pending").exists():
        metadata.update(source="pending", pending=True, configured=CONFIG_FILE.exists())
    click.echo(json.dumps(metadata) if as_json else
               f"{metadata['source']}; pending={metadata['pending']}; local={metadata['legacy_available']}")


@cli.command("auth-sync", epilog="\b\nExamples:\n  oz-audits auth-sync")
def auth_sync() -> None:
    """Retry pending vault sync or import local credentials."""
    # Broker pending data is newer than any compatibility copy.
    config = vault_config()
    if not config and CONFIG_FILE.exists():
        config = json.loads(CONFIG_FILE.read_text())
    if not config:
        raise click.ClickException("No credentials available to synchronize; run `oz-audits login --browser chrome --org <org>`.")
    metadata = auth_broker("save", config)
    if not metadata:
        raise click.ClickException("Credential broker unavailable; local login is preserved.")
    if metadata.get("source") == "vault" and not metadata.get("pending"):
        CONFIG_FILE.with_suffix(".pending").unlink(missing_ok=True)
    click.echo(json.dumps(metadata))
    if metadata.get("pending"):
        raise click.exceptions.Exit(3)


if __name__ == "__main__":
    cli()
