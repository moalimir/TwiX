"""Operator-editable settings: a fixed allow-list with validation.

The dashboard writes only these keys, into config/settings.local.yaml. Live
dispatch and timed auto-release require separate operator controls.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.common.config import BROWSER_ENGINES, browser_cdp_url
from services.operator.timing import validate_waking_hours

HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")

# (dotted path, kind, label, help, bounds or options)
FIELDS = [
    ("Discovery", [
        ("discovery.primary_handle", "handle?", "Primary account handle", "Public handle used to size reply targets. Looked up through the burner.", None),
        ("discovery.list_id", "xid?", "Private X List ID", "Numeric List ID. Empty means search terms only.", None),
        ("discovery.search_terms", "terms", "Search terms", "Each entry is one X search query. Press Enter to add.", (0, 30)),
        ("discovery.watched_accounts", "handles", "Watched accounts", "Accounts for curated quote-takes. Press Enter or comma to add.", (0, 50)),
        ("discovery.list_poll_minutes", "int", "List poll interval (min)", "Jittered around this value.", (5, 240)),
        ("discovery.list_limit", "int", "Posts per List poll", None, (1, 200)),
        ("discovery.search_limit", "int", "Posts per search term", None, (1, 100)),
        ("discovery.max_post_age_minutes", "int", "Max post age (min)", "Older posts are skipped.", (5, 1440)),
        ("discovery.min_velocity", "float", "Min velocity", "Weighted engagements per minute before fetching replies.", (0, 100)),
        ("discovery.context_reply_count", "int", "Context replies", "Top replies captured per post.", (0, 20)),
        ("discovery.watched_limit", "int", "Posts per watched account", None, (1, 100)),
        ("discovery.watched_max_age_minutes", "int", "Watched post max age (min)", None, (10, 2880)),
    ]),
    ("Targets", [
        ("candidates.follower_band", "int_pair", "Follower band", "Absolute floor and ceiling.", (0, 10_000_000)),
        ("candidates.target_follower_multiplier", "float_pair", "Target multiplier", "Relative to your follower count.", (0.1, 1000)),
        ("candidates.ff_ratio_range", "float_pair", "Following/follower ratio", "Near 1:1 (0.8–1.25) scores highest inside this range.", (0, 100)),
        ("candidates.follow_band", "int_pair", "Follow-back band", "Follower range for follow-back prospects, separate from the reply-target band.", (0, 10_000_000)),
        ("candidates.interest_terms", "terms", "Interest terms", "Words in a bio or reply that show interest in your topics. A candidate needs at least one.", (1, 60)),
        ("candidates.min_fit_score", "float", "Min fit for warm-ups", "Auto warm-up likes start at this fit score (0–1).", (0, 1)),
        ("candidates.mutual_checks_per_cycle", "int", "Mutual checks per cycle", "Each reads two lists through a burner. 0 turns checks off.", (0, 20)),
        ("candidates.mutual_sample", "int", "Mutual sample size", "Recent followings and followers read per check.", (20, 1000)),
        ("candidates.hub_min_mutual", "float", "Hub follow-back share", "An account that follows back this share of its followers becomes a hub; its interested followers become candidates.", (0, 1)),
        ("candidates.hub_expand_limit", "int", "Candidates per hub", "Taken from the follower sample already read. 0 turns hub expansion off.", (0, 200)),
        ("candidates.warmup_lookups_per_cycle", "int", "Post lookups per cycle", "Finds a recent post to warm up candidates found through hubs. One read each.", (0, 20)),
        ("candidates.active_days", "int", "Active within (days)", "No warm-up for accounts silent longer than this.", (1, 365)),
    ]),
    ("Follow-back", [
        ("followback.enabled", "bool", "Follow back new followers", "Reads your newest followers through a burner and queues a follow for real, interested ones.", None),
        ("followback.auto_approve", "bool", "Auto-approve follow-backs", "Skip review for follow-backs that pass the checks. Daily follow caps and dry run still apply.", None),
        ("followback.include_existing", "bool", "Include current followers", "Off: the first scan only records who already follows you.", None),
        ("followback.poll_minutes", "int", "Scan every (min)", None, (15, 1440)),
        ("followback.scan_limit", "int", "Followers read per scan", None, (10, 1000)),
        ("followback.min_fit_score", "float", "Min fit to follow back", "Candidate fit (0–1). A bio needs at least one interest term.", (0, 1)),
        ("followback.min_account_days", "int", "Min account age (days)", "Spam check: younger accounts are skipped.", (0, 3650)),
        ("followback.min_posts", "int", "Min posts", "Spam check.", (0, 10_000)),
        ("followback.min_followers", "int", "Min followers", "Spam check.", (0, 10_000)),
        ("followback.max_ff_ratio", "float", "Max following/follower", "Spam check: mass-following accounts are skipped.", (1, 1000)),
        ("followback.spam_terms", "terms", "Spam bio terms", "Any of these in a bio skips the follower.", (1, 60)),
    ]),
    ("Write path", [
        ("execution.write_path", "choice", "Live writes go through", "browser: drives the TwiX profile with the engine below (default). extension: the TwiX extension acts in your own open Chrome; no media. Dry run still decides whether anything is sent.", ("browser", "extension")),
        ("execution.browser.engine", "choice", "Browser engine", "zendriver (default) or patchright drive your installed Chrome. cloakbrowser is for servers and needs your own CloakHQ license key (the free key allows one session). A profile keeps its browser: Chrome to CloakBrowser needs a new profile.", BROWSER_ENGINES),
        ("execution.browser.cdp_url", "cdp?", "Always-on browser address", "Loopback only, e.g. http://127.0.0.1:9222, served by scripts/browser_service.py. Empty opens the browser per action.", None),
        ("execution.extension_primary_id", "xid?", "Extension primary account ID", "Numeric X account ID allowed to claim extension jobs.", None),
        ("execution.browser.offscreen", "bool", "Keep the browser window off screen", "Browser path only. The window still opens; it is placed outside the visible screen.", None),
    ]),
    ("Schedule", [
        ("mode.waking_hours", "int_pair", "Waking hours", "Local start (0–23) and end (0–24). Overnight windows wrap past midnight. Equal hours allow all day.", (0, 24)),
        ("mode.timezone", "zone?", "Time zone", "IANA name, e.g. Europe/Berlin. Empty uses system time.", None),
        ("mode.away_after_hours", "int", "Auto-Away after idle (h)", None, (1, 720)),
        ("execution.scheduler_tick_minutes", "int_pair", "Scheduler tick (min)", "Jittered range.", (1, 60)),
        ("execution.golden_hour", "bool", "Prefer golden hour for originals", None, None),
        ("veto_windows.reply_expires_minutes", "int", "Reply expiry (min)", "Reply drafts expire this long after the parent.", (5, 1440)),
        ("veto_windows.reply_minutes", "int_pair", "Reply veto window (min)", "Tier 2 countdown when auto-release is on.", (1, 240)),
        ("veto_windows.quote_follow_hours", "int_pair", "Quote/follow veto window (h)", None, (1, 72)),
    ]),
    ("Budgets", [
        ("budgets.active.writes_per_day", "int", "Writes per day", "Hard ceiling from the ledger.", (0, 50)),
        ("budgets.active.follows_per_day", "int", "Follows per day", None, (0, 100)),
        ("budgets.active.warmups_per_day", "int", "Warm-ups per day", "Likes and bookmarks combined.", (0, 50)),
        ("budgets.active.unfollows_per_day", "int", "Unfollows per day", None, (0, 50)),
        ("budgets.active.cooldown_minutes", "int_pair", "Cooldown (min)", "Randomized between actions.", (1, 240)),
        ("budgets.away.writes_per_day", "int", "Writes per day", None, (0, 50)),
        ("budgets.away.follows_per_day", "int", "Follows per day", None, (0, 100)),
        ("budgets.away.warmups_per_day", "int", "Warm-ups per day", None, (0, 50)),
        ("budgets.away.unfollows_per_day", "int", "Unfollows per day", None, (0, 50)),
        ("budgets.away.cooldown_minutes", "int_pair", "Cooldown (min)", None, (1, 240)),
    ]),
    ("Quality gate", [
        ("gate.reply_length", "int_pair", "Reply length (chars)", None, (1, 1000)),
        ("gate.cosine_similarity_max", "float", "Max similarity", "Against the parent and existing replies.", (0, 1)),
        ("gate.ban_links_in_originals", "bool", "Ban links in originals", None, None),
        ("gate.negative_signal_gate", "bool", "Drop risky drafts", "Block, mute, or report risk.", None),
        ("gate.negative_signal_max", "float", "Max negative-signal risk", None, (0, 1)),
        ("gate.algo_scorer_enabled", "bool", "Rank with xAI weights", None, None),
        ("gate.critic_enabled", "bool", "LLM critic", "Off sends every draft to Tier 3.", None),
        ("gate.critic_tier2_threshold", "float", "Critic Tier 2 threshold", None, (0, 10)),
        ("gate.critic_tier2_threshold_away", "float", "Critic Tier 2 threshold (Away)", None, (0, 10)),
        ("gate.critic_discard_below", "float", "Critic discard below", None, (0, 10)),
    ]),
    ("Models", [
        ("llm.provider", "choice", "Provider", "gateway = 9Router; openrouter needs OPENROUTER_API_KEY.", ("gateway", "openrouter", "ollama", "auto")),
        ("llm.hosted_public_prompts", "bool", "Allow hosted prompts", "Required for gateway and openrouter. Public sources only.", None),
        ("llm.gateway_url", "url?", "Gateway URL", "OpenAI-compatible base URL. Key from LLM_GATEWAY_API_KEY.", None),
        ("llm.model", "text", "Chat model", None, None),
        ("llm.critic_model", "text?", "Critic model", "Empty uses the chat model.", None),
        ("llm.local_ideation_model", "text?", "Local seed model", "Empty sends /draft seeds to the provider above.", None),
        ("llm.embedding_model", "text", "Embedding model (Ollama)", "Used for the duplicate check.", None),
        ("llm.private_replies_hosted", "bool", "Private replies use the provider", "Off keeps private reply previews on local Ollama.", None),
        ("llm.gateway_tasks.draft.effort", "choice", "Drafting effort", "Gateway reasoning effort for drafts.", ("low", "medium", "high")),
        ("llm.gateway_tasks.screen.effort", "choice", "Screen effort", "Injection and grounding screen.", ("low", "medium", "high")),
        ("llm.gateway_tasks.critic.effort", "choice", "Critic effort", None, ("low", "medium", "high")),
        ("llm.gateway_tasks.response.model", "text?", "Response model", "Hard judgment calls. Empty uses the chat model.", None),
        ("llm.gateway_tasks.response.effort", "choice", "Response effort", None, ("low", "medium", "high")),
        ("llm.gateway_tasks.assistant.effort", "choice", "Assistant effort", "Plain-words commands.", ("low", "medium", "high")),
        ("llm.max_candidates", "int", "Drafts per post", None, (1, 10)),
        ("llm.min_post_score", "float", "Min post score", "Skip drafting below this.", (0, 1)),
    ]),
    ("Content", [
        ("content.reply_help_enabled", "bool", "Reply help", "Allow /reply_help for discovered posts.", None),
        ("content.evergreen_buffer_min", "int", "Evergreen stock target", None, (0, 100)),
        ("content.evergreen_interval_minutes", "int", "Evergreen spacing (min)", None, (10, 1440)),
        ("content.auto_warmup_likes", "bool", "Propose warm-up likes", "One per eligible candidate.", None),
        ("telegram.morning_digest", "bool", "Morning digest", None, None),
        ("telegram.digest_hour", "int", "Digest hour", None, (0, 23)),
    ]),
    ("Assistant", [
        ("assistant.enabled", "bool", "Plain-words commands", "Describe what you want; the model proposes allow-listed commands.", None),
        ("assistant.hosted_planning", "bool", "Allow hosted planning", "Share Ask requests and open queue text with the configured provider. Off uses local Ollama.", None),
        ("assistant.confirm_minutes", "int", "Confirm window (min)", "Unconfirmed plans expire after this.", (1, 120)),
        ("assistant.max_steps", "int", "Max steps per plan", "Longer plans are refused.", (1, 20)),
    ]),
    ("Learning", [
        ("growth.bandit_enabled", "bool", "Strategy bandit", "Enable after outcome data accumulates.", None),
        ("growth.bandit_explore_rate", "float", "Explore rate", None, (0, 1)),
        ("growth.bandit_min_outcomes", "int", "Min outcomes before adapting", None, (1, 1000)),
        ("growth.reply_post_ratio", "ratio", "Reply : post mix", "Two numbers that add up to 100.", (0, 100)),
        ("learning.persona_refresh_days", "int", "Persona refresh (days)", None, (1, 90)),
        ("learning.persona_top_n", "int", "Persona top performers", None, (1, 50)),
    ]),
    ("Audits & breakers", [
        ("audit.visibility_per_day", "int", "Visibility checks per day", None, (0, 12)),
        ("audit.reach_sample_minutes", "int", "Reach sample age (min)", None, (10, 1440)),
        ("audit.reach_zero_run", "int", "Zero-reach run to trip", None, (1, 50)),
        ("audit.followback_scan_limit", "int", "Follow-back scan limit", None, (100, 100_000)),
        ("audit.read_timeout_seconds", "int", "Audit read timeout (s)", None, (10, 600)),
        ("breakers.critic_reject_rate_max", "float", "Critic reject rate to trip", None, (0, 1)),
        ("breakers.injection_spike_max", "int", "Injection flags to trip", None, (1, 100)),
        ("breakers.duplicate_spike_max", "int", "Duplicates to trip", None, (1, 100)),
    ]),
]
DESCRIPTIONS = {
    "Discovery": "What the burner reads: your List, search terms, and watched accounts.",
    "Targets": "Which authors are worth replying to or following.",
    "Write path": "How approved actions reach X once dry run is off.",
    "Follow-back": "Follow back new followers that look real and share your topics; spam signs skip them.",
    "Schedule": "When the scheduler may act, and how long drafts stay valid.",
    "Budgets": "Rolling 24-hour hard ceilings from the ledger, per mode.",
    "Quality gate": "Checks every draft passes before it reaches review.",
    "Models": "Where drafting, critique, and private replies run.",
    "Content": "Originals, reply help, warm-ups, and the Telegram digest.",
    "Assistant": "Plain-words requests become allow-listed commands you confirm before they run.",
    "Learning": "How outcomes steer the strategy mix and voice samples.",
    "Audits & breakers": "Visibility and reach checks, and the limits that pause everything.",
}
SPEC = {path: (kind, bounds) for _, fields in FIELDS for path, kind, _, _, bounds in fields}
LABELS = {path: label for _, fields in FIELDS for path, _, label, _, _ in fields}
LOCKED = [
    ("execution.dry_run", "Live dispatch stays off until a verified adapter and an explicit operator decision."),
    ("execution.live_without_telegram", "Live dispatch with the dashboard as the only control surface."),
    ("mode.auto_release_enabled", "Runtime switch is system_state.auto_release_enabled; seeded OFF."),
    ("content.tier1_live_enabled", "Separate live opt-in for Tier 1 reactions."),
]


def get(cfg: dict, path: str):
    for key in path.split("."):
        if not isinstance(cfg, dict):
            return None
        cfg = cfg.get(key)
    return cfg


def put(data: dict, path: str, value) -> None:
    *parents, leaf = path.split(".")
    for key in parents:
        data = data.setdefault(key, {})
    data[leaf] = value


def drop(data: dict, path: str) -> None:
    *parents, leaf = path.split(".")
    chain = [data]
    for key in parents:
        if not isinstance(chain[-1].get(key), dict):
            return
        chain.append(chain[-1][key])
    chain[-1].pop(leaf, None)
    for parent, key in zip(reversed(chain[:-1]), reversed(parents)):  # prune empty sections
        if not parent[key]:
            del parent[key]


def _number(value, cast, lo, hi):
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("must be a number") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError("must be a number")
    if cast is int:
        if not number.is_integer():
            raise ValueError("must be a whole number")
        number = int(number)
    if not lo <= number <= hi:
        raise ValueError(f"must be between {lo} and {hi}")
    return number


def _text(value, limit=200):
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ValueError(f"must be text up to {limit} characters")
    return value.strip()


def handle(value):
    value = _text(value).lstrip("@")
    if not HANDLE.match(value):
        raise ValueError("must be an X handle (letters, digits, underscore; up to 15)")
    return value


def clean(path: str, value):
    """Validate one value for path; raise ValueError with a readable reason."""
    kind, bounds = SPEC[path]
    if kind.endswith("?") and (value is None or (isinstance(value, str) and not value.strip())):
        return None
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("must be on or off")
        return value
    if kind in ("int", "float"):
        return _number(value, int if kind == "int" else float, *bounds)
    if kind in ("int_pair", "float_pair", "ratio"):
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError("needs two numbers")
        cast = float if kind == "float_pair" else int
        pair = [_number(v, cast, *bounds) for v in value]
        if path == "mode.waking_hours":
            validate_waking_hours(pair)
            return pair
        if kind == "ratio" and sum(pair) != 100:
            raise ValueError("must add up to 100")
        if kind != "ratio" and pair[0] > pair[1]:
            raise ValueError("first number must not exceed the second")
        return pair
    if kind in ("text", "text?"):
        value = _text(value)
        if not value:
            raise ValueError("must not be empty")
        return value
    if kind == "choice":
        if value not in bounds:
            raise ValueError(f"must be one of {', '.join(bounds)}")
        return value
    if kind == "handle?":
        return handle(value)
    if kind == "xid?":
        value = _text(value, 20)
        if not value.isdigit():
            raise ValueError("must be a numeric ID")
        return value
    if kind == "zone?":
        value = _text(value, 64)
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("must be an IANA time zone such as Europe/Berlin") from None
        return value
    if kind == "cdp?":
        return browser_cdp_url({"execution": {"browser": {"cdp_url": _text(value, 100)}}})
    if kind == "url?":
        value = _text(value, 300)
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or parts.fragment:
            raise ValueError("must be an http(s) base URL")
        return value.rstrip("/")
    if kind in ("terms", "handles"):
        if not isinstance(value, list) or not bounds[0] <= len(value) <= bounds[1]:
            raise ValueError(f"needs up to {bounds[1]} entries")
        items = [handle(v) if kind == "handles" else _text(v) for v in value]
        if any(not item for item in items) or len(set(items)) != len(items):
            raise ValueError("entries must be non-empty and unique")
        return items
    raise ValueError("unsupported setting")


def describe(effective: dict, base: dict, overrides: dict) -> dict:
    return {
        "groups": [{"name": name, "description": DESCRIPTIONS.get(name, ""), "fields": [
            {"path": path, "kind": kind, "label": label, "help": help_, "bounds": bounds,
             "value": get(effective, path), "default": get(base, path),
             "overridden": _has(overrides, path)}
            for path, kind, label, help_, bounds in fields]} for name, fields in FIELDS],
        "locked": [{"path": path, "value": get(effective, path), "note": note} for path, note in LOCKED],
    }


def _has(data: dict, path: str) -> bool:
    *parents, leaf = path.split(".")
    for key in parents:
        data = data.get(key) if isinstance(data, dict) else None
    return isinstance(data, dict) and leaf in data
