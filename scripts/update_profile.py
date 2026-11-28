#!/usr/bin/env python3
"""Render a terminal-style GitHub profile card for eduhbarb.

The script collects GitHub statistics, turns the profile avatar into an ASCII
crow, and renders two theme-aware SVG cards (dark/light) consumed by README.md.
Only the standard library and Pillow are required.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
PROFILE_PATH = ROOT / "profile.json"
README_PATH = ROOT / "README.md"
AVATAR_TXT_PATH = ROOT / "assets" / "avatar.txt"
STATS_PATH = ROOT / "data" / "stats.json"
DARK_SVG_PATH = ROOT / "assets" / "profile-card-dark.svg"
LIGHT_SVG_PATH = ROOT / "assets" / "profile-card-light.svg"

API_ROOT = "https://api.github.com"
USER_AGENT = "eduhbarb-profile-card"
HTTP_ATTEMPTS = 3

# --- Card geometry -----------------------------------------------------------

CARD_WIDTH = 1040
CARD_HEIGHT = 452
CELL = 9.6  # advance width of one 16px monospace glyph

ASCII_X = 24
ASCII_TOP = 38.0
ASCII_STEP = 12.6
ASCII_COLS = 52
ASCII_ROWS = 31

RIGHT_X = 432
RIGHT_END = 1014
RIGHT_WIDTH = RIGHT_END - RIGHT_X

STATS_LEFT_X = 432
STATS_LEFT_END = 706
STATS_RIGHT_X = 740
STATS_RIGHT_END = 1014

RAMP = " .:-=+*#%@"

PALETTES = {
    "dark": {
        "bg": "#0d1117",
        "text": "#c9d1d9",
        "key": "#ffa657",
        "val": "#a5d6ff",
        "dots": "#616e7f",
        "add": "#3fb950",
        "del": "#f85149",
    },
    "light": {
        "bg": "#ffffff",
        "text": "#24292f",
        "key": "#953800",
        "val": "#0550ae",
        "dots": "#8c959f",
        "add": "#1a7f37",
        "del": "#cf222e",
    },
}

README_TEMPLATE = """<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/profile-card-dark.svg?v={version}">
  <source media="(prefers-color-scheme: light)" srcset="assets/profile-card-light.svg?v={version}">
  <img src="assets/profile-card-light.svg?v={version}" width="1040" alt="eduhbarb terminal profile card: ASCII crow portrait, profile details and GitHub stats">
</picture>
"""


class GitHubError(RuntimeError):
    """Raised when the GitHub API cannot satisfy a request."""


# --- GitHub access -----------------------------------------------------------


class GitHubClient:
    """Minimal GitHub API client with an authenticated HTTP or `gh` fallback."""

    def __init__(self) -> None:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        self.token = token.strip() if token else None

    @property
    def mode(self) -> str:
        return "http" if self.token else "gh"

    def get(self, path: str) -> dict:
        if self.token:
            return self._http_json(f"{API_ROOT}/{path.lstrip('/')}")
        return self._gh_json(["api", path.lstrip("/")])

    def graphql(self, query: str, variables: dict) -> dict:
        if self.token:
            payload = self._http_json(
                f"{API_ROOT}/graphql",
                {"query": query, "variables": variables},
            )
        else:
            payload = self._gh_graphql(query, variables)
        if payload.get("errors"):
            messages = "; ".join(err.get("message", "unknown error") for err in payload["errors"])
            raise GitHubError(f"GraphQL error: {messages}")
        return payload["data"]

    def _http_json(self, url: str, body: dict | None = None) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None

        for attempt in range(HTTP_ATTEMPTS):
            try:
                request = urllib.request.Request(
                    url,
                    data=data,
                    headers=headers,
                    method="POST" if data is not None else "GET",
                )
                with urllib.request.urlopen(request, timeout=60) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:400]
                if exc.code < 500 or attempt == HTTP_ATTEMPTS - 1:
                    raise GitHubError(f"GitHub API {exc.code} for {url}: {detail}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == HTTP_ATTEMPTS - 1:
                    raise GitHubError(f"Network error for {url}: {exc}") from exc
            time.sleep(2**attempt)

        raise GitHubError(f"GitHub API request exhausted retries: {url}")

    def _gh_json(self, args: list[str]) -> dict:
        output = self._run_gh(args)
        return json.loads(output) if output.strip() else {}

    def _gh_graphql(self, query: str, variables: dict) -> dict:
        body = json.dumps({"query": query, "variables": variables})
        output = self._run_gh(["api", "graphql", "--input", "-"], stdin=body)
        return json.loads(output)

    @staticmethod
    def _run_gh(args: list[str], stdin: str | None = None) -> str:
        try:
            result = subprocess.run(
                ["gh", *args],
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except FileNotFoundError as exc:
            raise GitHubError(
                "Neither GH_TOKEN/GITHUB_TOKEN nor the `gh` CLI is available."
            ) from exc
        if result.returncode != 0:
            raise GitHubError(
                f"`gh {' '.join(args)}` failed: {result.stderr.strip() or 'unknown error'}"
            )
        return result.stdout


def fetch_avatar(url: str) -> bytes:
    """Download the avatar bitmap at 512px."""
    separator = "&" if "?" in url else "?"
    target = f"{url}{separator}s=512"
    headers = {"User-Agent": USER_AGENT, "Accept": "image/png,image/*"}

    for attempt in range(HTTP_ATTEMPTS):
        try:
            request = urllib.request.Request(target, headers=headers)
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == HTTP_ATTEMPTS - 1:
                raise GitHubError(f"Could not download avatar: {exc}") from exc
        time.sleep(2**attempt)

    raise GitHubError("Avatar download exhausted retries.")


# --- Statistics --------------------------------------------------------------


REPOS_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    id
    repositories(first: 100, privacy: PUBLIC, ownerAffiliations: [OWNER], after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        nameWithOwner
        isFork
        stargazerCount
        defaultBranchRef { name }
      }
    }
  }
}
"""

HISTORY_QUERY = """
query($owner: String!, $name: String!, $userId: ID!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef {
      target {
        ... on Commit {
          history(first: 100, author: {id: $userId}, after: $cursor) {
            pageInfo { hasNextPage endCursor }
            nodes { oid additions deletions }
          }
        }
      }
    }
  }
}
"""


def list_public_repos(client: GitHubClient, username: str) -> list[dict]:
    """Return every public repository owned by the user."""
    repos: list[dict] = []
    cursor: str | None = None

    while True:
        data = client.graphql(REPOS_QUERY, {"login": username, "cursor": cursor})
        connection = data["user"]["repositories"]
        repos.extend(connection["nodes"])
        if not connection["pageInfo"]["hasNextPage"]:
            return repos
        cursor = connection["pageInfo"]["endCursor"]


def iter_commit_history(
    client: GitHubClient, owner: str, name: str, user_id: str
):
    """Yield commits authored by the user on the repository default branch."""
    cursor: str | None = None

    while True:
        data = client.graphql(
            HISTORY_QUERY,
            {"owner": owner, "name": name, "userId": user_id, "cursor": cursor},
        )
        repository = data.get("repository")
        if not repository or not repository.get("defaultBranchRef"):
            return
        target = repository["defaultBranchRef"].get("target") or {}
        history = target.get("history")
        if not history:
            return
        yield from history["nodes"]
        if not history["pageInfo"]["hasNextPage"]:
            return
        cursor = history["pageInfo"]["endCursor"]


def collect_stats(cfg: dict, client: GitHubClient) -> tuple[dict, str]:
    """Collect profile statistics and return them with the avatar URL."""
    username = cfg["username"]
    user = client.get(f"users/{username}")
    user_id = user["node_id"]
    avatar_url = user["avatar_url"]
    followers = int(user.get("followers", 0))

    repos = list_public_repos(client, username)
    stars = sum(int(repo["stargazerCount"]) for repo in repos if not repo["isFork"])
    excluded = set(cfg.get("exclude_commit_repositories", []))

    seen_commits: set[str] = set()
    commits = additions = deletions = 0

    for repo in repos:
        name_with_owner = repo["nameWithOwner"]
        if name_with_owner in excluded or not repo["defaultBranchRef"]:
            continue
        owner, name = name_with_owner.split("/", 1)
        for commit in iter_commit_history(client, owner, name, user_id):
            oid = commit["oid"]
            if oid in seen_commits:
                continue
            seen_commits.add(oid)
            commits += 1
            additions += int(commit["additions"])
            deletions += int(commit["deletions"])

    stats = {
        "repos": len(repos),
        "stars": stars,
        "followers": followers,
        "commits": commits,
        "additions": additions,
        "deletions": deletions,
    }
    return stats, avatar_url


# --- ASCII avatar ------------------------------------------------------------


def build_ascii_avatar(png_bytes: bytes) -> list[str]:
    """Convert the avatar into a 52x31 ASCII portrait."""
    with Image.open(io.BytesIO(png_bytes)) as source:
        image = source.convert("RGBA")

    flattened = Image.new("RGB", image.size, (255, 255, 255))
    flattened.paste(image, mask=image.getchannel("A"))

    gray = flattened.convert("L").resize(
        (ASCII_COLS, ASCII_ROWS), Image.Resampling.LANCZOS
    )

    lines: list[str] = []
    highest = len(RAMP) - 1
    for y in range(ASCII_ROWS):
        row = []
        for x in range(ASCII_COLS):
            value = gray.getpixel((x, y))
            score = ((255 - value) / 255.0) ** 2.0
            row.append(RAMP[int(score * highest + 0.5)])
        lines.append("".join(row).rstrip())

    return lines


# --- Uptime / dates ----------------------------------------------------------


def resolve_timezone(name: str):
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError:
            pass
    except ImportError:
        pass
    # Windows without tzdata: America/Sao_Paulo has no DST since 2019.
    return dt.timezone(dt.timedelta(hours=-3), name)


def resolve_today(override: str | None, tz) -> dt.date:
    if override:
        return dt.date.fromisoformat(override)
    return dt.datetime.now(tz).date()


def _plural(count: int, singular: str) -> str:
    return f"{count} {singular}" if count == 1 else f"{count} {singular}s"


def compute_uptime(birthday: str, today: dt.date) -> str:
    """Return the exact age as `X years, Y months`."""
    born = dt.date.fromisoformat(birthday)
    if today < born:
        raise ValueError("Birthday is in the future.")

    years = today.year - born.year
    months = today.month - born.month
    if today.day < born.day:
        months -= 1
    if months < 0:
        years -= 1
        months += 12

    parts = [_plural(years, "year")]
    if months:
        parts.append(_plural(months, "month"))
    return ", ".join(parts)


# --- SVG rendering -----------------------------------------------------------


def _text_width(text: str) -> float:
    return len(text) * CELL


def _dot_leader(key: str, value: str, start: float, end: float) -> tuple[str, str]:
    """Return the `Key:` label and a dot leader that fits before `value`."""
    key_text = f"{key}:"
    available = end - start - _text_width(key_text) - _text_width(value)
    dots = int(available // CELL)
    if dots < 2:
        raise ValueError(
            f"Row '{key_text} {value}' overflows its column "
            f"({end - start:.1f}px, needs {dots} dots)."
        )
    return key_text, "." * dots


def _style_block(colors: dict) -> str:
    return f"""    text {{
      font-family: SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace;
      white-space: pre;
      font-variant-ligatures: none;
    }}
    .ascii {{ font-size: 12px; fill: {colors['text']}; }}
    .title {{ font-size: 16px; font-weight: 600; fill: {colors['text']}; }}
    .key {{ font-size: 16px; fill: {colors['key']}; }}
    .val {{ font-size: 16px; fill: {colors['val']}; }}
    .dots {{ font-size: 16px; fill: {colors['dots']}; }}
    .add {{ font-size: 16px; fill: {colors['add']}; }}
    .del {{ font-size: 16px; fill: {colors['del']}; }}
    .meta {{ font-size: 11px; fill: {colors['dots']}; }}"""


def _description(
    cfg: dict, stats: dict, uptime: str, updated_on: dt.date
) -> str:
    return (
        f"Terminal-style profile card for {cfg['username']}. "
        f"Operating system: {cfg['os']}. "
        f"Uptime: {uptime}. "
        f"IDE: {cfg['ide']}. "
        f"Stack: {cfg['stack']}. "
        f"Languages: {cfg['languages']}. "
        f"Hobbies: {cfg['hobbies']}. "
        f"GitHub stats: {stats['repos']:,} public repositories, "
        f"{stats['stars']:,} stars, "
        f"{stats['commits']:,} commits, "
        f"{stats['followers']:,} followers, "
        f"{stats['additions']:,} lines added and "
        f"{stats['deletions']:,} lines removed. "
        f"Last updated {updated_on.isoformat()}."
    )


def _render_theme(
    cfg: dict,
    stats: dict,
    uptime: str,
    avatar_lines: list[str],
    updated_on: dt.date,
    colors: dict,
) -> str:
    if len(avatar_lines) != ASCII_ROWS:
        raise ValueError(
            f"Avatar must have {ASCII_ROWS} rows, got {len(avatar_lines)}."
        )

    username = cfg["username"]
    title = f"{username} - terminal profile card"
    description = _description(cfg, stats, uptime, updated_on)

    parts: list[str] = [
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{CARD_WIDTH}" height="{CARD_HEIGHT}" '
        f'viewBox="0 0 {CARD_WIDTH} {CARD_HEIGHT}" '
        'role="img" aria-labelledby="title description">',
        f'  <title id="title">{escape(title)}</title>',
        f'  <desc id="description">{escape(description)}</desc>',
        "  <style>",
        _style_block(colors),
        "  </style>",
        f'  <rect width="{CARD_WIDTH}" height="{CARD_HEIGHT}" rx="15" '
        f'fill="{colors["bg"]}"/>',
        "",
        "  <!-- ASCII avatar -->",
    ]

    for index, line in enumerate(avatar_lines):
        if len(line) > ASCII_COLS:
            raise ValueError(
                f"ASCII row {index} is {len(line)} columns wide (max {ASCII_COLS})."
            )
        if not line.strip():
            continue
        y = ASCII_TOP + index * ASCII_STEP
        parts.append(
            f'  <text x="{ASCII_X}" y="{y:.1f}" class="ascii" '
            f'xml:space="preserve">{escape(line)}</text>'
        )

    parts.extend(["", "  <!-- Header -->"])
    header_x = RIGHT_X + (len(username) + 1) * CELL
    parts.append(
        f'  <text x="{RIGHT_X}" y="50" class="title">{escape(username)}</text>'
    )
    parts.append(
        f'  <line x1="{header_x:.1f}" y1="45" x2="{RIGHT_END}" y2="45" '
        f'stroke="{colors["dots"]}" stroke-width="1" stroke-dasharray="4 3"/>'
    )

    parts.extend(["", "  <!-- Profile details -->"])
    profile_rows = [
        ("OS", cfg["os"]),
        ("Uptime", uptime),
        ("IDE", cfg["ide"]),
        ("Stack", cfg["stack"]),
        ("Languages", cfg["languages"]),
        ("Hobbies", cfg["hobbies"]),
    ]

    for index, (key, value) in enumerate(profile_rows):
        y = 88 + index * 30
        key_text, dots = _dot_leader(key, value, RIGHT_X, RIGHT_END)
        parts.append(
            f'  <text x="{RIGHT_X}" y="{y}" class="key">{escape(key_text)}</text>'
        )
        parts.append(
            f'  <text x="{RIGHT_X + _text_width(key_text):.1f}" y="{y}" '
            f'class="dots" xml:space="preserve">{dots}</text>'
        )
        parts.append(
            f'  <text x="{RIGHT_END}" y="{y}" class="val" '
            f'text-anchor="end">{escape(value)}</text>'
        )

    parts.extend(["", "  <!-- Stats -->"])
    stats_header_x = RIGHT_X + (len("GitHub Stats") + 1) * CELL
    parts.append(
        f'  <text x="{RIGHT_X}" y="290" class="title">GitHub Stats</text>'
    )
    parts.append(
        f'  <line x1="{stats_header_x:.1f}" y1="285" x2="{RIGHT_END}" y2="285" '
        f'stroke="{colors["dots"]}" stroke-width="1" stroke-dasharray="4 3"/>'
    )

    grid = [
        (328, "Repos", f"{stats['repos']:,}", STATS_LEFT_X, STATS_LEFT_END,
         "Stars", f"{stats['stars']:,}", STATS_RIGHT_X, STATS_RIGHT_END),
        (358, "Commits", f"{stats['commits']:,}", STATS_LEFT_X, STATS_LEFT_END,
         "Followers", f"{stats['followers']:,}", STATS_RIGHT_X, STATS_RIGHT_END),
    ]

    for y, key, value, start, end, key_b, value_b, start_b, end_b in grid:
        for cell_key, cell_value, cell_start, cell_end in (
            (key, value, start, end),
            (key_b, value_b, start_b, end_b),
        ):
            key_text, dots = _dot_leader(cell_key, cell_value, cell_start, cell_end)
            parts.append(
                f'  <text x="{cell_start}" y="{y}" class="key">'
                f"{escape(key_text)}</text>"
            )
            parts.append(
                f'  <text x="{cell_start + _text_width(key_text):.1f}" y="{y}" '
                f'class="dots" xml:space="preserve">{dots}</text>'
            )
            parts.append(
                f'  <text x="{cell_end}" y="{y}" class="val" '
                f'text-anchor="end">{escape(cell_value)}</text>'
            )

    added = f"+{stats['additions']:,}"
    removed = f"-{stats['deletions']:,}"
    separator = " / "
    lines_text = "Lines changed:"
    lines_y = 388
    block_width = _text_width(added) + _text_width(separator) + _text_width(removed)
    block_start = RIGHT_END - block_width
    available = block_start - RIGHT_X - _text_width(lines_text)
    dots = int(available // CELL)
    if dots < 2:
        raise ValueError("Lines changed row overflows the card width.")

    parts.append(
        f'  <text x="{RIGHT_X}" y="{lines_y}" class="key">{lines_text}</text>'
    )
    parts.append(
        f'  <text x="{RIGHT_X + _text_width(lines_text):.1f}" y="{lines_y}" '
        f'class="dots" xml:space="preserve">{"." * dots}</text>'
    )
    parts.append(
        f'  <text x="{block_start:.1f}" y="{lines_y}" class="add">'
        f"{escape(added)}</text>"
    )
    parts.append(
        f'  <text x="{block_start + _text_width(added):.1f}" y="{lines_y}" '
        f'class="dots" xml:space="preserve">{separator}</text>'
    )
    parts.append(
        f'  <text x="{block_start + _text_width(added) + _text_width(separator):.1f}" '
        f'y="{lines_y}" class="del">{escape(removed)}</text>'
    )

    parts.extend(["", "  <!-- Footer -->"])
    parts.append(
        f'  <text x="{RIGHT_END}" y="430" class="meta" '
        f'text-anchor="end">Updated {updated_on.isoformat()}</text>'
    )
    parts.append("</svg>")

    return "\n".join(parts) + "\n"


def render_card(
    cfg: dict,
    stats: dict,
    uptime: str,
    avatar_lines: list[str],
    updated_on: dt.date,
) -> tuple[bytes, bytes]:
    """Render both themes and return their UTF-8 bytes."""
    dark = _render_theme(cfg, stats, uptime, avatar_lines, updated_on, PALETTES["dark"])
    light = _render_theme(
        cfg, stats, uptime, avatar_lines, updated_on, PALETTES["light"]
    )
    return dark.encode("utf-8"), light.encode("utf-8")


# --- Persistence -------------------------------------------------------------


def _write_if_changed(path: Path, data: bytes) -> bool:
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def _write_text(path: Path, text: str) -> bool:
    return _write_if_changed(path, text.encode("utf-8"))


def stats_document(stats: dict, updated_on: dt.date) -> dict:
    return {
        "updated_on": updated_on.isoformat(),
        "repos": stats["repos"],
        "stars": stats["stars"],
        "followers": stats["followers"],
        "commits": stats["commits"],
        "additions": stats["additions"],
        "deletions": stats["deletions"],
    }


def load_stats() -> dict:
    if not STATS_PATH.exists():
        raise FileNotFoundError(
            f"{STATS_PATH} is missing; run without --offline first."
        )
    document = json.loads(STATS_PATH.read_text(encoding="utf-8"))
    required = ("repos", "stars", "followers", "commits", "additions", "deletions")
    missing = [key for key in required if key not in document]
    if missing:
        raise ValueError(f"{STATS_PATH} is missing keys: {', '.join(missing)}")
    return document


def update_readme(version: str) -> None:
    """Ensure README.md uses the `<picture>` markup with the fresh cache buster."""
    readme = README_PATH.read_text(encoding="utf-8") if README_PATH.exists() else ""

    if "<picture>" not in readme:
        _write_text(README_PATH, README_TEMPLATE.format(version=version))
        return

    pattern = re.compile(r"(assets/profile-card-(?:dark|light)\.svg)(\?v=[^\"'\s)]*)?")
    updated = pattern.sub(lambda match: f"{match.group(1)}?v={version}", readme)
    if updated != readme:
        _write_text(README_PATH, updated)


def cache_version(dark: bytes, light: bytes, updated_on: dt.date) -> str:
    digest = hashlib.sha256(dark + light).hexdigest()[:8]
    return f"{updated_on.strftime('%Y%m%d')}-{digest}"


# --- Entry point -------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="reuse assets/avatar.txt and data/stats.json without network access",
    )
    parser.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        help="override today's date (deterministic tests)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    tz = resolve_timezone(cfg.get("timezone", "UTC"))
    today = resolve_today(args.date, tz)
    uptime = compute_uptime(cfg["birthday"], today)

    if args.offline:
        if not AVATAR_TXT_PATH.exists():
            raise FileNotFoundError(
                f"{AVATAR_TXT_PATH} is missing; run without --offline first."
            )
        avatar_text = AVATAR_TXT_PATH.read_text(encoding="utf-8")
        avatar_lines = avatar_text.splitlines()
        stats = load_stats()
        print(f"Offline mode: reusing {AVATAR_TXT_PATH.name} and {STATS_PATH.name}.")
    else:
        client = GitHubClient()
        print(f"GitHub access via {client.mode}.")
        stats, avatar_url = collect_stats(cfg, client)
        avatar_lines = build_ascii_avatar(fetch_avatar(avatar_url))
        _write_text(AVATAR_TXT_PATH, "\n".join(avatar_lines) + "\n")
        _write_text(
            STATS_PATH,
            json.dumps(stats_document(stats, today), indent=2) + "\n",
        )
        print(f"Collected stats for {cfg['username']}.")

    dark, light = render_card(cfg, stats, uptime, avatar_lines, today)
    version = cache_version(dark, light, today)

    changed = _write_if_changed(DARK_SVG_PATH, dark)
    changed = _write_if_changed(LIGHT_SVG_PATH, light) or changed
    update_readme(version)

    print(f"Uptime: {uptime}")
    print(f"Card version: {version}")
    print("Cards updated." if changed else "Cards unchanged; cache untouched.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
