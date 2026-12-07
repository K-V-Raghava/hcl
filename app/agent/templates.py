# Member-facing answers built from trusted lookups and code-computed eligibility.
"""Templates also supply the human handoff and abstention messages."""
from datetime import date

from app.config import settings


STAY_DATES = "Please provide check-in and check-out dates (YYYY-MM-DD)."
BALANCE_DATE = "Please provide one valid balance date (YYYY-MM-DD)."
BALANCE_FUTURE = "Only current and past balances are available."


def balance(balance_rt: int, expiring_30d_rt: int, as_of: date | None = None) -> str:
    """Show the signed-in member's wallet in integer RT.
    Show the requested snapshot date or any upcoming expiry for a current wallet."""
    if as_of is not None:
        return f"Your balance as of {as_of} was {balance_rt:,} RT."
    text = f"Your balance is {balance_rt:,} RT."
    if expiring_30d_rt:
        text += f" Of those, {expiring_30d_rt:,} RT expire in the next 30 days."
    return text


def availability(region: str, start: date, end: date, resorts: list[dict], resort_name: str | None = None) -> str:
    """Describe complete stays and their total token cost.
    Cash-only resorts still appear as available with their token restriction spelled out."""
    if not resorts:
        if resort_name:
            return f"{resort_name} has no availability for the full stay from {start} to {end}."
        return f"No resort is free every night in {region} from {start} to {end}."
    lines = [f"Available in {region} from {start} to {end} (check-out):"]
    for resort in resorts:
        price = f"{resort['total_rt']:,} RT total" if resort["accepts_tokens"] else "does not accept tokens"
        lines.append(f"{resort['name']} — {resort['nights']} nights, {price}.")
    return "\n".join(lines)


def nights_tier(nights: int) -> str:
    """Return the tier threshold reached by this calendar year's completed nights.
    Use the same thresholds in the eligibility template and when selecting a matching tier quote."""
    if nights >= settings.gold_nights:
        return "Gold"
    return "Silver" if nights >= settings.silver_nights else "Member"


def upgrade(tier: str, dues_current: bool, nights: int, year: int) -> str:
    """Compute the member's upgrade eligibility using the configured thresholds and dues standing.
    Report the existing tier when a member already holds the level their nights would earn."""
    facts = f"You have {nights} completed nights in {year} and currently hold {tier} status."
    if not dues_current:
        return f"{facts} Your dues must be current to qualify for an upgrade."
    if tier == "Gold":
        return f"{facts} Gold is the highest tier."
    earned = nights_tier(nights)
    if earned == "Gold" or (earned == "Silver" and tier == "Member"):
        return f"{facts} Your dues are current, so you qualify for {earned}."
    return f"{facts} Your dues are current, but you have not reached the next tier."


def token_use(region: str | None, resorts: list[dict], balance_rt: int, named: bool = False) -> str:
    """State acceptance at the requested properties or list participating resorts in the region.
    Use the recorded SQL flags for both positive and negative answers."""
    where = f" in {region}" if region else ""
    names = ", ".join(row["name"] for row in resorts)
    text = f"Resorts accepting tokens{where}: {names}." if names else f"No resort{where} accepts tokens."
    if named:
        text = " ".join(f"{row['name']} {'accepts' if row['accepts_tokens'] else 'does not accept'} tokens."
                        for row in resorts)
    return f"{text} Your balance is {balance_rt:,} RT."


def handoff() -> str:
    """Explain the handoff for requests that need a person.
    The concierge's read-only access covers guidance and lookups."""
    return "The concierge is read-only. A member services agent can help with this request."


def other_member() -> str:
    """Refuse to look up a different member's account.
    The message reveals no account details or indication that the other ID exists."""
    return "I can only look up information for your signed-in account."


def out_of_scope() -> str:
    """Describe the concierge's scope when the question falls outside it.
    List the supported topics so the member can ask a relevant follow-up."""
    return "I can help with GRI tokens, membership tiers, resort availability and programme policies."


def abstain() -> str:
    """Explain that a policy answer could not be verified.
    Direct the member to someone who can check the question independently."""
    return "I couldn't verify a policy answer to that question. A member services agent can help."
